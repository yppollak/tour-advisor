#!/usr/bin/env python3
"""Refit the Tour Advisor Rating and store it.

The model is "R1" from claude/rating-form-spread.md, validated on four rolling
windows against the world ranking and every earlier version:

  performance = level + form,  form ~ N(0, s^2), one s^2 for everybody
  rally probability from the level gap, game from rally (PAR 11, win by two),
  match from games (best of 3 or 5), integrated over both players' form.
  Level = world-ranking prior + a fitted deviation d, blended back toward the
  ranking by how many matches we hold on each player (k = 1).

Runs daily from GitHub Actions. Each run:
  1. reads every match and entry list from Supabase,
  2. measures itself — fit on everything before the last 270 days, choose the
     form spread on the 270 days before that, score the last 270 days — and
     stores that score, so a bad refit is visible rather than silent,
  3. refits on everything and writes one row per player plus one model row.

Usage:
  python refit.py --supabase                 # reads/writes SUPABASE_URL + SUPABASE_SERVICE_KEY
  python refit.py --csv matches.csv entries.csv --out result.json   # offline
"""
import argparse, json, os, sys, datetime as dt
import numpy as np
import pandas as pd
from scipy.sparse import csr_matrix
from scipy.optimize import minimize, minimize_scalar
from scipy.special import expit, logit, comb

MODEL_VERSION = "R1-2026-11-27"
TAU, LAM, PHI = 540.0, 1.0, 0.3       # validated on the rally model, 20 Oct
K_BLEND = 1.0                         # validated 6 Nov
S2_GRID = [0.01, 0.02, 0.03, 0.04, 0.06, 0.09]
WINDOW = 270
MM_SPREAD = 25                        # shrinkage for the displayed per-player spread
GH_X, GH_W = np.polynomial.hermite.hermgauss(24)


# ------------------------------------------------------------------ loading
def _rest_pages(url, key, table, select, order):
    import requests
    out, off, size = [], 0, 1000
    h = {"apikey": key, "Authorization": f"Bearer {key}"}
    while True:
        r = requests.get(f"{url}/rest/v1/{table}",
                         params={"select": select, "order": order, "limit": size, "offset": off},
                         headers=h, timeout=60)
        r.raise_for_status()
        rows = r.json()
        out.extend(rows)
        if len(rows) < size:
            return pd.DataFrame(out)
        off += size


def load_supabase(url, key):
    m = _rest_pages(url, key, "matches",
                    "match_id,tournament_slug,division_id,player1_id,player1,player2_id,player2,"
                    "games1,games2,bye,played_at,game_points,match_status,scoring", "match_id")
    e = _rest_pages(url, key, "entry_lists",
                    "tournament_slug,division_id,division_name,level,start_date,entries",
                    "tournament_slug,division_id")
    return m, e


def load_csv(mp, ep):
    return (pd.read_csv(mp, dtype={"player1_id": "string", "player2_id": "string", "division_id": "string"}),
            pd.read_csv(ep))


def _json(v):
    if isinstance(v, (list, dict)):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return None
    return None


# ------------------------------------------------------------------ prepare
def prepare(m, ent):
    m = m.copy()
    for c in ("player1_id", "player2_id", "division_id"):
        m[c] = m[c].astype("string")
    m = m[m["bye"].astype(str).str.lower() != "true"]
    m = m[~m["match_status"].isin(("In Play", "Warm Up", "Interval"))]
    m = m[m["player1_id"].notna() & m["player2_id"].notna()]
    m["games1"] = pd.to_numeric(m["games1"], errors="coerce")
    m["games2"] = pd.to_numeric(m["games2"], errors="coerce")
    m = m[m["games1"].notna() & m["games2"].notna() & (m["games1"] != m["games2"])]
    m["played_at"] = pd.to_datetime(m["played_at"], format="mixed", utc=True, errors="coerce")
    m = m[m["played_at"].notna()].sort_values("played_at").reset_index(drop=True)
    m["win1"] = (m["games1"] > m["games2"]).astype(int)

    gp = m["game_points"].map(_json)
    ok = gp.map(lambda g: isinstance(g, list) and len(g) > 0)
    m["k1"] = np.where(ok, gp.map(lambda g: sum(x for x, y in g) if isinstance(g, list) else 0), np.nan)
    m["k2"] = np.where(ok, gp.map(lambda g: sum(y for x, y in g) if isinstance(g, list) else 0), np.nan)
    m["has_pts"] = ok & ((m["k1"] + m["k2"]) > 0)
    m["bo"] = np.where(m["scoring"].astype(str).str.contains("Best of 3"), 3, 5)

    rows = []
    for slug, blob, sd in zip(ent["tournament_slug"], ent["entries"], ent["start_date"]):
        items = _json(blob)
        if not isinstance(items, list):
            continue
        for e in items:
            pid, w = e.get("playerId"), e.get("wr")
            if pid and isinstance(w, (int, float)) and w > 0:
                rows.append((str(pid), sd, float(w)))
    wr = pd.DataFrame(rows, columns=["pid", "on", "wr"])
    wr["on"] = pd.to_datetime(wr["on"], errors="coerce", utc=True)
    wr = wr.dropna(subset=["on"]).groupby(["pid", "on"], as_index=False)["wr"].min().sort_values("on")
    first_wr = wr.groupby("pid")["wr"].first()

    def asof(pids, when):
        q = pd.DataFrame({"pid": pids.astype(str).to_numpy(), "on": when.to_numpy()}).reset_index().sort_values("on")
        out = pd.merge_asof(q, wr, on="on", by="pid", direction="backward")
        out["wr"] = out["wr"].fillna(out["pid"].map(first_wr))
        return out.sort_values("index")["wr"].to_numpy()

    for s in ("1", "2"):
        m[f"wr{s}"] = asof(m[f"player{s}_id"], m["played_at"])

    div = ent[["tournament_slug", "division_id", "division_name"]].dropna(subset=["division_id"]).copy()
    div["division_id"] = div["division_id"].astype(str)
    div = div.drop_duplicates(["tournament_slug", "division_id"])
    m["division_id"] = m["division_id"].astype(str)
    m = m.merge(div, on=["tournament_slug", "division_id"], how="left")
    name = m["division_name"].fillna("")
    m["tour"] = np.where(name.str.contains("Women"), "W", np.where(name.str.contains("Men"), "M", ""))
    latest_wr = wr.sort_values("on").groupby("pid")["wr"].last()
    return m[m["tour"] != ""].reset_index(drop=True), latest_wr


# ------------------------------------------------------ squash arithmetic
def game_p(q):
    q = np.clip(q, 1e-9, 1 - 1e-9); r = 1 - q
    s = np.zeros_like(q)
    for k in range(10):
        s += comb(10 + k, k) * q ** 11 * r ** k
    return s + comb(20, 10) * q ** 10 * r ** 10 * q * q / (1 - 2 * q * r)


def match_p(g, bo):
    h = 1 - g
    return np.where(bo == 3, g ** 2 * (1 + 2 * h), g ** 3 * (1 + 3 * h + 6 * h * h))


def match_from_delta(delta, s2, bo):
    delta = np.asarray(delta, float)[:, None]
    sd = np.sqrt(np.maximum(np.asarray(s2, float), 0))[:, None]
    z = delta + np.sqrt(2) * sd * GH_X[None, :]
    pm = match_p(game_p(expit(z)), np.asarray(bo)[:, None])
    return (pm * GH_W[None, :]).sum(1) / np.sqrt(np.pi)


# ------------------------------------------------------------------- model
class Fit:
    pass


def fit(df, asof, pidx):
    P = len(pidx)
    s = df[df["has_pts"]]
    a = s["player1_id"].map(pidx).to_numpy(); b = s["player2_id"].map(pidx).to_numpy()
    k1 = s["k1"].to_numpy(float); k2 = s["k2"].to_numpy(float); n = k1 + k2

    known = s["wr1"].notna() & s["wr2"].notna()
    x = (np.log(s.loc[known, "wr2"].astype(float)) - np.log(s.loc[known, "wr1"].astype(float))).to_numpy()
    kk1, kk2 = k1[known.to_numpy()], k2[known.to_numpy()]
    beta = float(minimize_scalar(lambda bb: float(np.sum(kk1 * np.logaddexp(0, -bb * x) + kk2 * np.logaddexp(0, bb * x))),
                                 bounds=(0, 3), method="bounded").x)

    last = pd.concat([pd.DataFrame({"pid": s["player1_id"], "wr": s["wr1"]}),
                      pd.DataFrame({"pid": s["player2_id"], "wr": s["wr2"]})]).dropna().groupby("pid")["wr"].median()
    pri = np.zeros(P)
    vals = -beta * np.log(last.to_numpy(float))
    centre = float(vals.mean())
    pri[np.array([pidx[p] for p in last.index])] = vals - centre

    w = np.exp(-((asof - s["played_at"]).dt.total_seconds().to_numpy() / 86400.0) / TAU) * PHI
    X = csr_matrix((np.concatenate([np.ones(len(a)), -np.ones(len(a))]),
                    (np.concatenate([np.arange(len(a))] * 2), np.concatenate([a, b]))), shape=(len(a), P))
    XT = X.T.tocsr(); off = pri[a] - pri[b]

    def obj(v):
        z = off + X @ v; p = expit(z)
        return (np.sum(w * (k1 * np.logaddexp(0, -z) + k2 * np.logaddexp(0, z))) + 0.5 * LAM * v @ v,
                XT @ (w * (n * p - k1)) + LAM * v)
    d = minimize(obj, np.zeros(P), jac=True, method="L-BFGS-B", options={"maxiter": 1000, "gtol": 1e-7}).x

    cnt = np.zeros(P); np.add.at(cnt, a, 1.0); np.add.at(cnt, b, 1.0)

    # per-player spread, for display only (validated as no help to prediction)
    pred = (pri + d)[a] - (pri + d)[b]
    e = logit((k1 + 0.5) / (n + 1.0)) - pred
    q = expit(pred)
    exc = e * e - 1.0 / (n * q * (1 - q))
    S2fit = max(float(np.mean(exc)) / 2, 1e-4)
    tot = np.zeros(P); np.add.at(tot, a, exc - S2fit); np.add.at(tot, b, exc - S2fit)
    ratio = np.maximum((tot + MM_SPREAD * S2fit) / (cnt + MM_SPREAD), 0.05 * S2fit) / S2fit

    f = Fit()
    f.beta, f.centre, f.pri, f.d, f.n, f.ratio = beta, centre, pri, d, cnt, ratio
    return f


def delta(df, f, pidx):
    a = df["player1_id"].map(pidx).to_numpy(); b = df["player2_id"].map(pidx).to_numpy()
    rating = f.pri + f.d
    zr = rating[a] - rating[b]

    def asof_prior(s, idx):
        r = df[f"wr{s}"].to_numpy(float)
        with np.errstate(divide="ignore", invalid="ignore"):
            p = -f.beta * np.log(r) - f.centre
        return np.where(np.isfinite(p), p, f.pri[idx])
    zk = asof_prior("1", a) - asof_prior("2", b)
    w = f.n / (f.n + K_BLEND)
    wp = w[a] * w[b]
    return wp * zr + (1 - wp) * zk


def logloss(p, y):
    p = np.clip(p, 1e-9, 1 - 1e-9)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def run_tour(m, tour, now):
    t = m[m["tour"] == tour].reset_index(drop=True)
    players = pd.unique(pd.concat([t["player1_id"], t["player2_id"]]))
    pidx = {p: i for i, p in enumerate(players)}

    end = t["played_at"].max()
    test_from = end - pd.Timedelta(days=WINDOW)
    val_from = test_from - pd.Timedelta(days=WINDOW)
    tr = t[t["played_at"] < val_from]
    va = t[(t["played_at"] >= val_from) & (t["played_at"] < test_from)]
    te = t[t["played_at"] >= test_from]

    # self-measurement: choose s^2 on validation, score the most recent window
    f_tr = fit(tr, val_from, pidx)
    dv, yv = delta(va, f_tr, pidx), va["win1"].to_numpy()
    S2 = min(S2_GRID, key=lambda s2: logloss(match_from_delta(dv, np.full(len(va), 2 * s2), va["bo"].to_numpy()), yv))

    f_trva = fit(t[t["played_at"] < test_from], test_from, pidx)
    dt_, yt = delta(te, f_trva, pidx), te["win1"].to_numpy()
    p_model = match_from_delta(dt_, np.full(len(te), 2 * S2), te["bo"].to_numpy())
    known = te["wr1"].notna() & te["wr2"].notna()
    zk = f_trva.beta * (np.log(te["wr2"].astype(float)) - np.log(te["wr1"].astype(float)))
    p_rank = match_from_delta(zk.fillna(0).to_numpy(), np.full(len(te), 2 * S2), te["bo"].to_numpy())
    metrics = dict(holdout_matches=int(len(te)),
                   holdout_logloss=round(logloss(p_model, yt), 5),
                   holdout_rank_logloss=round(logloss(p_rank[known.to_numpy()], yt[known.to_numpy()]), 5),
                   holdout_accuracy=round(float(((p_model >= .5) == (yt == 1)).mean()), 4),
                   holdout_from=str(test_from.date()))

    # the stored model: everything up to now
    f = fit(t, now, pidx)
    last_played = pd.concat([t[["player1_id", "played_at"]].rename(columns={"player1_id": "pid"}),
                             t[["player2_id", "played_at"]].rename(columns={"player2_id": "pid"})]).groupby("pid")["played_at"].max()
    names = pd.concat([t[["player1_id", "player1"]].set_axis(["pid", "name"], axis=1),
                       t[["player2_id", "player2"]].set_axis(["pid", "name"], axis=1)]).drop_duplicates("pid", keep="last").set_index("pid")["name"]
    rows = []
    for p, i in pidx.items():
        rows.append(dict(tour=tour, player_id=str(p), name=str(names.get(p, "")),
                         rating=round(float(f.pri[i] + f.d[i]), 6), prior=round(float(f.pri[i]), 6),
                         matches=int(f.n[i]), spread_ratio=round(float(f.ratio[i]), 4),
                         last_played=last_played.get(p).isoformat() if p in last_played.index else None))
    model = dict(tour=tour, version=MODEL_VERSION, fitted_at=now.isoformat(), beta=round(f.beta, 6),
                 centre=round(f.centre, 6), form_s2=S2, k_blend=K_BLEND, matches_used=int(t["has_pts"].sum()),
                 players=len(rows), **metrics)
    return rows, model


# ----------------------------------------------------------------- writing
def upsert(url, key, table, rows, conflict=None, batch=500):
    import requests
    h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
         "Prefer": "resolution=merge-duplicates,return=minimal"}
    params = {"on_conflict": conflict} if conflict else {}
    for i in range(0, len(rows), batch):
        r = requests.post(f"{url}/rest/v1/{table}", params=params, headers=h,
                          data=json.dumps(rows[i:i + batch]), timeout=60)
        if r.status_code >= 300:
            raise RuntimeError(f"{table}: HTTP {r.status_code} {r.text[:300]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--supabase", action="store_true")
    ap.add_argument("--csv", nargs=2)
    ap.add_argument("--out")
    ap.add_argument("--now")
    a = ap.parse_args()

    if a.supabase:
        url, key = os.environ["SUPABASE_URL"].rstrip("/"), os.environ["SUPABASE_SERVICE_KEY"]
        m, e = load_supabase(url, key)
    else:
        m, e = load_csv(*a.csv)
    m, _ = prepare(m, e)
    now = pd.Timestamp(a.now, tz="UTC") if a.now else pd.Timestamp.now(tz="UTC")

    all_rows, models = [], []
    for tour in ("M", "W"):
        if (m["tour"] == tour).sum() < 2000:
            continue
        rows, model = run_tour(m, tour, now)
        all_rows += rows; models.append(model)
        print(f"{tour}: {model['players']} players, {model['matches_used']} matches · s2={model['form_s2']} · "
              f"holdout {model['holdout_logloss']} vs ranking {model['holdout_rank_logloss']} "
              f"({100*model['holdout_accuracy']:.1f}% right, n={model['holdout_matches']})")
        if model["holdout_logloss"] >= model["holdout_rank_logloss"]:
            print(f"  WARNING: {tour} model does not beat the plain ranking on its own holdout", file=sys.stderr)

    if a.supabase:
        upsert(url, key, "player_ratings", all_rows, conflict="tour,player_id")
        upsert(url, key, "rating_models", models)
        print("written")
    if a.out:
        with open(a.out, "w") as fh:
            json.dump({"models": models, "players": all_rows}, fh)


if __name__ == "__main__":
    main()

/* Tour Advisor Rating — the probability of a match, computed in the browser.
 *
 * Port of ratings/refit.py (model R1, claude/rating-form-spread.md). Checked
 * against the Python on 400 random pairings by rating.test.js — the Python is the
 * validated implementation; this file must agree with it, not the other way round.
 *
 *   player = { rating, prior, matches, wr }   // from player_ratings, wr = CURRENT world rank or null
 *   model  = { beta, centre, form_s2, k_blend } // from latest_rating_model
 *
 * A player missing from player_ratings is { rating: 0, prior: 0, matches: 0, wr }:
 * with no matches the blend puts all its weight on the ranking, as validated.
 */
const GH_X = [-6.01592556142574,-5.259382927668044,-4.625662756423788,-4.053664402448149,-3.5200068130345246,-3.0125461375655647,-2.523881017011427,-2.049003573661699,-1.5842500109616942,-1.1267608176112451,-0.6741711070372123,-0.22441454747251557,0.22441454747251557,0.6741711070372123,1.1267608176112451,1.5842500109616942,2.049003573661699,2.523881017011427,3.0125461375655647,3.5200068130345246,4.053664402448149,4.625662756423788,5.259382927668044,6.01592556142574];
const GH_W = [1.6643684964891008e-16,6.584620243078167e-13,3.0462542699875555e-10,4.018971174941438e-08,2.1582457049023414e-06,5.688691636404392e-05,0.0008236924826884169,0.007048355810072673,0.037445470503230736,0.12773962178455917,0.2861795353464429,0.42693116386869934,0.42693116386869934,0.2861795353464429,0.12773962178455917,0.037445470503230736,0.007048355810072673,0.0008236924826884169,5.688691636404392e-05,2.1582457049023414e-06,4.018971174941438e-08,3.0462542699875555e-10,6.584620243078167e-13,1.6643684964891008e-16];
const SQRT_PI = Math.sqrt(Math.PI);

function comb(n, k){ let r = 1; for(let i = 1; i <= k; i++) r = r * (n - k + i) / i; return r; }
const C = Array.from({ length: 10 }, (_, k) => comb(10 + k, k));
const C2010 = comb(20, 10);

const expit = z => 1 / (1 + Math.exp(-z));

// A game to 11, win by two, from the chance of winning a rally.
export function gameP(q){
  q = Math.min(Math.max(q, 1e-9), 1 - 1e-9); const r = 1 - q;
  let s = 0;
  for(let k = 0; k < 10; k++) s += C[k] * q ** 11 * r ** k;
  return s + C2010 * q ** 10 * r ** 10 * q * q / (1 - 2 * q * r);
}

export function matchP(g, bo = 5){
  const h = 1 - g;
  return bo === 3 ? g * g * (1 + 2 * h) : g ** 3 * (1 + 3 * h + 6 * h * h);
}

function priorNow(p, model){
  const wr = Number(p.wr);
  return wr > 0 ? -model.beta * Math.log(wr) - model.centre : (p.prior || 0);
}

// Level gap in rally-logit units: the rating where we know both players, the
// current ranking where we don't, weighted by how many matches back each rating.
export function levelGap(a, b, model){
  const zr = (a.rating || 0) - (b.rating || 0);
  const zk = priorNow(a, model) - priorNow(b, model);
  const k = model.k_blend ?? 1;
  const wa = (a.matches || 0) / ((a.matches || 0) + k);
  const wb = (b.matches || 0) / ((b.matches || 0) + k);
  const wp = wa * wb;
  return wp * zr + (1 - wp) * zk;
}

// P(a beats b), integrating over both players' day-to-day form.
export function winProbability(a, b, model, bo = 5){
  const delta = levelGap(a, b, model);
  const sd = Math.sqrt(Math.max(2 * model.form_s2, 0));
  let s = 0;
  for(let j = 0; j < GH_X.length; j++){
    s += GH_W[j] * matchP(gameP(expit(delta + Math.SQRT2 * sd * GH_X[j])), bo);
  }
  return s / SQRT_PI;
}

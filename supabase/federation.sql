-- Tour Advisor — matches from national federations.
--
-- Run once in the Supabase SQL editor, after match_points.sql. Safe to re-run.
--
-- Why a separate pair of tables rather than more rows in public.matches:
--
--   1. The player ids are a different namespace. US Squash calls Yuri 430945;
--      PSA calls him something else entirely. Writing both into matches.player1_id
--      would silently create two players out of one, which is the single worst
--      thing that can happen to a rating built on a comparison graph.
--   2. The PSA set is the one the model was validated against. Federation rows
--      have to earn their place by improving held-out PSA predictions, and that
--      test is only possible while the two are separable.
--
-- The join between the namespaces is learned, not assumed — see reconcile below.

-- 1. Players, and the id map.
create table if not exists public.federation_players (
  source            text not null,          -- 'ussquash', and whatever comes next
  source_player_id  text not null,
  name              text,
  rating            numeric,                -- the federation's own number (USR)
  citizenship       text,
  city              text,
  psa_player_id     text,                   -- null until reconciliation finds it
  matched_by        text,                   -- how the link was made, for auditing
  captured_at       timestamptz not null default now(),
  captured_by       uuid,
  primary key (source, source_player_id)
);

create index if not exists federation_players_psa_idx
  on public.federation_players (psa_player_id) where psa_player_id is not null;

comment on column public.federation_players.rating is
  'The federation''s own rating — USR for US Squash, roughly 0-10. Kept as a '
  'reading and as a sanity check on our own fit; never used as an input.';

-- 2. Matches.
--
-- Stored winner-first, because that is how the source gives them and because a
-- federation row has no seeding to anchor a "player 1". game_points is
-- [[12,10],[11,2],[11,7]] with the winner's score first in every pair.
create table if not exists public.federation_matches (
  source           text not null,
  source_match_id  text not null,
  source_event_id  text,
  event_name       text,
  division         text,
  round            text,
  played_at        timestamptz,
  winner_id        text not null,
  loser_id         text not null,
  winner_rating    numeric,
  loser_rating     numeric,
  games_w          int,
  games_l          int,
  game_points      jsonb,
  points_raw       text,
  status           text,
  kind             text,                    -- T tournament, L league, M ladder…
  psa_match_id     bigint,                  -- set when this duplicates a PSA row
  captured_at      timestamptz not null default now(),
  captured_by      uuid,
  primary key (source, source_match_id)
);

create index if not exists federation_matches_players_idx
  on public.federation_matches (source, winner_id, loser_id);
create index if not exists federation_matches_date_idx
  on public.federation_matches (played_at);
create index if not exists federation_matches_dupe_idx
  on public.federation_matches (psa_match_id) where psa_match_id is not null;

comment on column public.federation_matches.psa_match_id is
  'Non-null means this match is already in public.matches under PSA ids. Those '
  'rows are the Rosetta stone for the id map and must be EXCLUDED from any fit, '
  'or the same match is counted twice.';

alter table public.federation_players enable row level security;
alter table public.federation_matches enable row level security;

-- 3. Ingest. Same token contract as ingest_matches.
create or replace function public.ingest_federation(
  p_token text, p_source text, p_players jsonb, p_matches jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_user uuid;
  v_item jsonb;
  v_p    int := 0;
  v_m    int := 0;
  v_pts  int := 0;
begin
  if p_token is null or length(p_token) < 32 then
    raise exception 'invalid ingest token' using errcode = '28000';
  end if;
  select id into v_user from public.profiles where ingest_token = p_token;
  if v_user is null then
    raise exception 'invalid ingest token' using errcode = '28000';
  end if;
  if coalesce(p_source, '') = '' then
    raise exception 'source required' using errcode = '22023';
  end if;

  if jsonb_typeof(p_players) = 'array' then
    for v_item in select * from jsonb_array_elements(p_players) loop
      continue when (v_item->>'id') is null;
      v_p := v_p + 1;
      insert into public.federation_players (
        source, source_player_id, name, rating, citizenship, city,
        captured_at, captured_by)
      values (
        p_source, v_item->>'id', v_item->>'name',
        nullif(v_item->>'rating','')::numeric,
        v_item->>'citizenship', v_item->>'city', now(), v_user)
      on conflict (source, source_player_id) do update set
        name        = coalesce(excluded.name, federation_players.name),
        -- a page that came back without a rating must not erase one we hold
        rating      = coalesce(excluded.rating, federation_players.rating),
        citizenship = coalesce(excluded.citizenship, federation_players.citizenship),
        city        = coalesce(excluded.city, federation_players.city),
        captured_at = now(), captured_by = v_user;
    end loop;
  end if;

  if jsonb_typeof(p_matches) = 'array' then
    for v_item in select * from jsonb_array_elements(p_matches) loop
      continue when (v_item->>'id') is null
                 or (v_item->>'winner_id') is null
                 or (v_item->>'loser_id') is null;
      v_m := v_m + 1;
      if jsonb_typeof(v_item->'game_points') = 'array' then v_pts := v_pts + 1; end if;
      insert into public.federation_matches (
        source, source_match_id, source_event_id, event_name, division, round,
        played_at, winner_id, loser_id, winner_rating, loser_rating,
        games_w, games_l, game_points, points_raw, status, kind,
        captured_at, captured_by)
      values (
        p_source, v_item->>'id', v_item->>'event_id', v_item->>'event_name',
        v_item->>'division', v_item->>'round',
        nullif(v_item->>'played_at','')::timestamptz,
        v_item->>'winner_id', v_item->>'loser_id',
        nullif(v_item->>'winner_rating','')::numeric,
        nullif(v_item->>'loser_rating','')::numeric,
        nullif(v_item->>'games_w','')::int, nullif(v_item->>'games_l','')::int,
        case when jsonb_typeof(v_item->'game_points') = 'array'
             then v_item->'game_points' end,
        v_item->>'points_raw', v_item->>'status', v_item->>'kind',
        now(), v_user)
      on conflict (source, source_match_id) do update set
        event_name   = coalesce(excluded.event_name, federation_matches.event_name),
        division     = coalesce(excluded.division, federation_matches.division),
        round        = coalesce(excluded.round, federation_matches.round),
        played_at    = coalesce(excluded.played_at, federation_matches.played_at),
        game_points  = coalesce(excluded.game_points, federation_matches.game_points),
        points_raw   = coalesce(excluded.points_raw, federation_matches.points_raw),
        games_w      = coalesce(excluded.games_w, federation_matches.games_w),
        games_l      = coalesce(excluded.games_l, federation_matches.games_l),
        winner_rating= coalesce(excluded.winner_rating, federation_matches.winner_rating),
        loser_rating = coalesce(excluded.loser_rating, federation_matches.loser_rating),
        status       = coalesce(excluded.status, federation_matches.status),
        captured_at  = now(), captured_by = v_user;
    end loop;
  end if;

  return jsonb_build_object('players', v_p, 'matches', v_m, 'scored', v_pts);
end $$;

grant execute on function public.ingest_federation(text, text, jsonb, jsonb) to anon, authenticated;

-- 4. Reconciliation — learning the id map from the overlap.
--
-- US-hosted PSA events are run on ClubLocker, so those matches exist in BOTH
-- datasets: once with PSA ids, once with federation ids. Each such pair tells us
-- two id equivalences at once. That is the whole bridge between the namespaces,
-- and it costs nothing because the duplicates are already there.
--
-- Matching is deliberately strict. A link is only made when, on the same day,
-- exactly one PSA match and exactly one federation match carry that identical
-- game-by-game score. A score shared by two matches on one day is skipped rather
-- than guessed at — a wrong link fuses two different players into one, which is
-- far worse than no link.
create or replace function public.reconcile_federation(p_source text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_links int := 0;
  v_pl    int := 0;
begin
  -- PSA matches reduced to winner-first scores, so the two sides compare.
  with psa as (
    select m.match_id,
           (m.played_at at time zone 'UTC')::date as d,
           case when m.games1 > m.games2 then m.player1_id else m.player2_id end as w,
           case when m.games1 > m.games2 then m.player2_id else m.player1_id end as l,
           case when m.games1 > m.games2
                then m.game_points
                else (select jsonb_agg(jsonb_build_array(g->1, g->0))
                        from jsonb_array_elements(m.game_points) g)
           end as pts
    from public.matches m
    where m.game_points is not null
      and m.played_at is not null
      and m.games1 is not null and m.games2 is not null
      and m.games1 <> m.games2
      and not m.bye
  ),
  fed as (
    select f.source, f.source_match_id,
           (f.played_at at time zone 'UTC')::date as d,
           f.winner_id as w, f.loser_id as l, f.game_points as pts
    from public.federation_matches f
    where f.source = p_source
      and f.game_points is not null
      and f.played_at is not null
      and f.psa_match_id is null
  ),
  pairs as (
    select f.source, f.source_match_id, f.w as fw, f.l as fl,
           p.match_id, p.w as pw, p.l as pl,
           count(*) over (partition by f.source_match_id) as fed_n,
           count(*) over (partition by p.match_id)        as psa_n
    -- A day either side, not the same day. The federation API serves match
    -- times in the *viewer's* timezone rather than the venue's — an event page
    -- rendered for a Brazilian account announced "All times are in
    -- America/Buenos_Aires" — so the stored date can be off by one in either
    -- direction. The uniqueness guard below still has to hold.
    from fed f
    join psa p on abs(p.d - f.d) <= 1 and p.pts = f.pts
  ),
  good as (
    select * from pairs where fed_n = 1 and psa_n = 1
  ),
  linked as (
    update public.federation_matches f
       set psa_match_id = g.match_id
      from good g
     where f.source = g.source and f.source_match_id = g.source_match_id
    returning 1
  )
  select count(*) into v_links from linked;

  -- Learn the player map from those links. Only where a federation player maps
  -- to exactly one PSA id across every link involving them.
  with psa as (
    select m.match_id,
           case when m.games1 > m.games2 then m.player1_id else m.player2_id end as w,
           case when m.games1 > m.games2 then m.player2_id else m.player1_id end as l
    from public.matches m
    where m.games1 is not null and m.games2 is not null and m.games1 <> m.games2
  ),
  obs as (
    select f.winner_id as fid, p.w as pid from public.federation_matches f
      join psa p on p.match_id = f.psa_match_id
     where f.source = p_source and f.psa_match_id is not null
    union all
    select f.loser_id, p.l from public.federation_matches f
      join psa p on p.match_id = f.psa_match_id
     where f.source = p_source and f.psa_match_id is not null
  ),
  agreed as (
    select fid, min(pid) as pid
      from obs
     where pid is not null
     group by fid
    having count(distinct pid) = 1
  ),
  wrote as (
    update public.federation_players fp
       set psa_player_id = a.pid,
           matched_by    = 'score+date'
      from agreed a
     where fp.source = p_source
       and fp.source_player_id = a.fid
       and fp.psa_player_id is distinct from a.pid
    returning 1
  )
  select count(*) into v_pl from wrote;

  return jsonb_build_object('linked_matches', v_links, 'mapped_players', v_pl);
end $$;

grant execute on function public.reconcile_federation(text) to authenticated;

-- 5. The check to run after every import, before believing anything.
create or replace view public.federation_coverage as
  select f.source,
         count(*)                                                    as matches,
         count(*) filter (where f.game_points is not null)            as with_points,
         count(*) filter (where f.psa_match_id is not null)           as duplicates_of_psa,
         count(*) filter (where f.psa_match_id is null)               as usable_new,
         count(distinct f.winner_id) + count(distinct f.loser_id)     as player_slots,
         min(f.played_at)::date                                       as earliest,
         max(f.played_at)::date                                       as latest
  from public.federation_matches f
  group by f.source;

create or replace view public.federation_bridge as
  select p.source,
         count(*)                                                     as players,
         count(*) filter (where p.psa_player_id is not null)          as mapped_to_psa,
         round(100.0 * count(*) filter (where p.psa_player_id is not null)
               / nullif(count(*), 0), 1)                              as pct_mapped
  from public.federation_players p
  group by p.source;

grant select on public.federation_coverage, public.federation_bridge to authenticated;

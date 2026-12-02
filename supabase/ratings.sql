-- Tour Advisor Rating — storage. Run once in the Supabase SQL editor. Safe to re-run.
--
-- Written daily by ratings/refit.py (GitHub Actions, service key). Read by the
-- site. A prediction is NOT stored: it needs both players' CURRENT world ranking,
-- which changes weekly, so the site computes it from these numbers at read time
-- (lib/planner/rating.js).

create table if not exists public.player_ratings (
  tour          text not null,               -- 'M' or 'W'; fitted separately
  player_id     text not null,               -- PSA player id
  name          text,
  rating        double precision not null,   -- level, rally-logit units (prior + fitted deviation)
  prior         double precision not null,   -- ranking prior at fit time; fallback when unranked now
  matches       int not null,                -- scored matches behind the rating
  spread_ratio  double precision,            -- day-to-day swing vs the tour average; display only
  last_played   timestamptz,
  primary key (tour, player_id)
);

create table if not exists public.rating_models (
  id                   bigserial primary key,
  tour                 text not null,
  version              text not null,
  fitted_at            timestamptz not null,
  beta                 double precision not null,  -- worth of a ranking ratio, rally-logit units
  centre               double precision not null,
  form_s2              double precision not null,  -- the one global day-to-day spread
  k_blend              double precision not null,
  matches_used         int,
  players              int,
  -- every refit scores itself on the most recent 270 days before storing:
  holdout_matches      int,
  holdout_logloss      double precision,
  holdout_rank_logloss double precision,          -- the plain world ranking on the same matches
  holdout_accuracy     double precision,
  holdout_from         date,
  created_at           timestamptz not null default now()
);

create index if not exists rating_models_tour_time on public.rating_models (tour, fitted_at desc);

-- security_invoker: the view obeys the caller's row-level security, not the owner's.
create or replace view public.latest_rating_model with (security_invoker = on) as
  select distinct on (tour) * from public.rating_models order by tour, fitted_at desc;

alter table public.player_ratings enable row level security;
alter table public.rating_models  enable row level security;

drop policy if exists "ratings readable" on public.player_ratings;
create policy "ratings readable" on public.player_ratings for select to authenticated using (true);
drop policy if exists "models readable" on public.rating_models;
create policy "models readable" on public.rating_models for select to authenticated using (true);

grant select on public.player_ratings, public.rating_models, public.latest_rating_model to authenticated;
-- No insert/update grants: only the service key (which bypasses RLS) writes.

-- SETUP.sql — Manuscript Watch engine. Paste all of this into Supabase SQL Editor and tap Run.
-- It only ADDS things. Your existing tables, stars, hides and items are not changed.

-- ======== 001_engine.sql ========
-- 001_engine.sql — Manuscript Watch engine
-- Adds a separate "engine" schema. Does NOT drop, alter or add policies to any
-- existing public.watch_* table. The only production writes happen through the
-- SECURITY DEFINER functions at the bottom, which cannot change starred, hidden,
-- first_found, user_id or id.
--
-- Run once in Supabase SQL Editor as the default "postgres" user.
-- Safe to re-run: every object uses IF NOT EXISTS / CREATE OR REPLACE.

begin;

create schema if not exists engine;
revoke all on schema engine from public;
do $$ begin
  if exists (select 1 from pg_roles where rolname = 'anon') then
    execute 'revoke all on schema engine from anon, authenticated';
  end if;
end $$;

-- ---------------------------------------------------------------------------
-- Settings (one row). You insert this row yourself; see README step 3.
-- ---------------------------------------------------------------------------
create table if not exists engine.config (
  singleton        boolean primary key default true check (singleton),
  owner_id         uuid    not null,
  tz               text    not null default 'America/New_York',
  cycle_start_hour int     not null default 4 check (cycle_start_hour between 0 and 23),
  status_new       text    not null default 'verification_pending',  -- status for newly published items
  status_closed    text,            -- status to set when a listing is sold/withdrawn; null = leave unchanged
  updated_at       timestamptz not null default now()
);

create or replace function engine.owner() returns uuid
language sql stable as $$ select owner_id from engine.config where singleton $$;

create or replace function engine.cycle_date(p_at timestamptz default now()) returns date
language sql stable as $$
  select ((p_at at time zone c.tz) - make_interval(hours => c.cycle_start_hour))::date
  from engine.config c where c.singleton
$$;

-- ---------------------------------------------------------------------------
-- Registry
-- ---------------------------------------------------------------------------
create table if not exists engine.authors (
  id               bigint generated always as identity primary key,
  legacy_target_id bigint unique,          -- public.watch_targets.id (kind = 'author'); soft link
  name             text not null,
  aliases          text[] not null default '{}',
  tier             smallint not null default 3 check (tier in (1,2,3)),
  active           boolean not null default true,
  created_at       timestamptz not null default now()
);

create table if not exists engine.sources (
  id               bigint generated always as identity primary key,
  legacy_target_id bigint unique,          -- public.watch_targets.id (kind <> 'author'); soft link
  name             text not null,
  kind             text not null check (kind in ('auction','dealer','marketplace','discovery')),
  base_url         text,
  adapter          text,                   -- e.g. 'html'
  adapter_config   jsonb not null default '{}',
  enabled          boolean not null default false,  -- stays false until an adapter is verified
  verified_at      timestamptz,
  verified_note    text,
  crawl_delay_s    numeric not null default 5 check (crawl_delay_s >= 1),
  supports_search  boolean not null default false,
  gap_note         text,                   -- why a source is not (fully) covered
  config_hash      text,                   -- hash of the sources/*.json file last loaded
  created_at       timestamptz not null default now()
);

alter table engine.sources add column if not exists config_hash text;

-- An enabled source must say when and how it was verified.
do $$ begin
  alter table engine.sources add constraint sources_enabled_needs_verification
    check (not enabled or (verified_at is not null and adapter is not null));
exception when duplicate_object then null; end $$;

-- ---------------------------------------------------------------------------
-- Catalogues (auction sales) and every lot ever read
-- ---------------------------------------------------------------------------
create table if not exists engine.sales (
  id               bigint generated always as identity primary key,
  source_id        bigint not null references engine.sources(id),
  external_id      text not null,
  title            text,
  url              text,
  closes_at        timestamptz,
  stated_lot_count int,                    -- the house's own stated number of lots
  enum_status      text not null default 'pending'
                     check (enum_status in ('pending','partial','blocked','complete')),
  enum_reason      text,
  enum_at          timestamptz,
  first_seen       timestamptz not null default now(),
  unique (source_id, external_id)
);

create table if not exists engine.lots (
  id               bigint generated always as identity primary key,
  source_id        bigint not null references engine.sources(id),
  sale_id          bigint references engine.sales(id),
  external_id      text not null,          -- lot ID / listing ID at the source
  url              text,
  title            text,
  description      text,
  price            text,
  closes_at        timestamptz,
  availability     text,                   -- 'open','sold','withdrawn','unknown'
  text_hash        text,
  first_seen       timestamptz not null default now(),
  last_seen        timestamptz not null default now(),
  -- screening: every lot ends in exactly one of these
  stage            text not null default 'seen'
                     check (stage in ('seen','screened_out','candidate','classified','error')),
  screen_hits      jsonb not null default '{}',
  verdict          text check (verdict in ('yes','maybe','no')),
  verdict_detail   jsonb not null default '{}',
  model            text,
  prompt_version   text,
  classified_at    timestamptz,
  manuscript_id    text,                   -- public.watch_manuscripts.id once published; soft link
  unique (source_id, external_id)
);
create index if not exists lots_sale_idx on engine.lots (sale_id);
create index if not exists lots_stage_idx on engine.lots (stage) where stage in ('seen','candidate','error');
create index if not exists lots_verdict_idx on engine.lots (verdict) where verdict in ('yes','maybe');

-- ---------------------------------------------------------------------------
-- Work queue
-- ---------------------------------------------------------------------------
create table if not exists engine.tasks (
  id               bigint generated always as identity primary key,
  key              text not null unique,   -- idempotency key
  kind             text not null check (kind in
                     ('discover_sales','enumerate_sale','sweep','name_search','classify')),
  cycle_date       date not null,
  source_id        bigint references engine.sources(id),
  sale_id          bigint references engine.sales(id),
  author_id        bigint references engine.authors(id),
  payload          jsonb not null default '{}',
  priority         int not null default 100,     -- lower runs first
  state            text not null default 'queued'
                     check (state in ('queued','leased','done','blocked','dead')),
  outcome          text check (outcome in ('complete','partial','blocked')),
  attempts         int not null default 0,
  max_attempts     int not null default 5,
  not_before       timestamptz not null default now(),
  lease_until      timestamptz,
  leased_by        text,
  checkpoint       jsonb not null default '{}',
  result           jsonb not null default '{}',
  last_error       text,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now()
);
create index if not exists tasks_ready_idx on engine.tasks (priority, not_before) where state = 'queued';
create index if not exists tasks_cycle_idx on engine.tasks (cycle_date, kind);

create table if not exists engine.runs (
  id               bigint generated always as identity primary key,
  legacy_run_id    bigint,
  runner           text,
  started_at       timestamptz not null default now(),
  ended_at         timestamptz,
  status           text not null default 'running' check (status in ('running','ok','partial','failed')),
  stats            jsonb not null default '{}'
);

create table if not exists engine.publish_log (
  id               bigint generated always as identity primary key,
  lot_id           bigint references engine.lots(id),
  manuscript_id    text not null,
  action           text not null check (action in ('inserted','updated','verify_failed')),
  run_id           bigint references engine.runs(id),
  detail           jsonb not null default '{}',
  at               timestamptz not null default now()
);

-- Defence in depth: RLS on, no policies for API roles. The engine role gets
-- its own policy in 002.
do $$ declare t text; begin
  foreach t in array array['config','authors','sources','sales','lots','tasks','runs','publish_log'] loop
    execute format('alter table engine.%I enable row level security', t);
  end loop;
end $$;

-- ---------------------------------------------------------------------------
-- Queue functions
-- ---------------------------------------------------------------------------
create or replace function engine.enqueue(
  p_key text, p_kind text, p_source bigint, p_sale bigint, p_author bigint,
  p_payload jsonb default '{}', p_priority int default 100)
returns void language sql as $$
  insert into engine.tasks (key, kind, cycle_date, source_id, sale_id, author_id, payload, priority)
  values (p_key, p_kind, engine.cycle_date(), p_source, p_sale, p_author, p_payload, p_priority)
  on conflict (key) do nothing
$$;

create or replace function engine.lease_task(p_worker text, p_lease interval default interval '15 minutes')
returns setof engine.tasks language plpgsql as $$
begin
  -- Reclaim expired leases (a crashed run). Exhausted ones go to 'dead'.
  update engine.tasks
     set state = case when attempts >= max_attempts then 'dead' else 'queued' end,
         last_error = coalesce(last_error, '') || ' [lease expired]',
         lease_until = null, leased_by = null, updated_at = now()
   where state = 'leased' and lease_until < now();

  return query
  update engine.tasks t
     set state = 'leased', attempts = t.attempts + 1, leased_by = p_worker,
         lease_until = now() + p_lease, updated_at = now()
   where t.id = (select id from engine.tasks
                  where state = 'queued' and not_before <= now()
                  order by priority, not_before, id
                  for update skip locked limit 1)
  returning t.*;
end $$;

create or replace function engine.checkpoint_task(p_id bigint, p_checkpoint jsonb,
                                                  p_lease interval default interval '15 minutes')
returns void language sql as $$
  update engine.tasks set checkpoint = p_checkpoint, lease_until = now() + p_lease, updated_at = now()
   where id = p_id and state = 'leased'
$$;

-- outcome must be stated explicitly by the adapter: complete | partial | blocked
create or replace function engine.complete_task(p_id bigint, p_outcome text, p_result jsonb default '{}')
returns void language plpgsql as $$
begin
  if p_outcome not in ('complete','partial','blocked') then
    raise exception 'outcome must be complete, partial or blocked';
  end if;
  update engine.tasks
     set state = case when p_outcome = 'blocked' then 'blocked' else 'done' end,
         outcome = p_outcome, result = p_result, lease_until = null, updated_at = now()
   where id = p_id;
end $$;

create or replace function engine.fail_task(p_id bigint, p_error text, p_retryable boolean default true)
returns void language sql as $$
  update engine.tasks
     set state = case when not p_retryable or attempts >= max_attempts then 'dead' else 'queued' end,
         last_error = left(p_error, 2000),
         not_before = now() + least(interval '1 hour', interval '1 minute' * power(2, attempts)),
         lease_until = null, leased_by = null, updated_at = now()
   where id = p_id
$$;

-- Give a task back without counting an attempt (run ran out of time; checkpoint kept).
create or replace function engine.release_task(p_id bigint) returns void language sql as $$
  update engine.tasks set state = 'queued', attempts = greatest(attempts - 1, 0),
         lease_until = null, leased_by = null, updated_at = now()
   where id = p_id and state = 'leased'
$$;

-- ---------------------------------------------------------------------------
-- Daily cycle + escalations. Called by the worker at the start of every run;
-- every key is idempotent, so calling it hourly is safe.
-- ---------------------------------------------------------------------------
create or replace function engine.enqueue_cycle() returns jsonb
language plpgsql as $$
declare
  d date := engine.cycle_date();
  n_before bigint;
  s record; a record; sl record; esc record;
begin
  select count(*) into n_before from engine.tasks;

  for s in select * from engine.sources where enabled loop
    if s.kind = 'auction' then
      perform engine.enqueue(format('discover:%s:%s', s.id, d), 'discover_sales', s.id, null, null, '{}', 50);
    else
      perform engine.enqueue(format('sweep:%s:%s', s.id, d), 'sweep', s.id, null, null, '{}', 60);
    end if;

    if s.supports_search then
      for a in select * from engine.authors
                where active and (tier = 1
                   or (tier = 2 and (d - date '2026-01-01') % 3 = 0)
                   or (tier = 3 and extract(isodow from d) = 1)) loop
        perform engine.enqueue(format('name:%s:%s:%s', s.id, a.id, d), 'name_search', s.id, null, a.id,
                               '{}', 80 + a.tier * 10);
      end loop;
    end if;
  end loop;

  -- Every open catalogue on an enabled source is re-enumerated each cycle ...
  for sl in select sa.* from engine.sales sa join engine.sources so on so.id = sa.source_id
             where so.enabled and (sa.closes_at is null or sa.closes_at > now()) loop
    perform engine.enqueue(format('enum:%s:%s', sl.id, d), 'enumerate_sale', sl.source_id, sl.id, null,
                           '{}', 40);
    -- ... and again at each escalation point, with priority rising as close nears.
    for esc in select * from (values ('30d', interval '30 days', 30), ('14d', interval '14 days', 25),
                                     ('7d', interval '7 days', 20), ('72h', interval '72 hours', 15),
                                     ('24h', interval '24 hours', 10), ('6h', interval '6 hours', 5))
                 v(label, lead, prio) loop
      if sl.closes_at is not null and now() >= sl.closes_at - esc.lead then
        perform engine.enqueue(format('esc:%s:%s', sl.id, esc.label), 'enumerate_sale', sl.source_id, sl.id,
                               null, jsonb_build_object('escalation', esc.label), esc.prio);
      end if;
    end loop;
  end loop;

  -- Lots waiting for AI classification
  insert into engine.tasks (key, kind, cycle_date, source_id, payload, priority)
  select format('classify:%s:%s', l.id, coalesce(l.text_hash, '')), 'classify', d, l.source_id, jsonb_build_object('lot_id', l.id), 30
    from engine.lots l where l.stage = 'candidate'
  on conflict (key) do nothing;

  return jsonb_build_object('cycle_date', d,
                            'new_tasks', (select count(*) from engine.tasks) - n_before);
end $$;

-- ---------------------------------------------------------------------------
-- Coverage: computed from stored lots, never from what the worker claims alone.
-- ---------------------------------------------------------------------------
create or replace view engine.sale_coverage as
select sa.id as sale_id, sa.source_id, so.name as source, sa.external_id, sa.title, sa.url,
       sa.closes_at, sa.stated_lot_count,
       count(l.id)                                             as enumerated,
       count(l.id) filter (where l.stage in ('screened_out','classified')) as screened,
       count(l.id) filter (where l.stage in ('seen','candidate','error'))  as unscreened,
       sa.enum_status as worker_status, sa.enum_reason, sa.enum_at,
       case
         when sa.enum_status = 'blocked' then 'blocked'
         when sa.enum_status = 'complete'
              and sa.stated_lot_count is not null
              and count(l.id) >= sa.stated_lot_count
              and count(l.id) filter (where l.stage in ('seen','candidate','error')) = 0
           then 'complete'
         when count(l.id) > 0 or sa.enum_status = 'partial' then 'partial'
         else 'pending'
       end as status,
       (sa.closes_at is not null and sa.closes_at > now()
        and sa.closes_at < now() + interval '72 hours') as closing_within_72h
  from engine.sales sa
  join engine.sources so on so.id = sa.source_id
  left join engine.lots l on l.sale_id = sa.id
 group by sa.id, so.name;

create or replace view engine.problems as
select 'dead_task' as kind, t.id::text as ref, t.kind || ' ' || t.key as what, t.last_error as detail, t.updated_at as at
  from engine.tasks t where t.state = 'dead'
union all
select 'blocked_task', t.id::text, t.kind || ' ' || t.key, coalesce(t.result->>'reason', t.last_error), t.updated_at
  from engine.tasks t where t.state = 'blocked' and t.cycle_date >= engine.cycle_date() - 7
union all
select 'at_risk_catalogue', c.sale_id::text, c.source || ' ' || coalesce(c.title, c.external_id),
       format('%s; %s of %s lots enumerated, %s unscreened, closes %s',
              c.status, c.enumerated, coalesce(c.stated_lot_count::text, '?'), c.unscreened, c.closes_at),
       c.enum_at
  from engine.sale_coverage c where c.closing_within_72h and c.status <> 'complete'
union all
select 'source_not_covered', s.id::text, s.name, coalesce(s.gap_note, 'no verified adapter'), s.created_at
  from engine.sources s where not s.enabled;

-- Uncertain candidates: kept here as verification leads, never published as authenticated.
create or replace view engine.leads as
select l.id as lot_id, so.name as source, l.url, l.title, l.price, l.closes_at,
       l.verdict_detail->>'reason' as why_uncertain, l.verdict_detail->'quotes' as quotes,
       l.verdict_detail->>'handwriting' as handwriting, l.classified_at
  from engine.lots l join engine.sources so on so.id = l.source_id
 where l.verdict = 'maybe' and coalesce(l.availability, 'open') not in ('sold','withdrawn');

-- ---------------------------------------------------------------------------
-- Production bridge (SECURITY DEFINER, owned by postgres).
-- These are the ONLY paths from the engine into public.watch_* tables.
-- ---------------------------------------------------------------------------

-- Whole inventory of the owner, hidden items included, for de-duplication.
create or replace function engine.inventory()
returns table (id text, author text, description text, listing_url text, seller text,
               price text, closes_at timestamptz, status text, hidden boolean, first_found timestamptz)
language sql stable security definer set search_path = public, pg_temp as $$
  select m.id, m.author, m.description, m.listing_url, m.seller, m.price, m.closes_at,
         m.status, m.hidden, m.first_found
    from public.watch_manuscripts m
   where m.user_id = engine.owner()
$$;

-- Independent read-back used to verify every write.
create or replace function engine.get_manuscript(p_id text)
returns table (id text, author text, description text, listing_url text, seller text, price text,
               closes_at timestamptz, status text, starred boolean, hidden boolean,
               first_found timestamptz, last_checked timestamptz, evidence jsonb)
language sql stable security definer set search_path = public, pg_temp as $$
  select m.id, m.author, m.description, m.listing_url, m.seller, m.price, m.closes_at, m.status,
         m.starred, m.hidden, m.first_found, m.last_checked, m.evidence
    from public.watch_manuscripts m
   where m.id = p_id and m.user_id = engine.owner()
$$;

-- Insert a new item, or refresh an existing one. Never touches starred, hidden,
-- first_found, user_id or id on update. Never touches another user's row.
create or replace function engine.publish_manuscript(
  p_id text, p_author text, p_description text, p_listing_url text, p_seller text,
  p_price text, p_closes_at timestamptz, p_status text, p_evidence jsonb)
returns table (manuscript_id text, inserted boolean)
language plpgsql security definer set search_path = public, pg_temp as $$
declare
  v_owner uuid := engine.owner();
  v_inserted boolean;
begin
  if v_owner is null then raise exception 'engine.config.owner_id is not set'; end if;
  if p_id is null or p_author is null or p_description is null or p_listing_url is null then
    raise exception 'id, author, description and listing_url are required';
  end if;
  if exists (select 1 from public.watch_manuscripts m where m.id = p_id and m.user_id <> v_owner) then
    raise exception 'id % belongs to another user', p_id;
  end if;

  insert into public.watch_manuscripts as m
         (id, user_id, author, description, listing_url, seller, price, closes_at,
          last_checked, status, evidence, starred, hidden)
  values (p_id, v_owner, p_author, p_description, p_listing_url, p_seller, p_price, p_closes_at,
          now(), coalesce(p_status, (select status_new from engine.config)), coalesce(p_evidence, '{}'),
          false, false)
  on conflict (id) do update
     set description  = excluded.description,
         price        = excluded.price,
         closes_at    = excluded.closes_at,
         last_checked = now(),
         status       = coalesce(p_status, m.status),
         evidence     = m.evidence || coalesce(p_evidence, '{}')
   where m.user_id = v_owner
  returning (xmax = 0) into v_inserted;

  return query select p_id, coalesce(v_inserted, false);
end $$;

-- Mirror engine runs into the existing public.watch_runs table.
create or replace function engine.legacy_run_start(p_detail jsonb) returns bigint
language sql security definer set search_path = public, pg_temp as $$
  insert into public.watch_runs (status, detail) values ('running', coalesce(p_detail, '{}')) returning id
$$;

create or replace function engine.legacy_run_finish(p_id bigint, p_status text, p_detail jsonb) returns void
language sql security definer set search_path = public, pg_temp as $$
  update public.watch_runs set ended_at = now(), status = p_status, detail = detail || coalesce(p_detail, '{}')
   where id = p_id
$$;

-- Write today's coverage into the existing public.watch_coverage table.
create or replace function engine.sync_legacy_coverage() returns int
language plpgsql security definer set search_path = public, pg_temp as $$
declare d date := engine.cycle_date(); n int := 0; k int;
begin
  -- Catalogues: one row per open catalogue, from the computed view.
  insert into public.watch_coverage (cycle_date, target_id, work_key, status, checked_count, total_count, evidence, updated_at)
  select d, so.legacy_target_id, 'catalogue:' || c.external_id, c.status, c.screened, c.stated_lot_count,
         jsonb_build_object('engine_sale_id', c.sale_id, 'enumerated', c.enumerated,
                            'unscreened', c.unscreened, 'reason', c.enum_reason, 'closes_at', c.closes_at),
         now()
    from engine.sale_coverage c join engine.sources so on so.id = c.source_id
   where so.legacy_target_id is not null and (c.closes_at is null or c.closes_at > now() - interval '1 day')
  on conflict (cycle_date, target_id, work_key) do update
     set status = excluded.status, checked_count = excluded.checked_count,
         total_count = excluded.total_count, evidence = excluded.evidence, updated_at = now();
  get diagnostics k = row_count; n := n + k;

  -- Sources: root row per source for today's discover/sweep task; disabled = blocked.
  insert into public.watch_coverage (cycle_date, target_id, work_key, status, checked_count, total_count, evidence, updated_at)
  select d, s.legacy_target_id, 'root',
         case when not s.enabled then 'blocked'
              when t.id is null then 'pending'
              when t.state = 'blocked' then 'blocked'
              when t.state = 'done' and t.outcome = 'complete' then 'complete'
              when t.state in ('done','dead') or t.attempts > 0 then 'partial'
              else 'pending' end,
         coalesce((t.result->>'checked')::int, 0), (t.result->>'total')::int,
         jsonb_build_object('reason', case when not s.enabled then coalesce(s.gap_note, 'no verified adapter')
                                           else coalesce(t.result->>'reason', t.last_error) end,
                            'task_state', t.state),
         now()
    from engine.sources s
    left join engine.tasks t on t.source_id = s.id and t.cycle_date = d and t.kind in ('discover_sales','sweep')
   where s.legacy_target_id is not null
  on conflict (cycle_date, target_id, work_key) do update
     set status = excluded.status, checked_count = excluded.checked_count,
         total_count = excluded.total_count, evidence = excluded.evidence, updated_at = now();
  get diagnostics k = row_count; n := n + k;

  -- Authors: complete only if every name search planned for today finished complete.
  insert into public.watch_coverage (cycle_date, target_id, work_key, status, checked_count, total_count, evidence, updated_at)
  select d, a.legacy_target_id, 'root',
         case when count(t.id) = 0 then 'pending'
              when count(*) filter (where t.state = 'done' and t.outcome = 'complete') = count(t.id) then 'complete'
              when count(*) filter (where t.state = 'blocked') = count(t.id) then 'blocked'
              when count(*) filter (where t.attempts > 0) > 0 then 'partial'
              else 'pending' end,
         count(*) filter (where t.state = 'done' and t.outcome = 'complete'), count(t.id),
         jsonb_build_object('planned_searches', count(t.id),
                            'dead', count(*) filter (where t.state = 'dead'),
                            'blocked', count(*) filter (where t.state = 'blocked'),
                            'note', case when count(t.id) = 0 then 'no search scheduled today (tier) or no searchable source' end),
         now()
    from engine.authors a
    left join engine.tasks t on t.author_id = a.id and t.cycle_date = d and t.kind = 'name_search'
   where a.legacy_target_id is not null and a.active
   group by a.id
  on conflict (cycle_date, target_id, work_key) do update
     set status = excluded.status, checked_count = excluded.checked_count,
         total_count = excluded.total_count, evidence = excluded.evidence, updated_at = now();
  get diagnostics k = row_count; n := n + k;
  return n;
end $$;

-- One-time (re-runnable) copy of your registry from public.watch_targets.
-- New sources start disabled until an adapter is verified.
create or replace function engine.import_registry() returns jsonb
language plpgsql security definer set search_path = public, pg_temp as $$
declare na int; ns int;
begin
  insert into engine.authors (legacy_target_id, name, aliases)
  select t.id, t.target, t.aliases from public.watch_targets t where t.kind = 'author'
  on conflict (legacy_target_id) do update set name = excluded.name, aliases = excluded.aliases;
  get diagnostics na = row_count;

  insert into engine.sources (legacy_target_id, name, kind, base_url)
  select t.id, t.target, t.kind, t.url from public.watch_targets t where t.kind <> 'author'
  on conflict (legacy_target_id) do update set name = excluded.name, base_url = excluded.base_url;
  get diagnostics ns = row_count;

  return jsonb_build_object('authors', na, 'sources', ns,
    'registry_authors', (select count(*) from public.watch_targets where kind = 'author'),
    'registry_sources', (select count(*) from public.watch_targets where kind <> 'author'));
end $$;

-- Lock the bridge down: nobody but postgres (and the engine role, in 002) may call these.
revoke all on function engine.inventory(), engine.get_manuscript(text),
  engine.publish_manuscript(text,text,text,text,text,text,timestamptz,text,jsonb),
  engine.legacy_run_start(jsonb), engine.legacy_run_finish(bigint,text,jsonb),
  engine.sync_legacy_coverage(), engine.import_registry()
  from public;

commit;

-- ======== 002_engine_role.sql ========
-- 002_engine_role.sql — limited login role used by the worker.
-- mw_engine can use the engine schema and the bridge functions, and nothing in
-- public.watch_* directly. The password is generated in SETUP.sql, never stored in a file.

begin;

do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'mw_engine') then
    create role mw_engine login noinherit connection limit 6;
  end if;
end $$;

grant usage on schema engine to mw_engine;
grant select on engine.config to mw_engine;
grant select, insert, update on engine.authors, engine.sources, engine.sales, engine.lots,
  engine.tasks, engine.runs, engine.publish_log to mw_engine;
grant select on engine.sale_coverage, engine.problems, engine.leads to mw_engine;
grant usage, select on all sequences in schema engine to mw_engine;
grant execute on all functions in schema engine to mw_engine;

-- RLS is on for every engine table; give mw_engine (only) a policy.
do $$ declare t text; begin
  foreach t in array array['config','authors','sources','sales','lots','tasks','runs','publish_log'] loop
    execute format('drop policy if exists engine_worker on engine.%I', t);
    execute format('create policy engine_worker on engine.%I for all to mw_engine using (true) with check (true)', t);
  end loop;
end $$;

-- Supabase may have default privileges for its API roles; remove any on engine objects.
do $$ declare r text; begin
  foreach r in array array['anon','authenticated','service_role'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on all tables in schema engine from %I', r);
      execute format('revoke all on all sequences in schema engine from %I', r);
      execute format('revoke all on all functions in schema engine from %I', r);
      execute format('revoke all on schema engine from %I', r);
    end if;
  end loop;
end $$;

-- Belt and braces: make sure the role has nothing on the production tables.
revoke all on public.watch_manuscripts, public.watch_targets, public.watch_runs, public.watch_coverage
  from mw_engine;

commit;

-- ======== 010_configure.sql ========
-- 010_configure.sql — fills engine.config with your user ID (found automatically)
-- and copies your registry of authors and sources from public.watch_targets.
begin;

do $$ declare v uuid; n int; begin
  if exists (select 1 from engine.config) then return; end if;
  select count(distinct user_id) into n from public.watch_manuscripts;
  if n = 1 then
    select distinct user_id into v from public.watch_manuscripts;
  else
    select count(*) into n from auth.users;
    if n = 1 then select id into v from auth.users; end if;
  end if;
  if v is null then
    raise exception 'Could not work out your user ID automatically (% candidates). Nothing was changed; tell Claude this message.', n;
  end if;
  insert into engine.config (owner_id) values (v);
end $$;

select engine.import_registry();

commit;

-- ======== 003_tiers.sql ========
-- 003_tiers.sql — priority tiers. Tier 1 = searched by name daily, tier 2 = every
-- 3 days, tier 3 = weekly. (Every catalogue lot is screened for ALL authors
-- regardless of tier; tiers only affect extra name searches.)

begin;

create table if not exists engine.tier1_patterns (pattern text primary key, label text not null);
alter table engine.tier1_patterns enable row level security;

insert into engine.tier1_patterns (pattern, label) values
  ('wyclif', 'Wycliffe'), ('\m(jan|john|johannes) hus\M|\mhuss\M', 'Hus'), ('waldo|valdes|valdo', 'Waldo'),
  ('savonarola', 'Savonarola'), ('erasmus', 'Erasmus'), ('tyndale|tindale', 'Tyndale'),
  ('^martin luther$|martin luther \(|lutherus|^luther, martin', 'Luther'), ('(john|jean) calvin|calvinus', 'Calvin'),
  ('\mbeza\M|de b.ze', 'Beza'), ('melan(c)?hthon', 'Melanchthon'), ('cranmer', 'Cranmer'),
  ('john knox', 'Knox'), ('sibbes', 'Sibbes'), ('jeremiah burroughs', 'Burroughs'), ('^john owen$|john owen \(', 'Owen'),
  ('richard baxter', 'Baxter'), ('thomas watson', 'Watson'), ('william perkins', 'Perkins'),
  ('thomas manton', 'Manton'), ('thomas brooks', 'Brooks'), ('bunyan', 'Bunyan'), ('flavel', 'Flavel'),
  ('samuel rutherford', 'Rutherford'), ('thomas boston', 'Boston'), ('(matthew|philip) henry', 'Henry'),
  ('(increase|cotton) mather', 'Mather'), ('jonathan edwards', 'Edwards'), ('whitefield', 'Whitefield'),
  ('(john|charles) wesley', 'Wesley'), ('john newton', 'Newton'), ('wilberforce', 'Wilberforce'),
  ('doddridge', 'Doddridge'), ('william carey', 'Carey'), ('charles simeon', 'Simeon'),
  ('thomas chalmers', 'Chalmers'), ('m.?cheyne', 'M''Cheyne'), ('spurgeon', 'Spurgeon'),
  ('\mryle\M', 'Ryle'), ('george m(u|ue|ü)ller', 'Muller'), ('(dwight|d\.) ?(l\.)? ?moody|dwight moody', 'Moody'),
  ('spafford', 'Spafford'), ('geerhardus vos', 'Vos'), ('warfield', 'Warfield'), ('machen', 'Machen'),
  ('c\. ?s\. lewis|clive staples lewis', 'Lewis'), ('lloyd.jones', 'Lloyd-Jones'), ('bonhoeffer', 'Bonhoeffer'),
  ('chesterton', 'Chesterton'), ('blaise pascal|^pascal$', 'Pascal'), ('john stott', 'Stott'),
  ('j\. ?i\. packer|james i(nnell)? packer', 'Packer'), ('sproul', 'Sproul'), ('john piper', 'Piper'),
  ('sinclair ferguson', 'Ferguson'), ('tim(othy)? keller', 'Keller'), ('bernard of clairvaux|bernard de clairvaux', 'Bernard'),
  ('kempis', 'Thomas a Kempis'), ('gregory (of )?nazianz|nazianzen', 'Gregory of Nazianzus')
on conflict (pattern) do update set label = excluded.label;

update engine.authors set tier = 2 where tier = 3;  -- default everyone to every-3-days

update engine.authors a set tier = 1
 where exists (select 1 from engine.tier1_patterns p
                where lower(a.name) ~ p.pattern
                   or exists (select 1 from unnest(a.aliases) al where lower(al) ~ p.pattern));

commit;

-- ======== 004_notes.sql ========
-- 004_notes.sql — Ham's Notes: the owner's own note on each listing.
-- One new table. Nothing that exists is changed. Safe to run again.
-- Only the signed-in owner can read or write a note; the engine has no access at all.

begin;

create table if not exists public.watch_notes (
  user_id       uuid        not null default auth.uid(),
  manuscript_id text        not null,                 -- public.watch_manuscripts.id
  body          jsonb       not null default '[]',    -- [{"t": "words", "u": "https://..."}, ...]; "u" only on links
  rev           int         not null default 1,       -- goes up by one with every save
  updated_at    timestamptz not null default now(),
  primary key (user_id, manuscript_id),
  constraint watch_notes_body_check check (jsonb_typeof(body) = 'array' and octet_length(body::text) <= 500000)
);

alter table public.watch_notes enable row level security;
revoke all on public.watch_notes from public, anon, authenticated;
grant select, insert, update on public.watch_notes to authenticated;

do $$ begin
  create policy notes_read on public.watch_notes for select to authenticated
    using ((select auth.uid()) = user_id);
exception when duplicate_object then null; end $$;
do $$ begin
  create policy notes_add on public.watch_notes for insert to authenticated
    with check ((select auth.uid()) = user_id);
exception when duplicate_object then null; end $$;
do $$ begin
  create policy notes_change on public.watch_notes for update to authenticated
    using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
exception when duplicate_object then null; end $$;

notify pgrst, 'reload schema';

commit;

-- ======== 099_report.sql ========
-- 099_report.sql — sets a fresh random password for mw_engine and shows a summary.
-- Re-running SETUP makes a new password; just update the GitHub secret if you do.
drop table if exists pg_temp.mw_setup_pw;
create temp table mw_setup_pw as
  select replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', '') as pw;
do $$ begin
  execute format('alter role mw_engine with login password %L', (select pw from mw_setup_pw));
end $$;

select item, value from (values
  (1, 'RESULT', 'Setup finished. Copy the long password on the next line into GitHub as MW_DB_PASSWORD.'),
  (2, 'MW_DB_PASSWORD', (select pw from mw_setup_pw)),
  (3, 'Your user ID (found automatically)', (select owner_id::text from engine.config)),
  (4, 'Authors imported', (select count(*)::text from engine.authors)),
  (5, 'Tier 1 authors matched', (select count(*)::text from engine.authors where tier = 1)),
  (6, 'Tier 1 names with no match in your list',
      coalesce((select string_agg(distinct p.label, ', ') from engine.tier1_patterns p
                 where not exists (select 1 from engine.authors a
                                    where lower(a.name) ~ p.pattern
                                       or exists (select 1 from unnest(a.aliases) al where lower(al) ~ p.pattern))),
               'none')),
  (7, 'Sources imported (all start switched off until verified)', (select count(*)::text from engine.sources)),
  (8, 'Your existing manuscripts (untouched)',
      (select count(*)::text from public.watch_manuscripts where user_id = (select owner_id from engine.config)))
) t(n, item, value) order by n;


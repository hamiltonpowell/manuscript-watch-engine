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

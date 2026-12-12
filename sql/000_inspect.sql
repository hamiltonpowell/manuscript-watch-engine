-- 000_inspect.sql — Manuscript Watch: read-only inspection
-- Changes nothing. Reads catalog metadata and counts only.
-- Run in Supabase: SQL Editor -> New query -> paste -> Run.
-- It returns ONE cell of JSON. Copy that cell and paste it into chat.
-- Contains no passwords, keys or connection strings.

with
pub_tables as (
  select c.oid, c.relname, c.relkind, c.relowner, c.relrowsecurity,
         c.relforcerowsecurity, c.reltuples, c.relacl
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  where n.nspname = 'public' and c.relkind in ('r','p','v','m')
)
select jsonb_pretty(jsonb_build_object(
  'inspected_at',     now(),
  'postgres_version', version(),
  'run_as',           current_user,
  'database_size',    pg_size_pretty(pg_database_size(current_database())),

  'extensions_installed', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'name', e.extname, 'version', e.extversion, 'schema', n.nspname)
      order by e.extname), '[]')
    from pg_extension e join pg_namespace n on n.oid = e.extnamespace),

  'extensions_available', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'name', name, 'default_version', default_version,
      'installed_version', installed_version) order by name), '[]')
    from pg_available_extensions
    where name in ('vector','pg_cron','pg_net','pgcrypto','pg_trgm',
                   'unaccent','fuzzystrmatch','pg_stat_statements')),

  'cron_schema_present', exists (select 1 from pg_namespace where nspname = 'cron'),

  'public_tables', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'table', relname, 'kind', relkind::text,
      'owner', pg_get_userbyid(relowner),
      'rls_enabled', relrowsecurity, 'rls_forced', relforcerowsecurity,
      'est_rows', reltuples::bigint, 'acl', relacl::text[])
      order by relname), '[]')
    from pub_tables),

  'mw_name_collisions', (
    select coalesce(jsonb_agg(relname order by relname), '[]')
    from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relname like 'mw\_%'),

  'watch_columns', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'table', table_name, 'column', column_name, 'type', udt_name,
      'nullable', is_nullable, 'default', column_default)
      order by table_name, ordinal_position), '[]')
    from information_schema.columns
    where table_schema = 'public' and table_name like 'watch\_%'),

  'watch_constraints', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'table', t.relname, 'name', co.conname, 'def', pg_get_constraintdef(co.oid))
      order by t.relname, co.conname), '[]')
    from pg_constraint co join pub_tables t on t.oid = co.conrelid
    where t.relname like 'watch\_%'),

  'policies', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'table', tablename, 'policy', policyname, 'permissive', permissive,
      'roles', roles::text[], 'cmd', cmd, 'using', qual, 'with_check', with_check)
      order by tablename, policyname), '[]')
    from pg_policies where schemaname = 'public'),

  'triggers', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'table', t.relname, 'trigger', tg.tgname, 'enabled', tg.tgenabled::text,
      'def', pg_get_triggerdef(tg.oid))
      order by t.relname, tg.tgname), '[]')
    from pg_trigger tg join pub_tables t on t.oid = tg.tgrelid
    where not tg.tgisinternal),

  'indexes', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'table', tablename, 'index', indexname, 'def', indexdef)
      order by tablename, indexname), '[]')
    from pg_indexes where schemaname = 'public'),

  'public_functions', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'name', p.proname, 'args', pg_get_function_identity_arguments(p.oid),
      'security_definer', p.prosecdef, 'owner', pg_get_userbyid(p.proowner),
      'config', p.proconfig, 'acl', p.proacl::text[])
      order by p.proname), '[]')
    from pg_proc p
    where p.pronamespace = 'public'::regnamespace
      and not exists (select 1 from pg_depend d
                      where d.objid = p.oid and d.deptype = 'e')),

  'roles', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'role', rolname, 'can_login', rolcanlogin, 'bypass_rls', rolbypassrls)
      order by rolname), '[]')
    from pg_roles
    where rolname in ('mw_worker','anon','authenticated','service_role',
                      'authenticator','postgres','supabase_admin')),

  'manuscript_status_values', (
    select coalesce(jsonb_agg(jsonb_build_object('status', status, 'n', n)
      order by n desc), '[]')
    from (select status, count(*) n from public.watch_manuscripts group by status) s),

  'run_status_values', (
    select coalesce(jsonb_agg(jsonb_build_object('status', status, 'n', n)
      order by n desc), '[]')
    from (select status, count(*) n from public.watch_runs group by status) s),

  'coverage_status_values', (
    select coalesce(jsonb_agg(jsonb_build_object('status', status, 'n', n)
      order by n desc), '[]')
    from (select status, count(*) n from public.watch_coverage group by status) s),

  'inventory_by_owner', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'user_id', user_id, 'items', n, 'starred', s, 'hidden', h)), '[]')
    from (select user_id, count(*) n,
                 count(*) filter (where starred) s,
                 count(*) filter (where hidden) h
          from public.watch_manuscripts group by user_id) o),

  'auth_user_count', (select count(*) from auth.users),

  'manuscript_id_samples', (
    select coalesce(jsonb_agg(id), '[]')
    from (select id from public.watch_manuscripts
          order by first_found desc nulls last limit 8) x),

  'manuscript_evidence_keys', (
    select coalesce(jsonb_agg(distinct k), '[]')
    from public.watch_manuscripts m, jsonb_object_keys(m.evidence) k
    where jsonb_typeof(m.evidence) = 'object'),

  'target_counts', (
    select coalesce(jsonb_object_agg(kind, n), '{}')
    from (select kind, count(*) n from public.watch_targets group by kind) k),

  'authors_with_aliases',
    (select count(*) from public.watch_targets
     where kind = 'author' and cardinality(aliases) > 0),

  'sources_without_url',
    (select count(*) from public.watch_targets
     where kind <> 'author' and (url is null or url = '')),

  'coverage_summary', (
    select jsonb_build_object('rows', count(*),
      'first_cycle', min(cycle_date), 'last_cycle', max(cycle_date))
    from public.watch_coverage),

  'coverage_work_key_samples', (
    select coalesce(jsonb_agg(work_key), '[]')
    from (select distinct work_key from public.watch_coverage limit 10) x),

  'runs_summary', (
    select jsonb_build_object('rows', count(*),
      'first', min(started_at), 'last', max(started_at),
      'still_running', count(*) filter (where ended_at is null))
    from public.watch_runs),

  'run_detail_keys', (
    select coalesce(jsonb_agg(distinct k), '[]')
    from public.watch_runs r, jsonb_object_keys(r.detail) k
    where jsonb_typeof(r.detail) = 'object')
)) as inspection;

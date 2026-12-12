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

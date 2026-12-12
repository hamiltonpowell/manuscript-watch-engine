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

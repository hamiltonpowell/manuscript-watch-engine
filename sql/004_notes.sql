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

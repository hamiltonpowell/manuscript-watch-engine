-- Local stand-in for the production Supabase schema (from the handoff brief).
do $$ begin
  if not exists (select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
create schema if not exists auth;
create table auth.users(id uuid primary key);
create function auth.uid() returns uuid language sql stable as $$ select nullif(current_setting('request.jwt.claim.sub', true),'')::uuid $$;
CREATE TABLE public.watch_manuscripts (id TEXT PRIMARY KEY, user_id UUID NOT NULL REFERENCES auth.users(id), author TEXT NOT NULL, description TEXT NOT NULL, listing_url TEXT NOT NULL, seller TEXT, price TEXT, closes_at TIMESTAMPTZ, first_found TIMESTAMPTZ DEFAULT now(), last_checked TIMESTAMPTZ, status TEXT NOT NULL DEFAULT 'verification_pending', evidence JSONB NOT NULL DEFAULT '{}'::jsonb, starred BOOLEAN NOT NULL DEFAULT false, hidden BOOLEAN NOT NULL DEFAULT false);
CREATE TABLE public.watch_targets (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('author','auction','dealer','marketplace','discovery')), target TEXT NOT NULL, url TEXT, aliases TEXT[] NOT NULL DEFAULT '{}'::text[], UNIQUE (kind, target));
CREATE TABLE public.watch_runs (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, started_at TIMESTAMPTZ NOT NULL DEFAULT now(), ended_at TIMESTAMPTZ, status TEXT NOT NULL DEFAULT 'running', detail JSONB NOT NULL DEFAULT '{}'::jsonb);
CREATE TABLE public.watch_coverage (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, cycle_date DATE NOT NULL, target_id BIGINT NOT NULL REFERENCES public.watch_targets(id), work_key TEXT NOT NULL DEFAULT 'root', status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','partial','blocked','complete')), checked_count INTEGER NOT NULL DEFAULT 0, total_count INTEGER, evidence JSONB NOT NULL DEFAULT '{}'::jsonb, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE (cycle_date, target_id, work_key));
alter table public.watch_manuscripts enable row level security;
create policy own on public.watch_manuscripts for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);
grant select, insert, update, delete on public.watch_manuscripts to anon, authenticated;
insert into auth.users values ('11111111-1111-1111-1111-111111111111'), ('22222222-2222-2222-2222-222222222222');
insert into public.watch_manuscripts(id,user_id,author,description,listing_url,seller,starred,hidden,first_found) values
 ('ms-1','11111111-1111-1111-1111-111111111111','Theodore Beza','Autograph letter signed','https://example.com/lot/1','Example House',true,false,'2026-01-01'),
 ('ms-hidden','11111111-1111-1111-1111-111111111111','John Newton','Autograph letter signed by John Newton to William Cowper, Olney 1780, 3 pages','https://example.com/lot/9','Example House',false,true,'2026-02-01');
insert into public.watch_targets(kind,target,url,aliases) values
 ('author','Theodore Beza',null,'{Théodore de Bèze,"Beza, Theodore"}'),
 ('author','Martin Luther',null,'{}'),
 ('author','Charles Haddon Spurgeon',null,'{C. H. Spurgeon}'),
 ('author','Martin Luther King Jr.',null,'{}'),
 ('author','Obscure Puritan',null,'{}'),
 ('author','John Newton',null,'{}'),
 ('auction','Example House','https://example.com',default),
 ('dealer','Example Dealer','https://dealer.example',default);

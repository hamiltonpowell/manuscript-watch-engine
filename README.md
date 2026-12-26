# Manuscript Watch — research engine

Finds original handwritten manuscripts by Protestant ministers, theologians and
Christian authors for sale, and adds the ones that qualify to your Manuscript Watch site.
It runs on its own every hour. You never need to prompt an AI.

**Principle: fetch with ordinary code, let AI judge, record everything.**

---

## Part 1 — For you (one-time setup, about 15 minutes, best done on a computer)

You do three things once. Claude does everything else.

### Step 1. Connect GitHub to Claude
1. If you don't have one, create a free account at github.com.
2. In claude.ai, open Settings and connect **GitHub** under connectors.
3. Tell Claude "GitHub is connected". Claude then creates the repository, uploads this
   code and turns on the hourly schedule.

### Step 2. Run the setup script in Supabase
1. Go to supabase.com/dashboard and open your Manuscript Watch project.
2. In the left menu, tap **SQL Editor**, then **New query**.
3. Open `SETUP.sql`, copy all of it, paste it into the editor and tap **Run**.
4. A small table appears. Copy the long value next to **MW_DB_PASSWORD**.
   (You'll paste it in Step 3. Don't send it to anyone, including Claude.)

The script only *adds* things. Your existing items, stars, hides and tables are not
changed. You can run it again safely, but each run makes a new password.

### Step 3. Paste two values into GitHub
First get a free AI key: go to **aistudio.google.com**, sign in with Google, choose
**Get API key → Create API key**, and copy it.

Then, in your new GitHub repository (Claude will send you the link):
**Settings → Secrets and variables → Actions → New repository secret**, and add:

| Name             | Value                                   |
|------------------|-----------------------------------------|
| `MW_DB_PASSWORD` | the password from Step 2                |
| `MW_LLM_API_KEY` | the Google AI key                       |

That's it. Tell Claude you're done. Claude runs the self-test and fixes anything that fails.

### What you'll see afterwards
- New qualifying manuscripts appear at the top of your site, as before.
- Your stars and hides are never changed, and a hidden item never comes back as new.
- Run history goes to `watch_runs`, and per-catalogue and per-author coverage goes to `watch_coverage`.
  A catalogue is only marked **complete** when every lot the auction house lists has
  been read and screened.
- Uncertain items are kept as *verification leads* (not on your main list) until
  a "Leads & at-risk auctions" page is added to the site.

### Costs
GitHub Actions is free for a **public** repository. The code is public, but it holds no
passwords or personal data. Anyone could see which auction houses are being watched.
The Google AI free tier and Supabase Free also cost nothing. Upgrading Supabase to Pro
(currently $25/month) adds automatic backups and is recommended once you rely on this.
Check current prices before you upgrade.

---

## Part 2 — How it works (for Claude or any developer)

```
GitHub Actions (hourly) ──> python -m engine run
   1. sources/*.json  ──> engine.sources  (each source is dry-run tested live; switched on only if it passes)
   2. engine.enqueue_cycle()  (idempotent: daily cycle starting 4:00 a.m. New York, plus escalations)
   3. lease tasks (SKIP LOCKED) until the time budget is used; checkpoint after every page
        discover_sales  -> engine.sales
        enumerate_sale  -> every lot -> engine.lots -> screened in code (all authors + terms)
        sweep / name_search (dealers, marketplaces, searchable sites)
        classify        -> AI returns JSON + quotes; code verifies quotes and decides yes/maybe/no
        yes             -> dedupe against full inventory (hidden included) -> engine.publish_manuscript()
                           -> independent read-back via engine.get_manuscript() -> engine.publish_log
   4. engine.sync_legacy_coverage() -> public.watch_coverage ; run mirrored to public.watch_runs
```

### Database (`sql/`, combined into `SETUP.sql` by `./build_setup.sh`)
- `engine` schema: not exposed through the Supabase REST API, RLS on, no grants to anon/authenticated.
- `mw_engine` login role: rights on `engine` only. Production tables are reached only
  through SECURITY DEFINER functions (`inventory`, `get_manuscript`, `publish_manuscript`,
  `legacy_run_*`, `sync_legacy_coverage`). `publish_manuscript` updates only description,
  price, closes_at, last_checked, status (if given) and merges evidence. It never touches
  starred, hidden, first_found, user_id or id, or another user's row.
- Coverage is **computed** (`engine.sale_coverage`) from the stored lots against the house's
  stated lot count. The worker cannot simply claim "complete".
- `public.watch_notes` (`004_notes.sql`): Ham's Notes, one row per listing with a note. Only the signed-in owner can
  read or write it; the engine role has no access. On a database set up before Dec 25, 2026, run that one file on its
  own (the site shows how until it is there). Don't re-run SETUP.sql for it: that makes a new engine password.
- `engine.problems`: dead or blocked tasks, at-risk catalogues (<72h, incomplete), sources not covered.
- `engine.leads`: "maybe" items.
- Escalations: open catalogues are re-enumerated daily and again at 30d, 14d, 7d, 72h, 24h and 6h before close.
- Tiers: tier 1 authors (`003_tiers.sql`) get extra name searches daily, tier 2 every 3 days.
  Every catalogue lot is screened against **all** authors whatever their tier.

### Adding a source (Claude's job)
1. Run the **probe** workflow with the site's sales/listing URLs. Raw pages are saved to the `probes` branch.
2. Read them and write `sources/<name>.json` (format in `engine/sources.py`, keys in `engine/adapters.py`).
3. Commit. On the next run the settings are dry-run tested live. If they pass, the source is switched on.
   If not, it stays off with the reason in `gap_note`, and that shows as a coverage gap.

### Rules the code enforces
- robots.txt (RFC 9309) and crawl-delay are respected. 401/403/451 or a CAPTCHA page counts as **blocked**
  and is never bypassed, retried as complete, or hidden.
- Retries use exponential backoff capped at 1 hour. After 5 attempts a task is marked dead and shown in `engine.problems`.

### Settings (environment)
`MW_DB_PASSWORD`, `MW_LLM_API_KEY` (secrets); optional variables `MW_DB_HOST` (pooler host; found
automatically if empty), `MW_LLM_MODEL` (default `gemini-flash-latest`), `MW_LLM_BASE_URL` (any
OpenAI-compatible endpoint, e.g. a local Ollama), `MW_DATABASE_URL` (full override).

### Tests
`python -m pytest`. Pure logic tests always run. The end-to-end tests need
`MW_TEST_ADMIN_DSN` pointing at a scratch Postgres 16. They build a copy of the production
schema (`tests/stub_supabase.sql`), run `SETUP.sql`, simulate an auction site and an AI, and check:
- writeback that preserves stars, hides and first_found
- hidden-item de-duplication
- complete versus blocked catalogue coverage
- checkpoint and resume
- the engine role's lack of direct access to production tables

### Known gaps (shown, not hidden)
Login-gated platforms, Facebook Marketplace, private sales and image-only catalogues stay uncovered or
partly covered. eBay's APIs need separate approval. No source is switched on until a live dry run passes.

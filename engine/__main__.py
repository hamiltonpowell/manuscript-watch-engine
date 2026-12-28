"""python -m engine run | selftest | status | list-sources | probe URL [URL ...]"""
from __future__ import annotations

import json
import re
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit

from . import sources
from .db import DB, connect
from .fetch import Fetcher
from .settings import Settings


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cmd = argv[0] if argv else "run"
    s = Settings()

    if cmd == "alerts-check":
        # Read-only: sign in, count waiting emails, show what the parser would take from them.
        import httpx
        from . import alerts
        if not (s.alerts_email and s.alerts_password):
            print("ALERTS no inbox configured"); return 1
        try:
            box = alerts.Inbox(s.alerts_email, s.alerts_password)
        except Exception as e:  # noqa: BLE001
            print("ALERTS sign-in FAILED:", e); return 1
        uids = box.unprocessed()
        # Counts only: workflow logs of a public repository are visible to anyone.
        n_items = 0
        with httpx.Client(headers={"User-Agent": s.user_agent}) as c:
            for uid in uids[-10:]:
                _, lots = alerts.lots_from_message(box.fetch(uid), c)
                n_items += len(lots)
        print(f"ALERTS signed in OK; {len(uids)} emails waiting; {n_items} listing links in the latest 10")
        box.close()
        return 0

    if cmd == "probe":
        # Save raw pages so Claude can read a site's structure and write its settings.
        f = Fetcher(s.user_agent)
        out = Path("probes")
        out.mkdir(exist_ok=True)
        summary = []
        for i, url in enumerate(argv[1:]):
            if urlsplit(url).path.lower().endswith(".pdf"):
                # A catalogue: how it splits into items (openings only; this branch is public).
                from . import pdfread
                r = f.get_pdf(url, 5)
                info = {"url": url, "status": r.status, "code": r.code, "reason": r.reason, "bytes": len(r.data)}
                try:
                    pages = pdfread.read_pages(r.data) if r.ok else []
                    items = pdfread.split_items(pages)
                    info.update(pages=len(pages), pages_without_text=sum(len(p.strip()) < pdfread.MIN_PAGE_TEXT for p in pages),
                                items=[[i.number, i.page, i.price, " ".join(i.text.split())[:160]] for i in items])
                except pdfread.Unreadable as e:
                    info["reason"] = str(e)
                summary.append(info)
                continue
            if url.startswith("render:"):
                url = url[len("render:"):]
                r = f.get_rendered(url, 5, wait_ms=8000)
            else:
                r = f.get(url, 5)
            name = f"{urlsplit(url).netloc}-{i:02d}.html"
            if r.text:
                (out / name).write_text(r.text)
            summary.append({"url": url, "status": r.status, "code": r.code, "reason": r.reason,
                            "file": name if r.text else None, "bytes": len(r.text)})
        (out / "summary.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary, indent=2))
        return 0

    db = DB(connect(s))

    if cmd == "selftest":
        ok = True
        def check(label, fn):
            nonlocal ok
            try:
                print(f"PASS  {label}: {fn()}")
            except Exception as e:  # noqa: BLE001
                ok = False
                print(f"FAIL  {label}: {type(e).__name__}: {e}")
        check("config row", lambda: db.config()["tz"])
        check("authors", lambda: db.one("select count(*) n from engine.authors")["n"])
        check("sources (enabled/total)", lambda: db.one(
            "select count(*) filter (where enabled) || '/' || count(*) n from engine.sources")["n"])
        check("inventory readable via bridge (incl. hidden)", lambda: len(db.inventory()))
        def no_direct():
            try:
                db.q("select 1 from public.watch_manuscripts limit 1")
            except Exception:  # noqa: BLE001
                return "direct access correctly refused"
            raise AssertionError("engine role can read watch_manuscripts directly!")
        check("production tables protected", no_direct)
        if s.llm_api_key:
            from .classify import Classifier
            c = Classifier(s.llm_base_url, s.llm_api_key, s.llm_model, 0)
            check(f"AI ({s.llm_model})", lambda: c.classify(
                "Autograph letter signed by Charles Haddon Spurgeon to a deacon, 2 pages, 1879, "
                "written entirely in his hand.", True).verdict)
        else:
            ok = False
            print("FAIL  AI: MW_LLM_API_KEY not set")
        return 0 if ok else 1

    if cmd == "list-sources":
        for r in db.q("""select id, kind, name, base_url, enabled, gap_note from engine.sources
                         order by kind, name"""):
            print(f"SRC\t{r['id']}\t{r['kind']}\t{r['name']}\t{r['base_url'] or ''}\t"
                  f"{'ON' if r['enabled'] else 'off'}\t{r['gap_note'] or ''}")
        return 0

    if cmd == "status":
        q = db.q
        print("SOURCES", q("select count(*) filter (where enabled) on_, count(*) total from engine.sources"))
        print("LOTS", q("select stage, verdict, count(*) n from engine.lots group by 1,2 order by 1,2"))
        print("TASKS", q("select kind, state, outcome, count(*) n from engine.tasks group by 1,2,3 order by 1,2,3"))
        for r in q("select source, external_id, status, enumerated, stated_lot_count, unscreened, closes_at "
                   "from engine.sale_coverage order by closes_at nulls last"):
            print("SALE", r)
        for r in q("select kind, what, detail from engine.problems where kind <> 'source_not_covered' limit 40"):
            print("PROBLEM", r)
        for r in q("select source, title, why_uncertain, url from engine.leads limit 40"):
            print("LEAD", r)
        for r in q("select l.title, p.action, p.manuscript_id, l.screen_hits->'authors' as hits, "
                   "l.verdict_detail->>'author' as ai_author, l.verdict_detail->>'reason_code' as why, "
                   "l.verdict_detail->'quotes' as quotes from engine.publish_log p join engine.lots l on l.id = p.lot_id "
                   "order by p.at desc limit 20"):
            print("PUBLISHED", r)
        for r in db.inventory():
            if r["status"] == "verification_lead" or r["id"].startswith("mw-"):
                print("SITE", {k: r[k] for k in ("id", "author", "status", "hidden")})
        for r in q("select runner, started_at, ended_at, status, stats - 'plan' as stats from engine.runs "
                   "order by id desc limit 5"):
            print("RUN", r)
        return 0

    if cmd == "enrich":
        from .classify import Classifier
        from .runner import Context, enrich_published
        fetcher = Fetcher(s.user_agent)
        try:
            ctx = Context(db, s, fetcher, Classifier(s.llm_base_url, s.llm_api_key, s.llm_model,
                                                     s.llm_min_interval_s), 1e12, None)
            print(json.dumps(enrich_published(ctx), indent=2, default=str))
        finally:
            fetcher.close()
        return 0

    if cmd in ("restyle-starred", "restyle-all"):
        from .classify import Classifier
        from .runner import Context, restyle_existing
        fetcher = Fetcher(s.user_agent)
        try:
            ctx = Context(db, s, fetcher, Classifier(s.llm_base_url, s.llm_api_key, s.llm_model,
                                                     s.llm_min_interval_s), 1e12, None)
            res = restyle_existing(ctx, only_starred=(cmd == "restyle-starred"))
            for r in res:
                print("RESTYLED", json.dumps(r, default=str))
        finally:
            fetcher.close()
        return 0

    if cmd == "fix-links":
        # Old records copied from a dealer's test server ('dev.' addresses) point nowhere.
        # The site can't change listing_url, so the working address is stored beside it.
        import re as _re
        for inv in db.inventory():
            u = inv["listing_url"] or ""
            if _re.match(r"https?://dev\.", u):
                m = db.get_manuscript(inv["id"])
                fixed = _re.sub(r"^(https?://)dev\.", r"\1www.", u)
                db.publish({"id": m["id"], "author": m["author"], "description": m["description"],
                            "listing_url": m["listing_url"], "seller": m["seller"], "price": m["price"],
                            "closes_at": m["closes_at"], "status": None,
                            "evidence": {"listing_url_fixed": fixed}})
                print("FIXED", m["id"], u, "->", fixed)
        return 0

    if cmd.startswith("add-author:"):
        name, *rest = [x.strip() for x in cmd[11:].split("|")]
        tier = int(rest.pop()) if rest and rest[-1].isdigit() else 2
        if db.one("select 1 as x from engine.authors where lower(name) = lower(%s)", (name,)):
            print("AUTHOR exists", name)
        else:
            db.q("insert into engine.authors (name, aliases, tier) values (%s, %s, %s)", (name, rest, tier))
            print("AUTHOR added", name, rest, "tier", tier)
        return 0

    if cmd.startswith("add-alias:"):
        # add-alias:<exact author name>|<other spelling>|...  More spellings for an author already on the list.
        name, *more = [x.strip() for x in cmd[10:].split("|")]
        row = db.one("select id, aliases from engine.authors where lower(name) = lower(%s)", (name,))
        if not row:
            print("ALIAS no such author", name)
        else:
            have = list(row["aliases"] or [])
            have += [m for m in dict.fromkeys(more) if m and m not in have]
            db.q("update engine.authors set aliases = %s where id = %s", (have, row["id"]))
            print("ALIAS", name, have)
        return 0

    if cmd.startswith("mentions:"):
        # Read-only: every listing already read whose words contain this text, and what became of it.
        # Items typed or attached in dealers' emails are only counted, because these logs are public.
        words = " ".join(cmd[len("mentions:"):].split())
        if len(words) < 4:
            print("MENTIONS give at least four letters")
            return 0
        like = "%" + words.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        private = "(s.adapter = 'email' and l.external_id ~ '^(cat|tx)-')"
        where = "(l.title ilike %s or l.description ilike %s)"
        n = db.one(f"""select count(*) n, count(*) filter (where {private}) from_emails
                         from engine.lots l join engine.sources s on s.id = l.source_id where {where}""", (like, like))
        print("MENTIONS", words, dict(n))
        for r in db.q(f"""select s.name src, l.id, left(l.title, 140) t, l.price, l.availability, l.stage, l.verdict,
                                 l.verdict_detail->>'reason_code' why, l.first_seen::date seen, l.url,
                                 substring(l.description from greatest(1, position(lower(%s) in lower(l.description)) - 80) for 240) around
                            from engine.lots l join engine.sources s on s.id = l.source_id
                           where {where} and not {private} order by l.first_seen desc limit 80""", (words, like, like)):
            print("MENTION", {k: (str(v) if v is not None else None) for k, v in r.items()})
        return 0

    if cmd.startswith("catch-up:"):
        # catch-up:<exact author name>[;<another>...][|queue]
        # For an author added after listings were already read: which of
        # those listings the first filter would now send to the AI. Read-only, unless "|queue" is added: then the
        # ones never judged and not sold are queued for the AI. Emailed items are only counted (public logs).
        from collections import Counter
        from .screen import AuthorIndex, screen
        names, *rest = [x.strip() for x in cmd[len("catch-up:"):].split("|")]
        inv = {r["id"]: r for r in db.inventory()}
        for name in [n.strip() for n in names.split(";") if n.strip()]:
            a = db.one("select id, name, aliases from engine.authors where active and lower(name) = lower(%s)", (name,))
            if not a:
                print("CATCHUP no such author", name)
                continue
            index = AuthorIndex.build([(a["id"], a["name"], a["aliases"])])
            seen, queued = Counter(), 0
            word = "%" + a["name"].split()[-1] + "%"
            for l in db.q("""select l.id, l.source_id, s.name src, s.adapter, l.external_id, l.title, l.description, l.price,
                                    l.availability, l.stage, l.verdict, l.verdict_detail->>'reason_code' why, l.text_hash,
                                    l.url, l.manuscript_id
                               from engine.lots l join engine.sources s on s.id = l.source_id
                              where l.title ilike %s or l.description ilike %s order by l.id""", (word, word)):
                res = screen(f"{l['title'] or ''}\n{l['description'] or ''}", index)
                if not res.author_ids:
                    continue
                m = inv.get(l["manuscript_id"])
                place = "not on site" if not m else "hidden" if m["hidden"] else m["status"]
                wait = l["stage"] == "screened_out" and res.candidate and l["availability"] not in ("sold", "withdrawn")
                seen[("would go to the AI" if wait else "names him, no handwriting word" if not res.candidate
                      else "already judged " + str(l["verdict"]) if l["verdict"] else "sold or waiting", place)] += 1
                private = l["adapter"] == "email" and re.match(r"(cat|tx)-", l["external_id"])
                if private:
                    print("CATCHUP-MAIL", a["name"], "|", l["stage"], "|", l["verdict"], "|", l["why"], "|", place)
                elif wait or l["verdict"] or (res.candidate and l["availability"] in ("sold", "withdrawn")):
                    print("CATCHUP", a["name"], "|", l["src"], "|", l["id"], "|", (l["title"] or "")[:130], "|", l["price"], "|",
                          l["availability"], "|", l["stage"], "|", l["verdict"], "|", l["why"], "|",
                          place if place != "hidden" else "on site", "|", (l["url"] or "").split("?")[0])
                if wait and rest == ["queue"]:
                    db.set_screen(l["id"], "candidate", res.hits)
                    db.enqueue(f"classify:{l['id']}:{l['text_hash']}:catch-up", "classify", l["source_id"],
                               payload={"lot_id": l["id"]}, priority=30)
                    queued += 1
            print("CATCHUP-TOTAL", a["name"], {" / ".join(k): n for k, n in seen.items()}, "queued", queued)
        return 0

    if cmd.startswith("author:"):
        q = "%" + cmd[7:] + "%"
        for r in db.q("select name, aliases, tier, active from engine.authors where name ilike %s "
                      "or array_to_string(aliases, '|') ilike %s", (q, q)):
            print("AUTHOR", r)
        return 0

    if cmd.startswith("searches:"):
        # searches:<exact author name>[;<another>...]  Read-only: the author's latest searches by name, per source.
        for name in [n.strip() for n in cmd[len("searches:"):].split(";") if n.strip()]:
            for r in db.q("""select distinct on (s.name) s.name src, t.cycle_date::text as day, t.state, t.outcome,
                                    t.updated_at, left(coalesce(t.last_error, t.result::text), 140) info
                               from engine.tasks t join engine.sources s on s.id = t.source_id
                               join engine.authors a on a.id = t.author_id
                              where t.kind = 'name_search' and lower(a.name) = lower(%s)
                              order by s.name, t.cycle_date desc, t.id desc""", (name,)):
                print("SEARCH", name, dict(r))
        return 0

    if cmd.startswith("refresh-candidates:"):
        # Re-read the pages of lots waiting for a recheck, so the AI sees today's cleaned text.
        from .adapters import make_adapter
        name = cmd.split(":", 1)[1]
        f, n = Fetcher(s.user_agent), 0
        for l in db.q("""select l.id, l.url, l.source_id from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.name ilike %s and l.stage = 'candidate' and l.verdict is null""", (f"%{name}%",)):
            try:
                lot = make_adapter(db.source(l["source_id"]), f).detail_lot(l["url"])
                db.q("update engine.lots set description = %s, availability = %s where id = %s",
                     (lot.description, lot.availability, l["id"]))
                n += 1
            except Exception as e:  # noqa: BLE001
                print("REFRESH skip", l["id"], type(e).__name__)
        print("REFRESH", name, n)
        return 0

    if cmd == "sold-audit":
        # Read-only: for every source, how many lots were turned away as sold/withdrawn, and a
        # re-check of a sample of them with today's rules (seller's stock data, hidden labels removed).
        from .adapters import make_adapter
        rows = db.q("""select s.id sid, s.name, s.adapter,
                              count(*) filter (where l.availability in ('sold','withdrawn')) page_sold,
                              count(*) filter (where l.verdict_detail->>'reason_code' like 'listing %%') ai_sold,
                              count(*) total
                         from engine.lots l join engine.sources s on s.id = l.source_id
                        group by 1,2,3 order by 2""")
        f = Fetcher(s.user_agent)
        for r in rows:
            print("AUDIT", r["name"], "| lots", r["total"], "| page says sold", r["page_sold"],
                  "| AI says sold", r["ai_sold"])
            if not (r["page_sold"] or r["ai_sold"]) or r["adapter"] in (None, "email"):
                continue
            src = db.source(r["sid"])
            sample = db.q("""select id, url, availability, verdict_detail->>'reason_code' rc from engine.lots
                              where source_id = %s and (availability in ('sold','withdrawn')
                                    or verdict_detail->>'reason_code' like 'listing %%') and url is not null
                              order by random() limit 4""", (r["sid"],))
            for l in sample:
                try:
                    now = make_adapter(src, f).detail_lot(l["url"]).availability
                except Exception as e:  # noqa: BLE001
                    now = f"unreadable ({type(e).__name__})"
                print("   SAMPLE", l["id"], "| stored:", l["availability"], l["rc"], "| re-read now:", now, "|", l["url"][:120])
        return 0

    if cmd.startswith("reclassify-sold:"):
        # Lots the AI turned down only because it thought they were sold: check them again.
        name = cmd.split(":", 1)[1]
        rows = db.q("""update engine.lots l set stage = 'candidate', verdict = null
                         from engine.sources s
                        where s.id = l.source_id and s.name ilike %s and l.verdict = 'no'
                          and l.verdict_detail->>'reason_code' like 'listing %%'
                       returning l.id, l.text_hash, l.source_id""", (f"%{name}%",))
        for r in rows:
            db.enqueue(f"reclass:{r['id']}:{r['text_hash']}", "classify", r["source_id"],
                       payload={"lot_id": r["id"]}, priority=30)
        print("RECLASSIFY", len(rows))
        return 0

    if cmd.startswith("verify-sold:"):
        # Re-read every lot of a source that the AI turned down as sold. If the live page says it
        # is for sale, store the cleaned text and queue a fresh check.
        from .adapters import make_adapter
        name = cmd.split(":", 1)[1]
        f, really_sold, for_sale, unreadable = Fetcher(s.user_agent), 0, 0, 0
        for l in db.q("""select l.id, l.url, l.source_id, l.text_hash from engine.lots l
                           join engine.sources s on s.id = l.source_id
                          where s.name ilike %s and l.verdict_detail->>'reason_code' like 'listing %%'""",
                      (f"%{name}%",)):
            try:
                lot = make_adapter(db.source(l["source_id"]), f).detail_lot(l["url"])
            except Exception:  # noqa: BLE001
                unreadable += 1
                continue
            if lot.availability != "open":
                really_sold += 1
                db.q("update engine.lots set availability = %s where id = %s", (lot.availability, l["id"]))
                continue
            for_sale += 1
            db.q("""update engine.lots set description = %s, availability = 'open', stage = 'candidate',
                           verdict = null where id = %s""", (lot.description, l["id"]))
            db.enqueue(f"reclass2:{l['id']}", "classify", l["source_id"], payload={"lot_id": l["id"]}, priority=30)
            print("FORSALE", l["url"][:140])
        print(f"VERIFY {name}: really sold {really_sold}, for sale (queued for recheck) {for_sale}, unreadable {unreadable}")
        return 0

    if cmd == "sold-mismatch":
        # Read-only: lots the AI called sold while the page's own data says in stock.
        for r in db.q("""select s.name, count(*) n from engine.lots l join engine.sources s on s.id=l.source_id
                          where l.verdict_detail->>'reason_code' like 'listing %%' and l.availability = 'open'
                          group by 1 order by 2 desc"""):
            print("MISMATCH", r)
        return 0

    if cmd == "fix-images":
        # Add a photo to every listing on the site that has none. Only the photo changes.
        import time
        from .adapters import find_image, make_adapter
        f, t0, done, tried, why = Fetcher(s.user_agent), time.time(), 0, 0, {}
        srcs = {x["name"]: x for x in db.q("select * from engine.sources")}
        for r in db.inventory():
            if r.get("status") == "duplicate":
                continue
            m = db.get_manuscript(r["id"])
            ev = m.get("evidence") or {}
            if ev.get("image_url") or time.time() - t0 > 25 * 60:
                continue
            tried += 1
            url = ev.get("listing_url_fixed") or m["listing_url"]
            img = None
            hit = re.search(r"\[image: (\S+)\]", (ev.get("listing_text") or "") + (m.get("description") or ""))
            if not hit and url:             # the alert email that brought it may have carried a photo
                row = db.one("""select description from engine.lots where url = %s
                                 and description like %s order by id desc limit 1""", (url, "%[image: %"))
                hit = re.search(r"\[image: (\S+)\]", row["description"]) if row else None
            if hit:
                img = hit.group(1)
            elif url and url.startswith("http"):
                src = srcs.get(m.get("seller") or "")
                try:
                    if src and src.get("adapter") == "html":
                        img = make_adapter(src, f).detail_image(url)
                    else:
                        res = f.get(url, delay_s=4)
                        img = find_image(res.text, url) if res.ok else None
                        if not res.ok:
                            k = f"{urlsplit(url).netloc}: {res.status}"
                            why[k] = why.get(k, 0) + 1
                except Exception as e:  # noqa: BLE001
                    k = f"{urlsplit(url).netloc}: {type(e).__name__}"
                    why[k] = why.get(k, 0) + 1
            if img:
                db.publish({"id": m["id"], "author": m["author"], "description": m["description"],
                            "listing_url": m["listing_url"], "seller": m.get("seller"), "price": m.get("price"),
                            "closes_at": m.get("closes_at"), "status": None, "evidence": {"image_url": img}})
                done += 1
            elif url and not any(urlsplit(url).netloc in k for k in why):
                k = f"{urlsplit(url).netloc}: no photo on page"
                why[k] = why.get(k, 0) + 1
        print(f"IMAGES added {done} of {tried} listings without a photo")
        for k, v in sorted(why.items(), key=lambda kv: -kv[1]):
            print("IMAGES not found:", v, k)
        return 0

    if cmd == "inbox-sites":
        # Read-only: which websites the alert emails have brought listings from, and when last.
        for r in db.q("""select split_part(split_part(l.url, '://', 2), '/', 1) host, count(*) n,
                                max(l.first_seen) latest
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.name = 'Email alerts (saved searches)' group by 1 order by 3 desc limit 25"""):
            print("INBOX", r["host"], r["n"], r["latest"])
        return 0

    if cmd == "challenge-lots":
        # Read-only: "browser check" pages that were stored as if they were items, per source.
        for r in db.q("""select s.name, count(*) n, min(l.first_seen) first, max(l.last_seen) last
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where l.description ilike '%%JavaScript is disabled in your browser%%'
                             or l.title ilike 'Client Challenge%%' or l.description ilike '%%Client Challenge%%'
                          group by 1 order by 2 desc"""):
            print("CHALLENGE", r)
        return 0

    if cmd.startswith("try-source:"):
        # Changes nothing: the check a new sources/<file>.json gets, and, for PDF catalogues and auctions, how
        # the items read and which pass the first filter. Dealers' public listings only (these logs are public).
        from collections import Counter
        from .adapters import make_adapter
        from .screen import AuthorIndex, screen
        from .sources import dry_run
        spec = json.loads((Path("sources") / f"{cmd.split(':', 1)[1]}.json").read_text())
        added = json.loads(Path("sources/_registry_additions.json").read_text())
        kind = next((x["kind"] for x in added if x["name"] == spec["name"]), "dealer")
        src = {"id": 0, "name": spec["name"], "kind": kind, "adapter": spec.get("adapter", "html"),
               "adapter_config": spec["config"], "crawl_delay_s": spec.get("crawl_delay_s", 5)}
        f = Fetcher(s.user_agent)
        print("TRY", dry_run(src, f))
        a, lots = make_adapter(src, f), []
        if a.cfg.get("pdf_pages"):
            for url, name in a.pdf_links():
                got = a.pdf_lots(url, name)
                print("FILE", name, "|", url, "|", len(got), "items |", dict(Counter(x.availability for x in got)),
                      "|", sum(bool(x.price) for x in got), "with a price")
                lots += got
        elif a.cfg.get("sales_url"):
            sales = a.discover_sales()
            print("SALES", [(x.external_id, x.title, str(x.closes_at)[:10]) for x in sales])
            for x in sales:
                if a.cfg.get("try_sale") in (None, x.external_id):
                    cp, sale = {}, {"url": x.url, "external_id": x.external_id}
                    while cp is not None and len(lots) < 400:
                        page = a.fetch_page("sale", cp, sale=sale)
                        lots += page.lots
                        cp = {"page": page.number + 1, "next_url": page.next_url} if page.next_url else None
                    print("SALE", x.external_id, "|", len(lots), "lots of", page.stated_total)
                    break
        index = AuthorIndex.build([(r["id"], r["name"], r["aliases"]) for r in db.authors()])
        for x in lots:
            res = screen(x.text, index)
            print("ITEM", "PASS" if res.candidate else "-", x.availability, "|", x.price, "|", x.url, "|",
                  (x.title or x.description or "")[:110], "|", res.hits.get("rule") or "",
                  [v[0] for v in res.hits["authors"].values()][:3])
        return 0

    if cmd == "unread":
        # Read-only: per dealer with a known stock list, how much of it has ever been read.
        from . import health
        for r in health.unread(db, below=2):
            print("UNREAD", r["name"], "|", r["n"], "of", r["total"])
        from .runner import address_rank, likely_address
        from .screen import AuthorIndex
        index = AuthorIndex.build([(a["id"], a["name"], a["aliases"]) for a in db.authors()])
        for r in db.q("""select s.name, t.checkpoint->'todo' todo, coalesce(t.checkpoint->'done', '[]') done
                           from engine.tasks t join engine.sources s on s.id = t.source_id
                          where t.kind = 'sweep' and t.state in ('queued', 'leased') and t.checkpoint ? 'todo'
                          order by s.name"""):
            left = set(r["todo"]) - set(r["done"])
            print("LEFT", r["name"], "|", len(left), "items still to read in this pass,",
                  sum(likely_address(u, index) for u in left), "with a likely address, of them",
                  sum(address_rank(u, index) == 0 for u in left), "naming a listed author or handwriting (read first)")
        for r in health.stopped(db):
            print("STOPPED", r["name"], "|", r["why"][:160])
        return 0

    if cmd == "site-days":
        # Read-only: what was added on each day and which tab of the site it sits in, plus the top of the
        # main list in the site's own order. Counts and public listing details only (these logs are public).
        from collections import Counter
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        et, inv = ZoneInfo("America/New_York"), db.inventory()

        def tab(r):
            # Which tab the item belongs to, and whether it is still on it. Hidden ones are only ever counted.
            name = {"verification_lead": "leads", "filtered_out": "filtered", "duplicate": "duplicate"}.get(r["status"], "main")
            return name + (" (now in Hidden tab)" if r["hidden"] else "")
        def day(r):
            return r["first_found"].astimezone(et).date().isoformat() if r["first_found"] else "no date"
        days = {}
        for r in inv:
            days.setdefault(day(r), Counter())[tab(r)] += 1
        for d in sorted(days, reverse=True)[:15]:
            print("DAY", d, dict(days[d]))
        print("ALL", dict(Counter(tab(r) for r in inv)))
        recent = sorted(days, reverse=True)[1:7] if "no date" in days else sorted(days, reverse=True)[:6]
        by = Counter()
        for r in inv:
            if day(r) in recent:
                star = " starred" if (db.get_manuscript(r["id"]) or {}).get("starred") else ""
                by[(day(r), r["seller"] or "?", tab(r) + star)] += 1
        for k in sorted(by, reverse=True):
            print("BY", *k, by[k], sep=" | ")
        since = datetime.now(timezone.utc) - timedelta(days=8)
        oldest = datetime(1970, 1, 1, tzinfo=timezone.utc)
        order = sorted(inv, key=lambda r: r["first_found"] or oldest, reverse=True)
        for name in ("main", "leads", "filtered"):
            rows = [r for r in order if tab(r) == name]
            for i, r in enumerate(rows[:45]):
                if (r["first_found"] or oldest) < since and i >= 10:
                    break
                ev = (db.get_manuscript(r["id"]) or {}).get("evidence") or {}
                shown = ev.get("first_found_original") or (r["first_found"] and r["first_found"].isoformat())
                print("TOP", name, i + 1, "| added", r["first_found"].astimezone(et).strftime("%m-%d %H:%M") if r["first_found"] else None,
                      "| date shown", str(shown)[:10], "| lists", ev.get("lists"), "|", (r["author"] or "")[:45], "|",
                      (r["seller"] or "")[:35], "|", (ev.get("lead_reason") or "")[:60], "|", (r["listing_url"] or "").split("?")[0][:150])
        return 0

    if cmd == "inbox-outcomes":
        # Read-only: what became of the listings from alert emails in the last 7 days, per website,
        # including how many arrived with a title cut short ("Framed handwritten letter da...").
        for r in db.q("""select split_part(split_part(l.url, '://', 2), '/', 1) host, count(*) n,
                                count(*) filter (where l.title ~ '(\\.\\.\\.|\u2026)') cut_short,
                                count(*) filter (where l.stage = 'screened_out') first_filter_no,
                                count(*) filter (where l.stage = 'screened_out' and l.title ~ '(\\.\\.\\.|\u2026)') cut_and_first_filter_no,
                                count(*) filter (where l.verdict = 'no') ai_no,
                                count(*) filter (where l.verdict = 'maybe') maybe,
                                count(*) filter (where l.verdict = 'yes') yes
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.adapter = 'email' and l.first_seen > now() - interval '7 days'
                          group by 1 order by 2 desc limit 15"""):
            print("MAIL", dict(r))
        for r in db.q("""select l.verdict, l.verdict_detail->>'reason_code' why, count(*) n
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.adapter = 'email' and l.verdict is not null and l.first_seen > now() - interval '7 days'
                          group by 1, 2 order by 3 desc limit 15"""):
            print("MAILWHY", dict(r))
        for r in db.q("""select left(l.title, 70) t, length(l.description) len, l.stage, split_part(split_part(l.url, '://', 2), '/', 1) host
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.adapter = 'email' and l.first_seen > now() - interval '3 days'
                            and l.title ~ '(\\.\\.\\.|\u2026)' and split_part(split_part(l.url, '://', 2), '/', 1) ~ 'ebay|abebooks|liveauctioneers|invaluable'
                          order by random() limit 40"""):
            print("MAILCUT", dict(r))
        for r in db.q("""select l.verdict, left(l.title, 110) t, l.verdict_detail->>'author' who, l.url, l.classified_at,
                                (select max(p.action) from engine.publish_log p where p.lot_id = l.id) act
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.adapter = 'email' and l.verdict in ('yes', 'maybe') and l.classified_at > now() - interval '24 hours'
                          order by l.classified_at desc limit 15"""):
            print("MAILNEW", dict(r))
        return 0

    if cmd == "reread-titles":
        # eBay alert listings first read with a title cut short, last 30 days: screen them on the full title.
        from types import SimpleNamespace
        from . import titles
        from .screen import AuthorIndex
        ctx = SimpleNamespace(db=db, s=s, config=db.config(), stats={"lots_seen": 0, "new_lots": 0, "candidates": 0},
                              index=AuthorIndex.build([(a["id"], a["name"], a["aliases"]) for a in db.authors()]))
        print("REREAD", titles.reread(ctx, days=30))
        return 0

    if cmd == "revive-garbled":
        # Listings given up on because the AI's answer was broken JSON: screen them again.
        n = db.q("""update engine.tasks set state = 'queued', attempts = 0, not_before = now(),
                           lease_until = null, leased_by = null, updated_at = now()
                     where kind = 'classify' and state = 'dead' and last_error like '%%JSONDecodeError%%'
                 returning id""")
        print("REVIVED", len(n))
        return 0

    if cmd == "rule-cuts":
        # Read-only: genuine clergy handwriting turned away in the last 7 days only because Reformed writers
        # have written little about the writer (Hamilton's rule of Dec 21). Counts per day, then examples.
        where = """l.verdict = 'no' and l.verdict_detail->>'reason_code' like 'Reformed writers%%'
                   and l.verdict_detail->>'handwriting' = 'confirmed_author_hand'
                   and l.verdict_detail->>'writer_is_clergy' = 'yes'
                   and l.classified_at > now() - interval '7 days'"""
        for r in db.q(f"""select (l.classified_at at time zone 'America/New_York')::date d, count(*) n
                            from engine.lots l where {where} group by 1 order by 1"""):
            print("CUTDAY", r["d"], r["n"])
        for r in db.q(f"""select s.name src, l.verdict_detail->>'author' who, l.verdict_detail->>'reformed_writers_discuss' rw,
                                 left(l.title, 110) t, l.url from engine.lots l join engine.sources s on s.id = l.source_id
                           where {where} order by l.classified_at desc limit 40"""):
            print("CUTEX", dict(r))
        return 0

    if cmd == "queue":
        for r in db.q("""select kind, state, priority, count(*) n, min(not_before) oldest
                           from engine.tasks group by 1,2,3 order by 3,1,2"""):
            print("QUEUE", r)
        return 0

    if cmd.startswith("source-progress:"):
        name = cmd.split(":", 1)[1]
        for r in db.q("""select s.name, count(l.*) lots, max(l.last_seen) last_seen,
                                count(*) filter (where l.stage='screened_out') screened_out,
                                count(*) filter (where l.verdict is not null) classified,
                                count(*) filter (where l.availability in ('sold','withdrawn')) sold
                           from engine.sources s left join engine.lots l on l.source_id=s.id
                          where s.name ilike %s group by s.name""", (f"%{name}%",)):
            print("PROGRESS", r)
        for r in db.q("""select t.kind, t.state, t.attempts, t.last_error, t.checkpoint::text cp, t.updated_at
                           from engine.tasks t join engine.sources s on s.id=t.source_id
                          where s.name ilike %s order by t.updated_at desc limit 6""", (f"%{name}%",)):
            print("TASK", {k: (str(v)[:300] if v is not None else None) for k, v in r.items()})
        return 0

    if cmd.startswith("source-verdicts:"):
        # Read-only: every item of one dealer that passed the first filter, and what became of it.
        # Dealers' public listings only: never the inbox (these logs are public).
        name = cmd.split(":", 1)[1]
        for r in db.q("""select l.id, l.stage, l.verdict, l.availability, l.price, left(coalesce(l.title, l.description), 90) title,
                                l.verdict_detail->>'author' author, l.verdict_detail->>'reason' reason, l.manuscript_id, l.url
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.name = %s and s.adapter <> 'email'
                            and (l.stage <> 'screened_out' or l.screen_hits->>'rule' like 'not for sale%%')
                          order by l.verdict nulls last, l.availability, l.id""", (name,)):
            m = db.get_manuscript(r["manuscript_id"]) if r["manuscript_id"] else None
            where = "-" if not m else "LEADS" if m["status"] == "verification_lead" else "MAIN LIST" if m["status"] == \
                db.config()["status_new"] else str(m["status"])
            print("VERDICT", r["verdict"] or r["stage"], "|", r["availability"], "|", where, "|", r["title"], "|", r["author"],
                  "|", (r["reason"] or "")[:160], "|", r["price"], "|", r["url"])
        return 0

    if cmd == "merge-twins":
        # A dealer listed twice under one name becomes one again. Deletes nothing.
        from .sources import merge_twins
        for r in merge_twins(db) or ["none found"]:
            print("TWINS", r)
        return 0

    if cmd.startswith("resume:"):
        # Start a source's read again today after it stopped: a fresh stock list, nothing read twice.
        # Look first (probe) that the site is answering normally: never to push on against a refusal.
        print("RESUME", db.resume_sweep(cmd.split(":", 1)[1]))
        return 0

    if cmd.startswith("lot-url:"):
        # Read-only: what the engine did with one listing.
        frag = cmd[len("lot-url:"):].strip().split("?")[0].rstrip("/").split("/")[-1]
        for r in db.q("""select l.id, l.stage, l.verdict, l.availability, l.screen_hits, l.verdict_detail,
                                l.first_seen, l.url, s.name from engine.lots l join engine.sources s on s.id=l.source_id
                          where l.url like %s""", (f"%{frag}%",)):
            print("LOT", {k: (str(v)[:600] if v is not None else None) for k, v in r.items()})
        return 0

    if cmd.startswith("add-text:"):
        import json as _json
        from .runner import add_url
        d = _json.loads(cmd[len("add-text:"):])
        print("ADDURL", add_url(s, db, d["url"], d))
        return 0

    if cmd.startswith("add-url:"):
        from .runner import add_url
        print("ADDURL", add_url(s, db, cmd[len("add-url:"):].strip()))
        return 0

    if cmd == "price-sample":
        # Read-only spot check of prices on the site, to verify the price finder.
        rows = [r for r in db.inventory() if r.get("price") and r.get("status") != "duplicate"]
        for r in rows[:400]:
            print("PRICE", r.get("seller"), "|", r["price"], "|", (r.get("author") or "")[:40])
        return 0

    if cmd == "fix-prices":
        # Fill in missing prices on items already on the site, from their listing text or
        # listing page. Only the price changes; starred, hidden and everything else stay.
        import time
        from . import price as pricing
        f = Fetcher(s.user_agent)
        t0, done, tried, why = time.time(), 0, 0, {}
        for r in db.inventory():
            if r.get("status") == "duplicate" or (r.get("price") and re.search(r"\d", r["price"])):
                continue
            if time.time() - t0 > 40 * 60:
                why["time limit, rest next time"] = why.get("time limit, rest next time", 0) + 1
                continue
            tried += 1
            full = db.get_manuscript(r["id"])
            url = (full.get("evidence") or {}).get("listing_url_fixed") or full["listing_url"]
            p = pricing.from_text(full.get("description") or "")
            if not p and url:
                res = f.get(url, delay_s=5)
                p = pricing.from_html(res.text) if res.ok else None
                k = f"{urlsplit(url).netloc}: " + ("no price on page" if res.ok else res.status)
                if not p:
                    why[k] = why.get(k, 0) + 1
            elif not p:
                why["no link"] = why.get("no link", 0) + 1
            if p:
                db.publish({"id": full["id"], "author": full["author"], "description": full["description"],
                            "listing_url": full["listing_url"], "seller": full.get("seller"), "price": p,
                            "closes_at": full.get("closes_at"), "status": None,
                            "evidence": {"price_found": time.strftime("%Y-%m-%d")}})
                done += 1
        print(f"PRICES filled {done} of {tried} items without a price")
        for k, v in sorted(why.items(), key=lambda kv: -kv[1]):
            print("PRICES not found:", v, k)
        return 0

    if cmd.startswith("filter-reformed"):
        # Hamilton's test applied to items already on the site: have Reformed writers written about
        # this person? Items that fail get status "filtered_out" (the site moves them to their own tab).
        # Skipped: starred, hidden, on his lists, items he added himself. Starred/hidden never change.
        # "filter-reformed:dry" reports without changing anything.
        import time
        from .classify import Classifier, reformed_interest
        dry = cmd.endswith(":dry")
        clf = Classifier(s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_min_interval_s)
        t0, cache, kept, cut, skipped = time.time(), {}, 0, 0, 0
        for r in db.inventory():
            if time.time() - t0 > 24 * 60:
                print("FILTER stopped at time limit; run again to continue"); break
            if r.get("hidden") or r.get("status") in ("duplicate", "filtered_out"):
                continue
            m = db.get_manuscript(r["id"])
            ev = m.get("evidence") or {}
            if m.get("starred") or ev.get("lists") or "added by Hamilton" in json.dumps(ev) \
                    or ev.get("reformed_check"):
                skipped += 1
                continue
            who = (m.get("author") or "").strip()
            key = who.lower()
            if key not in cache:
                q = who + ("\n" + ev["author_bio"] if ev.get("author_bio") else "")
                try:
                    cache[key] = clf.notability(q)
                except Exception as e:  # noqa: BLE001
                    print("FILTER AI unavailable:", type(e).__name__); break
            out = cache[key]
            ok = reformed_interest(out)
            print("FILTER", "keep" if ok else "CUT", "|", who[:50], "|", out.get("reformed_writers_discuss"), "|", (m.get("seller") or "")[:30])
            if ok:
                kept += 1
            else:
                cut += 1
            if dry:
                continue
            db.publish({"id": m["id"], "author": m["author"], "description": m["description"],
                        "listing_url": m["listing_url"], "seller": m.get("seller"), "price": m.get("price"),
                        "closes_at": m.get("closes_at"), "status": None if ok else "filtered_out",
                        "evidence": {"reformed_check": {**out, "passed": ok}}})
        print("FILTER done: kept", kept, "filtered out", cut, "skipped (starred/on lists/your adds)", skipped)
        return 0

    if cmd.startswith("mail-check:"):
        # How many messages to or from a sender/domain are in the alerts mailbox (dates only: logs are public).
        import imaplib
        term = cmd.split(":", 1)[1].strip()
        im = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        im.login(s.alerts_email, s.alerts_password)
        im.select('"[Gmail]/All Mail"', readonly=True)
        for kind in ("to", "from"):
            typ, data = im.uid("SEARCH", "X-GM-RAW", f'"{kind}:{term}"')
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            dates = []
            for u in uids[-5:]:
                t, d = im.uid("FETCH", u, "(INTERNALDATE)")
                m = re.search(rb'INTERNALDATE "([^"]+)"', d[0] if isinstance(d[0], bytes) else d[0][0])
                dates.append(m.group(1).decode() if m else "?")
            print("MAILCHECK", kind, term, "count", len(uids), "latest", dates)
        im.logout()
        return 0

    if cmd == "send-wantlist":
        # Hamilton's want-list email, one copy per dealer, from the alerts address.
        # Skips anyone who already received it. Logs counts only (the logs are public).
        import imaplib, smtplib, time
        from email.message import EmailMessage
        subject = "Want list: handwritten manuscripts by Protestant ministers and theologians"
        root = Path(__file__).resolve().parent.parent / "wantlist"
        people = json.loads((root / "recipients.json").read_text())
        body = (root / "body.txt").read_text()
        im = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        im.login(s.alerts_email, s.alerts_password)
        im.select('"[Gmail]/Sent Mail"', readonly=True)
        sent = skipped = failed = 0
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(s.alerts_email, s.alerts_password)
            for p in people:
                typ, data = im.uid("SEARCH", "X-GM-RAW", f'"to:{p["email"]} subject:(Want list)"')
                if typ == "OK" and data and data[0]:
                    skipped += 1
                    continue
                msg = EmailMessage()
                msg["From"] = f"Hamilton Powell <{s.alerts_email}>"
                msg["To"] = p["email"]
                msg["Subject"] = subject
                msg.set_content(p["greeting"] + ",\n\n" + body)
                try:
                    smtp.send_message(msg)
                    sent += 1
                except Exception:  # noqa: BLE001
                    failed += 1
                time.sleep(3)
        im.logout()
        print("WANTLIST sent", sent, "already sent", skipped, "failed", failed, "of", len(people))
        return 0

    if cmd in ("mail-dry", "mail-read"):
        # Read the alerts mailbox now, outside the hourly run. mail-dry changes nothing and only counts.
        # COUNTS ONLY in the output: the logs are public.
        import time
        from .classify import Classifier
        from .mailread import read_mailbox
        from .runner import Context
        fetcher = Fetcher(s.user_agent)
        try:
            ctx = Context(db, s, fetcher, Classifier(s.llm_base_url, s.llm_api_key, s.llm_model, 1)
                          if s.llm_api_key else None, time.monotonic() + 24 * 60, None)
            print("MAILREAD", json.dumps(read_mailbox(ctx, dry=cmd == "mail-dry")))
        finally:
            fetcher.close()
        return 0

    if cmd == "screen-waiting":
        # Judge the items waiting for the AI now, instead of at the next hourly run. Counts only.
        import time
        from .classify import Classifier
        from .runner import AiPaused, Context, h_classify
        fetcher = Fetcher(s.user_agent)
        end = time.monotonic() + 24 * 60
        try:
            ctx = Context(db, s, fetcher, Classifier(s.llm_base_url, s.llm_api_key, s.llm_model, 1), end, None)
            for _ in range(500):
                t = db.one("""update engine.tasks set state = 'leased', attempts = attempts + 1, leased_by = 'screen-waiting',
                                     lease_until = now() + interval '15 minutes', updated_at = now()
                               where id = (select id from engine.tasks where kind = 'classify' and state = 'queued'
                                             and not_before <= now() order by priority, not_before, id
                                             for update skip locked limit 1) returning *""")
                if not t or time.monotonic() > end:
                    if t:
                        db.release(t["id"])
                    break
                try:
                    db.complete(t["id"], *h_classify(ctx, t))
                except AiPaused:
                    db.release(t["id"])
                    print("SCREENED stopped: the AI allowance is used up for now")
                    break
                except Exception as e:  # noqa: BLE001
                    db.fail(t["id"], f"{type(e).__name__}: {e}"[:500], retryable=True)
                    ctx.stats["failed"] += 1
        finally:
            fetcher.close()
        print("SCREENED", {k: ctx.stats[k] for k in ("classified", "yes", "maybe", "no", "inserted", "updated",
                                                      "verify_failed", "failed")})
        return 0

    if cmd == "mail-retag":
        from .mailread import retag
        from .runner import Context
        print("RETAG", json.dumps(retag(Context(db, s, None, None, 1e12, None))))
        return 0

    if cmd == "mail-finds":
        # Read-only, counts only: what became of items read from catalogues and from emails' own words.
        for r in db.q("""select left(l.external_id, 3) kind, l.stage, l.verdict, count(*) n, count(l.manuscript_id) on_site
                           from engine.lots l join engine.sources s on s.id = l.source_id where s.adapter = 'email'
                          group by 1, 2, 3 order by 1, 2, 3"""):
            print("MAILFINDS", dict(r))
        # Listings the earlier version took from dealers' answers by reading the want list they quote.
        for r in db.q("""select l.stage, l.verdict, count(*) n, count(l.manuscript_id) on_site
                           from engine.lots l join engine.sources s on s.id = l.source_id where s.adapter = 'email'
                            and l.description ~* 'private collector of original handwritten'
                          group by 1, 2 order by 1, 2"""):
            print("FROM-QUOTED-WANTLIST", dict(r))
        # Where the items read from catalogues and typed lists now sit on the site.
        inv, seats = {r["id"]: r for r in db.inventory()}, {}
        for r in db.q("""select distinct l.manuscript_id mid, l.verdict from engine.lots l join engine.sources s on s.id = l.source_id
                          where s.adapter = 'email' and l.external_id ~ '^(cat|tx)-' and l.manuscript_id is not null"""):
            m = inv.get(r["mid"])
            k = (m["status"] if m else "gone", "hidden" if m and m["hidden"] else "shown", "judged " + str(r["verdict"]))
            seats[k] = seats.get(k, 0) + 1
        for k, n in sorted(seats.items()):
            print("SITEROWS", *k, n)
        rows = db.inventory(mail=True)
        for st in sorted({r["status"] for r in rows}):
            print("MAILROWS", st, sum(r["status"] == st and not r["hidden"] for r in rows), "shown",
                  sum(r["status"] == st and r["hidden"] for r in rows), "put away")
        return 0

    if cmd == "recent-verdicts":
        # Why recent AI screenings came out as they did (public listing titles only).
        for r in db.q("""select verdict, coalesce(verdict_detail->>'reason_code', '?') as why, count(*) n
                         from engine.lots where classified_at > now() - interval '30 hours'
                         group by 1,2 order by 3 desc limit 25"""):
            print("WHY", dict(r))
        for r in db.q("""select s.name src, left(l.title,90) t, l.verdict_detail->>'reformed_writers_discuss' rw,
                                l.verdict_detail->>'handwriting' hw, l.verdict_detail->>'protestant_christian_author' pc
                         from engine.lots l join engine.sources s on s.id=l.source_id
                         where l.classified_at > now() - interval '30 hours'
                           and coalesce(l.verdict_detail->>'reason_code', '') like 'Reformed writers%%' limit 40"""):
            print("CUT", dict(r))
        return 0

    if cmd == "audit":
        # Per source, last 7 days: what was read, pre-screened, screened by AI, and published.
        for r in db.q("""select s.name, s.enabled,
                   count(l.*) filter (where l.first_seen > now() - interval '7 days') new_lots,
                   count(l.*) filter (where l.last_seen > now() - interval '7 days') seen,
                   count(l.*) filter (where l.stage in ('candidate','classified') and l.last_seen > now() - interval '7 days') cand,
                   count(l.*) filter (where l.verdict = 'yes' and l.last_seen > now() - interval '7 days') yes,
                   count(l.*) filter (where l.verdict = 'maybe' and l.last_seen > now() - interval '7 days') maybe,
                   count(l.*) filter (where l.manuscript_id is not null and l.last_seen > now() - interval '7 days') pub,
                   count(l.*) total
              from engine.sources s left join engine.lots l on l.source_id = s.id
             group by s.name, s.enabled order by seen desc"""):
            print("SRC", dict(r))
        for r in db.q("""select kind, outcome, count(*) n,
                   sum(coalesce((result->>'checked')::int, (result->>'lots')::int, 0)) lots
              from engine.tasks where updated_at > now() - interval '48 hours' and state in ('done','dead')
             group by 1,2 order by 1,2"""):
            print("TASK", dict(r))
        for r in db.q("""select kind, left(coalesce(last_error, result::text), 140) err, count(*) n
              from engine.tasks where updated_at > now() - interval '48 hours'
               and (state = 'dead' or outcome in ('blocked','failed'))
             group by 1,2 order by 3 desc limit 15"""):
            print("ERR", dict(r))
        return 0

    if cmd.startswith("source-tasks:"):
        ids = [int(x) for x in cmd.split(":", 1)[1].split(",")]
        for r in db.q("""select source_id, kind, state, outcome, updated_at, left(coalesce(last_error, result::text), 160) info
                           from engine.tasks where source_id = any(%s) and kind in ('sweep','discover_sales','enumerate_sale')
                          order by updated_at desc limit 30""", (ids,)):
            print("ST", dict(r))
        return 0

    if cmd == "false-negatives":
        # Rejected items whose title names a listed author AND looks handwritten: a sample to check by eye.
        for r in db.q("""select s.name src, left(l.title, 110) t, l.verdict_detail->>'reason_code' why, l.url
                           from engine.lots l join engine.sources s on s.id = l.source_id
                          where l.verdict = 'no' and l.classified_at > now() - interval '14 days'
                            and l.screen_hits->'authors' <> '{}'::jsonb
                            and l.title ~* '(autograph|\\mals\\M|\\mals\\.|letter signed|manuscript|holograph|in his hand|handwritten|sermon notes)'
                          order by l.classified_at desc limit 60"""):
            print("FN", dict(r))
        return 0

    if cmd == "recheck-sources":
        f = Fetcher(s.user_agent)
        for r in sources.sync(db, f, recheck_failed=True):
            print("CHECK", json.dumps({k: r.get(k) for k in ("source", "enabled", "result")}, default=str))
        f.close()
        return 0

    if cmd == "revive-ai-billing":
        # Screening tasks given up on because the AI account answered 402 (needs payment): put them
        # back in the queue. Touches only the task queue, never items, stars or the site.
        n = db.q("""update engine.tasks set state = 'queued', attempts = 0, not_before = now(),
                           lease_until = null, leased_by = null, updated_at = now()
                     where kind = 'classify' and state = 'dead' and last_error like '%%402 Payment Required%%'
                 returning id""")
        print("REVIVED", len(n))
        return 0

    if cmd == "ai-ping":
        # Is the AI screening key working? Prints only outcomes and timings, never the key.
        import time
        from .classify import Classifier, NOTABILITY
        clf = Classifier(s.llm_base_url, s.llm_api_key, s.llm_model, 0)
        for m in [s.llm_model or "gemini-flash-latest", "gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-2.5-flash-lite"]:
            t = time.monotonic()
            try:
                out = clf._ask("Charles Haddon Spurgeon (1834-1892), English Baptist preacher", m, system=NOTABILITY, prefix="PERSON:\n")
                print("AIPING", m, "ok", out.get("reformed_writers_discuss"), round(time.monotonic() - t, 1), "s")
            except Exception as e:  # noqa: BLE001
                print("AIPING", m, "failed", type(e).__name__, str(e)[:160], round(time.monotonic() - t, 1), "s")
        import httpx as _h, re as _re
        for m in ["gemini-flash-latest", "gemini-flash-lite-latest"]:
            r = _h.post(s.llm_base_url.rstrip("/") + "/chat/completions", timeout=45,
                        headers={"Authorization": f"Bearer {s.llm_api_key}"},
                        json={"model": m, "messages": [{"role": "user", "content": "Say OK"}]})
            txt = _re.sub(r"AIza[0-9A-Za-z_-]+", "[key]", r.text)
            print("AIRAW", m, r.status_code, " ".join(_re.findall(r'"(?:quotaMetric|quotaId|quotaValue|retryDelay|message)":\s*"[^"]{0,140}"', txt))[:600])
        return 0

    if cmd == "unpause-screening":
        n = db.q("update engine.tasks set not_before = now() where kind = 'classify' and state = 'queued' and not_before > now() returning id")
        print("UNPAUSED", len(n))
        return 0

    if cmd == "notes-check":
        # Read-only: is the table for Ham's Notes there, and closed to everyone but the signed-in owner?
        # Yes/no answers only. The engine cannot read a note, and this asserts that it can't.
        r = db.one("select to_regclass('public.watch_notes') is not null as there")
        if r["there"]:
            r |= db.one("""select c.relrowsecurity as rows_protected,
                       has_table_privilege('authenticated', c.oid, 'SELECT')
                         and has_table_privilege('authenticated', c.oid, 'INSERT')
                         and has_table_privilege('authenticated', c.oid, 'UPDATE') as owner_can_save,
                       has_table_privilege('anon', c.oid, 'SELECT') as strangers_can_read,
                       has_table_privilege(c.oid, 'SELECT') as engine_can_read,
                       (select count(*) from pg_policies where schemaname = 'public'
                                                           and tablename = 'watch_notes') as rules,
                       pg_stat_get_tuples_inserted(c.oid) as notes_started,   -- counters only, never the notes
                       pg_stat_get_tuples_updated(c.oid) as later_saves
                  from pg_class c where c.oid = 'public.watch_notes'::regclass""")
        print("NOTES", json.dumps(r))
        return 0

    if cmd == "mark-dupes":
        # Same item listed twice by one seller in two languages: keep the English page,
        # mark the other copy "duplicate" (the site leaves duplicates out). Starred/hidden untouched.
        inv = db.inventory()
        urls = {(r.get("listing_url") or "").rstrip("/"): r for r in inv}
        n = 0
        for r in inv:
            u = (r.get("listing_url") or "").rstrip("/")
            m = re.match(r"(https?://[^/]+)/[a-z]{2}(/item/[a-z0-9]+)_[a-z]{2}$", u)
            if not m or r.get("status") == "duplicate" or m.group(1) + m.group(2) not in urls:
                continue
            full = db.get_manuscript(r["id"])
            db.publish({"id": full["id"], "author": full["author"], "description": full["description"],
                        "listing_url": full["listing_url"], "seller": full.get("seller"),
                        "price": full.get("price"), "closes_at": full.get("closes_at"),
                        "status": "duplicate", "evidence": {"duplicate_of": m.group(1) + m.group(2) + "/"}})
            n += 1
        print("DUPES marked", n)
        return 0

    if cmd.startswith("show:"):
        m = db.get_manuscript(cmd[5:])
        print("SHOW", json.dumps({k: m[k] for k in ("id", "author", "listing_url", "seller", "price", "description")}
                                 if m else None, default=str))
        return 0

    if cmd == "run":
        import faulthandler, signal, sys as _sys
        from .runner import run, TimeUp
        budget_s = int(s.time_budget_min * 60)
        # If anything hangs, write where (for diagnosis) and stop cleanly before GitHub cancels the job.
        faulthandler.dump_traceback_later(budget_s + 30, exit=False, file=_sys.stderr)
        def _overrun(*_):
            raise TimeUp()
        signal.signal(signal.SIGALRM, _overrun)
        signal.alarm(budget_s + 60)
        fetcher = Fetcher(s.user_agent)
        try:
            report = sources.sync(db, fetcher)
            if report:
                print("SOURCE SETTINGS:", json.dumps(report, indent=2, default=str))
            stats = run(s, db, fetcher)
        finally:
            fetcher.close()
        print(json.dumps(stats, indent=2, default=str))
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

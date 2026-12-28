"""Source settings live as JSON files in the repo's sources/ folder (written by
Claude). At the start of each run they are loaded into engine.sources and
checked with a live dry run. A source is switched on ONLY if the dry run
passes; otherwise it stays off and the reason is shown as a coverage gap.

File format (sources/<anything>.json):
{
  "name": "Exact target name from your registry",   (or "legacy_target_id": 123)
  "adapter": "html",
  "crawl_delay_s": 5,
  "supports_search": false,
  "config": { ...adapter_config, see adapters.py... },
  "gap_note": "optional: what this source cannot cover (e.g. image-only lots)"
}
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from psycopg.types.json import Jsonb

from .adapters import AdapterError, Blocked, Retry, make_adapter
from .db import DB
from .fetch import Fetcher

log = logging.getLogger("engine.sources")


def dry_run(source: dict, fetcher: Fetcher) -> tuple[bool, str, dict]:
    """Exercise the adapter against the live site without storing anything."""
    a = make_adapter(source, fetcher)
    info: dict = {}
    try:
        if source["kind"] == "auction" and a.cfg.get("sales_url"):
            sales = a.discover_sales()
            info["sales_found"] = len(sales)
            if not sales:
                return False, "no catalogues found on sales page", info
            first = sales[0]
            page = a.fetch_page("sale", {}, sale={"url": first.url, "external_id": first.external_id})
            info.update(first_sale=first.url, lots_on_first_page=len(page.lots),
                        stated_total=page.stated_total, sample=[l.title for l in page.lots[:3]])
            if not page.lots:
                return False, "first catalogue page had no lots", info
            if page.stated_total is None:
                info["warning"] = "lot count not found: catalogues can never be marked complete"
        elif a.cfg.get("pdf_pages"):
            links = a.pdf_links()
            info["files"] = len(links)
            if not links:
                return False, "no PDF catalogues found", info
            lots = a.pdf_lots(*links[0])
            info.update(items_in_first_file=len(lots), sample=[l.title for l in lots[:3]])
            return (True, "dry run passed", info) if lots else (False, "the first catalogue had no items", info)
        elif a.cfg.get("sitemap_urls") or a.cfg.get("sitemap_index"):
            entries = a.sitemap_entries(limit_files=8, first_nonempty=True)   # a sample is enough
            info["sitemap_items_in_first_file"] = len(entries)
            if not entries:
                return False, "sitemap listed no item pages", info
            try:
                lot = a.detail_lot(entries[-1][0])
            except (Retry, AdapterError) as e:
                if "429" in str(e):     # the site lists its stock but asks us to slow down: the sweep
                    info["note"] = "item page rate-limited during the check; stock will be read slowly"
                    return True, "dry run passed (sitemap read; item page rate-limited)", info
                raise
            info["sample"] = [lot.title, (lot.description or "")[:120]]
            if not lot.title or not lot.description:
                return False, "item page title/description not found", info
            return True, "dry run passed", info
        else:
            page = a.fetch_page("sweep" if a.cfg.get("sweep_url") else "search", {}, query=(a.cfg.get("sweep_queries") or ["sermon"])[0])
            info.update(items_on_first_page=len(page.lots), sample=[l.title for l in page.lots[:3]])
            if not page.lots:
                return False, "first listing page had no items", info
        ids = [l.external_id for l in page.lots]
        if len(set(ids)) != len(ids):
            return False, "duplicate lot IDs on one page — id regex is wrong", info
        return True, "dry run passed", info
    except Blocked as e:
        return False, f"blocked: {e}", info
    except (Retry, AdapterError) as e:
        return False, f"error: {e}", info


def add_new_sources(db: DB, folder: str | Path = "sources") -> int:
    """Sources the collector added beyond the original registry (sources/_registry_additions.json)."""
    p = Path(folder) / "_registry_additions.json"
    if not p.exists():
        return 0
    n = 0
    # The four workers start together: without the lock two of them can add the same dealer (Dec 28: it did).
    with db.conn.transaction():
        db.q("select pg_advisory_xact_lock(424243)")
        for s in json.loads(p.read_text()):
            if not db.one("select 1 as x from engine.sources where lower(name) = lower(%s)", (s["name"],)):
                db.q("insert into engine.sources (name, kind, base_url, gap_note) values (%s, %s, %s, %s)",
                     (s["name"], s["kind"], s.get("base_url"), "added Dec 2026; settings not written yet"))
                n += 1
    return n


TWIN_NOTE = "second entry of the same dealer, switched off; everything is read under the first"


def merge_twins(db: DB) -> list[dict]:
    """A dealer listed twice under one name: keep the older entry, move what the second one read over to it, and
    switch the second off. Nothing is deleted, and nothing on the site changes: an item's id there is made from the
    dealer's name, so it is the same under either entry."""
    out = []
    for t in db.q("""select b.id as twin, min(a.id) as keep, b.name from engine.sources b join engine.sources a
                       on lower(a.name) = lower(b.name) and a.kind = b.kind and a.id < b.id
                      group by b.id, b.name order by b.id"""):
        with db.conn.transaction():
            db.q("update engine.sources set enabled = false, gap_note = %s where id = %s", (TWIN_NOTE, t["twin"]))
            closed = db.q("""update engine.tasks set state = 'done', outcome = 'partial', updated_at = now(),
                                    result = '{"superseded": "second entry of the same dealer"}'::jsonb
                              where source_id = %s and state = 'queued' and kind <> 'classify' returning id""", (t["twin"],))
            # Read under both: the copy that reached the site is the one that must go on being followed.
            both = db.q("""update engine.lots k set verdict = w.verdict, verdict_detail = w.verdict_detail, stage = w.stage,
                                  manuscript_id = w.manuscript_id
                             from engine.lots w
                            where k.source_id = %s and w.source_id = %s and k.external_id = w.external_id
                              and k.manuscript_id is null and w.manuscript_id is not null returning k.id""",
                        (t["keep"], t["twin"]))
            moved = db.q("""update engine.lots w set source_id = %s where source_id = %s and not exists (
                              select 1 from engine.lots k where k.source_id = %s and k.external_id = w.external_id)
                            returning id""", (t["keep"], t["twin"], t["keep"]))
        out.append({"dealer": t["name"], "kept": t["keep"], "switched_off": t["twin"], "reads_closed": len(closed),
                    "items_moved": len(moved), "finds_kept": len(both)})
    return out


def sync(db: DB, fetcher: Fetcher, folder: str | Path = "sources", budget_s: float = 600, recheck_failed: bool = False) -> list[dict]:
    report = [{"added_sources": n} for n in [add_new_sources(db, folder)] if n]
    import time as _t
    start = _t.monotonic()
    for path in sorted(Path(folder).glob("*.json")):
        if path.name.startswith("_"):
            continue
        if _t.monotonic() - start > budget_s:
            report.append({"note": "source checks paused for this run; the rest are checked next run"})
            break
        raw = path.read_text()
        spec = json.loads(raw)
        h = hashlib.sha1(raw.encode()).hexdigest()
        if "legacy_target_id" in spec:
            src = db.one("select * from engine.sources where legacy_target_id = %s order by id", (spec["legacy_target_id"],))
        else:
            src = db.one("select * from engine.sources where lower(name) = lower(%s) order by id limit 1", (spec["name"],))
        if not src:
            report.append({"file": path.name, "result": "no matching source in registry"})
            continue
        # Unchanged settings are not re-checked, except sources that failed their check: those are
        # retried every 6 hours, since many failures are temporary (a site refusing for a while).
        retry_failed = (not src["enabled"] and (src.get("gap_note") or "").startswith("adapter not verified")
                        and (recheck_failed or _t.gmtime().tm_hour % 6 == 0))
        if src["config_hash"] == h and not retry_failed:
            continue
        candidate = {**src, "adapter": spec.get("adapter", "html"), "adapter_config": spec.get("config", {}),
                     "crawl_delay_s": spec.get("crawl_delay_s", src["crawl_delay_s"])}
        ok, why, info = dry_run(candidate, fetcher)
        db.q("""update engine.sources set adapter = %s, adapter_config = %s, crawl_delay_s = %s,
                  supports_search = %s, config_hash = %s, verified_note = %s,
                  verified_at = case when %s then now() else verified_at end,
                  enabled = %s, gap_note = %s where id = %s""",
             (candidate["adapter"], Jsonb(candidate["adapter_config"]), candidate["crawl_delay_s"],
              bool(spec.get("supports_search")), h, json.dumps({"result": why, **info}, default=str)[:4000],
              ok, ok, spec.get("gap_note") if ok else f"adapter not verified: {why}", src["id"]))
        report.append({"file": path.name, "source": src["name"], "enabled": ok, "result": why, **info})
        log.warning("source %s: %s (%s)", src["name"], "ENABLED" if ok else "left off", why)
    return report

"""One hourly run: plan the day's work, then lease tasks until the time budget
is used. Every page is checkpointed, so an interrupted run resumes where it
stopped. Outcomes are explicit: complete / partial / blocked."""
from __future__ import annotations

import logging
import re
import time
import traceback
from collections import deque
from datetime import datetime, timezone

from . import alerts
from . import price as pricing
from .adapters import AdapterError, Blocked, HtmlAdapter, Lot, Retry, make_adapter
from .classify import AiBillingProblem, Classifier, QuotaExhausted, RateLimited
from .db import DB
from .dedupe import find_match, one_item_url, manuscript_id, text_hash
from .fetch import Fetcher
from .lists import lists_for
from .screen import AuthorIndex, fold, screen, whole_name_ids
from .settings import Settings

log = logging.getLogger("engine.run")


class SliceUp(Exception):
    """This task has had its turn; it goes to the back of the line with its progress kept."""


class TimeUp(Exception):
    pass


class ComeBackLater(Exception):
    """The site keeps saying 'slow down': leave it alone for `minutes`. Progress is kept and it is
    not counted as a failed attempt, so a slow dealer is never given up on for the day."""

    def __init__(self, reason: str, minutes: int = 45):
        super().__init__(reason)
        self.minutes = minutes


class AiPaused(Exception):
    """AI allowance used up: hand the item back untouched, to be tried again after `minutes`."""

    def __init__(self, minutes: int = 120):
        super().__init__(f"AI paused for {minutes} minutes")
        self.minutes = minutes


AI_QUOTA_PAUSE_S = 20 * 60      # a "daily limit" answer: pause screening briefly, then try one item again


class Context:
    def __init__(self, db: DB, settings: Settings, fetcher: Fetcher, classifier: Classifier | None,
                 deadline: float, run_id: int):
        self.db, self.s, self.fetcher, self.classifier = db, settings, fetcher, classifier
        self.deadline, self.run_id = deadline, run_id
        self.stats = {"tasks": 0, "complete": 0, "partial": 0, "blocked": 0, "failed": 0, "released": 0,
                      "lots_seen": 0, "new_lots": 0, "candidates": 0, "classified": 0,
                      "yes": 0, "maybe": 0, "no": 0, "inserted": 0, "updated": 0, "verify_failed": 0}
        a = db.authors()
        self.authors = {r["id"]: r for r in a}
        self.index = AuthorIndex.build([(r["id"], r["name"], r["aliases"]) for r in a])
        self._inventory = None
        self.config = db.config()
        self.ai_exhausted = False       # billing problem: no more AI for this run
        self.ai_paused_until = 0.0      # quota answer: no AI until this time.monotonic()
        self.task_deadline = None       # per-task time slice, so one big source can't hog every run

    def check_time(self, reserve_s: float = 120):
        if time.monotonic() > self.deadline - reserve_s:
            raise TimeUp()
        if self.task_deadline and time.monotonic() > self.task_deadline:
            raise SliceUp()

    @property
    def inventory(self):
        if self._inventory is None:
            self._inventory = self.db.inventory()
        return self._inventory


# --------------------------------------------------------------------------
# Lot intake: store + screen every lot on a page
# --------------------------------------------------------------------------
def intake(ctx: Context, source: dict, sale_id: int | None, lots) -> int:
    n = 0
    for lot in lots:
        th = text_hash(lot.title, lot.description)
        row = ctx.db.upsert_lot(source["id"], sale_id, lot, th)
        ctx.stats["lots_seen"] += 1
        ctx.stats["new_lots"] += int(row["inserted"])
        if row["stage"] == "seen" and lot.availability in ("sold", "withdrawn"):
            ctx.db.set_screen(row["id"], "screened_out", {"rule": f"not for sale ({lot.availability})"})
        elif row["stage"] == "seen" or back_in_stock(ctx, source, row, lot):
            res = screen(lot.text, ctx.index)
            ctx.db.set_screen(row["id"], res.stage, res.hits)
            if res.candidate:
                ctx.stats["candidates"] += 1
                ctx.db.enqueue(f"classify:{row['id']}:{th}", "classify", source["id"],
                               payload={"lot_id": row["id"]}, priority=30)
        # A published item that is now sold/withdrawn gets its listing refreshed.
        if row["manuscript_id"] and lot.availability in ("sold", "withdrawn") and ctx.config.get("status_closed"):
            cur = ctx.db.get_manuscript(row["manuscript_id"])
            if cur and cur["status"] != ctx.config["status_closed"]:
                ctx.db.publish({"id": cur["id"], "author": cur["author"], "description": cur["description"],
                                "listing_url": cur["listing_url"], "price": lot.price or cur["price"] or pricing.from_text(lot.description or ""),
                                "closes_at": lot.closes_at or cur["closes_at"],
                                "status": ctx.config["status_closed"],
                                "evidence": {"engine_availability": lot.availability}})
        n += 1
    return n


def back_in_stock(ctx: Context, source: dict, row: dict, lot) -> bool:
    """An item that was sold out when first read, so was never judged, and is for sale now.
    Only for shops read in full every day (config "reread_all")."""
    if (row["inserted"] or row["stage"] != "screened_out" or lot.availability != "open"
            or not (source.get("adapter_config") or {}).get("reread_all")):
        return False
    hits = ctx.db.lot(row["id"])["screen_hits"] or {}
    return str(hits.get("rule") or "").startswith("not for sale")


def walk_pages(ctx: Context, task: dict, adapter, mode: str, sale: dict | None = None,
               query: str | None = None, sale_id: int | None = None,
               start_cp: dict | None = None, cp_extra: dict | None = None) -> dict:
    """Page through a listing with checkpoints. Returns counts and whether the end was reached."""
    cp = dict(task["checkpoint"] or {}) if start_cp is None else dict(start_cp)
    seen_ids: set[str] = set(cp.get("ids", []))
    stated = cp.get("stated")
    max_pages = int(adapter.cfg.get("max_pages", 300))
    use_numbers = adapter.has_page_param(mode)
    reached_end = False
    while True:
        ctx.check_time()
        page = adapter.fetch_page(mode, cp, sale=sale, query=query)
        stated = page.stated_total or stated
        if sale_id and page.sale_closes_at:
            ctx.db.q("update engine.sales set closes_at = %s where id = %s", (page.sale_closes_at, sale_id))
        if adapter.cfg.get("lot_closes_with_sale"):
            for l in page.lots:
                l.closes_at = l.closes_at or page.sale_closes_at or (sale or {}).get("closes_at")
        new = [l for l in page.lots if l.external_id not in seen_ids]
        intake(ctx, ctx.db.source(task["source_id"]), sale_id, new)
        seen_ids.update(l.external_id for l in page.lots)
        if use_numbers:
            done = not page.lots or not new
            cp = {"page": page.number + 1, "next_url": None}
        else:
            done = not page.next_url
            cp = {"page": page.number + 1, "next_url": page.next_url}
        cp.update({"ids": sorted(seen_ids), "stated": stated})
        ctx.db.checkpoint(task["id"], {**cp, **(cp_extra or {})})
        if done:
            reached_end = True
            break
        if page.number >= max_pages:
            break
    return {"checked": len(seen_ids), "total": stated, "reached_end": reached_end}


# --------------------------------------------------------------------------
# Task handlers -> (outcome, result)
# --------------------------------------------------------------------------
def h_discover_sales(ctx, task):
    src = ctx.db.source(task["source_id"])
    adapter = make_adapter(src, ctx.fetcher)
    if not adapter.cfg.get("sales_url") and (adapter.cfg.get("sweep_url") or adapter.cfg.get("sweep_queries")
                                             or adapter.cfg.get("sitemap_index") or adapter.cfg.get("sitemap_urls")):
        return h_sweep(ctx, task)   # houses best read as one 'all open lots' listing
    sales = adapter.discover_sales()
    if sales and adapter.cfg.get("sales_close_regex"):
        # The house leaves its last auction up until the next one: nothing in it is for sale any more.
        now = datetime.now(timezone.utc)
        still = [s for s in sales if not s.closes_at or s.closes_at > now]
        if not still:
            return "complete", {"checked": 0, "total": 0, "note": f"no auction open; the last one listed "
                                                                 f"began {sales[0].closes_at:%b %d, %Y}"}
        sales = still
    new = 0
    for s in sales:
        sid, inserted = ctx.db.upsert_sale(src["id"], s)
        new += int(inserted)
        ctx.db.enqueue(f"enum:{sid}:{task['cycle_date']}", "enumerate_sale", src["id"], sale_id=sid, priority=40)
    if not sales:
        return "partial", {"checked": 0, "reason": "no catalogues found on the sales page — adapter may need repair"}
    return "complete", {"checked": len(sales), "total": len(sales), "new_sales": new}


def h_enumerate_sale(ctx, task):
    src = ctx.db.source(task["source_id"])
    sale = ctx.db.sale(task["sale_id"])
    adapter = make_adapter(src, ctx.fetcher)
    try:
        r = walk_pages(ctx, task, adapter, "sale", sale=sale, sale_id=sale["id"])
    except Blocked as e:
        ctx.db.set_sale_enum(sale["id"], "blocked", str(e))
        raise
    stated, checked = r["total"], r["checked"]
    if r["reached_end"] and stated is not None and checked >= stated:
        ctx.db.set_sale_enum(sale["id"], "complete", None, stated)
        return "complete", r
    why = ("house did not state a lot count" if stated is None else
           f"enumerated {checked} of {stated} stated lots" if checked < stated else
           "did not reach the last page")
    ctx.db.set_sale_enum(sale["id"], "partial", why, stated)
    return "partial", {**r, "reason": why}


REFUSALS_IN_A_ROW = 12     # shared-platform dealers: this many refusals in a row ends the turn
RELIST_AFTER_S = 20 * 3600 # ... and their stock list is read again daily, so new items go to the front
SITEMAP_CP_EVERY = 25     # sitemap files read between progress saves (each save also renews the task's lease)


def _list_sitemap(ctx, task, adapter, cp: dict) -> list:
    """All item pages in the dealer's sitemaps. Read a few files at a time with progress saved,
    so a dealer with hundreds of sitemap files (INLIBRIS has 300+) is listed across several
    turns instead of starting over each time, and the task's lease never runs out mid-listing."""
    files = cp.get("sm_files") or adapter.sitemap_files()
    got = cp.get("sm_got") or []
    i = int(cp.get("sm_next") or 0)

    def save():
        cp.update(sm_files=files, sm_got=got, sm_next=i)
        ctx.db.checkpoint(task["id"], cp)

    try:
        while i < len(files):
            ctx.check_time()
            got.extend([u, m] for u, m in adapter.sitemap_file_entries(files[i]))
            i += 1
            if i % SITEMAP_CP_EVERY == 0:
                save()
    except (SliceUp, TimeUp):
        save()
        raise
    return got


def address_rank(url: str, index: AuthorIndex) -> int:
    """How likely an item's web address makes it: 0 = names a listed author or says it is handwritten,
    1 = only says "signed" (at Raptis that is more than half the stock, nearly all printed books), 2 = neither."""
    if (re.search(r"autograph|manuscript|letter|sermon|holograph|diary|handwritten", url, re.I)
            or screen(url.replace("-", " ").replace("_", " ").replace("/", " "), index).author_ids):
        return 0
    return 1 if re.search(r"signed", url, re.I) else 2


def likely_address(url: str, index: AuthorIndex) -> bool:
    """Does the item's web address already name a listed author or use a manuscript word?"""
    return address_rank(url, index) < 2


def sitemap_sweep(ctx, task, src, adapter):
    cp = dict(task["checkpoint"] or {})
    shared = bool(adapter.cfg.get("platform"))
    newest = bool(adapter.cfg.get("newest_first"))
    if (shared or newest) and "todo" in cp and time.time() - cp.get("listed_at", 0) > RELIST_AFTER_S:
        cp = {}                     # nothing is lost: items already read are known from engine.lots
    if "todo" not in cp:
        entries = _list_sitemap(ctx, task, adapter, cp)
        if not entries:
            return "partial", {"checked": 0, "reason": "sitemap listed no item pages — settings may need repair"}
        known = {r["external_id"]: r["last_seen"] for r in ctx.db.q(
            "select external_id, last_seen from engine.lots where source_id = %s", (src["id"],))}
        id_re = re.compile(adapter.cfg.get("lot_id_regex", r"(.+)"))
        todo, changed_on = [], {}
        for url, mod in entries:
            m = id_re.search(url)
            lid = m.group(1) if m else url
            seen = known.get(lid)
            changed = adapter.cfg.get("reread_all") or (
                mod and seen and adapter_date(mod) and adapter_date(mod) > seen)
            if seen is None or changed:
                todo.append(url)
                changed_on[url] = mod or ""
        if newest:                  # last changed first (the site's own dates, YYYY-MM-DD...)
            todo.sort(key=changed_on.get, reverse=True)
        if shared:                  # newest stock first (their item numbers only go up)
            todo.sort(key=lambda u: int("".join(re.findall(r"\d+", (id_re.search(u) or [""])[0])) or 0), reverse=True)
        # Read the items whose web address already hints at a match first (author name or manuscript word).
        rank = {u: address_rank(u, ctx.index) for u in todo}
        todo.sort(key=rank.get)
        cp = {"todo": todo, "total": len(entries), "done": cp.get("done", []), "listed_at": time.time(),
              "likely": sum(r == 0 for r in rank.values())}      # the first `likely` items of todo
        ctx.db.checkpoint(task["id"], cp)
    todo, total = cp["todo"], cp["total"]
    done = set(cp.get("done", []))

    def save():
        cp["done"] = sorted(done)
        if "likely" in cp:
            cp["likely_left"] = sum(u not in done for u in todo[:cp["likely"]])
        ctx.db.checkpoint(task["id"], cp)

    try:
        queue = deque(u for u in todo if u not in done)
        i, refused = -1, 0
        while queue:
            ctx.check_time()
            url = queue.popleft()
            try:
                lot = adapter.detail_lot(url)
            except Retry as e:
                if not shared or "429" not in str(e):
                    raise
                queue.append(url)               # refused: try the next item, come back to this one
                refused += 1
                _count_shared(ctx, src, "refused")
                if refused >= REFUSALS_IN_A_ROW:
                    save()
                    raise ComeBackLater(str(e))
                continue
            except AdapterError as e:   # a single vanished page is not a failure of the sweep
                log.info("skip %s: %s", url, e)
                done.add(url)
                continue
            intake(ctx, src, None, [lot])
            done.add(url)
            i += 1
            if shared:
                refused = 0
                _count_shared(ctx, src, "read")
            if i % 10 == 9:
                save()
    except (SliceUp, TimeUp):
        save()
        raise
    return "complete", {"checked": total, "total": total, "read_now": len(todo)}


def pdf_sweep(ctx, task, src, adapter):
    """A dealer's PDF catalogues: every item of every file not read before."""
    links = adapter.pdf_links()
    if not links:
        return "partial", {"checked": 0, "reason": "no PDF catalogues found on the page: settings may need repair"}
    known = {r["file"] for r in ctx.db.q("select distinct split_part(url, '#', 1) as file from engine.lots "
                                         "where source_id = %s", (src["id"],))}
    items, read, failed = 0, 0, []
    for url, name in links:
        if url in known:
            continue
        ctx.check_time(240)
        try:
            lots = adapter.pdf_lots(url, name)
        except AdapterError as e:           # one bad file does not stop the others
            failed.append(f"{name or url} ({str(e)[:80]})")
            continue
        items += intake(ctx, src, None, lots)
        read += 1
    res = {"checked": len(links), "total": len(links), "files_read_now": read, "items_read_now": items}
    if failed:
        return "partial", {**res, "reason": "unreadable: " + "; ".join(failed)[:300]}
    return "complete", res


def _count_shared(ctx, src: dict, what: str) -> None:
    """Per dealer on a shared platform: items read and refused in this run (shown in the run's stats)."""
    c = ctx.stats.setdefault("shared_platform", {}).setdefault(src["name"], {"read": 0, "refused": 0})
    c[what] += 1


def query_sweep(ctx, task, src, adapter):
    """Marketplaces/aggregators: run each configured keyword search to its last page."""
    queries = adapter.cfg["sweep_queries"]
    cp = dict(task["checkpoint"] or {})
    start = int(cp.get("qi", 0))
    checked, unfinished = int(cp.get("checked", 0)), list(cp.get("unfinished", []))
    for qi in range(start, len(queries)):
        sub = cp if qi == start and cp.get("qi") == qi else {}
        try:
            r = walk_pages(ctx, task, adapter, "search", query=queries[qi], start_cp=sub,
                           cp_extra={"qi": qi, "checked": checked, "unfinished": unfinished})
        except AdapterError as e:     # one bad search page shouldn't sink the others
            unfinished.append(f"{queries[qi]} ({e})")
            ctx.db.checkpoint(task["id"], {"qi": qi + 1, "checked": checked, "unfinished": unfinished})
            continue
        checked += r["checked"]
        if not r["reached_end"]:
            unfinished.append(queries[qi])
        ctx.db.checkpoint(task["id"], {"qi": qi + 1, "checked": checked, "unfinished": unfinished})
    res = {"checked": checked, "queries": len(queries), "unfinished_queries": unfinished}
    if unfinished:
        return "partial", {**res, "reason": "some searches hit the page cap"}
    return "complete", res


def adapter_date(s):
    from .adapters import parse_date
    return parse_date(s)


def find_price(ctx, src: dict, url: str | None, text: str | None) -> str | None:
    """Price from the listing text, else from the listing page (robots.txt respected)."""
    p = pricing.from_text(text or "")
    if p or not url:
        return p
    try:
        r = ctx.fetcher.get(url, delay_s=float(src.get("crawl_delay_s") or 5))
        return pricing.from_html(r.text) if r.ok else None
    except Exception as e:  # noqa: BLE001 — a missing price never blocks a find
        log.info("price not read: %s", type(e).__name__)
        return None


def email_source(db: DB) -> dict:
    src = db.one("select * from engine.sources where name = %s", (alerts.SOURCE_NAME,))
    if not src:
        src = db.one("""insert into engine.sources (name, kind, base_url, adapter, enabled, verified_at, gap_note)
                        values (%s, 'marketplace', null, 'email', true, now(), %s) returning *""",
                     (alerts.SOURCE_NAME, "New-listing emails from saved searches at houses, dealers and "
                      "marketplaces, read hourly from the alerts inbox. Covers only what those alerts send."))
    return src


def read_alerts(ctx) -> dict:
    """Read every new email in the alerts inbox: listings, catalogues and dealers' answers (engine/mailread.py)."""
    if not (ctx.s.alerts_email and ctx.s.alerts_password):
        return {"skipped": "no alerts inbox configured"}
    from .mailread import read_mailbox
    return read_mailbox(ctx)


def h_sweep(ctx, task):
    src = ctx.db.source(task["source_id"])
    if src["name"] == alerts.SOURCE_NAME:
        r = read_alerts(ctx)
        return ("blocked" if "error" in r else "complete"), r
    adapter = make_adapter(src, ctx.fetcher)
    if adapter.cfg.get("sitemap_urls") or adapter.cfg.get("sitemap_index"):
        return sitemap_sweep(ctx, task, src, adapter)
    if adapter.cfg.get("pdf_pages"):
        return pdf_sweep(ctx, task, src, adapter)
    if adapter.cfg.get("sweep_queries"):
        return query_sweep(ctx, task, src, adapter)
    r = walk_pages(ctx, task, adapter, "sweep")
    if r["reached_end"]:
        return "complete", r
    return "partial", {**r, "reason": "page cap reached before the end of the listing"}


def h_name_search(ctx, task):
    src = ctx.db.source(task["source_id"])
    author = ctx.authors.get(task["author_id"])
    if not author:
        return "complete", {"checked": 0, "reason": "author inactive"}
    adapter = make_adapter(src, ctx.fetcher)
    r = walk_pages(ctx, task, adapter, "search", query=author["name"])
    if r["reached_end"]:
        return "complete", r
    return "partial", {**r, "reason": "page cap reached"}


def h_classify(ctx, task):
    if not ctx.classifier:
        raise Retry("no AI key configured", 3600)
    if ctx.ai_exhausted:
        raise AiPaused()
    if time.monotonic() < ctx.ai_paused_until:
        raise AiPaused(30)
    lot = ctx.db.lot(task["payload"]["lot_id"])
    if lot["stage"] == "classified" and lot["verdict"]:
        return "complete", {"verdict": lot["verdict"], "note": "already classified"}
    src = ctx.db.source(lot["source_id"])
    desc = lot["description"] or ""
    if (len(desc) < 400 or (src.get("adapter_config") or {}).get("short_descriptions")
            or str(task.get("key", "")).startswith("reclass:")) and lot["url"]:
        try:
            full = make_adapter(src, ctx.fetcher).detail_description(lot["url"])
            if full and len(full) > len(desc):
                desc = full
                ctx.db.update_lot_description(lot["id"], desc)
        except (Blocked, AdapterError) as e:
            log.info("detail page unavailable for lot %s: %s", lot["id"], e)
    listing = "\n".join(x for x in (lot["title"], desc, f"Price: {lot['price']}" if lot["price"] else None,
                                    f"Seller: {src['name']}") if x)
    try:
        raw = ctx.classifier.ask(listing)
    except AiBillingProblem:
        ctx.ai_exhausted = True     # out of credit: every item waits until the account is paid
        ctx.stats["ai_billing"] = 1
        raise AiPaused()
    except QuotaExhausted as e:
        # Pause, don't stop for the whole run: Google sometimes answers "limit reached" for a moment and
        # then serves again. If the day's allowance really is gone, this costs one request every 20 minutes.
        ctx.ai_paused_until = time.monotonic() + AI_QUOTA_PAUSE_S
        ctx.stats["ai_quota_hits"] = ctx.stats.get("ai_quota_hits", 0) + 1
        log.warning("AI screening paused for 20 minutes: %s", e)
        raise AiPaused(30)
    except RateLimited as e:
        raise Retry(f"AI rate limit: {e}", 300)
    # The writer must be on the list by CODE's check of the name the AI read, not merely
    # because some listed name appears somewhere in the lot text.
    from .classify import PROMPT_VERSION, decide
    known_ids = whole_name_ids(raw.get("author") or "", ctx.index) if raw.get("author") else []
    d = decide(raw, listing, known_author=bool(known_ids))
    d.detail.update(model=raw.get("_model", ctx.classifier.model), prompt_version=PROMPT_VERSION,
                    listed_author_ids=known_ids)
    ctx.db.set_verdict(lot["id"], d.verdict, d.detail, d.detail["model"], d.detail["prompt_version"])
    ctx.stats["classified"] += 1
    ctx.stats[d.verdict] += 1
    if d.verdict == "yes":
        publish_lot(ctx, lot, src, d, desc, known_ids)
    elif d.verdict == "maybe" and lot.get("availability") not in ("sold", "withdrawn"):
        publish_lot(ctx, lot, src, d, desc, known_ids, lead=True)
    return "complete", {"verdict": d.verdict, "reason": d.reason}


HANDLERS = {"discover_sales": h_discover_sales, "enumerate_sale": h_enumerate_sale, "sweep": h_sweep,
            "name_search": h_name_search, "classify": h_classify}


# --------------------------------------------------------------------------
# Verified writeback
# --------------------------------------------------------------------------
def compose_description(summary: str | None, bio: str | None, author: str, lists: list[str],
                        fallback: str) -> str:
    """What the site shows: list tags, a short summary, and a one-line author bio."""
    parts = []
    if lists:
        parts.append(" · ".join(f"On {l}" for l in lists))
    parts.append((summary or fallback).strip())
    if bio:
        parts.append(f"About {author}: {bio.strip()} (AI-written bio)")
    return "\n\n".join(parts)


LEAD_STATUS = "verification_lead"
TASK_SLICE_S = 8 * 60


def publish_lot(ctx, lot, src, d, desc, known_ids, lead: bool = False):
    """Publish a find. lead=True: an uncertain item, shown only under 'Leads to verify'."""
    author = d.detail.get("author") or (ctx.authors[known_ids[0]]["name"] if known_ids else None) or "Unknown writer"
    new_id = manuscript_id(src["name"], lot["external_id"])
    listing_text = (lot["title"] + " — " if lot["title"] else "") + desc
    on_lists = lists_for(author, d.detail.get("author"))
    image = picture = None
    seller = src["name"]
    where = (lot.get("screen_hits") or {}).get("mail") or {}      # found in a catalogue or an email's own words
    own_page = bool(lot["url"]) and one_item_url(lot["url"])
    if src["name"] == alerts.SOURCE_NAME:       # never fetch the house page; use what the email gave
        m = re.search(r"\[image: (\S+)\]", lot["description"] or "")
        image = m.group(1) if m else None
        if where.get("page"):            # from a PDF catalogue: show the page it is on
            try:
                from .mailread import page_picture
                picture = page_picture(ctx, where)
            except Exception as e:  # noqa: BLE001 — a missing picture never blocks a find
                log.info("no page picture: %s", type(e).__name__)
        elif not image and own_page:     # no photo in the email: try the listing page (robots.txt respected)
            try:
                from .adapters import find_image
                r = ctx.fetcher.get(lot["url"], delay_s=4)
                image = find_image(r.text, lot["url"]) if r.ok else None
            except Exception:  # noqa: BLE001
                image = None
        m = re.search(r"seller: ([^\]]+)\]", lot["description"] or "")
        seller = (m.group(1).strip() if m else None) or src["name"]
    elif re.search(r"\[image: (\S+)\]", lot["description"] or ""):   # photo given by hand
        image = re.search(r"\[image: (\S+)\]", lot["description"]).group(1)
    else:
        try:
            adapter = make_adapter(src, ctx.fetcher)
            image = adapter.detail_image(lot["url"])
            if not image and hasattr(adapter, "page_picture"):
                picture = adapter.page_picture(ctx, lot["url"])
        except Exception as e:  # noqa: BLE001 — a missing picture never blocks a find
            log.info("no image for lot %s: %s", lot["id"], e)
    description = compose_description(d.detail.get("summary"), d.detail.get("author_bio"), author, on_lists,
                                       listing_text[:600])
    row = {"id": new_id, "author": author, "description": description[:4000],
           "listing_url": lot["url"] or src.get("base_url") or "", "seller": seller,
           "price": lot["price"] or find_price(ctx, src, lot["url"] if own_page else None, lot["description"]),
           "closes_at": lot["closes_at"], "status": LEAD_STATUS if lead else None,
           "evidence": {"engine": {"lot_id": lot["id"], "source": src["name"], "external_id": lot["external_id"],
                                   "verdict": d.verdict, "reason": d.reason,
                                   "handwriting": d.detail.get("handwriting"),
                                   "item_type": d.detail.get("item_type"), "date": d.detail.get("date"),
                                   "recipient": d.detail.get("recipient"), "quotes": d.detail.get("quotes"),
                                   "model": d.detail.get("model"), "prompt_version": d.detail.get("prompt_version")},
                        "summary": d.detail.get("summary"), "author_bio": d.detail.get("author_bio"),
                        "author_bio_source": "AI (general knowledge)", "lists": on_lists,
                        "image_url": image, "listing_text": listing_text[:6000]}}
    if where:
        row["evidence"]["found_in"] = where["place"]
    if picture:
        row["evidence"]["page_picture"] = picture
    match = find_match({"id": new_id, "listing_url": row["listing_url"], "author": author,
                        "description": desc or description}, ctx.inventory)
    before = None
    if match:
        row["id"] = match[0]
        row["evidence"]["engine"]["matched_existing"] = match[1]
        before = next((r for r in ctx.inventory if r["id"] == match[0]), None)
        before = ctx.db.get_manuscript(match[0]) or before
    if before and not lead and before.get("status") == LEAD_STATUS:
        row["status"] = ctx.config["status_new"]          # a lead now confirmed: promote it
    if before and lead and before.get("status") != LEAD_STATUS:
        row["status"] = None                               # never demote an item already on the main list
    if lead:
        row["evidence"]["lead_reason"] = d.reason
    mid, inserted = ctx.db.publish(row)
    after = ctx.db.get_manuscript(mid)
    problems = []
    if not after:
        problems.append("read-back found nothing")
    else:
        if after["description"] != row["description"]:
            problems.append("description mismatch")
        if inserted and (after["starred"] or after["hidden"]):
            problems.append("new item not starred=false/hidden=false")
        if before and "starred" in before:
            for f in ("starred", "hidden", "first_found"):
                if before[f] != after[f]:
                    problems.append(f"{f} changed")
    action = "verify_failed" if problems else ("inserted" if inserted else "updated")
    ctx.db.log_publish(lot["id"], mid, action, ctx.run_id, {"problems": problems, "match": match})
    ctx.stats[action] += 1
    ctx._inventory = None
    if problems:
        raise RuntimeError(f"writeback verification failed for {mid}: {problems}")


def enrich_published(ctx) -> list[dict]:
    """Re-describe items already published (summary, bio, list tags, picture)."""
    from .classify import PROMPT_VERSION, decide
    out = []
    for lot in ctx.db.q("""select l.*, s.name as source_name from engine.lots l join engine.sources s
                           on s.id = l.source_id where (l.manuscript_id is not null and l.verdict = 'yes')
                           or (l.verdict = 'maybe' and l.manuscript_id is null
                               and coalesce(l.availability, 'open') not in ('sold','withdrawn'))"""):
        src = ctx.db.source(lot["source_id"])
        desc = lot["description"] or ""
        listing = "\n".join(x for x in (lot["title"], desc, f"Seller: {src['name']}") if x)
        raw = ctx.classifier.ask(listing)
        known_ids = whole_name_ids(raw.get("author") or "", ctx.index) if raw.get("author") else []
        d = decide(raw, listing, known_author=bool(known_ids))
        d.detail.update(model=ctx.classifier.model, prompt_version=PROMPT_VERSION)
        if d.verdict == "no":
            out.append({"lot": lot["id"], "skipped": f"now judged no: {d.reason}"})
            continue
        publish_lot(ctx, lot, src, d, desc, known_ids, lead=(d.verdict == "maybe"))
        out.append({"lot": lot["id"], "manuscript": lot["manuscript_id"], "lists": lists_for(raw.get("author"))})
    return out


def restyle_existing(ctx, only_starred: bool = True) -> list[dict]:
    """Give items found before the engine (e.g. your starred ones) the new look:
    photo, short summary, author bio and list tags. Their own description, price,
    dates, stars and hides are left as they are."""
    from bs4 import BeautifulSoup
    out = []
    for inv in ctx.db.inventory():
        m = ctx.db.get_manuscript(inv["id"])
        if not m or (only_starred and not m["starred"]):
            continue
        ev = m["evidence"] or {}
        if ev.get("summary"):   # already restyled: just bring the list tags up to date
            new_lists = lists_for(m["author"])
            if new_lists != ev.get("lists"):
                ctx.db.publish({"id": m["id"], "author": m["author"], "description": m["description"],
                                "listing_url": m["listing_url"], "seller": m["seller"], "price": m["price"],
                                "closes_at": m["closes_at"], "status": None, "evidence": {"lists": new_lists}})
                out.append({"id": m["id"], "author": m["author"], "lists_now": new_lists})
            continue
        url, page_text, image = m["listing_url"], "", None
        try:
            r = ctx.fetcher.get(url, 3) if url and url.startswith("http") else None
            if r is not None and r.ok:
                soup = BeautifulSoup(r.text, "html.parser")
                for prop in ("og:image", "twitter:image"):
                    tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
                    if tag and tag.get("content"):
                        image = tag["content"]
                        break
                for t in soup(["script", "style", "nav", "header", "footer"]):
                    t.decompose()
                page_text = soup.get_text(" ", strip=True)[:6000]
            page_status = r.status if r is not None else "no link"
        except Exception as e:  # noqa: BLE001
            page_status = f"error: {e}"
        listing = "\n".join(x for x in (f"Author: {m['author']}", m["description"],
                                          f"Seller: {m['seller']}" if m["seller"] else None,
                                          "Listing page text: " + page_text if page_text else None) if x)
        try:
            raw = ctx.classifier.ask(listing)
        except QuotaExhausted:
            out.append({"id": m["id"], "stopped": "AI allowance used up"})
            break
        bio = raw.get("author_bio")
        on_lists = lists_for(m["author"], raw.get("author"))
        ctx.db.publish({"id": m["id"], "author": m["author"], "description": m["description"],
                        "listing_url": m["listing_url"], "seller": m["seller"], "price": m["price"],
                        "closes_at": m["closes_at"], "status": None,
                        "evidence": {"summary": raw.get("summary"), "author_bio": bio,
                                     "author_bio_source": "AI (general knowledge)", "lists": on_lists,
                                     "image_url": image, "listing_text": m["description"],
                                     "restyled": {"page": str(page_status), "model": raw.get("_model")}}})
        after = ctx.db.get_manuscript(m["id"])
        ok = after and after["starred"] == m["starred"] and after["hidden"] == m["hidden"] \
            and after["description"] == m["description"]
        out.append({"id": m["id"], "author": m["author"], "photo": bool(image), "lists": on_lists,
                    "page": str(page_status), "verified": bool(ok)})
    return out


def promote_confirmed_leads(db: DB) -> int:
    """A lead you confirmed on the site (it gets starred) becomes a normal find."""
    n = 0
    cfg = db.config()
    for inv in db.inventory():
        if inv["status"] != LEAD_STATUS:
            continue
        m = db.get_manuscript(inv["id"])
        if m and m["starred"]:
            db.publish({"id": m["id"], "author": m["author"], "description": m["description"],
                        "listing_url": m["listing_url"], "seller": m["seller"], "price": m["price"],
                        "closes_at": m["closes_at"], "status": cfg["status_new"],
                        "evidence": {"lead_confirmed_by_owner": True}})
            n += 1
    return n


# --------------------------------------------------------------------------
def rotate_name_searches(db: DB) -> None:
    """Priority (tier 1) authors are searched by name every day. Everyone else is searched once a
    week, spread across the days by author. Skipped searches are closed with the reason recorded,
    never reported as done; searches left over from earlier days are closed as superseded."""
    # Today's share of the weekly searches (the database's own plan only covers some days).
    db.q("""select engine.enqueue(format('name:%s:%s:%s', s.id, a.id, engine.cycle_date()), 'name_search',
                                  s.id, null, a.id, '{}'::jsonb, 80 + a.tier * 10)
              from engine.sources s cross join engine.authors a
             where s.enabled and s.supports_search and a.active and a.tier > 1
               and (a.id % 7) = (extract(isodow from engine.cycle_date())::int % 7)""")
    db.q("""update engine.tasks t set state = 'done', outcome = 'partial',
                   result = jsonb_build_object('skipped', 'weekly rotation: searched on its own weekday'),
                   updated_at = now()
              from engine.authors a
             where t.author_id = a.id and t.kind = 'name_search' and t.state = 'queued'
               and a.tier > 1 and (a.id % 7) <> (extract(isodow from engine.cycle_date())::int % 7)""")
    db.q("""update engine.tasks set state = 'done', outcome = 'partial',
                   result = jsonb_build_object('superseded', 'a newer day''s search replaces this one'),
                   updated_at = now()
             where kind = 'name_search' and state = 'queued' and cycle_date < engine.cycle_date()""")


def run(settings: Settings, db: DB, fetcher: Fetcher | None = None) -> dict:
    start = time.monotonic()
    deadline = start + settings.time_budget_min * 60
    rid, legacy = db.run_start(settings.worker_name)
    main = settings.worker_index == 0      # worker 0 plans, tidies the queue, reads the inbox and screens
    plan = {}
    if main:
        plan = db.enqueue_cycle()
        rotate_name_searches(db)
        promote_confirmed_leads(db)
        # One open sweep/discovery per source: keep the one with progress (or the oldest), close repeats.
        db.q("""with ranked as (
                  select id, row_number() over (partition by source_id, kind
                           order by (checkpoint is not null and checkpoint::text <> '{}') desc, id) rn
                    from engine.tasks where state = 'queued' and kind in ('sweep', 'discover_sales'))
                update engine.tasks t set state = 'done', outcome = 'partial',
                       result = '{"superseded": "an earlier pass for this source is still running"}'::jsonb,
                       updated_at = now()
                  from ranked r where t.id = r.id and r.rn > 1""")
        # Dealers on a shared platform are never given up on for the day because of a 'slow down' answer.
        db.q("""update engine.tasks t set state = 'queued', attempts = 0, not_before = now(), updated_at = now()
                  from engine.sources s
                 where t.source_id = s.id and s.enabled and s.adapter_config ? 'platform' and t.kind = 'sweep'
                   and t.state = 'dead' and t.last_error like 'HTTP 429%%' and t.cycle_date = engine.cycle_date()""")
        db.q("""update engine.tasks set state = 'queued', attempts = 0, not_before = now()
                 where kind = 'classify' and state = 'dead' and last_error like 'AI rate limit%%'""")
        # Sources marked "priority" in their config (Hamilton's theology specialists) are read before other
        # sources. AI screening (priority 30) must always stay ahead of them, so never go below 31.
        db.q("""update engine.tasks t set priority = greatest(31, (s.adapter_config->>'priority')::int)
                  from engine.sources s
                 where t.source_id = s.id and t.state = 'queued' and t.kind in ('sweep', 'discover_sales')
                   and s.adapter_config ? 'priority'
                   and t.priority <> greatest(31, (s.adapter_config->>'priority')::int)""")
    classifier = (Classifier(settings.llm_base_url, settings.llm_api_key, settings.llm_model,
                             settings.llm_min_interval_s) if settings.llm_api_key else None)
    ctx = Context(db, settings, fetcher or Fetcher(settings.user_agent), classifier, deadline, rid)
    ctx.stats["plan"] = plan
    if main:
        try:                                    # the inbox must never stop a run
            ctx.stats["alerts"] = read_alerts(ctx)
        except Exception as e:  # noqa: BLE001
            log.exception("alerts inbox step failed")
            ctx.stats["alerts"] = {"error": f"{type(e).__name__}: {e}"[:300]}
        try:                                    # eBay emails cut titles short: complete them before screening
            if ctx.stats["alerts"].get("emails"):
                from . import titles
                ctx.stats["full_titles"] = titles.reread(ctx)
        except Exception as e:  # noqa: BLE001
            log.exception("completing cut titles failed")
            ctx.stats["full_titles"] = {"error": type(e).__name__}
    status = "ok"
    try:
        while time.monotonic() < deadline - 180:
            task = db.lease(settings.worker_name, classify=main)
            if not task:
                break
            ctx.stats["tasks"] += 1
            try:
                src = db.source(task["source_id"]) if task["source_id"] else None
                if src and not src["enabled"] and task["kind"] != "classify":
                    raise Blocked("source switched off (settings not verified)")
                ctx.task_deadline = (time.monotonic() + TASK_SLICE_S) if task["kind"] != "classify" else None
                if task["kind"] != "classify":
                    log.warning("task %s %s source=%s", task["id"], task["kind"], task.get("source_id"))
                outcome, result = HANDLERS[task["kind"]](ctx, task)
                db.complete(task["id"], outcome, result)
                ctx.stats[outcome] += 1
            except SliceUp:
                db.release(task["id"])
                # Dealers on one shared platform take turns: a "priority" dealer gets every other turn,
                # not all of them, whenever another dealer on that platform is waiting.
                db.q("""update engine.tasks t set not_before = now() + case when exists (
                              select 1 from engine.tasks o join engine.sources os on os.id = o.source_id
                                join engine.sources s on s.id = t.source_id
                               where o.id <> t.id and o.state = 'queued' and o.kind = 'sweep' and o.not_before <= now()
                                 and os.adapter_config->>'platform' = s.adapter_config->>'platform')
                            then interval '7 minutes' else interval '0' end
                         where t.id = %s""", (task["id"],))
                ctx.stats["sliced"] = ctx.stats.get("sliced", 0) + 1
            except ComeBackLater as e:
                db.release(task["id"])
                db.q("""update engine.tasks set not_before = now() + make_interval(mins => %s), last_error = %s
                         where id = %s""", (e.minutes, str(e)[:500], task["id"]))
                ctx.stats["put_off"] = ctx.stats.get("put_off", 0) + 1
            except TimeUp:
                db.release(task["id"])
                ctx.stats["released"] += 1
                break
            except AiPaused as e:
                db.release(task["id"])
                db.q("update engine.tasks set not_before = now() + make_interval(mins => %s) where id = %s",
                     (e.minutes, task["id"]))
                ctx.stats["ai_paused"] = ctx.stats.get("ai_paused", 0) + 1
            except Blocked as e:
                db.complete(task["id"], "blocked", {"reason": str(e)})
                ctx.stats["blocked"] += 1
            except Retry as e:
                db.fail(task["id"], str(e), retryable=True)
                ctx.stats["failed"] += 1
            except AdapterError as e:
                db.fail(task["id"], f"adapter: {e}", retryable=True)
                ctx.stats["failed"] += 1
            except Exception as e:  # noqa: BLE001 — record everything, keep going
                db.fail(task["id"], f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}", retryable=True)
                ctx.stats["failed"] += 1
                log.exception("task %s failed", task["id"])
    finally:
        try:
            ctx.stats["coverage_rows"] = db.sync_coverage()
        except Exception as e:  # noqa: BLE001
            ctx.stats["coverage_error"] = str(e)
            status = "partial"
        left = db.one("select count(*) as n from engine.tasks where state in ('queued','leased')")["n"]
        ctx.stats["tasks_left"] = left
        ctx.stats["minutes"] = round((time.monotonic() - start) / 60, 1)
        if ctx.stats["failed"] or left or ctx.stats.get("verify_failed"):
            status = "partial"
        if main:
            try:
                from . import health
                ctx.stats["health"] = health.checks(db, ctx.stats)
            except Exception as e:  # noqa: BLE001 — a broken check is itself a problem to show
                ctx.stats["health"] = [{"level": "error", "msg": f"health checks failed: {type(e).__name__}: {e}"[:200]}]
        else:
            ctx.stats["worker"] = settings.worker_index
        db.run_finish(rid, legacy, status, ctx.stats)
    return ctx.stats


def add_url(settings: Settings, db: DB, url: str, given: dict | None = None) -> str:
    """Hamilton asked for this listing on his site: read it, describe it, publish it.
    It goes on the main list whatever the AI thinks of it; the AI's view is kept in the evidence."""
    from urllib.parse import urlsplit
    from .classify import PROMPT_VERSION, decide
    from .dedupe import normalize_url
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    fetcher = Fetcher(settings.user_agent)
    classifier = Classifier(settings.llm_base_url, settings.llm_api_key, settings.llm_model,
                            settings.llm_min_interval_s)
    ctx = Context(db, settings, fetcher, classifier, time.monotonic() + 600, None)
    src = next((s for s in db.q("select * from engine.sources")
                if s.get("base_url") and urlsplit(s["base_url"]).netloc.lower().removeprefix("www.") == host), None)
    if not src:
        src = db.one("select * from engine.sources where name = 'Manual additions'") or db.one(
            """insert into engine.sources (name, kind, base_url, adapter, enabled, gap_note)
               values ('Manual additions', 'dealer', null, null, false,
                       'Listings Hamilton asked to add by hand.') returning *""")
    try:
        page = HtmlAdapter({"adapter_config": {}, "crawl_delay_s": 3}, fetcher).detail_lot(url)
    except Exception:  # noqa: BLE001 — e.g. a site that refuses automated reading
        page = Lot(external_id=url, url=url, title=None, description=None)
    if given:                       # details read from the page by hand, for sites the engine may not read
        page.title = page.title or given.get("title")
        page.description = page.description or given.get("description")
        page.price = page.price or given.get("price")
        if given.get("image") and "[image:" not in (page.description or ""):
            page.description = (page.description or "") + f"\n[image: {given['image']}]"
        if given.get("closes_at") and not page.closes_at:
            from datetime import datetime as _dt
            page.closes_at = _dt.fromisoformat(given["closes_at"])
    if not (page.title or page.description):
        return f"could not read {url}"
    lot_obj = Lot(external_id="url-" + normalize_url(url)[-60:], url=url, title=page.title,
                  description=page.description, price=page.price, closes_at=page.closes_at)
    row = db.upsert_lot(src["id"], None, lot_obj, text_hash(lot_obj.title, lot_obj.description))
    lot = db.lot(row["id"])
    listing = "\n".join(x for x in (lot["title"], lot["description"], f"Seller: {src['name']}") if x)
    raw = classifier.ask(listing)
    known_ids = whole_name_ids(raw.get("author") or "", ctx.index) if raw.get("author") else []
    d = decide(raw, listing, known_author=bool(known_ids))
    d.detail.update(model=raw.get("_model", classifier.model), prompt_version=PROMPT_VERSION,
                    listed_author_ids=known_ids)
    db.set_verdict(lot["id"], d.verdict, d.detail, d.detail["model"], d.detail["prompt_version"])
    d.reason = f"added by Hamilton (AI view: {d.verdict}, {d.reason})"
    publish_lot(ctx, lot, src, d, lot["description"] or "", known_ids, lead=False)
    return f"added: {d.detail.get('author')} — AI view {d.verdict} ({d.detail.get('handwriting')})"

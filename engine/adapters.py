"""Source adapters. One generic, configuration-driven HTML adapter covers most
auction houses, dealers and marketplaces; each source's settings live in
engine.sources.adapter_config (written by Claude after reading sample pages).

adapter_config keys (all optional except those a task needs):
  sales_url        page listing upcoming sales/catalogues           (auction discover)
  sale_item        selector for one sale on that page (default: sale_link)
  sale_link        selector of the sale's <a> (default 'a')
  sale_id_regex    regex with one group, applied to the sale URL
  sale_title, sale_close   selectors inside sale_item
  lot_list_url     template for a catalogue page: {sale_url} {sale_id} {page}
  sweep_url        template for a dealer/marketplace listing: {page}
  search_url       template for a name search: {q} {page}
  first_page       first page number (default 1)
  lot              selector for one lot/listing on a list page
  lot_link         selector (default 'a'); lot_id_regex applied to its href
  lot_id_attr      take the id from this attribute of the lot element instead
  lot_title, lot_desc, lot_price, lot_close, lot_status   selectors inside lot
  next_page        selector of the 'next page' link (if no {page} in template)
  stated_total_regex   regex on page text with one group = stated number of lots
  detail_desc      selector for the full description on a lot's own page
  max_pages        safety cap (default 300)
  tz               time zone for dates without one (default UTC)
  render           true = load pages in a headless browser (JavaScript sites)
  render_wait_for  selector to wait for before reading a rendered page
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote_plus, urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from dateutil import parser as dateparser

from .fetch import Fetcher, FetchResult


class Blocked(Exception):
    pass


class Retry(Exception):
    def __init__(self, reason: str, after_s: float | None = None):
        super().__init__(reason)
        self.after_s = after_s


class AdapterError(Exception):
    pass


@dataclass
class Sale:
    external_id: str
    url: str
    title: str | None = None
    closes_at: datetime | None = None


@dataclass
class Lot:
    external_id: str
    url: str | None
    title: str | None = None
    description: str | None = None
    price: str | None = None
    closes_at: datetime | None = None
    availability: str = "unknown"

    @property
    def text(self) -> str:
        return " \n".join(x for x in (self.title, self.description) if x)


@dataclass
class Page:
    number: int
    url: str
    lots: list[Lot] = field(default_factory=list)
    stated_total: int | None = None
    next_url: str | None = None


def _txt(el) -> str | None:
    if el is None:
        return None
    t = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
    return t or None


def _pick(root, selector: str | None):
    """'css' -> text; 'css@attr' -> attribute; '@attr' -> attribute of root."""
    if not selector:
        return None
    if "@" in selector:
        css, attr = selector.rsplit("@", 1)
        el = root.select_one(css) if css else root
        return el.get(attr) if el is not None else None
    return _txt(root.select_one(selector))


def parse_date(s: str | None, tz: str = "UTC") -> datetime | None:
    if not s:
        return None
    try:
        d = dateparser.parse(s, fuzzy=True)
    except (ValueError, OverflowError):
        return None
    if d and d.tzinfo is None:
        d = d.replace(tzinfo=ZoneInfo(tz))
    return d


class HtmlAdapter:
    def __init__(self, source: dict, fetcher: Fetcher):
        self.source = source
        self.cfg = source.get("adapter_config") or {}
        self.fetcher = fetcher
        self.delay = float(source.get("crawl_delay_s") or 5)
        self.tz = self.cfg.get("tz", "UTC")

    # -- fetching ---------------------------------------------------------
    def _get(self, url: str) -> FetchResult:
        if self.cfg.get("render"):
            r = self.fetcher.get_rendered(url, self.delay, self.cfg.get("render_wait_for"),
                                          int(self.cfg.get("render_wait_ms", 4000)))
        else:
            r = self.fetcher.get(url, self.delay)
        if r.status == "blocked":
            raise Blocked(f"{r.reason} at {url}")
        if r.status == "retry":
            raise Retry(f"{r.reason} at {url}", r.retry_after_s)
        if r.status == "error":
            raise AdapterError(f"{r.reason} at {url}")
        return r

    # -- auctions: list the catalogues ------------------------------------
    def discover_sales(self) -> list[Sale]:
        url = self.cfg.get("sales_url")
        if not url:
            raise AdapterError("adapter_config.sales_url missing")
        soup = BeautifulSoup(self._get(url).text, "html.parser")
        item_sel = self.cfg.get("sale_item") or self.cfg.get("sale_link") or "a"
        id_re = re.compile(self.cfg.get("sale_id_regex", r"(.+)"))
        sales: dict[str, Sale] = {}
        for item in soup.select(item_sel):
            a = item if item.name == "a" else item.select_one(self.cfg.get("sale_link", "a"))
            if a is None or not a.get("href"):
                continue
            href = urljoin(url, a["href"])
            m = id_re.search(href)
            if not m:
                continue
            sid = m.group(1)
            sales.setdefault(sid, Sale(
                external_id=sid, url=href,
                title=_pick(item, self.cfg.get("sale_title")) or _txt(a),
                closes_at=parse_date(_pick(item, self.cfg.get("sale_close")), self.tz)))
        return list(sales.values())

    # -- list pages (catalogue / dealer listing / search) ------------------
    def page_url(self, mode: str, page: int, sale: dict | None = None, query: str | None = None) -> str:
        tpl = {"sale": self.cfg.get("lot_list_url", "{sale_url}"), "sweep": self.cfg.get("sweep_url"),
               "search": self.cfg.get("search_url")}[mode]
        if not tpl:
            raise AdapterError(f"adapter_config has no URL template for {mode}")
        return tpl.format(page=page, sale_url=(sale or {}).get("url", ""),
                          sale_id=(sale or {}).get("external_id", ""), q=quote_plus(query or ""))

    def parse_page(self, html: str, url: str, number: int) -> Page:
        soup = BeautifulSoup(html, "html.parser")
        page = Page(number=number, url=url)
        id_re = re.compile(self.cfg.get("lot_id_regex", r"(.+)"))
        for el in soup.select(self.cfg.get("lot", "article")):
            ll = self.cfg.get("lot_link") or "a"
            link = _pick(el, ll if "@" in ll else ll + "@href")
            lot_url = urljoin(url, link) if link else None
            if self.cfg.get("lot_id_attr"):
                lid = el.get(self.cfg["lot_id_attr"])
            else:
                m = id_re.search(lot_url or "")
                lid = m.group(1) if m else None
            if not lid:
                continue
            status = (_pick(el, self.cfg.get("lot_status")) or "").lower()
            avail = ("withdrawn" if "withdrawn" in status else
                     "sold" if re.search(r"(?<!un)\bsold\b", status) else
                     "open" if self.cfg.get("lot_status") else "unknown")
            page.lots.append(Lot(
                external_id=str(lid).strip(), url=lot_url,
                title=_pick(el, self.cfg.get("lot_title")),
                description=_pick(el, self.cfg.get("lot_desc")) or (None if self.cfg.get("lot_title") else _txt(el)),
                price=_pick(el, self.cfg.get("lot_price")),
                closes_at=parse_date(_pick(el, self.cfg.get("lot_close")), self.tz),
                availability=avail))
        if self.cfg.get("stated_total_regex"):
            m = re.search(self.cfg["stated_total_regex"], soup.get_text(" ", strip=True), re.I)
            if m:
                page.stated_total = int(re.sub(r"[^\d]", "", m.group(1)))
        if self.cfg.get("next_page"):
            nxt = soup.select_one(self.cfg["next_page"])
            if nxt is not None and nxt.get("href"):
                page.next_url = urljoin(url, nxt["href"])
        return page

    def fetch_page(self, mode: str, checkpoint: dict, sale: dict | None = None,
                   query: str | None = None) -> Page:
        """Fetch the page named by the checkpoint (or the first page)."""
        number = int(checkpoint.get("page") or self.cfg.get("first_page", 1))
        url = checkpoint.get("next_url") or self.page_url(mode, number, sale, query)
        return self.parse_page(self._get(url).text, url, number)

    def has_page_param(self, mode: str) -> bool:
        tpl = {"sale": self.cfg.get("lot_list_url", "{sale_url}"), "sweep": self.cfg.get("sweep_url"),
               "search": self.cfg.get("search_url")}[mode] or ""
        return "{page}" in tpl

    def detail_description(self, url: str) -> str | None:
        sel = self.cfg.get("detail_desc")
        if not sel or not url:
            return None
        soup = BeautifulSoup(self._get(url).text, "html.parser")
        return _txt(soup.select_one(sel))


ADAPTERS = {"html": HtmlAdapter}


def make_adapter(source: dict, fetcher: Fetcher):
    cls = ADAPTERS.get(source.get("adapter") or "")
    if not cls:
        raise Blocked("no verified adapter")
    return cls(source, fetcher)

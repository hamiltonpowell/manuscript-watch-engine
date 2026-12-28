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
  lot_id_sel       ... or from this selector inside the lot (e.g. "input[name=id]@value")
  lot_url          template for the lot's own page when the list has no link to it: {id} {sale_id}
  lot_title, lot_desc, lot_price, lot_close, lot_status   selectors inside lot
  lot_author       selector inside lot for the writer's name, put in front of the title
  lot_desc_until   regex: the list page's description ends where this first matches (cuts button labels)
  short_descriptions   true = the list page shows only the start of the description, so an item that passes
                   the first filter is always read in full on its own page before the AI judges it
  one_reader       same word on several sources = one website: they are never read at the same time
  newest_first     (sitemaps) items changed last come first, and the stock list is read again daily
  next_page        selector of the 'next page' link (if no {page} in template)
  stated_total_regex   regex on page text with one group = stated number of lots
  detail_desc      selector for the full description on a lot's own page
  max_pages        safety cap (default 300)
  tz               time zone for dates without one (default UTC)
  render           true = load pages in a headless browser (JavaScript sites)
  render_wait_for  selector to wait for before reading a rendered page
  render_sales     also use the browser for the catalogue list (default: plain fetch)
  sales_click      (render) button pressed to load more catalogues on sales_url
  lots_click       (render) button pressed to go to the next page of lots
  detail_json_key  read the full description from this key in the page's __NEXT_DATA__ JSON
  detail_json_typename   ...only from objects of this __typename
  sale_close_regex regex (one group) on a catalogue page's raw HTML giving the closing date/time
  sales_url may contain {page}: pages are read until one adds no new catalogue
  sales_close_regex  regex on the catalogue list's raw HTML giving the day the auction starts (its groups
                   are joined): one date for every catalogue listed there. Ended ones are not read.
  sale_skip_regex  catalogues whose title matches are left out (e.g. the picture sections of a book auction)
  lot_closes_with_sale   true = lots without a date of their own get their catalogue's date
  reread_all       (sitemaps, small shops) true = every item is read again each day, so what sells or
                   comes back in stock is noticed even when the shop's own dates do not change
  platform         name of the website system several dealers share (e.g. "bibliopolis"). They are read
                   one at a time at one shared pace, and refused pages are left for a later turn.
  sitemap_urls     (dealers) list of XML sitemaps; sitemap_url_regex picks item pages.
                   New or changed item pages are read one by one with detail_title /
                   detail_desc / detail_price / detail_status / sold_regex.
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
    sale_closes_at: datetime | None = None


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
        val = el.get(attr) if el is not None else None
        return " ".join(val) if isinstance(val, list) else val      # class="a b"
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
        self._sale_id = ""

    # -- fetching ---------------------------------------------------------
    def _get(self, url: str, render: bool | None = None) -> FetchResult:
        if self.cfg.get("render") if render is None else render:
            r = self.fetcher.get_rendered(url, self.delay, self.cfg.get("render_wait_for"),
                                          int(self.cfg.get("render_wait_ms", 4000)))
        else:
            group = self.cfg.get("platform")
            r = self.fetcher.get(url, self.delay, group=group) if group else self.fetcher.get(url, self.delay)
        if r.status == "blocked":
            raise Blocked(f"{r.reason} at {url}")
        if r.status == "retry":
            raise Retry(f"{r.reason} at {url}", r.retry_after_s)
        if r.status == "error":
            raise AdapterError(f"{r.reason} at {url}")
        return r

    def _get_sequence(self, url: str, click: str | None) -> list[FetchResult]:
        if not (self.cfg.get("render") and click):
            return [self._get(url)]
        seq = self.fetcher.get_rendered_sequence(url, click, self.delay, int(self.cfg.get("max_pages", 300)),
                                                 self.cfg.get("render_wait_for"),
                                                 int(self.cfg.get("render_wait_ms", 4000)))
        for r in seq:
            if r.status == "blocked":
                raise Blocked(f"{r.reason} at {url}")
        bad = [r for r in seq if r.status != "ok"]
        if bad:
            raise Retry(f"{bad[0].reason} at {url}")
        return seq

    # -- auctions: list the catalogues ------------------------------------
    def discover_sales(self) -> list[Sale]:
        url = self.cfg.get("sales_url")
        if not url:
            raise AdapterError("adapter_config.sales_url missing")
        if "{page}" in url:
            htmls, seen = [], set()
            for n in range(int(self.cfg.get("first_page", 1)), int(self.cfg.get("max_pages", 300)) + 1):
                h = self._get(url.format(page=n), render=bool(self.cfg.get("render_sales"))).text
                ids = set(re.findall(self.cfg.get("sale_id_regex", r"(.+)"), h))
                if not ids - seen:
                    break
                seen |= ids
                htmls.append(h)
            url = url.format(page=1)
        else:
            htmls = [r.text for r in self._get_sequence(url, self.cfg.get("sales_click"))]
        soup = BeautifulSoup("".join(htmls), "html.parser")
        item_sel = self.cfg.get("sale_item") or self.cfg.get("sale_link") or "a"
        id_re = re.compile(self.cfg.get("sale_id_regex", r"(.+)"))
        skip = re.compile(self.cfg["sale_skip_regex"]) if self.cfg.get("sale_skip_regex") else None
        day = re.search(self.cfg["sales_close_regex"], "".join(htmls)) if self.cfg.get("sales_close_regex") else None
        closes = parse_date(" ".join(day.groups()), self.tz) if day else None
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
            title = _pick(item, self.cfg.get("sale_title")) or _txt(a)
            if skip and skip.search(title or ""):
                continue
            sales.setdefault(sid, Sale(
                external_id=sid, url=href, title=title,
                closes_at=parse_date(_pick(item, self.cfg.get("sale_close")), self.tz) or closes))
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
        if self.cfg.get("item_link_regex") and not self.cfg.get("lot"):
            # Simple mode: every link to an item page is a listing; its link text is the title.
            link_re = re.compile(self.cfg["item_link_regex"])
            seen = {}
            for a in soup.find_all("a", href=True):
                full = urljoin(url, a["href"])
                m = link_re.search(full)
                if not m:
                    continue
                href = full.split("#")[0]
                lid = (id_re.search(full) if self.cfg.get("lot_id_regex") else m).group(1)
                text = _txt(a) or a.get("title") or a.get("aria-label")
                if lid not in seen or (text and len(text) > len(seen[lid].title or "")):
                    seen[lid] = Lot(external_id=lid, url=href, title=text)
            page.lots = list(seen.values())
            nxt = soup.select_one(self.cfg["next_page"]) if self.cfg.get("next_page") else None
            if nxt is not None and nxt.get("href"):
                page.next_url = urljoin(url, nxt["href"])
            return page
        for el in soup.select(self.cfg.get("lot", "article")):
            ll = self.cfg.get("lot_link") or "a"
            link = _pick(el, ll if "@" in ll else ll + "@href")
            lot_url = urljoin(url, link) if link else None
            if self.cfg.get("lot_id_attr"):
                lid = el.get(self.cfg["lot_id_attr"])
            elif self.cfg.get("lot_id_sel"):
                lid = _pick(el, self.cfg["lot_id_sel"])
                if lid and self.cfg.get("lot_url"):
                    lot_url = self.cfg["lot_url"].format(id=lid, sale_id=self._sale_id)
            else:
                m = id_re.search(lot_url or "")
                lid = m.group(1) if m else None
            if not lid:
                continue
            status = (_pick(el, self.cfg.get("lot_status")) or "").lower()
            avail = ("withdrawn" if "withdrawn" in status else
                     "sold" if re.search(r"(?<!un)\bsold\b", status) else
                     "open" if self.cfg.get("lot_status") else "unknown")
            desc = _pick(el, self.cfg.get("lot_desc")) or (None if self.cfg.get("lot_title") else _txt(el))
            if desc and self.cfg.get("lot_desc_until"):
                desc = re.split(self.cfg["lot_desc_until"], desc, maxsplit=1)[0].strip()
            title, writer = _pick(el, self.cfg.get("lot_title")), _pick(el, self.cfg.get("lot_author"))
            if title and writer:
                title = f"{writer.rstrip(' .')}: {title}"
            page.lots.append(Lot(
                external_id=str(lid).strip(), url=lot_url,
                title=title,
                description=desc,
                price=_pick(el, self.cfg.get("lot_price")),
                closes_at=parse_date(_pick(el, self.cfg.get("lot_close")), self.tz),
                availability=avail))
        if self.cfg.get("stated_total_regex"):
            m = (re.search(self.cfg["stated_total_regex"], soup.get_text(" ", strip=True), re.I)
                 or re.search(self.cfg["stated_total_regex"], html, re.I))
            if m:
                page.stated_total = int(re.sub(r"[^\d]", "", m.group(1)))
        rx = self.cfg.get("sale_close_regex")
        for pattern in ([rx] if isinstance(rx, str) else rx or []):   # first pattern that matches wins
            m = re.search(pattern, html)
            if m:
                page.sale_closes_at = parse_date(m.group(1), self.tz)
                break
        if self.cfg.get("next_page"):
            nxt = soup.select_one(self.cfg["next_page"])
            if nxt is not None and nxt.get("href"):
                page.next_url = urljoin(url, nxt["href"])
        return page

    def fetch_page(self, mode: str, checkpoint: dict, sale: dict | None = None,
                   query: str | None = None) -> Page:
        """Fetch the page named by the checkpoint (or the first page)."""
        number = int(checkpoint.get("page") or self.cfg.get("first_page", 1))
        if self.cfg.get("render") and self.cfg.get("lots_click") and mode == "sale":
            # Pages exist only inside the browser: render them all once, serve one at a time.
            url = self.page_url(mode, 1, sale, query)
            if getattr(self, "_seq_url", None) != url:
                self._seq = [r.text for r in self._get_sequence(url, self.cfg["lots_click"])]
                self._seq_url = url
            idx = number - int(self.cfg.get("first_page", 1))
            page = self.parse_page(self._seq[idx], url, number)
            page.next_url = f"{url}#snapshot-{number + 1}" if idx + 1 < len(self._seq) else None
            return page
        url = checkpoint.get("next_url") or self.page_url(mode, number, sale, query)
        self._sale_id = (sale or {}).get("external_id", "")
        try:
            r = self._get(url)
        except AdapterError as e:
            # Some sites (e.g. Antiqbook) answer "404 not found" for a numbered page past the last
            # page of results. That is the end of the list, not a failure; page 1 missing still is.
            if (not checkpoint.get("next_url") and number > int(self.cfg.get("first_page", 1))
                    and "HTTP 404" in str(e)):
                return Page(number=number, url=url)
            raise
        return self.parse_page(r.text, url, number)

    def has_page_param(self, mode: str) -> bool:
        tpl = {"sale": self.cfg.get("lot_list_url", "{sale_url}"), "sweep": self.cfg.get("sweep_url"),
               "search": self.cfg.get("search_url")}[mode] or ""
        return "{page}" in tpl

    def detail_description(self, url: str) -> str | None:
        sel = self.cfg.get("detail_desc")
        if not url:
            return None
        html = self._get(url).text
        if self.cfg.get("detail_json_key"):
            return next_data_text(html, self.cfg["detail_json_key"], self.cfg.get("detail_json_typename"))
        if sel:
            soup = BeautifulSoup(html, "html.parser")
            avail = structured_availability(soup)
            for t in soup.select(HIDDEN_SEL):
                t.decompose()
            text = _txt(soup.select_one(sel))
            return SOLD_BOILERPLATE.sub("", text) if (text and avail == "open") else text
        return self.detail_lot_from_html(html, url).description


def next_data_text(html: str, key: str, typename: str | None = None) -> str | None:
    """Longest string under `key` anywhere in the page's Next.js data, as plain text."""
    import json
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None
    best = ""
    def walk(o):
        nonlocal best
        if isinstance(o, dict):
            right_type = typename is None or o.get("__typename") == typename
            for k, v in o.items():
                if right_type and k == key and isinstance(v, str) and len(v) > len(best):
                    best = v
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(json.loads(m.group(1)))
    return _txt(BeautifulSoup(best, "html.parser")) if best else None


# -- sitemap mode (dealer stock published in XML sitemaps) -------------------------
LOC_RX = r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)\s*(?:\]\]>)?\s*</loc>"


def _sitemap_files(self, limit: int | None = None) -> list[str]:
    files = list(self.cfg.get("sitemap_urls") or [])
    if self.cfg.get("sitemap_index"):
        xml = self._get(self.cfg["sitemap_index"], render=False).text
        child = re.compile(self.cfg.get("sitemap_child_regex", r".*"))
        for loc in re.findall(LOC_RX, xml):
            loc = loc.replace("&amp;", "&")
            if child.search(loc):
                files.append(loc)
    return files[:limit] if limit else files


def _sitemap_entries(self, limit_files: int | None = None,
                     first_nonempty: bool = False) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for sm in _sitemap_files(self, limit_files):
        out.extend(_sitemap_file_entries(self, sm))
        if first_nonempty and out:      # dry runs: stop at the first file that lists items
            break
    return out


def _sitemap_file_entries(self, sm: str) -> list[tuple[str, str | None]]:
    """Item pages (and their last-changed dates) listed in one sitemap file."""
    rx = re.compile(self.cfg.get("sitemap_url_regex", r".*"))
    out: list[tuple[str, str | None]] = []
    xml = self._get(sm, render=False).text
    for m in re.finditer(r"<url>(.*?)</url>", xml, re.S):
        loc = re.search(LOC_RX, m.group(1))
        mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", m.group(1))
        if loc and rx.search(loc.group(1)):
            out.append((loc.group(1).replace("&amp;", "&"), mod.group(1) if mod else None))
    return out


def _detail_lot(self, url: str) -> Lot:
    return _detail_lot_from_html(self, self._get(url).text, url)


HIDDEN_SEL = "[hidden], [aria-hidden=true], .hidden, .visually-hidden, [style*='display:none'], [style*='display: none']"
SOLD_BOILERPLATE = re.compile(r"\b(sold out|ausverkauft|épuisé|unavailable)\b", re.I)


def structured_availability(soup) -> str | None:
    """'open' / 'sold' from the seller's own product data (JSON-LD or meta), if the page has it."""
    vals = []
    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        vals += re.findall(r'"availability"\s*:\s*"([^"]+)"', tag.string or "")
    for p in ("product:availability", "og:availability"):
        t = soup.find("meta", attrs={"property": p})
        if t and t.get("content"):
            vals.append(t["content"])
    vals = [v.lower() for v in vals]
    if any(("instock" in v or "in stock" in v or "preorder" in v) for v in vals):
        return "open"
    if any(("outofstock" in v or "soldout" in v or "out of stock" in v or "discontinued" in v) for v in vals):
        return "sold"
    return None


def _detail_lot_from_html(self, html: str, url: str) -> Lot:
    soup = BeautifulSoup(html, "html.parser")
    struct_avail = structured_availability(soup)
    for t in soup.select(HIDDEN_SEL):
        t.decompose()               # hidden template text (e.g. a 'Sold out' label kept for later use)
    m = re.search(self.cfg.get("lot_id_regex", r"(.+)"), url)
    status = (_pick(soup, self.cfg.get("detail_status")) or "").lower() if self.cfg.get("detail_status") else ""
    if self.cfg.get("sold_regex") and re.search(self.cfg["sold_regex"], soup.get_text(" ", strip=True), re.I):
        status = status or "sold"
    title = _pick(soup, self.cfg.get("detail_title", "h1"))
    desc = _pick(soup, self.cfg["detail_desc"]) if self.cfg.get("detail_desc") else None
    if not title or not desc:   # generic fallback for dealer pages: share tags + main text
        def meta(p):
            tag = soup.find("meta", attrs={"property": p}) or soup.find("meta", attrs={"name": p})
            return tag.get("content") if tag else None
        title = title or meta("og:title")
        if not desc:
            for t in soup(["script", "style", "nav", "header", "footer", "form", "noscript"]):
                t.decompose()
            main = soup.select_one("main") or soup.select_one("article") or soup.body
            desc = " ".join(x for x in (meta("og:description") or meta("description"), _txt(main)) if x)[:5000]
    availability = "withdrawn" if "withdrawn" in status else "sold" if "sold" in status else "open"
    if struct_avail:                # the seller's own product data wins over loose page text
        availability = struct_avail
    if availability == "open" and desc:
        desc = SOLD_BOILERPLATE.sub("", desc)   # stray button labels must not mislead the AI
    return Lot(external_id=m.group(1) if m else url, url=url,
               title=title,
               description=desc,
               price=_pick(soup, self.cfg.get("detail_price")),
               availability=availability)


SKIP_IMG = re.compile(r"logo|icon|sprite|favicon|placeholder|spinner|loading|badge|flag|avatar|banner|"
                      r"payment|paypal|visa|mastercard|social|facebook|twitter|instagram|pinterest|blank|pixel|\.svg", re.I)


def find_image(html: str, url: str) -> str | None:
    """The listing's main picture: share image, product data, then the largest real photo on the page."""
    soup = BeautifulSoup(html, "html.parser")
    for attrs in ({"property": "og:image"}, {"name": "og:image"}, {"property": "og:image:secure_url"},
                  {"name": "twitter:image"}, {"property": "twitter:image"}, {"itemprop": "image"}):
        m = soup.find("meta", attrs=attrs)
        if m and m.get("content") and not SKIP_IMG.search(m["content"]):
            return urljoin(url, m["content"].strip())
    link = soup.find("link", rel="image_src")
    if link and link.get("href"):
        return urljoin(url, link["href"])
    import json as _json
    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            data = _json.loads(tag.string or "")
        except (ValueError, TypeError):
            continue
        for d in (data if isinstance(data, list) else [data]):
            img = d.get("image") if isinstance(d, dict) else None
            if isinstance(img, list):
                img = img[0] if img else None
            if isinstance(img, dict):
                img = img.get("url")
            if isinstance(img, str) and img:
                return urljoin(url, img)
    best, best_score = None, 0
    main = soup.find("main") or soup.find(attrs={"role": "main"}) or soup
    for im in main.find_all("img"):
        src = im.get("data-src") or im.get("data-large_image") or im.get("data-zoom-image") or im.get("src") or ""
        if not src and im.get("srcset"):
            src = im["srcset"].split(",")[-1].strip().split(" ")[0]
        if not src or src.startswith("data:") or SKIP_IMG.search(src + " " + " ".join(im.get("class", []))):
            continue
        try:
            w, h = int(im.get("width") or 0), int(im.get("height") or 0)
        except ValueError:
            w = h = 0
        if 0 < w < 120 or 0 < h < 120:
            continue
        score = (w * h) or (50000 if re.search(r"\.(jpe?g|webp|png)", src, re.I) else 1000)
        if score > best_score:
            best, best_score = src, score
    return urljoin(url, best) if best else None


def _detail_image(self, url: str) -> str | None:
    """Main picture of a lot page: cfg detail_image, else find_image()."""
    if not url:
        return None
    html = self._get(url).text
    if self.cfg.get("detail_image"):
        src = _pick(BeautifulSoup(html, "html.parser"), self.cfg["detail_image"])
        if src:
            return urljoin(url, src)
    return find_image(html, url)


HtmlAdapter.detail_image = _detail_image
HtmlAdapter.sitemap_entries = _sitemap_entries
HtmlAdapter.sitemap_files = _sitemap_files
HtmlAdapter.sitemap_file_entries = _sitemap_file_entries
HtmlAdapter.detail_lot = _detail_lot
HtmlAdapter.detail_lot_from_html = _detail_lot_from_html

class PdfAdapter(HtmlAdapter):
    """A dealer who sells through PDF catalogues linked from ordinary pages (Michael Brown, Dec 2026).
      pdf_pages           pages whose links to PDFs are read
      catalogue_regex     link text of a numbered catalogue (one group = its number); any other PDF is one item
      newest_catalogues   how many of the numbered ones are read, newest first (default 3)
      item_price_regex    the asking price as the catalogue prints it at a line's end (one group; the last counts)
      item_sold_regex     how the catalogue marks an item as gone
      skip_files          parts of addresses never read (e.g. an old catalogue on a page of single items)
    Each file is read once: a corrected or new catalogue has a new address."""

    def _catalogue_rx(self):
        return re.compile(self.cfg.get("catalogue_regex", r"(?i)^\s*catalog(?:ue)?\s*(\d+)"))

    def pdf_links(self) -> list[tuple[str, str]]:
        """(address, name) of every PDF to read, numbered catalogues first, newest first."""
        names: dict[str, str] = {}
        for page in self.cfg["pdf_pages"]:
            soup = BeautifulSoup(self._get(page).text, "html.parser")
            for a in soup.find_all("a", href=True):
                u = urljoin(page, a["href"]).split("#")[0].split("?")[0]
                if u.lower().endswith(".pdf"):
                    label = re.sub(r"(?i)\.pdf$", "", _txt(a) or a.get("aria-label") or "").strip()
                    names[u] = max(names.get(u, ""), label, key=len)
        for part in self.cfg.get("skip_files", []):
            names = {u: n for u, n in names.items() if part not in u}
        numbered = {u: int(m.group(1)) for u, n in names.items() if (m := self._catalogue_rx().search(n))}
        newest = sorted(numbered, key=numbered.get, reverse=True)[:int(self.cfg.get("newest_catalogues", 3))]
        return [(u, names[u]) for u in newest] + [(u, n) for u, n in names.items() if u not in numbered]

    def pdf_lots(self, url: str, name: str) -> list[Lot]:
        import hashlib

        from . import pdfread
        r = self.fetcher.get_pdf(url, self.delay)
        if r.status == "blocked":
            raise Blocked(f"{r.reason} at {url}")
        if not r.ok:
            raise Retry(f"{r.reason} at {url}") if r.status == "retry" else AdapterError(f"{r.reason} at {url}")
        try:
            pages = pdfread.read_pages(r.data)
        except pdfread.Unreadable as e:
            raise AdapterError(f"{e} at {url}") from None
        whole: list[tuple] = []         # (number, page, full text, price): split_items cuts a long item into pieces
        numbered = bool(self._catalogue_rx().search(name))
        for it in pdfread.split_items(pages):
            same = whole and (not numbered or (it.number and whole[-1][0] == it.number and whole[-1][1] == it.page))
            if same:                    # ... and the price stands at the very end, in the last piece
                no, page, text, price = whole[-1]
                whole[-1] = (no, page, f"{text}\n{it.text}", it.price or price)
            else:
                whole.append((it.number, it.page, it.text, it.price))
        price_rx, sold_rx = self.cfg.get("item_price_regex"), self.cfg.get("item_sold_regex")
        lots = []
        for i, (no, page, text, price) in enumerate(whole):
            asked = re.findall(price_rx, text, re.M) if price_rx else []
            place = f"{name or 'a single-item sheet'}, page {page}" + (f", item {no}" if no else "")
            lots.append(Lot(
                external_id="pdf-" + hashlib.sha1(f"{url}|{i}".encode()).hexdigest()[:16], url=f"{url}#page={page}",
                title=re.sub(r"\s+", " ", text)[:160], description=f"{text[:pdfread.MAX_ITEM]}\n\n[From {place}]",
                price=(asked[-1] if asked else None) if price_rx else price,
                availability="sold" if sold_rx and re.search(sold_rx, text) else "open"))
        return lots

    # An item has no web page of its own: its text and picture come from the catalogue.
    def detail_description(self, url: str) -> str | None:
        return None

    def detail_image(self, url: str) -> str | None:
        return None

    def detail_lot(self, url: str) -> Lot:
        raise AdapterError(f"an item in a PDF catalogue has no page of its own: {url}")

    def page_picture(self, ctx, url: str) -> str | None:
        """The catalogue page the item is on, as a small picture the site can show."""
        from .mailread import page_picture
        m = re.fullmatch(r"(.+)#page=(\d+)", url or "")
        return page_picture(ctx, {"link": m.group(1), "page": int(m.group(2))}) if m else None


ADAPTERS = {"html": HtmlAdapter, "pdf": PdfAdapter}


def make_adapter(source: dict, fetcher: Fetcher):
    cls = ADAPTERS.get(source.get("adapter") or "")
    if not cls:
        raise Blocked("no verified adapter")
    return cls(source, fetcher)

"""Find the asking price, estimate or current bid on a listing page or in listing text.

Order: structured data the seller put in the page (JSON-LD offers, product meta tags,
itemprop=price), then labelled prices in the text ("Price", "Estimate", "Current bid",
German and French labels), then a lone currency amount. Returns a short display string
such as "$1,450.00", "£2,000–3,000 (estimate)" or "EUR 4.500", or None.
"""
from __future__ import annotations

import json
import re

from bs4 import BeautifulSoup

SYM = {"USD": "$", "GBP": "£", "EUR": "€", "CHF": "CHF ", "CAD": "CA$", "AUD": "A$", "SEK": "SEK ", "DKK": "DKK "}
CUR = r"(?:US\$|CA\$|A\$|\$|£|€|USD|GBP|EUR|CHF|CAD|AUD|SEK|DKK|Fr\.)"
NUM = r"\d{1,3}(?:[.,\s\u00a0\u202f]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
AMOUNT = rf"(?:{CUR}\s?(?:{NUM})|(?:{NUM})\s?{CUR})"
SEP = r"\s?(?:-|–|—|to|bis|à)\s?"
RANGE = (rf"(?:{AMOUNT}(?:{SEP}(?:{CUR}\s?)?(?:{NUM})(?:\s?{CUR})?)?"
         rf"|(?:{NUM}){SEP}(?:{NUM})\s?{CUR})")
LABELS = [
    ("", r"(?:our\s+)?price|preis|prix|asking price|buy it now|verkaufspreis|kaufpreis"),
    ("current bid", r"current bid|high bid|aktuelles gebot|ench[eè]re actuelle"),
    ("estimate", r"estimate|est\.|sch[aä]tz(?:ung|preis|wert)|estimation"),
    ("starting bid", r"starting bid|opening bid|start(?:ing)? price|ausruf(?:preis)?|limit|mise à prix|startpreis"),
]
NOT_PRICE = re.compile(r"shipping|postage|versand|porto|delivery|buyer'?s premium|aufgeld|vat|mwst|"
                       r"tax|insurance|handling|sold for|realized|zuschlag|hammer", re.I)


def _fmt(amount, currency) -> str | None:
    try:
        v = float(str(amount).replace(",", ""))
    except ValueError:
        return None
    if v <= 0:
        return None
    s = f"{v:,.2f}" if v != int(v) else f"{int(v):,}"
    c = (currency or "").upper()
    return f"{SYM[c]}{s}" if c in SYM else (f"{c} {s}" if c else s)


def _jsonld(soup) -> str | None:
    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            data = json.loads(tag.string or "")
        except (ValueError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
                continue
            if not isinstance(d, dict):
                continue
            if "@graph" in d:
                stack.extend(d["@graph"] if isinstance(d["@graph"], list) else [d["@graph"]])
            offers = d.get("offers")
            if offers:
                stack.extend(offers if isinstance(offers, list) else [offers])
            t = str(d.get("@type", ""))
            if "Offer" in t or "price" in d or "lowPrice" in d:
                cur = d.get("priceCurrency")
                spec = d.get("priceSpecification") or {}
                if isinstance(spec, list):
                    spec = spec[0] if spec else {}
                if d.get("price") not in (None, "", 0, "0"):
                    p = _fmt(d["price"], cur or spec.get("priceCurrency"))
                    if p:
                        return p
                if spec.get("price") not in (None, ""):
                    p = _fmt(spec["price"], spec.get("priceCurrency") or cur)
                    if p:
                        return p
                if d.get("lowPrice") not in (None, ""):
                    lo, hi = _fmt(d["lowPrice"], cur), _fmt(d.get("highPrice"), cur) if d.get("highPrice") else None
                    if lo:
                        return f"{lo}–{hi.lstrip('$£€')}" if hi and hi != lo else lo
    return None


def _meta(soup) -> str | None:
    def m(*names):
        for n in names:
            t = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n}) \
                or soup.find("meta", attrs={"itemprop": n})
            if t and t.get("content"):
                return t["content"].strip()
        return None
    amount = m("product:price:amount", "og:price:amount", "price", "twitter:data1")
    cur = m("product:price:currency", "og:price:currency", "priceCurrency")
    if amount and re.search(r"\d", amount):
        if re.search(CUR, amount):
            return clean(amount)
        return _fmt(re.sub(r"[^\d.]", "", amount.replace(",", "")) or "0", cur)
    el = soup.find(attrs={"itemprop": "price"})
    if el is not None:
        v = el.get("content") or el.get_text(" ", strip=True)
        cur_el = soup.find(attrs={"itemprop": "priceCurrency"})
        c = cur_el.get("content") if cur_el is not None else None
        if v and re.search(r"\d", v):
            return clean(v) if re.search(CUR, v) else _fmt(re.sub(r"[^\d.]", "", v.replace(",", "")) or "0", c)
    return None


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" :")


def from_text(text: str) -> str | None:
    if not text:
        return None
    t = re.sub(r"[ \t\u00a0\u202f]+", " ", text)
    for kind, label in LABELS:
        for m in re.finditer(rf"(?i)\b(?:{label})\b[^\n\d$£€]{{0,25}}?({RANGE})", t):
            before = t[max(0, m.start() - 30):m.start()].rsplit("\n", 1)[-1]   # same line only
            if NOT_PRICE.search(before + m.group(0)[:len(m.group(0)) - len(m.group(1))]):
                continue
            p = clean(m.group(1))
            return f"{p} ({kind})" if kind else p
    amounts = [m for m in re.finditer(RANGE, t)
               if not NOT_PRICE.search(t[max(0, m.start() - 40):m.start()].rsplit("\n", 1)[-1])
               and not re.match(r"^\d{4}$", re.sub(r"\D", "", m.group(0)) or "x") ]
    if len({clean(a.group(0)) for a in amounts}) == 1:      # only one amount on the page: safe to use
        return clean(amounts[0].group(0))
    return None


def from_html(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    p = _jsonld(soup) or _meta(soup)
    if p:
        return p
    for t in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        t.decompose()
    main = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.body or soup
    return from_text(main.get_text("\n", strip=True))

"""Duplicate detection against the WHOLE inventory, hidden items included, so a
hidden item never comes back as a 'new' discovery. Two different manuscripts by
the same author are never merged unless their descriptions are near-identical."""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .screen import fold

TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|mc_.*|ref|referrer|source|_ga|sessionid|sid)$", re.I)
SIMILARITY_THRESHOLD = 0.92


def normalize_url(u: str | None) -> str:
    if not u:
        return ""
    p = urlsplit(u.strip())
    host = p.netloc.lower().removeprefix("www.")
    q = urlencode(sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING.match(k)))
    path = re.sub(r"/+$", "", p.path) or "/"
    return urlunsplit(("https", host, path, q, ""))


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")


def manuscript_id(source_name: str, external_id: str) -> str:
    """Deterministic: the same lot always gets the same ID."""
    h = hashlib.sha1(f"{slug(source_name)}|{external_id.strip()}".encode()).hexdigest()[:16]
    return f"mw-{slug(source_name)[:24]}-{h}"


def text_hash(*parts: str | None) -> str:
    return hashlib.sha1("\x1f".join(fold(p or "") for p in parts).encode()).hexdigest()


def one_item_url(u: str) -> bool:
    """False for an address many items share: an email, or a PDF catalogue."""
    p = urlsplit(u)
    return p.netloc != "mail.google.com" and not p.path.lower().endswith(".pdf")


def _sim(a: str, b: str) -> float:
    a, b = fold(a)[:1500], fold(b)[:1500]
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def find_match(candidate: dict, inventory: list[dict]) -> tuple[str, str] | None:
    """candidate: {id, listing_url, author, description}. Returns (existing_id, reason)."""
    cid = candidate.get("id")
    curl = normalize_url(candidate.get("listing_url"))
    cauth = fold(candidate.get("author") or "")
    for row in inventory:
        if row["id"] == cid:
            return row["id"], "same deterministic id"
    for row in inventory:
        if curl and one_item_url(curl) and normalize_url(row.get("listing_url")) == curl:
            return row["id"], "same listing URL"
    best = None
    for row in inventory:
        rauth = fold(row.get("author") or "")
        if not cauth or not rauth or not (cauth in rauth or rauth in cauth):
            continue
        s = _sim(candidate.get("description") or "", row.get("description") or "")
        if s >= SIMILARITY_THRESHOLD and (best is None or s > best[1]):
            best = (row["id"], s)
    if best:
        return best[0], f"same author, description similarity {best[1]:.2f}"
    return None

"""Read the alerts inbox: new-listing emails that auction houses, dealers and marketplaces
send for saved searches. Each listing in an email becomes a lot of the "Email alerts"
source and goes through the same screening, AI check and publishing as everything else.

Only the email itself is read. Click-tracking links are followed only through the
mail-tracking hops to learn the listing's address; the house's own page is never
fetched here (many of these sites refuse automated reading).

Processed emails get the Gmail label "mw-processed"; nothing is deleted or marked read.
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import logging
import re
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urljoin

import httpx
from bs4 import BeautifulSoup

from .adapters import Lot

log = logging.getLogger(__name__)

SOURCE_NAME = "Email alerts (saved searches)"
LABEL = "mw-processed"
FOOTER = re.compile(r"unsubscribe|privacy|preferences|view (this )?(email|in (your )?browser)|terms|"
                    r"facebook|instagram|twitter|linkedin|youtube|pinterest|app store|google play|"
                    r"contact us|help|manage (your )?(alerts|subscriptions)|forward to a friend|"
                    r"mailto:|tel:|sign in|log ?in|my account", re.I)
SKIP_HOSTS = re.compile(r"(^|\.)(powersupportpartners|premiergenerators|bosgenerators|aka\.ms|google\.com|"
                        r"gle|apple\.com|microsoft\.com|outlook\.com|office\.com|yahoo\.com|gmail\.com)", re.I)
TRACKER = re.compile(r"(^|\.)(urldefense|inky|safelinks|click|clicks|track|trk|links?|email|e|em|mail|go|t|r|url\d*|"
                     r"list-manage|sendgrid|mailchimp|ct|link|lnk|elink|mandrillapp|"
                     r"rs6|hubspotlinks|exacttarget|sailthru|klclick\d*|cmail\d+)\.", re.I)
CONFIRM = re.compile(r"confirm|verify|activate|complete your (registration|sign.?up)", re.I)
# Links that would sign up, confirm or switch something: never opened, not even to see where they lead.
ACTION_LINK = re.compile(r"\b(confirm|verify|activate|opt.?in|subscribe|accept)\b", re.I)


def _hdr(v) -> str:
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:  # noqa: BLE001
        return v or ""


def unwrap(url: str) -> str:
    """Decode link wrappers that carry the real address inside them (Proofpoint, Outlook Safe Links)."""
    from urllib.parse import parse_qs, unquote
    for _ in range(4):
        q = parse_qs(urlsplit(url).query)
        host = urlsplit(url).netloc.lower()
        if "urldefense" in host and "/v2/" in url and q.get("u"):
            u = q["u"][0].replace("_", "/")
            url = re.sub(r"-([0-9A-F]{2})", lambda m: chr(int(m.group(1), 16)), u)
        elif "urldefense" in host and "/v3/__" in url:
            url = re.sub(r"__;.*$", "", url.split("/v3/__", 1)[1])
        elif "safelinks" in host and q.get("url"):
            url = unquote(q["url"][0])
        else:
            break
    return url


def resolve(url: str, client: httpx.Client, hops: int = 5) -> str:
    """Follow mail-tracking redirects only; stop as soon as the next hop is the real site."""
    url = unwrap(url)
    for _ in range(hops):
        host = urlsplit(url).netloc.lower()
        if not TRACKER.search(host + "."):
            return url
        try:
            r = client.get(url, follow_redirects=False, timeout=15)
        except httpx.HTTPError:
            return url
        loc = r.headers.get("location")
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            return url
        url = unwrap(urljoin(url, loc))
    return url


def _acts(href: str, label: str = "") -> bool:
    path = re.sub(r"[/_\-.?=&]+", " ", urlsplit(unwrap(href)).path + " " + urlsplit(unwrap(href)).query)
    return bool(ACTION_LINK.search(path) or (len(label) < 60 and ACTION_LINK.search(label)))


def _blocks_from_html(html: str, shortest: int = 25) -> list[tuple[str, str, str | None]]:
    """(href, text block, image) per listing link in an HTML email."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["style", "script", "head"]):
        t.decompose()
    anchors = [a for a in soup.find_all("a", href=True)
               if a["href"].startswith("http") and not FOOTER.search(a["href"] + " " + a.get_text(" "))
               and not _acts(a["href"], a.get_text(" ", strip=True))]
    item_hrefs = {a["href"] for a in anchors}
    out, seen = [], set()
    for a in anchors:
        href = a["href"]
        if href in seen:
            continue
        node = a
        # Widest surrounding block that holds this listing and no other listing.
        while node.parent is not None and node.parent.name not in ("body", "html", "[document]"):
            parent = node.parent
            others = {x["href"] for x in parent.find_all("a", href=True)} & item_hrefs
            if others - {href} or len(parent.get_text(" ", strip=True)) > 1500:
                break
            node = parent
        text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))[:1500]
        if len(text) < shortest:
            continue
        img = node.find("img", src=True) if hasattr(node, "find") else None
        seen.add(href)
        out.append((href, text, img["src"] if img and img["src"].startswith("http") else None))
    # Links pasted as plain text (not clickable) in the email body.
    body = soup.get_text("\n", strip=True)
    for href, text, _ in _blocks_from_text(body):
        if href not in seen:
            seen.add(href)
            out.append((href, text, None))
    return out


def _blocks_from_text(body: str) -> list[tuple[str, str, str | None]]:
    out, last = [], 0
    for m in re.finditer(r"https?://\S+", body):
        href = m.group(0).rstrip(").,>]")
        chunk = re.sub(r"\s+", " ", body[last:m.start()]).strip()[-600:]
        last = m.end()
        if not FOOTER.search(href) and not _acts(href):
            out.append((href, chunk, None))
    return out


def drop_quoted(html: str) -> str:
    """The HTML of an answer without the message it quotes (Hamilton's want list names dozens of authors)."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup.select("blockquote, .gmail_quote, .gmail_attr, .moz-cite-prefix, .yahoo_quoted"):
        t.decompose()
    for t in soup.select("#divRplyFwdMsg, #appendonsend, [id$=divRplyFwdMsg], [id$=appendonsend]"):
        for sib in list(t.next_siblings):
            sib.extract()
        t.decompose()
    return str(soup)


def _listing_like(url: str) -> bool:
    """In an answer from a person: an item's own page, not the web address under their name."""
    p = urlsplit(url)
    parts = [x for x in p.path.split("/") if x]
    return len(parts) >= 2 or bool(p.query) or any(re.search(r"\d", x) or len(x) > 25 for x in parts)


def parse_message(msg: email.message.Message, own_only: bool = False
                  ) -> tuple[str, str, list[tuple[str, str, str | None]]]:
    sender = _hdr(msg.get("From"))
    subject = _hdr(msg.get("Subject"))
    html = plain = None
    for part in msg.walk():
        ct = part.get_content_type()
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:  # noqa: BLE001
            continue
        if ct == "text/html" and html is None:
            html = payload
        elif ct == "text/plain" and plain is None:
            plain = payload
    if own_only:
        from .mailread import without_quote
        blocks = _blocks_from_html(drop_quoted(html), 1) if html else _blocks_from_text(without_quote(plain or ""))
        blocks = [(h, without_quote(t), i) for h, t, i in blocks if _listing_like(unwrap(h))]
        return sender, subject, [(h, t or h, i) for h, t, i in blocks]      # even a bare link: they sent it to him
    blocks = _blocks_from_html(html) if html else []
    if not blocks and plain:
        blocks = _blocks_from_text(plain)
    return sender, subject, blocks


def lots_from_message(msg, client: httpx.Client, own_only: bool = False) -> tuple[dict, list[Lot]]:
    """own_only: an answer from a person; leave out what it quotes and the links under their name."""
    sender, subject, blocks = parse_message(msg, own_only)
    from .mailread import neutral
    subject = neutral(subject)
    lots = []
    for href, text, img in blocks[:400]:
        url = resolve(href, client)
        if SKIP_HOSTS.search(urlsplit(url).netloc.lower()):
            continue
        title = text[:160]
        key = re.sub(r"[?#].*$", "", url) if not TRACKER.search(urlsplit(url).netloc + ".") else text
        ext = "em-" + hashlib.sha1(key.encode()).hexdigest()[:16]
        seller = re.sub(r"\s*<[^>]*>\s*$", "", sender).strip('" ') or sender
        desc = f"{text}\n\n[From new-listing email: {subject} — seller: {seller}]"
        if img:
            desc += f"\n[image: {img}]"
        lots.append(Lot(external_id=ext, url=url, title=title, description=desc))
    meta = {"from": sender, "subject": subject, "items": len(lots)}
    try:
        meta["date"] = parsedate_to_datetime(msg.get("Date")).isoformat()
    except Exception:  # noqa: BLE001
        pass
    return meta, lots


class Inbox:
    def __init__(self, address: str, password: str, host: str | None = None):
        host = host or ("imap.gmail.com" if address.lower().endswith(("@gmail.com", "@googlemail.com"))
                        else "imap.mail.yahoo.com" if "@yahoo." in address.lower()
                        else "imap." + address.split("@")[1])
        self.gmail = host == "imap.gmail.com"
        self.imap = imaplib.IMAP4_SSL(host, 993)
        self.imap.login(address, password)
        self.imap.select("INBOX")

    def unprocessed(self, days: int = 30) -> list[bytes]:
        if self.gmail:
            typ, data = self.imap.uid("SEARCH", "X-GM-RAW", f'"-label:{LABEL} newer_than:{days}d"')
        else:
            typ, data = self.imap.uid("SEARCH", "UNKEYWORD", LABEL)
        return data[0].split() if typ == "OK" and data and data[0] else []

    def fetch(self, uid: bytes) -> email.message.Message:
        typ, data = self.imap.uid("FETCH", uid, "(BODY.PEEK[])")   # PEEK: does not mark as read
        return email.message_from_bytes(data[0][1])

    def mark_done(self, uid: bytes):
        if self.gmail:
            self.imap.uid("STORE", uid, "+X-GM-LABELS", LABEL)
        else:
            self.imap.uid("STORE", uid, "+FLAGS", LABEL)

    def close(self):
        try:
            self.imap.logout()
        except Exception:  # noqa: BLE001
            pass

"""Give back the full title of listings whose alert email shows it cut short.

eBay's saved-search emails print about 28 characters ("John Copley 1st Baron Lyndhu...") but often carry
the whole title as the photo's alt text. Screening on half a title misses the writer or the word "letter"."""
from __future__ import annotations

import re

import httpx
from bs4 import BeautifulSoup

from . import alerts

CUT = re.compile(r"^(.{10,60}?)\s*(?:\.\.\.|\u2026)")


def complete(msg, lots) -> list:
    """The lots of one email whose cut title could be completed (title and description are changed in place).
    Only the listing's own photo is trusted, or the one title in the email that starts the same way."""
    html = next((p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "replace")
                 for p in msg.walk() if p.get_content_type() == "text/html"), "")
    own, every = {}, set()
    for i in BeautifulSoup(html, "html.parser").find_all("img", alt=True):
        alt = re.sub(r"\s+", " ", i["alt"]).strip()
        if alt and not CUT.match(alt):
            own.setdefault(i.get("src"), alt)
            every.add(alt)
    fixed = []
    for lot in lots:
        m = CUT.match(lot.title or "")
        if not m:
            continue
        def fits(alt):
            return bool(alt) and alt.startswith(m.group(1)) and len(alt) > len(m.group(1)) + 1
        img = re.search(r"\[image: (\S+)\]", lot.description or "")
        full = own.get(img.group(1)) if img else None
        if not fits(full):
            others = [a for a in every if fits(a)]
            full = others[0] if len(others) == 1 else None      # two that start the same: don't guess
        if full:
            lot.title = (full + lot.title[m.end():])[:160]
            lot.description = full + lot.description[m.end():]
            fixed.append(lot)
    return fixed


def reread(ctx, days: int = 1) -> dict:
    """Read recent eBay alert emails again (labels untouched) and screen the listings on file with a cut title
    whose full one is now known. Known items keep their id, star and hide."""
    from .runner import email_source, intake
    s, src = ctx.s, email_source(ctx.db)
    cut = {r["external_id"] for r in ctx.db.q("select external_id, title from engine.lots where source_id = %s",
                                              (src["id"],)) if CUT.match(r["title"] or "")}
    before, fixed, box = ctx.stats["candidates"], {}, alerts.Inbox(s.alerts_email, s.alerts_password)
    try:
        typ, data = box.imap.uid("SEARCH", "X-GM-RAW", f'"from:ebay newer_than:{int(days)}d"')
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        with httpx.Client(headers={"User-Agent": s.user_agent}) as client:
            for uid in uids:
                msg = box.fetch(uid)
                for lot in complete(msg, alerts.lots_from_message(msg, client)[1]):
                    if lot.external_id in cut:
                        fixed[lot.external_id] = lot
    finally:
        box.close()
    intake(ctx, src, None, list(fixed.values()))
    return {"emails": len(uids), "cut_titles_on_file": len(cut), "completed": len(fixed),
            "to_ai_screening": ctx.stats["candidates"] - before}

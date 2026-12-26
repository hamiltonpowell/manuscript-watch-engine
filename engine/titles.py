"""Give back the full title of a listing whose alert email shows it cut short.

eBay's saved-search emails print about 28 characters ("John Copley 1st Baron Lyndhu...") but often carry
the whole title as the photo's alt text. Screening on half a title misses the writer or the word "letter"."""
from __future__ import annotations

import re

CUT = re.compile(r"^(.{10,60}?)\s*(?:\.\.\.|\u2026)")


def _alts(node) -> set[str]:
    imgs = node.find_all("img", alt=True) if hasattr(node, "find_all") else []
    return {re.sub(r"\s+", " ", i["alt"]).strip() for i in imgs}


def full_title(text: str, node, soup) -> str:
    """`text` with its cut title replaced by the full one from a photo's alt text: this listing's own
    block first, then the rest of the email if exactly one title there fits. Otherwise unchanged."""
    m = CUT.match(text)
    if not m:
        return text
    stem = m.group(1)
    for where in (node, soup):
        fits = {a for a in _alts(where) if a.startswith(stem) and len(a) > len(stem) + 1 and not CUT.match(a)}
        if len(fits) == 1:
            return (fits.pop() + text[m.end():])[:1500]
        if fits:            # two listings start the same way: don't guess
            return text
    return text

"""Read a PDF catalogue and split it into items.

Reading runs in a separate process with a time limit and none of the engine's passwords in its
environment: the file comes from an email, so a broken or hostile one must not be able to stop a run.

    pages = read_pages(pdf_bytes)            text of every page ("" for a scanned page)
    pics  = render_pages(pdf_bytes, [0, 3])  JPEG pictures of chosen pages
    items = split_items(pages)               [Item(number, page, text, price)]
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

MAX_PDF_BYTES = 60_000_000
MAX_PAGES = 600
MIN_PAGE_TEXT = 40          # fewer characters than this on a page = a picture of a page (scan) or a blank


class Unreadable(Exception):
    """The file could not be read; the message is a plain reason Hamilton can be shown."""


@dataclass
class Item:
    number: str | None      # the catalogue's own item number, when it has one
    page: int               # 1-based page the item starts on
    text: str
    price: str | None = None


# --------------------------------------------------------------------------
# Reading (child process)
# --------------------------------------------------------------------------
def _child(mode: str, arg: str, data: bytes, timeout: int) -> dict:
    root = str(Path(__file__).resolve().parent.parent)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "SYSTEMROOT")}
    env["PYTHONPATH"] = root
    try:
        r = subprocess.run([sys.executable, "-m", "engine.pdfread", mode, arg], input=data, capture_output=True,
                           timeout=timeout, env=env, cwd=root)
    except subprocess.TimeoutExpired:
        raise Unreadable("the PDF took too long to open") from None
    try:
        out = json.loads(r.stdout or b"")
    except ValueError:
        raise Unreadable("the PDF is damaged") from None
    if out.get("error"):
        raise Unreadable(out["error"])
    return out


def read_pages(data: bytes, timeout: int = 180) -> list[str]:
    if len(data) > MAX_PDF_BYTES:
        raise Unreadable("the PDF is too large")
    if b"%PDF" not in data[:1024]:
        raise Unreadable("the file is not a real PDF")
    return [clean_text(p) for p in _child("text", "", data, timeout)["pages"]]


def render_pages(data: bytes, pages: list[int], width: int = 1100, timeout: int = 180) -> list[bytes]:
    out = _child(f"render:{width}", ",".join(map(str, pages)), data, timeout)["pictures"]
    return [base64.b64decode(x) for x in out]


def _main(mode: str, arg: str) -> dict:
    import io

    import pypdfium2 as pdfium
    data = sys.stdin.buffer.read()
    try:
        doc = pdfium.PdfDocument(io.BytesIO(data))
    except pdfium.PdfiumError as e:
        return {"error": "the PDF is locked with a password" if "password" in str(e).lower() else "the PDF is damaged"}
    if mode == "text":
        if len(doc) > MAX_PAGES:
            return {"error": f"the PDF has more than {MAX_PAGES} pages"}
        return {"pages": [doc[i].get_textpage().get_text_bounded() for i in range(len(doc))]}
    width, pics = int(mode.split(":")[1]), []
    for i in (int(x) for x in arg.split(",") if x):
        page = doc[i]
        img = page.render(scale=width / max(page.get_width(), 1)).to_pil().convert("RGB")
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=70)
        pics.append(base64.b64encode(buf.getvalue()).decode())
    return {"pictures": pics}


# --------------------------------------------------------------------------
# Splitting
# --------------------------------------------------------------------------
PRICE = re.compile(r"(?:US\$|CA\$|A\$|[$£€])\s?\d[\d.,]*|\b(?:USD|GBP|EUR|CHF|DKK|SEK)\s?\d[\d.,]*|\b\d[\d.,]*\s?(?:€|EUR|GBP|CHF|DKK|SEK|Euro)\b")
NUMBERED = re.compile(r"^[^\w£$€]{0,3}(?:(?:item|lot|no|nr|n°)\.?\s*)?(\d{1,4})\s?(?:[.):\]\-–]|(?=\s))\s*(\S.*)?$", re.I)
CAPS_HEAD = re.compile(r"^\W{0,2}(?:\[?[A-ZÀ-ÞŒ][A-ZÀ-ÞŒ'’\-]{2,})(?:[,.(\[ ]|$)")
# "[12345] £250": how some dealers end every item of a plain list
ENDING = re.compile(r"[\[(](?:[A-Z]{0,4}[ .\-]?)?\d{2,7}[\])][ \n]{0,3}(?:US\$|[$£€])\s?\d[\d,]*(?:\.\d\d)?")
MAX_ITEM = 7000
MIN_ITEM = 60


def clean_text(t: str) -> str:
    t = (t or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").replace("\x00", "")
    # A word broken over two lines. A capital after the break is a double name (Lloyd-Jones): keep its hyphen.
    t = re.sub(r"[\u00ad\ufffe\x02]\n?", "-\n", t)
    t = re.sub(r"(?<=[a-zà-ÿ])-\n\s*(?=[a-zà-ÿ])", "", t)
    t = re.sub(r"(?<=\w)-\n\s*(?=[A-ZÀ-Þ])", "-", t)
    return re.sub(r"[ \t]+", " ", t)


def _lines(pages: list[str]) -> list[tuple[int, str]]:
    """(page, line), without running headers, footers and page numbers."""
    split = [[x.strip() for x in p.split("\n") if x.strip()] for p in pages]
    key = lambda s: re.sub(r"\d+", "#", s.lower())   # noqa: E731
    edge = Counter()
    for ls in split:
        edge.update({key(x) for x in ls[:2] + ls[-2:]})
    repeated = {k for k, n in edge.items() if n >= max(3, 0.4 * len(split)) and not PRICE.search(k)}
    offsets = Counter(int(x) - i for i, ls in enumerate(split) for x in ls[:2] + ls[-2:] if re.fullmatch(r"\d{1,4}", x))
    page_no = {o for o, n in offsets.items() if n >= max(2, 0.4 * len(split))}
    out = []
    for i, ls in enumerate(split):
        for j, x in enumerate(ls):
            at_edge = j < 2 or j >= len(ls) - 2
            if at_edge and (re.fullmatch(r"\d{1,4}", x) and int(x) - i in page_no
                            or key(x) in repeated and len(x) < 90 and not PRICE.search(x)
                            and not re.fullmatch(r"#\W*", key(x))):
                continue
            out.append((i + 1, x))
    return out


def _numbered_starts(lines) -> list[tuple[int, str]]:
    """Line indexes that start the catalogue's numbered items: the longest run of numbers counting up
    (gaps of one or two allowed), so dates and measurements at a line start do not split an item."""
    best: dict[int, tuple[int, int]] = {}       # number -> (length of run ending there, line index)
    prev: dict[int, int | None] = {}
    num_at: dict[int, int] = {}
    for i, (_, x) in enumerate(lines):
        m = NUMBERED.match(x)
        if not m or PRICE.match(x):
            continue
        v = int(m.group(1))
        if v == 0:
            continue
        cand = [(best[v - d][0], -d, best[v - d][1]) for d in (1, 2, 3) if v - d in best]
        length, _, before = max(cand) if cand else (0, 0, None)
        if v not in best or length + 1 > best[v][0]:
            best[v] = (length + 1, i)
            prev[i], num_at[i] = before, v
    if not best:
        return []
    _, i = max(best.values())
    run = []
    while i is not None:
        run.append((i, str(num_at[i])))
        i = prev[i]
    return run[::-1]


def _after_contents(lines) -> list[tuple[int, str]]:
    """Lines without a contents list. Some catalogues open with a numbered list of short titles and then give
    the same numbers again with the full descriptions; only the second set says anything about price or date."""
    first = _numbered_starts(lines)
    # The run may go on past the list: "41-year-old ..." deep in the text looks like item 41. So the end of the
    # list is the last number after which the whole count starts again.
    for k in range(len(first), 4, -1):
        end = first[k - 1][0] + 1
        rest = lines[end:]
        if len(_join(rest)) < 2 * len(_join(lines[:end])):
            continue
        again = _numbered_starts(rest)
        if len(again) >= 0.6 * k and again[0][1] in ("1", "2", "3"):
            return rest
    return lines


def _one_head_each(lines, heads) -> bool:
    """Do the capital headings and the prices take turns? Only then is a heading the start of an item."""
    order = sorted([(i, 0) for i, _ in heads] + [(i, 1) for i, (_, x) in enumerate(lines) if PRICE.search(x)])
    turns = sum(a[1] != b[1] for a, b in zip(order, order[1:]))
    return len(heads) >= 3 and turns >= 0.8 * (len(order) - 1)


def _split_at_endings(lines) -> list[Item]:
    """A list whose items each end in [stock number] and price, wherever the lines happen to break."""
    text, page_at, pos = _join(lines), [], 0
    for pg, x in lines:
        page_at.append((pos, pg))
        pos += len(x) + 1
    out, a = [], 0
    for b in [m.end() for m in ENDING.finditer(text)] + [len(text)]:
        t = text[a:b].strip()
        # a greeting or a heading above the item, set off by a line that ends a sentence, stays with it
        if len(t) >= MIN_ITEM or (t and b < len(text)):
            out.append(Item(None, max(pg for q, pg in page_at if q <= a), t[:MAX_ITEM], item_price(t[-60:])))
        a = b
    return out


def _join(lines) -> str:
    return "\n".join(x for _, x in lines).strip()


def item_price(text: str) -> str | None:
    """The asking price: as the site's price reader finds it, else the only amount in the text."""
    from .price import NOT_PRICE, from_text
    found = from_text(text)
    if found:
        return found
    one = {m.group(0).rstrip(".,") for m in PRICE.finditer(text)
           if not NOT_PRICE.search(text[max(0, m.start() - 40):m.start()].rsplit("\n", 1)[-1])}
    return one.pop() if len(one) == 1 else None


def split_items(pages: list[str]) -> list[Item]:
    lines = _lines(pages)
    if not lines:
        return []
    lines = _after_contents(lines)
    n_prices = sum(bool(PRICE.search(x)) for _, x in lines)
    whole = _join(lines)
    if len(ENDING.findall(whole)) >= max(3, 0.7 * len(PRICE.findall(whole))):
        return _split_at_endings(lines)
    starts = _numbered_starts(lines)
    numbered = len(starts) >= 3 and len(starts) >= 0.4 * n_prices
    if numbered:
        cuts = list(starts)
    elif len(pages) <= 10 and n_prices <= 2:
        cuts = [(0, None)]                      # one item described over a few pages
    else:
        heads = [(i, None) for i, (_, x) in enumerate(lines) if CAPS_HEAD.match(x)]
        if n_prices >= 3 and _one_head_each(lines, heads):
            cuts = heads                        # SURNAME, First: one heading per item
        elif n_prices >= 3 and n_prices > 1.3 * len(pages):
            cuts = [(0, None)] + [(i + 1, None) for i, (_, x) in enumerate(lines[:-1]) if PRICE.search(x)]
        else:                                   # one item a page, or a list without prices
            cuts = [(i, None) for i in range(len(lines)) if i == 0 or lines[i][0] != lines[i - 1][0]]
    if cuts[0][0] > 0:                          # the text before the first item is kept and screened too
        cuts.insert(0, (0, None))
    items: list[Item] = []
    for (a, no), (b, _) in zip(cuts, cuts[1:] + [(len(lines), None)]):
        text = _join(lines[a:b])
        if not text:
            continue
        if not no and len(text) < MIN_ITEM and items:       # a stray line belongs to the item before it
            items[-1].text = (items[-1].text + "\n" + text)[:MAX_ITEM * 4]
            continue
        items.append(Item(no, lines[a][0], text))
    out: list[Item] = []
    for it in items:                            # nothing is cut off: a long piece becomes several
        parts = [it.text[k:k + MAX_ITEM] for k in range(0, max(len(it.text) - 300, 1), MAX_ITEM - 300)]
        out.extend(Item(it.number, it.page, p, item_price(p)) for p in parts)
    return out


if __name__ == "__main__":
    try:
        result = _main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
    except Exception as e:  # noqa: BLE001
        result = {"error": f"the PDF could not be opened ({type(e).__name__})"}
    sys.stdout.write(json.dumps(result))

"""Author lists the collector cares about (RTS required reading, Beeke list, ...).
Each lists/*.json file: {"name": ..., "authors": [...], "aliases": {name: [...]}}.
Matching uses the same name variants as screening (e.g. 'Owen, John')."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .screen import AuthorIndex, fold, whole_name_ids

_LISTS: list[tuple[str, AuthorIndex]] | None = None
_KEYS: dict[str, set[tuple[str, str]]] = {}

_SKIP = {"rev", "reverend", "dr", "st", "saint", "sir", "jr", "sr", "the", "de", "van", "von", "of"}


def _parts(name: str) -> tuple[str, str] | None:
    """(first name or initial, surname) — 'Charles H Spurgeon' -> ('charles', 'spurgeon')."""
    n = fold(re.sub(r"\(.*?\)", " ", name or ""))
    if "," in n:
        last, first = [p.strip() for p in n.split(",", 1)]
        n = f"{first} {last}"
    words = [w for w in re.findall(r"[a-z']+", n) if w not in _SKIP]
    if len(words) < 2:
        return None
    return words[0], words[-1]


def _compatible(a: tuple[str, str], b: tuple[str, str]) -> bool:
    if a[1] != b[1]:
        return False
    f1, f2 = a[0], b[0]
    return f1 == f2 or (len(f1) == 1 and f2.startswith(f1)) or (len(f2) == 1 and f1.startswith(f2))


def load(folder: str | Path = Path(__file__).resolve().parents[1] / "lists"):
    global _LISTS
    _LISTS = []
    for p in sorted(Path(folder).glob("*.json")):
        d = json.loads(p.read_text())
        aliases = d.get("aliases", {})
        _LISTS.append((d["name"], AuthorIndex.build(
            [(i, n, aliases.get(n, [])) for i, n in enumerate(d["authors"])])))
        _KEYS[d["name"]] = {k for n in d["authors"] for k in [_parts(n)] if k}
    return _LISTS


def lists_for(*names: str | None) -> list[str]:
    """Which lists the person (given by one or more name spellings) appears on."""
    if _LISTS is None:
        load()
    expanded = []
    for n in names:
        if n:
            expanded += [n, re.sub(r"\(.*?\)", " ", n)] + re.findall(r"\(([^)]*)\)", n)
    names = [x.strip() for x in expanded if x and x.strip()]
    out = []
    for list_name, idx in _LISTS:
        for n in names:
            if not n:
                continue
            k = _parts(n)
            if whole_name_ids(n, idx) or (k and any(_compatible(k, x) for x in _KEYS.get(list_name, ()))):
                out.append(list_name)
                break
    return out

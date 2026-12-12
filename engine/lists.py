"""Author lists the collector cares about (RTS required reading, Beeke list, ...).
Each lists/*.json file: {"name": ..., "authors": [...], "aliases": {name: [...]}}.
Matching uses the same name variants as screening (e.g. 'Owen, John')."""
from __future__ import annotations

import json
from pathlib import Path

from .screen import AuthorIndex, fold

_LISTS: list[tuple[str, AuthorIndex]] | None = None


def load(folder: str | Path = Path(__file__).resolve().parents[1] / "lists"):
    global _LISTS
    _LISTS = []
    for p in sorted(Path(folder).glob("*.json")):
        d = json.loads(p.read_text())
        aliases = d.get("aliases", {})
        _LISTS.append((d["name"], AuthorIndex.build(
            [(i, n, aliases.get(n, [])) for i, n in enumerate(d["authors"])])))
    return _LISTS


def lists_for(*names: str | None) -> list[str]:
    """Which lists the person (given by one or more name spellings) appears on."""
    if _LISTS is None:
        load()
    out = []
    for list_name, idx in _LISTS:
        for n in names:
            if n and idx.find(fold(n)):
                out.append(list_name)
                break
    return out

"""Pull author names out of the required-reading sections of harvested RTS syllabi.
usage: python tools/rts_authors.py <folder of .txt> > lists/rts.json"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

START = re.compile(r"required\s+(?:texts?|reading|readings|books|textbooks)|texts?\s+required|"
                   r"assigned\s+(?:texts?|reading)|course\s+texts?|required\s+materials", re.I)
STOP = re.compile(r"recommended|supplement|optional|not\s+required|further\s+reading|"
                  r"course\s+(?:schedule|requirements|outline|calendar)|grading|assignments|"
                  r"class\s+schedule|bibliography\s+for\s+further", re.I)
# "Calvin, John." / "Van Dixhoorn, Chad" / "Owen, John" / "Bavinck, Herman" / "Packer, J. I."
SURFIRST = re.compile(r"^\s*(?:\d+[.)]\s*|[•\-–*]\s*)?((?:[A-Z][a-zà-ÿ'’]+[- ])?(?:van |de |à |a |von |Van |De )?"
                      r"[A-Z][a-zà-ÿ'’]+(?:-[A-Z][a-zà-ÿ'’]+)?),\s+([A-Z][a-zà-ÿ'’]+(?:\s+[A-Z]\.)*|"
                      r"(?:[A-Z]\.\s*){1,3})(?=[\s.,])")
# "John Calvin, Institutes" / "Richard Baxter, The Reformed Pastor"
FIRSTSUR = re.compile(r"^\s*(?:\d+[.)]\s*|[•\-–*]\s*)?((?:[A-Z][a-z]+|[A-Z]\.)(?:\s+(?:[A-Z]\.|[A-Z][a-z]+)){0,2}\s+"
                      r"(?:van\s+|de\s+)?[A-Z][a-zA-Z'’-]+),\s+(?:[A-Z\"“]|The\b)")
LEAD_JUNK = {"The", "On", "In", "An", "A", "Through", "Introducing", "Introduction", "Biblical", "Great",
             "Accents", "Jonah", "Discourse", "Priest", "Bible", "Novum", "Grammarly’s", "Mary", "Kate", "Henry"}
NOT_NAMES = {"Seminary", "College", "Copilot", "Washington", "Nestle", "Flows", "Turabian", "Robert's", "Grand Rapids", "New York", "Downers Grove", "Wheaton", "Phillipsburg", "Edinburgh", "Carlisle",
             "Nashville", "Oxford", "Cambridge", "London", "Chicago", "Louisville", "Philadelphia", "Ross-shire",
             "Fearn", "Orlando", "Charlotte", "Jackson", "Atlanta", "Dallas", "Houston", "Week", "Class",
             "Session", "Chapter", "Chapters", "Pages", "Page", "Vol", "Volume", "Part"}


SINGLE = ["Augustine", "Athanasius", "Anselm", "Irenaeus", "Tertullian", "Chrysostom", "Basil of Caesarea",
          "Gregory of Nyssa", "Gregory of Nazianzus", "Cyril of Alexandria", "Ambrose", "Jerome", "Origen",
          "Boethius", "Bernard of Clairvaux", "Thomas à Kempis", "Thomas a Kempis", "Aquinas", "Pascal", "Erasmus",
          "Justin Martyr", "Ignatius of Antioch", "Polycarp", "Clement of Alexandria", "Cyprian", "Hilary of Poitiers",
          "John of Damascus", "Bonaventure", "Wycliffe", "Hus", "Savonarola"]
SINGLE_RE = re.compile(r"\b(" + "|".join(re.escape(x) for x in SINGLE) + r")\b")


def sections(text: str):
    lines = text.splitlines()
    on = False
    for ln in lines:
        if START.search(ln):
            on = True
            continue
        if on and STOP.search(ln) and len(ln) < 120:
            on = False
        if on:
            yield ln


def main(folder: Path):
    found: dict[str, set[str]] = defaultdict(set)
    for f in sorted(folder.glob("*.txt")):
        for ln in sections(f.read_text(errors="ignore")):
            for sm in SINGLE_RE.finditer(ln):
                found[sm.group(1)].add(f.name)
            m = SURFIRST.match(ln)
            if m:
                last, first = m.group(1).strip(), m.group(2).strip()
                name = f"{first} {last}"
            else:
                m = FIRSTSUR.match(ln)
                if not m:
                    continue
                name = m.group(1).strip()
            toks = name.split()
            while toks and toks[0] in LEAD_JUNK:
                toks = toks[1:]
            name = " ".join(toks)
            if any(w in name for w in NOT_NAMES) or len(toks) < 2 or len(name) < 5:
                continue
            found[re.sub(r"\s+", " ", name)].add(f.name)
    authors = sorted(found)
    json.dump({"name": "RTS required reading",
               "sources": ["Required-reading sections of public RTS course syllabi (cdn.rts.edu), 2023–2026"],
               "syllabi_read": len(list(folder.glob("*.txt"))),
               "authors": authors,
               "evidence": {a: sorted(found[a])[:5] for a in authors}}, sys.stdout, indent=1, ensure_ascii=False)


if __name__ == "__main__":
    main(Path(sys.argv[1]))

"""Deterministic first-pass screening of EVERY lot.

A lot becomes a 'candidate' (sent to the AI) if:
  * it names a registered author AND contains any manuscript/letter term, or
  * it contains a strong manuscript term AND a clergy/religious term
    (catches anonymous or lesser-known preachers' sermons and clergy papers).
Everything else is 'screened_out' — but stored, with its hits, so the decision
can be audited later.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field


def fold(s: str) -> str:
    """lowercase, strip accents, normalise apostrophes/whitespace."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("’", "'").replace("‘", "'").replace("ß", "ss")
    return re.sub(r"\s+", " ", s).strip().lower()


# Strong = signals handwriting by itself. Weak = needs an author name too.
STRONG_MS_TERMS = [
    # English
    r"autograph", r"holograph", r"manuscripts?", r"\bmss?\b\.?", r"handwritten", r"hand-written",
    r"in (his|her) (own )?hand", r"a\.? ?l\.? ?s\b", r"a\.? ?n\.? ?s\b",
    r"autograph letter", r"sermon notes?", r"notebooks?", r"diary", r"diaries", r"commonplace book",
    r"marginalia", r"annotat(ed|ions?) by", r"his annotations", r"holograph", r"draft",
    r"lecture notes", r"in ink", r"\bink\b", r"pencil",
    # German
    r"eigenhandig", r"handschrift", r"handschriftlich", r"manuskript", r"tagebuch", r"\be\.? ?br\.?",
    r"autograph(en)?", r"brief mit u",
    # French
    r"autographe", r"manuscrit", r"l\.? ?a\.? ?s\b", r"de sa main", r"carnet",
    # Dutch
    r"eigenhandig", r"handgeschreven",
    # Latin / Italian / Spanish
    r"manu propria", r"autographum", r"autografo", r"autografa", r"manoscritt[oa]", r"manuscrito",
    r"autografo", r"carta autografa",
]
WEAK_MS_TERMS = [
    r"letters?", r"correspondence", r"sermons?", r"journal", r"papers", r"archive", r"fragment",
    r"hymns?", r"prayers?", r"signed", r"inscribed", r"annotated", r"postcard", r"note",
    r"brief", r"briefe", r"predigt(en)?", r"lettre", r"lettres", r"preek", r"epistola", r"lettera",
    r"carta", r"documents?", r"\bls\b", r"\bdocument signed\b",
]
CLERGY_TERMS = [
    r"sermons?", r"preach(er|ing|ed)", r"minister", r"reverend", r"\brev\b\.?", r"pastor", r"divine",
    r"puritan", r"chaplain", r"missionar(y|ies)", r"hymns?", r"theolog", r"evangelical", r"methodist",
    r"baptist", r"presbyter", r"congregational", r"huguenot", r"reformer", r"reformation", r"clergy",
    r"clergyman", r"vicar", r"rector", r"curate", r"dissent(er|ing)", r"nonconformist", r"covenanter",
    r"pfarrer", r"prediger", r"pasteur", r"predikant", r"dominee", r"protestant", r"bible",
    r"scripture", r"gospel", r"abolition",
]


def _compile(terms):
    return re.compile(r"(?<![a-z])(" + "|".join(terms) + r")(?![a-z])")


STRONG_RE = _compile(STRONG_MS_TERMS)
WEAK_RE = _compile(WEAK_MS_TERMS)
CLERGY_RE = _compile(CLERGY_TERMS)


def name_variants(name: str) -> set[str]:
    """'Charles Haddon Spurgeon' -> {'charles haddon spurgeon', 'spurgeon, charles haddon',
    'spurgeon, charles', 'charles spurgeon', 'c. h. spurgeon', 'c.h. spurgeon', 'spurgeon, c. h.', ...}"""
    n = fold(name)
    n = re.sub(r"\s*\(.*?\)\s*", " ", n).strip()
    out = {n}
    if "," in n:  # already 'Surname, First'
        last, first = [p.strip() for p in n.split(",", 1)]
        n = f"{first} {last}".strip()
        out.add(n)
    parts = n.split()
    # Single-word names (Erasmus, Savonarola) and 'X of Y' names stay as-is.
    if len(parts) >= 2 and " of " not in n and not n.startswith(("thomas a kempis",)):
        suffixes = {"jr", "jr.", "sr", "sr.", "ii", "iii"}
        core = [p for p in parts if p not in suffixes]
        if len(core) >= 2:
            last, firsts = core[-1], core[:-1]
            out.add(f"{last}, {' '.join(firsts)}")
            out.add(f"{last}, {firsts[0]}")
            out.add(f"{firsts[0]} {last}")
            initials = [f[0] + "." for f in firsts]
            out.add(f"{' '.join(initials)} {last}")
            out.add(f"{''.join(initials)} {last}")
            out.add(f"{last}, {' '.join(initials)}")
            out.add(f"{last}, {initials[0]}")
    return {v for v in out if len(v) >= 4}


@dataclass
class AuthorIndex:
    variant_to_ids: dict[str, set[int]] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    regex: re.Pattern | None = None
    shared: set[int] = field(default_factory=set)      # names other people carry too (see build)

    @classmethod
    def build(cls, authors: list[tuple[int, str, list[str]]]) -> "AuthorIndex":
        """Two marks an author's list of spellings may hold:
        '=J. Hudson Taylor'  this exact spelling only, with none of the shortened forms worked out from it
                             (they would include 'J. Taylor', who is mostly somebody else);
        '~shared'            a name other people carry too (Rowland Hill, the preacher and the postal reformer):
                             a listing that names him goes to the AI like any other, but the name alone never
                             counts as the listed man. Who wrote it is judged as for a writer not on the list."""
        idx = cls()
        for aid, name, aliases in authors:
            idx.names[aid] = name
            for nm in [name, *(aliases or [])]:
                if nm.strip() == "~shared":
                    idx.shared.add(aid)
                    continue
                for v in ({fold(nm.strip()[1:])} if nm.strip().startswith("=") else name_variants(nm)):
                    idx.variant_to_ids.setdefault(v, set()).add(aid)
        if idx.variant_to_ids:
            alts = sorted(idx.variant_to_ids, key=len, reverse=True)
            # (?<![a-z]\. ) stops 'e. lawrence' matching inside 't. e. lawrence'
            idx.regex = re.compile(r"(?<![a-z])(?<![a-z]\. )(?<![a-z]\.)(" + "|".join(re.escape(a) for a in alts)
                                   + r")(?![a-z])")
        return idx

    def find(self, folded_text: str) -> dict[int, list[str]]:
        hits: dict[int, list[str]] = {}
        if not self.regex:
            return hits
        for m in self.regex.finditer(folded_text):
            for aid in self.variant_to_ids.get(m.group(1), ()):
                hits.setdefault(aid, [])
                if m.group(1) not in hits[aid]:
                    hits[aid].append(m.group(1))
        return hits


@dataclass
class ScreenResult:
    candidate: bool
    author_ids: list[int]
    hits: dict

    @property
    def stage(self) -> str:
        return "candidate" if self.candidate else "screened_out"


def screen(text: str, index: AuthorIndex) -> ScreenResult:
    t = fold(text)
    authors = index.find(t)
    strong = sorted({m.group(1) for m in STRONG_RE.finditer(t)})
    weak = sorted({m.group(1) for m in WEAK_RE.finditer(t)})
    clergy = sorted({m.group(1) for m in CLERGY_RE.finditer(t)})
    candidate = bool(authors and (strong or weak)) or bool(strong and clergy)
    rule = ("author+term" if authors and (strong or weak)
            else "manuscript+clergy" if strong and clergy else None)
    return ScreenResult(candidate, sorted(authors),
                        {"authors": {str(k): v for k, v in authors.items()}, "strong": strong[:10],
                         "weak": weak[:10], "clergy": clergy[:10], "rule": rule})


TITLE_WORDS = {"rev", "reverend", "revd", "dr", "st", "saint", "sir", "the", "mr", "mrs", "bishop", "pastor",
               "jr", "sr", "ii", "iii", "dd", "d d", "of", "and"}


def whole_name_ids(name: str, index: "AuthorIndex") -> list[int]:
    """Registered authors whose name accounts for the WHOLE name given (titles aside).
    'Martin Luther King Jr.' is not 'Martin Luther'; 'T. E. Lawrence' is not 'Edward Lawrence'."""
    t = fold(name)
    strip = sorted(TITLE_WORDS - {"of", "and", "the", "d d"}, key=len, reverse=True)
    t = re.sub(r"(?<![a-z])(" + "|".join(strip) + r")\.?(?![a-z])", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,")
    out = []
    if not index.regex:
        return out
    for m in index.regex.finditer(t):
        rest = (t[:m.start()] + " " + t[m.end():])
        words = [w for w in re.findall(r"[a-z]+", rest) if w not in TITLE_WORDS and len(w) > 1]
        if not words:
            out.extend(index.variant_to_ids.get(m.group(1), ()))
    return sorted(set(out) - index.shared)

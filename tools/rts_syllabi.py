"""Collect RTS course syllabi (public PDFs) and save the text of each one's
required-reading section, so the authors can be turned into the 'RTS list'.
Run by the 'harvest' workflow; output goes to the 'lists' branch."""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.fetch import Fetcher  # noqa: E402
from engine.settings import Settings  # noqa: E402

CAMPUSES = ["orlando", "charlotte", "jackson", "washington-dc", "atlanta", "new-york-city", "houston",
            "dallas", "global", "memphis", "online"]
YEARS = re.compile(r"/uploads/(2025|2026)/")


def main(out: Path):
    f = Fetcher(Settings().user_agent)
    out.mkdir(parents=True, exist_ok=True)
    pdfs: dict[str, str] = {}
    report = {"campus_pages": {}, "pdfs": []}
    # RTS's new website no longer lists syllabi publicly, but the PDFs themselves are still
    # published on cdn.rts.edu. The Internet Archive's index lists the ones it has seen.
    for year in ("2023", "2024", "2025", "2026"):
        cdx = ("https://web.archive.org/cdx/search/cdx?url=cdn.rts.edu/wp-content/uploads/"
               f"{year}/&matchType=prefix&output=json&fl=original&collapse=urlkey&limit=20000")
        r = f.client.get(cdx, timeout=120)
        report["campus_pages"][f"archive-index-{year}"] = r.status_code
        if r.status_code != 200:
            continue
        for row in r.json()[1:]:
            u = row[0].split("?")[0].replace("http://", "https://")
            name = u.rsplit("/", 1)[-1].lower()
            if name.endswith(".pdf") and re.search(r"syllab|\b[a-z]{2}\d{4}|[a-z]{2}[-_ ]?\d{4}", name):
                pdfs.setdefault(u, "archive-index")
    for url, campus in sorted(pdfs.items()):
        r = f.client.get(url) if f.allowed(url)[0] else None
        entry = {"url": url, "campus": campus}
        if r is None or r.status_code != 200:
            entry["status"] = "failed" if r is not None else "robots"
            report["pdfs"].append(entry)
            continue
        try:
            text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(r.content)).pages)
        except Exception as e:  # noqa: BLE001
            entry["status"] = f"unreadable: {e}"
            report["pdfs"].append(entry)
            continue
        if not re.search(r"required|reading", text, re.I):
            entry["status"] = "not a syllabus"
            report["pdfs"].append(entry)
            continue
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", url.rsplit("/", 1)[-1])[:120] + ".txt"
        (out / name).write_text(text)
        entry.update(status="ok", file=name, chars=len(text))
        report["pdfs"].append(entry)
        import time
        time.sleep(1)
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({"campus_pages": report["campus_pages"], "pdfs": len(report["pdfs"]),
                      "ok": sum(1 for p in report["pdfs"] if p["status"] == "ok")}, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "lists/rts"))

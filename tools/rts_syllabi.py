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
    for c in CAMPUSES:
        url = f"https://rts.edu/campuses/{c}/students/course-syllabi/"
        r = f.get(url, 2)
        report["campus_pages"][c] = r.status if r.ok else f"{r.status} {r.reason}"
        if not r.ok:
            continue
        for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
            h = a["href"]
            if h.lower().endswith(".pdf") and YEARS.search(h):
                pdfs.setdefault(h, c)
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
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", url.rsplit("/", 1)[-1])[:120] + ".txt"
        (out / name).write_text(text)
        entry.update(status="ok", file=name, chars=len(text))
        report["pdfs"].append(entry)
        import time
        time.sleep(2)
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({"campus_pages": report["campus_pages"], "pdfs": len(report["pdfs"]),
                      "ok": sum(1 for p in report["pdfs"] if p["status"] == "ok")}, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "lists/rts"))

"""python -m engine run | selftest | list-sources | probe URL [URL ...]"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit

from . import sources
from .db import DB, connect
from .fetch import Fetcher
from .settings import Settings


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cmd = argv[0] if argv else "run"
    s = Settings()

    if cmd == "probe":
        # Save raw pages so Claude can read a site's structure and write its settings.
        f = Fetcher(s.user_agent)
        out = Path("probes")
        out.mkdir(exist_ok=True)
        summary = []
        for i, url in enumerate(argv[1:]):
            if url.startswith("render:"):
                url = url[len("render:"):]
                r = f.get_rendered(url, 5, wait_ms=8000)
            else:
                r = f.get(url, 5)
            name = f"{urlsplit(url).netloc}-{i:02d}.html"
            if r.text:
                (out / name).write_text(r.text)
            summary.append({"url": url, "status": r.status, "code": r.code, "reason": r.reason,
                            "file": name if r.text else None, "bytes": len(r.text)})
        (out / "summary.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary, indent=2))
        return 0

    db = DB(connect(s))

    if cmd == "selftest":
        ok = True
        def check(label, fn):
            nonlocal ok
            try:
                print(f"PASS  {label}: {fn()}")
            except Exception as e:  # noqa: BLE001
                ok = False
                print(f"FAIL  {label}: {type(e).__name__}: {e}")
        check("config row", lambda: db.config()["tz"])
        check("authors", lambda: db.one("select count(*) n from engine.authors")["n"])
        check("sources (enabled/total)", lambda: db.one(
            "select count(*) filter (where enabled) || '/' || count(*) n from engine.sources")["n"])
        check("inventory readable via bridge (incl. hidden)", lambda: len(db.inventory()))
        def no_direct():
            try:
                db.q("select 1 from public.watch_manuscripts limit 1")
            except Exception:  # noqa: BLE001
                return "direct access correctly refused"
            raise AssertionError("engine role can read watch_manuscripts directly!")
        check("production tables protected", no_direct)
        if s.llm_api_key:
            from .classify import Classifier
            c = Classifier(s.llm_base_url, s.llm_api_key, s.llm_model, 0)
            check(f"AI ({s.llm_model})", lambda: c.classify(
                "Autograph letter signed by Charles Haddon Spurgeon to a deacon, 2 pages, 1879, "
                "written entirely in his hand.", True).verdict)
        else:
            ok = False
            print("FAIL  AI: MW_LLM_API_KEY not set")
        return 0 if ok else 1

    if cmd == "list-sources":
        for r in db.q("""select id, kind, name, base_url, enabled, gap_note from engine.sources
                         order by kind, name"""):
            print(f"SRC\t{r['id']}\t{r['kind']}\t{r['name']}\t{r['base_url'] or ''}\t"
                  f"{'ON' if r['enabled'] else 'off'}\t{r['gap_note'] or ''}")
        return 0

    if cmd == "run":
        from .runner import run
        fetcher = Fetcher(s.user_agent)
        try:
            report = sources.sync(db, fetcher)
            if report:
                print("SOURCE SETTINGS:", json.dumps(report, indent=2, default=str))
            stats = run(s, db, fetcher)
        finally:
            fetcher.close()
        print(json.dumps(stats, indent=2, default=str))
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

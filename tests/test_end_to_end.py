"""End-to-end against a real Postgres holding a copy of the production schema
(tests/stub_supabase.sql + SETUP.sql), a simulated auction website and a fake AI.
Run with MW_TEST_ADMIN_DSN set (see README); skipped otherwise."""
import json
import os
import re

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from engine import runner, sources
from engine.classify import Classifier
from engine.db import DB
from engine.fetch import Fetcher
from engine.settings import Settings

ADMIN = os.environ.get("MW_TEST_ADMIN_DSN")
pytestmark = pytest.mark.skipif(not ADMIN, reason="MW_TEST_ADMIN_DSN not set")
OWNER = "11111111-1111-1111-1111-111111111111"

SALES = """<html><body><a class=sale href="/auction/77">Books &amp; Manuscripts, closes 1 Jan 2099</a></body></html>"""
PAGE1 = """<html><p>Lots 1-2 of 3 lots</p>
<div class=lot><a href="/auction/77/lot/1">x</a><h3>BEZA, Theodore</h3>
  <p class=d>Autograph letter signed, in Latin, to Heinrich Bullinger, Geneva 1572, written entirely in his hand.</p></div>
<div class=lot><a href="/auction/77/lot/2">x</a><h3>A Victorian teapot</h3><p class=d>Silver, hallmarked.</p></div>
<a class=next href="/auction/77?page=2">next</a></html>"""
PAGE2 = """<html><p>Lots 3-3 of 3 lots</p>
<div class=lot><a href="/auction/77/lot/3">x</a><h3>NEWTON, John</h3>
  <p class=d>Autograph letter signed by John Newton to William Cowper, Olney 1780, 3 pages.</p></div></html>"""


def site(request: httpx.Request) -> httpx.Response:
    p, q = request.url.path, request.url.query.decode()
    if p == "/robots.txt":
        return httpx.Response(200, text="User-agent: *\nAllow: /\n")
    if p == "/auctions":
        return httpx.Response(200, text=SALES)
    if p == "/auction/77" and "page=2" in q:
        return httpx.Response(200, text=PAGE2)
    if p == "/auction/77":
        return httpx.Response(200, text=PAGE1)
    return httpx.Response(404)


def fake_ai(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    listing = body["messages"][1]["content"]
    if "written entirely in his hand" in listing:
        out = {"author": "Theodore Beza", "protestant_christian_author": "yes",
               "handwriting": "confirmed_author_hand", "signature_only": False, "item_type": "letter",
               "availability": "open", "handwriting_quotes": ["written entirely in his hand"],
               "other_quotes": ["Geneva 1572"], "reason": "ALS"}
    else:
        out = {"author": "John Newton", "protestant_christian_author": "yes",
               "handwriting": "confirmed_author_hand", "signature_only": False, "item_type": "letter",
               "availability": "open", "handwriting_quotes": ["Autograph letter signed by John Newton"],
               "other_quotes": [], "reason": "ALS"}
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out)}}]})


@pytest.fixture()
def dbs(tmp_path):
    admin = psycopg.connect(ADMIN, autocommit=True, row_factory=dict_row)
    admin.execute("drop database if exists mw_e2e")
    admin.execute("create database mw_e2e")
    dsn = re.sub(r"/[^/?]+(\?|$)", r"/mw_e2e\1", ADMIN)
    a = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    root = os.path.dirname(os.path.dirname(__file__))
    a.execute(open(os.path.join(root, "tests/stub_supabase.sql")).read())
    a.execute(open(os.path.join(root, "SETUP.sql")).read())
    a.execute("alter role mw_engine password 'testpw'")
    a.execute("update public.watch_targets set url = 'https://house.test' where target = 'Example House'")
    host = psycopg.conninfo.conninfo_to_dict(dsn)
    w = psycopg.connect(host=host.get("host", "localhost"), port=host.get("port", 5432), dbname="mw_e2e",
                        user="mw_engine", password="testpw", autocommit=True, row_factory=dict_row)
    (tmp_path / "house.json").write_text(json.dumps({
        "name": "Example House", "adapter": "html", "crawl_delay_s": 1,
        "config": {"sales_url": "https://house.test/auctions", "sale_link": "a.sale",
                   "sale_id_regex": r"/auction/(\d+)", "lot": "div.lot", "lot_id_regex": r"/lot/(\d+)",
                   "lot_title": "h3", "lot_desc": "p.d", "next_page": "a.next",
                   "stated_total_regex": r"of (\d+) lots"}}))
    yield a, DB(w), tmp_path
    w.close(); a.close()
    admin.execute("drop database mw_e2e with (force)")


def test_full_cycle(dbs, monkeypatch):
    admin, db, srcdir = dbs
    monkeypatch.setattr("time.sleep", lambda s: None)
    fetcher = Fetcher("test", client=httpx.Client(transport=httpx.MockTransport(site)))
    clf = Classifier("https://ai.test/", "k", "fake-model", 0, client=httpx.Client(transport=httpx.MockTransport(fake_ai)))
    monkeypatch.setattr(runner, "Fetcher", lambda ua: fetcher)
    monkeypatch.setattr(runner, "Classifier", lambda *a, **k: clf)

    # engine role cannot touch production tables directly
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.q("select * from public.watch_manuscripts")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.q("update public.watch_manuscripts set starred = false")

    # source settings load and verify -> enabled
    rep = sources.sync(db, fetcher, srcdir)
    assert rep[0]["enabled"], rep

    s = Settings(llm_api_key="k", time_budget_min=10)
    stats = runner.run(s, db)
    assert stats["failed"] == 0, stats
    assert stats["inserted"] == 1, stats      # Beza is new
    assert stats["updated"] == 1, stats       # Newton matched the HIDDEN existing item, not re-added

    beza = admin.execute("select * from public.watch_manuscripts where author = 'Theodore Beza' and id like 'mw-%'").fetchone()
    assert beza and not beza["starred"] and not beza["hidden"] and str(beza["user_id"]) == OWNER

    hidden = admin.execute("select * from public.watch_manuscripts where id = 'ms-hidden'").fetchone()
    assert hidden["hidden"] is True and str(hidden["first_found"]).startswith("2026-02-01")
    starred = admin.execute("select * from public.watch_manuscripts where id = 'ms-1'").fetchone()
    assert starred["starred"] is True
    assert admin.execute("select count(*) n from public.watch_manuscripts").fetchone()["n"] == 3

    cov = admin.execute("select * from engine.sale_coverage").fetchone()
    assert cov["status"] == "complete" and cov["enumerated"] == 3 and cov["stated_lot_count"] == 3
    legacy = admin.execute("select * from public.watch_coverage where work_key = 'catalogue:77'").fetchone()
    assert legacy["status"] == "complete" and legacy["checked_count"] == 3 and legacy["total_count"] == 3
    run = admin.execute("select * from public.watch_runs order by id desc limit 1").fetchone()
    assert run["ended_at"] is not None


def test_incomplete_catalogue_never_complete(dbs, monkeypatch):
    admin, db, srcdir = dbs
    monkeypatch.setattr("time.sleep", lambda s: None)

    def broken(req):  # page 2 refuses us
        if "page=2" in req.url.query.decode():
            return httpx.Response(403)
        return site(req)
    fetcher = Fetcher("test", client=httpx.Client(transport=httpx.MockTransport(broken)))
    clf = Classifier("https://ai.test/", "k", "m", 0, client=httpx.Client(transport=httpx.MockTransport(fake_ai)))
    monkeypatch.setattr(runner, "Fetcher", lambda ua: fetcher)
    monkeypatch.setattr(runner, "Classifier", lambda *a, **k: clf)
    sources.sync(db, fetcher, srcdir)
    runner.run(Settings(llm_api_key="k", time_budget_min=10), db)
    cov = admin.execute("select * from engine.sale_coverage").fetchone()
    assert cov["status"] == "blocked" and cov["enumerated"] == 2
    legacy = admin.execute("select status from public.watch_coverage where work_key = 'catalogue:77'").fetchone()
    assert legacy["status"] == "blocked"
    probs = admin.execute("select kind from engine.problems").fetchall()
    assert any(p["kind"] == "blocked_task" for p in probs)


def test_checkpoint_resume(dbs, monkeypatch):
    admin, db, srcdir = dbs
    monkeypatch.setattr("time.sleep", lambda s: None)
    fetcher = Fetcher("test", client=httpx.Client(transport=httpx.MockTransport(site)))
    sources.sync(db, fetcher, srcdir)
    db.enqueue_cycle()
    # run discover only
    t = db.lease("w1"); assert t["kind"] == "discover_sales"
    ctx = runner.Context(db, Settings(), fetcher, None, 1e12, 0)
    db.complete(t["id"], *runner.h_discover_sales(ctx, t))
    t = db.lease("w1"); assert t["kind"] == "enumerate_sale"
    # simulate a crash after page 1: checkpoint written, lease expires
    adapter = runner.make_adapter(db.source(t["source_id"]), fetcher)
    page = adapter.fetch_page("sale", {}, sale=db.sale(t["sale_id"]))
    runner.intake(ctx, db.source(t["source_id"]), t["sale_id"], page.lots)
    db.checkpoint(t["id"], {"page": 2, "next_url": page.next_url, "ids": [l.external_id for l in page.lots], "stated": 3})
    admin.execute("update engine.tasks set lease_until = now() - interval '1 minute' where id = %s", (t["id"],))
    admin.execute("update engine.tasks set not_before = now() + interval '1 day' where kind = 'classify'")
    t2 = db.lease("w2")
    assert t2["id"] == t["id"] and t2["checkpoint"]["page"] == 2 and t2["attempts"] == 2
    outcome, res = runner.h_enumerate_sale(ctx, t2)
    assert outcome == "complete" and res["checked"] == 3


def test_publish_never_changes_preferences(dbs):
    admin, db, _ = dbs
    mid, ins = db.publish({"id": "ms-1", "author": "x", "description": "new text", "listing_url": "https://z",
                           "status": None, "evidence": {"k": 1}})
    assert not ins
    r = admin.execute("select * from public.watch_manuscripts where id = 'ms-1'").fetchone()
    assert r["starred"] and not r["hidden"] and str(r["first_found"]).startswith("2026-01-01")
    assert r["description"] == "new text" and r["listing_url"] == "https://example.com/lot/1"
    # another user's row can't be touched
    admin.execute("""insert into public.watch_manuscripts(id,user_id,author,description,listing_url)
                     values ('other','22222222-2222-2222-2222-222222222222','A','B','C')""")
    with pytest.raises(psycopg.Error):
        db.publish({"id": "other", "author": "x", "description": "y", "listing_url": "z"})


def test_email_source_can_be_created(dbs):
    from engine.runner import email_source
    a, db, _ = dbs
    src = email_source(db)
    assert src["enabled"] and src["verified_at"] is not None
    assert email_source(db)["id"] == src["id"]      # second call finds the same row


def test_slice_check_raises_sliceup():
    import time as _t
    from engine.runner import Context, SliceUp
    c = Context.__new__(Context)
    c.deadline, c.task_deadline = _t.monotonic() + 3600, _t.monotonic() - 1
    try:
        c.check_time()
        assert False, "expected SliceUp"
    except SliceUp:
        pass


def test_parallel_workers_share_sites_politely(dbs):
    """Two workers never read the same site at once; only the main worker screens."""
    admin, db, srcdir = dbs
    s1 = admin.execute("insert into engine.sources (name, kind, base_url) values ('A', 'dealer', 'https://a.test') returning id").fetchone()["id"]
    s2 = admin.execute("insert into engine.sources (name, kind, base_url) values ('B', 'dealer', 'https://b.test') returning id").fetchone()["id"]
    for key, kind, src, pr in [("sw:a", "sweep", s1, 60), ("sw:a2", "sweep", s1, 61), ("sw:b", "sweep", s2, 62),
                               ("cl:1", "classify", s1, 30)]:
        db.enqueue(key, kind, src, priority=pr)
    helper = db.lease("run-w1", classify=False)
    assert helper["key"] == "sw:a"                          # helpers skip AI screening
    main = db.lease("run-w0", classify=True)
    assert main["key"] == "cl:1"                            # main worker screens first
    main2 = db.lease("run-w0", classify=True)
    assert main2["key"] == "sw:b"                           # site A is busy with the helper
    assert db.lease("run-w2", classify=False) is None       # nothing left that isn't busy


def test_name_search_rotation_runs(dbs):
    admin, db, srcdir = dbs
    db.enqueue_cycle()
    runner.rotate_name_searches(db)
    left = admin.execute("""select count(*) n from engine.tasks t join engine.authors a on a.id = t.author_id
                             where t.kind = 'name_search' and t.state = 'queued' and a.tier > 1
                               and (a.id % 7) <> (extract(isodow from engine.cycle_date())::int % 7)""").fetchone()["n"]
    assert left == 0


def test_health_checks_report_problems(dbs):
    admin, db, srcdir = dbs
    admin.execute("""insert into engine.sources (name, kind, base_url, enabled, gap_note)
                     values ('Broken Dealer', 'dealer', 'https://x.test', false, 'adapter not verified: blocked: HTTP 403')""")
    from engine import health
    msgs = [h["msg"] for h in health.checks(db, {"failed": 0})]
    assert any("Broken Dealer is switched off" in m for m in msgs), msgs

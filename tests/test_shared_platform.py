"""Dealers on one website platform (Bibliopolis): eight of them refused about three pages in four with
'429 slow down', and each day's read was given up on after a few pages (Dec 2026). They are now read one
at a time at one shared pace; refused pages wait for a later turn and never end the read for the day."""
import json
import os

import httpx
import pytest

from engine import health, runner
from engine.adapters import Retry
from engine.fetch import Fetcher
from engine.screen import AuthorIndex
from tests.test_end_to_end import dbs  # noqa: F401 (fixture)

needs_db = pytest.mark.skipif(not os.environ.get("MW_TEST_ADMIN_DSN"), reason="MW_TEST_ADMIN_DSN not set")


class FakeDB:
    def __init__(self):
        self.saved = []

    def q(self, sql, args=None):
        return []

    def checkpoint(self, task_id, cp):
        self.saved.append(json.loads(json.dumps(cp)))


class Ctx:
    def __init__(self):
        self.db, self.stats = FakeDB(), {}
        self.index = AuthorIndex.build([(1, "John Owen", [])])

    def check_time(self):
        pass


class Shop:
    """Refuses each item `refusals` times before serving it (-1: always refuses)."""

    def __init__(self, slugs, refusals, platform="bibliopolis"):
        self.cfg = {"lot_id_regex": r"/books/(\d+)", **({"platform": platform} if platform else {})}
        self.urls = [f"https://x.test/pages/books/{s}" for s in slugs]
        self.left = {u: refusals for u in self.urls}
        self.asked = []

    def sitemap_files(self):
        return ["sm"]

    def sitemap_file_entries(self, sm):
        return [(u, None) for u in self.urls]

    def detail_lot(self, url):
        self.asked.append(url)
        if self.left[url]:
            self.left[url] -= 1
            raise Retry(f"HTTP 429 (rate limited) at {url}")
        return url


@pytest.fixture()
def got(monkeypatch):
    out = []
    monkeypatch.setattr(runner, "intake", lambda ctx, src, sale, lots: out.extend(lots))
    return out


def test_refused_items_are_read_later_in_the_same_turn(got):
    shop, ctx = Shop(["1/a", "2/b", "3/c"], refusals=2), Ctx()
    out = runner.sitemap_sweep(ctx, {"id": 1, "checkpoint": None}, {"id": 9, "name": "Shop"}, shop)
    assert out[0] == "complete" and sorted(got) == sorted(shop.urls)
    assert shop.asked[:3] == list(reversed(shop.urls))      # moves on instead of repeating one page; newest first
    assert ctx.stats["shared_platform"]["Shop"] == {"read": 3, "refused": 6}


def test_likely_items_come_before_newer_ones(got):
    shop = Shop(["1/john-owen/autograph-letter", "9/some-novel"], refusals=0)
    runner.sitemap_sweep(Ctx(), {"id": 1, "checkpoint": None}, {"id": 9, "name": "Shop"}, shop)
    assert shop.asked[0].endswith("autograph-letter")


def test_steady_refusal_ends_the_turn_and_keeps_progress(got):
    shop, ctx = Shop([f"{i}/x" for i in range(1, 31)], refusals=-1), Ctx()
    shop.left[shop.urls[-1]] = 0
    with pytest.raises(runner.ComeBackLater):
        runner.sitemap_sweep(ctx, {"id": 1, "checkpoint": None}, {"id": 9, "name": "Shop"}, shop)
    assert len(shop.asked) == 1 + runner.REFUSALS_IN_A_ROW
    assert ctx.db.saved[-1]["done"] == [shop.urls[-1]] and ctx.db.saved[-1]["total"] == 30


def test_stock_list_is_read_again_after_a_day(got):
    shop = Shop(["1/a", "2/new"], refusals=0)
    old = {"todo": [shop.urls[0]], "total": 1, "done": [], "listed_at": 0}
    runner.sitemap_sweep(Ctx(), {"id": 1, "checkpoint": old}, {"id": 9, "name": "Shop"}, shop)
    assert shop.urls[1] in got


def test_other_dealers_still_stop_at_a_refusal(got):
    shop = Shop(["1/a", "2/b"], refusals=1, platform=None)
    with pytest.raises(Retry):
        runner.sitemap_sweep(Ctx(), {"id": 1, "checkpoint": None}, {"id": 9, "name": "Shop"}, shop)


def test_shared_pace_and_no_quick_repeat(monkeypatch):
    asked, slept, clock = [], [], [1000.0]

    def handler(req):
        if req.url.path != "/robots.txt":
            asked.append(str(req.url))
        return httpx.Response(200, text="") if req.url.path == "/robots.txt" else httpx.Response(429, headers={"retry-after": "5"})

    def sleep(s):
        slept.append(s); clock[0] += s
    monkeypatch.setattr("engine.fetch.time.sleep", sleep)
    monkeypatch.setattr("engine.fetch.time.monotonic", lambda: clock[0])
    f = Fetcher("t", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert f.get("https://one.test/a", 20, group="bibliopolis").code == 429
    assert f.get("https://two.test/a", 20, group="bibliopolis").code == 429
    assert len(asked) == 2 and slept == [20]              # one try each; the second dealer waits its turn


def _two_dealers(admin):
    ids = []
    for n in ("Shop A", "Shop B", "Other"):
        cfg = {"sitemap_index": "x", **({} if n == "Other" else {"platform": "bibliopolis"})}
        ids.append(admin.execute("""insert into engine.sources (name, kind, adapter, enabled, verified_at, adapter_config)
                                    values (%s, 'dealer', 'html', true, now(), %s) returning id""",
                                 (n, json.dumps(cfg))).fetchone()["id"])
    return ids


@needs_db
def test_one_reader_per_platform(dbs):  # noqa: F811
    admin, db, _ = dbs
    a, b, other = _two_dealers(admin)
    for sid in (a, b, other):
        db.enqueue(f"sweep:{sid}:t", "sweep", sid)
    first = db.lease("w1", classify=False)
    second = db.lease("w2", classify=False)
    assert first["source_id"] == a and second["source_id"] == other     # B waits: same platform as A
    assert db.lease("w3", classify=False) is None
    db.release(first["id"])
    assert db.lease("w3", classify=False)["source_id"] in (a, b)


@needs_db
def test_health_names_unread_and_stopped_dealers(dbs):  # noqa: F811
    admin, db, _ = dbs
    a, b, other = _two_dealers(admin)
    for sid, state, total, err in ((a, "dead", 500, "HTTP 429 (rate limited) at x"), (b, "queued", 10, None),
                                   (other, "blocked", 10, None)):
        admin.execute("""insert into engine.tasks (key, kind, cycle_date, source_id, state, checkpoint, last_error, result)
                         values (%s, 'sweep', engine.cycle_date(), %s, %s, %s, %s, %s)""",
                      (f"s{sid}", sid, state, json.dumps({"total": total}), err,
                       json.dumps({"reason": "disallowed by robots.txt at x"} if state == "blocked" else {})))
    for sid, n in ((a, 5), (b, 10), (other, 10)):
        for i in range(n):
            admin.execute("insert into engine.lots (source_id, external_id) values (%s, %s)", (sid, str(i)))
    msgs = [m["msg"] for m in health.checks(db, {})]
    assert "Mostly unread so far: Shop A (5 of 500)" in msgs
    assert not any(m.startswith("Shop A: ") for m in msgs)          # listed once, as unread
    assert any(m.startswith("Other: ") and "robots" in m for m in msgs)
    assert not any(m.startswith("Shop B") for m in msgs)


@needs_db
def test_priority_dealer_shares_turns(dbs, monkeypatch):  # noqa: F811
    from engine.settings import Settings
    admin, db, _ = dbs
    a, b, other = _two_dealers(admin)
    admin.execute("update engine.sources set enabled = false where id not in (%s, %s)", (a, b))
    admin.execute("""update engine.sources set adapter_config = adapter_config || '{"priority": 40}' where id = %s""", (a,))
    turns = []

    def sweep(ctx, task):
        turns.append(task["source_id"])
        raise runner.SliceUp() if len(turns) < 3 else runner.TimeUp()
    monkeypatch.setitem(runner.HANDLERS, "sweep", sweep)
    runner.run(Settings(time_budget_min=10), db, Fetcher("t", client=httpx.Client()))
    assert turns[:2] == [a, b]                            # the priority dealer first, then the other one

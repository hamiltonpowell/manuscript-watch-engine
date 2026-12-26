"""Raptis (Dec 2026): 33,000 pages, most of them sold printed books, and a check-you-are-human page on some visits
that ends the day's read. So: what is for sale in the two categories that matter is read daily from the list pages,
and the full stock is read likeliest first, then newest. A real challenge still stops the read."""
import json
import os
from pathlib import Path

import pytest

from engine import health, runner
from engine.adapters import Blocked, HtmlAdapter, Lot
from engine.fetch import classify_response
from engine.screen import AuthorIndex, screen
from tests.test_end_to_end import dbs  # noqa: F401 (fixture)
from tests.test_shared_platform import Ctx, got  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parent
INDEX = AuthorIndex.build([(1, "John Owen", [])])
needs_db = pytest.mark.skipif(not os.environ.get("MW_TEST_ADMIN_DSN"), reason="MW_TEST_ADMIN_DSN not set")


def spec(name):
    return json.loads((ROOT.parent / "sources" / f"{name}.json").read_text())


@pytest.mark.parametrize("name", ["raptis-autographs", "raptis-religion"])
def test_list_page_gives_author_text_and_price(name):
    a = HtmlAdapter({"adapter_config": spec(name)["config"]}, None)
    page = a.parse_page((ROOT / "pages" / "raptis-list.html").read_text(), "https://www.raptisrarebooks.com/x/", 1)
    assert page.stated_total == 518 and [l.external_id for l in page.lots] == ["my-dear-friend", "signed-photograph"]
    lot = page.lots[0]
    assert lot.title == "Owen, John: My Dear Friend." and lot.price.replace(" ", "") == "$1,250.00"
    assert lot.description.endswith("in his own") and "Private" not in lot.description
    # The writer's name stands above the title, not in it. It must reach the first filter.
    assert screen(lot.text, INDEX).candidate and screen(lot.title, INDEX).author_ids
    assert not screen(page.lots[1].text, INDEX).candidate


def test_all_raptis_sources_are_registered_and_share_one_reader():
    names = {s["name"] for s in json.loads((ROOT.parent / "sources" / "_registry_additions.json").read_text())}
    assert {spec("raptis-autographs")["name"], spec("raptis-religion")["name"]} <= names
    assert {spec(n)["config"]["one_reader"] for n in ("raptis", "raptis-autographs", "raptis-religion")} == {"raptis"}


class Shop:
    cfg = {"lot_id_regex": r"/product/([^/]+)", "newest_first": True}

    def __init__(self, items, stop_at=None):
        self.items, self.stop_at, self.asked = items, stop_at, []

    def sitemap_files(self):
        return ["sm"]

    def sitemap_file_entries(self, sm):
        return [(f"https://x.test/product/{s}/", d) for s, d in self.items]

    def detail_lot(self, url):
        slug = url.split("/")[-2]
        if slug == self.stop_at:
            raise Blocked(f"bot challenge / CAPTCHA page (not bypassed) at {url}")
        self.asked.append(slug)
        return url


ITEMS = [("old-novel", "2019-01-01T00:00:00+00:00"), ("novel-first-edition-signed", "2026-12-20T00:00:00+00:00"),
         ("new-novel", "2026-12-25T00:00:00+00:00"), ("someone-autograph-letter", "2020-01-01T00:00:00+00:00"),
         ("john-owen-works", "2024-01-01T00:00:00+00:00")]


def test_likeliest_first_then_signed_then_newest(got):  # noqa: F811
    shop, ctx = Shop(ITEMS), Ctx()
    runner.sitemap_sweep(ctx, {"id": 1, "checkpoint": None}, {"id": 9, "name": "Raptis"}, shop)
    assert shop.asked == ["john-owen-works", "someone-autograph-letter", "novel-first-edition-signed", "new-novel", "old-novel"]
    assert ctx.db.saved[0]["likely"] == 2


def test_stock_list_is_read_again_daily_and_a_challenge_still_stops(got):  # noqa: F811
    old = {"todo": ["https://x.test/product/old-novel/"], "total": 1, "done": [], "listed_at": 0}
    shop = Shop(ITEMS, stop_at="new-novel")
    with pytest.raises(Blocked):
        runner.sitemap_sweep(Ctx(), {"id": 1, "checkpoint": old}, {"id": 9, "name": "Raptis"}, shop)
    assert shop.asked == ["john-owen-works", "someone-autograph-letter", "novel-first-edition-signed"]


def test_a_real_challenge_says_what_gave_it_away():
    r = classify_response("https://x.test/a", 200, "<html><div class='g-recaptcha'></div></html>")
    assert r.status == "blocked" and "CAPTCHA" in r.reason and "g-recaptcha" in r.reason and "HTTP 200" in r.reason
    assert classify_response("https://x.test/a", 200, "<html>g-recaptcha" + "x" * 60000).status == "ok"


def test_list_text_that_is_cut_short_is_read_in_full(monkeypatch):
    asked = []

    class Adapter:
        def detail_description(self, url):
            asked.append(url)
            return "full text " * 100

    class Stop(Exception):
        pass

    class Clf:
        def ask(self, listing):
            assert "full text full text" in listing
            raise Stop

    class DB:
        def lot(self, i):
            return {"id": 1, "stage": "candidate", "verdict": None, "source_id": 9, "description": "x" * 450,
                    "url": "https://x.test/1", "title": "t", "price": None}

        def source(self, i):
            return {"name": "Raptis", "adapter_config": {"short_descriptions": True}}

        def update_lot_description(self, i, d):
            pass

    monkeypatch.setattr(runner, "make_adapter", lambda s, f: Adapter())
    ctx = type("C", (), {"classifier": Clf(), "ai_exhausted": False, "ai_paused_until": 0, "db": DB(), "fetcher": None})()
    with pytest.raises(Stop):
        runner.h_classify(ctx, {"key": "classify:1:x", "payload": {"lot_id": 1}})
    assert asked == ["https://x.test/1"]


def _source(admin, name, cfg):
    return admin.execute("""insert into engine.sources (name, kind, adapter, enabled, verified_at, adapter_config)
                            values (%s, 'dealer', 'html', true, now(), %s) returning id""",
                         (name, json.dumps(cfg))).fetchone()["id"]


@needs_db
def test_one_reader_at_a_time_for_one_website(dbs):  # noqa: F811
    admin, db, _ = dbs
    a = _source(admin, "R1", {"one_reader": "raptis"})
    b = _source(admin, "R2", {"one_reader": "raptis"})
    c, d = _source(admin, "Other", {}), _source(admin, "Other 2", {})
    for sid in (a, b, c, d):
        db.enqueue(f"sweep:{sid}:t", "sweep", sid)
    assert db.lease("w1", classify=False)["source_id"] == a
    assert [db.lease(w, classify=False)["source_id"] for w in ("w2", "w3")] == [c, d]
    assert db.lease("w4", classify=False) is None


@needs_db
def test_banner_says_whether_the_likely_ones_are_read(dbs):  # noqa: F811
    admin, db, _ = dbs
    a = _source(admin, "Raptis X", {"sitemap_index": "x"})
    db.enqueue(f"sweep:{a}:t", "sweep", a)
    t = db.lease("w1", classify=False)["id"]
    for left, words in ((1200, "0 of 33,131; 1,200 likely ones left"), (0, "0 of 33,131; the likely ones are all read")):
        db.checkpoint(t, {"total": 33131, "likely_left": left})
        assert any(f"Raptis X ({words})" in c["msg"] for c in health.checks(db, {})), words


@needs_db
def test_a_stopped_read_can_be_started_again(dbs):  # noqa: F811
    admin, db, _ = dbs
    a = _source(admin, "Raptis Y", {"one_reader": "y"})
    db.enqueue(f"sweep:{a}:t", "sweep", a)
    t = db.lease("w1", classify=False)
    assert db.resume_sweep("Raptis Y") == 0                 # being read right now: left alone
    db.checkpoint(t["id"], {"todo": ["x"], "done": ["x"]})
    db.complete(t["id"], "blocked", {"reason": "bot challenge / CAPTCHA page"})
    assert db.resume_sweep("Raptis Y") == 1
    again = db.lease("w1", classify=False)
    assert again["id"] == t["id"] and not again["checkpoint"]


@needs_db
def test_banner_drops_an_old_stop_once_the_site_is_being_read_again(dbs):  # noqa: F811
    admin, db, _ = dbs
    a = _source(admin, "Raptis Z", {"sitemap_index": "x"})
    db.enqueue(f"sweep:{a}:old", "sweep", a)
    db.complete(db.lease("w1", classify=False)["id"], "blocked", {"reason": "bot challenge / CAPTCHA page"})
    assert "Raptis Z" in [r["name"] for r in health.stopped(db)]
    db.enqueue(f"sweep:{a}:new", "sweep", a)
    t = db.lease("w1", classify=False)["id"]
    db.checkpoint(t, {"todo": ["x", "y"], "done": []})
    assert "Raptis Z" in [r["name"] for r in health.stopped(db)]        # nothing read yet
    db.checkpoint(t, {"todo": ["x", "y"], "done": ["x"]})
    assert "Raptis Z" not in [r["name"] for r in health.stopped(db)]

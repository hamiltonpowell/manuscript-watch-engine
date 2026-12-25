"""A dealer with hundreds of sitemap files must be listed across several turns, with progress kept,
instead of starting over each turn (INLIBRIS, Dec 2026: 311 files, never finished)."""
import pytest

from engine import runner
from engine.screen import AuthorIndex


class FakeDB:
    def __init__(self):
        self.saved = []

    def q(self, sql, args=None):
        return []

    def checkpoint(self, task_id, cp):
        import json
        self.saved.append(json.loads(json.dumps(cp)))


class FakeAdapter:
    cfg = {"lot_id_regex": r"/item/(\w+)$"}

    def __init__(self, n_files):
        self.files = [f"https://x.test/sm{i}.xml" for i in range(n_files)]
        self.read_files, self.read_items = [], []

    def sitemap_files(self):
        return list(self.files)

    def sitemap_file_entries(self, sm):
        self.read_files.append(sm)
        i = self.files.index(sm)
        return [(f"https://x.test/item/a{i}", None)]

    def detail_lot(self, url):
        self.read_items.append(url)
        return url


class Ctx:
    def __init__(self, budget):
        self.db, self.budget = FakeDB(), budget
        self.index = AuthorIndex.build([(1, "John Owen", [])])

    def check_time(self):
        self.budget -= 1
        if self.budget < 0:
            raise runner.SliceUp()


def test_sitemap_listing_resumes_across_slices(monkeypatch):
    monkeypatch.setattr(runner, "intake", lambda ctx, src, sale, lots: None)
    ad = FakeAdapter(60)
    task = {"id": 1, "checkpoint": None}
    turns = 0
    while True:
        turns += 1
        assert turns < 20, "sweep never finished"
        ctx = Ctx(budget=30)
        try:
            out = runner.sitemap_sweep(ctx, task, {"id": 9}, ad)
            break
        except runner.SliceUp:
            task = {"id": 1, "checkpoint": ctx.db.saved[-1]}
    assert out[0] == "complete" and out[1]["total"] == 60
    assert len(ad.read_files) == 60            # each sitemap file read once
    assert sorted(ad.read_items) == sorted(f"https://x.test/item/a{i}" for i in range(60))
    assert len(ad.read_items) == 60            # each item read once
    assert turns > 2


def test_lease_renewed_while_listing(monkeypatch):
    monkeypatch.setattr(runner, "intake", lambda ctx, src, sale, lots: None)
    ad = FakeAdapter(runner.SITEMAP_CP_EVERY * 3)
    ctx = Ctx(budget=10_000)
    runner.sitemap_sweep(ctx, {"id": 1, "checkpoint": None}, {"id": 9}, ad)
    listing_saves = [c for c in ctx.db.saved if "sm_next" in c and "todo" not in c]
    assert len(listing_saves) >= 3

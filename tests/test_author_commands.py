"""add-alias (more spellings for an author already on the list) and mentions (what became of listings
already read that name someone). Made-up listings only."""
import os

import pytest

from engine import __main__ as cli
from engine.screen import AuthorIndex, screen, whole_name_ids
from tests.test_end_to_end import dbs  # noqa: F401 (fixture)

needs_db = pytest.mark.skipif(not os.environ.get("MW_TEST_ADMIN_DSN"), reason="MW_TEST_ADMIN_DSN not set")

VAN_TIL = ["Van Til, Cornelius", "C. Van Til", "Van Til, C.", "C Van Til", "Dr. Cornelius Van Til",
           "Prof. Cornelius Van Til", "Rev. Cornelius Van Til", "Dr. C. Van Til", "Prof. C. Van Til",
           "Dr. Van Til", "Prof. Van Til", "Professor Van Til"]


def test_two_word_surname_with_its_spellings():
    idx = AuthorIndex.build([(1, "Cornelius Van Til", VAN_TIL)])
    for t in ("Cornelius Van Til typed letter signed", "VAN TIL, Cornelius. Letter", "Letter from C. Van Til",
              "Signed by Dr. Cornelius Van Til", "Letter, Prof. C. Van Til", "Autograph letter, Professor Van Til"):
        assert screen(t, idx).author_ids == [1], t
    for t in ("Howard Van Til signed letter", "Salomon van Til, manuscript", "S. van Til, brief"):
        assert screen(t, idx).author_ids == [], t
    assert whole_name_ids("Dr. Cornelius Van Til", idx) == [1]
    assert whole_name_ids("Howard Van Til", idx) == []


def test_exact_spelling_brings_no_shortened_forms():
    idx = AuthorIndex.build([(1, "Hudson Taylor", ["=J. Hudson Taylor", "=Taylor (James Hudson"])])
    for t in ("Letter from J. Hudson Taylor", "James Hudson Taylor, letter", "TAYLOR (James Hudson) letter"):
        assert screen(t, idx).author_ids == [1], t
    for t in ("James Taylor signed photograph", "J. H. Taylor, golfer, letter", "J. Taylor letter"):
        assert screen(t, idx).author_ids == [], t
    assert whole_name_ids("James Hudson Taylor", idx) == [] or whole_name_ids("J. Hudson Taylor", idx) == [1]


def test_shared_name_is_read_but_never_taken_for_the_listed_man():
    idx = AuthorIndex.build([(1, "Rowland Hill", ["=Rev. Rowland Hill", "~shared"]), (2, "John Newton", [])])
    assert screen("Rowland Hill, letter signed", idx).candidate
    assert screen("Rev. Rowland Hill, letter", idx).author_ids == [1]
    assert whole_name_ids("Sir Rowland Hill", idx) == [] and whole_name_ids("Rowland Hill", idx) == []
    assert whole_name_ids("John Newton", idx) == [2]
    assert "~shared" not in idx.variant_to_ids


@needs_db
def test_catch_up(dbs, monkeypatch, capsys):  # noqa: F811
    admin, db, _ = dbs
    monkeypatch.setattr(cli, "connect", lambda s: db.conn)
    run = lambda c: (cli.main([c]), capsys.readouterr().out)[1]  # noqa: E731
    run("add-author:Augustus Toplady|1")
    src = {r["adapter"]: r["id"] for r in admin.execute("""insert into engine.sources (name, adapter, kind) values
        ('Shop', 'html', 'dealer'), ('Inbox', 'email', 'dealer') returning adapter, id""").fetchall()}
    for sid, ext, title, avail in ((src["html"], "1", "Augustus Toplady, letter to a friend", "open"),
                                   (src["html"], "2", "Augustus Toplady, another letter", "sold"),
                                   (src["html"], "3", "Life of Augustus Toplady", "open"),
                                   (src["email"], "tx-1", "Augustus Toplady private letter offer", "open")):
        admin.execute("""insert into engine.lots (source_id, external_id, title, availability, stage, text_hash)
                         values (%s, %s, %s, %s, 'screened_out', 'h')""", (sid, ext, title, avail))
    stages = lambda: [r["stage"] for r in admin.execute("select stage from engine.lots order by external_id").fetchall()]  # noqa: E731
    out = run("catch-up:Nobody Here;Augustus Toplady")
    assert "no such author Nobody Here" in out
    assert "letter to a friend" in out and "private letter offer" not in out and "queued 0" in out
    assert set(stages()) == {"screened_out"}                       # looking changes nothing
    assert "queued 2" in run("catch-up:Augustus Toplady|queue")
    assert stages() == ["candidate", "screened_out", "screened_out", "candidate"]
    n = admin.execute("select count(*) n from engine.tasks where kind = 'classify'").fetchone()["n"]
    assert n == 2 and "queued 0" in run("catch-up:Augustus Toplady|queue")


@needs_db
def test_commands(dbs, monkeypatch, capsys):  # noqa: F811
    admin, db, _ = dbs
    monkeypatch.setattr(cli, "connect", lambda s: db.conn)
    run = lambda c: (cli.main([c]), capsys.readouterr().out)[1]  # noqa: E731
    assert "added" in run("add-author:Cornelius Van Til|C. Van Til|1")
    assert "no such author" in run("add-alias:Nobody Here|N. Here")
    run("add-alias:cornelius van til|C. Van Til|Dr. Van Til")
    run("add-alias:Cornelius Van Til|Dr. Van Til")
    a = admin.execute("select aliases, tier from engine.authors where name = 'Cornelius Van Til'").fetchone()
    assert a == {"aliases": ["C. Van Til", "Dr. Van Til"], "tier": 1}

    src = {r["adapter"]: r["id"] for r in admin.execute("""insert into engine.sources (name, adapter, kind) values
        ('Shop', 'html', 'dealer'), ('Inbox', 'email', 'dealer') returning adapter, id""").fetchall()}
    for sid, ext, title, desc in ((src["html"], "1", "Letter", "Written by 100% Van Til himself"),
                                  (src["html"], "2", "Van Tilburg", "nothing"), (src["html"], "3", "Owen", "nothing"),
                                  (src["email"], "tx-1", "Van Til secret offer", "private words")):
        admin.execute("insert into engine.lots (source_id, external_id, title, description) values (%s, %s, %s, %s)",
                      (sid, ext, title, desc))
    out = run("mentions:van til")
    assert "'n': 3, 'from_emails': 1" in out and "himself" in out
    assert "secret" not in out and "private words" not in out and "Owen" not in out
    assert "'n': 1" in run("mentions:100% Van")          # % is an ordinary character here
    assert "four letters" in run("mentions:ab")
    monkeypatch.setattr("time.sleep", lambda s: None)
    admin.execute("""insert into engine.tasks (key, kind, cycle_date, source_id, author_id)
                     select 'name:x', 'name_search', current_date, %s, id from engine.authors where name = 'Cornelius Van Til'""",
                  (src["html"],))
    out = run("searches:cornelius van til;John Owen")
    assert out.count("SEARCH ") >= 1 and "'src': 'Shop'" in out and "queued" in out

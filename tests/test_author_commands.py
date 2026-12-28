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

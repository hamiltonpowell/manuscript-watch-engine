"""The alerts mailbox read in full: catalogues, dealers' answers, and emails that could not be read.
All emails here are made up. The end-to-end part needs MW_TEST_ADMIN_DSN (see README)."""
import email
import json
import os
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx
import pytest

from engine import alerts, mailread, runner
from engine.classify import Classifier
from engine.fetch import Fetcher
from engine.settings import Settings
from tests.test_end_to_end import dbs  # noqa: F401 (fixture)
from tests.test_pdfread import NUMBERED, pdf

needs_db = pytest.mark.skipif(not os.environ.get("MW_TEST_ADMIN_DSN"), reason="MW_TEST_ADMIN_DSN not set")
WANT = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "wantlist", "body.txt")).read()
DEALERS = ({"info@dealer.test": "Example Dealer"}, {"dealer.test": "Example Dealer"})
ADDRESS = "collector@example.test"


def mail(frm, subject, text, html=None, headers=None, files=(), msgid=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, ADDRESS, subject
    m["Message-ID"] = f"<{msgid or abs(hash((frm, subject, text)))}@test>"
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
    for name, data, (a, b) in files:
        m.add_attachment(data, maintype=a, subtype=b, filename=name)
    return email.message_from_bytes(m.as_bytes())


ANSWER = ("Dear Mr Powell,\n\nWe have an autograph letter signed by John Newton to a friend, Olney 1779, two pages in "
          "his own hand, offered at £2,400. Would you like photographs?\n\nBest wishes,\nJane\n"
          "Example Dealer | https://www.dealer.test/\n\n"
          "On Mon, 21 Dec 2026 at 09:00, Hamilton Powell wrote:\n> " + WANT.replace("\n", "\n> "))


def u(msg, **k):
    return mailread.understand(msg, dealers=DEALERS, **k)


def test_answer_is_personal_and_loses_the_quoted_want_list():
    L = u(mail("Jane <jane@dealer.test>", "Re: Want list", ANSWER, headers={"In-Reply-To": "<x@y>"}))
    assert L.personal and L.dealer == "Example Dealer"
    assert "Newton" in L.own_text and "Spurgeon" not in L.own_text and "private collector" not in L.own_text


def test_answer_written_under_the_quote():
    L = u(mail("jane@dealer.test", "Re: Want list", "On Mon, 21 Dec 2026, Hamilton Powell wrote:\n> " +
               WANT.replace("\n", "\n> ") + "\n\nNothing at present, but I will keep your list.\n",
               headers={"In-Reply-To": "<x@y>"}))
    assert L.own_text.startswith("Nothing at present")


def test_html_answer_gives_no_listing_from_the_signature_or_quote():
    html = ('<div>Nothing suitable just now, I will keep your list by me.</div><div><a href="https://www.dealer.test/">'
            'Example Dealer, rare books and manuscripts</a></div><div class="gmail_quote">On Mon wrote:<blockquote>'
            + WANT.replace("\n", "<br>") + '<a href="https://x.test/books/12">Spurgeon sermons autograph</a></blockquote></div>')
    m = mail("jane@dealer.test", "Re: Want list", "x", html, {"In-Reply-To": "<x@y>"})
    L = u(m)
    assert "Nothing suitable" in L.own_text and "Spurgeon" not in L.own_text
    assert alerts.parse_message(m, own_only=True)[2] == []


@pytest.mark.parametrize("frm,subject,text,headers", [
    ("info@dealer.test", "New catalogue", "Our winter list.", {"List-Unsubscribe": "<https://x.test/u>"}),
    ("no-reply@dealer.test", "Re: your message", "We got it.", {}),
    ("info@dealer.test", "Automatic reply: Want list", "Closed until January.", {"Auto-Submitted": "auto-replied"}),
    ("info@dealer.test", "Please confirm your subscription", "Click below.", {}),
    ("news@other.test", "New lots", "Dear collector, new lots.", {})])
def test_newsletters_and_automatic_mail_are_not_answers(frm, subject, text, headers):
    assert not u(mail(frm, subject, text, headers=headers)).personal


def test_links_that_confirm_or_subscribe_are_never_taken():
    html = ('<p><a href="https://list.test/subscribe/confirm?u=1">Yes, add my address to this mailing list today</a></p>'
            '<p><a href="https://shop.test/x?id=4">Verify your email address with us before we write</a></p>'
            '<p><a href="https://shop.test/item/9">John Newton autograph letter signed, 1780, 3 pages</a></p>')
    assert [b[0] for b in alerts._blocks_from_html(html)] == ["https://shop.test/item/9"]


def test_listings_read_as_links_are_not_read_again_as_text():
    html = "".join(f'<div><a href="https://shop.test/itm/{i}">John Newton autograph letter signed {i}</a><br>$1{i}0.00</div>'
                   for i in range(6))
    m, out = mail("alerts@shop.test", "New results", "x", html), mailread.Findings()
    mailread.text_lots(u(m), "https://mail.google.com/x", False, out)
    assert out.lots == []


def test_the_want_lists_own_subject_never_reaches_an_item():
    subject = "RE: Want list: handwritten manuscripts by Protestant ministers and theologians"
    out = mailread.Findings()
    L = u(mail("jane@dealer.test", subject, "A set of railway timetables and tickets, 1870s, in a box, very clean, £50",
               headers={"In-Reply-To": "<x@y>"}))
    mailread.text_lots(L, "https://mail.google.com/x", True, out)
    from engine.screen import AuthorIndex, screen
    assert len(out.lots) == 1 and "handwritten" not in out.lots[0].description and "minister" not in out.lots[0].description
    assert not screen(out.lots[0].text, AuthorIndex.build([])).candidate


@needs_db
def test_retag_corrects_items_already_stored(dbs, monkeypatch):  # noqa: F811
    admin, db, _ = dbs
    ctx = context(db, monkeypatch, FakeGmail([]))
    src = runner.email_source(db)
    tag = "[From new-listing email: Re: Want list: handwritten manuscripts by Protestant ministers and theologians — seller: X]"
    runner.intake(ctx, src, None, [runner.Lot("tx-1", "https://mail.google.com/x", "Tickets", "Railway tickets £5\n\n" + tag),
                                   runner.Lot("tx-2", "https://mail.google.com/x", "Newton", "John Newton autograph letter £5\n\n" + tag)])
    db.q("update engine.lots set screen_hits = screen_hits || %s::jsonb", (json.dumps({"mail": {"place": "the email", "msgid": "a"}}),))
    ctx.stats["candidates"] = 0
    got = mailread.retag(ctx)
    assert got["items"] == 2 and got["still_candidates"] == 1
    rows = {r["external_id"]: r for r in db.q("select * from engine.lots")}
    assert rows["tx-1"]["stage"] == "screened_out" and rows["tx-2"]["stage"] == "candidate"
    assert rows["tx-2"]["screen_hits"]["mail"]["msgid"] == "a"
    assert db.one("select count(*) n from engine.tasks where kind = 'classify' and state = 'queued'")["n"] == 1


def test_bare_link_from_a_dealer_is_kept():
    m = mail("jane@dealer.test", "Re: Want list", "x", '<div>What about this?<br><a href="https://www.dealer.test/items/john-'
             'newton-letter">https://www.dealer.test/items/john-newton-letter</a></div>', {"In-Reply-To": "<x@y>"})
    assert [b[0] for b in alerts.parse_message(m, own_only=True)[2]] == ["https://www.dealer.test/items/john-newton-letter"]


def test_long_plain_list_is_split_like_a_catalogue():
    """A dealer's stock typed into the email itself: no numbers, each item ending in a stock number and a price."""
    authors = ["NEWTON (John, 1725-1807)", "BONAR (Horatius)", "Watts (Isaac)", "WILBERFORCE (William)"]
    rows = [f"{authors[i % 4]} Autograph Letter Signed no. {i} to his publisher, about a book of 1{700 + i},\n"
            f"2 pages 8vo, London, {1800 + i} [{50000 + i}] £{100 + i}" for i in range(76)]
    for gap in ("\n\n", "\n", "  ", None):
        L = u(mail("jane@dealer.test", "Re: Want list", "Dear Mr Powell,\n\nHere is what I have at present.\n\n"
                   + (gap.join(rows) if gap else " ".join(rows).replace("\n", " ")) + "\n\nWith best wishes,\nJane", headers={"In-Reply-To": "<x@y>"}))
        items = mailread.pdfread.split_items([L.own_text])
        assert len([i for i in items if i.price]) == 76, gap
        assert all(f"no. {k} " in i.text and f"£{100 + k}" in i.price for k, i in enumerate([i for i in items if i.price]))


# -- end to end ---------------------------------------------------------------------------------------
class FakeGmail:
    """Just enough of Gmail's IMAP: folders, labels and the searches the engine makes."""

    def __init__(self, inbox, spam=(), sent=()):
        t0 = datetime.now(timezone.utc) - timedelta(days=2)
        self.box = {mailread.ALL_MAIL: [dict(msg=m, thr=t, labels=set(lb), at=t0) for m, t, lb in inbox],
                    mailread.SPAM: [dict(msg=m, thr=t, labels=set(), at=t0) for m, t in spam],
                    mailread.SENT: [dict(msg=None, thr=t, labels=set(), at=at) for t, at in sent]}
        self.cur, self.write = None, False

    def login(self, *a): pass
    def logout(self): pass

    def select(self, folder, readonly=False):
        self.cur, self.write = folder, not readonly
        return "OK", [b"1"]

    def uid(self, cmd, *a):
        rows = self.box[self.cur]
        if cmd == "SEARCH":
            q = a[1]
            if "rfc822msgid:" in q:
                hit = [i for i, r in enumerate(rows) if r["msg"]["Message-ID"].strip("<>") in q]
            else:
                hit = [i for i, r in enumerate(rows) if mailread.DONE not in r["labels"]]
            return "OK", [b" ".join(str(i + 1).encode() for i in hit)]
        if cmd == "FETCH":
            idx = range(len(rows)) if a[0] == "1:*" else [int(a[0]) - 1]
            out = []
            for i in idx:
                r = rows[i]
                head = (f'{i + 1} (X-GM-THRID {r["thr"]} X-GM-LABELS ({" ".join(sorted(r["labels"]))}) UID {i + 1} '
                        f'INTERNALDATE "{r["at"].strftime("%d-%b-%Y %H:%M:%S %z")}"')
                out.append((head.encode() + b" BODY[] {9}", r["msg"].as_bytes()) if "BODY" in a[1] else head.encode() + b")")
            return "OK", out
        if cmd == "STORE":
            assert self.write, "changed a folder opened for reading"
            assert a[1] in ("+X-GM-LABELS", "-X-GM-LABELS"), "only labels may change"
            labels = set(a[2].strip("()").split())
            r = rows[int(a[0]) - 1]
            r["labels"] = r["labels"] | labels if a[1][0] == "+" else r["labels"] - labels
            return "OK", [b""]
        raise AssertionError(cmd)


def ai(request):
    body = json.loads(request.content)
    msgs = body["messages"]
    if isinstance(msgs[0]["content"], list):        # a scanned page
        return httpx.Response(200, json={"choices": [{"message": {"content":
            "7. NEWTON, John. Autograph letter signed, written entirely in his own hand, London 1791. £3,100"}}]})
    text = msgs[1]["content"]
    if "You sort the mail" in msgs[0]["content"]:
        offer = "offered at" in text
        out = {"written_by_a_person_to_him": "find our catalogue" not in text, "kind": "offer" if offer else "nothing_now",
               "needs_answer": offer, "summary": "Offers a Newton letter." if offer else "Has nothing now."}
    else:
        quote = "Autograph letter signed" if "Autograph letter signed" in text else "autograph letter signed"
        good = "Newton" in text or "NEWTON" in text
        out = {"author": "John Newton" if good else "C. H. Spurgeon", "protestant_christian_author": "yes",
               "handwriting": "confirmed_author_hand", "signature_only": False, "item_type": "letter",
               "availability": "open", "handwriting_quotes": [quote if good else "Autograph sermon notes"],
               "other_quotes": [], "reason": "ALS", "summary": "A letter."}
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out)}}]})


def web(request):
    if request.url.path == "/robots.txt":
        return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
    if request.url.path == "/lists/winter.pdf":
        return httpx.Response(200, content=pdf([["11. SPURGEON, C. H. Autograph sermon notes, 1880, in ink.", "$1,500",
                                                 "12. A printed handbill for a circus.", "$40",
                                                 "13. BONAR, Horatius. Printed hymn book.", "$60"]]))
    raise AssertionError(f"opened {request.url}")


def context(db, monkeypatch, gmail):
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(mailread, "wantlist", lambda: DEALERS)
    monkeypatch.setattr(mailread.imaplib, "IMAP4_SSL", lambda *a: gmail)
    fetcher = Fetcher("test", client=httpx.Client(transport=httpx.MockTransport(web)))
    clf = Classifier("https://ai.test/", "k", "m", 0, client=httpx.Client(transport=httpx.MockTransport(ai)))
    return runner.Context(db, Settings(alerts_email=ADDRESS, alerts_password="p"), fetcher, clf, 1e12, None)


def classify_all(ctx, db):
    while True:
        t = db.lease("w")
        if not t:
            return
        db.complete(t["id"], *runner.h_classify(ctx, t))


@needs_db
def test_mailbox_end_to_end(dbs, monkeypatch):  # noqa: F811
    admin, db, _ = dbs
    old = {alerts.LABEL}                # already "processed" by the version that skipped all this
    catalogue = mail("Example Dealer <info@dealer.test>", "Catalogue 12", "Please find our catalogue.",
                     files=[("Catalogue_12.pdf", pdf(NUMBERED), ("application", "pdf"))], msgid="cat")
    inbox = [
        (catalogue, 1, old),
        (mail("jane@dealer.test", "Re: Want list", ANSWER, headers={"In-Reply-To": "<x@y>"}, msgid="offer"), 2, old),
        (mail("bob@else.test", "Re: Want list", "Nothing at present, I shall keep you in mind.",
              headers={"In-Reply-To": "<x@y>"}, msgid="none"), 3, old),
        (mail("info@dealer.test", "Winter list", "x", '<p><a href="https://dealer.test/lists/winter.pdf">'
              'Our winter list as a PDF, with twelve new items</a></p>', {"List-Unsubscribe": "<u>"}, msgid="link"), 4, ()),
        (mail("info@dealer.test", "Secret list", "x", '<p><a href="https://dealer.test/private/a.pdf">'
              'Our private list as a PDF, for friends only</a></p>', {"List-Unsubscribe": "<u>"}, msgid="priv"), 5, ()),
        (mail("shop@third.test", "Stock", "See attached.", files=[("stock.docx", b"PK..", ("application", "msword"))],
              msgid="docx"), 6, old),
        (mail("shop@third.test", "Scan", "See attached.", files=[("scan.pdf", pdf([[]]), ("application", "pdf"))],
              msgid="scan"), 7, old),
        (mail("shop@third.test", "Broken", "See attached.", files=[("b.pdf", b"%PDF-1.4 no", ("application", "pdf"))],
              msgid="broken"), 8, old),
    ]
    spam = [(mail("jane@dealer.test", "Re: Want list", "Our last note may have gone astray. Are you still looking?",
                  headers={"In-Reply-To": "<x@y>"}, msgid="spam1"), 9),
            (mail("win@prize.test", "You won", "Open https://prize.test/now/123456 for your winnings"), 10)]
    sent = [(2, datetime.now(timezone.utc) - timedelta(days=5)), (3, datetime.now(timezone.utc))]
    gmail = FakeGmail(inbox, spam, sent)
    ctx = context(db, monkeypatch, gmail)

    dry = mailread.read_mailbox(ctx, dry=True)
    assert dry["catalogues"] == 3 and dry["replies"] == 3
    assert not any(mailread.DONE in r["labels"] for f in gmail.box.values() for r in f)
    assert db.inventory(mail=True) == []

    got = mailread.read_mailbox(ctx)
    assert got["errors"] == []
    assert got["catalogues"] == 3 and got["linked_catalogues"] == 1 and got["ocr_pages"] == 1
    seen = [(r["status"], r["description"][:70]) for r in db.inventory(mail=True)]
    assert got["replies"] == 3 and got["couldnt_read"] == 3 and got["spam_skipped"] == 1, (got, seen)
    assert got["waiting_for_answer"] == 1       # same dealer wrote twice; the other was answered

    rows = {r["id"]: db.get_manuscript(r["id"]) for r in db.inventory(mail=True)}
    replies = [r for r in rows.values() if r["status"] == mailread.REPLY]
    offer = next(r for r in replies if "Olney 1779" in r["description"])
    assert offer["author"] == "Example Dealer" and offer["evidence"]["summary"] == "Offers a Newton letter."
    assert offer["evidence"]["mail"]["needs_answer"] and not offer["evidence"]["mail"]["answered"]
    assert next(r for r in replies if "keep you in mind" in r["description"])["evidence"]["mail"]["answered"]
    assert any(r["evidence"]["mail"]["in_spam"] for r in replies)
    stuck = [r["description"] for r in rows.values() if r["status"] == mailread.UNREAD]
    assert len(stuck) == 3 and any("stock.docx" in d for d in stuck) and any("damaged" in d for d in stuck) \
        and any("rules for robots" in d for d in stuck)
    done = {r["msg"]["Message-ID"]: mailread.DONE in r["labels"] for r in gmail.box[mailread.ALL_MAIL]}
    assert done == {"<cat@test>": True, "<offer@test>": True, "<none@test>": True, "<link@test>": True,
                    "<priv@test>": False, "<docx@test>": False, "<scan@test>": True, "<broken@test>": False}

    classify_all(ctx, db)
    site = [db.get_manuscript(r["id"]) for r in db.inventory()]
    cat = next(r for r in site if (r["evidence"].get("found_in") or "").startswith("Catalogue 12"))
    assert cat["evidence"]["found_in"] == "Catalogue 12, page 1, item 2"
    assert cat["seller"] == "Example Dealer" and "4,500" in cat["price"]
    assert "rfc822msgid%3Acat%40test" in cat["listing_url"]
    assert cat["evidence"]["page_picture"].startswith("data:image/jpeg;base64,")
    assert any((r["evidence"].get("found_in") or "").startswith("scan") or r["evidence"].get("found_in") == "Scan, page 1"
               for r in site)
    assert any(r["listing_url"] == "https://dealer.test/lists/winter.pdf#page=1" for r in site)
    assert any("Olney 1779" in (r["evidence"].get("listing_text") or "") for r in site)     # the offer in plain words

    # Reading again, and the same catalogue sent a second time: nothing doubles.
    n_lots = db.one("select count(*) n from engine.lots")["n"]
    n_site = admin.execute("select count(*) n from public.watch_manuscripts").fetchone()["n"]
    again = email.message_from_bytes(catalogue.as_bytes().replace(b"<cat@test>", b"<cat-again@test>"))
    gmail.box[mailread.ALL_MAIL].append(dict(msg=again, thr=11, labels=set(), at=datetime.now(timezone.utc)))
    got = mailread.read_mailbox(ctx)
    assert got["emails"] == 1 and got["new_items"] == 0      # the unread ones wait a day before the next try
    classify_all(ctx, db)
    assert db.one("select count(*) n from engine.lots")["n"] == n_lots
    assert admin.execute("select count(*) n from public.watch_manuscripts").fetchone()["n"] == n_site

    # Hamilton puts a reply away: it stays away, and his choices are never changed.
    admin.execute("update public.watch_manuscripts set hidden = true where id = %s", (offer["id"],))
    mailread.refresh_answers(ctx, {})
    assert db.get_manuscript(offer["id"])["hidden"] is True


@needs_db
def test_email_waits_when_the_ai_is_paused(dbs, monkeypatch):  # noqa: F811
    admin, db, _ = dbs
    gmail = FakeGmail([(mail("shop@third.test", "Scan", "See attached.", msgid="s",
                             files=[("scan.pdf", pdf([[]]), ("application", "pdf"))]), 1, ())])
    ctx = context(db, monkeypatch, gmail)
    ctx.classifier = None
    got = mailread.read_mailbox(ctx)
    assert got["later"] == 1 and got["couldnt_read"] == 0
    assert gmail.box[mailread.ALL_MAIL][0]["labels"] == set()       # not finished: read again next hour


@needs_db
def test_mail_rows_never_count_as_manuscripts(dbs):  # noqa: F811
    admin, db, _ = dbs
    before = len(db.inventory())
    db.publish({"id": "mw-mail-x", "author": "John Newton", "description": "a note", "status": mailread.REPLY,
                "listing_url": "https://mail.google.com/mail/u/?authuser=a#search/b", "seller": "x", "evidence": {}})
    assert len(db.inventory()) == before and len(db.inventory(mail=True)) == 1

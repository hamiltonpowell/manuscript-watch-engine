"""Five dealers added Dec 28, 2026: Rare Document Traders, Michael Brown, James Cummins, De Simone, Bubb Kuyper.
Pages here are cut-down copies of their real layout; the texts are made up."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import pdfread, runner
from engine.adapters import AdapterError, HtmlAdapter, Lot, PdfAdapter, make_adapter
from engine.fetch import FetchResult, classify_response
from engine.screen import AuthorIndex
from tests.test_end_to_end import dbs  # noqa: F401 (fixture)
from tests.test_raptis import needs_db

ROOT = Path(__file__).resolve().parent.parent
NEW = ["rare-document-traders", "michael-brown", "james-cummins", "de-simone", "bubb-kuyper"]


def spec(name):
    return json.loads((ROOT / "sources" / f"{name}.json").read_text())


def adapter(name, pages=None, pdfs=None):
    s = spec(name)

    class F:
        asked = []

        def get(self, url, delay=5, group=None):
            self.asked.append(url)
            return FetchResult("ok", url, 200, pages[url]) if url in (pages or {}) else FetchResult("error", url, 404, reason="HTTP 404")

        def get_pdf(self, url, delay=5):
            return FetchResult("ok", url, 200, data=pdfs[url]) if url in (pdfs or {}) else FetchResult("error", url, 404, reason="gone")
    return make_adapter({"adapter": s["adapter"], "adapter_config": s["config"], "crawl_delay_s": 0}, F())


def test_every_new_source_is_in_the_registry():
    names = {s["name"] for s in json.loads((ROOT / "sources" / "_registry_additions.json").read_text())}
    assert {spec(n)["name"] for n in NEW} - names == {"Rare Document Traders"}      # already in the first registry
    assert {spec(n)["config"].get("platform") for n in ("james-cummins", "de-simone")} == {"bibliopolis"}


# -- Rare Document Traders ---------------------------------------------------
ITEM = """<html><head><meta property="og:title" content="Sermon page"/>
<script type="application/ld+json">{"@type":"Product","offers":{"price":199.95,"priceCurrency":"USD","availability":"%s"}}</script></head>
<body><main><h1 class="productitem-title">Sermon page</h1><div class="productitem-excerpt"><p>In the preacher's own hand.</p></div>
<img class="productitem-image loading" data-src="https://img.test/a.jpg"/>
<div class="related">CHARLES SPURGEON AUTOGRAPH LETTER $1,275.00 sold out</div></main></body></html>"""


@pytest.mark.parametrize("word,want", [("InStock", "open"), ("OutOfStock", "sold")])
def test_shop_item_leaves_out_the_related_products(word, want):
    a = adapter("rare-document-traders")
    lot = a.detail_lot_from_html(ITEM % word, "https://www.raredoctraders.com/products/sermon-page")
    assert (lot.external_id, lot.title, lot.description, lot.availability) == (
        "sermon-page", "Sermon page", "In the preacher's own hand.", want)


@needs_db
def test_restocked_item_is_judged_once_it_is_for_sale(dbs):  # noqa: F811
    admin, db, _ = dbs
    src = db.one("insert into engine.sources (name, kind, adapter_config) values ('Shop', 'dealer', '{\"reread_all\": true}') returning *")

    class Ctx:
        index = AuthorIndex.build([(1, "John Owen", [])])
        config, stats = db.config(), {"lots_seen": 0, "new_lots": 0, "candidates": 0}
    Ctx.db = db
    lot = lambda a: Lot("1", "https://x.test/1", "John Owen autograph letter", "One page.", availability=a)  # noqa: E731
    waiting = lambda: db.one("select count(*) n from engine.tasks where kind = 'classify'")["n"]  # noqa: E731
    runner.intake(Ctx, src, None, [lot("sold")])
    runner.intake(Ctx, src, None, [lot("sold")])
    assert waiting() == 0
    runner.intake(Ctx, src, None, [lot("open")])
    assert waiting() == 1 and Ctx.stats["candidates"] == 1
    runner.intake(Ctx, src, None, [lot("open")])
    assert waiting() == 1 and Ctx.stats["candidates"] == 1      # not judged twice


# -- Bubb Kuyper --------------------------------------------------------------
SALES = """<title>Auction 85, %s</title><div class="category"><div class="spacer_category"><a href="/index.php?option=com_virtuemart&amp;view=category&amp;virtuemart_category_id=643&amp;abcveilingnr=85&amp;Itemid=3">1 - 74</a></div>
<h2 class="category-hading"><a href="/index.php?option=com_virtuemart&amp;view=category&amp;virtuemart_category_id=643&amp;abcveilingnr=85&amp;Itemid=3">MANUSCRIPTS, AUTOGRAPHS</a></h2></div>
<div class="category"><h2 class="category-hading"><a href="/index.php?option=com_virtuemart&amp;view=category&amp;virtuemart_category_id=645&amp;abcveilingnr=85&amp;Itemid=3">FINE ARTS - MODERN ART</a></h2></div>"""
LOTS = """<div>Results 1 - 2 of 74</div>""" + "".join(f"""<div class="product vm-col vm-col-1"><div class="spacer product-wrapper">
<span class="skutitle">85/{n}</span> <span><b>Kuyper, Abraham.</b> Autograph letter signed.</span><p>- Two pages.</p>
<form class="product js-recalculate"><input name="virtuemart_product_id[]" type="hidden" value="{n}"/></form>
<div class="availability">€ (100-150) {sold}</div></div></div>""" for n, sold in ((1, ""), (2, '<span class="sold">160</span>'))) + \
    '<a class="next" href="/index.php?virtuemart_category_id=643&amp;limitstart=50&amp;limit=50">x</a>'


@pytest.mark.parametrize("days,first", [("23-27 Nov 2026", (2026, 11, 23)), ("24-28 May 2027", (2027, 5, 24)),
                                        ("24-28 November 2025", (2025, 11, 24)), ("7 May 2027", (2027, 5, 7))])
def test_auction_sections_and_first_day(days, first):
    url = spec("bubb-kuyper")["config"]["sales_url"]
    sales = adapter("bubb-kuyper", {url: SALES % days}).discover_sales()
    assert [(s.external_id, s.title) for s in sales] == [("643", "MANUSCRIPTS, AUTOGRAPHS")]
    assert (sales[0].closes_at.year, sales[0].closes_at.month, sales[0].closes_at.day) == first


def test_auction_lots_have_a_page_a_price_and_a_result():
    a = adapter("bubb-kuyper")
    a._sale_id = "643"
    page = a.parse_page(LOTS, "https://www.bubbkuyper.com/index.php", 1)
    assert page.stated_total == 74 and page.next_url.endswith("limit=50")
    one, two = page.lots
    assert one.external_id == "1" and "virtuemart_product_id=1&virtuemart_category_id=643" in one.url
    assert one.title == "Kuyper, Abraham. Autograph letter signed." and "Two pages" in one.description
    assert (one.price, one.availability, two.availability) == ("€ (100-150)", "open", "sold")


@pytest.mark.parametrize("shift,opened", [(-30, 0), (30, 1)])
def test_an_ended_auction_is_not_read(shift, opened):
    day = datetime.now(timezone.utc) + timedelta(days=shift)
    s, queued = spec("bubb-kuyper"), []

    class DB:
        def source(self, sid):
            return {"id": 1, "adapter": "html", "adapter_config": s["config"], "crawl_delay_s": 0}

        def upsert_sale(self, sid, sale):
            return 7, True

        def enqueue(self, *a, **k):
            queued.append(a)

    class Ctx:
        db = DB()
        fetcher = adapter("bubb-kuyper", {s["config"]["sales_url"]: SALES % f"{day.day}-{day.day} {day:%b %Y}"}).fetcher
    outcome, res = runner.h_discover_sales(Ctx, {"source_id": 1, "cycle_date": "x"})
    assert outcome == "complete" and len(queued) == opened and ("no auction open" in res.get("note", "")) == (not opened)


# -- Michael Brown --------------------------------------------------------------
HEADS = ["(Maine) Adams, John, Autograph Letter Signed", "(Clergy) Booth, Ann, Manuscript Diary", "(Travel) Cole, S., Journal",
         "(Civil War) Dunn, P., Letters Home", "(Texas) Ely, R., Ledger of a Store", "(Law) Fay, T., Papers of a Judge"]


def catalogue():
    n = len(HEADS)
    contents = "Contents\n" + "\n".join(f"{i}. {HEADS[i - 1]}" for i in range(1, n + 1))
    full = [f"{i}. {HEADS[i - 1]}\nQuarto, two pages, paid $ 12 to a printer.\n"
            + "The letter reads as follows and goes on for some time. " * 9 + ("\nSold." if i == 2 else f"\n$ {i}50.00") for i in range(1, n + 1)]
    return [contents, *full]


def test_contents_list_is_not_taken_for_the_items():
    items = pdfread.split_items(catalogue())
    assert [i.number for i in items] == ["1", "2", "3", "4", "5", "6"]
    assert items[0].page == 2 and "goes on for some time" in items[0].text


def test_a_number_deep_in_the_text_does_not_hide_the_contents_list():
    pages = catalogue()
    pages[-1] += "\n7-year-old children were taught by the judge.\nHe kept no other school."
    assert [i.number for i in pdfread.split_items(pages)][:6] == ["1", "2", "3", "4", "5", "6"]


def test_a_plain_numbered_list_is_left_alone():
    pages = ["\n".join(f"{i}. Surname{i}, First. A letter of two pages about the weather. ${i}0" for i in range(1, 30))]
    assert [i.number for i in pdfread.split_items(pages)] == [str(i) for i in range(1, 30)]


def test_catalogues_newest_first_and_items_priced(monkeypatch):
    home, inventory = spec("michael-brown")["config"]["pdf_pages"]
    base = "https://www.michaelbrownrarebooks.com/_files/ugd/"
    pages = {home: "".join(f'<a href="{base}{n}.pdf?index=true">Catalog {n}</a>' for n in (188, 189, 190, 191, 192)),
             inventory: f'<a href="{base}a.pdf" aria-label="Early Sermon.pdf"></a>'
                        f'<a href="{base}28c250_fd4e52a4354348b58b5bb37d19fb32b0.pdf" aria-label="178.pdf"></a>'}
    a = adapter("michael-brown", pages, {f"{base}192.pdf": b"%PDF cat", f"{base}a.pdf": b"%PDF one"})
    assert isinstance(a, PdfAdapter)
    links = a.pdf_links()
    assert links == [(f"{base}192.pdf", "Catalog 192"), (f"{base}191.pdf", "Catalog 191"),
                     (f"{base}190.pdf", "Catalog 190"), (f"{base}a.pdf", "Early Sermon")]
    long = ["Unpublished sermon by a minister of Maine\n" + "He preached on many texts in that year. " * 230, "The end.\n$ 1,250.00"]
    monkeypatch.setattr(pdfread, "read_pages", lambda data: catalogue() if data.endswith(b"cat") else long)
    lots = a.pdf_lots(*links[0])
    assert [(l.price, l.availability) for l in lots[:3]] == [("$ 150.00", "open"), (None, "sold"), ("$ 350.00", "open")]
    assert lots[0].url == f"{base}192.pdf#page=2" and lots[0].description.endswith("[From Catalog 192, page 2, item 1]")
    one = a.pdf_lots(*links[3])
    assert len(one) == 1 and one[0].price == "$ 1,250.00"       # a single-item sheet stays one listing, however long
    with pytest.raises(AdapterError):
        a.pdf_lots(*links[1])


@needs_db
def test_a_catalogue_is_read_once(dbs, monkeypatch):  # noqa: F811
    admin, db, _ = dbs
    src = db.one("insert into engine.sources (name, kind) values ('Paper dealer', 'dealer') returning *")
    asked = []

    class Shop:
        def pdf_links(self):
            return [("https://x.test/bad.pdf", "Bad"), ("https://x.test/1.pdf", "Catalog 1")]

        def pdf_lots(self, url, name):
            asked.append(name)
            if name == "Bad":
                raise AdapterError("the PDF is damaged")
            return [Lot("pdf-1", url + "#page=2", "A letter", "About the weather.")]

    class Ctx:
        index = AuthorIndex.build([(1, "John Owen", [])])
        config, stats = db.config(), {"lots_seen": 0, "new_lots": 0, "candidates": 0}

        @staticmethod
        def check_time(reserve_s=0):
            pass
    Ctx.db = db
    first = runner.pdf_sweep(Ctx, {}, src, Shop())
    assert first[0] == "partial" and first[1]["items_read_now"] == 1 and "Bad" in first[1]["reason"]
    runner.pdf_sweep(Ctx, {}, src, Shop())
    assert asked == ["Bad", "Catalog 1", "Bad"]


# -- James Cummins ---------------------------------------------------------------
def test_browser_check_page_is_a_refusal():
    r = classify_response("https://x.test", 200, "<html><head><title>Client Challenge</title></head><body>JavaScript is disabled</body></html>")
    assert r.status == "blocked"


@needs_db
def test_a_dealer_listed_twice_becomes_one(dbs):  # noqa: F811
    from engine.sources import merge_twins
    admin, db, _ = dbs
    a, b = [db.one("insert into engine.sources (name, kind) values ('Twice', 'dealer') returning id")["id"] for _ in "ab"]
    admin.execute("update engine.sources set enabled = true, adapter = 'html', verified_at = now() where id in (%s, %s)", (a, b))
    lot = lambda src, ext: db.upsert_lot(src, None, Lot(ext, f"https://x.test/{ext}", ext, "text"), ext)["id"]  # noqa: E731
    only_a, both_a, both_b, only_b = lot(a, "1"), lot(a, "2"), lot(b, "2"), lot(b, "3")
    db.set_verdict(both_a, "no", {}, "m", "v")
    db.set_verdict(both_b, "yes", {}, "m", "v")
    db.q("update engine.lots set manuscript_id = 'mw-x' where id = %s", (both_b,))
    for s in (a, b):
        db.enqueue(f"sweep:{s}", "sweep", s)
    r = merge_twins(db)
    assert [(x["kept"], x["switched_off"], x["reads_closed"], x["items_moved"], x["finds_kept"]) for x in r] == [(a, b, 1, 1, 1)]
    assert db.source(a)["enabled"] and not db.source(b)["enabled"]
    kept = {x["external_id"]: x for x in db.q("select * from engine.lots where source_id = %s", (a,))}
    assert set(kept) == {"1", "2", "3"} and (kept["2"]["verdict"], kept["2"]["manuscript_id"]) == ("yes", "mw-x")
    assert db.one("select count(*) n from engine.lots")["n"] == 4       # nothing deleted
    assert merge_twins(db)[0]["items_moved"] == 0                       # a second go changes nothing more


def test_only_one_dealer_on_a_shared_platform_goes_first():
    """Two of them take turns with each other and leave none for the rest: on Dec 28 De Simone and Sophia kept
    eight dealers waiting for twelve hours."""
    first = {}
    for p in (ROOT / "sources").glob("[!_]*.json"):
        cfg = json.loads(p.read_text()).get("config", {})
        if cfg.get("platform") and cfg.get("priority", 60) < 60:
            first.setdefault(cfg["platform"], []).append(p.stem)
    assert all(len(v) == 1 for v in first.values()), first

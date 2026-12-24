from engine.adapters import HtmlAdapter, parse_date
from engine.classify import decide, parse_json, verify_quotes
from engine.dedupe import find_match, manuscript_id, normalize_url
from engine.fetch import classify_response
from engine.screen import AuthorIndex, fold, name_variants, screen

IDX = AuthorIndex.build([
    (1, "Theodore Beza", ["Théodore de Bèze"]),
    (2, "Philipp Melanchthon", ["Melancthon"]),
    (3, "Charles Haddon Spurgeon", ["C. H. Spurgeon"]),
    (4, "John Owen", []),
])


# --- screening ---------------------------------------------------------------
def test_catalogue_style_names_match():
    assert 1 in screen("BEZE, Théodore de. Lettre autographe signée", IDX).author_ids
    assert 1 in screen("BEZA, Theodore. Autograph letter, 1572", IDX).author_ids
    assert 2 in screen("Melanchthon, Philipp. Eigenhändiger Brief mit Unterschrift", IDX).author_ids
    assert 3 in screen("SPURGEON, C. H. A.L.S. to a deacon", IDX).author_ids


def test_beza_and_melanchthon_lots_become_candidates():
    for t in ["BEZA, Theodore. Autograph letter signed (in Latin) to Heinrich Bullinger, 1 p.",
              "MELANCHTHON, Philipp. Eigenhändiger Brief mit Unterschrift, Wittenberg 1546"]:
        assert screen(t, IDX).candidate, t


def test_anonymous_sermon_caught_without_author():
    r = screen("Manuscript sermon notebook of an 18th-century Congregational minister, 120 pp.", IDX)
    assert r.candidate and r.hits["rule"] == "manuscript+clergy"


def test_unrelated_lots_screened_out():
    assert not screen("Victorian silver teapot, hallmarked London 1872", IDX).candidate
    assert not screen("Autograph album of a cricket club, signatures of players", IDX).candidate


def test_initials_do_not_match_inside_other_initials():
    idx = AuthorIndex.build([(9, "Edward Lawrence", [])])
    assert not screen("T. E. Lawrence | Diary, with a letter", idx).author_ids
    assert screen("E. Lawrence, autograph letter", idx).author_ids == [9]


def test_unlisted_writer_needs_clergy_evidence():
    out = _out()
    assert decide(out, "James Elroy Flecker, autograph letter signed, written entirely in his hand", False).verdict == "maybe"
    assert decide(_out(writer_is_clergy="yes"), "Rev. X, rector of Y, autograph letter, written entirely in his hand", False).verdict == "yes"
    # a layman writing TO a clergyman is not enough
    assert decide(_out(writer_is_clergy="no"), "Southey, autograph letter to Rev. Elmsley, written entirely in his hand", False).verdict == "maybe"


def test_surname_alone_does_not_match_common_words():
    assert 4 not in screen("Owen's Grill restaurant menu signed", IDX).author_ids


def test_name_variants():
    v = name_variants("Charles Haddon Spurgeon")
    assert {"spurgeon, charles haddon", "c. h. spurgeon", "spurgeon, c. h."} <= v
    assert "erasmus" in name_variants("Erasmus")
    assert fold("Bèze") == "beze"


# --- classification decisions (code decides) ----------------------------------
DESC = "SPURGEON, C. H. Autograph letter signed, 2 pp., written entirely in his hand, to a deacon, 1879."


def _out(**kw):
    base = {"handwriting": "confirmed_author_hand", "signature_only": False, "availability": "open",
            "protestant_christian_author": "yes", "handwriting_quotes": ["written entirely in his hand"],
            "other_quotes": ["2 pp."]}
    base.update(kw)
    return base


def test_yes_requires_verified_quote():
    assert decide(_out(), DESC, True).verdict == "yes"
    d = decide(_out(handwriting_quotes=["penned by the great preacher himself"]), DESC, True)
    assert d.verdict == "maybe" and d.detail["rejected_quotes"]


def test_exclusions():
    assert decide(_out(signature_only=True), DESC, True).verdict == "no"
    for h in ("secretarial", "copy", "printed"):
        assert decide(_out(handwriting=h), DESC, True).verdict == "no"
    assert decide(_out(availability="sold"), DESC, True).verdict == "no"


def test_uncertain_is_lead_not_yes():
    assert decide(_out(handwriting="attributed"), DESC, True).verdict == "maybe"
    assert decide(_out(protestant_christian_author="unclear"), DESC, False).verdict == "maybe"


def test_quote_matching_tolerates_punctuation_and_case():
    good, bad = verify_quotes(["Written entirely in his hand", "to a deacon 1879"], DESC)
    assert len(good) == 2 and not bad


def test_parse_json_with_fences():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}


# --- dedupe ----------------------------------------------------------------------
INV = [{"id": "ms-1", "author": "Theodore Beza", "listing_url": "https://www.house.com/lot/12?utm_source=x",
        "description": "Autograph letter signed to Bullinger, 1572, one page"},
       {"id": "ms-hidden", "author": "John Newton", "listing_url": "https://old.example/lot/9",
        "description": "Autograph letter signed by John Newton to William Cowper, Olney 1780, 3 pages"}]


def test_url_match_ignores_tracking_and_www():
    assert find_match({"id": "x", "listing_url": "https://house.com/lot/12/", "author": "Beza",
                       "description": "different"}, INV)[0] == "ms-1"


def test_relisted_hidden_item_matches_by_text():
    m = find_match({"id": "x", "listing_url": "https://new.example/item/77", "author": "John Newton",
                    "description": "Autograph letter signed by John Newton to William Cowper, Olney 1780, 3 pages."}, INV)
    assert m and m[0] == "ms-hidden"


def test_different_manuscripts_same_author_not_merged():
    assert find_match({"id": "x", "listing_url": "https://new.example/item/78", "author": "John Newton",
                       "description": "Sermon notes in John Newton's hand on Psalm 23, 8 pages"}, INV) is None


def test_ids_deterministic():
    assert manuscript_id("Sotheby's", "L123") == manuscript_id("Sotheby’s", "L123 ")
    assert normalize_url("http://WWW.a.com/x/?b=2&a=1&fbclid=z") == "https://a.com/x?a=1&b=2"


# --- fetch outcomes --------------------------------------------------------------
def test_refusals_are_blocked_not_ok():
    assert classify_response("u", 403, "").status == "blocked"
    assert classify_response("u", 200, "<div class='g-recaptcha'></div>").status == "blocked"
    assert classify_response("u", 429, "", "30").retry_after_s == 30
    assert classify_response("u", 200, "<html>lots</html>").status == "ok"
    assert classify_response("u", 202, "<noscript>JavaScript is required to continue.</noscript>").status == "blocked"


# --- adapter parsing --------------------------------------------------------------
def test_html_adapter_parses_lots_and_total():
    html = """<p>Showing 2 of 2 lots</p>
      <div class=lot><a href="/lot/A1">x</a><h3>BEZA, Theodore</h3><p class=d>Autograph letter</p>
        <span class=st>Sold</span></div>
      <div class=lot><a href="/lot/A2">x</a><h3>Other</h3><p class=d>Print</p><span class=st>Open</span></div>"""
    a = HtmlAdapter({"adapter_config": {"lot": "div.lot", "lot_id_regex": r"/lot/(\w+)", "lot_title": "h3",
                                        "lot_desc": "p.d", "lot_status": ".st",
                                        "stated_total_regex": r"of (\d+) lots"}}, None)
    p = a.parse_page(html, "https://h.com/sale/1", 1)
    assert [l.external_id for l in p.lots] == ["A1", "A2"]
    assert p.stated_total == 2 and p.lots[0].availability == "sold" and p.lots[1].availability == "open"


def test_parse_date():
    assert parse_date("Closes 14 March 2027 15:00", "Europe/London").tzinfo is not None


def test_whole_name_matching():
    from engine.screen import whole_name_ids
    idx = AuthorIndex.build([(1, "Martin Luther", []), (2, "Charles Haddon Spurgeon", ["C. H. Spurgeon"])])
    assert whole_name_ids("Martin Luther King Jr.", idx) == []
    assert whole_name_ids("Martin Luther", idx) == [1]
    assert whole_name_ids("Rev. C. H. Spurgeon", idx) == [2]
    idx2 = AuthorIndex.build([(3, "Bernard of Clairvaux", [])])
    assert whole_name_ids("St. Bernard of Clairvaux", idx2) == [3]


def test_printed_book_rejected_unless_listed_authors_annotations():
    from engine.classify import decide
    desc = 'First edition, 1782. With "grammatical handnotes" in an early hand.'
    base = {"handwriting": "uncertain", "availability": "open", "is_printed_book": True,
            "protestant_christian_author": "yes", "handwriting_quotes": ["grammatical handnotes"]}
    assert decide(base, desc, known_author=False).verdict == "no"
    ann = {**base, "handwriting": "confirmed_author_hand"}
    assert decide(ann, desc, known_author=True).verdict == "yes"


def test_hidden_sold_out_label_ignored_when_in_stock():
    from engine.adapters import HtmlAdapter
    html = ('<script type="application/ld+json">{"offers":{"availability":"https://schema.org/InStock"}}</script>'
            '<main><h1>1688 Baxter hymn</h1><p>Autograph manuscript hymn.</p>'
            '<span class="hidden">Sold out</span><button>Add to cart</button></main>')
    lot = HtmlAdapter({"adapter_config": {}}, None).detail_lot_from_html(html, "https://x/products/a")
    assert lot.availability == "open" and "Sold out" not in (lot.description or "")


def test_ai_402_pauses_screening_instead_of_failing():
    import httpx
    import pytest
    from engine.classify import AiBillingProblem, Classifier, QuotaExhausted
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(402, json={"error": {"message": "payment required"}})
    c = Classifier("https://ai.example/", "k", "gemini-flash-latest", min_interval_s=0,
                   client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(AiBillingProblem) as e:
        c.ask("Autograph letter signed by Charles Spurgeon")
    assert isinstance(e.value, QuotaExhausted)       # handled like a used-up allowance: item waits
    assert len(calls) == 2                           # main model, then the fallback


def test_health_reports_ai_billing():
    from engine.health import checks

    class NoDb:
        def q(self, *a, **k): return []
        def one(self, *a, **k): return None
    msgs = checks(NoDb(), {"ai_billing": 1, "ai_paused": 5})
    assert any(m["level"] == "error" and "needs payment" in m["msg"] for m in msgs)


def test_404_past_last_search_page_ends_the_list():
    import pytest
    from engine.adapters import AdapterError
    from engine.fetch import FetchResult

    class F:
        def get(self, url, delay_s=5.0):
            return FetchResult("error", url, 404, reason="HTTP 404 (not found)")
    a = HtmlAdapter({"adapter_config": {"search_url": "https://h.com/s?q={q}&page={page}",
                                        "item_link_regex": r"/book/(\d+)"}}, F())
    p = a.fetch_page("search", {"page": 3}, query="Cotton Mather")
    assert p.lots == [] and p.number == 3
    with pytest.raises(AdapterError):
        a.fetch_page("search", {"page": 1}, query="Cotton Mather")


def test_daily_quota_answer_names_the_limit_without_the_key():
    import httpx
    import pytest
    from engine.classify import Classifier, QuotaExhausted
    body = {"error": {"message": "Quota exceeded AIzaSECRET", "details": [{"violations": [
        {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}
    c = Classifier("https://ai.example/", "k", "gemini-flash-latest", min_interval_s=0,
                   client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(429, json=body))))
    with pytest.raises(QuotaExhausted) as e:
        c.ask("Autograph letter signed by Charles Spurgeon")
    assert "PerDay" in str(e.value) and "AIza" not in str(e.value)


def test_quota_answer_pauses_screening_briefly_not_for_the_whole_run():
    import time
    import pytest
    from engine import runner
    from engine.classify import QuotaExhausted

    class Clf:
        calls = 0
        def ask(self, listing):
            Clf.calls += 1
            raise QuotaExhausted("gemini: daily AI quota used up (X)")

    class Db:
        def lot(self, i): return {"id": i, "stage": "candidate", "verdict": None, "source_id": 1,
                                  "description": "x" * 500, "url": None, "title": "ALS Spurgeon", "price": None}
        def source(self, i): return {"name": "S", "adapter_config": {}}

    ctx = type("C", (), {})()
    ctx.classifier, ctx.db, ctx.stats = Clf(), Db(), {}
    ctx.ai_exhausted, ctx.ai_paused_until = False, 0.0
    task = {"payload": {"lot_id": 1}, "key": "k"}
    with pytest.raises(runner.AiPaused) as e:
        runner.h_classify(ctx, task)
    assert e.value.minutes == 30 and not ctx.ai_exhausted
    with pytest.raises(runner.AiPaused):
        runner.h_classify(ctx, task)              # still paused: no second AI request
    assert Clf.calls == 1
    ctx.ai_paused_until = time.monotonic() - 1     # pause over: the AI is asked again
    with pytest.raises(runner.AiPaused):
        runner.h_classify(ctx, task)
    assert Clf.calls == 2

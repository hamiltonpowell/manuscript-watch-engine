"""Alert emails that cut titles short: the photo's alt text gives the full one back."""
from engine.alerts import _blocks_from_html

FULL = "John Copley 1st Baron Lyndhurst Signed Letter 1826 /Autographed High Chancellor"


def card(n, shown, alt):
    return (f'<td><a href="https://www.ebay.com/itm/{n}"><img src="https://i.ebayimg.com/{n}.jpg" alt="{alt}"></a>'
            f'<a href="https://www.ebay.com/itm/{n}">{shown}</a><p>$45.00 Buy It Now</p></td>')


def texts(*cards):
    html = "<html><body><table><tr>" + "".join(cards) + "</tr></table></body></html>"
    return {h.rsplit("/", 1)[1]: t for h, t, _ in _blocks_from_html(html)}


def test_cut_title_is_completed_from_the_photo():
    out = texts(card(1, "John Copley 1st Baron Lyndhu...", FULL), card(2, "A Victorian teapot, silver", "teapot"))
    assert out["1"].startswith(FULL) and "$45.00" in out["1"]
    assert out["2"].startswith("A Victorian teapot, silver")


def test_single_character_ellipsis():
    assert texts(card(1, "John Copley 1st Baron Lyndhu\u2026", FULL))["1"].startswith(FULL)


def test_no_guessing():
    # alt text cut as well, or belonging to something else: the email's own words stay
    assert texts(card(1, "John Copley 1st Baron Lyndhu...", "John Copley 1st Baron Lyndhu..."))["1"].startswith(
        "John Copley 1st Baron Lyndhu...")
    assert texts(card(1, "John Copley 1st Baron Lyndhu...", "Photo"))["1"].startswith("John Copley 1st Baron Lyndhu...")


def test_two_listings_that_start_the_same_keep_their_own_titles():
    a, b = "Autograph Letter Signed by Rev. John Newton 1780", "Autograph Letter Signed by a Victorian grocer"
    out = texts(card(1, "Autograph Letter Signed by...", a), card(2, "Autograph Letter Signed by...", b))
    assert out["1"].startswith(a) and out["2"].startswith(b)


def test_broken_ai_answer_is_asked_again_once():
    import httpx
    from engine.classify import Classifier
    asked = []

    def ai(request):
        import json
        asked.append(json.loads(request.content)["temperature"])
        body = '{"author": "John Newton" "x"' if len(asked) == 1 else '{"author": "John Newton"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})
    c = Classifier("https://ai.example/", "k", "gemini-x", 0, client=httpx.Client(transport=httpx.MockTransport(ai)))
    assert c.ask("a letter")["author"] == "John Newton"
    assert asked == [0, 0.5]

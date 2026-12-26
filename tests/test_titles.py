"""Alert emails that cut titles short: the photo's alt text gives the full one back."""
from email.message import EmailMessage

import httpx

from engine import alerts, titles

FULL = "John Copley 1st Baron Lyndhurst Signed Letter 1826 /Autographed High Chancellor"
CUT = "John Copley 1st Baron Lyndhu..."


def card(n, shown, alt):
    return (f'<td><a href="https://www.ebay.com/itm/{n}"><img src="https://i.ebayimg.com/{n}.jpg" alt="{alt}"></a>'
            f'<a href="https://www.ebay.com/itm/{n}">{shown}</a><p>$45.00 Buy It Now</p></td>')


def read(*cards):
    msg = EmailMessage()
    msg["From"], msg["Subject"] = "eBay <ebay@ebay.com>", "New! john newton letter"
    msg.set_content("plain")
    msg.add_alternative("<html><body><table><tr>" + "".join(cards) + "</tr></table></body></html>", subtype="html")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    lots = alerts.lots_from_message(msg, client)[1]
    ids = [x.external_id for x in lots]
    fixed = titles.complete(msg, lots)
    assert [x.external_id for x in lots] == ids          # same items, so stars and hides stay with them
    return {x.url.rsplit("/", 1)[1]: x for x in lots}, len(fixed)


def test_cut_title_is_completed_from_the_photo():
    out, n = read(card(1, CUT, FULL), card(2, "A Victorian teapot, silver", "teapot"))
    assert n == 1 and out["1"].title.startswith(FULL)
    assert out["1"].description.startswith(FULL) and "$45.00" in out["1"].description
    assert "[From new-listing email:" in out["1"].description
    assert out["2"].title.startswith("A Victorian teapot, silver")


def test_single_character_ellipsis():
    assert read(card(1, CUT.replace("...", "\u2026"), FULL))[1] == 1


def test_no_guessing():
    assert read(card(1, CUT, CUT))[1] == 0
    assert read(card(1, CUT, "Photo"))[1] == 0


def test_two_listings_that_start_the_same_keep_their_own_titles():
    a, b = "Autograph Letter Signed by Rev. John Newton 1780", "Autograph Letter Signed by a Victorian grocer"
    out, n = read(card(1, "Autograph Letter Signed by...", a), card(2, "Autograph Letter Signed by...", b))
    assert n == 2 and out["1"].title.startswith(a) and out["2"].title.startswith(b)


def test_broken_ai_answer_is_asked_again_once():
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

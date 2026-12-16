import email
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import httpx

from engine import alerts

HTML = """<html><body><table>
<tr><td><img src="https://img.example.com/1.jpg"><a href="https://www.christies.com/lot/lot-123?utm=x">
Charles Spurgeon (1834-1892). Autograph letter signed to a deacon, 2 pages, 1879.</a><br>Estimate $2,000</td></tr>
<tr><td><a href="https://www.christies.com/lot/lot-456">John Newton autograph sermon notes, holograph manuscript</a></td></tr>
<tr><td><a href="https://www.christies.com/unsubscribe">Unsubscribe</a> | <a href="https://facebook.com/x">Facebook</a></td></tr>
</table></body></html>"""


def _msg():
    m = MIMEMultipart("alternative")
    m["From"] = 'Christies Auctions <alerts@christies.com>'
    m["Subject"] = "New lots matching: autograph letter"
    m.attach(MIMEText("plain version", "plain"))
    m.attach(MIMEText(HTML, "html"))
    return email.message_from_bytes(m.as_bytes())


def test_parse_items_and_skip_footer():
    with httpx.Client() as c:
        meta, lots = alerts.lots_from_message(_msg(), c)
    urls = [l.url for l in lots]
    assert len(lots) == 2, urls
    assert "Spurgeon" in lots[0].text and "Newton" in lots[1].text
    assert "Newton" not in lots[0].text
    assert "seller: Christies Auctions" in lots[0].description
    assert "[image: https://img.example.com/1.jpg]" in lots[0].description
    assert lots[0].external_id != lots[1].external_id


def test_tracker_detection():
    assert alerts.TRACKER.search("click.christies.com.")
    assert not alerts.TRACKER.search("www.christies.com.")

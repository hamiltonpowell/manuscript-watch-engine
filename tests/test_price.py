from engine.price import from_html, from_text


def test_structured_and_labelled_prices():
    assert from_html('<script type="application/ld+json">{"@type":"Product","offers":{"price":"1450.00","priceCurrency":"USD"}}</script>') == "$1,450"
    assert from_html('<main><p>Shipping: $10</p><p>Price: £1,200</p></main>') == "£1,200"
    assert "estimate" in from_html('<main><p>Estimate: 2,000 - 3,000 GBP</p></main>')
    assert from_html('<main><p>Sold for $900</p></main>') is None
    assert from_text("Autograph letter, 1789, 2 pp.") is None

"""robots.txt that cannot be read (server error, no answer) is a passing fault, not the site's rule.
On Dec 31 2026 two dealers' reads stopped at the same minute as 'disallowed by robots.txt' although both had
been read the day before; a one-off failure to read robots.txt had been taken as a block for the whole run."""
import httpx

from engine import fetch
from engine.fetch import Fetcher


def make(handler, monkeypatch, clock=None):
    slept = []
    monkeypatch.setattr("engine.fetch.time.sleep", lambda s: slept.append(s))
    if clock is not None:
        monkeypatch.setattr("engine.fetch.time.monotonic", lambda: clock[0])
    return Fetcher("test-agent", client=httpx.Client(transport=httpx.MockTransport(handler))), slept


def test_real_disallow_is_a_block(monkeypatch):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="<html>ok</html>")
    f, _ = make(handler, monkeypatch)
    r = f.get("https://shop.example/private/1", delay_s=0)
    assert r.status == "blocked" and r.reason == "disallowed by robots.txt"
    assert f.get("https://shop.example/stock/1", delay_s=0).ok


def test_one_hiccup_is_retried_quietly(monkeypatch):
    calls = []

    def handler(req):
        if req.url.path == "/robots.txt":
            calls.append(1)
            if len(calls) == 1:
                raise httpx.ConnectTimeout("no answer")
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text="<html>ok</html>")
    f, slept = make(handler, monkeypatch)
    assert f.get("https://shop.example/stock/1", delay_s=0).ok
    assert len(calls) == 2 and fetch.ROBOTS_RETRY_WAIT_S in slept


def test_unreadable_robots_reads_nothing_and_asks_again_later(monkeypatch):
    clock, pages, state = [1000.0], [], {"up": False}

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="") if state["up"] else httpx.Response(503)
        pages.append(str(req.url))
        return httpx.Response(200, text="<html>ok</html>")
    f, _ = make(handler, monkeypatch, clock)
    r = f.get("https://shop.example/stock/1", delay_s=0)
    assert r.status == "retry" and "robots.txt could not be read" in r.reason
    assert pages == []                                   # RFC 9309: nothing read while robots.txt is unreachable
    state["up"] = True
    assert f.get("https://shop.example/stock/1", delay_s=0).status == "retry"   # not asked again at once
    clock[0] += fetch.ROBOTS_RECHECK_S + 1
    assert f.get("https://shop.example/stock/1", delay_s=0).ok
    assert pages == ["https://shop.example/stock/1"]


def test_permitted_hosts_unchanged(monkeypatch):
    def handler(req):
        return httpx.Response(503) if req.url.path == "/robots.txt" else httpx.Response(200, text="<html>ok</html>")
    f, _ = make(handler, monkeypatch)
    f.permitted = {"shop.example": "test"}
    assert f.get("https://shop.example/stock/1", delay_s=0).ok

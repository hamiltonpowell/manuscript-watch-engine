"""Polite, deterministic fetching: robots.txt (RFC 9309), per-host throttling,
and honest outcomes. A refused or challenged page is BLOCKED, never 'ok'."""
from __future__ import annotations

import time
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

CHALLENGE_MARKERS = (
    "g-recaptcha", "h-captcha", "cf-challenge", "challenge-platform", "/cdn-cgi/challenge",
    "please verify you are a human", "are you a robot", "just a moment...", "access denied",
    "datadome", "perimeterx", "px-captcha", "javascript is required to continue", "bpbc-fallback",
    "enable javascript and cookies to continue", "checking your browser", "leastfactor(",
    "<title>client challenge</title>",      # Bibliopolis search pages (seen at James Cummins, Dec 28)
)


MAX_POLITE_DELAY_S = 60
UNREACHABLE = "disallow_all"     # robots.txt could not be read (server error or no answer)
ROBOTS_RETRY_WAIT_S = 3.0
ROBOTS_RECHECK_S = 600.0


def _load_permissions() -> dict:
    """sources/_permissions.json: hosts whose owners gave permission (as reported by
    Hamilton) to read their listings regardless of robots.txt. Challenge pages, logins
    and CAPTCHAs are still treated as blocked."""
    import json, pathlib
    p = pathlib.Path(__file__).resolve().parent.parent / "sources" / "_permissions.json"
    try:
        return {h.lower().removeprefix("www."): v for h, v in json.loads(p.read_text()).items()}
    except (OSError, ValueError):
        return {}


@dataclass
class FetchResult:
    status: str            # 'ok' | 'blocked' | 'retry' | 'error'
    url: str
    code: int | None = None
    text: str = ""
    reason: str = ""
    retry_after_s: float | None = None
    data: bytes = b""       # get_pdf only

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class Fetcher:
    def _get_capped(self, url: str, total_s: float = 120.0, max_bytes: int = 60_000_000) -> httpx.Response:
        """GET with a cap on the whole download. A server that trickles bytes slowly never trips
        the per-read timeout, and once held an entire hourly run for 20+ minutes."""
        import time as _t
        start = _t.monotonic()
        with self.client.stream("GET", url) as r:
            body = bytearray()
            for chunk in r.iter_bytes():
                body += chunk
                if _t.monotonic() - start > total_s or len(body) > max_bytes:
                    raise httpx.ReadTimeout(f"download exceeded {int(total_s)}s / {max_bytes} bytes")
            r._content = bytes(body)
        return r

    def __init__(self, user_agent: str, client: httpx.Client | None = None):
        self.ua = user_agent
        self.client = client or httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Language": "en,de;q=0.8,fr;q=0.7"},
            follow_redirects=True, timeout=httpx.Timeout(30.0, connect=15.0))
        self._robots: dict[str, urllib.robotparser.RobotFileParser | str] = {}
        self.permitted = _load_permissions()
        self._last: dict[str, float] = {}

    # -- robots ------------------------------------------------------------
    def _robots_for(self, url: str):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._robots.get(origin)
        if cached is not None and not (isinstance(cached, tuple) and time.monotonic() - cached[1] > ROBOTS_RECHECK_S):
            return cached[0] if isinstance(cached, tuple) else cached
        rp = urllib.robotparser.RobotFileParser()
        result: object = UNREACHABLE
        for attempt in range(2):        # one quiet second try: a single hiccup should not stop a site for a whole run
            try:
                r = self.client.get(origin + "/robots.txt")
            except httpx.HTTPError:
                r = None
            if r is not None and r.status_code < 500:
                if r.status_code >= 400:
                    rp.parse([])                        # RFC 9309: unavailable => allowed
                else:
                    rp.parse(r.text.splitlines())
                result = rp
                break
            if attempt == 0:
                time.sleep(ROBOTS_RETRY_WAIT_S)
        # RFC 9309: unreachable => assume full disallow. Nothing is read from the site while that holds, but it is
        # kept apart from a real "Disallow" (it is a passing fault, so the read is tried again later) and asked again
        # after a while instead of for the rest of the run.
        self._robots[origin] = (result, time.monotonic()) if result is UNREACHABLE else result
        return result

    def allowed(self, url: str) -> tuple[bool, float | None]:
        host = urlsplit(url).netloc.lower().removeprefix("www.")
        if host in self.permitted:      # site owner gave permission: robots.txt does not apply
            return True, None
        rp = self._robots_for(url)
        if rp is UNREACHABLE:
            return False, None
        assert isinstance(rp, urllib.robotparser.RobotFileParser)
        delay = rp.crawl_delay(self.ua) or rp.crawl_delay("*")
        return rp.can_fetch(self.ua, url), (float(delay) if delay else None)

    def _robots_refusal(self, url: str) -> FetchResult:
        """Not allowed to read this page. A real Disallow is a block; robots.txt that could not be read at all
        is a passing fault, so the page is not read now and the read is tried again later."""
        parts = urlsplit(url)
        cached = self._robots.get(f"{parts.scheme}://{parts.netloc}")
        if isinstance(cached, tuple) and cached[0] is UNREACHABLE:
            return FetchResult("retry", url, reason="robots.txt could not be read (site not answering)",
                               retry_after_s=ROBOTS_RECHECK_S)
        return FetchResult("blocked", url, reason="disallowed by robots.txt")

    # -- fetch -------------------------------------------------------------
    def _throttle(self, host: str, delay_s: float):
        wait = self._last.get(host, 0) + delay_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str, delay_s: float = 5.0, group: str | None = None) -> FetchResult:
        """group: sites run by one website platform share one pace, and a 'slow down' answer is
        handed back at once (no quick repeat); the caller moves on and tries that page again later."""
        ok, robots_delay = self.allowed(url)
        if not ok:
            return self._robots_refusal(url)
        if robots_delay and robots_delay > MAX_POLITE_DELAY_S:
            return FetchResult("blocked", url, reason=f"site asks robots to wait {int(robots_delay)}s between pages "
                                                      "— too slow to cover; needs another route")
        host = urlsplit(url).netloc
        self._throttle(f"platform:{group}" if group else host, max(delay_s, robots_delay or 0))
        for attempt in range(3):
            try:
                r = self._get_capped(url)
            except httpx.TimeoutException:
                return FetchResult("retry", url, reason="timeout")
            except httpx.HTTPError as e:
                return FetchResult("retry", url, reason=f"network error: {type(e).__name__}")
            if r.status_code == 429 and attempt < 2 and not group:
                # Told to slow down: wait as asked (or 30s, then 90s) and try once more.
                try:
                    wait = min(float(r.headers.get("retry-after") or 0), 120) or (30 if attempt == 0 else 90)
                except ValueError:
                    wait = 30 if attempt == 0 else 90
                time.sleep(wait)
                continue
            break
        return classify_response(url, r.status_code, r.text, r.headers.get("retry-after"))

    # -- headless browser, for sites that build their lists with JavaScript --
    def get_rendered(self, url: str, delay_s: float = 5.0, wait_selector: str | None = None,
                     wait_ms: int = 4000) -> FetchResult:
        """Load the page in headless Chromium exactly as a visitor's browser would.
        Same robots.txt and pacing rules; challenges are still reported as blocked."""
        ok, robots_delay = self.allowed(url)
        if not ok:
            return self._robots_refusal(url)
        self._throttle(urlsplit(url).netloc, max(delay_s, robots_delay or 0))
        page = self._browser_page()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=30000)
                except Exception:  # noqa: BLE001 — judged below from the content
                    pass
            page.wait_for_timeout(wait_ms)
            html = page.content()
            code = resp.status if resp else 200
        except Exception as e:  # noqa: BLE001
            return FetchResult("retry", url, reason=f"browser: {type(e).__name__}: {str(e)[:200]}")
        return classify_response(url, code, html)

    def get_rendered_sequence(self, url: str, click_selector: str, delay_s: float = 5.0,
                              max_clicks: int = 50, wait_selector: str | None = None,
                              wait_ms: int = 4000) -> list[FetchResult]:
        """Load a page, then press its 'next'/'load more' button until it disappears or is
        disabled, keeping a snapshot after each press — what a visitor paging through sees."""
        first = self.get_rendered(url, delay_s, wait_selector, wait_ms)
        if not first.ok:
            return [first]
        _, robots_delay = self.allowed(url)
        out = [first]
        page = self._page
        for _ in range(max_clicks):
            btn = page.query_selector(click_selector)
            if btn is None or not btn.is_visible() or btn.is_disabled() \
                    or (btn.get_attribute("aria-disabled") == "true"):
                break
            time.sleep(max(delay_s, robots_delay or 0))
            before = page.content()
            try:
                # A script click is what the button's own handler receives; it is not
                # blocked by cookie banners or sticky headers drawn over the button.
                btn.evaluate("b => b.click()")
                page.wait_for_timeout(wait_ms)
                html = page.content()
                if html == before:
                    page.wait_for_timeout(wait_ms * 2)
                    html = page.content()
            except Exception as e:  # noqa: BLE001
                out.append(FetchResult("retry", url, reason=f"browser click failed: {str(e)[:200]}"))
                break
            if html == before:
                out.append(FetchResult("retry", url, reason="pressing next did not change the page"))
                break
            out.append(classify_response(url, 200, html))
        else:
            out.append(FetchResult("error", url, reason=f"more than {max_clicks} pages"))
        return out

    def get_pdf(self, url: str, delay_s: float = 5.0) -> FetchResult:
        """A PDF the site offers for download, as bytes in .data. Same rules as every page: robots.txt,
        one polite pace per site, and a refusal is a refusal."""
        ok, robots_delay = self.allowed(url)
        if not ok:
            return FetchResult("blocked", url, reason="the site's rules for robots do not allow it")
        self._throttle(urlsplit(url).netloc, max(delay_s, min(robots_delay or 0, MAX_POLITE_DELAY_S)))
        try:
            r = self._get_capped(url)
        except httpx.HTTPError as e:
            return FetchResult("retry", url, reason=f"the download failed ({type(e).__name__})")
        if r.status_code != 200:
            return FetchResult("error", url, r.status_code, reason=f"the site answered {r.status_code}")
        if b"%PDF" not in r.content[:1024]:
            return FetchResult("error", url, 200, reason="the link does not lead to a PDF file")
        return FetchResult("ok", url, 200, data=r.content)

    def _browser_page(self):
        if getattr(self, "_page", None) is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch()
            ctx = self._browser.new_context(user_agent=self.ua, locale="en-US",
                                            viewport={"width": 1366, "height": 2000})
            self._page = ctx.new_page()
        return self._page

    def close(self):
        if getattr(self, "_browser", None):
            self._browser.close()
            self._pw.stop()
            self._page = None


def classify_response(url: str, code: int, text: str, retry_after: str | None = None) -> FetchResult:
    if code in (401, 403, 451):
        return FetchResult("blocked", url, code, reason=f"HTTP {code} (refused)")
    if code == 429 or code == 503:
        ra = None
        try:
            ra = float(retry_after) if retry_after else None
        except ValueError:
            pass
        return FetchResult("retry", url, code, reason=f"HTTP {code} (rate limited)", retry_after_s=ra)
    if code >= 500:
        return FetchResult("retry", url, code, reason=f"HTTP {code}")
    if code == 404 or code == 410:
        return FetchResult("error", url, code, reason=f"HTTP {code} (not found)")
    if code >= 400:
        return FetchResult("error", url, code, reason=f"HTTP {code}")
    if code == 202 and len(text) < 20000:
        return FetchResult("blocked", url, code, text, reason="HTTP 202 interstitial (browser check, not bypassed)")
    head = text[:20000].lower()
    found = next((m for m in CHALLENGE_MARKERS if m in head), None)
    if found and len(text) < 60000:
        return FetchResult("blocked", url, code, text, reason="bot challenge / CAPTCHA page (not bypassed; "
                                                              f"HTTP {code}, {len(text):,} characters, '{found}')")
    return FetchResult("ok", url, code, text)

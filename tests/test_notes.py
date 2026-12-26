"""Ham's Notes, tried in real browsers (a computer in Chromium, an iPhone in WebKit) against a real Postgres and a
real PostgREST, the same software Supabase uses. Only the sign-in is made up. All listings and notes are invented.
Needs MW_TEST_ADMIN_DSN and MW_TEST_REST (see .github/workflows/tests.yml, job "notes"); skipped otherwise."""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "site/index.html").read_text()
SQL = (ROOT / "sql/004_notes.sql").read_text()


def test_setup_text_on_the_page_is_the_script():
    on_page = re.search(r'<script type="text/plain" id="notesSql">\n(.*?)</script>', PAGE, re.S).group(1)
    assert on_page == SQL
    assert not re.search(r"\b(drop|delete|truncate|alter column)\b", re.sub(r"--.*", "", SQL), re.I)


ADMIN, REST = os.environ.get("MW_TEST_ADMIN_DSN"), os.environ.get("MW_TEST_REST")
live = pytest.mark.skipif(not (ADMIN and REST), reason="MW_TEST_ADMIN_DSN / MW_TEST_REST not set")
SECRET = os.environ.get("MW_TEST_JWT_SECRET", "")
SHOTS = Path(os.environ.get("MW_TEST_SHOTS", "/tmp/shots"))
OWNER, OTHER = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
API, SITE = "https://evyczhxqcgahmkzpoank.supabase.co", "https://site.test/"


def token(user=OWNER, ttl=3600, role="authenticated"):
    enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    head = enc(b'{"alg":"HS256","typ":"JWT"}') + "." + enc(json.dumps(
        {"sub": user, "role": role, "exp": int(time.time()) + ttl}).encode())
    return head + "." + enc(hmac.new(SECRET.encode(), head.encode(), hashlib.sha256).digest())


def rest(method, path, body=None, headers=None):
    req = urllib.request.Request(REST + path, method=method, data=body, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def as_user(method, path, body=None, user=OWNER):
    st, out = rest(method, path, json.dumps(body).encode() if body is not None else None,
                   {"Authorization": "Bearer " + token(user), "Content-Type": "application/json",
                    "Prefer": "return=representation"})
    return st, json.loads(out or b"null")


@pytest.fixture(scope="session")
def pg():
    import psycopg
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute((ROOT / "tests/stub_supabase.sql").read_text())
        c.execute("""create or replace function auth.uid() returns uuid language sql stable as
                     $$ select (nullif(current_setting('request.jwt.claims', true), '')::jsonb->>'sub')::uuid $$;
                     grant usage on schema auth, public to anon, authenticated;
                     -- the live table lets the signed-in owner change stars and hides only
                     revoke all on public.watch_manuscripts from anon, authenticated;
                     grant select on public.watch_manuscripts, public.watch_targets, public.watch_runs,
                       public.watch_coverage to authenticated;
                     grant update (starred, hidden) on public.watch_manuscripts to authenticated;
                     -- as on Supabase, new tables start open to the API roles: the script must close its own
                     alter default privileges in schema public grant all on tables to anon, authenticated;
                     insert into public.watch_manuscripts (id, user_id, author, description, listing_url, seller, price, status)
                     values ('ms-lead', '11111111-1111-1111-1111-111111111111', 'Matthew Henry', 'Sermon notes, 4 pp.',
                             'https://example.com/lot/3', 'Example House', '£900', 'verification_lead');""")
        c.execute((ROOT / "SETUP.sql").read_text())
        c.execute("drop table public.watch_notes; notify pgrst, 'reload schema'")   # start as the live site does today
        yield c


def add_table(pg):
    pg.execute(SQL)
    pg.execute(SQL)          # safe to run twice
    for _ in range(50):
        if as_user("GET", "/watch_notes")[0] == 200:
            return
        time.sleep(0.2)
    raise AssertionError("the new table did not show up")


class Site:
    """One signed-in browser. down=True cuts it off from the database; expire=True rejects its sign-in."""

    def __init__(self, browser, kind, device):
        self.kind, self.down, self.expire, self.renew_ok, self.renewed = kind, False, False, True, 0
        self.ctx = browser.new_context(**device)
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.ctx.route(SITE, lambda r: r.fulfill(body=PAGE, content_type="text/html"))
        self.ctx.route(API + "/**", self.answer)

    def answer(self, route):
        q = route.request
        cors = {"access-control-allow-origin": "*", "access-control-allow-headers": "*, authorization",
                "access-control-allow-methods": "*"}
        if q.method == "OPTIONS":
            return route.fulfill(status=200, headers=cors)
        path = q.url[len(API):]
        if self.down:
            return route.abort()
        if path.startswith("/auth/v1/token"):
            if "refresh_token" in path:
                self.renewed += 1
                if not self.renew_ok:
                    return route.fulfill(status=400, headers=cors, json={"msg": "Invalid Refresh Token"})
            self.expire = False
            return route.fulfill(headers=cors, json={"access_token": token(), "refresh_token": "r"})
        if path.startswith("/auth/"):
            return route.fulfill(status=204, headers=cors)
        if self.expire:
            return route.fulfill(status=401, headers=cors, json={"code": "PGRST303", "message": "JWT expired"})
        h = {k: v for k, v in q.headers.items() if k in ("authorization", "content-type", "prefer")}
        st, out = rest(q.method, path[len("/rest/v1"):], q.post_data_buffer, h)
        route.fulfill(status=st, headers={**cors, "content-type": "application/json"}, body=out)

    def sign_in(self):
        self.page.goto(SITE)
        return self.fill_login()

    def fill_login(self):
        self.page.fill("#email", "made-up@example.com")
        self.page.fill("#password", "made-up")
        self.page.click("#loginForm button")
        self.page.wait_for_selector("#results article")
        return self

    def card(self, author="Theodore Beza"):
        return self.page.locator("#results article").filter(has=self.page.locator("h3", has_text=author)).first

    def box(self, author="Theodore Beza"):
        return self.card(author).locator(".notebox")

    def write(self, text, author="Theodore Beza"):
        self.box(author).click()
        self.page.keyboard.type(text)

    def saved(self, author="Theodore Beza"):
        from playwright.sync_api import expect
        expect(self.card(author).locator(".notesaved[role=status]")).to_have_text("Saved")

    def refresh(self):
        with self.page.expect_response(re.compile("watch_runs")):
            self.page.click("#refresh")
        self.page.wait_for_function("document.getElementById('notice').textContent===''")

    def shot(self, name, author="Theodore Beza"):
        SHOTS.mkdir(parents=True, exist_ok=True)
        self.card(author).screenshot(path=str(SHOTS / f"{name}-{self.kind}.png"))


@pytest.fixture(scope="session")
def play():
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as p:
        yield p


@pytest.fixture(scope="session", params=["computer", "iphone"])
def browser(request, play):
    b = (play.chromium if request.param == "computer" else play.webkit).launch()
    b.kind = request.param
    b.device = {"viewport": {"width": 1280, "height": 900}} if request.param == "computer" else play.devices["iPhone 13"]
    yield b
    b.close()


@pytest.fixture
def new_site(browser, pg):
    made = []

    def make():
        s = Site(browser, browser.kind, browser.device)
        made.append(s)
        return s
    yield make
    for s in made:
        assert s.errors == []
        s.ctx.close()


@pytest.fixture
def site(new_site, pg):
    add_table(pg)
    pg.execute("delete from public.watch_notes")
    return new_site().sign_in()


def body_of(mid="ms-1"):
    rows = as_user("GET", f"/watch_notes?manuscript_id=eq.{mid}")[1]
    return rows[0]["body"] if rows else None


def text_of(mid="ms-1"):
    return "".join(p["t"] for p in body_of(mid) or [])


@live
def test_site_works_before_the_table_is_there(new_site, pg):
    pg.execute("drop table if exists public.watch_notes; notify pgrst, 'reload schema'")
    for _ in range(50):
        if as_user("GET", "/watch_notes")[0] == 404:
            break
        time.sleep(0.2)
    s = new_site().sign_in()
    s.page.wait_for_selector("#notesSetup:not([hidden])")
    assert "Copy the setup text" in s.page.inner_text("#notesSetup")
    assert s.page.locator(".notebox").count() == 0
    SHOTS.mkdir(parents=True, exist_ok=True)
    s.page.screenshot(path=str(SHOTS / f"setup-{s.kind}.png"))
    s.card().get_by_text("★ Starred").click()
    s.card().get_by_text("☆ Star").click()          # stars still work
    s.card().get_by_text("★ Starred").wait_for()
    add_table(pg)
    s.refresh()
    assert s.page.locator("#notesSetup").is_hidden()
    assert s.box().is_visible()


@live
def test_type_save_and_come_back(site, new_site):
    site.shot("1-empty")
    site.box().click()
    for i, line in enumerate(["Ask Lyon & Turnbull about this one.", "", "See www.christies.com/lot/12, then https://example.org/a_(b)."]):
        if i:
            site.page.keyboard.press("Enter")
        site.page.keyboard.type(line)
    site.shot("2-typing")
    site.saved()                                    # saves by itself, without leaving the box
    want = "Ask Lyon & Turnbull about this one.\n\nSee www.christies.com/lot/12, then https://example.org/a_(b)."
    assert text_of() == want
    site.card().get_by_role("button", name="Done").click()
    links = site.box().locator("a")
    assert [a.get_attribute("href") for a in links.all()] == ["https://www.christies.com/lot/12", "https://example.org/a_(b)"]
    assert all(a.get_attribute("target") == "_blank" and "noopener" in a.get_attribute("rel") for a in links.all())
    site.shot("3-saved")
    other = new_site().sign_in()                    # another device
    assert other.box().evaluate("b=>b.textContent") == want
    other.page.fill("#search", "turnbull")
    assert other.page.locator("#results article").count() == 1
    other.page.fill("#search", "no such words")
    assert other.page.locator("#results article").count() == 0


@live
def test_a_link_opens_in_a_new_tab(site):
    site.write("https://example.org/x")
    site.card().get_by_role("button", name="Done").click()
    site.ctx.route("https://example.org/**", lambda r: r.fulfill(body="ok"))
    with site.ctx.expect_page() as p:
        site.box().locator("a").click()
    assert p.value.url == "https://example.org/x"
    assert "editing" not in site.box().get_attribute("class")


@live
def test_put_a_link_on_words(site):
    site.write("Compare the 2019 sale first")
    site.box().evaluate("""b=>{const t=b.firstChild,r=document.createRange(),i=b.textContent.indexOf('2019 sale');
                           r.setStart(t,i);r.setEnd(t,i+9);getSelection().removeAllRanges();getSelection().addRange(r)}""")
    c = site.card()
    c.get_by_role("button", name="Add a link").click()
    assert c.get_by_label("Words to show").input_value() == "2019 sale"
    c.get_by_label("Web address").fill("javascript:alert(1)")
    c.get_by_role("button", name="Add link", exact=True).click()
    assert "doesn’t look like a web address" in c.inner_text()
    c.get_by_label("Web address").fill("christies.com/2019")
    site.shot("4-link")
    c.get_by_role("button", name="Add link", exact=True).click()
    site.saved()
    assert body_of() == [{"t": "Compare the "}, {"t": "2019 sale", "u": "https://christies.com/2019"}, {"t": " first"}]
    # nothing selected: both boxes are filled in, and typing goes on after the link
    c.get_by_role("button", name="Done").click()
    site.box().focus()
    site.page.keyboard.press("Enter")
    c.get_by_role("button", name="Add a link").click()
    c.get_by_label("Words to show").fill("Beza’s will")
    c.get_by_label("Web address").fill("https://example.org/will")
    site.page.keyboard.press("Enter")
    site.page.keyboard.type("is there.")
    site.saved()
    assert body_of()[-2:] == [{"t": "Beza’s will", "u": "https://example.org/will"}, {"t": " is there."}]
    c.get_by_role("button", name="Done").click()
    site.shot("5-links")
    # change it, then take it off
    site.box().focus()
    site.page.keyboard.press("Enter")
    site.box().evaluate("b=>{const t=b.querySelectorAll('a')[1].firstChild;getSelection().collapse(t,3)}")
    c.get_by_role("button", name="Add a link").click()
    assert c.get_by_label("Web address").input_value() == "https://example.org/will"
    c.get_by_role("button", name="Remove link").click()
    site.saved()
    assert body_of()[-1] == {"t": " first Beza’s will is there."}


PASTE = """(b,[text,html])=>{const d=new DataTransfer();d.setData('text/plain',text);if(html)d.setData('text/html',html);
  const e=new Event('paste',{bubbles:true,cancelable:true});Object.defineProperty(e,'clipboardData',{value:d});b.dispatchEvent(e)}"""


@live
def test_pasting(site):
    site.box().click()
    site.box().evaluate(PASTE, ["Lot 9 bad", '<style>p{}</style><p>Lot <a href="https://example.org/9">nine</a>\n <a href="javascript:window.hit=1">bad</a></p>'
                                '<p>next<img src=x onerror="window.hit=1"></p><script>window.hit=1</script>'])
    site.saved()
    assert body_of() == [{"t": "Lot "}, {"t": "nine", "u": "https://example.org/9"}, {"t": " bad\nnext"}]
    site.box().evaluate("b=>{const w=document.createTreeWalker(b,4);let t;while((t=w.nextNode()))if(t.data.includes('next'))"
                        "{const i=t.data.indexOf('next');getSelection().setBaseAndExtent(t,i,t,i+4)}}")
    site.box().evaluate(PASTE, ["https://example.org/next", ""])          # an address pasted over chosen words
    site.saved()
    assert body_of()[-1] == {"t": "next", "u": "https://example.org/next"}
    assert site.page.evaluate("window.hit") is None


@live
def test_notes_are_never_code(site, new_site, pg):
    bad = "<img src=x onerror=window.hit=1><script>window.hit=1</script>"
    site.write(bad)
    site.saved()
    pg.execute("update public.watch_notes set rev = rev + 1, body = body || %s::jsonb",
               (json.dumps([{"t": "click", "u": "javascript:window.hit=1"}, {"t": "<b>x</b>"}, 7, {"u": "x"}]),))
    s = new_site().sign_in()
    assert s.box().evaluate("b=>b.textContent") == bad + "click<b>x</b>"
    assert s.box().locator("a, img, script, b").count() == 0
    assert s.page.evaluate("window.hit") is None


@live
def test_two_devices(site, new_site):
    site.write("first")
    site.saved()
    two = new_site().sign_in()
    two.write(" second")
    two.saved()
    # opened for typing on the first device: it picks the newer words up
    site.card().get_by_role("button", name="Done").click()
    site.box().click()
    site.page.wait_for_function("document.querySelector('.notebox.editing').textContent==='first second'")
    # now both change it at once
    site.page.keyboard.type(" third")
    site.saved()
    two.page.keyboard.type(" fourth")
    two.card().get_by_text("also changed on another device").wait_for()
    assert "first second third" in two.card().inner_text()
    assert text_of() == "first second third"
    two.shot("6-two-devices")
    two.card().get_by_role("button", name="Keep what I have here").click()
    two.saved()
    assert text_of() == "first second fourth"


@live
def test_no_connection_keeps_the_words(site):
    site.down = True
    site.write("written in a tunnel")
    site.card().get_by_text("Not saved yet").wait_for()
    site.shot("7-offline")
    site.page.fill("#search", "beza")               # the list is drawn again: words and warning stay
    assert "written in a tunnel" in site.card().inner_text() and "Not saved yet" in site.card().inner_text()
    site.down = False
    site.card().get_by_role("button", name="Try now").click()
    site.saved()
    assert text_of() == "written in a tunnel"


@live
def test_sign_in_that_has_run_out(site):
    site.expire = True
    site.write("an hour later")
    site.saved()
    assert site.renewed == 1 and text_of() == "an hour later"
    site.expire, site.renew_ok = True, False
    site.page.keyboard.type(", a week later")
    site.card().get_by_text("Your sign-in ran out").wait_for()
    site.fill_login()
    site.page.wait_for_timeout(500)
    assert text_of() == "an hour later, a week later"
    assert site.page.locator("#login").is_hidden()


@live
def test_notes_outlast_the_engine(site, pg):
    site.write("keep me")
    site.saved()
    before = pg.execute("select starred, hidden, first_found, user_id from public.watch_manuscripts where id='ms-1'").fetchone()
    pub = "select * from engine.publish_manuscript('ms-1','Theodore Beza','new text','https://example.com/lot/1','Example House','£5',null,%s,'{\"summary\":\"new\"}')"
    pg.execute("update engine.config set owner_id = %s", (OWNER,))
    pg.execute(pub, (None,))
    site.refresh()
    assert site.box().inner_text().strip() == "keep me"
    pg.execute("update public.watch_manuscripts set starred = false where id = 'ms-1'")
    for status, tab in [("verification_lead", "Leads to verify"), ("filtered_out", "Filtered out"), ("duplicate", "All manuscripts")]:
        pg.execute(pub, (status,))
        site.refresh()
        site.page.locator("#tabs button", has_text=tab).click()
        assert site.box().inner_text().strip() == "keep me", status
    pg.execute(pub, ("verification_pending",))
    pg.execute("update public.watch_manuscripts set starred = %s where id = 'ms-1'", (before[0],))
    assert before == pg.execute("select starred, hidden, first_found, user_id from public.watch_manuscripts where id='ms-1'").fetchone()


@live
def test_a_box_on_every_listing(site):
    for tab in ["All manuscripts", "Leads to verify", "Favorites", "Hidden"]:
        site.page.locator("#tabs button", has_text=tab).click()
        n = site.page.locator("#results article").count()
        assert n and site.page.locator("#results article .notebox").count() == n, tab
    assert site.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@live
def test_nobody_else_can_read_or_write(pg):
    add_table(pg)
    pg.execute("delete from public.watch_notes")
    assert as_user("POST", "/watch_notes", {"manuscript_id": "ms-1", "body": [{"t": "private"}]})[0] == 201
    assert as_user("GET", "/watch_notes", user=OTHER) == (200, [])
    assert as_user("PATCH", "/watch_notes?manuscript_id=eq.ms-1", {"rev": 9}, user=OTHER) == (200, [])
    assert as_user("POST", "/watch_notes", {"manuscript_id": "ms-1", "user_id": OWNER, "body": []}, user=OTHER)[0] == 403
    assert as_user("PATCH", "/watch_notes?manuscript_id=eq.ms-1", {"user_id": OTHER})[0] == 403
    assert as_user("DELETE", "/watch_notes?manuscript_id=eq.ms-1")[0] == 403
    assert as_user("PATCH", "/watch_notes?manuscript_id=eq.ms-1", {"body": {"not": "a list"}})[0] == 400
    assert rest("GET", "/watch_notes")[0] in (401, 403)
    import psycopg
    with pytest.raises(psycopg.errors.InsufficientPrivilege), pg.transaction():
        pg.execute("set local role mw_engine")
        pg.execute("select * from public.watch_notes")

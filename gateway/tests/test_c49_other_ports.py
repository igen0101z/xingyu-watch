"""C-49: browsers do not tell ports apart. When the owner is signed in, a page of another program on the same host sends the
login cookie along with everything it asks for. It must not get in with that."""
from __future__ import annotations

import re
import time

import pytest
from console_page import ConsolePage
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth import AUTH_COOKIE_NAME, CONSOLE_HEADER
from app.config import GATEWAY_DIR
from app.console_login import MOST_TICKETS, TICKET_SEC, Tickets, session_value
from app.main import create_app

KEY = "the-long-and-random-key-of-the-gateway"
HOME = "http://192.0.2.1:18765"
OTHER = {"Origin": "http://192.0.2.1:8080", "Sec-Fetch-Site": "same-site"}  # what the browser says about the other program
OUTSIDE, NO_TICKET = 4401, 4403


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", KEY)
    return create_app()


@pytest.fixture
def page(app) -> ConsolePage:
    console = ConsolePage(app, client=("192.0.2.7", 40000), base_url=HOME)
    assert console.post("/api/auth/login", json={"token": KEY}).status_code == 200
    return console


@pytest.fixture(params=["the cookie of today", "the key itself"])  # browsers used to keep that, and some still have it
def other(request: pytest.FixtureRequest, app, page: ConsolePage) -> TestClient:
    """A page on another port, in the browser where the owner is signed in."""
    client = TestClient(app, client=("192.0.2.7", 40001), base_url=HOME)
    client.cookies.set(AUTH_COOKIE_NAME, KEY if request.param == "the key itself" else page.cookies[AUTH_COOKIE_NAME])
    return client


def connects(client: TestClient, path: str, **headers: str) -> int:
    """0 when it is let in, otherwise the number the connection was closed with."""
    try:
        with TestClient.websocket_connect(client, path, headers=headers) as ws:
            first = ws.receive_json()
            if first["type"] == "storage_warning":  # all that a page from before hears, which shows it at the top
                assert first["warnings"] == [{"message": "網頁已更新，請重新整理"}]
                first = ws.receive_json()
            assert first["type"] == "welcome"
            return 0
    except WebSocketDisconnect as closed:
        return closed.code


def ticket(page: ConsolePage) -> str:
    return page.post("/api/auth/ticket", json={}).json()["ticket"]


@pytest.mark.parametrize("path", ["/ws/monitor", "/ws/watch"])
def test_a_connection_needs_a_ticket_and_every_ticket_is_good_for_one(page: ConsolePage, other: TestClient, path: str) -> None:
    for address in (path, f"{path}?ticket=", f"{path}?ticket=guessed", f"{path}?token=guessed"):
        assert connects(other, address, **OTHER) == NO_TICKET, address
    with TestClient.websocket_connect(page, path) as ws:
        assert ws.receive_json()["type"] == "storage_warning"
    mine = f"{path}?ticket={ticket(page)}"
    assert connects(page, mine) == 0
    assert connects(page, mine) == NO_TICKET


def test_the_cookie_alone_changes_nothing(app, page: ConsolePage, other: TestClient) -> None:
    before, settings = len(app.state.profile_mgr.all()), app.state.config_mgr.settings.model_copy()
    plain = OTHER | {"Content-Type": "text/plain"}  # a browser sends this without asking first
    asks = [
        other.post("/api/history/clear", headers=plain),
        other.post("/api/auth/generate-token", headers=plain),
        other.post("/api/auth/password", content='{"password": "my own password"}', headers=plain),
        other.post("/api/config", content='{"omlx_max_tokens": 222}', headers=plain),
        other.post("/api/auth/ticket", headers=plain),
        other.post("/api/auth/logout", headers=plain),
        other.patch("/api/profiles/qianwen", json={"name": "x"}, headers=OTHER),
        other.delete("/api/profiles/gemini", headers=OTHER),
    ]
    assert [(r.status_code, r.json()) for r in asks] == [(403, {"detail": "網頁已更新，請重新整理"})] * len(asks)
    assert len(app.state.profile_mgr.all()) == before and app.state.config_mgr.settings == settings
    assert app.state.profile_mgr.get("qianwen").name == "千問"

    assert other.get("/api/config").status_code == 200, "reading works as before: pictures cannot send a header"
    assert page.post("/api/config", json={"omlx_max_tokens": 222}).status_code == 200
    assert app.state.config_mgr.settings.omlx_max_tokens == 222


def test_the_cookie_alone_asks_no_other_service(app, page: ConsolePage, other: TestClient) -> None:
    """It only reads, but every time the Gateway asked the service for the balance again."""
    made = page.post("/api/model-profiles", json={"name": "D", "provider": "openai_compat", "llm_base_url": "https://api.deepseek.com/v1", "llm_api_key": "mine", "llm_model": "m"})
    asked, one = [], f"/api/model-profiles/{made.json()['model_profile']['id']}/billing"

    async def balance(_mp) -> dict:
        asked.append(1)
        return {"status": "ok", "supported": True, "provider": "deepseek"}

    app.state.billing_svc._fetch_deepseek_balance = balance
    assert page.get("/api/billing/summary?refresh=0").status_code == 200 and len(asked) == 1  # the page of models
    for again in ("refresh=1", "refresh=true", "refresh=On", "refresh=0&refresh=1"):
        for path in ("/api/billing/summary", one):
            r = other.get(f"{path}?{again}", headers=OTHER)
            assert (r.status_code, r.json()) == (403, {"detail": "網頁已更新，請重新整理"}), again
    assert other.get(one).status_code == other.get("/api/billing/summary?refresh=0").status_code == 200, "a page from before looks at it in this way"
    assert len(asked) == 1
    assert page.get(f"{one}?refresh=1").json()["balance"]["cached"] is False and len(asked) == 2
    assert other.get(f"{one}?refresh=1", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200 and len(asked) == 3


def test_our_page_can_sign_out(page: ConsolePage) -> None:
    assert page.post("/api/auth/logout").json() == {"ok": True}
    assert AUTH_COOKIE_NAME not in page.cookies and page.get("/api/config").status_code == 401


def test_the_answer_to_strangers_is_the_same_as_before(app) -> None:
    stranger = TestClient(app, client=("192.0.2.9", 40000), base_url=HOME)
    assert stranger.post("/api/auth/logout").json() == {"ok": True}
    for headers in ({}, OTHER, {CONSOLE_HEADER: "1"}):
        r = stranger.post("/api/auth/ticket", headers=headers)
        assert (r.status_code, r.json()) == (401, {"detail": "Unauthorized", "auth_required": True, "token_configured": True})
    stranger.cookies.set(AUTH_COOKIE_NAME, "wbs_made-up")
    assert stranger.post("/api/history/clear").status_code == 401
    assert connects(stranger, "/ws/monitor") == connects(stranger, "/ws/monitor?ticket=guessed") == OUTSIDE


def test_the_key_in_a_header_needs_neither(app, page: ConsolePage, other: TestClient) -> None:
    for name, value in (("Authorization", f"Bearer {KEY}"), ("X-Watchbot-Token", KEY)):
        for client in (TestClient(app, client=("192.0.2.9", 1), base_url=HOME), other):  # also with a cookie next to it
            assert client.post("/api/config", json={"omlx_max_tokens": 300}, headers={name: value}).status_code == 200
            assert connects(client, "/ws/watch", **{name: value}) == connects(client, "/ws/monitor", **{name: value}) == 0
    for path in ("/ws/monitor", "/ws/watch"):
        assert connects(other, f"{path}?token={KEY}") == 0, "a program of the owner's own that runs in a browser"


def test_the_key_in_the_address_counts_next_to_a_cookie_that_is_worth_nothing(app, page: ConsolePage) -> None:
    """A program of the owner's own that runs in a browser did not get in any more where the owner had once been signed in."""
    program = TestClient(app, client=("192.0.2.7", 40001), base_url=HOME)
    signed_in = page.cookies[AUTH_COOKIE_NAME]
    page.post("/api/auth/password", json={"password": "三隻貓 on the roof"})
    for cookie in (signed_in, KEY, "wbs_made-up"):
        program.cookies.set(AUTH_COOKIE_NAME, cookie)
        for path in ("/ws/monitor", "/ws/watch"):
            assert connects(program, f"{path}?token={KEY}") == 0, cookie
            for guess in ("", "?token=", "?token=guessed", "?ticket=guessed", f"?token={signed_in}"):
                assert connects(program, path + guess) == OUTSIDE, guess
            assert connects(program, f"{path}?token={KEY}", Authorization="Bearer wrong") == OUTSIDE, "the header is asked first"
        assert program.get(f"/api/config?token={KEY}").status_code == 401, "only for connections"
    program.cookies.set(AUTH_COOKIE_NAME, page.cookies[AUTH_COOKIE_NAME])
    assert connects(program, "/ws/monitor?token=guessed", **OTHER) == NO_TICKET
    assert connects(program, f"/ws/monitor?token=guessed&ticket={ticket(page)}") == 0


def test_without_a_key_nothing_is_different(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WATCHBOT_ACCESS_TOKEN", raising=False)
    here = TestClient(create_app())
    assert connects(here, "/ws/monitor") == 0 and here.post("/api/config", json={"omlx_max_tokens": 300}).status_code == 200
    assert connects(here, f"/ws/monitor?ticket={here.post('/api/auth/ticket').json()['ticket']}") == 0  # what our page does all the same
    other = TestClient(create_app(), client=("192.0.2.7", 40000), base_url=HOME)  # from another computer nobody gets in, with any cookie
    for path in ("/ws/monitor", "/ws/watch"):
        for token in ("", "?token=", "?token=made-up"):
            assert connects(other, path + token, Cookie=f"{AUTH_COOKIE_NAME}=made-up") == OUTSIDE, path + token


def test_a_website_that_the_owner_allowed_works_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", KEY)
    monkeypatch.setenv("WATCHBOT_CORS_ORIGINS", "*, http://192.0.2.1:3000")
    theirs = TestClient(create_app(), client=("192.0.2.7", 40000), base_url=HOME)
    assert theirs.post("/api/auth/login", json={"token": KEY}).status_code == 200
    allowed = {"Origin": "http://192.0.2.1:3000"}
    r = theirs.post("/api/config", json={"omlx_max_tokens": 300}, headers=allowed)
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == allowed["Origin"]
    assert connects(theirs, "/ws/monitor", **allowed) == 0
    for name in (CONSOLE_HEADER, f"content-type,{CONSOLE_HEADER}"):  # it needs none, but may send ours like the console does
        asks = allowed | {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": name}
        assert theirs.options("/api/config", headers=asks).status_code == 200, name

    assert theirs.post("/api/config", json={"omlx_max_tokens": 301}, headers=OTHER).status_code == 403
    assert connects(theirs, "/ws/monitor", **OTHER) == NO_TICKET
    # another page cannot send our header: the browser asks first, and this is the answer
    for origin in (OTHER["Origin"], "null", "https://evil.example"):
        asks = {"Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": CONSOLE_HEADER}
        r = theirs.options("/api/auth/ticket", headers=asks)
        assert r.status_code == 400 and "access-control-allow-origin" not in r.headers


def test_a_ticket_from_before_a_new_key_or_password_is_worth_nothing(page: ConsolePage) -> None:
    for change in (
        lambda: page.post("/api/auth/password", json={"password": "三隻貓 on the roof"}),
        lambda: page.post("/api/auth/generate-token"),
        lambda: page.post("/api/auth/password", json={"password": ""}),
    ):
        old = ticket(page)
        assert change().status_code == 200
        assert connects(page, f"/ws/monitor?ticket={old}") == NO_TICKET, "the page has a new cookie, and the ticket was for the old one"
        assert connects(page, f"/ws/monitor?ticket={ticket(page)}") == 0


def test_tickets_run_out(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    tickets, cookie = Tickets(), session_value(KEY, "")
    early, late = tickets.give(cookie), tickets.give(cookie)
    now[0] += TICKET_SEC - 1
    assert tickets.take(early, cookie)
    now[0] += 2
    assert not tickets.take(late, cookie)

    first = tickets.give(cookie)
    others = [tickets.give(cookie) for _ in range(MOST_TICKETS)]
    assert len(tickets._given) == MOST_TICKETS == len(set(others)), "the memory they take has an end"
    assert not tickets.take(first, cookie) and tickets.take(others[0], cookie) and tickets.take(others[-1], cookie)
    assert not tickets.take(others[1], session_value(KEY, "another password"))
    assert not tickets.take(others[1], cookie), "whoever tried, it is used up"
    assert not tickets.take("票", "餅乾")


def test_every_request_of_our_pages_that_changes_something_says_so() -> None:
    found = {}
    for file in (p for p in (GATEWAY_DIR / "static").rglob("*.js") if "vendor" not in p.parts):
        for call in re.findall(r"\bfetch\((.*?)\);", file.read_text(encoding="utf-8").replace("\n", " ")):
            if "method" in call or "options" in call:
                found.setdefault(file.name, []).append("OURS" in call)
    assert set(found) >= {"api.js", "wav.js", "rig.js", "rig-list.js"} and all(all(said) for said in found.values()), found

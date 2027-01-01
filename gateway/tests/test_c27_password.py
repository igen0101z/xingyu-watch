"""C-27: signing in to the console with a password of one's own, next to the access key."""
from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from console_page import ConsolePage
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import console_login
from app.auth import AUTH_COOKIE_NAME
from app.console_login import LoginGuard, hash_password, password_matches, tidy, too_simple
from app.main import create_app

KEY = "the-long-and-random-key-of-the-gateway"
GOOD = "三隻貓 on the roof"


@pytest.fixture()
def app(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", KEY)
    return create_app()


def visitor(app, address: str = "192.0.2.7") -> ConsolePage:
    return ConsolePage(app, client=(address, 40000), base_url="http://192.0.2.1:18765")


def owner(app, address: str = "192.0.2.7") -> ConsolePage:
    c = visitor(app, address)
    assert c.post("/api/auth/login", json={"token": KEY}).status_code == 200
    return c


def let_in(c: ConsolePage) -> bool:
    return c.get("/api/config").status_code == 200


def test_a_password_opens_the_console_and_so_does_the_key(app, isolate_gateway_data_dir: Path) -> None:
    first = owner(app)
    assert first.get("/api/auth/status").json()["password_set"] is False
    r = first.post("/api/auth/password", json={"password": GOOD})
    assert r.status_code == 200 and r.json()["config"]["console_password_set"] is True and r.json()["new_key"] == ""
    assert let_in(first), "whoever set it stays inside"
    for word, code in ((GOOD, 200), (f"  {GOOD} ", 200), (KEY, 200), (GOOD + "x", 401), ("", 401), ("密碼", 401)):
        c = visitor(app)
        assert c.post("/api/auth/login", json={"token": word}).status_code == code, word
        assert let_in(c) is (code == 200)
    assert visitor(app).get("/api/auth/status").json()["password_set"] is True

    again = ConsolePage(create_app(), client=("192.0.2.9", 1), base_url="http://192.0.2.1:18765")  # after a restart
    assert again.post("/api/auth/login", json={"token": GOOD}).status_code == 200


def test_the_password_is_written_down_nowhere(app, isolate_gateway_data_dir: Path) -> None:
    c = owner(app)
    answer = c.post("/api/auth/password", json={"password": GOOD})
    stored = json.loads((isolate_gateway_data_dir / "runtime_config.json").read_text(encoding="utf-8"))["console_password_hash"]
    assert stored.startswith("scrypt$") and GOOD not in stored
    for r in (answer, c.get("/api/config"), c.get("/api/health"), c.get("/api/auth/status")):
        assert GOOD not in r.text and stored not in r.text and "console_password_hash" not in r.text
    with c.websocket_connect("/ws/monitor") as page:
        assert "console_password_hash" not in json.dumps(page.receive_json())
    assert KEY not in c.cookies[AUTH_COOKIE_NAME], "the browser does not get the key itself"
    c.post("/api/config", json={"console_password_hash": "scrypt$x$y"})  # not a setting
    assert app.state.config_mgr.settings.console_password_hash == stored


def test_a_new_password_or_key_sends_the_others_to_the_door(app) -> None:
    first, other = owner(app), owner(app)
    old_page = visitor(app)
    old_page.cookies.set(AUTH_COOKIE_NAME, KEY)  # from before: the key itself in the cookie
    assert let_in(old_page)
    first.post("/api/auth/password", json={"password": GOOD})
    assert let_in(first) and not let_in(other) and not let_in(old_page)
    assert visitor(app).get("/api/config", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200, "programs use the key as before"

    assert other.post("/api/auth/login", json={"token": GOOD}).status_code == 200
    first.post("/api/auth/password", json={"password": GOOD + "2"})
    assert let_in(first) and not let_in(other)
    other.post("/api/auth/login", json={"token": GOOD + "2"})
    key = first.post("/api/auth/generate-token", json={}).json()["token"]
    assert let_in(first) and not let_in(other)
    assert visitor(app).post("/api/auth/login", json={"token": key}).status_code == 200
    first.post("/api/auth/password", json={"password": ""})
    assert let_in(first) and visitor(app, "192.0.2.8").post("/api/auth/login", json={"token": GOOD + "2"}).status_code == 401


def test_open_pages_are_hung_up_when_the_password_changes(app) -> None:
    with owner(app) as first:
        other = owner(app)
        with first.websocket_connect("/ws/monitor") as page:
            assert page.receive_json()["type"] == "welcome"
            first.post("/api/auth/password", json={"password": GOOD})
            with pytest.raises(WebSocketDisconnect) as gone:
                while True:
                    page.receive_json()
            assert gone.value.code == 4408
        with first.websocket_connect("/ws/monitor") as page:
            assert page.receive_json()["type"] == "welcome"
        with other.websocket_connect("/ws/monitor") as page, pytest.raises(WebSocketDisconnect) as gone:
            page.receive_json()
        assert gone.value.code == 4401


@pytest.mark.parametrize("change", ["password", "key"])
def test_a_page_connected_as_a_watch_is_hung_up_as_well(app, change: str) -> None:
    """It went on with what it was: it could still change the settings. Real watches bring a key, not the cookie."""
    with owner(app) as first:
        other = owner(app)
        with first.websocket_connect("/ws/watch") as page:
            assert page.receive_json()["type"] == "welcome"
            first.post(f"/api/auth/{'password' if change == 'password' else 'generate-token'}", json={"password": GOOD})
            time.sleep(0.8)
            page.send_json({"type": "ping"})
            with pytest.raises(WebSocketDisconnect) as gone:
                while page.receive_json()["type"] != "pong":
                    pass
            assert gone.value.code == 4408
        with first.websocket_connect("/ws/watch") as page:
            assert page.receive_json()["type"] == "welcome"
        with other.websocket_connect("/ws/watch") as page, pytest.raises(WebSocketDisconnect) as gone:
            page.receive_json()
        assert gone.value.code == 4401


@pytest.mark.parametrize("how", ["paired", "the key", "the key next to a cookie"])
def test_watches_stay_connected(app, how: str) -> None:
    """A new key gets to the watch over this connection."""
    with owner(app) as first:
        bring = KEY
        if how == "paired":
            mgr = app.state.watch_mgr
            mgr.start_pairing()
            asked = mgr.request_code("dev-1", "W", "M")
            mgr.approve_code(asked["code"])
            bring = mgr.poll(asked["poll_token"])["access_token"]
        watch = first if how == "the key next to a cookie" else TestClient(app, client=("192.0.2.8", 1), base_url="http://192.0.2.1:18765")
        with TestClient.websocket_connect(watch, "/ws/watch", headers={"Authorization": f"Bearer {bring}"}) as line:
            assert line.receive_json()["type"] == "welcome"
            first.post("/api/auth/password", json={"password": GOOD})
            key = first.post("/api/auth/generate-token", json={}).json()["token"]
            time.sleep(0.8)
            line.send_json({"type": "ping"})
            while (said := line.receive_json())["type"] != "pong":
                pass
            first.post("/api/remote/push-watch", json={})
            while (said := line.receive_json())["type"] != "sync_remote_config":
                pass
            assert said.get("access_token") == (None if how == "paired" else key)


def test_watches_do_not_notice(app) -> None:
    c = owner(app)
    c.post("/api/auth/password", json={"password": GOOD})
    with visitor(app).websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {KEY}"}) as watch:  # one from before pairing
        assert watch.receive_json()["type"] == "welcome"
    for wrong in ("?token=" + quote(GOOD), ""):
        with visitor(app).websocket_connect("/ws/watch" + wrong) as watch, pytest.raises(WebSocketDisconnect) as gone:
            watch.receive_json()
        assert gone.value.code == 4401


def test_only_somebody_inside_may_set_it(app) -> None:
    assert visitor(app).post("/api/auth/password", json={"password": GOOD}).status_code == 401
    assert app.state.config_mgr.settings.console_password_hash == ""


def test_a_first_password_brings_a_key_along(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WATCHBOT_ACCESS_TOKEN", raising=False)
    app = create_app()
    here = ConsolePage(app, client=("127.0.0.1", 1), base_url="http://127.0.0.1:18765")  # on the computer itself no key is needed
    r = here.post("/api/auth/password", json={"password": GOOD}).json()
    assert len(r["new_key"]) >= 32 and let_in(here)
    assert visitor(app).post("/api/auth/login", json={"token": GOOD}).status_code == 200
    here.post("/api/config", json={"watchbot_access_token": ""})
    assert app.state.config_mgr.settings.console_password_hash == "" and here.get("/api/auth/status").json()["password_set"] is False


@pytest.mark.parametrize("word", ["", "short", "12345678901", "password", "Password123", "aaaaaaaaaaaa", "abababababab", "x" * 201])
def test_simple_passwords_are_refused(app, word) -> None:
    assert too_simple(tidy(word))
    if word:
        r = owner(app).post("/api/auth/password", json={"password": word})
        assert r.status_code == 400 and r.json()["detail"]


def test_passwords_are_the_same_from_every_keyboard() -> None:
    stored = hash_password(tidy("ｗａｔｃｈ 星星 ９９"))
    assert password_matches(tidy(" watch 星星 99 "), stored) and stored != hash_password(tidy("watch 星星 99"))
    assert not too_simple("839201744625") and not too_simple("我家的貓叫做小花")
    for broken in ("", "scrypt", "scrypt$!$!", "md5$a$b"):
        assert not password_matches("watch", broken)


def test_a_short_key_is_no_longer_accepted(app) -> None:
    c = owner(app)
    r = c.post("/api/config", json={"watchbot_access_token": "short"})
    assert r.status_code == 400 and "16 個字元" in r.json()["detail"] and app.state.config_mgr.settings.watchbot_access_token == KEY


# ---------------- Guessing ----------------


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    now = [1000.0]
    monkeypatch.setattr(console_login.time, "monotonic", lambda: now[0])
    yield now


def test_whoever_guesses_waits_longer_and_longer(clock) -> None:
    guard, waits = LoginGuard(), []
    for _ in range(12):
        assert guard.wait("a") == 0
        guard.wrong("a")
        waits.append(guard.wait("a"))
        clock[0] += waits[-1]
    assert waits == [0, 0, 0, 0, 30, 60, 120, 240, 480, 900, 900, 900]
    assert guard.wait("b") == 0
    guard.right("a")
    guard.wrong("a")
    assert guard.wait("a") == 0
    clock[0] += 4000
    guard.wrong("b")
    assert set(guard._tries) == {("b", "")} and set(guard._wrong) == {"b"}, "nothing is kept for ever"


def test_another_address_every_time_does_not_help(clock) -> None:
    guard = LoginGuard()
    for n in range(20):
        assert guard.wait("proxy", f"invented {n}") == 0
        guard.wrong("proxy", f"invented {n}")
    assert guard.wait("proxy", "invented again") == 60
    seen = 20
    for _ in range(3600):
        clock[0] += 1
        if guard.wait("proxy", f"at {clock[0]}") == 0:
            guard.wrong("proxy", f"at {clock[0]}")
            seen += 1
    assert seen <= 220


def test_signing_in_often_is_not_guessing(clock) -> None:
    guard = LoginGuard()
    for _ in range(50):
        assert guard.wait("home") == 0
        guard.wrong("home")  # every try is counted before it is looked at
        guard.right("home")


def test_the_door_stays_closed_while_waiting(app, monkeypatch: pytest.MonkeyPatch) -> None:
    inside = owner(app)
    inside.post("/api/auth/password", json={"password": GOOD})
    c = visitor(app, "203.0.113.5")
    assert [c.post("/api/auth/login", json={"token": f"guess {n}"}).status_code for n in range(5)] == [401] * 5
    r = c.post("/api/auth/login", json={"token": GOOD})
    assert r.status_code == 429 and int(r.headers["retry-after"]) in (29, 30) and "再試" in r.json()["detail"]
    assert let_in(inside) and visitor(app, "192.0.2.50").post("/api/auth/login", json={"token": GOOD}).status_code == 200, "others are not held up"
    later = time.monotonic() + 31
    monkeypatch.setattr(console_login.time, "monotonic", lambda: later)
    assert c.post("/api/auth/login", json={"token": GOOD}).status_code == 200


# ---------------- What Gemini found on 12/26 ----------------


def test_who_was_signed_out_stays_out_when_the_password_is_removed(app) -> None:
    first, other, old_page = owner(app), owner(app), visitor(app)
    old_page.cookies.set(AUTH_COOKIE_NAME, KEY)
    assert let_in(other) and let_in(old_page)
    first.post("/api/auth/password", json={"password": GOOD})
    first.post("/api/auth/password", json={"password": ""})
    assert let_in(first) and not let_in(other) and not let_in(old_page)

    # the same when an earlier key comes back
    other.post("/api/auth/login", json={"token": KEY})
    assert let_in(other)
    first.post("/api/config", json={"watchbot_access_token": "another-key-that-is-long"})
    first.post("/api/config", json={"watchbot_access_token": KEY})
    assert let_in(first) and not let_in(other)


def test_who_was_inside_before_the_update_stays_inside(app) -> None:
    """The value that older versions put into the browser."""
    c = visitor(app)
    c.cookies.set(AUTH_COOKIE_NAME, console_login.session_value(KEY, ""))
    assert app.state.config_mgr.settings.console_signed_in_since == "" and let_in(c)


def test_a_word_in_the_address_does_not_revive_an_old_cookie(app) -> None:
    first, old_page = owner(app), visitor(app)
    old_page.cookies.set(AUTH_COOKIE_NAME, KEY)
    first.post("/api/auth/password", json={"password": GOOD})
    assert old_page.get("/api/config?token=1").status_code == 401
    with old_page.websocket_connect("/ws/monitor?token=1") as page, pytest.raises(WebSocketDisconnect) as gone:
        page.receive_json()
    assert gone.value.code == 4401
    assert old_page.get("/api/config", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200


def test_strangers_who_use_up_the_tries_do_not_keep_out_the_owner(app) -> None:
    owner(app).post("/api/auth/password", json={"password": GOOD})
    for n in range(20):  # all of them come through the same proxy
        assert visitor(app).post("/api/auth/login", json={"token": "wrong"}, headers={"X-Forwarded-For": f"198.51.100.{n}"}).status_code == 401
    mine = {"X-Forwarded-For": "203.0.113.5"}
    answer = visitor(app).post("/api/auth/login", json={"token": GOOD}, headers=mine)
    assert answer.status_code == 429 and "存取金鑰" in answer.json()["detail"]
    c = visitor(app)
    assert c.post("/api/auth/login", json={"token": KEY}, headers=mine).status_code == 200 and let_in(c)
    assert visitor(app).post("/api/auth/login", json={"token": GOOD}, headers=mine).status_code == 429  # that does not start the tries anew


def test_a_short_key_from_before_has_to_wait_like_a_password(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "short-key")
    app = create_app()
    for _ in range(5):
        visitor(app).post("/api/auth/login", json={"token": "wrong"})
    assert visitor(app).post("/api/auth/login", json={"token": "short-key"}).status_code == 429


def test_very_long_input_costs_nothing(app, monkeypatch: pytest.MonkeyPatch) -> None:
    owner(app).post("/api/auth/password", json={"password": GOOD})
    monkeypatch.setattr(console_login, "_scrypt", lambda *_: pytest.fail("worked on it"))
    assert visitor(app).post("/api/auth/login", json={"token": "x" * 60_000}).status_code == 401
    assert visitor(app).post("/api/auth/login", json={"token": "x" * 100_000}).status_code == 413  # not even read (C-50)


def test_pages_from_outside_are_hung_up_when_the_key_is_taken_away(app) -> None:
    with owner(app) as far:
        with far.websocket_connect("/ws/monitor") as page:
            assert page.receive_json()["type"] == "welcome"
            assert far.post("/api/config", json={"omlx_max_tokens": 200, "watchbot_access_token": KEY}).status_code == 200  # still the same one
            time.sleep(0.8)
            page.send_json({"type": "ping"})
            while page.receive_json()["type"] != "pong":
                pass
            far.post("/api/config", json={"watchbot_access_token": ""})
            with pytest.raises(WebSocketDisconnect) as gone:
                while True:
                    page.receive_json()
            assert gone.value.code == 4408
        with far.websocket_connect("/ws/monitor") as page, pytest.raises(WebSocketDisconnect) as gone:
            page.receive_json()
        assert gone.value.code == 4401


def test_when_everybody_has_to_sign_in_again_is_said_nowhere(app) -> None:
    c = owner(app)
    c.post("/api/auth/password", json={"password": GOOD})
    since = app.state.config_mgr.settings.console_signed_in_since
    assert since and all(since not in c.get(where).text and "signed_in_since" not in c.get(where).text for where in ("/api/config", "/api/health", "/api/auth/status"))

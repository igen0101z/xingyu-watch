"""Browser tests for Settings -> 手錶與外網 (C-13 stage 3)."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
import json
import re
import threading
import time

import pytest
import websockets
from websockets.sync.client import connect

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect


def test_network_lan_urls_token_lifecycle_and_telemetry(server, open_page) -> None:
    page = open_page(server, "settings/network")
    expect(page.get_by_role("heading", name="手錶與外網")).to_be_visible()

    # 1) LAN URLs loaded from /api/health and clicking copies them
    lan_btn = page.locator("button.is-url").first
    expect(lan_btn).to_contain_text("ws://")
    lan_btn.click()
    expect(page.locator(".toasts")).to_contain_text("已複製")

    # 2) Save public URL -> sends ONLY watchbot_public_url
    sent: list[dict] = []
    page.on("request", lambda r: r.method == "POST" and r.url.endswith("/api/config") and sent.append(r.post_data_json))
    pub_input = page.get_by_label(re.compile("外網網址"))
    pub_input.fill("https://watchbot.example.com")
    page.get_by_role("button", name="儲存").click()
    expect(page.get_by_text("有未儲存的變更")).to_be_hidden()
    assert sent == [{"watchbot_public_url": "https://watchbot.example.com"}]
    assert server.api("/api/config")["watchbot_public_url"] == "wss://watchbot.example.com/ws/watch"
    # the addresses for at home do not include the one for outside, also after the page is opened again
    page.reload()
    expect(lan_btn).to_contain_text("ws://")
    expect(page.locator("button.is-url").filter(has_text="watchbot.example.com")).to_have_count(0)

    # 3) Generate access token -> calls /api/auth/generate-token, displays one-time copy box, marks token as 已設定
    page.get_by_role("button", name="產生").click()
    token_box = page.locator(".token-box")
    expect(token_box).to_be_visible()
    generated = token_box.locator("code").inner_text().strip()
    assert len(generated) >= 16
    expect(page.get_by_text("已設定", exact=True)).to_be_visible()
    expect(page.get_by_label(re.compile("存取金鑰"))).to_have_value("")

    # A new key instead of the old one locks out a watch that is not connected, so the page asks first
    made: list[str] = []
    page.on("request", lambda r: r.url.endswith("/api/auth/generate-token") and made.append(r.url))
    page.get_by_role("button", name="產生").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("目前沒有手錶連線")
    expect(dialog).to_contain_text("已配對的手錶不受影響")
    dialog.get_by_role("button", name="取消").click()
    expect(token_box.locator("code")).to_have_text(generated)
    key_box = page.get_by_label(re.compile("存取金鑰"))
    key_box.fill("typed-instead")
    page.get_by_role("button", name="儲存").click()
    page.get_by_role("dialog").get_by_role("button", name="取消").click()
    page.get_by_role("button", name="同步到手錶").click()
    page.get_by_role("dialog").get_by_role("button", name="取消").click()
    expect(key_box).to_have_value("typed-instead")
    page.get_by_role("button", name="捨棄變更").click()
    assert made == [] and len(sent) == 1
    page.get_by_role("button", name="產生").click()
    page.get_by_role("dialog").get_by_role("button", name="更換").click()
    expect(token_box.locator("code")).not_to_have_text(generated)
    assert len(made) == 1

    # 4) Clearing access token MUST warn first! Cancel keeps it; Confirm clears it.
    page.get_by_role("button", name="清除").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("僅能從主機存取")
    dialog.get_by_role("button", name="取消").click()
    expect(page.get_by_text("已設定", exact=True)).to_be_visible()

    page.get_by_role("button", name="清除").click()
    page.get_by_role("dialog").get_by_role("button", name="清除").click()
    expect(page.get_by_text("尚未設定", exact=True)).to_be_visible()
    assert server.api("/api/config")["access_token_enabled"] is False

    # 5) Telemetry switches: off at first (B-5); turning off main telemetry disables proactive switch; each sends only its field
    sent.clear()
    proactive = page.get_by_role("switch", name="主動關心")
    main_tel = page.get_by_role("switch", name="提供心率、步數與電量")
    expect(main_tel).to_have_attribute("aria-checked", "false")
    expect(proactive).to_be_disabled()
    main_tel.click()
    expect(proactive).to_be_enabled()
    proactive.click()
    expect(proactive).to_have_attribute("aria-checked", "false")
    main_tel.click()
    expect(main_tel).to_have_attribute("aria-checked", "false")
    expect(proactive).to_be_disabled()
    assert sent == [{"telemetry_enabled": True}, {"telemetry_proactive_enabled": False}, {"telemetry_enabled": False}]


def test_an_address_that_the_watch_would_not_use(make_server, open_page) -> None:
    server = make_server(WATCHBOT_PUBLIC_URL="ws://old.example.com/ws/watch")  # one that was saved before this was checked
    page = open_page(server, "settings/network", allow=("status of 400",))
    field = page.get_by_label(re.compile("外網網址"))
    expect(field).to_have_value("ws://old.example.com/ws/watch")
    page.get_by_role("switch", name="提供心率、步數與電量").click()
    expect(page.locator(".toasts")).to_contain_text("已儲存")

    field.fill("http://my.example.com")
    page.get_by_role("button", name="儲存").click()
    expect(page.locator(".toasts")).to_contain_text("外網網址格式錯誤，須以 https 或 wss 開頭")
    expect(page.get_by_text("有未儲存的變更")).to_be_visible()
    page.get_by_role("button", name="同步到手錶").click()
    expect(page.locator(".note.bad")).to_contain_text("須以 https 或 wss 開頭")
    assert server.api("/api/config")["watchbot_public_url"] == "ws://old.example.com/ws/watch"

    # Together with a new key: that is not saved either, because the watch would not hear of it
    key = page.get_by_label(re.compile("存取金鑰"))
    key.fill("a-new-and-long-access-key")
    with page.expect_response("**/api/config") as answer:
        page.get_by_role("button", name="同步到手錶").click()
    assert answer.value.status == 400
    assert server.api("/api/config")["access_token_enabled"] is False
    expect(key).to_have_value("a-new-and-long-access-key")

    field.fill("my.example.com")
    page.get_by_role("button", name="同步到手錶").click()
    expect(page.get_by_text("目前沒有手錶連線")).to_be_visible()
    expect(field).to_have_value("wss://my.example.com/ws/watch")
    expect(key).to_have_value("")
    expect(page.get_by_text("有未儲存的變更")).to_be_hidden()


def test_network_sync_to_watch_offline_guidance_and_live_watch(server, open_page) -> None:
    page = open_page(server, "settings/network")

    # 1) With 0 watches connected -> clear guidance instead of pretending it worked
    page.get_by_label(re.compile("外網網址")).fill("https://watchbot.example.com")
    page.get_by_role("button", name="同步到手錶").click()
    expect(page.get_by_text("目前沒有手錶連線")).to_be_visible()

    # 2) Connect a real fake watch WebSocket and push again -> receives sync_remote_config!
    received: list[dict] = []
    ready = threading.Event()
    got_sync = threading.Event()
    stop = threading.Event()

    async def _watch_client() -> None:
        ws_url = server.url.replace("http://", "ws://") + "/ws/watch"
        async with websockets.connect(ws_url) as ws:
            await ws.recv()  # welcome
            ready.set()
            while not stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                if isinstance(raw, str):
                    ev = json.loads(raw)
                    received.append(ev)
                    if ev.get("type") == "sync_remote_config":
                        got_sync.set()

    t = threading.Thread(target=lambda: asyncio.run(_watch_client()), daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        expect(page.get_by_role("main").get_by_text("手錶已連線", exact=True)).to_be_visible()
        expect(page.get_by_text("目前沒有手錶連線")).to_be_hidden()  # no longer true
        page.get_by_role("button", name="同步到手錶").click()
        expect(page.get_by_text("已同步到 1 支手錶")).to_be_visible()
        assert got_sync.wait(5)
        sync_ev = next(e for e in received if e.get("type") == "sync_remote_config")
        assert sync_ev["remote_url"] == "wss://watchbot.example.com/ws/watch"
    finally:
        stop.set()
        t.join(timeout=3)


def test_network_draft_survives_e16_interruptions(server, open_page) -> None:
    """E-16: half-typed public URL and access token survive sub-tab, page, character switch, toggle, external update, and restart."""
    page = open_page(server, "settings/network", allow=("WebSocket", "Failed to load resource"))
    pub = page.get_by_label(re.compile("外網網址"))
    tok = page.get_by_label(re.compile("存取金鑰"))
    pub.fill("https://draft-watch.example.com")
    tok.fill("draft-token-123")

    # Switch sub-tab & top-level page
    page.locator(".pick").filter(has_text="外觀").click()
    page.locator(".pick").filter(has_text="手錶與外網").click()
    expect(pub).to_have_value("https://draft-watch.example.com")
    expect(tok).to_have_value("draft-token-123")

    page.goto(f"{server.url}/#memory")
    page.goto(f"{server.url}/#settings/network")
    expect(pub).to_have_value("https://draft-watch.example.com")
    expect(tok).to_have_value("draft-token-123")

    # Character switch, same-page switch toggle, external config update, and Gateway restart
    server.api("/api/profiles/gemini/activate", {})
    page.get_by_role("switch", name="提供心率、步數與電量").click()
    server.api("/api/config", {"dual_track_opencc": False})
    expect(pub).to_have_value("https://draft-watch.example.com")
    expect(tok).to_have_value("draft-token-123")

    server.stop()
    expect(page.get_by_text("連線中斷")).to_be_visible()
    server.start()
    expect(page.get_by_text("連線中斷")).to_be_hidden(timeout=12000)
    expect(pub).to_have_value("https://draft-watch.example.com")
    expect(tok).to_have_value("draft-token-123")


def test_watch_pairing_full_flow_wrong_code_replace_warning_countdown_and_remove(server, open_page) -> None:
    """C-17 browser test: start pairing, wrong code, real simulated watch connect, replace warning, remove, and countdown expiry."""
    page = open_page(server, "settings/network", allow=("404", "Failed to load resource"))
    watch_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="手錶", exact=True))
    expect(watch_card).to_be_visible()

    # 1) Start pairing -> shows IP host to copy, 6-digit input, live countdown, and Cancel button
    watch_card.get_by_role("button", name="連接手錶").click()
    expect(watch_card.get_by_role("timer")).to_contain_text("剩餘")
    expect(watch_card.locator(".pair-host").first).to_be_visible()
    code_box = watch_card.get_by_label("輸入手錶顯示的 6 位數配對碼")
    expect(code_box).to_be_visible()

    # 2) Typing a wrong 6-digit code -> shows clear not-found message
    code_box.fill("000000")
    expect(watch_card.get_by_text("配對碼錯誤")).to_be_visible()

    # 3) Simulated watch requests a code -> typing it looks up watch name/model -> click 連接 -> watch connects -> appears in list!
    req = server.api("/api/watches/pairing/request", {"device_id": "sim-watch-1", "name": "Galaxy Watch 8", "model": "SM-L320"})
    code_box.fill(req["code"])
    expect(watch_card.get_by_text("Galaxy Watch 8（SM-L320）")).to_be_visible()
    watch_card.get_by_role("button", name="連接", exact=True).click()
    expect(watch_card.get_by_text("Galaxy Watch 8")).to_be_visible()

    polled = server.api("/api/watches/pairing/poll", {"poll_token": req["poll_token"]})
    assert polled["status"] == "approved"
    watch_tok = polled["access_token"]

    ready = threading.Event()
    closed_code: list[int] = []
    stop = threading.Event()

    async def _paired_watch() -> None:
        ws_url = server.url.replace("http://", "ws://") + "/ws/watch"
        try:
            async with websockets.connect(ws_url, additional_headers={"Authorization": f"Bearer {watch_tok}"}) as ws:
                await ws.recv()  # welcome
                ready.set()
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(ws.recv(), timeout=0.2)
                    except asyncio.TimeoutError:
                        continue
        except websockets.exceptions.ConnectionClosed as exc:
            closed_code.append(exc.rcvd.code if exc.rcvd is not None else 0)

    t = threading.Thread(target=lambda: asyncio.run(_paired_watch()), daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        expect(watch_card.get_by_text("已連線")).to_be_visible()

        # 4) While a watch is connected, pairing a second watch shows the replacement warning before approving
        watch_card.get_by_role("button", name="更換手錶").click()
        req2 = server.api("/api/watches/pairing/request", {"device_id": "sim-watch-2", "name": "Backup Watch", "model": "SM-L310"})
        watch_card.get_by_label("輸入手錶顯示的 6 位數配對碼").fill(req2["code"])
        expect(watch_card.get_by_text("Backup Watch（SM-L310）")).to_be_visible()
        expect(watch_card.get_by_text("新手錶連線後，原本的手錶將自動移除")).to_be_visible()

        # The watch that is connected right now can be paired again: nobody gets cut off, so there is no warning
        again = server.api("/api/watches/pairing/request", {"device_id": "sim-watch-1", "name": "Galaxy Watch 8", "model": "SM-L320"})
        watch_card.get_by_label("輸入手錶顯示的 6 位數配對碼").fill(again["code"])
        expect(watch_card.get_by_role("button", name="連接", exact=True)).to_be_visible()
        expect(watch_card.get_by_text("新手錶連線後，原本的手錶將自動移除")).to_be_hidden()
        watch_card.get_by_role("button", name="取消").click()

        # 5) Removing the watch asks for confirmation first; confirming disconnects it with 4401 and removes it from list
        watch_card.get_by_role("button", name="移除").click()
        dlg = page.get_by_role("dialog")
        expect(dlg).to_contain_text("確定要移除「Galaxy Watch 8」嗎？")
        dlg.get_by_role("button", name="取消").click()
        expect(watch_card.get_by_text("Galaxy Watch 8")).to_be_visible()

        watch_card.get_by_role("button", name="移除").click()
        page.get_by_role("dialog").get_by_role("button", name="移除").click()
        expect(watch_card.get_by_text("Galaxy Watch 8")).to_be_hidden()
        t.join(timeout=5)
        assert closed_code == [4401]
    finally:
        stop.set()
        t.join(timeout=3)

    # 6) Countdown expiry automatically closes the pairing form and displays the expiry message
    def _short_window(route):
        if route.request.method == "POST":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "active": True, "expires_at": 0, "expires_in": 2}),
            )
        else:
            route.continue_()

    page.route("**/api/watches/pairing", _short_window)
    watch_card.get_by_role("button", name="連接手錶").click()
    expect(watch_card.get_by_role("timer")).to_be_visible()
    expect(watch_card.get_by_text("配對已逾時")).to_be_visible(timeout=6000)
    expect(watch_card.get_by_label("輸入手錶顯示的 6 位數配對碼")).to_be_hidden()
    page.unroute("**/api/watches/pairing", _short_window)


def test_watch_that_connects_at_once_is_shown_as_connected(server, open_page) -> None:
    """The message that the watch is connected can overtake the answer to 連接. The older list must not win."""
    page = open_page(server, "settings/network")
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name="手錶", exact=True))
    card.get_by_role("button", name="連接手錶").click()
    expect(card.get_by_role("timer")).to_be_visible()
    asked = server.api("/api/watches/pairing/request", {"device_id": "quick-watch", "name": "Quick Watch"})

    with ExitStack() as watch:
        def _slow_answer(route) -> None:
            answer = route.fetch()
            key = server.api("/api/watches/pairing/poll", {"poll_token": asked["poll_token"]})["access_token"]
            url = server.url.replace("http", "ws", 1) + "/ws/watch"
            line = watch.enter_context(connect(url, additional_headers={"Authorization": f"Bearer {key}"}))
            assert json.loads(line.recv())["type"] == "welcome"
            time.sleep(0.4)  # the page hears about the connection first
            route.fulfill(response=answer)

        page.route("**/api/watches/pairing/approve", _slow_answer)
        card.get_by_label("輸入手錶顯示的 6 位數配對碼").fill(asked["code"])
        card.get_by_role("button", name="連接", exact=True).click()
        expect(page.locator(".toasts")).to_contain_text("已連接「Quick Watch」")
        expect(card.get_by_text("已連線", exact=True)).to_be_visible()
    expect(card.get_by_text("上次連線")).to_be_visible()


def test_a_watch_whose_app_is_closed_is_offline_and_can_be_replaced(server, open_page) -> None:
    """C-34: it stays in the list with when it was here. The old one goes when the new one connects."""
    url = server.url.replace("http", "ws", 1) + "/ws/watch"

    @contextmanager
    def _comes(key: str, device: str, **hello: str):
        with connect(url, additional_headers={"Authorization": f"Bearer {key}", "X-WatchBot-Device": device}) as line:
            assert json.loads(line.recv())["type"] == "welcome"
            line.send(json.dumps({"type": "hello", "device_id": device, **hello}))
            yield

    page = open_page(server, "home")
    star = page.locator(".trio a").filter(has=page.locator("b", has_text="手錶"))
    expect(star).to_contain_text("尚未連接")
    with _comes("", "dev-old", name="Galaxy Watch8", model="SM-L320"):  # never paired: this test has no key at all
        expect(star).to_contain_text("已連線")
    expect(star).to_contain_text("離線")
    expect(page.get_by_role("link", name="手錶離線")).to_be_visible()  # the corner of the menu

    page.goto(server.url + "/#settings/network")
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name="手錶", exact=True))
    old = card.locator(".row").filter(has_text="Galaxy Watch8")
    expect(old).to_contain_text(re.compile(r"離線・上次連線 \d\d:\d\d・SM-L320・使用存取金鑰"))

    card.get_by_role("button", name="更換手錶").click()
    asked = server.api("/api/watches/pairing/request", {"device_id": "dev-new", "name": "Pixel Watch 4"})
    card.get_by_label("輸入手錶顯示的 6 位數配對碼").fill(asked["code"])
    expect(card.get_by_text("新手錶連線後，原本的手錶將自動移除")).to_be_visible()
    card.get_by_role("button", name="連接", exact=True).click()
    new = card.locator(".row").filter(has_text="Pixel Watch 4")
    expect(new).to_contain_text("從未連線")
    expect(old).to_be_visible()
    key = server.api("/api/watches/pairing/poll", {"poll_token": asked["poll_token"]})["access_token"]
    with _comes(key, "dev-new", name="Pixel Watch 4"):
        expect(new).to_contain_text("已連線")
        expect(old).to_be_hidden()
        expect(card.get_by_role("button", name="移除")).to_have_count(1)


def test_in_docker_the_key_is_replaced_but_not_removed(make_server, open_page) -> None:
    """There, not even the browser of the host gets in without one (C-61)."""
    for inside in (True, False):
        server = make_server(**({"WATCHBOT_IN_CONTAINER": "1"} if inside else {}))
        page = open_page(server, "settings/network")
        page.get_by_role("button", name="產生").click()
        expect(page.get_by_text("已設定", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="產生")).to_be_enabled()
        expect(page.get_by_role("button", name="清除")).to_have_count(0 if inside else 1)

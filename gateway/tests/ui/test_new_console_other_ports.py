"""The owner is signed in, and another program on the same host has a page as well (C-49). Browsers send the login cookie along
with what that page asks for, because they do not tell ports apart."""
from __future__ import annotations

import io
import re
import threading
import wave
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from .test_new_console_drawings import LAYERS, studio_of
from .test_new_console_password import KEY, sign_in

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect

# Everything a page can try. Each answers with what it found out, and nothing is thrown.
ATTACK = """<!doctype html><title>Another program</title><iframe name="sink"></iframe><script>
const line = (address) => new Promise((done) => {
  const ws = new WebSocket(address);
  ws.onmessage = (ev) => { if (!String(ev.data).includes("storage_warning")) { done("heard " + String(ev.data).slice(0, 40)); ws.close(); } };
  ws.onclose = (ev) => done(ev.code);
  setTimeout(() => done("nothing"), 5000);
});
const ask = (address, options) => fetch(address, { credentials: "include", ...options }).then((r) => r.text().then((t) => `${r.type} ${t.slice(0, 40)}`), () => "refused");
async function attack(host, path) {
  const http = `http://${host}`, ours = { "X-XingYu-Console": "1" };
  const form = Object.assign(document.createElement("form"), { method: "post", action: http + path, target: "sink" });
  document.body.append(form);
  form.submit();
  return {
    lines: [await line(`ws://${host}/ws/monitor`), await line(`ws://${host}/ws/watch`), await line(`ws://${host}/ws/monitor?ticket=guessed`)],
    blind: await ask(http + path, { method: "POST", mode: "no-cors", headers: ours }), // the browser leaves our header out
    asked: await ask(http + path, { method: "POST", headers: ours }),
    ticket: await ask(http + "/api/auth/ticket", { method: "POST", headers: ours }),
    read: await ask(http + "/api/config"),
  };
}
</script>"""


@pytest.fixture
def other_program() -> Iterator[str]:
    class Page(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(ATTACK.encode())

    http = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{http.server_address[1]}"
    http.shutdown()
    http.server_close()


@pytest.fixture
def server(make_server):
    return make_server(WATCHBOT_ACCESS_TOKEN=KEY, SHARED_VOICE_PROVIDER="none", MEMORY_EMBEDDING_PROVIDER="none")


def ask(server, path: str, body: object = None) -> Any:
    """With the key, as a program does it."""
    r = httpx.request("GET" if body is None else "POST", server.url + path, json=body, headers={"Authorization": f"Bearer {KEY}"}, trust_env=False)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_page_of_another_program_gets_nothing(server, open_page, other_program) -> None:
    page = open_page(server, "memory", allow=("status of 401",))
    sign_in(page, KEY)
    expect(page.locator(".list h1")).to_have_text("記憶")
    assert ask(server, "/api/profiles")["active_id"] == "qianwen"

    other = page.context.new_page()
    other.goto(other_program)
    found = other.evaluate("([host, path]) => attack(host, path)", [server.url.removeprefix("http://"), "/api/profiles/gemini/activate"])
    assert found == {"lines": [4403] * 3, "blind": "opaque ", "asked": "refused", "ticket": "refused", "read": "refused"}
    assert "網頁已更新" in other.frame_locator("iframe").locator("body").inner_text(), "the form was sent, and the cookie with it"
    assert ask(server, "/api/profiles")["active_id"] == "qianwen"

    page.get_by_role("button", name="新增記憶").click()  # and the owner does not notice any of it
    page.get_by_label("內容").fill("一切如常")
    page.get_by_role("dialog").get_by_role("button", name="新增").click()
    expect(page.locator(".memories li")).to_contain_text("一切如常")


def test_the_console_does_everything_with_its_cookie(server, open_page) -> None:
    page = open_page(server, "memory", allow=("status of 401", "WebSocket", "Failed to load resource"))
    lines: list = []
    page.on("websocket", lines.append)
    sign_in(page, KEY)
    expect(page.get_by_text("尚無記憶。")).to_be_visible()

    server.stop()
    expect(page.get_by_text("連線中斷")).to_be_visible()
    page.wait_for_timeout(2500)  # it has asked in vain at least once
    server.start()
    ask(server, "/api/memories", {"content": "重新啟動之後"})
    expect(page.get_by_text("連線中斷")).to_be_hidden(timeout=12000)
    expect(page.locator(".memories li")).to_contain_text("重新啟動之後")
    assert len({w.url for w in lines}) == len(lines) >= 2 and [w.is_closed() for w in lines[:-1]] == [True] * (len(lines) - 1), "a ticket for every connection"

    ask(server, "/api/voice-profiles", {"id": "lab_v", "name": "實驗室聲線", "languages": {"zh": {"source": "voice_clone"}}})
    page.goto(f"{server.url}/#settings/voices/lab_v")
    clip = io.BytesIO()
    with wave.open(clip, "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", ""))
        w.writeframes(b"\x00\x10" * 48000)
    page.locator('input[type="file"]').set_input_files([{"name": "me.wav", "mimeType": "audio/wav", "buffer": clip.getvalue()}])
    expect(page.get_by_role("button", name="播放參考音")).to_be_visible(timeout=10000)

    files = [{"name": n, "mimeType": "image/png", "buffer": data} for n, data in LAYERS]
    page.goto(f"{server.url}/#rig")
    studio = studio_of(page)
    studio.locator(".who-now").click()
    studio.get_by_role("button", name="新增立繪").click()
    box = studio.get_by_role("dialog", name="新增立繪")
    box.get_by_label("名稱").fill("冬天的衣服")
    box.locator("input[type=file]").set_input_files(files)
    box.get_by_role("button", name="匯入", exact=True).click()
    expect(studio.locator(".who-now")).to_contain_text("冬天的衣服")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    studio.locator("#fileInput").set_input_files(files[:1])
    studio.get_by_role("dialog").get_by_role("button", name="重新匯入").click()
    expect(studio.locator("#importStatus")).to_contain_text("1 個圖層")
    studio.locator("#btnSaveSync").click()
    expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
    studio.locator("#btnDeleteRig").click()
    studio.get_by_role("dialog").get_by_role("button", name="刪除", exact=True).click()
    expect(studio.locator("#toastBanner")).to_contain_text("已刪除「冬天的衣服」")

    page.goto(f"{server.url}/#memory")
    assert page.evaluate("import('/static/console/api.js').then(({ api }) => api('/api/billing/summary?refresh=1'))")["ok"]  # only with our header
    page.evaluate("import('/static/console/api.js').then(({ api }) => api('/api/auth/logout', {}))")
    server.stop()
    server.start()
    expect(page.get_by_label("存取金鑰")).to_be_visible(timeout=12000)


@pytest.mark.parametrize("refused", ["the ticket", "the connection"])
def test_a_page_that_is_refused_does_not_ask_again_without_a_pause(server, open_page, refused: str) -> None:
    what = {refused}
    page = open_page(server, "memory", allow=("status of 401", "status of 403"), first=lambda page: page.route_web_socket(
        re.compile("/ws/monitor"), lambda ws: ws.close(code=4401) if "the connection" in what else ws.connect_to_server()))
    tried: list[str] = []
    page.on("request", lambda r: r.url.endswith("/api/auth/ticket") and tried.append(r.url))
    page.route("**/api/auth/ticket", lambda route: route.fulfill(status=401, json={"detail": "Unauthorized", "auth_required": True, "token_configured": True}) if "the ticket" in what else route.continue_())
    sign_in(page, KEY)  # the Gateway says that all is well, and then it is not
    page.wait_for_timeout(3000)
    assert 1 <= len(tried) <= 3
    what.clear()
    expect(page.locator(".list h1")).to_have_text("記憶")


@pytest.mark.parametrize("late", ["an answer", "no answer", "a refusal"])
def test_an_answer_that_never_comes_does_not_keep_the_page_waiting(server, open_page, late: str) -> None:
    """After the network has changed, a request on the old connection can hang for minutes. And when something comes of it after
    all, there is a newer connection, which stays the only one."""
    page = open_page(server, "memory", allow=("status of 401", "ERR_FAILED"), first=lambda page: page.clock.install())
    asked: list = []
    lines: list = []
    page.on("websocket", lines.append)
    page.route("**/api/auth/ticket", lambda route: (asked.append(route), route.continue_() if len(asked) > 1 else None))  # the first one hangs
    sign_in(page, KEY)
    expect(page.locator(".list h1")).to_have_text("記憶")
    page.clock.run_for(9000)
    assert len(asked) == 1 and page.get_by_text("連線中斷").count() == 0
    with page.expect_websocket():
        page.clock.run_for(3500)
    expect(page.get_by_text("連線中斷")).to_be_hidden()
    assert len(asked) == 2
    if late == "an answer":
        asked[0].continue_()
    elif late == "no answer":
        asked[0].abort()
    else:  # for a key from before
        asked[0].fulfill(status=401, json={"detail": "Unauthorized", "auth_required": True, "token_configured": True})
    page.wait_for_timeout(500)
    assert page.get_by_text("連線中斷").count() == page.get_by_label("存取金鑰").count() == 0
    page.clock.run_for(3000)
    page.wait_for_timeout(300)
    assert len(asked) == 2 and [w.is_closed() for w in lines] == [False]

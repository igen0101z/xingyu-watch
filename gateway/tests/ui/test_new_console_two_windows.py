"""What is typed on a page, while something else is saved, changed in another window or only half answered (C-62)."""
from __future__ import annotations

import sys

import httpx
import pytest
from websockets.sync.client import connect

from .test_new_console import FAKE_TOOLS
from .test_new_console_character import requests_of, toast
from .test_new_console_drawings import LAYERS, add, studio_of
from .test_new_console_models import save

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

ONE, OTHER = "http://192.168.1.7:9000/v1", "http://192.168.1.8:9000/v1"


def a_model(server, **more) -> None:
    server.api("/api/model-profiles", {"id": "my", "name": "自己架的", "llm_preset": "custom", "llm_base_url": ONE, "llm_model": "m", **more})


def test_a_typed_key_does_not_go_to_another_address(server, open_page) -> None:
    a_model(server)
    page = open_page(server, "settings/model/my")
    page.get_by_label("API Key", exact=True).fill("for the first one")
    page.get_by_label("名稱", exact=True).fill("新的名稱")
    page.goto(f"{server.url}/#settings/look")  # also while another page is open
    server.api("/api/model-profiles/my", {"llm_model": "another"})
    server.api("/api/model-profiles/my", {"llm_base_url": ONE.replace("v1", "v2")})  # the same computer
    page.goto(f"{server.url}/#settings/model/my")
    expect(page.get_by_label("API Key", exact=True)).to_have_value("for the first one")
    page.goto(f"{server.url}/#settings/look")
    server.api("/api/model-profiles/my", {"llm_base_url": OTHER})
    page.goto(f"{server.url}/#settings/model/my")
    expect(page.get_by_label("網址", exact=True)).to_have_value(OTHER)
    expect(page.get_by_label("API Key", exact=True)).to_have_value("")
    expect(page.get_by_label("名稱", exact=True)).to_have_value("新的名稱")


def test_a_typed_key_for_speech_does_not_go_to_another_address(server, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": ONE, "shared_voice_tts_base_url": ONE})
    page = open_page(server, "settings/voice")
    key = page.locator("input[type=password]").first
    key.fill("for the first one")
    server.api("/api/config", {"shared_voice_asr_base_url": OTHER, "shared_voice_tts_base_url": OTHER})
    expect(page.locator("input[type=text]").first).to_have_value(OTHER)
    expect(key).to_have_value("")


@pytest.mark.parametrize("kind", ["model", "voices"])
def test_a_new_one_with_the_name_of_an_old_one_starts_empty(server, open_page, kind: str) -> None:
    path = "/api/model-profiles" if kind == "model" else "/api/voice-profiles"
    new = {"id": "my", "name": "第一個", **({"llm_preset": "custom", "llm_base_url": ONE, "llm_model": "m"} if kind == "model" else {})}
    server.api(path, new)
    page = open_page(server, f"settings/{kind}/my")
    page.get_by_label("名稱", exact=True).fill("打到一半")
    page.goto(f"{server.url}/#settings/look")
    server.api(f"{path}/my", method="DELETE")
    page.wait_for_timeout(300)
    server.api(path, new | {"name": "第二個"})
    page.goto(f"{server.url}/#settings/{kind}/my")
    expect(page.get_by_label("名稱", exact=True)).to_have_value("第二個")


def test_two_characters_lose_a_tool_one_right_after_the_other(server, open_page) -> None:
    server.api("/api/mcp/servers", {"id": "cal", "name": "日曆", "transport": "stdio", "command": sys.executable, "args": [str(FAKE_TOOLS)]})
    page = open_page(server, "tools")
    page.route("**/api/mcp/servers/cal", lambda r: (page.wait_for_timeout(300), r.continue_()))
    people = page.locator(".person")
    people.filter(has_text="哈基米").click()
    people.filter(has_text="千問").click()
    expect(page.get_by_text("目前沒有可使用的角色")).to_be_visible()
    assert server.api("/api/mcp/servers")["servers"][0]["allowed_profiles"] == ["__none__"]


def test_another_name_for_a_tool_does_not_bring_back_its_address(server, open_page) -> None:
    server.api("/api/mcp/servers", {"id": "home", "name": "家裡", "transport": "http", "url": ONE, "headers": {"Authorization": "Bearer x"}})
    page = open_page(server, "tools")
    sent = requests_of(page)
    page.get_by_role("button", name="編輯").click()
    box = page.get_by_role("dialog")
    box.get_by_label("名稱", exact=True).fill("家裡的燈")
    server.api("/api/mcp/servers/home", {"url": OTHER, "headers": {}}, "PATCH")
    box.get_by_role("button", name="儲存", exact=True).click()
    expect(box).to_have_count(0)
    assert sent[-1][2] == {"name": "家裡的燈"}
    assert (now := server.api("/api/mcp/servers")["servers"][0])["url"] == OTHER and now["name"] == "家裡的燈"
    page.get_by_role("button", name="編輯").click()  # a key goes with the address it is for
    box.locator("textarea").first.fill("Authorization: Bearer y")
    box.get_by_role("button", name="儲存", exact=True).click()
    expect(box).to_have_count(0)
    assert sent[-1][2]["url"] == OTHER and sent[-1][2]["headers"] == {"Authorization": "Bearer y"}


def test_half_of_an_answer_is_not_saved(server, open_page) -> None:
    a_model(server)
    page = open_page(server, "settings/model/my")
    page.route("**/api/model-profiles/my", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok": true, "model_pro'))
    page.get_by_label("名稱", exact=True).fill("新的名稱")
    save(page)
    toast(page, "操作失敗")
    expect(page.get_by_label("名稱", exact=True)).to_have_value("新的名稱")
    expect(page.locator(".side .dot")).to_have_count(1)


def test_a_chosen_voice_belongs_to_where_it_was_chosen(server, open_page) -> None:
    server.api("/api/config", {"backup_voice_provider": "openai_audio", "backup_voice_asr_base_url": ONE, "backup_voice_tts_base_url": ONE})
    for i in ("one", "two"):
        server.api("/api/voice-profiles", {"id": i, "name": i})
    page = open_page(server, "settings/voices/one")
    waiting: list = []
    page.route("**/api/voice-profiles/one", lambda r: waiting.append(r))
    page.route("**/api/voice-service/voices*", lambda r: r.fulfill(json={"ok": True, "voices": [{"id": "zf_001"}, {"id": "zf_002"}]}))
    row = page.locator(".row").filter(has_text="備用語音的聲音")
    row.get_by_role("button").click()
    page.get_by_role("dialog").get_by_role("button", name="zf_001").click()
    page.wait_for_timeout(200)
    page.goto(f"{server.url}/#settings/voices/two")
    row.locator("input").fill("typed for two")
    waiting[0].continue_()
    toast(page, "已儲存")
    expect(row.locator("input")).to_have_value("typed for two")
    page.goto(f"{server.url}/#settings/voices/one")
    expect(row.locator("input")).to_have_value("zf_001")


@pytest.mark.parametrize("yes", [False, True])
def test_a_new_key_is_only_sent_to_the_watch_after_asking(make_server, open_page, yes: bool) -> None:
    server = make_server(WATCHBOT_ACCESS_TOKEN="the-old-key-1234567890")
    page = open_page(server, "memory", allow=("401",))
    page.locator("input[type=password]").fill("the-old-key-1234567890")
    page.keyboard.press("Enter")
    expect(page.get_by_role("navigation").first).to_be_visible()
    page.goto(f"{server.url}/#settings/network")
    sent = requests_of(page)
    with connect(f"{server.url.replace('http', 'ws')}/ws/watch?token=the-old-key-1234567890") as watch:
        watch.recv()
        expect(page.get_by_role("main").get_by_text("手錶已連線", exact=True)).to_be_visible()
        page.locator("input[type=password]").first.fill("another-key-1234567890")
        page.get_by_role("button", name="同步到手錶").click()
        box = page.get_by_role("dialog", name="確定要更換存取金鑰嗎？")
        box.get_by_role("button", name="更換" if yes else "取消").click()
        if yes:
            expect(page.get_by_text("已同步到 1 支手錶")).to_be_visible()
        page.wait_for_timeout(200)
    assert [body for _, path, body in sent if path == "config"] == ([{"watchbot_access_token": "another-key-1234567890"}] if yes else [])


def test_what_is_moved_while_it_is_saved_is_saved_too(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}")
    studio = studio_of(page)
    size = studio.locator("#slScale")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    size.fill("2.5")
    waiting: list = []
    page.route(f"**/api/rigs/{winter}", lambda r: waiting.append(r) if r.request.method == "POST" and not waiting else r.continue_())
    studio.locator(".who-now").click()
    studio.locator(".who-rows button").filter(has_text="千問").click()
    studio.get_by_role("dialog").get_by_role("button", name="儲存", exact=True).click()
    page.wait_for_timeout(200)
    size.fill("1.9")
    waiting[0].continue_()
    expect(studio.locator(".who-now b")).to_have_text("千問")
    assert server.api(f"/api/rigs/{winter}")["rig"]["framing"]["scale"] == 1.9


def test_bringing_layers_in_again_asks_first(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}")
    studio = studio_of(page)
    size = studio.locator("#slScale")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    size.fill("2.5")
    files = [{"name": n, "mimeType": "image/png", "buffer": data} for n, data in LAYERS[:1]]
    box = studio.get_by_role("dialog", name="確定要重新匯入嗎？")
    studio.locator("#fileInput").set_input_files(files)
    box.get_by_role("button", name="取消").click()
    expect(size).to_have_value("2.5")
    assert len(server.api(f"/api/rigs/{winter}")["rig"]["layers"]) == 2
    studio.locator("#fileInput").set_input_files(files)  # the same file again
    box.get_by_role("button", name="重新匯入").click()
    expect(studio.locator("#importStatus")).to_contain_text("1 個圖層")


def test_an_old_window_is_told_why_it_cannot_save(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("400",))
    studio = studio_of(page)
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    httpx.post(f"{server.url}/api/rigs/{winter}/import", files=[("files", ("00_dress.png", LAYERS[0][1], "image/png"))], trust_env=False)
    studio.locator("#slScale").fill("2.5")
    studio.get_by_role("button", name="儲存並同步到手錶").click()
    expect(studio.locator("#toastBanner")).to_have_text("立繪的圖層已變更，請重新載入頁面")

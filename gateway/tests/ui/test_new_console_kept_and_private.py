"""On the pages: the microphone, who reads the conversations, and what is too long to be kept (C-60)."""
from __future__ import annotations

import json
import re

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

HOME, COMPANY = "http://127.0.0.1:9/v1", "https://api.example.com/v1"
WATCHED = """
  window.tracks = []; window.contexts = [];
  const ask = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async (what) => { const stream = await ask(what); tracks.push(...stream.getTracks()); return stream; };
  const Real = window.AudioContext;
  window.AudioContext = class extends Real { constructor(...a) { super(...a); contexts.push(this); } };
"""
BREAKS = {
    "no context": "const First = window.AudioContext; let n = 0; window.AudioContext = class { constructor() { if (n++) throw new Error('no context'); return new First(); } };",
    "no module": "AudioWorklet.prototype.addModule = async () => { throw new Error('no module'); };",
    "no node": "window.AudioWorkletNode = class { constructor() { throw new Error('no node'); } };",
}


@pytest.mark.parametrize("what", BREAKS)
def test_the_microphone_is_off_when_it_could_not_be_started(server, open_page, what: str) -> None:
    page = open_page(server, "chat", first=lambda page: page.add_init_script(WATCHED + BREAKS[what]))
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.click()
    expect(page.locator(".toasts p")).to_contain_text(what)
    expect(button).to_have_attribute("aria-pressed", "false")
    assert page.evaluate("tracks.map((t) => t.readyState)") == ["ended"]
    assert page.evaluate("contexts.filter((c) => c.sampleRate && c !== contexts[0] && c.state !== 'closed').length") == 0


def test_the_microphone_goes_off_when_somebody_writes_before_it_was_ready(server, open_page) -> None:
    slow = "const add = AudioWorklet.prototype.addModule; AudioWorklet.prototype.addModule = async function (...a) { await new Promise((r) => { window.go = r; }); return add.apply(this, a); };"
    page = open_page(server, "chat", first=lambda page: page.add_init_script(WATCHED + slow))
    page.get_by_role("button", name="語音輸入").click()
    page.wait_for_function("!!window.go")
    assert page.evaluate("tracks.map((t) => t.readyState)") == ["live"]
    page.evaluate("import('/static/console/sound.js').then((m) => m.closeMic())")
    assert page.evaluate("tracks.map((t) => t.readyState)") == ["ended"]  # at once, and not when it would have been ready
    page.evaluate("go()")
    page.wait_for_timeout(300)
    expect(page.get_by_role("button", name="語音輸入")).to_have_attribute("aria-pressed", "false")
    expect(page.locator(".toasts p")).to_have_count(0)


@pytest.mark.parametrize("then", ["it fails", "it works"])
def test_pressing_again_before_the_microphone_was_ready_does_not_leave_the_first_one_on(server, open_page, then: str) -> None:
    """The first time it never gets ready (C-63)."""
    stuck = "const add = AudioWorklet.prototype.addModule; let n = 0; AudioWorklet.prototype.addModule = function (...a) { return n++ ? add.apply(this, a) : new Promise(() => {}); };"
    fails = "const again = navigator.mediaDevices.getUserMedia; let m = 0; navigator.mediaDevices.getUserMedia = async (what) => { if (m++) throw new Error('it fails'); return again(what); };"
    page = open_page(server, "chat", first=lambda page: page.add_init_script(WATCHED + stuck + (fails if then == "it fails" else "")))
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.click()
    page.wait_for_function("tracks.length === 1 && contexts.length > 1")
    button.click()
    if then == "it fails":
        expect(page.locator(".toasts p")).to_contain_text(then)
    expect(button).to_have_attribute("aria-pressed", "false" if then == "it fails" else "true")
    assert page.evaluate("tracks.map((t) => t.readyState)") == (["ended"] if then == "it fails" else ["ended", "live"])


def test_somebody_has_to_choose_who_reads_the_conversations(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_base_url": HOME, "llm_model": "m"})
    server.api("/api/config", {"memory_extract_model_profile_id": "mine"})
    server.api("/api/model-profiles/qwen", {"llm_provider": "openai_compat", "llm_base_url": COMPANY, "llm_model": "big", "llm_api_key": "test"})
    server.api("/api/model-profiles/mine", method="DELETE")
    page = open_page(server)
    page.get_by_role("button", name="記憶設定").click()
    row = page.locator("label.row").filter(has_text="整理用模型")
    expect(row).to_contain_text("原本的模型已刪除")
    expect(row.locator("select")).to_have_value("none")
    row.locator("select").select_option("auto")
    expect(row).not_to_contain_text("原本的模型已刪除")
    expect(row.locator("option[value=none]")).to_have_count(0)


def test_a_memory_that_is_too_long_can_still_be_shortened(server, open_page) -> None:
    server.api("/api/memories", {"content": "喜歡綠茶"})
    page = open_page(server, "memory", allow=("400",))
    long = "茶" * 241
    page.get_by_role("button", name="新增記憶").click()
    box = page.get_by_role("dialog")
    box.get_by_label("內容").fill(long)
    box.get_by_role("button", name="新增", exact=True).click()
    expect(box.get_by_role("alert")).to_contain_text("最多 240 個字元")
    expect(box.get_by_label("內容")).to_have_value(long)
    box.get_by_label("內容").fill(long[1:])
    box.get_by_role("button", name="新增", exact=True).click()
    expect(box).to_have_count(0)

    line = page.locator(".memories li").filter(has_text="喜歡綠茶")
    line.get_by_role("button", name="編輯").click()
    text = page.locator(".memories textarea")
    text.fill(long)
    page.locator(".memories").get_by_role("button", name="儲存").click()
    expect(page.locator(".toasts p").last).to_contain_text("最多 240 個字元")
    expect(text).to_have_value(long)


def test_the_page_says_that_older_messages_are_not_kept(make_server, open_page) -> None:
    server = make_server()
    file = server.data / "history_qianwen.json"
    said = [{"id": f"m{i}", "role": "user" if i % 2 else "assistant", "text": f"第 {i} 句", "timestamp": 1_790_000_000 + i} for i in range(119)]
    server.stop()
    file.write_text(json.dumps(said), encoding="utf-8")
    server.start()
    page = open_page(server, "chat")
    expect(page.locator(".bubble")).to_have_count(119)
    expect(page.get_by_text("僅保留最近 120 則訊息")).to_have_count(0)
    page.close()
    server.stop()
    file.write_text(json.dumps([*said, {**said[1], "id": "m119"}]), encoding="utf-8")
    server.start()
    page = open_page(server, "chat")
    expect(page.locator(".feed > *").first).to_have_text("僅保留最近 120 則訊息")

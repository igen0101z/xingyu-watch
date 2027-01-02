"""The console (C-13, C-14)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from websockets.sync.client import connect

from .conftest import SIZES

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect
FAKE_TOOLS = Path(__file__).with_name("fake_tools.py")
MCP = {"name": "測試日曆", "transport": "stdio", "command": sys.executable, "args": [str(FAKE_TOOLS)]}


def pick(page, name: str):
    """An entry of the second column (a row of buttons on phones)."""
    return page.locator(".pick").filter(has_text=re.compile(f"^\\s*{name}"))


@pytest.mark.parametrize("size", SIZES)
def test_every_page_opens_and_fits(server, open_page, size) -> None:
    server.api("/api/memories", {"content": "一條比較長的記憶，" * 12, "scope": "shared", "kind": "core", "importance": 5})
    srv = server.api("/api/mcp/servers", MCP)["server"]
    server.api(f"/api/mcp/servers/{srv['id']}/discover", {})
    for theme in ("dark", "light"):
        page = open_page(server, "memory", size, theme)
        for where in ("chat", "memory", "tools", "character", "settings", "settings/model", "settings/search", "settings/voice", "settings/voices", "settings/network"):
            page.goto(f"{server.url}/#{where}")
            title = {"chat": ".who h2", "settings/search": ".head h2", "settings/voice": ".head h2", "settings/network": ".head h2"}.get(where) if size == "phone" else None
            expect(page.locator(title or ".list h1").first).to_be_visible()
            page.wait_for_timeout(250)
            too_wide = page.evaluate(
                """() => [...document.querySelectorAll('.main *, .talk *, .about *, .who *, .list h1, .tabs *')].filter((e) => {
                    const r = e.getBoundingClientRect();
                    return r.width && (r.right > innerWidth + 1 || r.left < -1);
                }).map((e) => `${e.tagName}.${e.className}`).slice(0, 5)"""
            )
            assert too_wide == [], (size, theme, where)
            over_the_edge = page.evaluate(
                """() => [...document.querySelectorAll('.main .group, .main .rows, .main .row')].filter((e) => {
                    const r = e.getBoundingClientRect(), around = e.parentElement.getBoundingClientRect();
                    return r.width && (r.right > around.right + 1 || r.left < around.left - 1);
                }).map((e) => `${e.className}: ${e.innerText.slice(0, 20)}`).slice(0, 5)"""
            )
            assert over_the_edge == [], (size, theme, where)
            assert page.locator("svg.icon:empty").count() == 0, "an icon is missing from icons.js"
            assert page.evaluate("document.documentElement.scrollWidth") <= SIZES[size][0]
        assert page.evaluate("document.documentElement.dataset.theme") == theme


def test_memories_can_be_added_changed_found_and_removed(server, open_page) -> None:
    page = open_page(server)
    expect(page.get_by_text("尚無記憶。")).to_be_visible()

    page.get_by_role("button", name="新增記憶").click()
    page.get_by_role("button", name="新增", exact=True).click()
    expect(page.get_by_role("alert")).to_have_text("請輸入內容")
    page.get_by_label("內容").fill("喜歡喝無糖綠茶")
    page.get_by_role("switch", name="設為常駐").click()
    page.get_by_role("button", name="新增", exact=True).click()
    row = page.locator(".memories li")
    expect(row).to_have_count(1)
    expect(pick(page, "共用記憶")).to_contain_text("1")
    saved = server.api("/api/memories")["memories"][0]
    assert (saved["content"], saved["scope"], saved["kind"], saved["importance"]) == ("喜歡喝無糖綠茶", "shared", "core", 5)

    row.get_by_role("button", name="取消常駐").click()
    expect(row.get_by_role("button", name="設為常駐")).to_be_visible()
    row.get_by_role("button", name="編輯").click()
    row.get_by_role("textbox").fill("喜歡喝無糖紅茶")
    row.get_by_role("button", name="儲存").click()
    expect(row).to_contain_text("無糖紅茶")
    assert server.api("/api/memories")["memories"][0]["kind"] == "note"

    # a new memory belongs to the character whose list is open
    pick(page, "千問").click()
    expect(page.get_by_text("尚無記憶。")).to_be_visible()
    page.get_by_role("button", name="新增記憶").click()
    expect(page.get_by_label("適用角色")).to_have_value("qianwen")
    page.get_by_label("內容").fill("答應每天陪主人散步")
    page.get_by_role("button", name="新增", exact=True).click()
    expect(row).to_have_count(1)
    expect(row).to_contain_text("散步")

    pick(page, "全部").click()
    expect(row).to_have_count(2)
    page.get_by_role("searchbox", name="搜尋記憶").fill("紅茶")
    expect(row).to_have_count(1)
    expect(page.locator(".find-note")).to_contain_text("找到 1 筆")

    row.get_by_role("button", name="刪除").click()
    page.get_by_role("button", name="取消").click()
    assert len(server.api("/api/memories")["memories"]) == 2
    row.get_by_role("button", name="刪除").click()
    page.get_by_role("dialog").get_by_role("button", name="刪除").click()
    expect(page.get_by_text("找不到相關記憶")).to_be_visible()
    assert [m["content"] for m in server.api("/api/memories")["memories"]] == ["答應每天陪主人散步"]


def test_a_memory_that_is_being_changed_waits_for_its_own_buttons(server, open_page) -> None:
    for text in ("第一筆", "第二筆", "第三筆"):
        server.api("/api/memories", {"content": text, "scope": "shared"})
    page = open_page(server)
    row = lambda text: page.locator(".memories li").filter(has_text=text)
    box = page.locator(".memories li textarea")
    row("第一筆").get_by_role("button", name="編輯").click()
    box.fill("第一筆，改到一半")
    row("第二筆").get_by_role("button", name="設為常駐").click()
    expect(row("第二筆").get_by_role("button", name="取消常駐")).to_be_visible()
    expect(box).to_have_value("第一筆，改到一半")
    row("第三筆").get_by_role("button", name="編輯").click()
    expect(box).to_have_count(2)
    assert sorted(b.input_value() for b in box.all()) == ["第一筆，改到一半", "第三筆"]
    at = [b.input_value() for b in box.all()].index("第三筆")
    box.nth(at).fill("第三筆，改好了")
    box.nth(at).press("Enter")
    expect(row("第三筆，改好了")).to_have_count(1)
    expect(box).to_have_value("第一筆，改到一半")
    box.press("Escape")
    expect(box).to_have_count(0)
    assert sorted(m["content"] for m in server.api("/api/memories")["memories"]) == ["第一筆", "第三筆，改好了", "第二筆"]


def test_what_is_searched_for_is_not_part_of_an_address(server, open_page) -> None:
    """Addresses are written down by the Gateway and by whatever is in front of it (C-52)."""
    server.api("/api/memories", {"content": "喜歡 black tea", "scope": "shared"})
    server.api("/api/memories", {"content": "怕貓", "scope": "shared"})
    page = open_page(server)
    asked = []
    page.on("request", lambda r: asked.append(r.url))
    page.get_by_label("搜尋記憶").fill("cat")
    for how in page.get_by_label("搜尋模式").locator("option").all_text_contents():
        page.get_by_label("搜尋模式").select_option(label=how)
        for words, there in (("black", 1), ("cat", 0), ("BLACK t", 1), ("cat", 0)):
            page.get_by_label("搜尋記憶").fill(words)
            expect(page.locator(".memories li")).to_have_count(there)
    assert asked and not [url for url in asked if "black" in url.lower()]


def test_the_heading_and_the_buttons_belong_to_the_part_that_is_open(server, open_page) -> None:
    server.api("/api/memories", {"content": "大家的事", "scope": "shared", "kind": "core"})
    server.api("/api/memories", {"content": "只有哈基米知道", "scope": "gemini"})
    page = open_page(server)
    heading = page.locator(".head h2")
    expect(heading).to_contain_text("2 筆，常駐 1 筆")
    page.get_by_label("搜尋記憶").fill("大家的事")
    expect(page.locator(".memories li")).to_have_count(1)
    page.locator(".pick").filter(has_text="哈基米").click()
    expect(heading).to_contain_text("哈基米")
    expect(heading).not_to_contain_text("2 筆")
    page.get_by_label("搜尋記憶").fill("")
    expect(heading).to_contain_text("1 筆")


def test_it_says_when_more_memories_are_pinned_than_are_used(server, open_page) -> None:
    """Shared ones and her own count together, and only for the character of now."""
    for n in range(25):
        server.api("/api/memories", {"content": f"大家的第 {n} 件事", "scope": "shared", "kind": "core"})
    for n in range(15):
        server.api("/api/memories", {"content": f"千問的第 {n} 件事", "scope": "qianwen", "kind": "core"})
    server.api("/api/profiles/qianwen/activate", {})
    page = open_page(server)
    said = page.locator(".head + .note")
    expect(page.locator(".head h2")).to_contain_text("常駐 40 筆")
    expect(said).to_have_count(0)
    server.api("/api/memories", {"content": "千問的最後一件事", "scope": "qianwen", "kind": "core"})
    expect(said).to_have_text("目前角色的常駐記憶（含共用）有 41 筆，每次對話只參考其中 40 筆")
    part = page.locator(".pick")
    part.filter(has_text="共用記憶").click()
    expect(said).to_be_visible()
    part.filter(has_text="千問").click()
    expect(said).to_be_visible()
    part.filter(has_text="哈基米").click()
    expect(page.locator(".head h2")).to_contain_text("哈基米")
    expect(said).to_have_count(0)
    part.filter(has_text="全部").click()
    expect(said).to_be_visible()
    server.api("/api/profiles/gemini/activate", {})
    expect(said).to_have_count(0)
    server.api("/api/profiles/qianwen/activate", {})
    expect(said).to_be_visible()
    server.api("/api/model-profiles", {"id": "muse", "name": "Muse", "llm_provider": "muse_bridge", "llm_model": "meta-muse"})
    server.api("/api/profiles/qianwen", {"model_profile_id": "muse"})  # it remembers by itself and gets none of them
    expect(said).to_have_count(0)
    server.api("/api/config", {"memory_enabled": False})
    expect(said).to_have_count(0)


def test_the_list_of_models_comes_from_the_address_that_was_just_typed(server, open_page) -> None:
    server.api("/api/config", {"memory_embedding_provider": "openai_compat"})
    page = open_page(server)
    pick(page, "記憶設定").click()
    asked: list[dict] = []
    page.route("**/api/models/discover", lambda r: (asked.append(r.request.post_data_json), r.fulfill(json={"ok": True, "models": []})))
    page.evaluate("() => { const go = window.fetch; window.fetch = async (url, how) => { if (url === '/api/config') await new Promise((r) => setTimeout(r, 300)); return go(url, how); }; }")
    page.get_by_label("服務網址").fill("http://127.0.0.1:19999/v1")
    page.get_by_role("button", name="選擇").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    page.wait_for_timeout(200)
    assert [a["base_url"] for a in asked] == ["http://127.0.0.1:19999/v1"]


@pytest.mark.parametrize("size", SIZES)
def test_a_long_name_stays_out_of_the_buttons(server, open_page, size) -> None:
    server.api("/api/mcp/servers", {**MCP, "name": "ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEF"})
    page = open_page(server, "tools", size)
    title = page.locator(".head h2")
    expect(title).to_be_visible()
    words = title.evaluate("(e) => { const r = document.createRange(); r.selectNodeContents(e); return Math.max(...[...r.getClientRects()].map((b) => b.right)); }")
    box = title.bounding_box()
    assert words <= box["x"] + box["width"] + 1


def test_changes_from_elsewhere_appear_and_leave_typed_text_alone(server, open_page) -> None:
    page = open_page(server)
    page.get_by_role("button", name="新增記憶").click()
    page.get_by_label("內容").fill("打到一半的字")
    server.api("/api/memories", {"content": "手錶那邊新增的"})
    server.api("/api/profiles/gemini/activate", {})
    expect(page.locator(".memories li")).to_contain_text("手錶那邊新增的")
    expect(page.get_by_label("內容")).to_have_value("打到一半的字")


def test_memory_settings_do_not_promise_meaning_without_a_service_for_it(server, open_page) -> None:
    page = open_page(server)
    pick(page, "記憶設定").click()
    how = page.get_by_label("搜尋模式").locator("option").first
    expect(how).to_have_text("關鍵字")  # a new installation has no service for it
    expect(page.get_by_role("switch", name="合併重複的記憶")).to_have_count(0)  # what is alike is found by meaning only
    page.get_by_label("語意比對服務").select_option("openai_compat")
    expect(how).to_have_text("語意＋關鍵字（建議）")
    expect(page.get_by_role("switch", name="合併重複的記憶")).to_be_visible()


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_a_field_is_seen_before_it_is_chosen(server, open_page, theme) -> None:
    """The frame used to come out of nowhere, around what looked like a line of text."""
    server.api("/api/config", {"shared_voice_provider": "omlx", "memory_embedding_provider": "openai_compat"})
    look = """e => { const s = getComputedStyle(e), b = e.getBoundingClientRect(), row = e.closest(".rows");
        return { box: s.backgroundColor, card: getComputedStyle(row).backgroundColor, round: parseFloat(s.borderRadius), outline: s.outlineStyle, edge: s.borderColor,
                 size: [b.x, b.y, b.width, b.height], inside: b.left >= row.getBoundingClientRect().left && b.right <= row.getBoundingClientRect().right } }"""
    for where in ("settings/voice", "settings/network", "settings/model/deepseek", "memory", "character/qianwen"):
        page = open_page(server, where, theme=theme)
        if where == "memory":
            pick(page, "記憶設定").click()
        page.add_style_tag(content="* { transition: none !important; animation: none !important; }")  # a page moves up a little while it arrives
        fields = page.locator(".row > input:is([type=text], [type=password], [type=number]):visible")
        expect(fields.first).to_be_visible()
        for field in fields.all():
            field.scroll_into_view_if_needed()
            before = field.evaluate(look)
            field.focus()
            after = field.evaluate(look)
            assert before["box"] not in (before["card"], "rgba(0, 0, 0, 0)") and before["round"] >= 10 and before["inside"], (where, before)
            assert after["edge"] != before["edge"] and after["outline"] == "none" and after["size"] == before["size"], (where, before, after)


def test_the_keyboard_shows_where_it_is_on_every_kind_of_field(server, open_page) -> None:
    """A slider and a color have no edge that could take the color."""
    for where, field, count in (("settings/voice", "input[type=range]", 5), ("character/qianwen", "input[type=color]", 1)):
        page = open_page(server, where)
        if where == "settings/voice":
            page.get_by_role("radio", name="自訂").click()
        expect(page.locator(f".row > {field}")).to_have_count(count)
        reached = 0
        for _ in range(60):
            page.keyboard.press("Tab")
            here = page.evaluate("f => { const e = document.activeElement, s = getComputedStyle(e); return e.matches(f) && [s.outlineStyle, parseFloat(s.outlineWidth)] }", f".row > {field}")
            if here:
                assert here == ["solid", 2], (where, reached)
                reached += 1
        assert reached >= count, where


def test_the_keyboard_never_stops_where_nothing_shows_it(server, open_page) -> None:
    """The field for a file cannot be seen: the button around it shows the focus, or the keyboard passes it by."""
    server.api("/api/model-profiles", {"id": "muse", "name": "Muse", "llm_provider": "muse_bridge"})
    stop = """() => { const e = document.activeElement, box = e.getBoundingClientRect(), s = getComputedStyle(box.width > 2 ? e : e.closest("label") || e);
        return { file: e.type === "file", small: box.width <= 2, outline: [s.outlineStyle, parseFloat(s.outlineWidth)] } }"""
    for where, open_it, files in (
        ("settings/model/muse", lambda page: page.get_by_role("button", name="匯入配對憑證").click(), True),
        ("settings/voices/qianwen", lambda page: page.get_by_role("radio", name=re.compile("^參考音")).click(), False),
    ):
        page = open_page(server, where)
        open_it(page)
        expect(page.locator("input[type=file]")).to_have_count(1)
        stops = []
        for _ in range(40):
            page.keyboard.press("Tab")
            stops.append(page.evaluate(stop))
        assert any(s["file"] for s in stops) is files, where
        assert all(s["outline"] == ["solid", 2] for s in stops if s["small"]), where


def test_memory_settings_send_only_what_was_changed(server, open_page) -> None:
    page = open_page(server)
    pick(page, "記憶設定").click()
    sent: list[dict] = []
    page.on("request", lambda r: r.method == "POST" and r.url.endswith("/api/config") and sent.append(r.post_data_json))

    page.get_by_role("switch", name="自動摘要長對話").click()
    expect(page.get_by_role("switch", name="自動摘要長對話")).to_have_attribute("aria-checked", "false")
    page.get_by_label("語意比對服務").select_option("openai_compat")
    expect(page.get_by_text("尚未選擇模型，目前僅比對關鍵字")).to_be_visible()
    expect(page.get_by_text("請重建搜尋索引")).to_be_visible()
    expect(page.locator(".toasts p")).to_have_count(1)  # saved twice, said once
    name = page.get_by_label("模型名稱")
    name.fill("my-embedder")
    name.press("Enter")
    expect(page.get_by_text("尚未選擇模型，目前僅比對關鍵字")).to_have_count(0)
    page.get_by_label("語意比對服務").select_option("none")
    page.get_by_label("語意比對服務").select_option("openai_compat")
    expect(name).to_have_value("my-embedder")  # off and on again: still the same service
    key = page.get_by_label(re.compile("API Key"))
    key.fill("a-new-key")
    key.press("Enter")
    expect(key).to_have_value("a-new-key")  # it waits for its address (C-66)
    page.get_by_label("服務網址").fill("http://127.0.0.1:19991/v1")
    page.get_by_label("服務網址").press("Enter")
    expect(key).to_have_value("")  # a saved key is never shown again
    expect(key).to_have_attribute("placeholder", "已儲存")
    assert sent == [
        {"context_summary_enabled": False},
        {"memory_embedding_provider": "openai_compat", "memory_embedding_model": ""},
        {"memory_embedding_model": "my-embedder"},
        {"memory_embedding_provider": "none"},
        {"memory_embedding_provider": "openai_compat", "memory_embedding_model": "my-embedder"},
        {"memory_embedding_base_url": "http://127.0.0.1:19991/v1", "memory_embedding_api_key": "a-new-key"},
    ]


def test_a_key_typed_while_the_service_is_still_being_saved(server, open_page) -> None:
    server.api("/api/config", {"memory_embedding_base_url": "http://127.0.0.1:19991/v1"})
    page = open_page(server)
    pick(page, "記憶設定").click()
    service, key = page.get_by_label("語意比對服務"), page.get_by_label(re.compile("API Key"))
    service.select_option("openai_compat")
    expect(page.locator(".toasts p")).to_have_count(1)

    page.evaluate("""() => {
        const now = window.fetch;
        window.fetch = async (...args) => { if (String(args[0]).endsWith("/api/config")) await new Promise((go) => setTimeout(go, 400)); return now(...args); };
    }""")
    service.select_option("none")
    service.select_option("openai_compat")
    key.press_sequentially("a-new-key", delay=120)
    expect(key).to_have_value("a-new-key")
    key.press("Enter")
    expect(key).to_have_attribute("placeholder", "已儲存")
    assert server.api("/api/config")["memory_embedding_provider"] == "openai_compat"


def test_a_key_after_an_address_that_could_not_be_saved(server, open_page) -> None:
    """The key is meant for the address on the screen. Sent alone, it would go to the service that was used before."""
    old, new = "http://127.0.0.1:19991/v1", "http://127.0.0.1:19992/v1"
    server.api("/api/config", {"memory_embedding_provider": "openai_compat", "memory_embedding_base_url": old})
    page = open_page(server, allow=("500",))
    pick(page, "記憶設定").click()
    address, key = page.get_by_label("服務網址"), page.get_by_label(re.compile("API Key"))
    page.route("**/api/config", lambda r: r.fulfill(status=500, json={"detail": "磁碟已滿"}))
    address.fill(new)
    address.press("Enter")
    expect(page.locator(".toasts .bad")).to_contain_text("磁碟已滿")
    key.fill("a-new-key")
    key.press("Enter")
    page.wait_for_timeout(300)
    expect(key).to_have_value("a-new-key")  # refused as well: it is still there
    page.unroute("**/api/config")
    page.get_by_label("語意比對服務").focus()  # leaving a field tries it again
    expect(key).to_have_attribute("placeholder", "已儲存")
    expect(key).to_have_value("")
    saved = server.api("/api/config")
    assert (saved["memory_embedding_base_url"], saved["memory_embedding_api_key_set"]) == (new, True)

    # The key does not go along to another address, and that is said
    address.fill(old)
    address.press("Enter")
    expect(key).to_have_attribute("placeholder", "網址已變更，請重新輸入金鑰")
    assert not server.api("/api/config")["memory_embedding_api_key_set"]


def test_a_key_typed_for_a_service_that_could_not_be_chosen(server, open_page) -> None:
    server.api("/api/config", {"memory_embedding_provider": "omlx"})
    page = open_page(server, allow=("500",))
    pick(page, "記憶設定").click()
    service, key, name = page.get_by_label("語意比對服務"), page.get_by_label(re.compile("API Key")), page.get_by_label("模型名稱")
    model = name.input_value()
    page.route("**/api/config", lambda r: (page.wait_for_timeout(700), r.fulfill(status=500, json={"detail": "磁碟已滿"})))
    service.select_option("openai_compat")
    key.press_sequentially("half-a-k", delay=20)
    expect(page.locator(".toasts .bad").first).to_contain_text("磁碟已滿")
    page.unroute_all(behavior="wait")
    expect(service).to_have_value("omlx")  # what is really in use
    expect(name).to_have_value(model)
    service.select_option("openai_compat")
    expect(key).to_have_value("half-a-k")


def test_tools_can_be_added_allowed_and_removed(server, open_page) -> None:
    page = open_page(server, "tools")
    page.locator(".blank").get_by_role("button", name="新增工具來源").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="自訂指令").click()
    dialog.get_by_role("button", name="儲存並讀取工具").click()
    expect(dialog.get_by_role("alert")).to_have_text("請輸入名稱")
    dialog.get_by_label("名稱", exact=True).fill("測試日曆")
    dialog.get_by_label("指令", exact=True).fill(sys.executable)
    dialog.get_by_label("參數（每行一項）").fill(str(FAKE_TOOLS))
    dialog.get_by_role("button", name="儲存並讀取工具").click()

    # tools that change data start switched off
    expect(page.get_by_role("switch", name="list-events")).to_have_attribute("aria-checked", "true")
    expect(page.get_by_role("switch", name="delete-event")).to_have_attribute("aria-checked", "false")
    expect(pick(page, "測試日曆")).to_contain_text("1 / 2 個工具")
    page.get_by_role("button", name="測試", exact=True).click()
    expect(page.locator(".output")).to_have_text("今天沒有行程 <img src=x>")  # only text

    allowed = lambda: server.api("/api/mcp/servers")["servers"][0]["allowed_profiles"]
    people = page.locator(".person")
    expect(page.get_by_text("所有角色")).to_be_visible()
    people.filter(has_text="哈基米").click()
    expect(people.filter(has_text="哈基米")).to_have_attribute("aria-pressed", "false")
    assert allowed() == ["qianwen"]
    people.filter(has_text="千問").click()
    expect(page.get_by_text("目前沒有可使用的角色")).to_be_visible()
    assert allowed() == ["__none__"]
    page.get_by_role("button", name="允許所有角色使用").click()
    expect(page.get_by_text("所有角色（包含日後新增的角色）")).to_be_visible()  # and not the button 「允許所有角色使用」, which was there before
    assert allowed() == []

    page.get_by_role("button", name="移除").click()
    page.get_by_role("dialog").get_by_role("button", name="移除").click()
    expect(page.get_by_text("連接外部工具")).to_be_visible()
    assert server.api("/api/mcp/servers")["servers"] == []


def test_characters_on_muse_are_not_offered_tools(server, open_page) -> None:
    server.api("/api/mcp/servers", MCP)
    server.api("/api/model-profiles", {"id": "muse", "name": "Meta Muse", "llm_provider": "muse_bridge"})
    server.api("/api/profiles", {"id": "xiaoxue", "name": "小雪"})
    server.api("/api/profiles/gemini", {"model_profile_id": "muse"})
    allowed = lambda: server.api("/api/mcp/servers")["servers"][0]["allowed_profiles"]
    page = open_page(server, "tools")
    people = page.locator(".person")
    expect(people).to_have_text([re.compile("千問$"), re.compile("小雪$")])  # without 哈基米
    expect(page.get_by_text("不包含使用 Meta Muse 的角色（哈基米）")).to_be_visible()

    # one of the others off: 哈基米 keeps the permission for when it changes to another model
    people.filter(has_text="小雪").click()
    expect(people.filter(has_text="小雪")).to_have_attribute("aria-pressed", "false")
    assert sorted(allowed()) == ["gemini", "qianwen"]
    people.filter(has_text="千問").click()
    expect(page.get_by_text("目前沒有可使用的角色")).to_be_visible()
    assert allowed() == ["__none__"]
    people.filter(has_text="千問").click()
    expect(people.filter(has_text="千問")).to_have_attribute("aria-pressed", "true")
    people.filter(has_text="小雪").click()
    expect(page.get_by_text("所有角色（包含日後新增的角色）")).to_be_visible()  # and not the button 「允許所有角色使用」, which was there before
    assert allowed() == []

    server.api("/api/profiles/gemini", {"model_profile_id": "gemini"})
    expect(people).to_have_count(3)


def test_menu_slides_out_over_the_page_without_moving_it(server, open_page) -> None:
    page = open_page(server)
    rail, main = page.locator(".rail-in"), page.locator(".main")
    expect(page.locator(".list h1")).to_be_visible()
    before = main.bounding_box()
    assert rail.bounding_box()["width"] == 80
    rail.hover(position={"x": 40, "y": 300})
    page.wait_for_function("document.querySelector('.rail-in').offsetWidth === 190")
    assert main.bounding_box() == before
    page.mouse.move(900, 500)
    page.wait_for_function("document.querySelector('.rail-in').offsetWidth === 80")
    page.keyboard.press("Tab")  # and with the keyboard
    page.wait_for_function("document.querySelector('.rail-in').offsetWidth === 190")

    # touch screens have no mouse to point with
    tablet = open_page(server, size="tablet")
    tablet.locator(".rail-top").tap()
    tablet.wait_for_function("document.querySelector('.rail-in').offsetWidth === 190")
    tablet.locator(".rail-item").filter(has_text="工具").tap()
    tablet.wait_for_function("document.querySelector('.rail-in').offsetWidth === 80")
    expect(tablet.get_by_role("heading", name="工具", exact=True)).to_be_visible()

    phone = open_page(server, size="phone")
    expect(phone.locator(".tabs a")).to_have_text(["首頁", "對話", "設定"])
    expect(phone.locator(".rail-in")).to_be_hidden()


def test_without_a_watch_the_corner_leads_to_connecting_one(server, open_page) -> None:
    page = open_page(server)
    menu, part = page.locator(".rail"), page.locator(".pick[aria-current]")
    offer, numbers = menu.get_by_role("link", name="連接手錶"), menu.locator("dl")
    expect(offer).to_be_visible()
    expect(numbers).to_have_count(0)
    offer.click()
    expect(part).to_contain_text("手錶與外網")
    pick(page, "外觀").click()  # it also works from another part of the settings
    expect(page.get_by_role("heading", name="外觀")).to_be_visible()
    offer.click()
    expect(part).to_contain_text("手錶與外網")
    menu.get_by_role("link", name="記憶").click()  # and the settings stay where they were
    expect(page.get_by_role("searchbox", name="搜尋記憶")).to_be_visible()
    menu.get_by_role("link", name="設定").click()
    expect(part).to_contain_text("手錶與外網")

    with connect(f"ws://127.0.0.1:{server.port}/ws/watch", max_size=None, close_timeout=1) as watch:
        expect(numbers).to_have_text(re.compile("–.*–.*–"))
        expect(offer).to_have_count(0)
        watch.send(json.dumps({"type": "telemetry", "heart_rate": 72, "steps": 5000, "battery": 80}))
        expect(numbers).to_have_text(re.compile("72.*5,000.*80%"))
    expect(numbers).to_have_attribute("title", "手錶未連線")  # the numbers are still recent

    # with numbers to show, the offer must not flash by while the page opens
    page.add_init_script("""new MutationObserver(() => { window.offered ||= !!document.querySelector('.rail a[href="#settings/network"]'); })
        .observe(document, { childList: true, subtree: true })""")
    page.reload()
    expect(numbers).to_contain_text("72")
    assert not page.evaluate("window.offered")

    phone = open_page(server, "settings/network", "phone")
    expect(phone.get_by_role("heading", name="手錶與外網")).to_be_visible()


def test_coming_back_to_a_page_finds_it_as_it_was(server, open_page) -> None:
    for n in range(20):
        server.api("/api/memories", {"content": f"第 {n} 件事"})
    page = open_page(server, size="phone")
    expect(page.locator(".memories li")).to_have_count(20)
    where = "() => [document.querySelector('.list-rows').scrollLeft, document.querySelector('.main').scrollTop]"
    page.get_by_role("searchbox", name="搜尋記憶").fill("件事")
    expect(page.locator(".find-note")).to_be_visible()
    page.evaluate("() => { document.querySelector('.list-rows').scrollTo(40, 0); document.querySelector('.main').scrollTo(0, 400); }")
    before = page.evaluate(where)
    page.locator(".tabs a").filter(has_text="設定").tap()
    expect(page.get_by_role("heading", name="設定", exact=True)).to_be_visible()
    assert page.evaluate("document.querySelector('.list').scrollTop") == 0
    pick(page, "記憶").tap()
    expect(page.get_by_role("searchbox", name="搜尋記憶")).to_have_value("件事")
    assert min(before) > 0 and page.evaluate(where) == before


def test_a_filled_button_stays_filled_under_the_mouse(server, open_page) -> None:
    page = open_page(server, "settings/network", theme="light")
    button = page.get_by_role("button", name="同步到手錶")
    colour = "el => getComputedStyle(el).backgroundColor"
    before = button.evaluate(colour)
    button.hover()
    assert button.evaluate(colour) == before  # white text on a light grey button cannot be read


def test_theme_is_remembered_and_colours_follow_the_character(server, open_page) -> None:
    page = open_page(server, "settings")
    page.get_by_role("radio", name=re.compile("淺色")).click()
    page.reload()
    assert page.evaluate("document.documentElement.dataset.theme") == "light"
    hue = "() => Math.round(getComputedStyle(document.documentElement).getPropertyValue('--h'))"
    page.wait_for_function(f"({hue})() === 260")  # 千問, #3b82f6
    server.api("/api/profiles/gemini/activate", {})
    page.wait_for_function(f"({hue})() === 304")  # 哈基米, #a855f7


def test_signing_in(make_server, open_page) -> None:
    server = make_server(WATCHBOT_ACCESS_TOKEN="right-token")
    page = open_page(server, allow=("401",))
    expect(page.get_by_role("heading", name="登入星語")).to_be_visible()
    page.get_by_role("button", name="登入").click()
    expect(page.get_by_role("alert")).to_have_text("請輸入存取金鑰")  # there is no password yet
    page.get_by_label("存取金鑰").fill("wrong")
    page.get_by_role("button", name="登入").click()
    expect(page.get_by_role("alert")).to_have_text("金鑰錯誤")
    page.get_by_label("存取金鑰").fill("right-token")
    page.get_by_role("button", name="登入").click()
    expect(page.locator(".list h1")).to_have_text("記憶")


def test_comes_back_after_the_gateway_restarts(server, open_page) -> None:
    page = open_page(server, allow=("WebSocket", "Failed to load resource"))
    expect(page.get_by_text("尚無記憶。")).to_be_visible()
    server.stop()
    expect(page.get_by_text("連線中斷")).to_be_visible()
    server.start()
    server.api("/api/memories", {"content": "重新啟動之後"})
    expect(page.get_by_text("連線中斷")).to_be_hidden(timeout=12000)
    expect(page.locator(".memories li")).to_contain_text("重新啟動之後")


def test_a_dialog_closes_only_on_purpose(server, open_page) -> None:
    server.api("/api/memories", {"content": "要留著的記憶"})
    page = open_page(server)
    page.get_by_role("button", name="新增記憶").click()
    text = page.get_by_label("內容")
    box, field = page.get_by_role("dialog").bounding_box(), text.bounding_box()

    page.mouse.click(box["x"] + 8, box["y"] + box["height"] / 2)  # the edge inside the dialog
    expect(text).to_be_visible()
    page.mouse.move(field["x"] + 20, field["y"] + 20)  # selecting text and letting go outside
    page.mouse.down()
    page.mouse.move(box["x"] - 80, field["y"] + 20)
    page.mouse.up()
    expect(text).to_be_visible()
    text.fill("打了很久的字")
    page.mouse.click(box["x"] - 80, box["y"] + 40)  # outside by accident, with something typed
    expect(text).to_have_value("打了很久的字")
    text.fill("")
    page.mouse.click(box["x"] - 80, box["y"] + 40)
    expect(text).to_be_hidden()
    expect(page.get_by_role("button", name="新增記憶")).to_be_focused()

    # Enter pressed twice must not remove anything
    page.locator(".memories li").get_by_role("button", name="刪除").focus()
    page.keyboard.press("Enter")
    expect(page.get_by_role("dialog").get_by_role("button", name="取消")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.get_by_role("dialog")).to_be_hidden()
    assert len(server.api("/api/memories")["memories"]) == 1


def test_rig_studio_keeps_its_work_while_another_page_is_open(server, open_page) -> None:
    page = open_page(server, "rig")
    studio = page.frame_locator(".studio iframe")
    expect(studio.locator("body")).to_be_visible()
    studio.locator("body").evaluate("() => { window.notStartedAgain = true; }")
    page.goto(f"{server.url}/#memory")
    expect(page.get_by_text("尚無記憶。")).to_be_visible()
    expect(page.locator(".studio iframe")).to_be_hidden()
    page.goto(f"{server.url}/#rig")
    expect(page.locator(".studio iframe")).to_be_visible()
    assert studio.locator("body").evaluate("() => window.notStartedAgain") is True


def test_the_preview_shows_the_button_of_the_watch_in_the_colour_of_the_character(server, open_page) -> None:
    page = open_page(server, "rig")
    edge = """() => {
      const c = document.getElementById("overlayCanvas"), r = c.width * 0.44; // the outer edge of the button, on its left side
      return [...c.getContext("2d").getImageData(Math.round(c.width / 2 - r * 0.153), Math.round(c.height / 2 + r * 0.77), 1, 1).data];
    }"""

    def shown(profile: str) -> list[int]:
        server.api(f"/api/profiles/{profile}", {"theme_color": {"gemini": "#e11d48", "qianwen": "#3b82f6"}[profile]})
        page.reload()
        server.api("/api/profiles/gemini", {"avatar_id": "qianwen" if profile == "gemini" else "none"})
        server.api("/api/profiles/qianwen", {"avatar_id": "qianwen" if profile == "qianwen" else "none"})
        expect(page.frame_locator(".studio iframe").locator(".who-now")).to_contain_text({"gemini": "使用中：哈基米", "qianwen": "使用中：千問"}[profile])
        page.wait_for_timeout(700)
        return page.frames[1].evaluate(edge)

    red, _, blue, alpha = shown("gemini")
    assert alpha > 200 and red > blue + 40
    red, _, blue, alpha = shown("qianwen")
    assert alpha > 200 and blue > red + 40


def test_the_studio_rests_while_it_is_hidden(server, open_page) -> None:
    page = open_page(server, "rig")
    frame = page.frame_locator(".studio iframe")
    expect(frame.locator("#fpsCounter")).to_be_attached()
    page.wait_for_timeout(800)
    studio = page.frames[1]
    studio.evaluate("() => { window.drawn = 0; const p = CanvasRenderingContext2D.prototype, clear = p.clearRect; p.clearRect = function (...a) { window.drawn += 1; return clear.apply(this, a); }; }")
    studio.wait_for_function("drawn > 0")
    page.goto(f"{server.url}/#memory")
    for _ in range(12):  # it takes a moment until it notices, longer on a busy computer
        studio.evaluate("() => { window.drawn = 0; }")
        page.wait_for_timeout(500)
        if studio.evaluate("drawn") == 0:
            break
    page.wait_for_timeout(500)
    assert studio.evaluate("drawn") == 0
    page.goto(f"{server.url}/#rig")
    studio.wait_for_function("drawn > 0")


@pytest.mark.parametrize("size", ["desktop", "laptop", "tablet", "phone"])
def test_every_button_of_the_studio_can_be_read_and_reached(server, open_page, size) -> None:
    page = open_page(server, "rig", size=size)
    studio = page.frame_locator(".studio iframe")
    expect(studio.locator(".who-now")).to_contain_text("使用中：千問")
    cut = "els => els.filter((e) => e.offsetParent && e.scrollWidth > e.clientWidth).map((e) => e.textContent.trim())"
    assert studio.locator("button").evaluate_all(cut) == []

    head = studio.locator("#slHeadX")
    head.evaluate("e => { e.value = 0.5; e.dispatchEvent(new Event('input')); }")
    straight = studio.get_by_role("button", name="重設姿勢")
    expect(straight).to_have_count(1)
    straight.click()
    expect(head).to_have_value("0")


def test_a_changed_rig_changes_the_pictures(server, open_page) -> None:
    page = open_page(server)
    picture = pick(page, "千問").locator("img")
    before = picture.get_attribute("src")
    server.api("/api/rigs/qianwen", {"physics": server.api("/api/rigs/qianwen")["rig"]["physics"]})
    expect(picture).not_to_have_attribute("src", before)


def test_asks_for_the_key_again_when_it_is_no_longer_valid(make_server, open_page) -> None:
    server = make_server(WATCHBOT_ACCESS_TOKEN="right-token")
    page = open_page(server, allow=("401", "Failed to load resource"))
    connections: list = []
    page.on("websocket", connections.append)
    page.route("**/api/auth/login", lambda route: route.abort())
    page.get_by_label("存取金鑰").fill("right-token")
    page.get_by_role("button", name="登入").click()
    expect(page.get_by_role("alert")).to_have_text("無法連線到 Gateway")  # not "wrong key"
    page.unroute("**/api/auth/login")
    page.get_by_role("button", name="登入").click()
    expect(page.get_by_text("尚無記憶。")).to_be_visible()

    page.context.clear_cookies()
    # the page may still be fetching its list again: refused as well, and then the entry is gone before a click arrives
    page.evaluate("[...document.querySelectorAll('.pick')].find((b) => b.textContent.includes('共用記憶'))?.click()")
    expect(page.get_by_role("heading", name="登入星語")).to_be_visible()
    page.get_by_label("存取金鑰").fill("right-token")
    with page.expect_websocket():  # it asks for a ticket first: the list can be there before the connection
        page.get_by_role("button", name="登入").click()
    expect(page.locator(".list h1")).to_have_text("記憶")
    expect(page.get_by_text("尚無記憶。")).to_be_visible()
    assert [c.is_closed() for c in connections] == [True, False]  # with two of them, everything would arrive twice


def test_a_page_that_does_not_arrive_says_so(server, open_page) -> None:
    page = open_page(server, allow=("Failed to load resource", "tools.js", "error during loading", "Unhandled error"))
    page.route("**/pages/tools.js", lambda route: route.abort())
    page.goto(f"{server.url}/#tools")
    expect(page.get_by_text("無法載入此頁面")).to_be_visible()
    page.unroute("**/pages/tools.js")
    page.get_by_role("button", name="重新整理").click()
    expect(page.get_by_text("連接外部工具")).to_be_visible()


def test_choosing_a_model_and_testing_it_at_once(server, open_page) -> None:
    page = open_page(server)
    pick(page, "記憶設定").click()
    page.get_by_label("語意比對服務").select_option("omlx")
    kinds = [("Qwen3-Embedding-4B", "embedding"), ("Qwen3-8B-4bit", "llm"), ("Whisper-large", "asr")]
    page.route("**/api/models/discover", lambda r: r.fulfill(json={"ok": True, "models": [{"id": i, "label": i, "category": c} for i, c in kinds]}))
    page.get_by_role("button", name="選擇", exact=True).click()
    box = page.get_by_role("dialog")
    expect(box.locator(".picks ul").nth(0)).to_have_text("Qwen3-Embedding-4B")
    expect(box.get_by_role("heading", name="其他類型的模型")).to_be_visible()
    box.get_by_role("button", name="Qwen3-Embedding-4B").click()
    expect(page.get_by_label("模型名稱")).to_have_value("Qwen3-Embedding-4B")

    # half a name stays while something else is saved, here or on another device
    page.get_by_label("模型名稱").fill("half-typed")
    server.api("/api/config", {"telemetry_proactive_enabled": False})
    page.wait_for_timeout(300)
    expect(page.get_by_label("模型名稱")).to_have_value("half-typed")

    # typing a name and pressing the test button at once must test the new name, not the old one
    order: list[str] = []
    page.route("**/api/config", lambda r: (page.wait_for_timeout(300), order.append("saved"), r.continue_()))
    page.route("**/api/memories/test-embedding", lambda r: (order.append("tested"), r.fulfill(json={"ok": True, "provider": "omlx", "model": "x", "dims": 8, "latency_ms": 1})))
    page.get_by_label("模型名稱").fill("another-model")
    page.get_by_role("button", name="測試", exact=True).click()
    expect(page.get_by_text("正常：x，8 維")).to_be_visible()
    assert order == ["saved", "tested"]


def test_why_the_index_could_not_be_rebuilt(server, open_page) -> None:
    """The same words as for the button beside it, and how many. They have to be indexed again after that."""
    for n in range(3):
        server.api("/api/memories", {"content": f"第 {n} 件完全不同的事", "scope": "shared"})
    server.api("/api/config", {"memory_embedding_provider": "openai_compat", "memory_embedding_base_url": "http://127.0.0.1:9/v1", "memory_embedding_model": "old"})
    page = open_page(server)
    pick(page, "記憶設定").click()
    note = page.locator("p.note")
    page.get_by_label("模型名稱").fill("embedder")
    page.get_by_role("button", name="測試", exact=True).click()
    expect(note).to_contain_text("操作失敗：無法連線到此服務", timeout=15000)
    why = note.inner_text().removeprefix("操作失敗：")
    rebuild = page.get_by_role("button", name="重建搜尋索引")
    rebuild.click()
    expect(note).to_have_text(f"3 筆無法建立索引：{why}", timeout=15000)
    expect(note).to_have_class("note bad")
    expect(rebuild).to_have_class("btn fill")

    answer = {"ok": True, "embedded_now": 2, "failed": 1, "error": "此服務回應逾時"}
    page.route("**/api/memories/reindex", lambda r: r.fulfill(json=answer))
    rebuild.click()
    expect(note).to_have_text("已新增 2 筆，1 筆無法建立索引：此服務回應逾時")
    expect(note).to_have_class("note bad")
    expect(rebuild).to_have_class("btn fill")
    answer.update(embedded_now=1, failed=0, error="")
    rebuild.click()
    expect(note).to_have_text("已重建索引，新增 1 筆")
    expect(note).to_have_class("note good")
    expect(rebuild).to_have_class("btn soft")


def test_a_model_of_its_own_can_tidy_the_memories(server, open_page) -> None:
    page = open_page(server)
    pick(page, "記憶設定").click()
    box = page.get_by_label("整理用模型")
    expect(box).to_have_value("auto")
    box.select_option("gemini")
    expect(page.locator(".toasts p").first).to_be_visible()
    assert server.api("/api/config")["memory_extract_model_profile_id"] == "gemini"
    page.reload()
    pick(page, "記憶設定").click()
    expect(box).to_have_value("gemini")


def test_a_damaged_file_is_said_on_the_page_until_it_is_closed(server, open_page) -> None:
    server.stop()
    for part in ("-wal", "-shm"):
        (server.data / f"memory.db{part}").unlink(missing_ok=True)
    (server.data / "memory.db").write_bytes(b"NOT-A-DATABASE\x00\xff" * 80)
    server.start()
    page = open_page(server, "chat")
    warning = page.get_by_role("alert").filter(has_text="檔案已損毀")
    expect(warning).to_contain_text("memory.db.corrupt-")  # where the old file is
    page.goto(f"{server.url}/#settings")
    expect(warning).to_be_visible()
    warning.get_by_role("button", name="關閉").click()
    expect(warning).to_have_count(0)


def test_new_path_redirects_to_root_preserving_hash_and_theme_color(server, open_page) -> None:
    page = open_page(server, "chat")
    page.goto(f"{server.url}/new#settings/model/qwen")
    expect(page.locator(".head h2")).to_have_text("Qwen")
    assert page.url == f"{server.url}/#settings/model/qwen"
    assert page.locator('meta[name="theme-color"]').get_attribute("content") == "#121116"
    # Switch to light mode and verify status bar theme-color updates (and stays right before first paint on reload)
    page.goto(f"{server.url}/#settings/look")
    page.get_by_role("radio", name="淺色").click()
    expect(page.locator('meta[name="theme-color"]')).to_have_attribute("content", "#d9d8e1")
    page.reload()
    expect(page.locator('meta[name="theme-color"]')).to_have_attribute("content", "#d9d8e1")
    # Stage mode forces dark status bar even when user prefers light theme
    page.goto(f"{server.url}/#chat")
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator('meta[name="theme-color"]')).to_have_attribute("content", "#121116")


# ---------------- C-21: the studio looks like the rest ----------------
COLOURS = "() => { const c = getComputedStyle(document.documentElement); return ['--h', '--main', '--fill'].map((v) => c.getPropertyValue(v)); }"


def test_the_studio_wears_the_colours_of_the_console(server, open_page) -> None:
    page = open_page(server, "rig", theme="light")
    studio = page.frame_locator(".studio iframe")
    expect(studio.locator(".who-now b")).to_have_text("千問")
    expect(studio.locator(".layer").first).to_be_attached()
    frame = page.frames[1]
    frame.wait_for_function(f"(want) => JSON.stringify(({COLOURS})()) === want", arg=json.dumps(page.evaluate(COLOURS), separators=(",", ":")))
    before = frame.evaluate(COLOURS)
    server.api("/api/profiles/gemini/activate", {})
    frame.wait_for_function(f"(was) => ({COLOURS})()[0] !== was", arg=before[0])
    page.goto(f"{server.url}/#settings/look")
    page.get_by_role("radio", name="深色").click()
    page.goto(f"{server.url}/#rig")
    frame.wait_for_function("document.documentElement.dataset.theme === 'dark'")
    assert frame.evaluate(COLOURS) == page.evaluate(COLOURS)


def test_the_studio_is_written_like_the_rest(server, open_page) -> None:
    static = Path(__file__).resolve().parents[2] / "static"
    picture = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    assert picture.findall((static / "rig.html").read_text(encoding="utf-8")) == []
    marks = [line for line in (static / "rig.js").read_text(encoding="utf-8").splitlines() if picture.search(line) ]
    assert marks == []


@pytest.mark.parametrize("size", SIZES)
def test_the_studio_can_be_used_in_every_size(server, open_page, size) -> None:
    server.api("/api/rigs/qianwen", {"name": "<svg onload=no()>"})
    server.api("/api/profiles/gemini", {"name": "<img src=x>", "avatar_id": "qianwen"})
    page = open_page(server, "rig", size)
    studio = page.frame_locator(".studio iframe")
    expect(studio.locator(".layer").first).to_be_attached()
    frame = page.frames[1]
    assert frame.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    covered = """() => [...document.querySelectorAll('.studio-bar button')].filter((e) => {
        const r = e.getBoundingClientRect();
        if (!r.width) return false;
        const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return !(e === hit || e.contains(hit));
    }).map((e) => e.innerText)"""
    assert frame.evaluate(covered) == []
    studio.locator(".who-now").click()
    expect(studio.locator(".who-rows button")).to_have_text(["<svg onload=no()>使用中：千問、<img src=x>"])
    assert frame.evaluate("(() => { const r = document.querySelector('.who-list').getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; })()")
    studio.locator(".who-rows button").click()
    expect(studio.locator(".who-list")).to_have_count(0)
    expect(studio.locator(".who-now b")).to_have_text("<svg onload=no()>")
    expect(studio.locator(".who-now b")).to_have_text("<svg onload=no()>")
    expect(studio.locator("#btnDeleteRig")).to_be_hidden()  # it comes with the program
    expect(studio.get_by_text("無法刪除內建立繪")).to_be_visible()

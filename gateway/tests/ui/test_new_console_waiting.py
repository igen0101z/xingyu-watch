"""What happens in the console while the Gateway has not answered yet, or does not answer (C-56)."""
from __future__ import annotations

import re

import pytest

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect
LOST = ("Failed to load resource",)
SMALL = {"width": 320, "height": 568}


@pytest.fixture
def server(make_server, ai):
    s = make_server(OMLX_BASE_URL=ai.url)
    s.api("/api/config", {"memory_embedding_provider": "none", "memory_auto_extract": False})
    return s


def said(page, text: str) -> None:
    field = page.get_by_role("textbox", name="輸入訊息")
    field.fill(text)
    field.press("Enter")
    expect(page.locator(".line:not(.is-mine) > .sub")).to_have_count(1)


def with_readings(page) -> None:
    """As if a watch had told how she is. Only after the portrait is there, or the greeting of the Gateway takes it back."""
    page.locator(".portrait.is-shown").wait_for()
    page.evaluate("async () => { const { store } = await import('/static/console/store.js'); Object.assign(store, { watchOn: true, telemetry: { heart_rate: 88, steps: 12345, battery: 80 } }); }")
    page.locator(".is-heart, .rail-watch dd").first.wait_for(state="attached")


# ---------------- the conversation ----------------
@pytest.mark.parametrize("command", ["/new", "/reset", " /CLEAR "])
def test_a_command_that_clears_the_conversation_asks_first(server, ai, open_page, command) -> None:
    page = open_page(server, "chat")
    said(page, "這句要留著")
    field = page.get_by_role("textbox", name="輸入訊息")
    for answer, left, text in (("取消", 2, command), ("清空", 0, "")):
        field.fill(command)
        field.press("Enter")
        page.get_by_role("dialog").get_by_role("button", name=answer, exact=True).click()
        expect(page.locator(".bubble")).to_have_count(left)
        expect(field).to_have_value(text)
    assert server.api("/api/history?profile_id=qianwen")["messages"] == []


def test_a_command_is_taken_from_the_text_of_its_own_character(server, open_page) -> None:
    """Somebody changes the character while the page is still asking."""
    page = open_page(server, "chat")
    field, name = page.get_by_role("textbox", name="輸入訊息"), page.locator("main h2")

    def change(who: str, to: str) -> None:
        server.api(f"/api/profiles/{who}/activate", {})
        expect(name).to_have_text(to)

    change("gemini", "哈基米")
    field.fill("/clear")
    change("qianwen", "千問")
    field.fill("/clear")
    field.press("Enter")
    expect(page.get_by_role("dialog")).to_be_visible()
    change("gemini", "哈基米")
    page.get_by_role("dialog").get_by_role("button", name="清空", exact=True).click()
    page.wait_for_timeout(300)
    expect(field).to_have_value("/clear")
    change("qianwen", "千問")
    expect(field).to_have_value("")


def test_a_command_takes_only_itself_from_the_field(server, open_page) -> None:
    page = open_page(server, "chat")
    waiting: list = []
    page.route("**/api/history/clear*", waiting.append)
    field = page.get_by_role("textbox", name="輸入訊息")
    field.fill("/clear")
    field.press("Enter")
    page.get_by_role("dialog").get_by_role("button", name="清空", exact=True).click()
    field.fill("早安")  # before the Gateway has answered
    waiting[0].continue_()
    expect(page.locator(".toasts p")).to_have_text("已清空對話")
    page.wait_for_timeout(200)
    expect(field).to_have_value("早安")


def test_pressing_send_twice_does_not_begin_a_recording(server, ai, open_page) -> None:
    page = open_page(server, "chat")
    page.get_by_role("textbox", name="輸入訊息").fill("你好")
    page.get_by_role("button", name="送出").dblclick()
    mic = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    page.wait_for_timeout(700)
    expect(mic).to_have_attribute("aria-pressed", "false")
    expect(page.locator(".bubble")).to_have_text(["你好", ai.answer])
    mic.click()  # a little later it is the microphone again
    expect(mic).to_have_attribute("aria-pressed", "true")
    mic.click()


def test_the_microphone_can_be_used_right_after_sending_with_enter(server, ai, open_page) -> None:
    page = open_page(server, "chat")
    page.get_by_role("textbox", name="輸入訊息").fill("你好")
    page.get_by_role("textbox", name="輸入訊息").press("Enter")
    page.locator(".mic").click()  # at once
    expect(page.locator(".mic.is-on")).to_be_visible()


# ---------------- memories ----------------
def test_the_memories_of_another_one_do_not_stay_when_hers_cannot_be_loaded(server, open_page) -> None:
    server.api("/api/memories", {"content": "只有千問知道", "scope": "qianwen"})
    server.api("/api/memories", {"content": "只有哈基米知道", "scope": "gemini"})
    page = open_page(server, "memory", allow=LOST)
    page.locator(".list .pick", has_text="千問").click()
    expect(page.locator(".memories li")).to_have_text([re.compile("只有千問知道")])
    page.route("**/api/memories?*gemini*", lambda r: r.abort())
    page.locator(".list .pick", has_text="哈基米").click()
    expect(page.get_by_role("heading", name="哈基米")).to_be_visible()
    expect(page.locator(".memories li")).to_have_count(0)
    expect(page.locator(".blank")).to_contain_text("無法連線到 Gateway")
    expect(page.get_by_text("尚無記憶。")).to_have_count(0)  # nobody knows
    page.unroute("**/api/memories?*gemini*")
    page.locator(".list .pick", has_text="千問").click()
    page.locator(".list .pick", has_text="哈基米").click()
    expect(page.locator(".memories li")).to_have_text([re.compile("只有哈基米知道")])


def test_what_is_on_the_screen_stays_when_the_same_list_cannot_be_loaded_again(server, open_page) -> None:
    server.api("/api/memories", {"content": "已經在畫面上", "scope": "shared"})
    page = open_page(server, "memory", allow=LOST)
    expect(page.locator(".memories li")).to_have_count(1)
    page.route("**/api/memories*", lambda r: r.abort())
    page.goto(f"{server.url}/#tools")
    expect(page.locator(".memories")).to_have_count(0)
    page.goto(f"{server.url}/#memory")
    page.wait_for_timeout(300)
    expect(page.locator(".memories li")).to_have_count(1)


def test_a_memory_is_added_once(server, open_page) -> None:
    page = open_page(server, "memory")
    waiting: list = []
    page.route("**/api/memories", lambda r: waiting.append(r) if r.request.method == "POST" else r.continue_())
    page.get_by_role("button", name="新增記憶").click()
    box = page.get_by_role("dialog")
    text = box.get_by_role("textbox")
    text.fill("喜歡喝拿鐵")
    text.press("Control+Enter")
    text.press("Control+Enter")
    expect(text).not_to_be_editable()  # what is typed now would be lost
    expect(box.get_by_role("button", name="新增", exact=True)).to_be_disabled()
    page.wait_for_timeout(300)
    assert len(waiting) == 1
    page.keyboard.press("Escape")  # another one is begun before the answer is here
    page.get_by_role("button", name="新增記憶").click()
    text.fill("第二筆")
    waiting[0].continue_()
    expect(page.locator(".memories li")).to_have_count(1)
    expect(text).to_have_value("第二筆")
    assert [m["content"] for m in server.api("/api/memories")["memories"]] == ["喜歡喝拿鐵"]


# ---------------- settings ----------------
def test_an_address_typed_while_the_one_before_is_saved_stays(server, open_page) -> None:
    page = open_page(server, "settings/network")
    waiting: list = []
    page.route("**/api/config", lambda r: waiting.append(r) if r.request.method == "POST" else r.continue_())
    field = page.get_by_label(re.compile("^外網網址"))
    field.fill("wss://one.example.com")
    page.get_by_role("button", name="儲存", exact=True).click()
    page.wait_for_timeout(200)
    field.fill("wss://two.example.com")
    waiting[0].continue_()
    expect(page.get_by_text("已儲存").first).to_be_visible()
    expect(field).to_have_value("wss://two.example.com")
    expect(page.get_by_role("button", name="儲存", exact=True)).to_be_enabled()


def test_the_address_from_before_typed_again_while_another_one_is_saved_stays(server, open_page) -> None:
    server.api("/api/config", {"watchbot_public_url": "wss://before.example.com"})
    page = open_page(server, "settings/network")
    waiting = []
    page.route("**/api/config", lambda r: waiting.append(r) if r.request.method == "POST" else r.continue_())
    field = page.get_by_label(re.compile("^外網網址"))
    saved = field.input_value()
    save = page.get_by_role("button", name="儲存", exact=True)
    field.fill("wss://other.example.com")
    save.click()
    page.wait_for_timeout(200)
    field.fill(saved)
    waiting.pop().continue_()
    expect(page.get_by_text("已儲存").first).to_be_visible()
    page.wait_for_timeout(300)
    expect(field).to_have_value(saved)
    save.click()  # it is what the user wants now, and not yet saved
    page.wait_for_timeout(200)
    waiting.pop().continue_()
    expect(save).to_be_disabled()
    assert "before.example.com" in server.api("/api/config")["watchbot_public_url"]


@pytest.mark.parametrize("label, field, typed", [("服務網址", "memory_embedding_base_url", ("http://127.0.0.1:19991/v1", "http://127.0.0.1:19992/v1")), ("模型名稱", "memory_embedding_model", ("one", "two"))])
def test_the_same_for_the_memory_settings(server, open_page, label: str, field: str, typed: tuple[str, str]) -> None:
    before, other = typed
    server.api("/api/config", {"memory_embedding_provider": "openai_compat", field: before})
    page = open_page(server, "memory")
    page.locator(".pick").filter(has_text="記憶設定").click()
    waiting = []
    page.route("**/api/config", lambda r: waiting.append(r) if r.request.method == "POST" else r.continue_())
    box = page.get_by_label(label)
    box.fill(other)
    box.blur()
    page.wait_for_timeout(200)
    box.fill(before)
    waiting.pop().continue_()
    page.wait_for_timeout(400)
    expect(box).to_have_value(before)
    box.blur()  # it is saved when the field is left
    page.wait_for_timeout(200)
    waiting.pop().continue_()
    page.wait_for_timeout(300)
    expect(box).to_have_value(before)
    assert server.api("/api/config")[field] == before


@pytest.mark.parametrize("away", ["", "#settings/network", "#memory"])
def test_a_key_that_could_not_be_saved_does_not_go_along_to_another_address(server, open_page, away: str) -> None:
    """For searching by meaning, where a field is saved as soon as it is left (C-69)."""
    first, second = "http://127.0.0.1:19991/v1", "http://127.0.0.1:19992/v1"
    server.api("/api/config", {"memory_embedding_provider": "openai_compat", "memory_embedding_model": "m"})
    page = open_page(server, "memory", allow=LOST)
    page.locator(".pick").filter(has_text="記憶設定").click()
    sent: list[dict] = []
    page.route("**/api/config", lambda r: (sent.append(r.request.post_data_json), r.abort()) if r.request.method == "POST" else r.continue_())
    address, key = page.get_by_label("服務網址"), page.get_by_label("API Key")
    address.fill(first)
    key.fill("for the first")
    key.blur()
    page.wait_for_timeout(300)
    assert sent[-1] == {"memory_embedding_base_url": first, "memory_embedding_api_key": "for the first"}
    page.unroute("**/api/config")
    if away:  # another page is open while the address is changed in another window
        address.fill("")
        page.wait_for_timeout(300)
        address.fill(first)
        address.blur()
        page.wait_for_timeout(300)
        page.route("**/api/config", lambda r: r.abort() if r.request.method == "POST" else r.continue_())
        key.fill("typed later")
        key.blur()
        page.wait_for_timeout(300)
        page.unroute("**/api/config")
        if away == "#memory":  # the same page, and something else on it
            page.locator(".pick").first.click()
        else:
            page.goto(f"{server.url}/{away}")
        expect(key).to_be_hidden()
        server.api("/api/config", {"memory_embedding_base_url": second})
        page.wait_for_timeout(300)
        page.goto(f"{server.url}/#memory")
        page.locator(".pick").filter(has_text="記憶設定").click()
        expect(address).to_have_value(second)
        expect(key).to_have_value("")
        key.focus()
        key.blur()
    else:
        address.fill(second)
        address.blur()
    page.wait_for_timeout(400)
    now = server.api("/api/config")
    assert now["memory_embedding_base_url"] == second and not now["memory_embedding_api_key_set"]
    expect(key).to_have_value("")
    if not away:
        expect(key).to_have_attribute("placeholder", re.compile("^網址已變更，請重新輸入"))
    key.fill("for the second")
    key.blur()
    page.wait_for_timeout(400)
    assert server.api("/api/config")["memory_embedding_api_key_set"]


def test_pairing_goes_on_when_it_could_not_be_cancelled(server, open_page) -> None:
    page = open_page(server, "settings/network", allow=LOST)
    page.get_by_role("button", name="連接手錶").click()
    timer = page.get_by_role("timer")
    expect(timer).to_be_visible()
    page.route("**/api/watches/pairing", lambda r: r.abort())
    page.locator(".pair-box").get_by_role("button", name="取消").click()
    expect(page.locator(".toasts")).to_contain_text("無法連線到 Gateway")
    expect(timer).to_be_visible()
    page.unroute("**/api/watches/pairing")
    page.locator(".pair-box").get_by_role("button", name="取消").click()
    expect(timer).to_have_count(0)
    assert server.api("/api/watches")["pairing"]["active"] is False


def test_the_time_for_pairing_goes_on_while_another_page_is_open(server, open_page) -> None:
    page = open_page(server, "settings/network", first=lambda p: p.clock.install())
    page.get_by_role("button", name="連接手錶").click()
    timer = page.get_by_role("timer")
    expect(timer).to_contain_text(re.compile("[45]:"))
    page.goto(f"{server.url}/#settings/language")
    expect(timer).to_have_count(0)
    page.clock.fast_forward(100_000)
    page.route("**/api/watches", lambda route: route.fulfill(json={"rev": 0}))  # only the page is 100 seconds further: the Gateway would say 5:00
    page.goto(f"{server.url}/#settings/network")
    expect(timer).to_contain_text(re.compile(r"\b3:"))


# ---------------- leaving ----------------
@pytest.mark.parametrize("where", ["chat", "settings/network"])
def test_leaving_with_something_unsaved_asks_first(server, open_page, where) -> None:
    page = open_page(server, where)
    asked: list[str] = []
    page.on("dialog", lambda d: (asked.append(d.type), d.accept()))
    page.reload()
    assert asked == []
    page.get_by_label("輸入訊息" if where == "chat" else re.compile("^外網網址")).press_sequentially("wss://x")
    page.reload()
    assert asked == ["beforeunload"]


# ---------------- small screens ----------------
def test_nothing_of_the_head_is_cut_off_on_a_small_phone(server, open_page) -> None:
    server.api("/api/profiles/qianwen", {"name": "五個字名字"})
    page = open_page(server, "chat", "phone")
    page.set_viewport_size(SMALL)
    with_readings(page)
    page.wait_for_timeout(200)
    head = page.locator(".art").bounding_box()
    for button in page.locator(".who-buttons > *").all():
        box = button.bounding_box()
        assert box["y"] + box["height"] <= head["y"] + head["height"] - 8, box
    assert page.locator(".feed").bounding_box()["height"] > 90


@pytest.mark.parametrize("size", [(844, 390), (1024, 500)])
def test_the_menu_can_be_used_on_a_low_screen(server, open_page, size) -> None:
    page = open_page(server, "chat")
    page.set_viewport_size({"width": size[0], "height": size[1]})
    with_readings(page)
    page.wait_for_timeout(200)
    assert min(b["height"] for b in page.locator(".rail-item").evaluate_all("(all) => all.map((e) => ({ height: e.getBoundingClientRect().height }))")) >= 40
    last = page.locator(".rail-item").last
    last.scroll_into_view_if_needed()
    box = last.bounding_box()
    assert box["y"] >= 0 and box["y"] + box["height"] <= size[1]

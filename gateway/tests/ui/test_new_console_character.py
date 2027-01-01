"""Browser tests for the character page: settings, persona, the five stages, name and looks, adding and deleting."""
from __future__ import annotations

import re

import pytest

from .conftest import SIZES

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect
LONG = "這是一個名字很長很長的角色到二十個字為止"


def requests_of(page) -> list[tuple[str, str, object]]:
    """What the page changed. Connecting changes nothing, and it may still be on its way when a test begins to listen."""
    sent: list[tuple[str, str, object]] = []
    page.on("request", lambda r: r.method != "GET" and "/api/" in r.url and not r.url.endswith("/auth/ticket") and sent.append((r.method, r.url.split("/api/")[1], r.post_data_json if r.post_data else None)))
    return sent


def character(server, pid: str) -> dict:
    return next(p for p in server.api("/api/profiles")["profiles"] if p["id"] == pid)


def group(page, title: str):
    return page.locator(".group").filter(has=page.get_by_role("heading", name=title, exact=True))


def toast(page, text: str) -> None:
    expect(page.locator(".toasts")).to_contain_text(text)


def answer(page, yes: str, *, says: str = "") -> None:
    box = page.get_by_role("dialog")
    if says:
        expect(box).to_contain_text(says)
    box.get_by_role("button", name=yes, exact=True).click()


def test_choices_are_saved_at_once_and_send_only_what_changed(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "other", "name": "另一個模型", "llm_provider": "openai_compat"})
    server.api("/api/voice-profiles", {"id": "soft", "name": "輕聲"})
    page = open_page(server, "character")
    expect(page.locator(".main h2")).to_contain_text("千問使用中")
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("使用中")

    page.locator(".side .pick").filter(has_text="哈基米").click()
    expect(page.locator(".main h2")).to_contain_text("哈基米")
    expect(page.locator(".main h2 .tag")).to_have_count(0)
    page.reload()  # the address remembers who it was
    expect(page.locator(".main h2")).to_contain_text("哈基米")

    sent = requests_of(page)
    uses = group(page, "使用設定")
    uses.get_by_label("語言").select_option("ja")
    expect(uses.get_by_label("語言")).to_have_value("ja")
    uses.get_by_label("對話模型").select_option("other")
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("另一個模型")
    uses.get_by_label("聲線").select_option("soft")
    expect(uses.get_by_role("link", name="試聽與編輯")).to_have_attribute("href", "#settings/voices/soft")
    expect(uses.get_by_role("link", name="模型設定")).to_have_attribute("href", "#settings/model/other")
    uses.get_by_role("switch", name="使用工具").click()
    expect(uses).to_contain_text("已停用")
    page.get_by_label("摸頭震動").select_option("cat")
    toast(page, "已儲存")
    page.wait_for_timeout(200)
    path = "profiles/gemini"
    assert sent == [
        ("POST", path, {"language_mode": "ja"}), ("POST", path, {"model_profile_id": "other"}), ("POST", path, {"voice_profile_id": "soft"}),
        ("POST", path, {"mcp_enabled": False}), ("POST", path, {"purr_style": "cat"}),
    ]
    now = character(server, "gemini")
    assert (now["language_mode"], now["model_profile_id"], now["voice_profile_id"], now["mcp_enabled"], now["purr_style"], now["engine"]) == ("ja", "other", "soft", False, "cat", "openai_compat")

    # 開始聊天: she becomes the one in use, and the conversation opens
    page.get_by_role("button", name="開始聊天").click()
    expect(page.get_by_role("textbox", name="輸入訊息")).to_have_attribute("placeholder", "輸入訊息")
    assert page.url.endswith("#chat")
    assert server.api("/api/profiles")["active_id"] == "gemini"


def test_a_choice_that_cannot_be_saved_goes_back(server, open_page) -> None:
    server.api("/api/voice-profiles", {"id": "soft", "name": "輕聲"})
    page = open_page(server, "character/qianwen", allow=("Failed to load resource",))
    page.route("**/api/profiles/qianwen", lambda r: r.fulfill(status=500, json={"detail": "磁碟滿了"}))
    voice = page.get_by_label("聲線", exact=True)
    voice.select_option("soft")
    toast(page, "操作失敗：磁碟滿了")
    expect(voice).to_have_value("qianwen")
    page.get_by_role("switch", name="使用工具").click()
    expect(page.get_by_role("switch", name="使用工具")).to_have_attribute("aria-checked", "true")
    page.get_by_label("名稱", exact=True).fill("沒存到的名字")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar").get_by_role("button", name="儲存")).to_be_enabled()
    expect(page.get_by_label("名稱", exact=True)).to_have_value("沒存到的名字")
    page.unroute("**/api/profiles/qianwen")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    assert character(server, "qianwen")["name"] == "沒存到的名字"


def test_typed_text_waits_for_save_and_survives_everything_else(server, open_page) -> None:
    before = character(server, "qianwen")
    page = open_page(server, "character/qianwen")
    sent = requests_of(page)
    persona, name = page.get_by_label("人設", exact=True), page.get_by_label("名稱", exact=True)
    persona.fill("你是千問，今天改了一點。")
    expect(page.locator(".side .pick[aria-current] .dot")).to_be_visible()

    # Another character, another page, and a change from another window
    page.goto(f"{server.url}/#character/gemini")
    expect(page.locator(".savebar")).to_be_hidden()
    expect(persona).not_to_have_value("你是千問，今天改了一點。")
    page.goto(f"{server.url}/#memory")
    page.goto(f"{server.url}/#character/qianwen")
    expect(persona).to_have_value("你是千問，今天改了一點。")
    server.api("/api/profiles/qianwen", {"called": {"zh": "小千"}, "system_prompt": "別的視窗存的人設"})
    expect(page.get_by_label(re.compile("^中文稱呼"))).to_have_value("小千")
    expect(persona).to_have_value("你是千問，今天改了一點。")
    server.api("/api/profiles/gemini/activate", {})
    expect(page.locator(".side .pick").filter(has_text="哈基米")).to_contain_text("使用中")
    expect(page.locator(".main h2")).to_contain_text("千問")
    page.get_by_role("switch", name="使用工具").click()  # saved at once, and without what is only typed
    toast(page, "已儲存")
    assert character(server, "qianwen")["system_prompt"] == "別的視窗存的人設"

    # 放棄修改 goes back to what is saved
    page.locator(".savebar").get_by_role("button", name="捨棄變更").click()
    expect(persona).to_have_value("別的視窗存的人設")

    # An empty name is refused; the rest is saved in one go, and nothing that was not touched is sent
    sent.clear()
    name.fill("  ")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    toast(page, "請輸入名稱")
    assert sent == []
    name.fill(" 小千 ")
    page.get_by_label("代表色").fill("#a1b2c3")
    persona.fill("新的人設\n")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", "profiles/qianwen", {"name": "小千", "theme_color": "#a1b2c3", "system_prompt": "新的人設"})]
    now = character(server, "qianwen")
    assert (now["name"], now["badge"], now["theme_color"], now["system_prompt"], now["called"]) == ("小千", before["badge"], "#a1b2c3", "新的人設", {"zh": "小千"})  # the others were for 千問
    assert {k: now[k] for k in ("bond", "speaking", "voice_profile_id")} == {k: before[k] for k in ("bond", "speaking", "voice_profile_id")}
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("小千")


@pytest.mark.parametrize("kind", ["character", "voice"])
def test_a_slow_save_is_finished_while_another_entry_is_open(server, open_page, kind) -> None:
    where, label = ("character", "名稱") if kind == "character" else ("settings/voices", "名稱")
    if kind == "voice":
        server.api("/api/voice-profiles", {"id": "soft", "name": "輕聲"})
    other = "gemini" if kind == "character" else "soft"
    page = open_page(server, f"{where}/qianwen")
    waiting: list = []
    page.route("**/api/profiles/qianwen" if kind == "character" else "**/api/voice-profiles/qianwen", lambda r: waiting.append(r))
    box, mine = page.get_by_label(label, exact=True), page.locator(".side .pick").first
    box.fill("慢慢存")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    page.goto(f"{server.url}/#{where}/{other}")
    expect(box).not_to_have_value("慢慢存")
    box.fill("這邊也打到一半")
    expect(mine.locator(".dot")).to_be_visible()
    waiting[0].continue_()
    expect(mine).to_contain_text("慢慢存")
    expect(mine.locator(".dot")).to_have_count(0)
    expect(box).to_have_value("這邊也打到一半")


def test_going_back_to_the_original_persona_asks_first(server, open_page) -> None:
    original = character(server, "qianwen")["system_prompt"]
    server.api("/api/profiles/qianwen", {"system_prompt": "改過的"})
    page = open_page(server, "character/qianwen")
    persona, sent = page.get_by_label("人設", exact=True), requests_of(page)
    persona.fill("還沒存的")
    group(page, "人設").get_by_role("button", name="還原預設值", exact=True).click()
    answer(page, "取消", says="並清空對話內容")
    assert sent == []
    expect(persona).to_have_value("還沒存的")
    group(page, "人設").get_by_role("button", name="還原預設值", exact=True).click()
    answer(page, "還原預設值")
    expect(persona).to_have_value(original)
    expect(page.locator(".savebar")).to_be_hidden()
    assert [s[:2] for s in sent] == [("POST", "profiles/qianwen/reset-prompt")]

    # A character without words of her own gets the ones for everybody
    server.api("/api/profiles", {"id": "moon", "name": "小月"})
    page.goto(f"{server.url}/#character/moon")
    persona.fill("自己寫的")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    page.get_by_role("button", name="套用通用人設", exact=True).click()
    answer(page, "套用通用人設", says="確定要套用通用人設嗎？")
    expect(persona).to_have_value(re.compile("隨身夥伴"))
    expect(persona).not_to_have_value(re.compile("自己寫的"))


def test_how_she_speaks_is_out_of_the_way_until_it_is_needed(server, open_page) -> None:
    server.api("/api/profiles", {"id": "moon", "name": "小月"})
    page = open_page(server, "character/moon")
    fold, language = page.get_by_role("button", name=re.compile("說話方式")), page.locator("select").and_(page.get_by_label(re.compile("^語言")))
    expect(fold).to_contain_text("中文說話方式")
    expect(fold).to_contain_text("依照人設")
    expect(page.get_by_label("中文說話方式")).to_have_count(0)
    fold.click()
    expect(page.get_by_role("textbox", name="中文說話方式")).to_have_value("")
    language.select_option("ja")
    box = page.get_by_role("textbox", name="日語說話方式")
    box.fill("自稱「ボク」\n[happy] やあ！||嗨！")
    language.select_option("en")
    page.get_by_role("textbox", name="英語說話方式").fill("Calls you captain")
    page.get_by_label("人設", exact=True).fill("愛賞月的兔子")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    expect(fold).to_contain_text("自訂")
    now = character(server, "moon")
    assert (now["system_prompt"], now["speaking"]) == ("愛賞月的兔子", {"ja": "自稱「ボク」\n[happy] やあ！||嗨！", "en": "Calls you captain"})
    assert (now["ja_persona"], now["ja_example"]) == ("自稱「ボク」", "[happy] やあ！||嗨！")  # for the original console

    # 套用通用人設 takes them along
    language.select_option("ja")
    page.get_by_role("button", name="套用通用人設", exact=True).click()
    answer(page, "套用通用人設", says="目前的人設與說話方式")
    expect(box).to_have_value("")
    expect(fold).to_contain_text("依照人設")
    assert character(server, "moon")["speaking"] == {}


def test_the_five_stages_are_sent_as_one_piece(server, open_page) -> None:
    server.api("/api/profiles", {"id": "moon", "name": "小月"})
    common = character(server, "moon")["default_bond"]
    page = open_page(server, "character/moon")
    bond, sent = group(page, "好感度"), requests_of(page)
    expect(bond).to_contain_text("通用設定")
    bond.get_by_role("button", name="各階段稱號與語氣").click()
    expect(bond.locator(".tier")).to_have_count(5)
    expect(bond.locator(".tier.is-now")).to_contain_text("第 2 階段（20～39 分）")
    expect(bond.get_by_role("button", name="使用通用設定")).to_have_count(0)  # she already does

    bond.get_by_label("第 3 階段的稱號").fill("月下的朋友")
    bond.get_by_label("起始分數").fill("250")
    expect(bond.locator(".fold .dot")).to_be_visible()
    warn = page.evaluate("getComputedStyle(document.body).getPropertyValue('--warn').trim()")
    colors = page.evaluate("(c) => { const e = document.createElement('i'); e.style.color = c; document.body.append(e); const rgb = getComputedStyle(e).color; e.remove(); return [rgb, ...[...document.querySelectorAll('.side .pick .dot, .fold .dot')].map((d) => getComputedStyle(d).backgroundColor)]; }", warn)
    assert len(colors) == 3 and len(set(colors)) == 1  # the conversation page has a dot of its own, with other colors
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    expect(bond.get_by_label("起始分數")).to_have_value("100")
    whole = {"initial_score": 100, "tiers": {**common["tiers"], "3": {"title": "月下的朋友", "guidance": common["tiers"]["3"]["guidance"]}}}
    assert sent == [("POST", "profiles/moon", {"bond": whole})]
    assert character(server, "moon")["bond"] == whole
    expect(bond).to_contain_text("自訂")

    # An empty box takes the common words, and the page shows them
    bond.get_by_label("第 1 階段的稱號").fill("")
    bond.get_by_label("起始分數").fill("")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(bond.get_by_label("第 1 階段的稱號")).to_have_value(common["tiers"]["1"]["title"])
    expect(bond.get_by_label("起始分數")).to_have_value("100")
    expect(page.locator(".savebar")).to_be_hidden()

    # 改用通用的 is saved at once, and leaves other typed text alone
    page.get_by_label("人設", exact=True).fill("打到一半")
    bond.get_by_label("第 5 階段的稱號").fill("不要了")
    bond.get_by_role("button", name="使用通用設定").click()
    answer(page, "取消", says="此操作會取代目前的稱號與語氣")
    expect(bond.get_by_label("第 5 階段的稱號")).to_have_value("不要了")
    bond.get_by_role("button", name="使用通用設定").click()
    answer(page, "使用通用設定")
    expect(bond.get_by_label("第 5 階段的稱號")).to_have_value(common["tiers"]["5"]["title"])
    expect(page.get_by_label("人設", exact=True)).to_have_value("打到一半")
    assert character(server, "moon")["bond"] is None

    # A question goes away with the page it was about: a late yes must not reach another character
    page.goto(f"{server.url}/#character/qianwen")
    page.goto(f"{server.url}/#character/moon")
    page.get_by_role("button", name="套用通用人設", exact=True).click()
    expect(page.get_by_role("dialog")).to_be_visible()
    sent.clear()
    page.go_back()
    expect(page.locator(".main h2")).to_contain_text("千問")
    expect(page.get_by_role("dialog")).to_have_count(0)
    assert sent == []

    # 千問 has five stages of her own to go back to
    own = character(server, "qianwen")["character_default_bond"]
    server.api("/api/profiles/qianwen", {"bond": whole})
    page.goto(f"{server.url}/#character/qianwen")
    bond.get_by_role("button", name="各階段稱號與語氣").click()
    bond.get_by_role("button", name="還原預設值").click()
    answer(page, "還原預設值")
    expect(bond.get_by_label("第 3 階段的稱號")).to_have_value(own["tiers"]["3"]["title"])
    assert character(server, "qianwen")["bond"] == own


def test_the_score_is_set_when_the_slider_is_let_go(server, open_page) -> None:
    page = open_page(server, "character/qianwen")
    bond, sent = group(page, "好感度"), requests_of(page)
    bond.get_by_role("button", name="調整分數").click()
    slider = bond.get_by_label("分數", exact=True)
    slider.evaluate("(el) => { for (const v of [40, 60, 90]) { el.value = v; el.dispatchEvent(new Event('input', { bubbles: true })); } }")
    expect(bond.locator(".slider-top b")).to_have_text("90")
    page.wait_for_timeout(200)
    assert sent == []
    slider.dispatch_event("change")
    toast(page, "目前 90 分")
    expect(bond.locator(".bondline")).to_contain_text("90 / 100")
    assert sent == [("POST", "affection/qianwen", {"score": 90})]
    start = character(server, "qianwen")["bond"]["initial_score"]
    bond.get_by_role("button", name="重設為起始分數").click()
    answer(page, "取消", says=f"分數將由 90 分變更為 {start} 分")
    assert len(sent) == 1
    bond.get_by_role("button", name="重設為起始分數").click()
    answer(page, "重設為起始分數")
    expect(bond.locator(".bondline")).to_contain_text(f"{start} / 100")
    assert sent[1:] == [("POST", "affection/qianwen", {"reset": True})]

    # A score that changes while the page is open
    server.api("/api/affection/qianwen", {"score": 66})
    expect(bond.locator(".bondline")).to_contain_text("66 / 100")


def test_a_newer_score_is_not_undone_by_an_older_answer(server, open_page) -> None:
    page = open_page(server, "character/qianwen")
    bond = group(page, "好感度")

    def overtaken(route) -> None:
        answered = route.fetch()
        server.api("/api/affection/qianwen", {"score": 66})  # somebody pats her at this moment
        page.wait_for_timeout(300)
        route.fulfill(response=answered)

    page.route("**/api/affection/qianwen", overtaken)
    bond.get_by_role("button", name="調整分數").click()
    slider = bond.get_by_label("分數", exact=True)
    slider.evaluate("(el) => { el.value = 90; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); }")
    toast(page, "目前 90 分")
    expect(bond.locator(".bondline")).to_contain_text("66 / 100")


def test_arrow_keys_on_the_slider_are_not_lost(server, open_page) -> None:
    server.api("/api/affection/qianwen", {"score": 30})
    page = open_page(server, "character/qianwen")
    page.route("**/api/affection/qianwen", lambda r: (page.wait_for_timeout(120), r.continue_()))
    bond = group(page, "好感度")
    bond.get_by_role("button", name="調整分數").click()
    bond.get_by_label("分數", exact=True).focus()
    for _ in range(10):
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(40)
    expect(bond.locator(".slider-top b")).to_have_text("40")
    expect(bond.locator(".bondline")).to_contain_text("40 / 100")
    assert character(server, "qianwen")["affection"]["score"] == 40


def test_late_answers_belong_to_the_character_they_were_asked_for(server, open_page) -> None:
    server.api("/api/profiles/gemini", {"system_prompt": "改過的"})
    page = open_page(server, "character/gemini")
    bond, persona = group(page, "好感度"), page.get_by_label("人設", exact=True)
    dots = page.locator(".side .pick:has(.dot)")
    waiting: list = []
    page.route("**/api/profiles/gemini", lambda r: waiting.append(r))
    page.route("**/api/profiles/gemini/reset-prompt", lambda r: waiting.append(r))

    # Both at once: the five stages, and the persona
    bond.get_by_role("button", name="各階段稱號與語氣").click()
    bond.get_by_label("第 5 階段的稱號").fill("不要的稱號")
    bond.get_by_role("button", name="還原預設值").click()
    answer(page, "還原預設值")
    persona.fill("不要的人設")
    group(page, "人設").get_by_role("button", name="還原預設值", exact=True).click()
    answer(page, "還原預設值")
    page.goto(f"{server.url}/#character/qianwen")
    bond.get_by_role("button", name="各階段稱號與語氣").click()
    bond.get_by_label("第 5 階段的稱號").fill("千問的新稱號")
    bond.get_by_label("起始分數").fill("44")
    persona.fill("千問的新人設")
    expect(dots).to_have_count(2)
    page.wait_for_timeout(100)
    assert len(waiting) == 2
    for request in waiting:
        request.continue_()
    expect(dots).to_have_count(1)
    expect(dots).to_contain_text("千問")
    expect(bond.get_by_label("第 5 階段的稱號")).to_have_value("千問的新稱號")
    expect(bond.get_by_label("起始分數")).to_have_value("44")
    expect(persona).to_have_value("千問的新人設")
    page.goto(f"{server.url}/#character/gemini")
    expect(persona).to_have_value(character(server, "gemini")["system_prompt"])
    expect(page.locator(".savebar")).to_be_hidden()


def test_a_word_that_is_not_finished_stays_with_its_character(server, open_page) -> None:
    """注音 and 拼音 write a word in several steps. The browser ends it while the page is already changing."""
    before = character(server, "gemini")["system_prompt"]
    page = open_page(server, "character/gemini")
    keyboard, persona = page.context.new_cdp_session(page), page.get_by_label("人設", exact=True)
    page.goto(f"{server.url}/#character/qianwen")
    expect(page.locator(".main h2")).to_contain_text("千問")
    persona.click()
    page.keyboard.press("Control+Home")
    keyboard.send("Input.imeSetComposition", {"text": "ㄋㄧˇ", "selectionStart": 3, "selectionEnd": 3})
    page.go_back()
    expect(page.locator(".main h2")).to_contain_text("哈基米")
    page.wait_for_timeout(200)
    expect(persona).to_have_value(before)
    expect(page.locator(".savebar")).to_be_hidden()
    page.goto(f"{server.url}/#character/qianwen")
    expect(persona).to_have_value(re.compile("^ㄋㄧˇ來自雪月星庭"))


def test_a_new_character_does_not_get_the_typed_text_of_a_deleted_one(server, open_page) -> None:
    server.api("/api/profiles", {"id": "moon", "name": "小月"})
    page = open_page(server, "character/moon")
    page.get_by_label("人設", exact=True).fill("小月打到一半")
    server.api("/api/profiles/moon", method="DELETE")  # in another window
    expect(page.locator(".main h2")).to_contain_text("千問")
    page.wait_for_function("location.hash === '#character/qianwen'")
    server.api("/api/profiles", {"id": "moon", "name": "小星"})
    page.locator(".side .pick").filter(has_text="小星").click()
    expect(page.locator(".main h2")).to_contain_text("小星")
    expect(page.locator(".savebar")).to_be_hidden()
    expect(page.locator(".side .dot")).to_have_count(0)


def test_dialogs_and_the_back_button(server, open_page) -> None:
    server.api("/api/profiles", {"id": "moon", "name": "小月"})
    page = open_page(server, "chat")
    page.goto(f"{server.url}/#character/moon")
    page.get_by_role("button", name="新增角色").click()
    box = page.get_by_role("dialog")
    box.get_by_label("名稱").fill("小星")
    page.go_back()
    expect(page.get_by_role("textbox", name="輸入訊息")).to_be_visible()
    page.go_forward()
    expect(box.get_by_label("名稱")).to_have_value("小星")
    assert page.evaluate("document.querySelector('dialog.pop').matches(':modal')")
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)

    # Somebody who has gone on to another page is not brought back
    waiting: list = []
    page.route("**/api/profiles/moon", lambda r: waiting.append(r))
    page.get_by_role("button", name="刪除", exact=True).click()
    answer(page, "刪除")
    page.goto(f"{server.url}/#memory")
    waiting[0].continue_()
    toast(page, "已刪除「小月」")
    assert page.url.endswith("#memory")


def test_shared_switches_and_affection_turned_off(server, open_page) -> None:
    page = open_page(server, "character/qianwen")
    bond, sent = group(page, "好感度"), requests_of(page)
    bond.get_by_role("button", name="所有角色共用").click()
    use, lose, speak = (bond.get_by_role("switch", name=n) for n in ("啟用好感度", "允許扣分", "摸頭語音回應"))
    speak.click()
    lose.click()
    expect(lose).to_have_attribute("aria-checked", "false")
    use.click()
    expect(lose).to_be_disabled()
    expect(bond).to_contain_text("好感度已停用")
    expect(bond.locator(".bondline")).to_have_count(0)
    expect(bond.get_by_role("button", name="調整分數")).to_have_count(0)
    expect(bond.get_by_role("button", name="各階段稱號與語氣")).to_be_visible()  # the words can still be prepared
    assert sent == [("POST", "config", {"affection_pet_voice_enabled": True}), ("POST", "config", {"affection_allow_decrease": False}), ("POST", "config", {"affection_enabled": False})]
    use.click()
    expect(bond.locator(".bondline")).to_be_visible()


def test_meta_muse_hides_what_the_muse_app_manages(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "muse", "name": "Meta Muse", "llm_provider": "muse_bridge"})
    before = character(server, "qianwen")
    page = open_page(server, "character/qianwen")
    uses, bond = group(page, "使用設定"), group(page, "好感度")
    page.get_by_label("對話模型").select_option("muse")
    expect(page.get_by_text("由 Muse App 管理")).to_be_visible()
    for gone in (page.get_by_label("人設", exact=True), page.get_by_role("button", name=re.compile("說話方式")), uses.get_by_role("switch", name="使用工具"), bond):
        expect(gone).to_have_count(0)
    page.get_by_label("名稱", exact=True).fill("繆思千問")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    page.get_by_label("對話模型").select_option(before["model_profile_id"])
    expect(page.get_by_label("人設", exact=True)).to_have_value(before["system_prompt"])
    expect(bond.locator(".bondline")).to_contain_text(f"{before['affection']['score']} / 100")
    after = character(server, "qianwen")
    assert {k: after[k] for k in ("system_prompt", "speaking", "bond", "mcp_enabled")} == {k: before[k] for k in ("system_prompt", "speaking", "bond", "mcp_enabled")}


def test_notes_about_the_voice(server, open_page) -> None:
    """A service that cannot copy a voice, and Gemini Live, which speaks by itself."""
    server.api("/api/model-profiles", {"id": "cloud", "name": "雲端語音", "llm_provider": "openai_compat", "voice_pipeline": "openai_audio"})
    server.api("/api/model-profiles", {"id": "live", "name": "Live", "llm_provider": "gemini", "voice_pipeline": "gemini_live"})
    page = open_page(server, "character/qianwen")
    uses = group(page, "使用設定")
    expect(uses).to_contain_text("試聽與編輯")
    expect(uses).not_to_contain_text("不支援聲音複製")
    page.get_by_label("對話模型").select_option("cloud")
    expect(uses).to_contain_text("不支援聲音複製")
    page.get_by_label("對話模型").select_option("live")
    expect(uses).to_contain_text("使用 Gemini 內建聲音")
    expect(uses).not_to_contain_text("不支援聲音複製")


def test_add_and_delete(server, open_page) -> None:
    server.api("/api/voice-profiles", {"id": "soft", "name": "輕聲"})
    voices = {v["id"] for v in server.api("/api/voice-profiles")["voice_profiles"]}
    page = open_page(server, "character/qianwen")
    page.get_by_label("人設", exact=True).fill("替千問打到一半")
    sent = requests_of(page)

    page.get_by_role("button", name="新增角色").click()
    box = page.get_by_role("dialog")
    box.get_by_role("button", name="建立").click()
    expect(box.get_by_role("alert")).to_have_text("請輸入名稱")
    assert sent == []
    box.get_by_label("名稱").fill("<b>小月</b>")
    page.mouse.click(5, 5)  # beside the dialog: what was typed is not thrown away
    expect(box).to_be_visible()
    box.get_by_label("代表色").fill("#112233")
    box.get_by_role("button", name="建立").click()
    toast(page, "已建立「<b>小月</b>」")
    expect(page.locator(".main h2")).to_contain_text("<b>小月</b>")
    model = server.api("/api/model-profiles")["model_profiles"][0]["id"]
    assert sent == [("POST", "profiles", {"name": "<b>小月</b>", "avatar_id": "none", "theme_color": "#112233", "model_profile_id": model})]
    moon = next(p for p in server.api("/api/profiles")["profiles"] if p["name"] == "<b>小月</b>")
    assert page.url.endswith(f"#character/{moon['id']}")
    assert (moon["avatar_id"], moon["theme_color"]) == ("none", "#112233")
    assert moon["voice_profile_id"] not in voices  # one of her own

    # With a voice that is already there
    page.get_by_role("button", name="新增角色").click()
    box.get_by_label("名稱").fill("小星")
    box.get_by_label("聲線").select_option("soft")
    box.get_by_role("button", name="建立").click()
    expect(page.locator(".main h2")).to_contain_text("小星")
    expect(page.get_by_label("聲線", exact=True)).to_have_value("soft")

    # Deleting asks first, takes what was typed for her along, and nobody else's
    page.get_by_label("名稱", exact=True).fill("沒存的")
    page.get_by_role("button", name="刪除", exact=True).click()
    assert "".join(page.locator(".loses").inner_text().split()) == "好感度20分"  # nothing is listed that is not there
    answer(page, "取消", says="下列資料將一併刪除，且無法復原")
    star = page.url.rsplit("/", 1)[1]
    server.api(f"/api/affection/{star}", {"score": 88})
    for text in ("怕黑", "喜歡海"):
        server.api("/api/memories", {"content": text, "scope": star})
    page.get_by_role("button", name="刪除", exact=True).click()
    assert "".join(page.locator(".loses").inner_text().split()) == "好感度88分專屬記憶2筆"
    answer(page, "取消", says="不受影響：立繪、聲線、模型與共用記憶")
    expect(page.locator(".main h2")).to_contain_text("小星")
    page.get_by_role("button", name="刪除", exact=True).click()
    answer(page, "刪除")
    toast(page, "已刪除「小星」")
    expect(page.locator(".side")).not_to_contain_text("小星")
    expect(page.locator(".main h2")).to_contain_text("千問")
    expect(page.get_by_label("人設", exact=True)).to_have_value("替千問打到一半")
    assert "soft" in {v["id"] for v in server.api("/api/voice-profiles")["voice_profiles"]}

    # A score of 0 is a score as well, and a question that comes late does not appear for somebody else
    server.api(f"/api/affection/{moon['id']}", {"score": 0})
    page.goto(f"{server.url}/#character/{moon['id']}")
    expect(page.locator(".main h2")).to_contain_text("小月")
    page.get_by_role("button", name="刪除", exact=True).click()
    assert "".join(page.locator(".loses").inner_text().split()) == "好感度0分"
    answer(page, "取消", says="下列資料將一併刪除，且無法復原")
    late: list = []
    page.route("**/belongings", late.append)
    page.get_by_role("button", name="刪除", exact=True).click()
    page.goto(f"{server.url}/#character/qianwen")
    expect(page.locator(".main h2")).to_contain_text("千問")
    late[0].continue_()
    page.wait_for_timeout(500)
    expect(page.get_by_role("dialog")).to_have_count(0)
    page.unroute("**/belongings")

    # Deleted in another window while her page is open
    page.goto(f"{server.url}/#character/{moon['id']}")
    expect(page.locator(".main h2")).to_contain_text("小月")
    server.api(f"/api/profiles/{moon['id']}", method="DELETE")
    expect(page.locator(".main h2")).to_contain_text("千問")


@pytest.mark.parametrize("size", SIZES)
def test_many_characters_fit(server, open_page, size) -> None:
    server.api("/api/model-profiles", {"id": "long", "name": "openrouter/anthropic/一個名字非常非常長的模型設定檔-instruct-latest", "llm_provider": "openai_compat"})
    for i in range(22):
        server.api("/api/profiles", {"id": f"c{i}", "name": LONG if i % 2 else f"角色{i}", "model_profile_id": "long" if i % 3 else "gemini", "voice_profile_id": "qianwen"})
    server.api("/api/profiles/c21", {"system_prompt": "很長的人設，" * 300, "called": {"zh": LONG}})
    page = open_page(server, "character/c21", size)
    expect(page.locator(".main h2")).to_contain_text(LONG)
    expect(page.locator(".list-rows .pick[aria-current]")).to_be_in_viewport()
    for fold in page.locator(".fold").all():
        fold.click()
    page.get_by_label("名稱", exact=True).fill(LONG[1:])
    too_wide = page.evaluate(
        """() => [...document.querySelectorAll('.main *, .side > *')].filter((e) => {
            const r = e.getBoundingClientRect();
            return r.width && (r.right > innerWidth + 1 || r.left < -1);
        }).map((e) => `${e.tagName}.${e.className}`).slice(0, 5)"""
    )
    assert too_wide == []
    over = page.evaluate(
        """() => [...document.querySelectorAll('.main .rows *, .main .head *')].filter((e) => {
            const r = e.getBoundingClientRect(), around = e.closest('.rows, .head').getBoundingClientRect();
            return r.width && (r.right > around.right + 1 || r.left < around.left - 1);
        }).map((e) => `${e.tagName}.${e.className}: ${(e.innerText || '').slice(0, 20)}`).slice(0, 5)"""
    )
    assert over == []
    expect(page.locator(".savebar")).to_be_in_viewport()
    if size == "phone":
        page.get_by_role("button", name="全部角色", exact=True).click()
        find = page.get_by_role("dialog").get_by_role("searchbox")
    else:
        find = page.locator(".side-find input")
    find.fill("角色4")
    rows = page.locator(".everyone .pick" if size == "phone" else ".list-rows .pick").filter(has=page.locator(".face"))
    expect(rows).to_have_count(1)
    find.fill("gemini")  # also by the name of the model
    expect(rows.first).to_be_visible()
    assert rows.count() >= 8

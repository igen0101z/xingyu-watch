"""C-39 and B-8 in the console: nobody is there at first, somebody is made from a template, and the drawings come only after a yes."""
from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from art_source import REAL, Source, archive, drawings_of, serve

from .conftest import GATEWAY

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

WHO = json.loads((GATEWAY / "app" / "character_defaults.json").read_text(encoding="utf-8"))
NAMES = [who["name"] for who in WHO.values()]
with_drawings = pytest.mark.skipif(not (REAL / "gpt").is_dir(), reason="the drawings are not in this repository")


@pytest.fixture
def source() -> Iterator[Source]:
    with serve() as s:
        s.data = archive(drawings_of(list(WHO))) if REAL.is_dir() else b""
        yield s


@pytest.fixture
def fresh(make_server, source):
    return make_server(nobody=True, WATCHBOT_DRAWINGS_URL=source.url)


def cards(page):
    return page.locator(".templates button")


def test_one_click_makes_the_first_character(fresh, source, open_page) -> None:
    page = open_page(fresh, "")
    expect(page).to_have_url(f"{fresh.url}/#home")
    expect(page.get_by_role("heading", name="歡迎使用星語")).to_be_visible()
    expect(page.locator(".licence")).to_contain_text("CC BY-NC-SA 4.0")
    expect(page.get_by_role("link", name="作者與授權條款")).to_have_attribute("href", "https://github.com/igen0101z/xingyu-watch-art/blob/" + fresh.api("/api/drawings")["notice_url"].split("/blob/")[1])
    expect(cards(page)).to_have_count(0)
    page.get_by_role("button", name="略過").click()
    expect(cards(page).locator("b")).to_have_text([*NAMES, "空白角色"])
    expect(cards(page).locator("img")).to_have_count(0)
    expect(cards(page).locator(".face").first).to_have_text("千")
    expect(page.locator(".templates-note")).to_contain_text("尚未下載立繪")
    cards(page).filter(has_text="霜月").click()
    expect(page.locator(".advice")).to_contain_text("選擇模型")  # the next step
    made = fresh.api("/api/profiles")
    assert [(p["id"], p["avatar_id"]) for p in made["profiles"]] == [("gpt", "gpt")] and made["active_id"] == "gpt" and source.asked == 0


@with_drawings
def test_after_a_yes_the_faces_come(fresh, source, open_page) -> None:
    source.go.clear()
    page = open_page(fresh, "home")
    page.get_by_role("button", name="同意並下載（約 11 MB）").click()
    expect(page.get_by_role("status").filter(has_text="正在下載立繪…")).to_contain_text("%")
    expect(page.get_by_role("button", name="同意並下載（約 11 MB）")).to_be_disabled()
    source.go.set()
    expect(cards(page).locator("img")).to_have_count(7)
    expect(page.locator(".templates-note")).to_have_count(0)
    cards(page).filter(has_text="狐子").click()
    page.goto(f"{fresh.url}/#character")
    expect(page.locator(".who-head img")).to_be_visible()


def test_when_the_repository_is_gone_it_goes_on_without(fresh, source, open_page) -> None:
    source.status = 404
    page = open_page(fresh, "home")
    page.get_by_role("button", name="同意並下載").click()
    expect(page.locator(".templates-note")).to_contain_text("目前無法下載立繪")
    expect(cards(page)).to_have_count(8)
    asked = source.asked
    page.get_by_role("button", name="重試").click()
    for _ in range(100):  # the message of the first time can still be there, so it does not say that this one is over
        if source.asked > asked:
            break
        page.wait_for_timeout(100)
    page.wait_for_timeout(300)
    assert source.asked == asked + 1
    expect(page.locator(".templates-note")).to_contain_text("目前無法下載立繪")
    cards(page).first.click()
    expect(page.locator(".advice")).to_contain_text("選擇模型")
    page.goto(f"{fresh.url}/#chat")
    expect(page.locator(".art .face")).to_have_text("千")
    expect(page.get_by_placeholder("輸入訊息")).to_be_visible()


def offered(page):
    """What the drawing page says while there is no drawing, and its button."""
    frame = page.frame_locator("iframe")
    return frame, frame.locator("#emptyWhy"), frame.locator("#btnGetDrawings")


def begin_without_drawings(page) -> None:
    page.get_by_role("button", name="略過").click()
    cards(page).filter(has_text="霜月").click()
    expect(page.locator(".advice")).to_contain_text("選擇模型")
    page.evaluate("location.hash = '#rig'")


def test_the_drawing_page_offers_them_and_tries_again(fresh, source, open_page) -> None:
    """C-81: after "Skip", the download was only in the dialog that adds another character."""
    source.status = 404
    page = open_page(fresh, "home")
    begin_without_drawings(page)
    _, why, button = offered(page)
    expect(why).to_have_text("可下載內建角色的立繪，或自行新增。")
    button.click()
    expect(page.locator(".licence")).to_contain_text("CC BY-NC-SA 4.0")
    page.get_by_role("button", name="略過").click()
    expect(page.locator(".licence")).to_have_count(0)
    assert source.asked == 0
    button.click()
    page.get_by_role("button", name="同意並下載").click()
    expect(why).to_have_text("目前無法下載立繪")
    expect(button).to_have_text("重試")
    asked = source.asked
    button.click()  # the licence was agreed to a moment ago
    for _ in range(100):
        if source.asked > asked:
            break
        page.wait_for_timeout(100)
    assert source.asked == asked + 1 and page.locator(".licence").count() == 0


@with_drawings
def test_the_drawing_page_shows_hers_when_they_come(fresh, source, open_page) -> None:
    source.go.clear()
    page = open_page(fresh, "home")
    begin_without_drawings(page)
    frame, why, button = offered(page)
    button.click()
    page.get_by_role("button", name="同意並下載").click()
    expect(why).to_contain_text("正在下載立繪…")
    expect(button).to_be_hidden()
    source.go.set()
    expect(frame.locator("#emptyOverlay")).to_be_hidden(timeout=20_000)
    expect(frame.locator("#rigCharTabs")).to_contain_text("霜月")  # not just the first of them


def test_the_drawing_page_offers_nothing_where_nothing_can_be_downloaded(fresh, open_page) -> None:
    page = open_page(fresh, "home")
    begin_without_drawings(page)
    frame, why, button = offered(page)
    expect(button).to_be_visible()
    page.evaluate("document.querySelector('iframe').contentWindow.postMessage({ type: 'drawings', state: 'none', percent: 0 }, location.origin)")
    expect(why).to_have_text("請點選左上角的「新增立繪」。")
    expect(button).to_be_hidden()


def test_it_says_where_the_layers_come_from(server, open_page) -> None:
    page = open_page(server, "rig")
    frame = page.frame_locator("iframe")
    again = frame.locator("#againWhy")
    expect(again).to_have_text("將 See-through 的 .psd 拖曳至此以取代現有圖層")
    expect(again.get_by_role("link", name="See-through")).to_have_attribute("href", "https://github.com/shitagaki-lab/see-through")
    frame.locator("#rigCharTabs button").first.click()
    frame.get_by_role("button", name="新增立繪").click()
    new = frame.locator("dialog .drop-zone p").first
    expect(new).to_have_text("將 See-through 的 .psd 拖曳至此")
    expect(new.get_by_role("link", name="See-through")).to_have_attribute("target", "_blank")


def test_an_answer_that_comes_after_the_news_changes_nothing(fresh, source, open_page) -> None:
    """The download is over before the answer to the click arrives. That one still says it has begun, and nothing would come after it."""
    source.status, late = 404, []
    page = open_page(fresh, "home")
    page.route("**/api/drawings", lambda route: late.append((route, route.fetch())))
    note = page.locator(".templates-note")
    for press in ("同意並下載", "重試"):
        page.get_by_role("button", name=press).click()
        expect(note).to_contain_text("目前無法下載立繪")
        page.wait_for_timeout(300)
        route, answer = late.pop()
        assert answer.json()["state"] == "loading"
        with page.expect_response("**/api/drawings"):
            route.fulfill(response=answer)
        page.wait_for_timeout(300)
        expect(note).to_contain_text("目前無法下載立繪")
        expect(cards(page)).to_have_count(8)


def test_the_dialog_takes_what_the_template_says(fresh, open_page) -> None:
    fresh.api("/api/profiles", {"template": "qianwen", "name": "千問", "model_profile_id": "qwen"})
    page = open_page(fresh, "character")
    page.locator(".side").get_by_text("新增角色").click()
    box = page.locator("dialog.pop").first
    name, color = box.get_by_label("名稱"), box.get_by_label("代表色")
    expect(box.locator(".templates [aria-pressed=true]")).to_have_text("空白角色")
    box.get_by_role("button", name="格蘿絲").click()
    expect(name).to_have_value("格蘿絲")
    expect(color).to_have_value(WHO["grok"]["theme_color"])
    expect(box.locator(".rig-now")).to_contain_text("尚未下載立繪")
    box.get_by_role("button", name="狐子").click()
    expect(name).to_have_value("狐子")
    name.fill("小雪")  # what was typed stays
    box.get_by_role("button", name="大肥魚").click()
    expect(name).to_have_value("小雪")
    box.get_by_role("button", name="下載立繪", exact=True).click()
    expect(page.locator("dialog.pop").last).to_contain_text("CC BY-NC-SA 4.0")
    page.locator("dialog.pop").last.get_by_role("button", name="略過").click()
    box.get_by_role("button", name="建立", exact=True).click()
    expect(page.locator(".who-head h2")).to_contain_text("小雪")
    made = next(p for p in fresh.api("/api/profiles")["profiles"] if p["name"] == "小雪")
    assert (made["template"], made["avatar_id"], made["system_prompt"], made["called"]) == ("deepseek", "deepseek", WHO["deepseek"]["system_prompt"], {})


def test_an_empty_character(fresh, open_page) -> None:
    page = open_page(fresh, "home")
    page.get_by_role("button", name="略過").click()
    cards(page).last.click()
    box = page.locator("dialog.pop")
    box.get_by_role("button", name="建立", exact=True).click()
    expect(box.get_by_role("alert")).to_have_text("請輸入名稱")
    box.get_by_label("名稱").fill("小月")
    box.get_by_role("button", name="建立", exact=True).click()
    expect(page.locator(".advice")).to_contain_text("選擇模型")
    made = fresh.api("/api/profiles")["profiles"][0]
    assert (made["name"], made["template"], made["avatar_id"]) == ("小月", "", "none")


def test_nobody_is_there_on_any_page(fresh, open_page) -> None:
    """`open_page` fails when a page reports an error."""
    page = open_page(fresh, "chat")
    expect(page.locator(".blank")).to_contain_text("尚未新增角色")
    expect(page.locator(".art, .people, .composer")).to_have_count(0)
    page.locator(".blank .btn").click()
    expect(page.locator(".licence")).to_be_visible()
    for where, words in (("character", "尚未新增角色"), ("settings/voices", "尚無聲線"), ("memory", "共用記憶"), ("tools", "工具"), ("settings/language", "語言"), ("settings/model", "Qwen"), ("settings/network", "手錶")):
        page.goto(f"{fresh.url}/#{where}")
        expect(page.locator(".page")).to_contain_text(words)


def test_when_the_last_one_is_deleted_the_first_step_comes_back(server, open_page) -> None:
    page = open_page(server, "character")
    for name in ("千問", "哈基米"):
        expect(page.locator(".who-head h2")).to_contain_text(name)
        page.get_by_role("button", name="刪除", exact=True).click()
        page.locator("dialog.pop .danger").click()
        expect(page.locator(".toasts")).to_contain_text(name)
    expect(page.locator(".blank")).to_contain_text("尚未新增角色")
    page.goto(f"{server.url}/#home")
    expect(page.get_by_text("請選擇第一個角色，之後可以再新增。")).to_be_visible()
    page.goto(f"{server.url}/#chat")
    expect(page.locator(".blank")).to_contain_text("尚未新增角色")


@pytest.mark.parametrize("language", ["zh-TW", "zh-CN", "en"])
def test_it_fits_on_a_phone(make_server, open_page, language: str) -> None:
    fresh = make_server(nobody=True, UI_LANGUAGE=language)
    page = open_page(fresh, "home", size="phone", locale=language)
    too_wide = lambda: page.evaluate("() => [...document.querySelectorAll('.home *, dialog *')].filter((e) => e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).display !== 'inline' && !e.closest('svg, .trio')).map((e) => e.className || e.tagName)")
    expect(page.locator(".licence")).to_be_visible()
    assert too_wide() == []
    page.locator(".licence .btn").first.click()
    expect(cards(page)).to_have_count(8)
    assert too_wide() == []
    cards(page).last.click()
    expect(page.locator("dialog.pop .templates")).to_be_visible()
    assert too_wide() == []


def test_whichever_model_is_set_up_first_is_the_one_she_uses(fresh, ai, open_page) -> None:
    """C-72: a character begins with the first model in the list. Somebody who filled in another one was told to choose a model again and again."""
    page = open_page(fresh, "home")
    page.get_by_role("button", name="略過").click()
    cards(page).first.click()
    page.locator(".advice").get_by_role("link", name="選擇模型").click()
    page.get_by_role("button", name="新增模型").click()
    box = page.locator("dialog.pop").first
    box.get_by_role("button", name="其他 OpenAI 相容服務").click()
    box.get_by_label("名稱").fill("我的模型")
    box.get_by_label("網址").fill(f"{ai.url}")
    box.get_by_role("textbox", name="模型", exact=True).fill("a-model")
    box.get_by_role("button", name="建立").click()
    expect(page.get_by_role("status").filter(has_text="已建立「我的模型」，角色已改用此模型")).to_be_visible()
    expect(page.locator(".head h2")).to_have_text("我的模型")
    expect(page.locator(".head")).to_contain_text("千問")  # who uses it
    page.goto(f"{fresh.url}/#home")
    expect(page.locator(".advice")).not_to_contain_text("選擇模型")
    page.goto(f"{fresh.url}/#chat")
    page.get_by_placeholder("輸入訊息").fill("你好")
    page.get_by_placeholder("輸入訊息").press("Enter")
    expect(page.locator(".feed")).to_contain_text(ai.answer)
    # The next character begins with it too, and not with the first one in the list
    page.goto(f"{fresh.url}/#character")
    page.locator(".side").get_by_text("新增角色").click()
    expect(page.locator("dialog.pop").first.get_by_label("對話模型")).to_have_value(fresh.api("/api/profiles")["profiles"][0]["model_profile_id"])


def test_the_model_that_comes_with_it_says_that_she_uses_it_now(fresh, open_page) -> None:
    fresh.api("/api/profiles", {"template": "qianwen", "name": "千問", "model_profile_id": "qwen"})
    page = open_page(fresh, "settings/model/gemini")
    page.get_by_label("API Key", exact=True).fill("a-key")
    page.get_by_role("textbox", name="模型", exact=True).fill("gemini-of-today")
    page.get_by_role("button", name="儲存", exact=True).click()
    expect(page.get_by_role("status").filter(has_text="已儲存，角色已改用此模型")).to_be_visible()
    expect(page.locator(".head")).to_contain_text("千問")

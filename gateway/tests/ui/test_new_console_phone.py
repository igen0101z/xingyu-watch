"""Browser tests for C-28: on phones the menu has three entries, and the settings lead to everything else."""
from __future__ import annotations

import pytest

from .test_new_console import pick

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect

ENTRIES = ["角色", "記憶", "工具", "立繪工坊", "對話模型", "網路搜尋", "語音", "聲線", "手錶與外網", "語言與地區", "外觀", "關於"]


def test_the_settings_lead_to_everything_else(server, open_page) -> None:
    server.api("/api/memories", {"content": "喜歡下雨天"})
    page = open_page(server, "home", "phone")
    here, title = page.locator(".tabs [aria-current]"), page.get_by_role("heading", name="設定", exact=True)
    expect(here).to_have_text("首頁")
    page.locator(".tabs a").last.tap()
    expect(title).to_be_visible()
    entries = page.locator(".list-rows .pick")
    expect(entries.locator("b")).to_have_text(ENTRIES)
    expect(pick(page, "記憶").locator(".sub")).to_have_text("1 筆")
    expect(pick(page, "外觀").locator(".sub")).to_have_text("深色")
    expect(page.locator(".back")).to_be_hidden()  # there is nothing to go back to
    expect(page.locator(".main")).to_be_hidden()

    for n, name in enumerate(ENTRIES):
        entries.nth(n).tap()
        expect(title).to_be_hidden()
        expect(here).to_have_text("設定")
        if name == "立繪工坊":
            expect(page.frame_locator(".studio iframe").locator(".who-now")).to_be_visible()
        else:
            expect(page.get_by_role("heading", name=name, exact=True).first).to_be_visible()
        page.locator(".back:visible").tap()
        expect(title).to_be_visible()
    page.go_back()  # the button of the phone does the same
    expect(page.get_by_role("heading", name="關於")).to_be_visible()


@pytest.mark.parametrize("size", ["tablet", "desktop"])
def test_wider_screens_stay_as_they_were(server, open_page, size) -> None:
    page = open_page(server, "settings", size)
    expect(page.locator(".pick:visible b")).to_have_text(ENTRIES[4:])
    expect(page.get_by_role("heading", name="外觀")).to_be_visible()
    expect(page.locator(".pick .next:visible")).to_have_count(2)  # 對話模型 and 聲線 have a list of their own
    expect(page.locator(".back")).to_be_hidden()
    expect(page.locator(".tabs")).to_be_hidden()
    for where in ("character", "memory", "tools", "rig"):
        page.goto(f"{server.url}/#{where}")
        expect(page.locator(f".rail-item[href='#{where}']")).to_have_attribute("aria-current", "page")
        page.wait_for_timeout(200)
        expect(page.locator(".back:visible")).to_have_count(0)
    page.goto(f"{server.url}/#settings/voices")
    expect(page.locator(".back:visible")).to_have_count(1)


def test_each_part_of_the_settings_begins_at_the_top(server, open_page) -> None:
    page = open_page(server, "settings", "phone")
    page.set_viewport_size({"width": 360, "height": 560})
    where = "() => ['.list', '.main'].map((s) => document.querySelector(s).scrollTop)"
    expect(page.get_by_role("heading", name="設定", exact=True)).to_be_visible()
    page.evaluate("document.querySelector('.list').scrollTo(0, 90)")
    pick(page, "語音").tap()
    expect(page.get_by_role("heading", name="語音", exact=True)).to_be_visible()
    page.evaluate("document.querySelector('.main').scrollTo(0, 200)")
    page.locator(".back:visible").tap()
    expect(page.get_by_role("heading", name="設定", exact=True)).to_be_visible()
    assert page.evaluate(where)[0] == 90
    pick(page, "手錶與外網").tap()
    expect(page.get_by_role("heading", name="手錶與外網")).to_be_visible()
    assert page.evaluate(where)[1] == 0


def test_a_dialog_with_nothing_typed_is_gone_after_leaving_the_page(server, ai, open_page) -> None:
    server.api("/api/model-profiles/qwen", {"llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": ai.url, "llm_model": "a-model"})
    page = open_page(server, "home", "phone")
    dialog = page.get_by_role("dialog")
    for button in ("切換角色", "更多"):
        page.goto(f"{server.url}/#home")
        page.locator(".tabs a").nth(1).tap()
        page.get_by_role("button", name=button).tap()
        expect(dialog).to_be_visible()
        page.go_back()
        expect(page.locator(".night")).to_be_visible()
        page.locator(".tabs a").nth(1).tap()
        expect(page.get_by_role("button", name=button)).to_be_visible()
        expect(dialog).to_have_count(0)

    # with something typed it waits, wherever one has been
    page.goto(f"{server.url}/#memory")
    page.get_by_role("button", name="新增記憶").tap()
    dialog.get_by_label("內容").fill("還沒打完")
    page.go_back()
    expect(dialog).to_be_hidden()
    page.go_forward()
    expect(dialog.get_by_label("內容")).to_have_value("還沒打完")


@pytest.mark.parametrize("name", ["W" * 20, "這是一個名字很長很長的角色到二十個字為止"])
def test_long_names_stay_on_the_screen(server, open_page, name) -> None:
    server.api("/api/profiles/qianwen", {"name": name})
    server.api("/api/voice-profiles/qianwen", {"name": f"{name}聲線"})
    server.api("/api/model-profiles/qwen", {"name": name})
    page = open_page(server, "chat", "phone")
    beside = """() => [...document.querySelectorAll('.main *, .art *, dialog, dialog *, .tabs *')].filter((e) => {
      const box = e.getBoundingClientRect(), row = e.closest('.list-rows, .picks');
      return box.width && !row && (box.left < -1 || box.right > innerWidth + 1) && !e.closest('svg, canvas, .sky');
    }).map((e) => `${e.tagName}.${e.className}`)"""
    page.get_by_role("button", name="更多").tap()
    expect(page.get_by_role("dialog").get_by_role("heading", name=name)).to_be_visible()
    assert page.evaluate(beside) == []
    assert page.evaluate("(() => { const d = document.querySelector('dialog'); return d.scrollWidth <= d.clientWidth; })()")
    for where in ("character/qianwen", "settings/language", "settings/voices/qianwen", "settings/model/qwen", "settings/search", "home"):
        page.goto(f"{server.url}/#{where}")
        page.wait_for_timeout(300)
        assert page.evaluate(beside) == [], where
        cut = page.evaluate("() => [...document.querySelectorAll('.main select, .main .row > .grow')].filter((e) => e.getBoundingClientRect().width && e.scrollWidth > e.clientWidth + 1).map((e) => e.id || e.ariaLabel || e.textContent)")
        assert cut == [], where


@pytest.mark.parametrize("language, words", [("zh-TW", "重建搜尋索引"), ("en", "Rebuild search index")])
def test_two_buttons_leave_the_text_beside_them_its_room(server, open_page, language, words) -> None:
    """In English the text was 4 px wide and 1,243 px high on a small phone. Wider screens stay as they were."""
    server.api("/api/config", {"ui_language": language, "memory_embedding_provider": "openai_compat", "memory_embedding_model": "embedder"})
    page = open_page(server, "memory", "phone")
    page.locator(".pick.is-last").tap()
    row = page.locator(".row").filter(has=page.get_by_role("button", name=words))
    places = "(r) => [r, ...r.children].map((e) => { const b = e.getBoundingClientRect(); return [b.left, b.top, b.right, b.bottom].map(Math.round); })"
    for width in (360, 390, 900, 1280):
        page.set_viewport_size({"width": width, "height": 800})
        row.scroll_into_view_if_needed()
        whole, text, *buttons = row.evaluate(places)
        assert len(buttons) == 2 and buttons[0][1] == buttons[1][1] and buttons[0][2] < buttons[1][0], width
        if width < 760:
            assert (text[0], text[2]) == (whole[0], whole[2]) and text[3] < buttons[0][1], width
            assert buttons[1][2] == whole[2] and whole[3] - whole[1] < 150, width
        else:
            assert abs(buttons[0][0] - text[2] - 16) <= 1 and text[1] < buttons[0][3] and buttons[0][1] < text[3], width
        assert page.evaluate("document.documentElement.scrollWidth") == width

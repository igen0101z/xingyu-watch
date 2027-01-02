"""設定 → 關於: which versions these are, and that there are newer ones (C-79)."""
from __future__ import annotations

import json
import re
import time

import pytest

from app import WATCH_APP, __version__

from fake_github import github
from .test_new_console_language import CHINESE

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
RELEASES = "https://github.com/igen0101z/xingyu-watch/releases"


@pytest.fixture
def hub():
    with github() as place:
        yield place


@pytest.fixture
def gateway(make_server, hub):
    """Restarted with the watches that are given as (name, version of the app), and what GitHub said some days ago."""
    def make(*watches: tuple[str, str], days_ago: int | None = None):
        s = make_server(WATCHBOT_UPDATES_URL=hub.url)
        if watches or days_ago is not None:
            s.stop()
            if days_ago is not None:
                at = time.time() - days_ago * 86400
                (s.data / "updates.json").write_text(json.dumps({"latest": f"v{__version__}", "checked_at": at, "asked_at": at}), encoding="utf-8")
            known = [{"id": f"w{i}", "device_id": f"d{i}", "name": name, "model": "SM-L330", "token_hash": "x" * 64, "app_version": version, "paired_at": 1.0, "last_seen_at": 2.0} for i, (name, version) in enumerate(watches)]
            (s.data / "watches.json").write_text(json.dumps({"version": 1, "watches": known}), encoding="utf-8")
            s.start()
        return s
    return make


def row(page, name: str):
    return page.locator(".main .row", has_text=name)


def dots(page) -> list[str]:
    """What each of them is on. One that cannot be seen, or lies outside of its entry, would be no hint."""
    return page.evaluate("""() => [...document.querySelectorAll(".new-dot, .pick .is-new")].filter((e) => e.offsetParent).map((e) => {
        const a = e.getBoundingClientRect(), on = e.closest("a"), b = on.getBoundingClientRect(), alpha = getComputedStyle(e).backgroundColor;
        const inside = a.width > 4 && a.left >= b.left && a.right <= b.right && a.top >= b.top && a.bottom <= b.bottom;
        const icon = on.querySelector("svg").getBoundingClientRect(), near = !e.matches(".new-dot") || (a.left < icon.right + 2 && a.bottom > icon.top - 2 && a.top < icon.bottom);
        return on.getAttribute("href") + (inside && near && !/, 0\\)|transparent/.test(alpha) ? "" : " (not visible)");
    })""")


def test_nothing_is_said_before_github_was_asked(gateway, open_page):
    page = open_page(gateway(), "settings/about")
    expect(row(page, "Gateway")).to_have_text(f"Gateway{__version__}")
    expect(row(page, "上次檢查")).to_contain_text("尚未檢查")
    assert page.locator(".main .row", has_text="手錶").count() == 0 and dots(page) == []


@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_a_newer_version(gateway, hub, open_page, size):
    server = gateway(("Galaxy Watch 8", WATCH_APP))
    page = open_page(server, "settings/about", size=size)
    other = open_page(server, "chat", size=size)
    expect(row(page, "手錶 App")).to_contain_text(f"{WATCH_APP}・Galaxy Watch 8")
    assert dots(page) == dots(other) == []

    hub.says = "v9.8.7"
    page.get_by_role("button", name="檢查更新").click()
    gate = row(page, "Gateway")
    expect(gate).to_contain_text(f"{__version__}・有新版本 9.8.7")
    link = gate.get_by_role("link", name="查看更新內容")
    assert (link.get_attribute("href"), link.get_attribute("target"), link.get_attribute("rel")) == (f"{RELEASES}/tag/v9.8.7", "_blank", "noopener noreferrer")
    expect(row(page, "上次檢查")).to_contain_text(re.compile(r"今天 \d\d:\d\d"))
    expect(row(page, "手錶 App").get_by_role("link")).to_have_count(0)
    expect(page.locator(".toasts")).to_contain_text("有新版本 9.8.7")
    expect(page.locator(".toasts")).not_to_contain_text("已是最新版本")
    expect(other.get_by_role("img", name="有可用的更新").locator("visible=true")).to_have_count(1)  # without loading the page again
    assert dots(other) == ["#settings"]

    page.reload()
    expect(page.get_by_role("img", name="有可用的更新").locator("visible=true")).to_have_count(1)
    if size == "phone":
        page.goto(f"{server.url}/#settings")
    expect(page.locator(".pick", has_text="關於")).to_contain_text("有新版本 9.8.7")
    expect(page.locator(".pick .is-new")).to_be_visible()
    assert sorted(dots(page)) == ["#settings", "#settings/about"]


def test_an_old_app_on_the_watch(gateway, hub, open_page):
    """Known without GitHub: the gateway compares it with the one that belongs to it."""
    page = open_page(gateway(("Galaxy Watch 8", "0.0.9")), "settings/about")
    watch = row(page, "手錶 App")
    expect(watch).to_contain_text(f"0.0.9・請更新至 {WATCH_APP}")
    assert watch.get_by_role("link", name="下載").get_attribute("href") == f"{RELEASES}/download/v{WATCH_APP}/xingyu-watch.apk"
    expect(page.locator(".pick", has_text="關於")).to_contain_text("請更新手錶 App")
    expect(page.locator(".rail .new-dot")).to_be_visible()
    expect(row(page, "Gateway").get_by_role("link")).to_have_count(0)
    assert hub.asked == []


def test_which_of_several_watches_has_the_old_app(gateway, open_page):
    page = open_page(gateway(("新的手錶", WATCH_APP), ("客廳的手錶", "0.0.9"), ("沒說的手錶", "")), "settings/about")
    expect(row(page, "客廳的手錶").get_by_role("link", name="下載")).to_be_visible()
    for name, words in (("新的手錶", f"手錶 App{WATCH_APP}・新的手錶"), ("沒說的手錶", "手錶 App沒說的手錶")):
        expect(row(page, name)).to_have_text(words)
        expect(row(page, name).get_by_role("link")).to_have_count(0)
    assert sorted(dots(page)) == ["#settings", "#settings/about"]


def test_both_are_old(gateway, hub, open_page):
    """The gateway first; the watch still counts after that."""
    hub.says = "v9.8.7"
    page = open_page(gateway(("Galaxy Watch 8", "0.0.9")), "settings/about")
    page.get_by_role("button", name="檢查更新").click()
    expect(page.locator(".pick", has_text="關於")).to_contain_text("有新版本 9.8.7")
    expect(row(page, "手錶 App").get_by_role("link", name="下載")).to_be_visible()
    hub.says = f"v{__version__}"  # as after updating the gateway
    page.get_by_role("button", name="檢查更新").click()
    expect(page.locator(".pick", has_text="關於")).to_contain_text("請更新手錶 App")
    expect(page.locator(".toasts")).to_contain_text("請更新手錶 App")
    expect(page.locator(".toasts")).not_to_contain_text("已是最新版本")
    assert sorted(dots(page)) == ["#settings", "#settings/about"]


@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_everything_at_once_in_english(gateway, hub, open_page, size):
    server = gateway(("Galaxy Watch8 Classic", "0.0.9"), ("TicWatch Pro 5", WATCH_APP))
    server.api("/api/config", {"ui_language": "en"})
    hub.says = "v9.8.7"
    page = open_page(server, "settings/about", size)
    page.get_by_role("button", name="Check now").click()
    expect(page.get_by_role("link", name="What’s new")).to_be_visible()
    expect(page.get_by_role("link", name="Download")).to_be_visible()
    expect(row(page, "Gateway")).to_contain_text(f"{__version__} · New version: 9.8.7")  # not two bare numbers
    assert page.evaluate(CHINESE) == []
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize(("days_ago", "words"), [(0, r"今天 \d\d:\d\d"), (1, r"昨天 \d\d:\d\d"), (12, r"\d+/\d+ \S+ \d\d:\d\d")])
def test_when_it_was_checked(gateway, open_page, days_ago, words):
    page = open_page(gateway(days_ago=days_ago), "settings/about")
    expect(row(page, "上次檢查").locator(".sub")).to_have_text(re.compile(f"^{words}$"))


def test_when_it_was_checked_in_english(gateway, open_page):
    server = gateway(days_ago=12)
    server.api("/api/config", {"ui_language": "en"})
    page = open_page(server, "settings/about")
    expect(row(page, "Last checked").locator(".sub")).to_have_text(re.compile(r"^[A-Z][a-z]{2}, \d+/\d+, \d\d:\d\d$"))  # the weekday comes first there


def test_the_page_stays_open_over_night(gateway, open_page):
    page = open_page(gateway(days_ago=0), "settings/about", first=lambda p: p.clock.install())
    expect(row(page, "上次檢查")).to_contain_text("今天")
    page.clock.fast_forward("24:00:00")
    expect(row(page, "上次檢查")).to_contain_text("昨天")


def test_back_to_an_older_gateway(gateway, hub, open_page):
    """After an update that failed: the page is still open, and what the newer one said is no longer so."""
    hub.says = "v9.8.7"
    page = open_page(gateway(), "settings/about")
    page.get_by_role("button", name="檢查更新").click()
    expect(row(page, "Gateway")).to_contain_text("有新版本")
    page.evaluate("import('/static/console/store.js').then(({ apply, store }) => apply({ type: 'welcome', profile_id: store.activeId }))")
    expect(row(page, "Gateway")).not_to_contain_text("有新版本")
    assert dots(page) == []


def test_this_is_the_latest_version(gateway, hub, open_page):
    hub.says = f"v{__version__}"
    page = open_page(gateway(("Galaxy Watch 8", WATCH_APP)), "settings/about")
    page.get_by_role("button", name="檢查更新").click()
    expect(page.locator(".toasts")).to_contain_text("已是最新版本")
    expect(row(page, "Gateway")).to_contain_text(f"{__version__}・已是最新版本")
    assert dots(page) == []


def test_github_cannot_be_reached(gateway, hub, open_page):
    """Whoever presses the button is told; what was known before stays."""
    hub.says = "v9.8.7"
    page = open_page(gateway(), "settings/about", allow=("503",))
    page.get_by_role("button", name="檢查更新").click()
    expect(row(page, "Gateway")).to_contain_text("有新版本 9.8.7")
    hub.status = 500
    page.get_by_role("button", name="檢查更新").click()
    expect(page.locator(".toasts")).to_contain_text("操作失敗：GitHub 傳回錯誤（500）")
    expect(page.get_by_role("button", name="檢查更新")).to_be_enabled()
    expect(row(page, "Gateway")).to_contain_text("有新版本 9.8.7")


def test_it_can_be_turned_off(gateway, open_page):
    server = gateway()
    page = open_page(server, "settings/about")
    switch = page.get_by_role("switch", name="自動檢查更新")
    expect(switch).to_be_checked()
    switch.click()
    expect(switch).not_to_be_checked()
    assert server.api("/api/config")["update_check_enabled"] is False
    page.reload()
    expect(switch).not_to_be_checked()

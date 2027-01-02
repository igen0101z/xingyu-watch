"""Browser tests for 設定 → 網路搜尋 (C-40): one search service for all models, and how each of them searches."""
from __future__ import annotations

import pytest
from tests.test_c40_web_search import Searches

from .test_new_console import pick
from .test_new_console_character import answer, group, requests_of, toast
from .test_new_console_models import a_moment, answered, choice, held, model, open_model, save, worked_with

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect

KEY = "tvly-dev-a-key-for-this-test"
SEARXNG = "http://192.168.1.20:8888"
SAVED = ("search_service", "search_service_now", "tavily_api_key_set", "searxng_base_url")


def service(page, name: str):
    return page.get_by_role("radio", name=name)


def saved(server) -> list:
    config = server.api("/api/config")
    return [config[k] for k in SAVED]


def stored(page, mid: str, mode: str):
    """One choice is sent after the other, so that the next may wait for a while."""
    return page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(f"/api/model-profiles/{mid}") and r.request.post_data_json == {"llm_search_mode": mode})


def ways(page, name: str) -> tuple[list[str], str]:
    """What a model of the list can choose, and what it uses."""
    menu = choice(page, name)
    return menu.locator("option").all_inner_texts(), menu.locator("option:checked").inner_text()


@pytest.fixture
def searches():
    fake = Searches()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def test_looking_at_another_service_changes_nothing(server, open_page) -> None:
    """SearXNG from before there was a choice goes on working until something else is saved."""
    server.api("/api/config", {"searxng_base_url": SEARXNG})
    page = open_page(server, "settings/search")
    sent, url, now = requests_of(page), page.get_by_label("網址", exact=True), pick(page, "網路搜尋").locator(".sub")
    expect(service(page, "SearXNG")).to_have_attribute("aria-checked", "true")
    expect(url).to_have_value(SEARXNG)
    expect(now).to_have_text("SearXNG")
    service(page, "Tavily").click()
    expect(url).to_have_count(0)
    expect(page.get_by_text("搜尋的內容會傳送至 Tavily。")).to_be_visible()
    expect(now).to_have_text("SearXNG")
    page.get_by_label("API Key", exact=True).fill("tvly-half")
    page.goto(f"{server.url}/#settings/about")
    page.goto(f"{server.url}/#settings/search")
    expect(page.get_by_label("API Key", exact=True)).to_have_value("tvly-half")  # it waits
    page.locator(".savebar").get_by_role("button", name="捨棄變更").click()
    expect(url).to_have_value(SEARXNG)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == []
    assert saved(server) == ["", "searxng", False, SEARXNG]

    # Whoever clears the address keeps SearXNG as the choice: the service is always sent as well
    url.fill(" ")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", "config", {"search_service": "searxng", "searxng_base_url": ""})]
    expect(service(page, "SearXNG")).to_have_attribute("aria-checked", "true")


def test_tavily_from_the_key_to_a_search(make_server, open_page, searches) -> None:
    server = make_server(WATCHBOT_TAVILY_URL=f"{searches.url}/tavily")
    page = open_page(server, "settings/search")
    sent, key, test = requests_of(page), page.get_by_label("API Key", exact=True), page.get_by_role("button", name="測試搜尋")
    expect(pick(page, "網路搜尋").locator(".sub")).to_have_text("未設定")
    expect(service(page, "不使用")).to_have_attribute("aria-checked", "true")
    expect(page.locator(".group")).to_have_count(2)  # no form for no service

    service(page, "Tavily").click()
    expect(key).to_have_attribute("placeholder", "尚未設定")
    expect(key).to_have_attribute("type", "password")
    expect(page.get_by_role("link", name="官方網站")).to_have_attribute("href", "https://www.tavily.com")
    expect(test).to_be_disabled()
    expect(page.get_by_role("button", name="清除")).to_have_count(0)
    key.fill(f" {KEY} ")
    test.click()
    expect(page.get_by_text("找到 2 筆，例如「台北市 天氣 預報」")).to_be_visible()
    assert searches.asked[-1].key == f"Bearer {KEY}"
    assert saved(server)[:3] == ["", "none", False]  # a test saves nothing
    save(page)
    expect(key).to_have_attribute("placeholder", "已儲存")
    expect(key).to_have_value("")
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent[-1] == ("POST", "config", {"search_service": "tavily", "tavily_api_key": KEY})
    assert saved(server)[:3] == ["tavily", "tavily", True] and KEY not in page.content()
    expect(pick(page, "網路搜尋").locator(".sub")).to_have_text("Tavily")

    # The stored key is used when none is typed, and what was said about one key is not left there for the next
    searches.says = (401, {})
    test.click()
    expect(page.get_by_text("操作失敗：API Key 錯誤")).to_be_visible()
    assert searches.asked[-1].key == f"Bearer {KEY}"
    wrong = page.get_by_text("API Key 錯誤")
    key.fill("tvly-typed")
    expect(wrong).to_have_count(0)
    for otherwise in (lambda: page.locator(".savebar").get_by_role("button", name="捨棄變更").click(), lambda: service(page, "SearXNG").click()):
        test.click()
        expect(wrong).to_be_visible()
        otherwise()
        expect(wrong).to_have_count(0)
    expect(page.get_by_role("link", name="在 GitHub 查看")).to_have_attribute("href", "https://github.com/searxng/searxng")
    expect(page.get_by_text("SearXNG 須啟用 JSON 格式")).to_be_visible()
    service(page, "Tavily").click()
    test.click()
    expect(wrong).to_be_visible()

    sent.clear()
    page.get_by_role("button", name="清除").click()
    answer(page, "取消", says="清除後須重新輸入")
    assert sent == []
    page.get_by_role("button", name="清除").click()
    answer(page, "清除")
    expect(key).to_have_attribute("placeholder", "尚未設定")
    expect(key).to_have_value("")
    expect(wrong).to_have_count(0)
    assert sent == [("POST", "config", {"tavily_api_key": ""})]
    assert saved(server)[:3] == ["tavily", "tavily", False]


def test_an_answer_about_something_else_is_not_shown(server, open_page) -> None:
    server.api("/api/config", {"searxng_base_url": SEARXNG})
    page = open_page(server, "settings/search")
    waiting = held(page, "test-search")
    test, works = page.get_by_role("button", name="測試搜尋"), {"ok": True, "url": "", "latency_ms": 12.3, "count": 5, "sample_title": ""}
    with page.expect_request("**/api/test-search"):
        test.click()
    expect(page.get_by_role("button", name="正在測試…")).to_be_disabled()
    page.get_by_label("網址", exact=True).fill("http://192.168.1.21:8888")
    expect(test).to_be_enabled()  # nobody waits for the answer about the other address
    with page.expect_request("**/api/test-search") as second:
        test.click()
    assert second.value.post_data_json == {"search_service": "searxng", "tavily_api_key": "", "searxng_base_url": "http://192.168.1.21:8888"}
    answered(page, waiting[0], works)
    expect(page.get_by_role("button", name="正在測試…")).to_be_disabled()  # the newer one still runs
    expect(page.locator(".is-note")).to_have_count(0)
    waiting[1].fulfill(json=works)
    expect(page.locator(".is-note")).to_have_text("搜尋正常：12 毫秒，找到 5 筆")
    expect(test).to_be_enabled()


def test_the_buttons_do_not_wait_for_a_test_of_something_else(make_server, open_page) -> None:
    """A service that is away answers after six seconds, and until then the next one could be neither tested nor saved."""
    server = make_server(WATCHBOT_IN_CONTAINER="1")
    server.api("/api/config", {"tavily_api_key": KEY})
    page = open_page(server, "settings/search")
    searching, finding, sent = held(page, "test-search"), held(page, "find-searxng"), requests_of(page)
    test, url, bar = page.get_by_role("button", name="測試搜尋"), page.get_by_label("網址", exact=True), page.locator(".savebar").get_by_role("button")
    service(page, "SearXNG").click()
    with page.expect_request("**/api/find-searxng"):
        page.get_by_role("button", name="自動偵測").click()
    expect(page.get_by_role("button", name="正在偵測…")).to_be_disabled()
    expect(bar.first).to_be_disabled()
    url.fill(SEARXNG)
    expect(test).to_be_enabled()
    with page.expect_request("**/api/test-search"):
        test.click()
    service(page, "Tavily").click()
    expect(test).to_be_enabled()
    expect(page.get_by_role("button", name="清除")).to_be_enabled()
    for button in bar.all():
        expect(button).to_be_enabled()
    with page.expect_request("**/api/test-search"):
        test.click()
    answered(page, searching[0], {"ok": False, "error": "逾時"})
    answered(page, finding[0], {"ok": True, "url": "http://searxng:8080", "latency_ms": 500, "count": 3, "sample_title": ""})
    expect(page.get_by_role("button", name="正在測試…")).to_be_disabled()  # its own test still runs
    expect(page.locator(".is-note")).to_have_count(0)
    service(page, "SearXNG").click()
    expect(url).to_have_value(SEARXNG)
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent[-1] == ("POST", "config", {"search_service": "searxng", "searxng_base_url": SEARXNG})


def test_a_key_that_is_typed_while_the_stored_one_is_cleared_stays(server, open_page) -> None:
    server.api("/api/config", {"search_service": "tavily", "tavily_api_key": KEY})
    page = open_page(server, "settings/search")
    key, waiting = page.get_by_label("API Key", exact=True), held(page, "config")
    key.fill("tvly-old")
    page.get_by_role("button", name="清除").click()
    with page.expect_request("**/api/config"):
        answer(page, "清除", says="清除後須重新輸入")
    for name in ("清除", "測試搜尋", "儲存"):
        expect(page.get_by_role("button", name=name, exact=True)).to_be_disabled()
    key.fill("tvly-new")
    expect(page.get_by_role("button", name="儲存", exact=True)).to_be_disabled()  # it still runs
    waiting[0].continue_()
    toast(page, "已儲存")
    expect(key).to_have_value("tvly-new")
    expect(key).to_have_attribute("placeholder", "尚未設定")
    page.unroute("**/api/config")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert saved(server)[:3] == ["tavily", "tavily", True]

    key.fill("tvly-half")  # what was there before goes together with the stored one
    page.get_by_role("button", name="清除").click()
    answer(page, "清除")
    expect(key).to_have_attribute("placeholder", "尚未設定")
    expect(key).to_have_value("")
    expect(page.locator(".savebar")).to_be_hidden()


def test_only_what_belongs_to_the_chosen_service_is_saved(make_server, open_page, searches) -> None:
    """Half a key took the place of the stored one, and an emptied address that of the good one (C-40)."""
    server = make_server(WATCHBOT_TAVILY_URL=f"{searches.url}/tavily")
    server.api("/api/config", {"search_service": "tavily", "tavily_api_key": KEY, "searxng_base_url": SEARXNG})
    page = open_page(server, "settings/search")
    sent, bar = requests_of(page), page.locator(".savebar")
    key, url = page.get_by_label("API Key", exact=True), page.get_by_label("網址", exact=True)
    asked: list[str] = []
    page.on("dialog", lambda d: (asked.append(d.type), d.accept()))

    key.fill("tvly-half")
    service(page, "SearXNG").click()
    save(page)
    expect(bar).to_be_hidden()
    assert sent == [("POST", "config", {"search_service": "searxng"})]
    url.fill("")
    service(page, "Tavily").click()
    expect(key).to_have_value("")  # a key goes, as on the other pages
    save(page)
    expect(bar).to_be_hidden()
    assert sent[1:] == [("POST", "config", {"search_service": "tavily"})]
    assert saved(server) == ["tavily", "tavily", True, SEARXNG]
    page.get_by_role("button", name="測試搜尋").click()
    expect(page.get_by_text("搜尋正常")).to_be_visible()
    assert searches.asked[-1].key == f"Bearer {KEY}"

    # An address waits until its service is chosen again. Until then it is not called unsaved, because it would not be saved
    service(page, "SearXNG").click()
    expect(url).to_have_value("")
    url.fill("http://192.168.1.21:8888")
    service(page, "不使用").click()
    service(page, "SearXNG").click()
    expect(url).to_have_value("http://192.168.1.21:8888")
    service(page, "Tavily").click()
    expect(bar).to_be_hidden()
    page.reload()
    expect(key).to_be_visible()
    assert asked == []
    service(page, "SearXNG").click()
    expect(url).to_have_value(SEARXNG)
    url.fill("http://192.168.1.21:8888")
    service(page, "不使用").click()
    bar.get_by_role("button", name="捨棄變更").click()
    service(page, "SearXNG").click()
    expect(url).to_have_value(SEARXNG)  # discarding means all of it
    assert len(sent) == 3  # with the test


def test_a_service_that_is_chosen_in_another_window_does_not_take_the_typed_text_along(server, open_page) -> None:
    server.api("/api/config", {"search_service": "searxng", "searxng_base_url": SEARXNG})
    page = open_page(server, "settings/search")
    key, url, bar = page.get_by_label("API Key", exact=True), page.get_by_label("網址", exact=True), page.locator(".savebar")
    url.fill("http://192.168.1")
    expect(bar).to_be_visible()
    server.api("/api/config", {"search_service": "tavily"})
    expect(key).to_be_visible()
    expect(bar).to_be_hidden()
    key.fill("tvly-half")
    page.goto(f"{server.url}/#settings/about")
    expect(key).to_have_count(0)
    server.api("/api/config", {"search_service": "searxng"})
    expect(pick(page, "網路搜尋").locator(".sub")).to_have_text("SearXNG")
    page.goto(f"{server.url}/#settings/search")
    expect(url).to_have_value("http://192.168.1")
    save(page)
    expect(bar).to_be_hidden()
    assert saved(server) == ["searxng", "searxng", False, "http://192.168.1"]


def test_another_service_that_is_chosen_while_the_first_is_saved_keeps_to_itself(server, open_page) -> None:
    server.api("/api/config", {"search_service": "searxng", "searxng_base_url": "http://192.168.1.1:8888"})
    page = open_page(server, "settings/search")
    url, bar, waiting = page.get_by_label("網址", exact=True), page.locator(".savebar"), held(page, "config")
    url.fill(SEARXNG)
    with page.expect_request("**/api/config"):
        save(page)
    url.fill("http://192.168.1.1:8888")  # as it was
    service(page, "Tavily").click()
    answered(page, waiting[0])
    page.unroute("**/api/config")
    sent = requests_of(page)
    save(page)
    expect(bar).to_be_hidden()
    assert sent == [("POST", "config", {"search_service": "tavily"})]
    assert saved(server) == ["tavily", "tavily", False, SEARXNG]
    service(page, "SearXNG").click()
    expect(url).to_have_value("http://192.168.1.1:8888")  # what was typed last


def test_a_key_that_is_typed_while_another_choice_is_saved_stays(server, open_page) -> None:
    """The Gateway tells of what was saved before it answers. For that moment the page is at the saved service, and the key was dropped."""
    server.api("/api/config", {"search_service": "tavily", "tavily_api_key": KEY})
    page = open_page(server, "settings/search")
    key, waiting = page.get_by_label("API Key", exact=True), held(page, "config")
    service(page, "不使用").click()
    page.evaluate("import('/static/console/store.js').then(({ store }) => { window.its = store; })")
    with page.expect_request("**/api/config"):
        save(page)
    service(page, "Tavily").click()
    key.fill("tvly-new-and-good")
    answer_ = waiting[0].fetch()  # it is saved, and only the answer still waits
    page.wait_for_function("() => its.config.search_service === 'none'")
    a_moment(page)
    with page.expect_response("**/api/config") as response:
        waiting[0].fulfill(response=answer_)
    worked_with(page, response)
    expect(service(page, "Tavily")).to_have_attribute("aria-checked", "true")
    expect(key).to_have_value("tvly-new-and-good")


def test_an_address_that_is_typed_while_another_choice_is_saved_stays(server, open_page) -> None:
    """The one from before the other choice came back only when the save was over, and then over what was typed meanwhile."""
    server.api("/api/config", {"search_service": "searxng", "searxng_base_url": "http://192.168.1.1:8888"})
    page = open_page(server, "settings/search")
    url, waiting = page.get_by_label("網址", exact=True), held(page, "config")
    url.fill("http://192.168.1.2:8888")
    service(page, "不使用").click()
    with page.expect_request("**/api/config"):
        save(page)
    service(page, "SearXNG").click()
    expect(url).to_have_value("http://192.168.1.2:8888")  # at once
    url.fill(SEARXNG)
    a_moment(page)
    answered(page, waiting[0])
    expect(url).to_have_value(SEARXNG)
    assert saved(server)[3] == "http://192.168.1.1:8888"


def test_a_page_that_is_opened_again_knows_that_something_is_being_saved(server, open_page) -> None:
    """A second save could be started, and the end of the first one took away the key that was typed."""
    server.api("/api/config", {"search_service": "tavily", "tavily_api_key": KEY})
    page = open_page(server, "settings/search")
    key, waiting = page.get_by_label("API Key", exact=True), held(page, "config")
    service(page, "不使用").click()
    with page.expect_request("**/api/config"):
        save(page)
    page.evaluate("location.hash = '#settings/about'")
    expect(page.get_by_role("heading", name="關於", exact=True)).to_be_visible()
    page.evaluate("location.hash = '#settings/search'")
    service(page, "Tavily").click()
    key.fill("tvly-new-and-good")
    expect(page.locator(".savebar").get_by_role("button", name="儲存")).to_be_disabled()
    a_moment(page)
    answered(page, waiting[0])
    expect(key).to_have_value("tvly-new-and-good")
    expect(service(page, "Tavily")).to_have_attribute("aria-checked", "true")
    expect(page.locator(".savebar").get_by_role("button", name="儲存")).to_be_enabled()


def test_an_older_address_does_not_come_back_over_the_saved_one(server, open_page) -> None:
    page = open_page(server, "settings/search")
    url = page.get_by_label("網址", exact=True)
    service(page, "SearXNG").click()
    url.fill("http://192.168.1.1:8888")
    service(page, "Tavily").click()
    service(page, "SearXNG").click()
    expect(url).to_have_value("http://192.168.1.1:8888")
    url.fill(SEARXNG)
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    service(page, "Tavily").click()
    service(page, "SearXNG").click()
    expect(url).to_have_value(SEARXNG)


def test_what_could_not_be_saved_stays(server, open_page) -> None:
    page = open_page(server, "settings/search", allow=("status of 500",))
    page.route("**/api/config", lambda r: r.fulfill(status=500, json={"detail": "磁碟滿了"}))
    service(page, "SearXNG").click()
    page.get_by_label("網址", exact=True).fill(SEARXNG)
    save(page)
    toast(page, "操作失敗：磁碟滿了")
    expect(page.get_by_label("網址", exact=True)).to_have_value(SEARXNG)
    page.unroute("**/api/config")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert saved(server) == ["searxng", "searxng", False, SEARXNG]
    page.route("**/api/model-profiles/qwen", lambda r: r.fulfill(status=500, json={"detail": "磁碟滿了"}))
    choice(page, "Qwen").select_option("off")
    expect(choice(page, "Qwen")).to_have_value("searxng")
    page.goto(f"{server.url}/#settings/model/qwen")
    choice(page, "網路搜尋").select_option("off")
    expect(choice(page, "網路搜尋")).to_have_value("searxng")


def test_what_is_typed_while_it_is_being_saved_stays(server, open_page) -> None:
    server.api("/api/config", {"searxng_base_url": "http://192.168.1.1:8888"})
    page = open_page(server, "settings/search")
    url, waiting = page.get_by_label("網址", exact=True), held(page, "config")
    url.fill(SEARXNG)
    with page.expect_request("**/api/config"):
        save(page)
    url.fill("http://192.168.1.21:8888")
    waiting[0].continue_()
    toast(page, "已儲存")
    expect(url).to_have_value("http://192.168.1.21:8888")
    expect(page.locator(".savebar")).to_be_visible()
    assert saved(server)[3] == SEARXNG


def test_how_each_model_searches(server, open_page) -> None:
    live = {"llm_provider": "gemini", "voice_pipeline": "gemini_live", "llm_search_mode": "searxng"}
    for body in (
        {"id": "ds", "name": "深的", "llm_preset": "deepseek", "llm_model": "deepseek-chat", "llm_search_mode": "searxng"},
        {"id": "claude", "name": "貴的", "llm_provider": "anthropic", "llm_model": "claude-x"},
        {"id": "live", "name": "即時", "gemini_live_model": "a-live-model", "llm_model": "m", **live},
        {"id": "blank", "name": "空的", "llm_preset": "openai"},
        {"id": "muse", "name": "繆思", "llm_provider": "muse_bridge"},
    ):
        server.api("/api/model-profiles", body)
    page = open_page(server, "settings/search")
    off, own, paid = "關閉", "模型內建", "模型內建（付費）"
    rows = group(page, "各模型的搜尋方式").locator(".row")
    row = lambda name: rows.filter(has_text=name)  # noqa: E731
    names = ["Qwen", "深的", "貴的", "即時", "空的"]

    def use(**config: str) -> None:
        server.api("/api/config", config)

    def shown(now: str, lacks: str = "") -> None:
        """`now`: the service that is saved, or nothing. The stored ways are never changed by choosing one."""
        add = [now] if now else []
        expect(choice(page, "Qwen").locator("option")).to_have_text([off, *add])
        assert [ways(page, n) for n in names] == [
            ([off, *add], now or off), ([off, own, *add], now or off), ([off, paid, *add], paid), ([off, own], own), ([off, *add], off)]  # fmt: skip
        for n in names:
            expect(row(n).get_by_text(lacks or "尚未設定")).to_have_count(1 if lacks and n in names[:2] else 0)

    shown("")
    expect(row("繆思")).to_have_count(0)
    expect(row("空的")).to_contain_text("OpenAI・尚未選擇模型")
    expect(row("即時")).not_to_contain_text("尚未選擇模型")
    service(page, "Tavily").click()
    expect(page.get_by_label("API Key", exact=True)).to_be_visible()
    shown("")  # a choice is saved at once, and would mean the service that is saved
    save(page)
    shown("Tavily", "尚未設定 API Key")
    use(tavily_api_key=KEY)
    shown("Tavily")
    service(page, "SearXNG").click()
    shown("Tavily")
    use(search_service="searxng")
    shown("SearXNG", "尚未設定網址")
    use(searxng_base_url=SEARXNG)
    shown("SearXNG")
    use(search_service="none")
    shown("")
    assert [model(server, i)["llm_search_mode"] for i in ("ds", "live")] == ["searxng", "searxng"]

    # DeepSeek cannot use its own search together with tools, and then uses this one
    server.api("/api/model-profiles/ds", {"llm_search_mode": "native"})
    with_tools = row("深的").get_by_text("啟用工具時改用")
    expect(with_tools).to_have_count(0)
    use(search_service="tavily")
    expect(with_tools).to_have_text("啟用工具時改用 Tavily")
    expect(page.get_by_text("啟用工具時改用")).to_have_count(1)
    use(tavily_api_key="")
    expect(with_tools).to_have_count(0)

    sent = requests_of(page)
    choice(page, "空的").select_option("searxng")
    toast(page, "已儲存")
    with stored(page, "live", "off"):
        choice(page, "即時").select_option("off")
    expect(choice(page, "即時")).to_have_value("off")
    assert sent == [("POST", "model-profiles/blank", {"llm_search_mode": "searxng"}), ("POST", "model-profiles/live", {"llm_search_mode": "off"})]
    assert (model(server, "blank")["llm_search_mode"], model(server, "live")["llm_search_mode"]) == ("searxng", "off")

    # The last choice counts, also when the one before takes longer
    waiting: list = []
    page.route("**/api/model-profiles/claude", lambda r: waiting.append(r) if not waiting else r.continue_())
    with stored(page, "claude", "off"):
        with page.expect_request("**/api/model-profiles/claude"):
            choice(page, "貴的").select_option("searxng")
        choice(page, "貴的").select_option("off")
        a_moment(page)  # by now the other one would be there as well
        answered(page, waiting[0])
    expect(choice(page, "貴的")).to_have_value("off")
    assert model(server, "claude")["llm_search_mode"] == "off"


def test_the_page_of_a_model_says_what_is_missing(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "深的", "llm_preset": "deepseek", "llm_model": "deepseek-chat"})
    server.api("/api/model-profiles", {"id": "live", "name": "即時", "llm_provider": "gemini", "voice_pipeline": "gemini_live", "llm_search_mode": "searxng"})
    page = open_model(server, open_page, "qwen")
    menu, row = choice(page, "網路搜尋"), group(page, "回答方式").locator(".row").first
    expect(menu).to_have_value("off")  # nothing to search with, though "searxng" is stored
    assert model(server, "qwen")["resolved_search_mode"] == "searxng"
    expect(row.get_by_role("link")).to_have_text("設定搜尋服務")
    expect(page.get_by_text("SearXNG")).to_have_count(0)

    server.api("/api/config", {"search_service": "tavily"})
    expect(menu).to_have_value("searxng")
    expect(menu.locator("option")).to_have_text(["關閉", "Tavily"])
    expect(row.locator(".warn")).to_have_text("尚未設定 API Key")
    server.api("/api/config", {"search_service": "searxng"})
    expect(row.locator(".warn")).to_have_text("尚未設定網址")
    server.api("/api/config", {"searxng_base_url": SEARXNG})
    expect(row.locator(".warn")).to_have_count(0)
    menu.select_option("off")
    toast(page, "已儲存")
    server.api("/api/config", {"searxng_base_url": ""})
    expect(row.get_by_role("link")).to_have_text("變更搜尋服務")
    expect(row.locator(".warn")).to_have_count(0)  # it does not search

    # What the search of the model costs is said where that one is used
    page.goto(f"{server.url}/#settings/model/ds")
    expect(row).to_contain_text("由 DeepSeek 提供，不另計費")
    expect(row).not_to_contain_text("啟用工具時改用")  # SearXNG has no address
    server.api("/api/config", {"searxng_base_url": SEARXNG})
    expect(row).to_contain_text("啟用工具時改用 SearXNG")
    server.api("/api/config", {"searxng_base_url": ""})
    choice(page, "服務").select_option("anthropic")  # not saved yet
    expect(row).to_contain_text("由 Claude 提供，另行計費")
    expect(menu.locator("option")).to_have_text(["關閉", "模型內建（付費）", "SearXNG"])
    menu.select_option("searxng")
    expect(row).not_to_contain_text("計費")
    expect(row.locator(".warn")).to_have_text("尚未設定網址")
    assert model(server, "ds")["resolved_search_mode"] == "native"

    page.goto(f"{server.url}/#settings/model/live")
    expect(menu.locator("option")).to_have_text(["關閉", "模型內建"])
    expect(menu).to_have_value("native")
    expect(row.get_by_role("link")).to_have_count(0)  # it has no use for another service
    page.goto(f"{server.url}/#settings/model/qwen")
    row.get_by_role("link").click()
    expect(page.get_by_role("heading", name="網路搜尋")).to_be_visible()


def test_the_command_for_docker(server, make_server, open_page) -> None:
    command = "docker compose --profile searxng up -d"
    server.api("/api/config", {"search_service": "searxng"})
    page = open_page(server, "settings/search")
    expect(page.get_by_label("網址", exact=True)).to_be_visible()
    expect(page.get_by_text(command)).to_have_count(0)

    inside = make_server(WATCHBOT_IN_CONTAINER="1")
    page = open_page(inside, "settings/search", "phone")
    expect(page.get_by_text(command)).to_have_count(0)
    service(page, "SearXNG").tap()
    expect(page.get_by_text(command)).to_be_visible()
    expect(page.get_by_text("請在 Gateway 主機的 xingyu-watch 資料夾執行：")).to_be_visible()
    page.evaluate("() => { window.copied = []; Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (t) => { window.copied.push(t); } } }); }")
    page.get_by_role("button", name="複製").tap()
    toast(page, "已複製")
    assert page.evaluate("window.copied") == [command]
    find, url = page.get_by_role("button", name="自動偵測"), page.get_by_label("網址", exact=True)
    find.tap()
    expect(page.get_by_text("操作失敗：無法連線到此服務")).to_be_visible(timeout=15000)  # by the real one: nobody has that name here
    expect(url).to_have_value("")
    page.route("**/api/find-searxng", lambda r: r.fulfill(json={"ok": True, "url": "http://searxng:8080", "latency_ms": 500, "count": 3, "sample_title": ""}))
    find.tap()
    expect(url).to_have_value("http://searxng:8080")
    expect(page.get_by_text(command)).to_have_count(0)
    expect(page.get_by_text("搜尋正常：500 毫秒，找到 3 筆")).to_be_visible()
    assert saved(inside)[3] == ""  # only entered
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert saved(inside) == ["searxng", "searxng", False, "http://searxng:8080"]


def test_what_is_found_after_the_page_was_left_is_not_entered(make_server, open_page) -> None:
    """It wrote its address over the one that was typed when the page was opened again."""
    server = make_server(WATCHBOT_IN_CONTAINER="1")
    page = open_page(server, "settings/search")
    waiting = held(page, "find-searxng")
    service(page, "SearXNG").click()
    with page.expect_request("**/api/find-searxng"):
        page.get_by_role("button", name="自動偵測").click()
    page.goto(f"{server.url}/#settings/about")
    expect(page.get_by_role("heading", name="網路搜尋")).to_have_count(0)
    page.goto(f"{server.url}/#settings/search")
    url = page.get_by_label("網址", exact=True)
    url.fill(SEARXNG)
    answered(page, waiting[0], {"ok": True, "url": "http://searxng:8080", "latency_ms": 500, "count": 3, "sample_title": ""})
    expect(url).to_have_value(SEARXNG)


@pytest.mark.parametrize("language", ["zh-TW", "en"])
def test_everything_fits_on_a_phone(make_server, open_page, language) -> None:
    server = make_server(WATCHBOT_IN_CONTAINER="1", UI_LANGUAGE=language)
    server.api("/api/model-profiles", {"id": "long", "name": "W" * 24, "llm_provider": "anthropic"})
    page = open_page(server, "settings/search", "phone")
    outside = """() => [...document.querySelectorAll('.main *')].filter((e) => { const r = e.getBoundingClientRect(), a = (e.closest('.rows') || document.body).getBoundingClientRect(); return r.width && !e.closest('svg, .savebar') && (r.right > a.right + 1 || r.left < a.left - 1); }).map((e) => `${e.tagName}.${e.className}`)"""
    cut = "() => [...document.querySelectorAll('.main .row > .grow, .main .btn')].filter((e) => e.getBoundingClientRect().width && e.scrollWidth > e.clientWidth + 1).map((e) => e.textContent)"
    for width in (360, 390):
        page.set_viewport_size({"width": width, "height": 800})
        for name, key in (("Tavily", ""), ("Tavily", KEY), ("SearXNG", "")):
            server.api("/api/config", {"tavily_api_key": key})
            service(page, name).tap()
            expect(page.locator("#s-key" if name == "Tavily" else "#s-url")).to_be_visible()
            expect(page.locator(".main .btn.danger")).to_have_count(1 if key else 0)  # the page has heard of it
            assert (page.evaluate(outside), page.evaluate(cut), page.evaluate("document.documentElement.scrollWidth")) == ([], [], width), (width, name, key)

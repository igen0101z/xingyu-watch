"""The home page (C-24): three stars, one sentence, and at most one thing to do next."""
from __future__ import annotations

import json

import pytest

from .conftest import SIZES
from .fake_ai import FakeAI
from .test_new_console_models import a_moment, worked_with

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def answers_with(server, url: str, **more) -> None:
    server.api("/api/model-profiles/qwen", {"llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": url, "llm_model": "a-model", **more})


def speaks_with(server, url: str) -> None:
    server.api("/api/config", {"shared_voice_provider": "openai_audio", "shared_voice_asr_base_url": url, "shared_voice_asr_model": "ears", "shared_voice_tts_model": "mouth"})


def says(page, title: str) -> None:
    expect(page.locator(".night h1")).to_have_text(title)


def star(page, name: str):
    return page.locator(".trio a").filter(has=page.locator("b", has_text=name))


def test_from_the_first_visit_to_the_first_answer(server, ai, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "none", "omlx_llm_model": ""})
    server.api("/api/model-profiles/qwen", {"llm_model": ""})
    page = open_page(server, "")
    says(page, "歡迎使用星語")  # nobody to talk to yet, so it does not begin with an empty conversation
    assert page.url.endswith("/#home") and page.title() == "首頁・星語"
    expect(page.get_by_role("link", name="開始聊天")).to_have_count(0)
    expect(star(page, "語音")).to_contain_text("尚未設定")
    expect(page.locator(".home .group")).to_have_count(0)  # nothing was used yet, and nothing could be
    page.get_by_role("link", name="選擇模型").click()
    expect(page.get_by_role("heading", name="Qwen")).to_be_visible()

    answers_with(server, ai.url)
    page.get_by_role("link", name="返回首頁").click()  # stands above every page until the first answer
    says(page, "可以開始聊天")
    expect(star(page, "模型")).to_contain_text("正常")
    page.get_by_role("button", name="不使用語音").click()
    expect(page.get_by_role("heading", name="連接手錶")).to_be_visible()
    page.get_by_role("button", name="不使用手錶").click()
    says(page, "設定完成")
    expect(page.locator(".advice")).to_have_count(0)
    expect(page.locator(".night p")).to_have_text("目前角色：千問（中文）")
    expect(page.locator(".home .group")).to_have_count(0)
    config = server.api("/api/config")
    assert config["home_without_voice"] and config["home_without_watch"], "the Gateway knows it, not only this browser"

    page.get_by_role("link", name="開始聊天").click()
    page.get_by_placeholder("輸入訊息").fill("嗨")
    page.keyboard.press("Enter")
    expect(page.locator(".line").last).to_contain_text("散步")
    page.get_by_role("link", name="設定", exact=True).click()
    expect(page.get_by_role("heading", name="設定", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="返回首頁")).to_have_count(0)
    page.locator(".rail-top").click()
    expect(page.locator(".home .rows")).to_contain_text("1 次")
    page.locator(".home a.row").click()
    expect(page.get_by_role("heading", name="Qwen")).to_be_visible()

    # from now on it opens with the conversation
    expect(open_page(server, "").get_by_placeholder("輸入訊息")).to_be_visible()


def test_the_first_visit_goes_where_the_address_says(server, open_page) -> None:
    page = open_page(server, "memory")
    expect(page.get_by_role("link", name="返回首頁")).to_be_visible()
    page.wait_for_timeout(300)
    assert page.url.endswith("#memory")


def test_what_is_away_says_why_and_comes_back(server, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "none", "home_without_watch": True})
    brain, voice = FakeAI(), FakeAI()
    try:
        answers_with(server, brain.url)
        speaks_with(server, voice.url)
        page = open_page(server, "home")
        says(page, "設定完成")
        expect(page.locator(".thread.lit")).to_have_count(1)
        assert brain.recordings == [], "nobody was made to answer"

        voice.close()
        page.reload()
        says(page, "無法連線到語音服務")  # the first time as well: it was set up, and does not work
        expect(star(page, "語音")).to_contain_text("無法連線")
        expect(page.locator(".advice p")).to_have_text("無法連線到語音服務。請確認該電腦已開機，且程式正在執行。")
        expect(page.locator(".thread.bad")).to_have_count(2)
        server.api("/api/config", {"shared_voice_provider": "none", "home_without_voice": True})
        says(page, "設定完成")

    finally:
        brain.close()


def test_the_first_time_it_also_says_what_is_wrong(server, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "none", "omlx_llm_model": ""})
    server.api("/api/model-profiles/qwen", {"llm_model": ""})
    page = open_page(server, "home")
    says(page, "歡迎使用星語")
    answers_with(server, "http://127.0.0.1:1/v1")
    says(page, "無法連線到模型")
    expect(star(page, "模型")).to_contain_text("無法連線")
    expect(page.locator(".advice p")).to_contain_text("無法連線到對話模型")
    server.api("/api/model-profiles/qwen", {"llm_provider": "gemini", "llm_model": "gemini-of-today", "llm_api_key": ""})
    says(page, "模型尚未設定完成")  # it was chosen, and the key is missing
    expect(page.locator(".advice p")).to_contain_text("API Key")


def used(server, ai) -> None:
    """Somebody has been talked to here."""
    answers_with(server, ai.url)
    server.api("/api/send-text", {"text": "嗨", "source": "web"})
    for _ in range(100):
        if not server.api("/api/ready")["first_time"]:
            return
    raise AssertionError("no answer")


def test_a_model_that_is_away_can_be_asked_again(server, ai, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "none", "home_without_voice": True, "home_without_watch": True})
    used(server, ai)
    answers_with(server, ai.url, llm_model="another", name="家裡的電腦")
    page = open_page(server, "home")
    says(page, "無法連線到模型")
    expect(page.locator(".home .group h3")).to_have_text("今日用量")
    expect(page.get_by_role("link", name="開始聊天")).to_have_count(0)
    expect(page.locator(".advice h2")).to_have_text("無法連線到模型「家裡的電腦」")
    expect(page.locator(".advice p")).to_contain_text("主機上找不到模型「another」。")
    page.wait_for_timeout(500)  # it also asks shortly after the connection is there
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/api/ready") else None)
    page.get_by_role("button", name="重新檢查").click()
    expect(page.get_by_role("button", name="重新檢查")).to_be_enabled()
    assert len(asked) == 1
    answers_with(server, ai.url)  # the page notices by itself
    says(page, "設定完成")

    page.get_by_role("link", name="對話", exact=True).click()
    page.locator(".person-row").filter(has_text="哈基米").click()  # another character, another model
    expect(page.get_by_placeholder("輸入訊息")).to_be_visible()
    page.locator(".rail-top").click()
    says(page, "模型尚未設定完成")
    page.get_by_role("link", name="模型設定").click()
    expect(page.get_by_role("heading", name="Gemini", exact=True)).to_be_visible()


def test_a_check_that_fails_can_be_done_again(server, ai, open_page) -> None:
    """The window of the app can be open before the Gateway is ready. It went on saying that it was checking."""
    server.api("/api/config", {"shared_voice_provider": "none", "home_without_voice": True, "home_without_watch": True})
    used(server, ai)
    failing = lambda page: page.route("**/api/ready", lambda route: route.fulfill(status=500, body="Internal Server Error"))
    page = open_page(server, "home", allow=("status of 500",), first=failing)
    says(page, "無法檢查服務狀態")
    expect(star(page, "模型")).to_contain_text("無法檢查")
    expect(star(page, "語音")).to_contain_text("無法檢查")
    expect(page.locator(".advice p")).to_have_text("伺服器傳回錯誤（500）。")
    expect(page.locator(".advice .acts > *")).to_have_text(["重新檢查"])
    page.wait_for_timeout(500)  # it also asks shortly after the connection is there
    with page.expect_response("**/api/ready") as again:
        page.get_by_role("button", name="重新檢查").click()
    worked_with(page, again)
    expect(page.get_by_role("button", name="重新檢查")).to_be_enabled()
    says(page, "無法檢查服務狀態")
    expect(page.locator(".toasts p")).to_have_count(0)  # the page says why already
    page.unroute("**/api/ready")
    page.get_by_role("button", name="重新檢查").click()
    says(page, "設定完成")
    failing(page)  # what is known already stays
    with page.expect_response("**/api/ready") as again:
        server.api("/api/config", {"home_without_watch": False})
    worked_with(page, again)
    says(page, "可以開始聊天")


def test_a_check_by_hand_that_fails_says_so_beside_the_older_answer(server, ai, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "none", "home_without_voice": True, "home_without_watch": True})
    used(server, ai)
    answers_with(server, ai.url, llm_model="another")
    page = open_page(server, "home", allow=("status of 500",))
    says(page, "無法連線到模型")
    page.wait_for_timeout(500)  # it also asks shortly after the connection is there
    page.route("**/api/ready", lambda route: route.fulfill(status=500, body="Internal Server Error"))
    with page.expect_response("**/api/ready") as again:
        server.api("/api/config", {"home_without_watch": False})
    worked_with(page, again)
    says(page, "無法連線到模型")
    expect(page.locator(".toasts p")).to_have_count(0)  # nobody asked for it
    page.get_by_role("button", name="重新檢查").click()
    expect(page.locator(".toasts p")).to_have_text("操作失敗：伺服器傳回錯誤（500）")
    says(page, "無法連線到模型")
    expect(page.locator(".advice p")).to_contain_text("主機上找不到模型「another」。")

    # A good answer is all that was waited for: what fails later, nobody asked for
    page.unroute("**/api/ready")
    page.reload()
    says(page, "無法連線到模型")
    page.wait_for_timeout(500)
    with page.expect_response("**/api/ready") as again:
        page.get_by_role("button", name="重新檢查").click()
    worked_with(page, again)
    page.route("**/api/ready", lambda route: route.fulfill(status=500, body="Internal Server Error"))
    with page.expect_response("**/api/ready") as again:
        server.api("/api/config", {"home_without_watch": True})
    worked_with(page, again)
    expect(page.locator(".toasts p")).to_have_count(0)

    # Another check can begin before the answer is here, for example after a message about the voice service
    page.unroute("**/api/ready")
    page.reload()
    says(page, "無法連線到模型")
    page.wait_for_timeout(500)
    waiting: list = []
    page.route("**/api/ready", lambda route: waiting.append(route))
    with page.expect_request("**/api/ready"):
        page.get_by_role("button", name="重新檢查").click()
    with page.expect_request("**/api/ready"):
        server.api("/api/config", {"home_without_watch": False})
    a_moment(page)
    for route in waiting:
        route.fulfill(status=500, body="Internal Server Error")
    expect(page.locator(".toasts p")).to_have_text("操作失敗：伺服器傳回錯誤（500）")


def test_what_was_found_out_about_another_model_is_not_shown(server, ai, open_page) -> None:
    """The answer about the new one can take seconds. Until then nobody knows."""
    server.api("/api/config", {"shared_voice_provider": "none", "home_without_voice": True, "home_without_watch": True})
    used(server, ai)
    server.api("/api/model-profiles", {"id": "slow", "name": "很慢的電腦", "llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": "http://127.0.0.1:1/v1", "llm_model": "a-model"})
    page = open_page(server, "home")
    says(page, "設定完成")
    page.goto(f"{server.url}/#character/qianwen")
    page.get_by_label("對話模型").select_option("slow")
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("很慢的電腦")
    waiting = []
    page.route("**/api/ready", lambda route: waiting.append(route))
    page.locator(".rail-top").click()
    says(page, "正在檢查…")
    expect(star(page, "模型")).to_contain_text("很慢的電腦")
    expect(page.get_by_role("link", name="開始聊天")).to_have_count(0)
    page.wait_for_timeout(300)
    for route in waiting:
        route.continue_()
    page.unroute("**/api/ready")
    says(page, "無法連線到模型")


def test_a_model_with_a_voice_service_of_its_own_leads_to_its_own_page(server, ai, open_page) -> None:
    server.api("/api/config", {"shared_voice_provider": "none", "home_without_watch": True})
    used(server, ai)
    answers_with(server, ai.url, voice_pipeline="openai_audio", voice_base_url="http://127.0.0.1:1/v1", asr_model="ears", voice_tts_model="mouth")
    page = open_page(server, "home")
    says(page, "無法連線到語音服務")
    expect(star(page, "語音")).to_have_attribute("href", "#settings/model/qwen")
    page.get_by_role("link", name="語音設定").click()
    expect(page.get_by_role("heading", name="Qwen")).to_be_visible()


def test_the_stars_follow_what_happens_now(server, ai, open_page) -> None:
    speaks_with(server, ai.url)
    used(server, ai)
    page = open_page(server, "home")
    says(page, "可以開始聊天")
    tell = lambda message: page.evaluate("(m) => import('/static/console/store.js').then((s) => s.apply(m))", message)
    watch = {"id": "w", "name": "Galaxy Watch 8", "connected": True, "last_seen_at": 1798211000}
    tell({"type": "watches_updated", "rev": 10**15, "watches": [watch], "pairing": {"active": False}})
    tell({"type": "watch_status", "connected": True})
    says(page, "設定完成")
    expect(star(page, "手錶")).to_have_text("手錶Galaxy Watch 8・已連線")
    tell({"type": "watch_status", "connected": False})  # its app is closed most of the day
    says(page, "設定完成")
    expect(star(page, "手錶")).to_have_text("手錶Galaxy Watch 8・離線")
    tell({"type": "voice_service_status", "asr": "main", "tts": "offline"})  # she was asked to speak, and could not
    says(page, "無法連線到語音服務")


@pytest.mark.parametrize("size", SIZES)
def test_the_home_page_fits(server, ai, open_page, size) -> None:
    server.api("/api/profiles/qianwen", {"name": "超級無敵長名字千問測試一二三四五六七八九"})
    speaks_with(server, ai.url)
    used(server, ai)
    answers_with(server, ai.url, name="ABCDEFGHIJKLMNOPQRSTUVWX")
    page = open_page(server, "home", size=size)
    expect(star(page, "模型")).to_contain_text("正常")
    page.wait_for_timeout(200)
    boxes = page.locator(".night-top p, .trio a").evaluate_all("(all) => all.map((e) => e.getBoundingClientRect().toJSON())")
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            apart = a["right"] <= b["left"] + 1 or b["right"] <= a["left"] + 1 or a["bottom"] <= b["top"] + 1 or b["bottom"] <= a["top"] + 1
            assert apart, (a, b)
    assert page.evaluate("[...document.querySelectorAll('.home .main, .night')].every((e) => e.scrollWidth <= e.clientWidth)")
    assert page.evaluate("document.querySelector('.night').scrollHeight <= document.querySelector('.night').clientHeight"), "a star is cut off"
    expect(page.locator(".home a[href='#chat']:visible")).to_have_count(1)


def test_every_way_home(server, open_page) -> None:
    page = open_page(server)
    page.locator(".rail-top").click()
    expect(page.locator(".home")).to_be_visible()
    expect(page.locator(".rail-top")).to_have_attribute("aria-current", "page")

    tablet = open_page(server, size="tablet")  # the first tap shows what the icons mean
    tablet.locator(".rail-top").tap()
    tablet.wait_for_function("document.querySelector('.rail-in').offsetWidth === 190")
    assert tablet.url.endswith("#memory")
    tablet.locator(".rail-top").tap()
    expect(tablet.locator(".home")).to_be_visible()
    tablet.wait_for_function("document.querySelector('.rail-in').offsetWidth === 80")

    phone = open_page(server, "settings", size="phone")
    phone.locator(".tabs a").first.tap()
    expect(phone.locator(".home")).to_be_visible()
    expect(phone.locator(".tabs [aria-current]")).to_have_text("首頁")


def test_in_a_container_the_way_in_is_in_the_log(make_server, open_page) -> None:
    server = make_server(WATCHBOT_MAKE_FIRST_KEY="1", SHARED_VOICE_PROVIDER="none", OMLX_LLM_MODEL="")
    page = open_page(server, "")
    expect(page.locator(".door-card")).to_contain_text("docker compose logs watchbot-gateway")
    page.get_by_label("存取金鑰").fill(json.loads((server.data / "runtime_config.json").read_text(encoding="utf-8"))["watchbot_access_token"])
    page.get_by_role("button", name="登入").click()
    expect(page.get_by_role("heading", name="設定登入密碼")).to_be_visible()  # the key from the log is not for every day
    page.get_by_role("button", name="稍後設定").click()
    says(page, "歡迎使用星語")

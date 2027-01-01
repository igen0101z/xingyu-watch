"""Setting up for the first time: from another computer, in Docker, and the models for speech (C-60)."""
from __future__ import annotations

import json
import re

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


def test_without_a_key_another_computer_is_told_how_to_get_one(server, open_page) -> None:
    """Pages that were asking for something meanwhile were refused, and that looked like a key that has run out."""
    refused = {"status": 401, "content_type": "application/json", "body": json.dumps({"detail": "尚未設定存取金鑰", "auth_required": True, "token_configured": False})}

    def from_outside(page) -> None:
        page.route("**/api/**", lambda route: route.fulfill(**refused))
        page.route("**/api/auth/status", lambda route: route.fulfill(json={"auth_required": True, "authenticated": False, "token_configured": False, "password_set": False, "key_in_log": False}))

    page = open_page(server, "home", first=from_outside, allow=("401",))
    expect(page.get_by_role("button", name="重新整理")).to_be_visible()
    page.evaluate("import('/static/console/api.js').then((m) => m.api('/api/ready').catch(() => {}))")
    page.wait_for_timeout(300)
    expect(page.locator(".door input")).to_have_count(0)


def test_the_address_for_the_watch(make_server, open_page) -> None:
    page = open_page(make_server(), "settings/network")
    urls = lambda own, **here: page.evaluate("([own, here]) => import('/static/console/services.js').then((m) => m.watchUrls(own, here))", [own, here])  # noqa: E731
    home = ["ws://192.168.1.10:18765/ws/watch"]
    assert urls([], protocol="http:", hostname="192.168.1.10", port="19000") == ["ws://192.168.1.10:19000/ws/watch"]  # Docker, another port
    assert urls(home, protocol="http:", hostname="192.168.1.10", port="18765") == home
    assert urls(home, protocol="http:", hostname="192.168.1.11", port="") == ["ws://192.168.1.11:80/ws/watch", *home]
    for here in (("http:", "127.0.0.1", "18765"), ("http:", "localhost", "18765"), ("http:", "nas.local", "18765"), ("https:", "bot.example.com", ""), ("https:", "192.168.1.10", "8443")):
        assert urls(home, **dict(zip(("protocol", "hostname", "port"), here))) == home

    docker = make_server(WATCHBOT_IN_CONTAINER="1")
    page = open_page(docker, "settings/network")
    expect(page.get_by_text(f"192.168.1.10:{docker.port}")).to_be_visible()  # nobody there knows the address, and an address of the container would not work
    page.get_by_role("button", name="連接手錶").click()
    expect(page.locator(".pair-box")).to_contain_text(f"無法取得主機的內網 IP，請自行查詢，例如 192.168.1.10:{docker.port}")
    expect(page.locator(".pair-host, .is-url")).to_have_count(0)


def test_a_model_on_the_computer_that_runs_docker(make_server, open_page) -> None:
    """127.0.0.1 is the container there, and the page said that it was the host (C-75)."""
    for inside in (False, True):
        page = open_page(make_server(**({"WATCHBOT_IN_CONTAINER": "1"} if inside else {})), "settings/model/qwen")
        page.get_by_role("button", name="新增模型").click()
        new = page.get_by_role("dialog", name="新增模型")
        new.get_by_role("button", name="Ollama").click()
        address = new.get_by_label("網址")
        expect(address).to_have_value(f"http://{'host.docker.internal' if inside else '127.0.0.1'}:11434/v1")
        expect(new).to_contain_text("host.docker.internal 代表執行 Docker 的主機。" if inside else "127.0.0.1 代表 Gateway 主機。")
        address.fill("http://127.0.0.1:11434/v1")
        expect(new).to_contain_text("請改為 host.docker.internal。" if inside else "127.0.0.1 代表 Gateway 主機。")
        address.fill("http://192.168.1.20:11434/v1")
        expect(new).to_contain_text("若無法連線，請確認該電腦已開機")
        new.get_by_role("button", name="DeepSeek").click()
        expect(address).to_have_value("https://api.deepseek.com/v1")


def test_the_shared_omlx_on_the_computer_that_runs_docker(make_server, open_page) -> None:
    """In Docker it was looked for in the container, and the pages of the models did not say so."""
    before = "http://127.0.0.1:8000/v1"  # kept by an installation from before
    for env, usual, wrong in (({}, before, ()), ({"WATCHBOT_IN_CONTAINER": "1"}, "http://host.docker.internal:8000/v1", (before,)), ({"WATCHBOT_IN_CONTAINER": "1", "OMLX_BASE_URL": before}, before, ("", before))):
        page = open_page(make_server(**env), "settings/voice")
        expect(page.get_by_label("oMLX 網址")).to_have_value(usual)
        page.evaluate("location.hash = '#settings/model/qwen'")
        page.get_by_role("button", name="新增模型").click()
        new = page.get_by_role("dialog", name="新增模型")
        new.get_by_role("button", name="oMLX").click()
        for place in (new, page.locator("section.group").filter(has=page.get_by_role("heading", name="連線"))):
            expect(place.get_by_label("網址")).to_have_value("")  # the shared one
            for address in ("", before, "http://host.docker.internal:8000/v1", "http://192.168.1.20:8000/v1"):
                place.get_by_label("網址").fill(address)
                if address in wrong:
                    expect(place).to_contain_text("127.0.0.1 在 Docker 中代表容器本身。")
                else:
                    expect(place).not_to_contain_text(re.compile("代表|若無法連線"))
            if place is new:
                new.get_by_role("button", name="取消").click()


def test_the_page_and_the_gateway_agree_on_who_gets_a_key(server, open_page) -> None:
    """Or the page says that a key is kept, and it is gone after saving; or the other way round."""
    from app.model_profiles import ModelProfileManager

    page = open_page(server, "chat")
    hosts = ["192.168.1.10:8000", "nas", "nas.local/v1", "nas.lan.", "localhost:11434", "host.docker.internal:11434", "team.internal", "team.internal.", "api.example.com", "[::1]:8000"]
    for service in ("openai_compat", "anthropic"):
        for url in [f"{scheme}{host}" for host in hosts for scheme in ("", "http://", "https://")]:
            here = page.evaluate("([url, service]) => import('/static/console/services.js').then((m) => m.originOf(url, service))", [url, service]).replace("[", "").replace("]", "")
            there = ModelProfileManager._llm_key_home(service, url)
            assert there.startswith(here) and there[len(here):] in ("", ":80", ":443"), (service, url, here, there)


def test_models_for_speech_can_be_chosen_at_openai_and_with_one_key(server, open_page) -> None:
    asked: list[dict] = []

    def answer(route) -> None:
        asked.append(route.request.post_data_json)
        route.fulfill(json={"ok": True, "models": [{"id": "speech-of-today", "label": "speech-of-today", "category": "tts"}]})

    page = open_page(server, "settings/voice", first=lambda page: page.route("**/api/models/discover", answer))
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name="共用語音服務"))

    def choose(which: str) -> tuple[str, str]:
        card.locator(".row").filter(has=page.get_by_text(which, exact=True)).get_by_role("button", name="選擇").click()
        page.get_by_role("dialog").get_by_text("speech-of-today").first.click()
        return asked[-1]["base_url"], asked[-1]["api_key"]

    card.get_by_label(re.compile("服務類型")).select_option("openai_audio")
    card.get_by_label("辨識 API Key（選填）").fill("sk-typed")
    assert choose("辨識模型名稱") == ("https://api.openai.com/v1", "sk-typed")
    assert choose("合成模型名稱") == ("https://api.openai.com/v1", "sk-typed")
    card.get_by_label("辨識伺服器網址").fill("http://10.0.0.5:9000/v1")
    assert choose("合成模型名稱") == ("http://10.0.0.5:9000/v1", "")  # it was typed for OpenAI (C-66)
    card.get_by_label("辨識 API Key（選填）").fill("sk-typed")
    assert choose("合成模型名稱") == ("http://10.0.0.5:9000/v1", "sk-typed")
    card.get_by_label("合成伺服器網址").fill("http://10.0.0.6:9000/v1")
    assert choose("合成模型名稱") == ("http://10.0.0.6:9000/v1", "")  # not the key of another computer

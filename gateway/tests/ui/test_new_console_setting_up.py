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

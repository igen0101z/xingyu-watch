"""Signing in with a password of one's own (C-27)."""
from __future__ import annotations

import json

import pytest

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect
KEY = "the-long-and-random-key-of-the-gateway"
REFUSED = ("status of 401", "status of 429", "status of 400")


@pytest.fixture
def server(make_server):
    return make_server(WATCHBOT_ACCESS_TOKEN=KEY, SHARED_VOICE_PROVIDER="none")


def sign_in(page, word: str) -> None:
    page.locator(".door-card input").fill(word)
    page.get_by_role("button", name="登入").click()


def choose(page, one: str, two: str) -> None:
    page.get_by_label("新密碼").fill(one)
    page.get_by_label("確認密碼").fill(two)
    page.locator(".new-password").get_by_role("button", name="設定密碼").click()


def test_from_the_key_to_a_password_of_ones_own(server, open_page) -> None:
    page = open_page(server, "settings/network", allow=REFUSED)
    expect(page.get_by_text("每台裝置只需登入一次")).to_be_visible()
    sign_in(page, "no idea")
    expect(page.get_by_role("alert")).to_have_text("金鑰錯誤")
    sign_in(page, KEY)
    row = page.locator(".row").filter(has_text="登入密碼")
    expect(row).to_contain_text("尚未設定")
    other = open_page(server, "memory", allow=REFUSED)
    sign_in(other, KEY)
    expect(other.locator(".list h1")).to_have_text("記憶")

    row.get_by_role("button", name="設定密碼").click()
    choose(page, "三隻貓 on the roof", "三隻貓 on the rood")
    expect(page.get_by_role("alert")).to_have_text("兩次輸入的密碼不一致")
    choose(page, "12345678", "12345678")
    expect(page.get_by_role("alert")).to_contain_text("至少需要 12 位數")
    choose(page, "三隻貓 on the roof", "三隻貓 on the roof")
    expect(page.locator(".toasts")).to_contain_text("已設定密碼")
    expect(row).to_contain_text("已設定")

    # the other page is outside now, and this one goes on
    expect(other.get_by_label("密碼")).to_be_visible()
    sign_in(other, "三隻貓 on the rug")
    expect(other.get_by_role("alert")).to_have_text("密碼錯誤")
    sign_in(other, "三隻貓 on the roof")
    expect(other.locator(".list h1")).to_have_text("記憶")
    page.wait_for_timeout(900)
    expect(page.locator(".door")).to_have_count(0)
    expect(page.locator(".bar", has_text="連線中斷")).to_have_count(0)
    page.reload()
    expect(row).to_contain_text("已設定")

    row.get_by_role("button", name="移除").click()
    page.get_by_role("dialog").get_by_role("button", name="移除").click()
    expect(row).to_contain_text("尚未設定")
    expect(other.get_by_label("存取金鑰")).to_be_visible()


def test_guessing_has_to_wait(server, open_page) -> None:
    page = open_page(server, "", allow=REFUSED)
    for n in range(5):
        sign_in(page, f"guess {n}")
        expect(page.get_by_role("button", name="登入")).to_be_enabled()
    sign_in(page, "one more guess")
    expect(page.get_by_role("alert")).to_contain_text("嘗試次數過多")
    expect(page.locator(".door")).to_be_visible()
    sign_in(page, KEY)  # nobody guesses the key, so whoever has it does not wait
    expect(page.locator(".door")).to_have_count(0)


@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_the_first_visit_ends_with_a_password(make_server, open_page, size) -> None:
    server = make_server(WATCHBOT_MAKE_FIRST_KEY="1", SHARED_VOICE_PROVIDER="none", OMLX_LLM_MODEL="")
    page = open_page(server, "", size=size, allow=REFUSED)
    expect(page.locator(".door-card")).to_contain_text("docker compose logs")
    sign_in(page, json.loads((server.data / "runtime_config.json").read_text(encoding="utf-8"))["watchbot_access_token"])
    choose(page, "我家的貓叫小花", "我家的貓叫小花")
    expect(page.get_by_role("alert")).to_contain_text("至少需要 8 個字元")
    choose(page, "我家的貓叫做小花", "我家的貓叫做小花")
    # Windows takes two seconds to say that nothing answers at an address, and the page asks twice: 4.9 seconds in all
    expect(page.get_by_role("heading", name="歡迎使用星語")).to_be_visible(timeout=20000)
    again = open_page(server, "", size=size, allow=REFUSED)
    expect(again.locator(".door-card")).not_to_contain_text("docker")
    sign_in(again, "我家的貓叫做小花")
    expect(again.get_by_role("heading", name="歡迎使用星語")).to_be_visible(timeout=20000)

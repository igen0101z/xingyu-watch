"""Browser tests for C-23: a character chooses her drawing, and the workshop lists drawings instead of characters."""
from __future__ import annotations

import io
import shutil
import time

import httpx
import pytest
from art_source import put_drawing
from PIL import Image

from .conftest import SIZES
from .test_new_console_character import answer, character, group, requests_of, toast

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect


def png(color) -> bytes:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (32, 32), color), (16, 16))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


LAYERS = [("00_body.png", png((90, 150, 255, 255))), ("01_face.png", png((255, 200, 120, 255)))]


def add(server, name: str) -> str:
    r = httpx.post(f"{server.url}/api/rigs", data={"name": name}, files=[("files", (n, data, "image/png")) for n, data in LAYERS], trust_env=False)
    assert r.status_code == 200, r.text
    return r.json()["rig"]["avatar_id"]


def studio_of(page):
    return page.frame_locator(".studio iframe")


def test_a_character_chooses_her_drawing_by_the_faces(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, "character/gemini")
    sent = requests_of(page)
    row, now = group(page, "使用設定").locator(".row").filter(has_text="立繪"), page.get_by_role("button", name="選擇立繪")
    expect(now).to_have_text("哈不使用立繪")  # none yet: the first letter of her name
    now.click()
    box = page.get_by_role("dialog", name="選擇立繪")
    choices = box.locator(".rig-pick button")
    expect(choices).to_have_text(["千問", "冬天的衣服", "哈不使用立繪".removeprefix("哈")])
    expect(box.locator("[aria-pressed=true]")).to_have_text("不使用立繪")
    choices.nth(1).click()
    toast(page, "已儲存")
    expect(box).to_have_count(0)
    expect(now).to_have_text("冬天的衣服")
    for face in (now, page.locator(".who-head"), page.locator(".side .pick[aria-current]")):
        expect(face.locator(".face img")).to_have_attribute("src", f"/api/rigs/{winter}/face.webp?v={server.api('/api/rigs')['rigs'][winter]['version']}")
    assert sent == [("POST", "profiles/gemini", {"avatar_id": winter})]
    expect(row.get_by_role("link", name="調整與匯入")).to_have_attribute("href", f"#rig/{winter}")

    sent.clear()
    now.click()  # the same again changes nothing
    choices.nth(1).click()
    expect(box).to_have_count(0)
    now.click()
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    assert sent == []
    now.click()
    box.get_by_role("button", name="不使用立繪").click()
    expect(now).to_have_text("哈不使用立繪")
    assert character(server, "gemini")["avatar_id"] == "none"


def test_a_new_character_can_start_with_a_drawing(server, open_page) -> None:
    page = open_page(server, "character/qianwen")
    page.get_by_role("button", name="新增角色").click()
    new = page.get_by_role("dialog", name="新增角色")
    new.get_by_label("名稱").fill("小雪")
    drawing = new.locator(".rig-now")
    expect(drawing).to_have_text("小不使用立繪")
    drawing.click()
    pick = page.get_by_role("dialog", name="選擇立繪")
    pick.get_by_role("button", name="千問").click()
    expect(pick).to_have_count(0)
    expect(new).to_be_visible()  # only the one on top was closed
    expect(new.get_by_label("名稱")).to_have_value("小雪")
    expect(drawing).to_have_text("千問")
    new.get_by_role("button", name="建立").click()
    toast(page, "已建立「小雪」")
    expect(page.locator(".main h2")).to_contain_text("小雪")
    expect(page.locator(".who-head .face img")).to_be_visible()
    assert sorted(server.api("/api/rigs")["rigs"]["qianwen"]["used_by"])[0] == "qianwen" and len(server.api("/api/rigs")["rigs"]["qianwen"]["used_by"]) == 2


def test_the_workshop_opens_with_the_drawing_that_was_asked_for(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    server.api("/api/profiles/gemini", {"avatar_id": winter})
    page = open_page(server, "rig")
    studio = studio_of(page)
    expect(studio.locator(".who-now")).to_contain_text("千問使用中：千問")  # the one of whoever is in use
    page.goto(f"{server.url}/#character/gemini")
    page.get_by_role("link", name="調整與匯入").click()
    expect(studio.locator(".who-now")).to_contain_text("冬天的衣服使用中：哈基米")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    studio.locator(".who-now").click()
    studio.get_by_role("option", name="千問").click()
    expect(studio.locator(".who-now")).to_contain_text("使用中：千問")
    page.goto(f"{server.url}/#memory")
    page.goto(f"{server.url}/#rig")  # coming back leaves on the table what was there
    page.wait_for_timeout(400)
    expect(studio.locator(".who-now")).to_contain_text("使用中：千問")
    page.goto(f"{server.url}/#rig/{winter}")  # a fresh page as well
    page.reload()
    expect(studio.locator(".who-now")).to_be_visible()


def test_adding_a_drawing(server, open_page) -> None:
    page = open_page(server, "rig", allow=("Failed to load resource",))
    studio = studio_of(page)
    studio.locator(".who-now").click()
    studio.get_by_role("button", name="新增立繪").click()
    box = studio.get_by_role("dialog", name="新增立繪")
    go, wrong = box.get_by_role("button", name="匯入", exact=True), box.get_by_role("alert")
    go.click()
    expect(wrong).to_have_text("請輸入名稱")
    box.get_by_label("名稱").fill("  冬天的   衣服 ")
    go.click()
    expect(wrong).to_have_text("請選擇檔案")
    box.locator("input[type=file]").set_input_files([{"name": "x.psd", "mimeType": "application/octet-stream", "buffer": b"nothing"}])
    expect(box.locator(".drop-zone b")).to_have_text("x.psd")
    go.click()
    expect(wrong).to_contain_text("匯入失敗")
    box.locator("input[type=file]").set_input_files([{"name": n, "mimeType": "image/png", "buffer": data} for n, data in LAYERS])
    expect(box.locator(".drop-zone b")).to_have_text("2 個檔案")
    go.click()
    expect(box).to_have_count(0)
    expect(studio.locator(".who-now")).to_contain_text("冬天的 衣服尚無角色使用")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    expect(studio.locator("#btnDeleteRig")).to_be_visible()
    found = server.api("/api/rigs")["rigs"]
    assert sorted(r["name"] for r in found.values()) == ["冬天的 衣服", "千問"]


def test_another_name(server, open_page) -> None:
    page = open_page(server, "rig/" + add(server, "冬天的衣服"))
    studio = studio_of(page)
    expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
    studio.get_by_role("button", name="重新命名").click()
    box = studio.get_by_role("dialog", name="重新命名")
    expect(box.get_by_label("名稱")).to_have_value("冬天的衣服")
    box.get_by_label("名稱").fill(" ")
    box.get_by_role("button", name="儲存").click()
    expect(box.get_by_role("alert")).to_have_text("請輸入名稱")
    box.get_by_label("名稱").fill("<b>雪地</b>")
    box.get_by_label("名稱").press("Enter")
    expect(box).to_have_count(0)
    expect(studio.locator(".who-now b")).to_have_text("<b>雪地</b>")
    page.goto(f"{server.url}/#character/gemini")
    page.get_by_role("button", name="選擇立繪").click()
    expect(page.locator(".rig-pick")).to_contain_text("<b>雪地</b>")  # the rest of the console knows it at once


def test_removing_a_drawing_says_first_who_uses_it(server, open_page) -> None:
    winter, spare = add(server, "冬天的衣服"), add(server, "備用的")
    server.api("/api/profiles/gemini", {"avatar_id": winter})
    server.api("/api/profiles", {"id": "snow", "name": "小雪", "avatar_id": winter})
    page = open_page(server, f"rig/{winter}", allow=("Failed to load resource",))
    studio = studio_of(page)
    remove = studio.locator("#btnDeleteRig")
    remove.click()
    box = studio.get_by_role("dialog", name="確定要刪除立繪「冬天的衣服」嗎？")
    expect(box.locator(".who-uses")).to_have_text("2 個角色使用中，將改為「不使用立繪」")
    expect(box.get_by_role("listitem").locator("> b")).to_have_text(["哈基米", "小雪"])
    expect(box.locator("li").first.locator(".face").last).to_have_text("哈")
    assert studio.locator(":focus").inner_text() == "取消"  # Enter by mistake removes nothing
    box.get_by_role("button", name="取消").click()
    expect(box).to_have_count(0)
    assert winter in server.api("/api/rigs")["rigs"]

    page.route(f"**/api/rigs/{winter}", lambda r: r.fulfill(status=500, content_type="application/json", body='{"detail": "刪除失敗，請再試一次"}') if r.request.method == "DELETE" else r.continue_())
    remove.click()
    box.get_by_role("button", name="刪除", exact=True).click()
    expect(box.get_by_role("alert")).to_have_text("刪除失敗，請再試一次")
    page.unroute(f"**/api/rigs/{winter}")

    def late(route) -> None:  # every window has heard that it is gone before this one gets its answer
        if route.request.method != "DELETE":
            return route.continue_()
        answered = route.fetch()
        time.sleep(1)
        route.fulfill(response=answered)

    page.route(f"**/api/rigs/{winter}", late)
    box.get_by_role("button", name="刪除", exact=True).click()
    expect(box).to_have_count(0)
    expect(studio.locator(".toast")).to_have_text("已刪除「冬天的衣服」")
    expect(studio.locator(".who-now b")).to_have_text("千問")
    assert {character(server, p)["avatar_id"] for p in ("gemini", "snow")} == {"none"}

    studio.locator(".who-now").click()
    studio.get_by_role("option", name="備用的").click()
    remove.click()
    box = studio.get_by_role("dialog", name="確定要刪除立繪「備用的」嗎？")
    expect(box).to_contain_text("尚無角色使用。")
    box.get_by_role("button", name="刪除", exact=True).click()
    expect(studio.locator(".who-now b")).to_have_text("千問")
    assert spare not in server.api("/api/rigs")["rigs"]


def test_a_drawing_that_is_removed_elsewhere_leaves_the_table(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("status of 404",))  # its pictures may still be on their way
    studio = studio_of(page)
    expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
    server.api(f"/api/rigs/{winter}", method="DELETE")
    expect(studio.locator(".who-now b")).to_have_text("千問")
    layers = server.api("/api/rigs")["rigs"]["qianwen"]["layer_count"]
    expect(studio.locator("#importStatus")).to_contain_text(f"{layers} 個圖層")


def test_without_any_drawing(server, open_page) -> None:
    server.stop()
    shutil.rmtree(server.data / "rigs")
    server.start()
    page = open_page(server, "rig")
    studio = studio_of(page)
    expect(studio.get_by_text("尚無立繪")).to_be_visible()
    expect(studio.get_by_text("重新匯入")).to_be_hidden()
    studio.get_by_role("button", name="新增立繪").click()
    expect(studio.get_by_role("dialog", name="新增立繪")).to_be_visible()
    page.goto(f"{server.url}/#character/qianwen")
    page.get_by_role("button", name="選擇立繪").click()
    expect(page.locator(".rig-pick button")).to_have_text(["不使用立繪"])


@pytest.mark.parametrize("size", SIZES)
def test_everything_fits(server, open_page, size) -> None:
    long = "名字很長很長的一份立繪一二三四五六七八九十"
    winter = add(server, long)
    for n in range(9):
        put_drawing(server.data / "rigs", f"more{n}")
        server.api("/api/profiles", {"id": f"c{n}", "name": f"名字很長的角色一二三四五六七{n}", "avatar_id": winter})
    page = open_page(server, "character/c0", size=size)
    page.get_by_role("button", name="選擇立繪").click()
    box = page.get_by_role("dialog", name="選擇立繪")
    fits = "e => { const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight && e.scrollWidth <= e.clientWidth; }"
    assert box.evaluate(fits)
    box.get_by_role("button", name="不使用立繪").scroll_into_view_if_needed()
    page.keyboard.press("Escape")
    row = page.get_by_role("button", name="選擇立繪").bounding_box()
    assert row["x"] + row["width"] <= SIZES[size][0]

    page.goto(f"{server.url}/#rig/{winter}")
    studio = studio_of(page)
    expect(studio.locator(".who-now b")).to_have_text(long)
    frame = page.frames[1]
    assert frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    remove = studio.locator("#btnDeleteRig")
    remove.scroll_into_view_if_needed()
    remove.click()
    box = studio.get_by_role("dialog")
    assert box.evaluate(fits)
    people = box.locator(".is-people")
    assert people.evaluate("e => e.scrollHeight > e.clientHeight && e.scrollWidth <= e.clientWidth")
    cut = people.evaluate("e => { const b = e.getBoundingClientRect().bottom; return [...e.children].some((li) => { const r = li.getBoundingClientRect(); return r.top < b - 8 && r.bottom > b + 8; }); }")
    assert cut  # half of a row: there are more below


# ---------------- What Gemini found on 12/26 ----------------


def test_what_was_not_saved_is_not_lost_without_a_word(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("status of 404",))
    studio = studio_of(page)
    now, size = studio.locator(".who-now b"), studio.locator("#slScale")
    question = studio.get_by_role("dialog", name="有未儲存的變更")
    expect(now).to_have_text("冬天的衣服")
    expect(studio.locator("#importStatus")).to_contain_text("圖層")

    def go_to(name: str) -> None:
        studio.locator(".who-now").click()
        studio.locator(".who-rows button").filter(has_text=name).click()

    go_to("千問")  # nothing was changed: no question
    expect(now).to_have_text("千問")
    go_to("冬天的衣服")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")

    size.fill("2.5")
    go_to("冬天的衣服")  # the one that is already there
    expect(size).to_have_value("2.5")
    go_to("千問")
    question.get_by_role("button", name="取消").click()
    expect(question).to_have_count(0)  # while it is open, another choice is not listened to
    expect(now).to_have_text("冬天的衣服")
    expect(size).to_have_value("2.5")
    page.evaluate("location.hash = '#rig/qianwen'")  # the same from the page of a character
    question.get_by_role("button", name="儲存", exact=True).click()
    expect(now).to_have_text("千問")
    assert httpx.get(f"{server.url}/api/rigs/{winter}", trust_env=False).json()["rig"]["framing"]["scale"] == 2.5

    go_to("冬天的衣服")
    expect(size).to_have_value("2.5")
    size.fill("1.2")
    go_to("千問")
    question.get_by_role("button", name="不儲存").click()
    expect(now).to_have_text("千問")
    go_to("冬天的衣服")
    expect(size).to_have_value("2.5")
    size.fill("1.4")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(f"/api/rigs/{winter}")):  # the message can still be the one of the first time
        studio.get_by_role("button", name="儲存並同步到手錶").click()
    expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
    go_to("千問")  # saved: no question
    expect(now).to_have_text("千問")


def test_another_name_shows_everywhere(server, open_page) -> None:
    studio = studio_of(open_page(server, f"rig/{add(server, '冬天的衣服')}"))
    expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
    studio.get_by_role("button", name="重新命名").click()
    studio.get_by_role("dialog").locator("input").fill("夏天的洋裝")
    studio.get_by_role("dialog").get_by_role("button", name="儲存").click()
    expect(studio.locator(".who-now b")).to_have_text("夏天的洋裝")
    expect(studio.locator(".who-now b")).to_have_text("夏天的洋裝")


def test_the_question_before_removing_stays_true(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("status of 404",))
    studio = studio_of(page)
    studio.locator("#btnDeleteRig").click()
    box = studio.get_by_role("dialog")
    expect(box).to_contain_text("尚無角色使用。")
    server.api("/api/profiles/gemini", {"avatar_id": winter})  # in another window
    expect(box.locator(".is-people li")).to_have_text(["哈基米哈"])
    # and when the news of it has not arrived yet, removing asks once more
    studio.locator("body").evaluate("() => { window.postMessage = () => {}; }")
    server.api("/api/profiles/qianwen", {"avatar_id": winter})
    remove = box.get_by_role("button", name="刪除", exact=True)
    remove.click()
    expect(box).to_contain_text("使用情況已變更，請重新確認")
    expect(box.locator(".is-people li")).to_have_count(2)
    assert winter in server.api("/api/rigs")["rigs"]
    remove.click()
    expect(studio.locator("#toastBanner")).to_contain_text("已刪除「冬天的衣服」")
    assert {p["avatar_id"] for p in server.api("/api/profiles")["profiles"] if p["id"] in ("gemini", "qianwen")} == {"none"}


def test_an_import_without_an_answer_says_so(server, open_page) -> None:
    page = open_page(server, f"rig/{add(server, '冬天的衣服')}", allow=("ERR_FAILED", "status of 502"))
    studio = studio_of(page)
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")
    files = [{"name": n, "mimeType": "image/png", "buffer": data} for n, data in LAYERS]
    page.route("**/import", lambda r: r.abort())
    again = studio.get_by_role("dialog").get_by_role("button", name="重新匯入")
    studio.locator("#fileInput").set_input_files(files)
    again.click()
    expect(studio.locator("#importStatus")).to_have_text("無法連線到 Gateway，請再試一次")
    page.unroute("**/import")
    page.route("**/import", lambda r: r.fulfill(status=502, body="<html>"))
    studio.locator("#fileInput").set_input_files(files)
    again.click()
    expect(studio.locator("#importStatus")).to_have_text("匯入失敗")

"""Browser tests for C-23: a character chooses her drawing, and the workshop lists drawings instead of characters."""
from __future__ import annotations

import io
import json
import shutil

import httpx
import pytest
from art_source import REAL, archive, drawings_of, put_drawing, serve
from PIL import Image

from .conftest import GATEWAY, SIZES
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


def go_to(studio, name: str) -> None:
    studio.locator(".who-now").click()
    studio.locator(".who-rows button").filter(has_text=name).click()


def settled(page) -> None:
    """The workshop has dealt with every answer that came until now: what it asks for later is answered later."""
    page.frames[1].evaluate("() => fetch('/api/health').then((r) => r.json()).then(() => new Promise((done) => setTimeout(done)))")


def count_pictures(page) -> None:
    page.add_init_script("""window.drawn = 0; const real = WebGLRenderingContext.prototype.texImage2D;
        WebGLRenderingContext.prototype.texImage2D = function (...a) { drawn += 1; return real.apply(this, a); };""")


def all_pictures(page, layers: int) -> None:
    page.frames[1].wait_for_function("(layers) => drawn === layers", arg=layers)


def unsaved(page) -> bool:
    return page.frames[1].evaluate("() => hasUnsaved()")


def layers_of(server, drawing: str) -> int:
    return len(server.api(f"/api/rigs/{drawing}")["rig"]["layers"])


def scale_of(server, drawing: str) -> float:
    return server.api(f"/api/rigs/{drawing}")["rig"]["framing"]["scale"]


@pytest.fixture
def hold(server):
    """`hold(page, address, method)`: the first request like this waits. Gives a function that waits for it and hands it over."""

    def begin(page, address: str, method: str = "GET", answered: bool = False):
        held: list = []

        def heard(route) -> None:
            if held or route.request.method != method:
                return route.continue_()
            held.append(None)
            held[0] = (route, route.fetch() if answered else None)

        page.route(f"{server.url}{address}", heard)

        def taken():
            for _ in range(200):
                if held and held[0]:
                    return held[0]
                page.wait_for_timeout(25)
            raise AssertionError(f"nothing asked for {address}")

        return taken

    return begin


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
    expect(page.locator(".studio iframe")).to_be_visible()
    settled(page)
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


def test_removing_a_drawing_says_first_who_uses_it(server, open_page, hold) -> None:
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

    gone = hold(page, f"/api/rigs/{winter}", "DELETE", answered=True)
    box.get_by_role("button", name="刪除", exact=True).click()
    route, answer = gone()
    expect(studio.locator(".who-now b")).to_have_text("千問")  # every window has heard that it is gone before this one gets its answer
    route.fulfill(response=answer)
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

    go_to(studio, "千問")  # nothing was changed: no question
    expect(now).to_have_text("千問")
    go_to(studio, "冬天的衣服")
    expect(studio.locator("#importStatus")).to_contain_text("2 個圖層")

    size.fill("2.5")
    go_to(studio, "冬天的衣服")  # the one that is already there
    expect(size).to_have_value("2.5")
    go_to(studio, "千問")
    question.get_by_role("button", name="取消").click()
    expect(studio.locator("dialog")).to_have_count(0)  # while it is open, another choice is not listened to. It is hidden a moment before it is over
    expect(now).to_have_text("冬天的衣服")
    expect(size).to_have_value("2.5")
    page.evaluate("location.hash = '#rig/qianwen'")  # the same from the page of a character
    question.get_by_role("button", name="儲存", exact=True).click()
    expect(now).to_have_text("千問")
    assert httpx.get(f"{server.url}/api/rigs/{winter}", trust_env=False).json()["rig"]["framing"]["scale"] == 2.5

    go_to(studio, "冬天的衣服")
    expect(size).to_have_value("2.5")
    size.fill("1.2")
    go_to(studio, "千問")
    question.get_by_role("button", name="不儲存").click()
    expect(now).to_have_text("千問")
    go_to(studio, "冬天的衣服")
    expect(size).to_have_value("2.5")
    size.fill("1.4")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(f"/api/rigs/{winter}")):  # the message can still be the one of the first time
        studio.get_by_role("button", name="儲存並同步到手錶").click()
    expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
    go_to(studio, "千問")  # saved: no question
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


# ---------------- A drawing that does not arrive as a whole (C-89) ----------------


def test_the_workshop_says_how_many_layers_are_missing(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("status of 404",), first=count_pictures)
    status = studio_of(page).locator("#importStatus")
    expect(status).to_have_text("2 個圖層，64×64")
    all_pictures(page, 2)
    expect(status).to_have_class("sub")
    next((server.data / "rigs" / winter).glob("*face.png")).unlink()
    status = studio_of(open_page(server, f"rig/{winter}", allow=("status of 404",))).locator("#importStatus")
    expect(status).to_have_text("共 2 個圖層，1 個無法載入")
    expect(status).to_have_class("sub bad")


def test_the_drawing_from_before_stays_when_the_next_one_does_not_arrive(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("status of 404", "ERR_FAILED"))
    studio = studio_of(page)
    now, size, status = studio.locator(".who-now b"), studio.locator("#slScale"), studio.locator("#importStatus")
    expect(status).to_have_text("2 個圖層，64×64")

    page.route("**/api/rigs/qianwen", lambda route: route.abort())
    go_to(studio, "千問")
    expect(studio.locator("#toastBanner")).to_have_text("無法連線到 Gateway，請再試一次")
    expect(now).to_have_text("冬天的衣服")
    expect(status).to_have_text("2 個圖層，64×64")
    expect(studio.locator(".layer")).to_have_count(2)
    size.fill("2.5")  # and it is still this one that is changed and saved
    studio.get_by_role("button", name="儲存並同步到手錶").click()
    expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
    assert httpx.get(f"{server.url}/api/rigs/{winter}", trust_env=False).json()["rig"]["framing"]["scale"] == 2.5

    page.unroute("**/api/rigs/qianwen")
    go_to(studio, "千問")
    expect(now).to_have_text("千問")


def test_the_drawing_chosen_last_is_the_one_that_is_shown(server, open_page) -> None:
    winter = add(server, "冬天的衣服")
    page = open_page(server, f"rig/{winter}", allow=("status of 404", "ERR_FAILED"))
    studio, waiting = studio_of(page), []
    now, size, status, layers = studio.locator(".who-now b"), studio.locator("#slScale"), studio.locator("#importStatus"), studio.locator(".layer")

    expect(status).to_have_text("2 個圖層，64×64")
    page.route("**/api/rigs/qianwen", waiting.append)
    with page.expect_request("**/api/rigs/qianwen"):
        go_to(studio, "千問")
    size.fill("2.5")
    go_to(studio, "冬天的衣服")  # not that one after all: this one is here
    waiting[0].continue_()
    settled(page)
    expect(studio.locator("dialog")).to_have_count(0)
    expect(now).to_have_text("冬天的衣服")
    expect(layers).to_have_count(2)
    expect(size).to_have_value("2.5")

    page.unroute("**/api/rigs/qianwen")
    page.route("**/api/rigs/qianwen", lambda route: route.abort())
    assert httpx.delete(f"{server.url}/api/rigs/{winter}", trust_env=False).status_code == 200  # in another window
    expect(status).to_have_text("無法連線到 Gateway，請再試一次")
    expect(layers).to_have_count(0)


def test_layers_that_did_not_come_can_be_asked_for_again(server, open_page) -> None:
    page = open_page(server, f"rig/{add(server, '冬天的衣服')}", allow=("status of 404", "ERR_FAILED"), first=count_pictures)
    studio, pictures, asked = studio_of(page), "**/api/rigs/qianwen/assets/**", []
    status = studio.locator("#importStatus")

    expect(status).to_have_text("2 個圖層，64×64")
    page.route(pictures, lambda route: route.abort())
    go_to(studio, "千問")
    expect(status).to_contain_text("無法載入")
    page.unroute(pictures)
    page.frames[1].evaluate("() => { drawn = 0; }")
    go_to(studio, "千問")
    all_pictures(page, layers_of(server, "qianwen"))
    expect(status).not_to_contain_text("無法載入")
    expect(status).to_have_class("sub")
    page.on("request", lambda r: asked.append(r.url) if "/api/rigs/qianwen" in r.url else None)
    go_to(studio, "千問")  # now it is complete: nothing is loaded again
    settled(page)
    assert asked == []


def test_saving_an_incomplete_drawing_loads_nothing_again(server, open_page, hold) -> None:
    drawing = add(server, "冬天的衣服")
    pictures = f"**/api/rigs/{drawing}/assets/**"
    page = open_page(server, f"rig/{drawing}", allow=("ERR_FAILED",), first=lambda p: p.route(pictures, lambda route: route.abort()))
    studio, asked = studio_of(page), []
    expect(studio.locator("#importStatus")).to_contain_text("無法載入")
    page.on("request", lambda r: asked.append(r.url) if "/assets/" in r.url else None)
    studio.locator("#slScale").fill("2.5")
    news = hold(page, "/api/rigs")  # can come just before the answer of the save: then it is only loaded once more
    with page.expect_response(lambda r: r.url.endswith(f"/api/rigs/{drawing}") and r.request.method == "POST"):
        studio.get_by_role("button", name="儲存並同步到手錶").click()
    route, _ = news()
    settled(page)
    with page.expect_response(lambda r: r.url.endswith("/api/rigs") and r.request.method == "GET"):
        route.continue_()
    settled(page)
    assert asked == []
    expect(studio.locator("#importStatus")).to_contain_text("無法載入")


def test_the_first_drawing_does_not_arrive(server, open_page) -> None:
    page = open_page(server, "rig", allow=("ERR_FAILED",), first=lambda page: page.route("**/api/rigs/qianwen", lambda route: route.abort()))
    studio = studio_of(page)
    expect(studio.locator("#importStatus")).to_have_text("無法連線到 Gateway，請再試一次")
    expect(studio.locator(".who-now b")).to_have_text("千問")
    page.unroute("**/api/rigs/qianwen")
    studio.locator(".who-now").click()
    studio.get_by_role("option", name="千問").click()
    expect(studio.locator("#importStatus")).to_contain_text("個圖層")


# ---------------- Only the last choice counts, and nothing that was moved gets lost (C-89) ----------------


@pytest.fixture
def workshop(server, open_page):
    """Two drawings beside the one of 千問, the first of them on the table."""
    winter, spare = add(server, "冬天的衣服"), add(server, "備用的")
    page = open_page(server, f"rig/{winter}", allow=("Failed to load resource",))
    expect(studio_of(page).locator("#importStatus")).to_have_text("2 個圖層，64×64")
    return page, studio_of(page), winter, spare


@pytest.mark.parametrize("late", ["answer", "failure"])
def test_what_comes_late_for_the_same_drawing_changes_nothing(workshop, hold, late) -> None:
    page, studio, _, _ = workshop
    now, size = studio.locator(".who-now b"), studio.locator("#slScale")
    first = hold(page, "/api/rigs/qianwen")
    go_to(studio, "千問")
    route, _ = first()
    go_to(studio, "備用的")
    expect(now).to_have_text("備用的")
    go_to(studio, "千問")
    expect(now).to_have_text("千問")
    size.fill("2.5")
    route.continue_() if late == "answer" else route.abort()
    settled(page)
    assert studio.locator("#toastBanner").is_hidden()  # not `expect`: that waits until the message has gone
    expect(size).to_have_value("2.5")
    assert unsaved(page)


def test_what_is_moved_while_the_next_one_is_on_its_way_is_asked_about(server, workshop, hold) -> None:
    page, studio, winter, _ = workshop
    now, size, question = studio.locator(".who-now b"), studio.locator("#slScale"), studio.get_by_role("dialog", name="有未儲存的變更")
    first = hold(page, "/api/rigs/qianwen")
    go_to(studio, "千問")
    route, _ = first()
    size.fill("2.5")
    route.continue_()
    question.get_by_role("button", name="取消").click()
    expect(studio.locator("dialog")).to_have_count(0)
    settled(page)
    expect(now).to_have_text("冬天的衣服")
    expect(size).to_have_value("2.5")
    second = hold(page, "/api/rigs/qianwen")
    go_to(studio, "千問")
    question.get_by_role("button", name="不儲存").click()
    second()[0].continue_()
    expect(now).to_have_text("千問")  # that was asked about: not once more
    expect(studio.locator("dialog")).to_have_count(0)
    assert scale_of(server, winter) != 2.5


def test_nothing_comes_on_the_table_behind_the_question(server, workshop, hold) -> None:
    """Saving would otherwise save the one that came, and what was moved would be gone."""
    page, studio, winter, _ = workshop
    now, size = studio.locator(".who-now b"), studio.locator("#slScale")
    first = hold(page, "/api/rigs/qianwen")
    go_to(studio, "千問")
    route, _ = first()
    size.fill("2.5")
    go_to(studio, "備用的")
    question = studio.get_by_role("dialog", name="有未儲存的變更")
    expect(question).to_be_visible()
    route.continue_()
    settled(page)
    expect(now).to_have_text("冬天的衣服")
    question.get_by_role("button", name="儲存", exact=True).click()
    expect(now).to_have_text("備用的")
    assert scale_of(server, winter) == 2.5


# what the Gateway or something in front of it can answer for a drawing, and what the workshop says then
NO_DRAWING = [
    ({"status": 503, "json": {"detail": "目前無法儲存設定"}}, "目前無法儲存設定"),
    ({"json": {"exists": False, "avatar_id": "qianwen", "rig": None}}, "無法讀取立繪"),
    ({"status": 500, "json": {"detail": [1]}}, "操作失敗，請再試一次"),
    ({"json": {"exists": True, "avatar_id": "qianwen", "rig": {}}}, "無法讀取立繪"),  # its rig.json is `{}`
    ({"status": 502, "body": "<html>"}, "無法連線到 Gateway，請再試一次"),
]


def test_the_drawing_from_before_stays_when_the_next_one_cannot_be_had(workshop) -> None:
    page, studio, _, _ = workshop
    answers: list[dict] = []
    page.route("**/api/rigs/qianwen", lambda route: route.fulfill(**answers[-1]))
    studio.locator("#slScale").fill("2.5")
    for answer, says in NO_DRAWING:
        answers.append(answer)
        with page.expect_response("**/api/rigs/qianwen"):
            go_to(studio, "千問")
            studio.get_by_role("dialog").get_by_role("button", name="不儲存").click()
        settled(page)
        expect(studio.locator("#toastBanner")).to_have_text(says)
        expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
        expect(studio.locator("#importStatus")).to_have_text("2 個圖層，64×64")
        expect(studio.locator(".layer")).to_have_count(2)
        expect(studio.locator("#slScale")).to_have_value("2.5")
        assert unsaved(page)


def test_the_first_drawing_cannot_be_had(server, open_page) -> None:
    answers = [NO_DRAWING[0][0]]
    page = open_page(server, "rig", allow=("Failed to load resource",), first=lambda page: page.route("**/api/rigs/qianwen", lambda route: route.fulfill(**answers[-1])))
    studio = studio_of(page)
    for answer, says in NO_DRAWING:
        answers.append(answer)
        page.reload()
        expect(studio.locator("#importStatus")).to_have_text(says)
        expect(studio.locator(".who-now b")).to_have_text("千問")
    page.unroute("**/api/rigs/qianwen")
    go_to(studio, "千問")
    expect(studio.locator("#importStatus")).to_contain_text("個圖層")


def test_a_drawing_that_is_removed_while_the_list_is_open(server, workshop) -> None:
    page, studio, _, spare = workshop
    studio.locator(".who-now").click()
    row = studio.locator(".who-rows button").filter(has_text="備用的")
    expect(row).to_be_visible()
    server.api(f"/api/rigs/{spare}", method="DELETE")  # in another window
    row.click()
    expect(studio.locator("#toastBanner")).to_have_text("無法讀取立繪")
    expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
    expect(studio.locator(".layer")).to_have_count(2)


def test_the_drawing_from_before_stays_when_the_next_one_is_removed_on_its_way(server, workshop, hold) -> None:
    """The news of it can come before the answer. Then the drawing of the active character came on the table, without a word."""
    page, studio, _, spare = workshop
    next_one = hold(page, f"/api/rigs/{spare}", answered=True)  # the Gateway still had it then
    go_to(studio, "備用的")
    route, answer = next_one()
    server.api(f"/api/rigs/{spare}", method="DELETE")
    expect(studio.locator("#toastBanner")).to_have_text("無法讀取立繪")
    route.fulfill(response=answer)
    settled(page)
    expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
    expect(studio.locator(".layer")).to_have_count(2)


def test_nothing_is_asked_about_a_drawing_that_is_gone(server, workshop, hold) -> None:
    page, studio, winter, _ = workshop
    studio.locator("#slScale").fill("2.5")
    next_one = hold(page, "/api/rigs/qianwen")
    studio.locator(".who-now").click()
    server.api(f"/api/rigs/{winter}", method="DELETE")  # in another window
    next_one()
    studio.locator(".who-rows button").filter(has_text="備用的").click()
    expect(studio.locator(".who-now b")).to_have_text("備用的")
    expect(studio.locator("dialog")).to_have_count(0)


def test_a_save_that_ends_after_the_next_one_has_come(server, workshop, hold) -> None:
    page, studio, winter, _ = workshop
    now, size, sideways = studio.locator(".who-now b"), studio.locator("#slScale"), studio.locator("#slOffX")

    def leave_while_it_is_saved(value: str):
        size.fill(value)
        saving = hold(page, f"/api/rigs/{winter}", "POST")
        studio.get_by_role("button", name="儲存並同步到手錶").click()
        route, _ = saving()
        go_to(studio, "千問")
        studio.get_by_role("dialog").get_by_role("button", name="不儲存").click()
        expect(now).to_have_text("千問")
        return route

    def saved(route, value: float) -> None:
        with page.expect_response(lambda r: r.request.method == "POST"):
            route.continue_()
        settled(page)
        expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
        assert scale_of(server, winter) == value

    saved(leave_while_it_is_saved("2.5"), 2.5)
    assert not unsaved(page)  # nothing was moved here

    go_to(studio, "冬天的衣服")
    expect(size).to_have_value("2.5")
    route = leave_while_it_is_saved("2.2")
    go_to(studio, "冬天的衣服")
    expect(now).to_have_text("冬天的衣服")
    expect(size).to_have_value("2.5")  # the new one has not arrived at the Gateway
    saved(route, 2.2)
    expect(size).to_have_value("2.2")  # and now it has
    assert not unsaved(page)

    route = leave_while_it_is_saved("2")
    go_to(studio, "冬天的衣服")
    expect(now).to_have_text("冬天的衣服")
    sideways.fill("0.3")
    saved(route, 2)
    expect(size).to_have_value("2.2")
    expect(sideways).to_have_value("0.3")  # what was moved meanwhile is not taken away
    assert unsaved(page)


def test_the_answer_of_the_save_before_does_not_count(server, workshop, hold) -> None:
    page, studio, winter, _ = workshop
    size, save = studio.locator("#slScale"), studio.get_by_role("button", name="儲存並同步到手錶")
    first = hold(page, f"/api/rigs/{winter}", "POST", answered=True)
    size.fill("2.5")
    save.click()
    route, answer = first()
    size.fill("2.2")
    save.click()
    expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
    assert scale_of(server, winter) == 2.2 and not unsaved(page)
    route.fulfill(response=answer)
    settled(page)
    assert not unsaved(page)


FILES = [{"name": n, "mimeType": "image/png", "buffer": data} for n, data in (*LAYERS, ("02_mouth.png", png((200, 60, 60, 255))))]


def test_an_import_is_for_the_drawing_that_was_chosen_last(server, workshop, hold) -> None:
    page, studio, winter, spare = workshop
    first = hold(page, f"/api/rigs/{spare}", answered=True)
    go_to(studio, "備用的")
    route, before = first()
    studio.locator("#fileInput").set_input_files(FILES)
    studio.get_by_role("dialog").get_by_role("button", name="重新匯入").click()
    expect(studio.locator("#importStatus")).to_have_text("3 個圖層，64×64")
    expect(studio.locator(".who-now b")).to_have_text("備用的")
    route.fulfill(response=before)  # the two layers it had
    settled(page)
    expect(studio.locator(".layer")).to_have_count(3)
    assert (layers_of(server, winter), layers_of(server, spare)) == (2, 3)


def test_nothing_is_imported_when_that_drawing_does_not_come(server, workshop, hold) -> None:
    page, studio, winter, spare = workshop
    first, sent = hold(page, f"/api/rigs/{spare}"), []
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
    go_to(studio, "備用的")
    route, _ = first()
    studio.locator("#fileInput").set_input_files(FILES)
    again = studio.get_by_role("dialog").get_by_role("button", name="重新匯入")
    expect(again).to_be_visible()
    route.abort()
    expect(studio.locator("#toastBanner")).to_have_text("無法連線到 Gateway，請再試一次")
    again.click()
    expect(studio.locator("dialog")).to_have_count(0)
    settled(page)
    assert sent == [] and (layers_of(server, winter), layers_of(server, spare)) == (2, 2)


def test_an_import_into_a_drawing_that_does_not_come_says_nothing_about_the_one_on_the_table(server, workshop, hold) -> None:
    page, studio, _, spare = workshop
    coming, importing = hold(page, f"/api/rigs/{spare}"), hold(page, f"/api/rigs/{spare}/import", "POST")
    go_to(studio, "備用的")
    route, _ = coming()
    studio.locator("#fileInput").set_input_files(FILES)
    studio.get_by_role("dialog").get_by_role("button", name="重新匯入").click()
    sent, _ = importing()
    route.abort()
    expect(studio.locator("#toastBanner")).to_have_text("無法連線到 Gateway，請再試一次")
    with page.expect_response("**/import"):
        sent.continue_()
    settled(page)
    assert layers_of(server, spare) == 3
    expect(studio.locator(".who-now b")).to_have_text("冬天的衣服")
    expect(studio.locator("#importStatus")).to_have_text("2 個圖層，64×64")


def test_an_import_that_fails_says_so_when_another_one_is_on_the_table(workshop, hold) -> None:
    page, studio, winter, _ = workshop
    importing = hold(page, f"/api/rigs/{winter}/import", "POST")
    studio.locator("#fileInput").set_input_files(FILES)
    studio.get_by_role("dialog").get_by_role("button", name="重新匯入").click()
    route, _ = importing()
    expect(studio.locator("#importStatus")).to_have_text("正在讀取圖層…")
    go_to(studio, "備用的")
    expect(studio.locator(".who-now b")).to_have_text("備用的")
    route.fulfill(status=400, json={"detail": "匯入失敗：磁碟已滿"})
    expect(studio.locator("#toastBanner")).to_have_text("匯入失敗：磁碟已滿")
    expect(studio.locator("#importStatus")).to_have_text("2 個圖層，64×64")


@pytest.mark.skipif(not (REAL / "gpt").is_dir(), reason="the drawings are not in this repository")
def test_a_damaged_drawing_is_downloaded_again(make_server, open_page) -> None:
    who = list(json.loads((GATEWAY / "app" / "character_defaults.json").read_text(encoding="utf-8")))
    with serve() as source:
        source.data = archive(drawings_of(who))
        server = make_server(WATCHBOT_DRAWINGS_URL=source.url)
        server.api("/api/config", {"memory_embedding_provider": "none", "memory_auto_extract": False})
        for other in who:
            put_drawing(server.data / "rigs", other, other)
        layers = layers_of(server, "qianwen")
        face = next((server.data / "rigs" / "qianwen").glob("*face.png"))
        face.unlink()
        page = open_page(server, "rig", allow=("status of 404",))
        studio = studio_of(page)
        status, size = studio.locator("#importStatus"), studio.locator("#slScale")
        expect(status).to_have_text(f"共 {layers} 個圖層，1 個無法載入")
        size.fill("2.5")

        page.goto(f"{server.url}/#character")
        page.get_by_role("button", name="新增角色").click()
        page.get_by_role("dialog", name="新增角色").get_by_role("button", name="下載立繪", exact=True).click()
        page.get_by_role("button", name="同意並下載").click()
        toast(page, "立繪下載完成")
        assert face.is_file() and source.asked == 1
        page.get_by_role("dialog", name="新增角色").get_by_role("button", name="取消").click()
        page.goto(f"{server.url}/#rig")
        expect(status).to_contain_text(f"{layers} 個圖層，")
        expect(status).to_have_class("sub")
        expect(size).to_have_value("2.5")  # what was moved and not saved
        assert unsaved(page)
        studio.get_by_role("button", name="儲存並同步到手錶").click()
        expect(studio.locator("#toastBanner")).to_contain_text("已儲存")
        assert scale_of(server, "qianwen") == 2.5

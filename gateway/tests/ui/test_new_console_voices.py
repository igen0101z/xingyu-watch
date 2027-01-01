"""Browser tests for Settings -> 聲線 and Stage 4 shared components (SideList, SaveBar, UsedBy, memory footer)."""
from __future__ import annotations

import io
import json
import re
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .conftest import SIZES

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect


def _make_silent_mp3(seconds: float = 14.0) -> bytes:
    """Build a valid MPEG-1 Layer III mono 44.1 kHz 128 kbps MP3 stream of the given length (zero external deps)."""
    # 4-byte header: sync(11)=1, MPEG1(11), Layer3(01), no-CRC(1) -> 0xFF 0xFB;
    # 128kbps(1001), 44.1kHz(00), no-pad(0), priv(0) -> 0x90; mono(11) -> 0xC0.
    # Frame size = floor(144 * 128000 / 44100) = 417 bytes; 1152 samples/frame (~26.122 ms).
    frame = b"\xff\xfb\x90\xc0" + b"\x00" * 413
    count = int(seconds * 44100 / 1152) + 1
    return frame * count


def _start_fake_voices_server(key: str = ""):
    """With `key`, only for whoever brings it."""
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            return

        def do_GET(self) -> None:
            self.server.keys.append(self.headers.get("Authorization"))
            if key and self.server.keys[-1] != f"Bearer {key}":
                self.send_response(401)
                self.end_headers()
                return
            if self.path in ("/v1/voices", "/v1/audio/voices"):
                raw = json.dumps({
                    "default_voices": {"zh": "zf_001", "ja": "jf_alpha"},
                    "by_language": {"zh": ["zf_001", "zf_002"], "ja": ["jf_alpha", "jf_nezumi"]},
                    "voices": [
                        {"id": "zf_001", "language": "zh"},
                        {"id": "zf_002", "language": "zh"},
                        {"id": "jf_alpha", "language": "ja"},
                        {"id": "jf_nezumi", "language": "ja"},
                    ],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.keys = []  # what it was sent
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def test_voices_navigation_per_language_sources_presets_and_crud(server, open_page) -> None:
    page = open_page(server, "settings")
    # Enter 聲線 from Settings list, verify ‹ 設定 and main-menu 設定 both return to Settings list
    page.locator(".pick").filter(has_text="聲線").click()
    expect(page.locator(".side h1")).to_have_text("聲線")
    page.locator(".back").click()
    expect(page.locator(".list h1")).to_have_text("設定")
    page.locator(".pick").filter(has_text="聲線").click()
    expect(page.locator(".side h1")).to_have_text("聲線")
    page.locator(".rail-item").filter(has_text="設定").click()
    expect(page.locator(".list h1")).to_have_text("設定")

    # Open qianwen voice directly via 3-segment hash
    page.goto(f"{server.url}/#settings/voices/qianwen")
    expect(page.locator(".main h2")).to_have_text("千問聲線")
    expect(page.locator(".used-by")).to_contain_text("千問")
    expect(page.locator(".used-by")).to_contain_text("使用中")

    sent: list[dict] = []
    page.on(
        "request",
        lambda r: r.method == "POST" and "/api/voice-profiles/qianwen" in r.url and not r.url.endswith(("/ref-audio", "/test")) and sent.append(r.post_data_json),
    )

    # Immediate saves on source & preset send ONLY the changed language field
    page.get_by_role("radio", name=re.compile("^內建聲音")).click()
    expect(page.get_by_role("heading", name="選擇聲音")).to_be_visible()
    page.get_by_label("聲音", exact=True).select_option("Vivian")

    # Switch to JA tab: verify 沿用其他語言 option exists and saves cleanly
    page.get_by_role("combobox", name="語言").select_option("ja")
    page.get_by_role("radio", name=re.compile("^沿用其他語言")).click()
    expect(page.get_by_text("使用中文的聲音來源")).to_be_visible()
    page.get_by_role("radio", name=re.compile("^文字描述")).click()
    expect(page.get_by_role("heading", name="聲音描述")).to_be_visible()

    assert sent == [
        {"languages": {"zh": {"source": "preset"}}},
        {"languages": {"zh": {"preset_voice": "Vivian"}}},
        {"languages": {"ja": {"source": ""}}},
        {"languages": {"ja": {"source": "voice_design"}}},
    ]

    # Preset chip fills JA instruct, triggers SaveBar + orange dot; Discard restores, then Save sends minimal patch
    sent.clear()
    page.get_by_role("button", name="溫柔少女").click()
    ja_box = page.get_by_label("聲音描述")
    expect(ja_box).to_have_value(re.compile("優しく澄んだ"))
    expect(page.locator(".savebar")).to_be_visible()
    expect(page.locator(".side .pick[aria-current] .dot")).to_be_visible()
    page.locator(".savebar").get_by_role("button", name="捨棄變更").click()
    expect(page.locator(".savebar")).to_be_hidden()

    page.get_by_role("button", name="活潑元氣").click()
    page.get_by_label("名稱", exact=True).fill("千問新聲")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    expect(page.locator(".main h2")).to_have_text("千問新聲")
    assert len(sent) == 1
    assert sent[0]["name"] == "千問新聲"
    assert "元気で明るい" in sent[0]["languages"]["ja"]["instruct"]

    # Delete is disabled with character name reason while in use
    del_btn = page.locator(".group").filter(has=page.get_by_role("heading", name="其他")).get_by_role("button", name="刪除")
    expect(del_btn).to_be_disabled()
    expect(page.get_by_text("無法刪除使用中的聲線（千問）")).to_be_visible()

    # Copy ID button works without error
    page.locator(".id-copy").click()
    expect(page.locator(".toasts")).to_contain_text("已複製")

    # Create a new voice profile: verify newIdProblem rules + creation + unused state + deletion
    page.locator(".side").get_by_role("button", name="新增聲線").click()
    dlg = page.get_by_role("dialog")
    dlg.get_by_label("名稱", exact=True).fill("測試新聲線")
    dlg.get_by_label("代號 ID（選填）").fill("_bad")
    dlg.get_by_role("button", name="建立").click()
    expect(dlg.get_by_role("alert")).to_contain_text("開頭與結尾不得為底線")
    dlg.get_by_label("代號 ID（選填）").fill("qianwen")
    dlg.get_by_role("button", name="建立").click()
    expect(dlg.get_by_role("alert")).to_contain_text("已被使用")
    dlg.get_by_label("聲音來源").select_option("preset")
    dlg.get_by_label("中文內建聲音").select_option("Dylan")
    dlg.get_by_label("英語內建聲音").select_option("Aiden")
    dlg.get_by_label("代號 ID（選填）").fill("custom_test_v")
    dlg.get_by_role("button", name="建立").click()

    expect(page.locator(".main h2")).to_have_text("測試新聲線")
    expect(page.locator(".used-by")).to_have_text("尚無角色使用")
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("尚無角色使用")
    expect(page.get_by_label("聲音", exact=True)).to_have_value("Ono_Anna")  # still on JA tab
    page.get_by_role("combobox", name="語言").select_option("en")
    expect(page.get_by_label("聲音", exact=True)).to_have_value("Aiden")
    page.get_by_role("combobox", name="語言").select_option("zh")
    expect(page.get_by_label("聲音", exact=True)).to_have_value("Dylan")

    # Unused voice can be deleted (after confirmation)
    del_btn = page.locator(".group").filter(has=page.get_by_role("heading", name="其他")).get_by_role("button", name="刪除")
    expect(del_btn).to_be_enabled()
    del_btn.click()
    page.get_by_role("dialog").get_by_role("button", name="刪除").click()
    expect(page.locator(".main h2")).not_to_have_text("測試新聲線")
    assert all(vp["id"] != "custom_test_v" for vp in server.api("/api/voice-profiles")["voice_profiles"])


def test_voices_audition_backup_adopt_and_real_mp3_upload(server, open_page, ai, tmp_path: Path) -> None:
    server.api("/api/config", {
        "shared_voice_provider": "omlx",
        "omlx_base_url": ai.url,
        "backup_voice_provider": "openai_audio",
        "backup_voice_asr_base_url": ai.url,
        "backup_voice_tts_base_url": ai.url,
    })
    server.api("/api/voice-profiles", {"id": "lab_v", "name": "實驗室聲線", "languages": {"zh": {"source": "voice_design", "instruct": "原本描述"}}})
    page = open_page(server, "settings/voices/lab_v")

    # 1) Audition saves unsaved instruct FIRST, then calls /test; backup audition sends target="backup"
    order: list[str] = []
    test_bodies: list[dict] = []
    page.on(
        "request",
        lambda r: (
            order.append("save") if r.method == "POST" and r.url.endswith("/api/voice-profiles/lab_v") else None,
            (order.append("test"), test_bodies.append(r.post_data_json)) if r.method == "POST" and r.url.endswith("/api/voice-profiles/lab_v/test") else None,
        ),
    )
    page.get_by_label("聲音描述").fill("修改後的清亮少女音")
    page.get_by_label("試聽內容").fill("這是一句試聽台詞。")
    page.get_by_role("button", name="試聽", exact=True).click()
    expect(page.get_by_text("試聽結果")).to_be_visible()
    assert order == ["save", "test"]
    assert test_bodies[-1]["target"] == "primary"
    assert test_bodies[-1]["text"] == "這是一句試聽台詞。"

    page.get_by_role("button", name="用備用語音試聽").click()
    expect(page.get_by_text("試聽結果")).to_be_visible()
    assert test_bodies[-1]["target"] == "backup"

    # 2) Adopt as reference audio: uploads FIRST, then sets ref_text to auditioned sentence (not overwritten by ai.heard!)
    adopt_order: list[str] = []
    page.on(
        "request",
        lambda r: (
            adopt_order.append("upload") if r.method == "POST" and "/lab_v/ref-audio" in r.url else None,
            adopt_order.append("patch") if r.method == "POST" and r.url.endswith("/api/voice-profiles/lab_v") else None,
        ),
    )
    page.get_by_role("button", name="設為參考音").click()
    expect(page.get_by_role("heading", name="參考音")).to_be_visible()
    expect(page.get_by_label("逐字稿（須與錄音內容一致）")).to_have_value("這是一句試聽台詞。")
    assert adopt_order == ["upload", "patch"]
    saved_v = next(v for v in server.api("/api/voice-profiles")["voice_profiles"] if v["id"] == "lab_v")
    assert saved_v["languages"]["zh"]["ref_text"] == "這是一句試聽台詞。"
    assert saved_v["languages"]["zh"]["source"] == "voice_clone"

    # 3) Clicking play ref audio hits GET /api/voice-profiles/lab_v/ref-audio?lang=zh with HTTP 200
    with page.expect_response(lambda r: "/api/voice-profiles/lab_v/ref-audio" in r.url and r.request.method == "GET") as resp_info:
        page.get_by_role("button", name="播放參考音").click()
    assert resp_info.value.status == 200

    # 4) Clear ref audio asks first; cancel keeps it, confirm deletes it
    page.get_by_role("button", name="清除").click()
    page.get_by_role("dialog").get_by_role("button", name="取消").click()
    expect(page.get_by_role("button", name="播放參考音")).to_be_visible()
    page.get_by_role("button", name="清除").click()
    page.get_by_role("dialog").get_by_role("button", name="清除").click()
    expect(page.get_by_role("button", name=re.compile("選擇音檔"))).to_be_visible()

    # 5) Real 14-second MP3 upload -> browser converts to 24 kHz mono 16-bit WAV trimmed to <= 12 s!
    mp3_path = tmp_path / "long_sample.mp3"
    mp3_path.write_bytes(_make_silent_mp3(14.0))
    page.locator('input[type="file"]').set_input_files(str(mp3_path))
    expect(page.get_by_role("button", name="播放參考音")).to_be_visible(timeout=10000)

    # Fetch stored WAV back via GET /api/voice-profiles/lab_v/ref-audio and inspect exact WAV header & duration
    wav_bytes = page.request.get(f"{server.url}/api/voice-profiles/lab_v/ref-audio?lang=zh").body()
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 24000
        dur = w.getnframes() / w.getframerate()
        assert 11.8 <= dur <= 12.01, f"Expected 14s MP3 trimmed to 12s, got {dur:.3f}s"

    # 6) Empty ref_text with ref audio shows missing-transcript warning
    page.get_by_label("逐字稿（須與錄音內容一致）").fill("")
    expect(page.get_by_text("尚未輸入逐字稿，不會套用此參考音。")).to_be_visible()
    page.locator(".savebar").get_by_role("button", name="捨棄變更").click()

    # 7) Replacing existing ref audio asks confirmation first; invalid audio shows error and does not upload
    bad_path = tmp_path / "broken.mp3"
    bad_path.write_bytes(b"not an audio file at all")
    upload_hits = []
    page.on("request", lambda r: r.method == "POST" and "/lab_v/ref-audio" in r.url and upload_hits.append(r.url))
    page.locator('input[type="file"]').set_input_files(str(bad_path))
    expect(page.get_by_role("dialog")).to_contain_text("確定要更換中文參考音嗎")
    page.get_by_role("dialog").get_by_role("button", name="取代").click()
    expect(page.locator(".toasts")).to_contain_text("無法讀取此音檔")
    assert upload_hits == []


def test_an_english_voice(server, open_page, ai) -> None:
    server.api("/api/config", {"shared_voice_provider": "omlx", "omlx_base_url": ai.url})
    server.api("/api/voice-profiles", {"id": "lab_v", "name": "實驗室聲線", "languages": {"zh": {"source": "voice_design", "instruct": "清冷"}}})
    page = open_page(server, "settings/voices/lab_v")
    tested: list[dict] = []
    page.on("request", lambda r: r.url.endswith("/lab_v/test") and tested.append(r.post_data_json))
    page.get_by_role("combobox", name="語言").select_option("en")
    expect(page.get_by_role("radiogroup", name="英語聲音來源")).to_be_visible()
    expect(page.get_by_role("radio", name=re.compile("^沿用其他語言"))).to_have_attribute("aria-checked", "true")
    page.get_by_role("radio", name=re.compile("^文字描述")).click()
    page.get_by_role("button", name="溫柔少女").click()
    expect(page.get_by_label("聲音描述")).to_have_value(re.compile("^A gentle"))
    page.get_by_role("button", name="試聽", exact=True).click()
    expect(page.get_by_text("試聽結果")).to_be_visible()
    assert tested[0]["lang"] == "en" and tested[0]["text"].startswith("Hi there!")
    page.get_by_role("button", name="設為參考音").click()
    expect(page.get_by_label("逐字稿（須與錄音內容一致）")).to_have_value(re.compile("^Hi there!"))
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("文字描述／參考音")
    voice = next(v for v in server.api("/api/voice-profiles")["voice_profiles"] if v["id"] == "lab_v")
    assert (voice["languages"]["en"]["source"], voice["languages"]["zh"]["source"]) == ("voice_clone", "voice_design")


def test_voices_provider_capabilities_pickers_and_no_voice_service(server, open_page) -> None:
    vsrv, vport = _start_fake_voices_server()
    try:
        # 1) Primary = openai_audio, backup = none
        server.api("/api/config", {
            "shared_voice_provider": "openai_audio",
            "shared_voice_asr_base_url": f"http://127.0.0.1:{vport}/v1",
            "shared_voice_tts_base_url": f"http://127.0.0.1:{vport}/v1",
            "backup_voice_provider": "none",
        })
        page = open_page(server, "settings/voices/qianwen")
        expect(page.get_by_role("radio", name=re.compile("^參考音"))).to_be_disabled()
        expect(page.get_by_role("radio", name=re.compile("^文字描述"))).to_be_disabled()
        expect(page.get_by_role("button", name="用備用語音試聽")).to_be_hidden()

        # Backup voice row has NO 選擇 button when backup is none
        other_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="其他語音服務"))
        expect(other_card.get_by_role("button", name="選擇")).to_have_count(1)

        # Clicking 內建聲音 under openai_audio shows service voice picker saving into openai_voice
        page.get_by_role("radio", name=re.compile("^內建聲音")).click()
        preset_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="選擇聲音"))
        expect(preset_card.get_by_text("不支援這 9 個聲音")).to_be_visible()
        preset_card.get_by_role("button", name="選擇").click()
        dlg = page.get_by_role("dialog")
        dlg.get_by_role("button", name="zf_002").click()
        expect(preset_card.get_by_label("聲音")).to_have_value("zf_002")
        saved_v = next(v for v in server.api("/api/voice-profiles")["voice_profiles"] if v["id"] == "qianwen")
        assert saved_v["languages"]["zh"]["openai_voice"] == "zf_002"

        # 2) Enable backup openai_audio -> backup voice 選擇 button appears and saves backup_voice
        server.api("/api/config", {
            "backup_voice_provider": "openai_audio",
            "backup_voice_asr_base_url": f"http://127.0.0.1:{vport}/v1",
            "backup_voice_tts_base_url": f"http://127.0.0.1:{vport}/v1",
        })
        expect(other_card.get_by_role("button", name="選擇")).to_have_count(2)
        other_card.get_by_role("button", name="選擇").nth(1).click()
        page.get_by_role("dialog").get_by_role("button", name="zf_001").click()
        saved_v = next(v for v in server.api("/api/voice-profiles")["voice_profiles"] if v["id"] == "qianwen")
        assert saved_v["languages"]["zh"]["backup_voice"] == "zf_001"

        # 3) No voice service at all -> page still renders cleanly, primary audition disabled with link to voice settings
        server.api("/api/config", {"shared_voice_provider": "none", "backup_voice_provider": "none"})
        expect(page.get_by_role("button", name="試聽", exact=True)).to_be_disabled()
        expect(page.get_by_role("link", name="語音設定")).to_be_visible()
    finally:
        vsrv.shutdown()
        vsrv.server_close()


def test_voices_draft_survives_all_e16_interruptions(server, open_page, ai) -> None:
    server.api("/api/config", {"shared_voice_provider": "omlx", "omlx_base_url": ai.url})
    server.api("/api/voice-profiles/qianwen", {"languages": {"zh": {"source": "voice_design"}}})
    page = open_page(server, "settings/voices/qianwen", allow=("WebSocket", "Failed to load resource"))

    instruct = page.get_by_label("聲音描述")
    instruct.fill("打到一半的聲線描述")
    expect(page.locator(".savebar")).to_be_visible()

    # 1) Switch ZH -> JA -> ZH
    page.get_by_role("combobox", name="語言").select_option("ja")
    page.get_by_role("combobox", name="語言").select_option("zh")
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 2) Switch to another voice & verify orange dot on qianwen, then return
    page.locator(".side .pick").filter(has_text="哈基米").click()
    expect(page.locator(".main h2")).to_contain_text("哈基米")
    expect(page.locator(".side .pick").filter(has_text="千問").locator(".dot")).to_be_visible()
    page.locator(".side .pick").filter(has_text="千問").click()
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 3) Switch top-level page & return
    page.goto(f"{server.url}/#memory")
    expect(page.locator(".list h1")).to_have_text("記憶")
    page.goto(f"{server.url}/#settings/voices/qianwen")
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 4) Watch switches character
    server.api("/api/profiles/gemini/activate", {})
    page.wait_for_timeout(150)
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 5) Immediate-save control on the same page (JA source) does not lose ZH draft
    page.get_by_role("combobox", name="語言").select_option("ja")
    page.get_by_role("radio", name=re.compile("^內建聲音")).click()
    page.get_by_role("combobox", name="語言").select_option("zh")
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 6) External update on another voice
    server.api("/api/voice-profiles/gemini", {"name": "哈基米聲線改"})
    page.wait_for_timeout(150)
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 7) Gateway restarts & reconnects
    server.stop()
    expect(page.get_by_text("連線中斷")).to_be_visible()
    server.start()
    expect(page.get_by_text("連線中斷")).to_be_hidden(timeout=12000)
    expect(instruct).to_have_value("打到一半的聲線描述")

    # 8) Audition saves the typed text first and keeps it visible
    page.get_by_role("button", name="試聽", exact=True).click()
    expect(page.get_by_text("試聽結果")).to_be_visible()
    expect(instruct).to_have_value("打到一半的聲線描述")


def test_many_voices_and_characters_fit_all_sizes_and_keep_memory_footer(server, open_page) -> None:
    """27 voices + 24 characters: SideList search, phone full list, 1-line UsedBy, memory footer, 4 sizes."""
    # Create 25 extra voices (total >= 27) and 22 extra characters (total 24), binding 11 characters to qianwen voice
    for i in range(1, 26):
        server.api("/api/voice-profiles", {"id": f"extra_v_{i:02d}", "name": f"聲線樣本 {i:02d}"})
    for i in range(1, 23):
        vp_id = "qianwen" if i <= 10 else ("gemini" if i == 11 else f"extra_v_{i:02d}")
        server.api("/api/profiles", {"id": f"char_{i:02d}", "name": f"夥伴{i:02d}", "voice_profile_id": vp_id})

    for size_name, (w, _h) in SIZES.items():
        page = open_page(server, "settings/voices/qianwen", size=size_name)
        expect(page.locator(".main h2")).to_have_text("千問聲線")
        page.wait_for_timeout(200)

        # Layout fits without overflow
        assert page.evaluate("document.documentElement.scrollWidth") <= w, size_name
        over = page.evaluate(
            """() => [...document.querySelectorAll('.main .group, .main .rows, .main .row')].filter((e) => {
                const r = e.getBoundingClientRect(), around = e.parentElement.getBoundingClientRect();
                return r.width && (r.right > around.right + 1 || r.left < around.left - 1);
            }).length"""
        )
        assert over == 0, size_name

        # UsedBy stays on ONE line even with 11 characters!
        used = page.locator(".used-by")
        expect(used).to_contain_text("11 個角色使用中")
        assert used.bounding_box()["height"] <= 52, size_name
        expect(page.get_by_text("無法刪除，目前有 11 個角色使用中")).to_be_visible()

        if size_name == "phone":
            # Phone full-list dialog has its own search leaving the pill row behind untouched
            before_pills = page.locator(".side .list-rows a.pick").count()
            page.locator(".side-all").click()
            dlg = page.get_by_role("dialog")
            expect(dlg).to_contain_text("聲線（")
            dlg.get_by_role("searchbox").fill("夥伴20")
            expect(dlg.locator(".everyone a.pick")).to_have_count(1)
            assert page.locator(".side .list-rows a.pick").count() == before_pills
            dlg.locator(".everyone a.pick").first.click()
            expect(dlg).to_be_hidden()
            expect(page.locator(".main h2")).to_have_text("聲線樣本 20")
        elif size_name == "desktop":
            # Desktop search appears (> 8 items) and searches by character name too
            search = page.locator(".side-find input")
            expect(search).to_be_visible()
            search.fill("夥伴20")
            expect(page.locator(".side .list-rows a.pick")).to_have_count(1)
            search.fill("")

            # Every voice has the same mark; the faces of its characters are small, on the right, and leave room for the name
            row = page.locator(".side .list-rows a.pick").filter(has_text="千問聲線")
            expect(row.locator(".mark")).to_have_count(1)
            expect(row.locator(".faces-small .face")).to_have_count(3)
            expect(row.locator(".faces-small")).to_contain_text("+8")
            assert row.locator("b").first.evaluate("(e) => e.scrollWidth <= e.clientWidth")

            # UsedBy dialog lists all 11 characters
            used.click()
            dlg = page.get_by_role("dialog")
            expect(dlg.locator(".everyone a.pick")).to_have_count(11)
            dlg.get_by_role("button", name="關閉").click()

            # Memory page with 24 characters keeps 記憶設定 visible inside viewport at bottom of left sidebar!
            page.goto(f"{server.url}/#memory")
            expect(page.locator(".list h1")).to_have_text("記憶")
            mem_set_btn = page.locator(".list > .pick.is-last")
            expect(mem_set_btn).to_be_in_viewport()


def test_voices_typed_text_is_never_lost_or_wrongly_reported(server, open_page, ai, tmp_path: Path) -> None:
    server.api("/api/config", {"shared_voice_provider": "omlx", "omlx_base_url": ai.url})
    for vid in ("one", "two"):
        server.api("/api/voice-profiles", {"id": vid, "name": f"聲線 {vid}", "languages": {"zh": {"source": "voice_clone"}}})
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(_make_silent_mp3(3.0))
    page = open_page(server, "settings/voices/one", allow=("Failed to load resource",))
    transcript = page.get_by_label("逐字稿（須與錄音內容一致）")

    # 1) Deleting a voice leaves what was typed for another one alone, and takes its own typed text with it
    transcript.fill("替第一個打到一半")
    page.goto(f"{server.url}/#settings/voices/two")
    page.get_by_label("名稱", exact=True).fill("還沒存的名字")
    page.locator(".group").filter(has=page.get_by_role("heading", name="其他")).get_by_role("button", name="刪除").click()
    page.get_by_role("dialog").get_by_role("button", name="刪除").click()
    expect(page.locator(".toasts")).to_contain_text("已刪除聲線")
    server.api("/api/voice-profiles", {"id": "two", "name": "同一個 ID"})
    page.goto(f"{server.url}/#settings/voices/two")
    expect(page.get_by_label("名稱", exact=True)).to_have_value("同一個 ID")
    page.goto(f"{server.url}/#settings/voices/one")
    expect(transcript).to_have_value("替第一個打到一半")

    # 2) Typed first, then the file: the recognised text does not replace it
    page.locator('input[type="file"]').set_input_files(str(clip))
    expect(page.locator(".toasts")).to_contain_text("請儲存變更")
    expect(transcript).to_have_value("替第一個打到一半")
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()

    # 3) Another file for the same voice: the old text belongs to the old recording
    page.locator('input[type="file"]').set_input_files(str(clip))
    page.get_by_role("dialog").get_by_role("button", name="取代").click()
    expect(page.locator(".toasts")).to_contain_text("自動填入逐字稿")
    expect(transcript).not_to_have_value("替第一個打到一半")

    # 4) A change to any voice keeps the sample that was just made
    page.get_by_role("button", name="試聽", exact=True).click()
    expect(page.get_by_text("試聽結果")).to_be_visible()
    server.api("/api/voice-profiles/two", {"name": "別的視窗改的"})
    expect(page.locator(".side")).to_contain_text("別的視窗改的")
    expect(page.get_by_text("試聽結果")).to_be_visible()

    # 5) The recording was sent but its sentence could not be saved: no success message, and the sample stays for another try
    page.route("**/api/voice-profiles/one", lambda r: r.fulfill(status=500, json={"detail": "磁碟滿了"}))
    page.get_by_role("button", name="設為參考音").click()
    page.get_by_role("dialog").get_by_role("button", name="取代").click()
    expect(page.locator(".toasts")).to_contain_text("磁碟滿了")
    expect(page.locator(".toasts")).not_to_contain_text("已設為參考音")
    expect(page.get_by_text("試聽結果")).to_be_visible()

    # 6) An address that was cut off opens the page anyway
    page.goto(f"{server.url}/#settings/voices/%E0%A4%A")
    page.reload()
    expect(page.locator(".side h1")).to_have_text("聲線")


def test_the_voices_of_a_model_with_its_own_service(server, open_page) -> None:
    """They were asked for with the shared key, and without an address even at the shared service."""
    shared, shared_port = _start_fake_voices_server("shared-key")
    own, own_port = _start_fake_voices_server("own-key")
    try:
        server.api("/api/config", {"shared_voice_provider": "openai_audio", "shared_voice_asr_base_url": f"http://127.0.0.1:{shared_port}/v1", "shared_voice_asr_api_key": "shared-key"})
        server.api("/api/model-profiles", {"id": "own", "name": "自己的語音", "llm_provider": "openai_compat", "voice_pipeline": "openai_audio", "voice_base_url": f"http://127.0.0.1:{own_port}/v1", "voice_api_key": "own-key"})
        server.api("/api/model-profiles", {"id": "official", "name": "官方", "llm_provider": "openai_compat", "voice_pipeline": "openai_audio", "voice_api_key": "openai-key"})
        server.api("/api/profiles/qianwen", {"model_profile_id": "own"})
        page = open_page(server, "settings/voices/qianwen")
        row = page.locator(".row").filter(has_text="OpenAI 相容服務的聲音")
        row.get_by_role("button", name="選擇").click()
        page.get_by_role("dialog").get_by_role("button", name="zf_002").click()
        expect(row.locator("input")).to_have_value("zf_002")
        assert (own.keys, shared.keys) == (["Bearer own-key"], [])

        server.api("/api/profiles/qianwen", {"model_profile_id": "official"})  # that one has no list
        page.wait_for_timeout(300)  # until the page has heard of it
        row.get_by_role("button", name="選擇").click()
        expect(page.get_by_role("dialog").get_by_role("alert")).to_contain_text("尚未設定語音伺服器網址")
        assert (own.keys, shared.keys) == (["Bearer own-key"], [])
        page.keyboard.press("Escape")

        page.goto(f"{server.url}/#settings/voices/gemini")  # 哈基米 speaks through the shared one
        row.get_by_role("button", name="選擇").click()
        expect(page.get_by_role("dialog").get_by_role("button", name="zf_001")).to_be_visible()
        assert (own.keys, shared.keys) == (["Bearer own-key"], ["Bearer shared-key"])
    finally:
        for srv in (shared, own):
            srv.shutdown()
            srv.server_close()


def test_unused_voice_is_heard_through_the_shared_service(server, open_page, ai) -> None:
    """The page goes by the shared service when nobody uses a voice; the current character may use another one."""
    server.api("/api/config", {"shared_voice_provider": "omlx", "omlx_base_url": ai.url})
    server.api("/api/model-profiles", {"id": "own_voice", "name": "自己的語音", "llm_provider": "openai_compat", "voice_pipeline": "openai_audio", "voice_base_url": "http://127.0.0.1:9/v1"})
    server.api("/api/profiles", {"id": "loner", "name": "獨行", "model_profile_id": "own_voice"})
    server.api("/api/profiles/loner/activate", {})
    server.api("/api/voice-profiles", {"id": "nobody", "name": "沒人用", "languages": {"zh": {"source": "voice_design", "instruct": "溫柔"}}})
    page = open_page(server, "settings/voices/nobody")
    page.get_by_role("button", name="試聽", exact=True).click()
    expect(page.get_by_text("試聽結果")).to_be_visible()

from __future__ import annotations

import array
import io
from console_page import ConsolePage
from fastapi.testclient import TestClient
from PIL import Image

from app.engines.base import (
    EmotionParser,
    SentenceChunker,
    StreamingThinkFilter,
    infer_emotion_from_text,
)
from app.engines.hybrid_engine import build_stateless_steps, resolve_thinking_config
from app.languages import Speech
from app.main import create_app
from app.protocol import boost_pcm16, compute_pcm16_rms, pcm16_to_wav_bytes, wav_bytes_to_pcm16
from app.rig_manager import classify_layer_role
from app.text_convert import converter


def test_streaming_think_filter_strips_reasoning_blocks():
    f = StreamingThinkFilter()
    chunks = ["<thi", "nk>let me reason about umbrellas</th", "ink>[happy] 建議帶折疊傘喔！"]
    out = "".join(f.feed(c) for c in chunks) + f.flush()
    assert out == "[happy] 建議帶折疊傘喔！"


def test_emotion_parser_leading_and_inline():
    p = EmotionParser()
    c1, e1 = p.feed("[sh")
    assert c1 == "" and e1 is None
    c2, e2 = p.feed("y] 討厭啦")
    assert c2 == "討厭啦" and e2 == "shy"
    c3, e3 = p.feed("，不要一直摸頭 [happy] 嘿嘿")
    assert "[happy]" not in c3
    assert e3 == "happy"


def test_sentence_chunker_fast_first_clause():
    ch = SentenceChunker(first_chunk_min_chars=6, normal_min_chars=16)
    s1 = ch.feed("今天下雨機率很高，建議你帶把折疊傘出門喔！這樣才不會淋濕。")
    rem = ch.flush()
    all_parts = s1 + ([rem] if rem else [])
    assert len(all_parts) >= 3
    assert all_parts[0].endswith("，")
    assert "".join(all_parts).replace(" ", "") == "今天下雨機率很高，建議你帶把折疊傘出門喔！這樣才不會淋濕。"


def test_pcm_wav_roundtrip_resample_and_boost():
    src = array.array("h", [int(1000 * ((i % 20) / 20.0 - 0.5)) for i in range(1600)])
    raw = src.tobytes()
    rms_before = compute_pcm16_rms(raw)
    boosted = boost_pcm16(raw, gain=6.0)
    rms_after = compute_pcm16_rms(boosted)
    assert rms_after > rms_before * 5.0

    wav_data = pcm16_to_wav_bytes(boosted, sample_rate=16000)
    assert wav_data[:4] == b"RIFF"
    pcm24 = wav_bytes_to_pcm16(wav_data, target_rate=24000)
    assert abs(len(pcm24) - 4800) <= 4


def test_dual_track_opencc_display_and_tts():
    assert converter.available is True
    # Display track converts Simplified -> Taiwan Traditional
    tw = converter.to_tw_display("今天过得怎么样？记得看信息哦！")
    assert "怎麼樣" in tw
    assert "訊息" in tw or "資訊" in tw
    # TTS track converts Traditional -> Simplified to prevent Cantonese mispronunciation
    tts = converter.to_simplified("主人午安，外頭有些起風了，記得添件外套別著涼喔！")
    assert "外头" in tts and "记得" in tts and "别着凉" in tts
    # Japanese kana sentences stay untouched
    jp = "はい、折りたたみ傘を持っていくのがおすすめです。"
    assert converter.to_tw_display(jp) == jp
    assert converter.to_simplified(jp) == jp


def test_infer_emotion_heuristic():
    assert infer_emotion_from_text("好害羞喔，不要摸頭啦") == "shy"
    assert infer_emotion_from_text("太棒了！！") == "excited"
    assert infer_emotion_from_text("怎麼突然這樣，嚇我一跳") == "surprised"


def test_profiles_voice_upload_and_websocket_sync(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    # Verify default dual profiles (千問 & 哈基米)
    profs = client.get("/api/profiles").json()
    assert profs["active_id"] == "qianwen"
    ids = {p["id"] for p in profs["profiles"]}
    assert ids == {"qianwen", "gemini"}

    # Upload a dummy WAV reference audio for qianwen voice cloning
    dummy_wav = pcm16_to_wav_bytes(b"\x01\x00" * 1600, sample_rate=16000)
    up = client.post(
        "/api/voice-profiles/qianwen/ref-audio",
        files={"file": ("ayaka.wav", dummy_wav, "audio/wav")},
    )
    assert up.status_code == 200
    qianwen = next(p for p in client.get("/api/profiles").json()["profiles"] if p["id"] == "qianwen")
    assert qianwen["has_ref_audio"] is True
    assert qianwen["tts_mode"] == "voice_clone"

    # WebSocket character hot-switching between 千問 <-> 哈基米
    with client.websocket_connect("/ws/watch") as watch_ws:
        welcome = watch_ws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["profile_id"] == "qianwen"

        def receive() -> dict:
            # The upload above found no voice service here, and the watch is told so at some point (E-9)
            while (event := watch_ws.receive_json())["type"] == "telemetry_badge":
                assert event["text"] == "語音離線"
            return event

        watch_ws.send_json({"type": "set_profile", "profile_id": "gemini"})
        p_ev = receive()
        assert p_ev["type"] == "profile_changed"
        assert p_ev["profile_id"] == "gemini"
        assert p_ev["avatar_id"] == "gemini"
        st_ev = receive()
        assert st_ev["type"] == "status"

        watch_ws.send_json({"type": "pet", "x": 0.5, "y": 0.35})
        emo_ev = receive()
        assert emo_ev == {"type": "emotion", "emotion": "shy"}


def test_rig_layer_classification():
    # Exact See-through canonical layer names (must never confuse *wear with ear!)
    assert classify_layer_role("back hair") == "back_hair"
    assert classify_layer_role("front hair") == "front_hair"
    assert classify_layer_role("topwear") == "body"
    assert classify_layer_role("bottomwear") == "body"
    assert classify_layer_role("legwear") == "body"
    assert classify_layer_role("handwear") == "body"
    assert classify_layer_role("headwear") == "head_acc"
    assert classify_layer_role("earwear") == "dangling_acc"
    assert classify_layer_role("eyewhite") == "eyewhite"
    assert classify_layer_role("irides") == "iris"
    assert classify_layer_role("eyelash") == "eyelash"
    assert classify_layer_role("nose") == "nose"
    assert classify_layer_role("neck") == "neck"
    assert classify_layer_role("eyebrow") == "eyebrow"
    assert classify_layer_role("mouth") == "mouth"
    # Multi-language & custom PSD layer names
    assert classify_layer_role("00_back_hair") == "back_hair"
    assert classify_layer_role("前髪_highlight") == "front_hair"
    assert classify_layer_role("左眼") == "eye_left"
    assert classify_layer_role("eye", cx_norm=0.72) == "eye_right"
    assert classify_layer_role("cat_ear_l") == "ear_left"
    assert classify_layer_role("貓耳", cx_norm=0.68) == "ear_right"
    assert classify_layer_role("mouth_open") == "mouth"
    assert classify_layer_role("腮紅") == "blush"
    assert classify_layer_role("dress_body") == "body"
    assert classify_layer_role("蝴蝶結") == "head_acc"


def _make_png_layer(size: tuple[int, int], box: tuple[int, int, int, int], rgba: tuple[int, int, int, int]) -> bytes:
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    for y in range(box[1], box[3]):
        for x in range(box[0], box[2]):
            img.putpixel((x, y), rgba)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_rig_png_import_update_ws_ota_and_delete(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    # Rig Studio HTML page is served
    studio_res = client.get("/rig")
    assert studio_res.status_code == 200
    assert "/static/rig.js" in studio_res.text

    # Prepare 4 synthetic 1280x1280 RGBA layers (verifies downscaling to 1024px + alpha cropping)
    layers_payload = [
        ("files", ("00_back_hair.png", _make_png_layer((1280, 1280), (200, 150, 824, 900), (40, 60, 120, 255)), "image/png")),
        ("files", ("01_face.png", _make_png_layer((1280, 1280), (350, 280, 674, 650), (255, 224, 200, 255)), "image/png")),
        ("files", ("02_eye_left.png", _make_png_layer((1280, 1280), (400, 420, 470, 480), (96, 165, 250, 255)), "image/png")),
        ("files", ("03_mouth.png", _make_png_layer((1280, 1280), (480, 560, 544, 595), (220, 80, 110, 255)), "image/png")),
    ]

    with client.websocket_connect("/ws/watch") as watch_ws:
        welcome = watch_ws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["rigs"] == {}

        imp = client.post("/api/rigs/luna/import", files=layers_payload)
        assert imp.status_code == 200
        rig = imp.json()["rig"]
        assert rig["canvas_w"] == 1024 and rig["canvas_h"] == 1024
        assert [l["role"] for l in rig["layers"]] == ["back_hair", "face", "eye_left", "mouth"]
        assert "anchors" in rig and len(rig["anchors"]["head_pivot"]) == 2
        assert rig["physics"]["overlay_mouth"] is True

        # Watch receives instant Wi-Fi OTA notification
        ota_ev = watch_ws.receive_json()
        assert ota_ev["type"] == "rig_updated"
        assert ota_ev["avatar_id"] == "luna"
        assert ota_ev["version"] == rig["version"]

        # Verify metadata + binary PNG asset download (what Watch RigSyncManager fetches)
        meta = client.get("/api/rigs/luna").json()
        assert meta["exists"] is True
        first_file = meta["rig"]["layers"][0]["file"]
        png_resp = client.get(f"/api/rigs/luna/assets/{first_file}")
        assert png_resp.status_code == 200
        assert png_resp.content[:8] == b"\x89PNG\r\n\x1a\n"

        # Update framing & verify version bumps + watch receives OTA sync
        upd = client.post("/api/rigs/luna", json={"framing": {"scale": 1.25, "offset_y": -0.05}})
        assert upd.status_code == 200
        assert upd.json()["rig"]["framing"]["scale"] == 1.25
        upd_ev = watch_ws.receive_json()
        assert upd_ev["type"] == "rig_updated"

        # Delete rig & verify watch falls back
        dl = client.delete("/api/rigs/luna")
        assert dl.status_code == 200 and dl.json()["removed"] is True
        del_ev = watch_ws.receive_json()
        assert del_ev == {"type": "rig_deleted", "avatar_id": "luna"}
        assert client.get("/api/rigs/luna").json()["exists"] is False


def test_hybrid_stateless_steps_and_thinking_config():
    assert resolve_thinking_config("gemini-3.5-flash-lite") == ("minimal", 320)
    assert resolve_thinking_config("gemini-3.6-flash") == ("minimal", 320)
    assert resolve_thinking_config("gemini-4-hydrogen") == ("low", 1024)

    history = [
        {"role": "system", "content": "ignored system"},
        {"role": "user", "content": "我買了珍奶"},
        {"role": "assistant", "content": "好喝喵！"},
    ]
    steps = build_stateless_steps(history, "剛買了什麼？")
    assert [s["type"] for s in steps] == ["user_input", "model_output", "user_input"]
    assert steps[0]["content"][0]["text"] == "我買了珍奶"
    assert steps[1]["content"][0]["text"] == "好喝喵！"
    assert steps[2]["content"][0]["text"] == "剛買了什麼？"


def test_profile_switch_resets_emotion_to_neutral(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    with client.websocket_connect("/ws/monitor") as mon_ws:
        mon_ws.receive_json()  # welcome
        client.post("/api/pet", json={"x": 0.5, "y": 0.35})
        assert app.state.hub._current_emotion == "shy"

        res = client.post("/api/profiles/gemini/activate")
        assert res.status_code == 200
        assert app.state.hub._current_emotion == "neutral"


def test_character_dedicated_engine_enforcement(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    # By default each built-in character stays uncluttered: 千問 -> [omlx], 哈基米 -> [hybrid, gemini_live]
    r1 = client.post("/api/profiles/qianwen", json={"engine": "gemini_live"})
    assert r1.status_code == 200
    assert r1.json()["engine"] == "omlx"
    assert r1.json()["allowed_engines"] == ["omlx"]

    r2 = client.post("/api/profiles/gemini", json={"engine": "omlx"})
    assert r2.status_code == 200
    assert r2.json()["engine"] == "hybrid"
    assert r2.json()["allowed_engines"] == ["hybrid", "gemini_live"]

    r3 = client.post("/api/profiles/gemini", json={"engine": "gemini_live"})
    assert r3.status_code == 200
    assert r3.json()["engine"] == "gemini_live"

    # Users can explicitly add/remove engines per character anytime via enabled_engines
    r4 = client.post(
        "/api/profiles/qianwen",
        json={"enabled_engines": ["omlx", "openai_compat"], "engine": "openai_compat", "openai_label": "🐋 DeepSeek"},
    )
    assert r4.status_code == 200
    assert r4.json()["engine"] == "openai_compat"
    assert r4.json()["allowed_engines"] == ["omlx", "openai_compat"]
    assert r4.json()["openai_label_display"] == "🐋 DeepSeek"

    # Removing openai_compat cleanly snaps active engine back to remaining enabled engine
    r5 = client.post("/api/profiles/qianwen", json={"enabled_engines": ["omlx"]})
    assert r5.status_code == 200
    assert r5.json()["engine"] == "omlx"
    assert r5.json()["allowed_engines"] == ["omlx"]


def test_access_token_auth_and_watch_remote_push(tmp_path, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.auth import normalize_watch_ws_url

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    assert normalize_watch_ws_url("https://watch.example.com") == "wss://watch.example.com/ws/watch"
    assert normalize_watch_ws_url("watch.example.com") == "wss://watch.example.com/ws/watch"
    assert normalize_watch_ws_url("wss://watch.example.com/ws/watch") == "wss://watch.example.com/ws/watch"

    app = create_app()
    client = ConsolePage(app)

    # Generate high-entropy access token (auto-sets HttpOnly auth cookie on current client)
    gen = client.post("/api/auth/generate-token")
    assert gen.status_code == 200
    token = gen.json()["token"]
    assert len(token) >= 24

    # Fresh unauthenticated client is blocked from APIs & gets redacted /api/health
    anon = TestClient(app)
    assert anon.get("/api/config").status_code == 401
    assert anon.get("/api/profiles").status_code == 401
    h = anon.get("/api/health").json()
    assert h["auth_required"] is True and h["authenticated"] is False
    assert "lan_ips" not in h

    # Unauthenticated Watch WebSocket is closed immediately with 4401
    with anon.websocket_connect("/ws/watch") as bad_ws:
        try:
            bad_ws.receive_json()
            assert False, "Expected 4401 WebSocketDisconnect"
        except WebSocketDisconnect as exc:
            assert exc.code == 4401

    # Browser login endpoint sets cookie and unlocks APIs
    assert anon.post("/api/auth/login", json={"token": "wrong-token"}).status_code == 401
    assert anon.post("/api/auth/login", json={"token": "打錯的金鑰"}).status_code == 401
    assert anon.post("/api/auth/login", json={"token": token}).status_code == 200
    assert anon.get("/api/config").status_code == 200

    # Authenticated Watch connects with Bearer header and receives remote push OTA
    with client.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {token}"}) as watch_ws:
        welcome = watch_ws.receive_json()
        assert welcome["type"] == "welcome"

        push = client.post("/api/remote/push-watch", json={"remote_url": "https://watchbot.example.com"})
        assert push.status_code == 200
        assert push.json()["watch_count"] == 1
        assert push.json()["remote_url"] == "wss://watchbot.example.com/ws/watch"

        sync_ev = watch_ws.receive_json()
        assert sync_ev == {
            "type": "sync_remote_config",
            "remote_url": "wss://watchbot.example.com/ws/watch",
            "access_token": token,
        }


def test_bilingual_japanese_chunker_prompts_and_ref_slots(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.engines.base import BilingualLineChunker, normalize_bilingual_history_for_llm
    from app.engines.omlx_engine import apply_ja_name_phonetics
    from app.profiles import build_effective_system_prompt, default_profiles

    assert apply_ja_name_phonetics("千問と哈基米とハジミ") == "チェンウェンとハージーミーとハージーミー"

    # Alternating JP/ZH lines without `||` (e.g. after Google Search) still auto-pair cleanly!
    ch_alt = BilingualLineChunker()
    alt_out = (
        ch_alt.feed(
            "台湾のニュースだと、副総統の蕭美琴さんが会談したみたいにゃ！\n"
            "臺灣新聞的話，聽說副總統蕭美琴接見了訪問團喵！\n"
            "ご主人様は最近の宇宙開発とか興味ある？\n"
            "主人對最近的太空發展有興趣嗎？"
        )
        + ch_alt.flush()
    )
    assert alt_out == [
        ("台湾のニュースだと、副総統の蕭美琴さんが会談したみたいにゃ！", "臺灣新聞的話，聽說副總統蕭美琴接見了訪問團喵！"),
        ("ご主人様は最近の宇宙開発とか興味ある？", "主人對最近的太空發展有興趣嗎？"),
    ]

    # Stored `JP\n（ZH）` history converts back to `JP||ZH` when fed to LLM in bilingual mode
    norm_hist = normalize_bilingual_history_for_llm([
        {"role": "assistant", "content": "もちろん、ハージーミーのことだよ！\n（當然就是在說哈基米我呀！）"},
    ])
    assert norm_hist[0]["content"] == "もちろん、ハージーミーのことだよ！||當然就是在說哈基米我呀！"

    # Mid-conversation CN -> JP switch adds a transient reminder when prior assistant turn was pure Chinese
    switched_hist = normalize_bilingual_history_for_llm([
        {"role": "user", "content": "大肥魚"},
        {"role": "assistant", "content": "我才不是大肥魚！人家叫汐可啦！"},
        {"role": "user", "content": "真的嗎？"},
    ])
    assert "純日語||台灣繁體中文" in switched_hist[-1]["content"]
    # Once assistant speaks Japanese, no reminder is appended
    already_jp_hist = normalize_bilingual_history_for_llm([
        {"role": "assistant", "content": "本当ですよ！||真的啦！"},
        {"role": "user", "content": "太好了"},
    ])
    assert already_jp_hist[-1]["content"] == "太好了"

    # Mid-conversation JP -> CN switch strips Japanese lines from old bilingual turns & adds transient CN reminder
    from app.engines.base import normalize_chinese_history_for_llm

    raw_jp_history = [
        {"role": "user", "content": "大肥魚。"},
        {
            "role": "assistant",
            "content": "デブ魚なんかじゃないです！シーコですよ！\n（我才不是大肥魚啦！人家叫汐可喔！）\nもう、ご主人様ったら意地悪なんですから。\n（真是的，主人怎麼這樣欺負人家啦。）",
        },
        {"role": "user", "content": "大飛魚，大飛魚。"},
    ]
    cn_norm = normalize_chinese_history_for_llm(raw_jp_history)
    assert cn_norm[1]["content"] == "我才不是大肥魚啦！人家叫汐可喔！\n真是的，主人怎麼這樣欺負人家啦。"
    assert "デブ魚" not in cn_norm[1]["content"]
    assert "純台灣繁體中文模式" in cn_norm[-1]["content"]
    # Never mutates original stored chat history
    assert "デブ魚" in raw_jp_history[1]["content"]
    assert raw_jp_history[-1]["content"] == "大飛魚，大飛魚。"
    # Pure-Chinese history stays clean with no extra reminder
    already_cn = normalize_chinese_history_for_llm([
        {"role": "assistant", "content": "人家是汐可啦！"},
        {"role": "user", "content": "早安"},
    ])
    assert already_cn[-1]["content"] == "早安"

    # Chinese mode system prompt strips Japanese-mode-only custom prompt sections (e.g. 【日語模式稱呼補充】)
    custom_jp_hint_prof = default_profiles()["qianwen"].model_copy(
        update={
            "language_mode": "zh",
            "system_prompt": "你是汐可，可愛的女僕。\n【日語模式稱呼補充】若切換為日語時，自稱「シーコ」。",
        }
    )
    zh_clean_prompt = build_effective_system_prompt(custom_jp_hint_prof)
    assert "你是汐可" in zh_clean_prompt
    assert "シーコ" not in zh_clean_prompt
    assert "日語模式" not in zh_clean_prompt

    # 1) BilingualLineChunker pairs Japanese TTS with Traditional Chinese subtitles cleanly
    ch = BilingualLineChunker()
    p1 = ch.feed("お帰りなさい、ご主人様！||歡迎回來，主人！\n今日は寒いですね。")
    p2 = ch.feed("温かいお茶をどうぞ。||今天很冷呢。請喝杯熱茶吧。")
    p3 = ch.flush()
    all_pairs = p1 + p2 + p3
    assert all_pairs == [
        ("お帰りなさい、ご主人様！", "歡迎回來，主人！"),
        ("今日は寒いですね。", "今天很冷呢。"),
        ("温かいお茶をどうぞ。", "請喝杯熱茶吧。"),
    ]

    # Graceful fallback when LLM omits `||`
    ch2 = BilingualLineChunker()
    fb = ch2.feed("ご主人様、こんにちは！") + ch2.flush()
    assert fb == [("ご主人様、こんにちは！", "ご主人様、こんにちは！")]

    # 2) Effective prompt adapts cleanly for Japanese bilingual vs pure Japanese vs Live + injects live clock
    from datetime import datetime, timezone, timedelta

    fixed_now = datetime(2026, 12, 10, 0, 15, tzinfo=timezone(timedelta(hours=8)))
    prof_zh = default_profiles()["qianwen"]
    zh_prompt = build_effective_system_prompt(prof_zh, now=fixed_now)
    assert "2026年12月10日（週四）00:15 凌晨" in zh_prompt

    prof_ja = default_profiles()["qianwen"].model_copy(update={"language_mode": "ja"})
    ja_bilingual_prompt = build_effective_system_prompt(prof_ja, now=fixed_now)
    assert "||" in ja_bilingual_prompt
    assert "全程嚴格使用台灣繁體中文" not in ja_bilingual_prompt
    assert "||" not in build_effective_system_prompt(prof_ja, Speech("ja", "ja"), now=fixed_now)
    assert "||" not in build_effective_system_prompt(prof_ja, for_live_audio=True, now=fixed_now)

    # 3) Separate CN and JP reference audio slots + WS set_language toggle
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    dummy_wav = pcm16_to_wav_bytes(b"\x01\x00" * 1600, sample_rate=16000)
    up_zh = client.post("/api/voice-profiles/qianwen/ref-audio?lang=zh", files={"file": ("cn.wav", dummy_wav, "audio/wav")})
    up_ja = client.post("/api/voice-profiles/qianwen/ref-audio?lang=ja", files={"file": ("jp.wav", dummy_wav, "audio/wav")})
    assert up_zh.status_code == 200 and up_ja.status_code == 200
    qianwen = next(p for p in client.get("/api/profiles").json()["profiles"] if p["id"] == "qianwen")
    assert qianwen["has_ref_audio"] is True
    assert qianwen["has_ref_audio_ja"] is True
    assert qianwen["ref_audio_file_ja"] == "qianwen_ref_ja.wav"

    with client.websocket_connect("/ws/watch") as watch_ws:
        welcome = watch_ws.receive_json()
        assert welcome["language_mode"] == "zh"
        watch_ws.send_json({"type": "set_language", "language": "ja"})
        p_ev = watch_ws.receive_json()
        while p_ev["type"] == "telemetry_badge":  # the voice service check may report in between
            p_ev = watch_ws.receive_json()
        assert p_ev["type"] == "profile_changed"
        assert p_ev["language_mode"] == "ja"

    # 4) /reset slash command & reset-prompt endpoint preserve voice clips while clearing history
    client.post("/api/profiles/qianwen", json={"system_prompt": "custom prompt"})
    assert client.get("/api/profiles").json()["profiles"][0]["system_prompt"] == "custom prompt"
    rp = client.post("/api/profiles/qianwen/reset-prompt")
    assert rp.status_code == 200
    assert "雪月星庭" in rp.json()["profile"]["system_prompt"]
    assert rp.json()["profile"]["has_ref_audio"] is True

    with client.websocket_connect("/ws/monitor") as mon_ws:
        mon_ws.receive_json()  # welcome
        mon_ws.send_json({"type": "text", "text": "/reset"})
        seen_types = [mon_ws.receive_json()["type"] for _ in range(4)]
        assert "history_cleared" in seen_types


def test_rp_tag_stripper_and_repetition_circuit_breaker():
    from app.engines.base import (
        BilingualLineChunker,
        EmotionParser,
        StreamingRepetitionGuard,
        strip_rp_artifacts,
    )

    # 1) Token-by-token RP tag stripping preserves valid [happy] while stripping ([ooc]), [yawn], [yawning], *sigh*
    ep = EmotionParser()
    raw_rp = (
        "([ooc])\n"
        "[yawn]\n"
        "[happy] (はぁ～……\n"
        "(ふふ、ご主人様。||チェンウェンは夜、ご主人様のお話をずっと聞いていたんですもの。)\n"
        "(啊～……\n"
        "(呵呵，主人。||千問昨天晚上，一直在聽主人說話呀。)\n"
    )
    cleaned_parts = []
    detected = None
    for i in range(0, len(raw_rp), 3):  # simulate 3-char SSE tokens splitting [yawn] & [happy]
        c, emo = ep.feed(raw_rp[i : i + 3])
        if emo:
            detected = emo
        cleaned_parts.append(c)
    cleaned_parts.append(ep.flush())
    clean_stream = "".join(cleaned_parts)

    assert detected == "happy"
    assert "[yawn]" not in clean_stream
    assert "[ooc]" not in clean_stream

    # BilingualLineChunker pairs multi-line JP + ZH cleanly even when model used `||` between JP sentences
    ch = BilingualLineChunker()
    pairs = ch.feed(clean_stream) + ch.flush()
    assert len(pairs) >= 1
    assert all("||" not in jp and "||" not in zh for jp, zh in pairs)
    assert all("ooc" not in jp.lower() and "yawn" not in jp.lower() for jp, _ in pairs)
    # Non-ASCII brackets like [重要] remain untouched
    ep2 = EmotionParser()
    out_cjk = ep2.feed("[重要] 主人請看 *yawns* (ooc: test)（）")[0] + ep2.flush()
    out_cjk = strip_rp_artifacts(out_cjk)
    assert "[重要]" in out_cjk
    assert "yawns" not in out_cjk
    assert "ooc" not in out_cjk.lower()

    # 2) Exact screenshot meltdown: Line 1 clean, Line 2 [yawning] stripped, Line 3 eyeball loop aborted early!
    meltdown = (
        "ご主人様、チェンウェンが少し眠いってお話ししました。||主人，千問剛才說自己有點想睡呢。\n"
        "[yawning]\n"
        "(お eyeball が重いんです……|| Eyes が重いんです……|| eyeball が重いんです……||"
        "お eyeball が重いんです……|| Eyeballs が重いんです……|| Eyeballs が重いんです……||"
        " Eyeballs が重いんです……|| Eyeballs が重いんです……||)"
    )
    guard = StreamingRepetitionGuard(bilingual_mode=True)
    ep3 = EmotionParser()
    ch3 = BilingualLineChunker()
    emitted: list[tuple[str, str]] = []
    tripped_at = -1
    for idx in range(0, len(meltdown), 4):
        tok = meltdown[idx : idx + 4]
        if guard.feed(tok):
            tripped_at = idx
            ch3.discard_pending()
            break
        c, _ = ep3.feed(tok)
        emitted.extend(ch3.feed(c))

    assert guard.tripped is True
    assert tripped_at < len(meltdown)  # stopped early before finishing loop
    assert emitted == [("ご主人様、チェンウェンが少し眠いってお話ししました。", "主人，千問剛才說自己有點想睡呢。")]

    # 3) Normal speech & laughter never falsely trip the repetition guard
    normal_guard = StreamingRepetitionGuard(bilingual_mode=True)
    normal_reply = (
        "[happy] 哈哈哈哈哈哈哈哈！ご主人様、お帰りなさいませ！||哈哈哈哈哈哈哈哈！主人歡迎回來！\n"
        "今日も一日お疲れ様でした。||今天一整天也辛苦您了。\n"
        "温かいお茶を淹れておきましたよ。||我已經為您泡好熱茶囉。"
    )
    assert not any(normal_guard.feed(normal_reply[i : i + 5]) for i in range(0, len(normal_reply), 5))
    assert normal_guard.tripped is False


def test_tts_stability_config_and_short_chunk_merging(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.engines.base import BilingualLineChunker, SentenceChunker

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    # 1) SentenceChunker merges ultra-short opening exclamation ("早安！") into following clause (>= 8 chars)
    sc = SentenceChunker(first_chunk_min_chars=8, normal_min_chars=16)
    out = sc.feed("早安！今天外頭有點起風，記得加件薄外套喔。")
    rem = sc.flush()
    all_s = out + ([rem] if rem else [])
    assert all_s[0].startswith("早安！今天")
    assert all(len(s) >= 8 for s in all_s)

    # 2) BilingualLineChunker merges ultra-short JP fragment ("はい！") into adjacent sentence when min_pair_chars=8
    bc = BilingualLineChunker(min_pair_chars=8)
    pairs = bc.feed("はい！今日はとてもいい天気ですね。||好喔！今天天氣真的超好呢。\n") + bc.flush()
    assert len(pairs) == 1
    assert pairs[0][0] == "はい！ 今日はとてもいい天気ですね。"
    assert pairs[0][1] == "好喔！今天天氣真的超好呢。"

    # 3) Gateway /api/config persists TTS stability controls
    app = create_app()
    client = TestClient(app)
    r_upd = client.post(
        "/api/config",
        json={
            "omlx_tts_temperature": 0.0,
            "omlx_tts_top_k": 1,
            "omlx_tts_top_p": 0.70,
            "omlx_tts_repetition_penalty": 1.05,
            "omlx_tts_min_chunk_chars": 10,
        },
    )
    assert r_upd.status_code == 200
    cfg = r_upd.json()
    assert cfg["omlx_tts_temperature"] == 0.0
    assert cfg["omlx_tts_top_k"] == 1
    assert cfg["omlx_tts_top_p"] == 0.70
    assert cfg["omlx_tts_repetition_penalty"] == 1.05
    assert cfg["omlx_tts_min_chunk_chars"] == 10

    # 4) Watch shake event notifies monitors without polluting chat history
    with client, client.websocket_connect("/ws/monitor") as mon_ws, client.websocket_connect("/ws/watch") as watch_ws:
        mon_ws.receive_json()  # welcome
        watch_ws.receive_json()  # welcome
        mon_ws.receive_json()  # watch_status
        watch_ws.send_json({"type": "shake", "voice_reply": False})
        ev = mon_ws.receive_json()
        assert ev["type"] == "shake_event"
        assert app.state.hub.get_history("qianwen") == []


def test_sqlite_long_term_memory_crud_scopes_prompt_and_reset_safety(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.memory_store import parse_extracted_memories
    from app.profiles import build_effective_system_prompt, default_profiles

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    # 1) Parser robustly handles fenced JSON, empty arrays, invalid scopes, and dedup
    assert parse_extracted_memories("[]", "qianwen") == []
    parsed = parse_extracted_memories(
        '```json\n'
        '[{"scope": "shared", "kind": "core", "content": "主人喜歡喝無糖綠茶", "importance": 5},'
        ' {"scope": "qianwen", "kind": "note", "content": "和千問約好晚上早點睡", "importance": 3},'
        ' {"scope": "unknown_char", "kind": "note", "content": "主人住在台灣", "importance": 4},'
        ' {"scope": "shared", "kind": "note", "content": "主人喜歡喝無糖綠茶！", "importance": 2}]\n'
        '```',
        default_scope="qianwen",
    )
    assert len(parsed) == 3
    assert parsed[0]["scope"] == "shared" and parsed[0]["kind"] == "core"
    assert parsed[1]["scope"] == "qianwen"
    assert parsed[2]["scope"] == "qianwen"  # not known to everybody only because the model got the name wrong

    app = create_app()
    client = TestClient(app)

    # 2) REST CRUD + deduplication + scope isolation (including future characters like "deepseek")
    r_add1 = client.post(
        "/api/memories",
        json={"content": "主人平常使用 Galaxy Watch 8 與 Mac Studio", "scope": "shared", "kind": "core", "importance": 5},
    )
    assert r_add1.status_code == 200 and r_add1.json()["created"] is True
    m1_id = r_add1.json()["memory"]["id"]

    # Duplicate in same scope updates instead of duplicating
    r_dup = client.post(
        "/api/memories",
        json={"content": "主人平常使用 Galaxy Watch 8 與 Mac Studio。", "scope": "shared", "kind": "note", "importance": 3},
    )
    assert r_dup.status_code == 200 and r_dup.json()["created"] is False
    assert r_dup.json()["memory"]["id"] == m1_id
    assert r_dup.json()["memory"]["kind"] == "core"  # preserves core status

    r_add2 = client.post(
        "/api/memories",
        json={"content": "和千問約好今晚 11 點半前睡覺", "scope": "qianwen", "kind": "note", "importance": 4},
    )
    assert r_add2.status_code == 200
    m2_id = r_add2.json()["memory"]["id"]

    # Verify prompt blocks: qianwen sees shared + qianwen; gemini & future deepseek see shared only
    store = app.state.memory_store
    qw_block = store.build_prompt_block("qianwen", profile_name="千問")
    hj_block = store.build_prompt_block("gemini", profile_name="哈基米")
    ds_block = store.build_prompt_block("deepseek", profile_name="深尋")
    assert "Galaxy Watch 8" in qw_block and "11 點半" in qw_block
    assert "Galaxy Watch 8" in hj_block and "11 點半" not in hj_block
    assert "Galaxy Watch 8" in ds_block and "11 點半" not in ds_block

    # Prompt assembly preserves Japanese bilingual format rules AFTER memory block
    prof_ja = default_profiles()["qianwen"].model_copy(update={"language_mode": "ja"})
    full_ja_prompt = build_effective_system_prompt(prof_ja, memory_block=qw_block)
    assert full_ja_prompt.index("Galaxy Watch 8") < full_ja_prompt.index("雙語同步字幕格式")

    # 3) Search, patch, export, and delete
    r_search = client.post("/api/memories/search", json={"query": "11 點半", "by_meaning": False})
    assert len(r_search.json()["memories"]) == 1
    r_patch = client.patch(f"/api/memories/{m2_id}", json={"content": "和千問約好今晚 12 點前睡覺", "kind": "core"})
    assert r_patch.status_code == 200 and r_patch.json()["memory"]["kind"] == "core"

    r_exp = client.get("/api/memories/export")
    assert r_exp.status_code == 200 and "watchbot_memories.json" in r_exp.headers.get("content-disposition", "")
    assert len(r_exp.json()["memories"]) == 2

    # 4) /reset clears short-term chat history while strictly preserving SQLite long-term memory
    with client.websocket_connect("/ws/monitor") as mon_ws:
        welcome = mon_ws.receive_json()
        assert welcome["memory_stats"]["total"] == 2
        mon_ws.send_json({"type": "text", "text": "/reset"})
        seen = [mon_ws.receive_json()["type"] for _ in range(4)]
        assert "history_cleared" in seen
    assert app.state.memory_store.stats()["total"] == 2

    # Delete item
    r_del = client.delete(f"/api/memories/{m2_id}")
    assert r_del.status_code == 200 and app.state.memory_store.stats()["total"] == 1

    # 5) Regression test: HybridEngine must forward the memory-enriched system prompt from history_messages
    import asyncio
    from types import SimpleNamespace
    from app.engines.base import EngineCallbacks

    captured_kwargs: dict = {}

    async def _fake_create(**kwargs):
        captured_kwargs.update(kwargs)

        async def _empty_stream():
            yield SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(usage=None, steps=[]))

        return _empty_stream()

    fake_client = SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=_fake_create)))
    app.state.config_mgr.settings.gemini_api_key = "test-key"
    app.state.config_mgr.settings.gemini_text_model = "gemini-test"
    app.state.hybrid_engine._cached_client = fake_client
    app.state.hybrid_engine._cached_api_key = "test-key"

    async def _noop(*_a, **_kw):
        pass

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )
    sys_with_mem = build_effective_system_prompt(
        default_profiles()["gemini"],
        memory_block=store.build_prompt_block("gemini", profile_name="哈基米"),
    )
    asyncio.run(
        app.state.hybrid_engine.handle_text_turn(
            "你知道我用什麼手錶嗎？",
            [{"role": "system", "content": sys_with_mem}],
            cbs,
        )
    )
    assert "Galaxy Watch 8" in captured_kwargs.get("system_instruction", "")


def test_dynamic_multi_character_crud_and_openai_compat_deepseek(tmp_path, monkeypatch):
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.engines.openai_compat_engine import normalize_openai_base_url

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    # 1) Base URL normalization across DeepSeek, OpenAI, OpenRouter, custom endpoints
    assert normalize_openai_base_url("https://api.deepseek.com") == "https://api.deepseek.com/v1"
    assert normalize_openai_base_url("https://api.deepseek.com/v1/chat/completions") == "https://api.deepseek.com/v1"
    assert normalize_openai_base_url("https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1"

    app = create_app()
    client = TestClient(app)

    # 2) Create a new DeepSeek custom character with API key masking & Watch roster broadcast
    with client.websocket_connect("/ws/watch") as watch_ws:
        welcome = watch_ws.receive_json()
        assert len(welcome["profiles"]) == 2

        r_create = client.post(
            "/api/profiles",
            json={
                "name": "深尋",
                "badge": "🐋",
                "theme_color": "#06b6d4",
                "engine": "openai_compat",
                "openai_preset": "deepseek",
                "openai_base_url": "https://api.deepseek.com/v1",
                "openai_api_key": "sk-secret-deepseek-key",
                "openai_model": "deepseek-chat",
                "ja_name_kana": "ディープシーク",
            },
        )
        assert r_create.status_code == 200
        created = r_create.json()["profile"]
        pid = created["id"]
        assert pid == "deepseek_2"  # plain "deepseek" belongs to a default character
        assert created["openai_api_key"] == "***"  # Never leaks plaintext key
        assert created["openai_api_key_set"] is True
        assert created["builtin"] is False
        assert created["allowed_engines"] == ["openai_compat"]  # Clean uncluttered default!
        assert created["openai_label_display"] == "🐋 DeepSeek"

        # Watch automatically receives updated dynamic roster!
        ev = watch_ws.receive_json()
        assert ev["type"] == "profiles_updated"
        assert [p["id"] for p in ev["profiles"]] == ["qianwen", "gemini", pid]

        # Updating other fields with masked "***" preserves the real stored API key
        r_upd = client.post(f"/api/profiles/{pid}", json={"name": "深尋2", "openai_api_key": "***"})
        assert r_upd.status_code == 200
        assert app.state.profile_mgr.get(pid).openai_api_key == "sk-secret-deepseek-key"

        # Activate custom DeepSeek character and verify custom JP prompt uses its name + katakana
        client.post(f"/api/profiles/{pid}", json={"language_mode": "ja"})
        ja_p = prof_mod.build_effective_system_prompt(app.state.profile_mgr.get(pid))
        assert "ディープシーク" in ja_p and "チェンウェン" not in ja_p

        # A character deletes cleanly & broadcasts
        client.post(f"/api/profiles/{pid}/activate")
        r_del = client.delete(f"/api/profiles/{pid}")
        assert r_del.status_code == 200
        assert app.state.profile_mgr.active_id == "qianwen"
        assert len(client.get("/api/profiles").json()["profiles"]) == 2


def test_model_profiles_crud_migration_and_voice_pipeline(tmp_path, monkeypatch):
    import json
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    # Seed a legacy container-like runtime_config.json + profiles.json (with custom DeepSeek character)
    (tmp_path / "runtime_config.json").write_text(
        json.dumps(
            {
                "omlx_base_url": "http://192.168.1.7:8000",
                "omlx_llm_model": "Qwen3.5-9B",
                "gemini_api_key": "gem-secret-key",
                "gemini_text_model": "gemini-3-flash-preview",
                "gemini_live_model": "gemini-3.8-flash-live-preview",
                "gemini_voice_name": "Aoede",
                "gemini_enable_search": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "profiles.json").write_text(
        json.dumps(
            {
                "active_id": "deepseek",
                "profiles": {
                    "qianwen": {
                        "id": "qianwen",
                        "name": "千問",
                        "engine": "omlx",
                        "language_mode": "ja",
                        "builtin": True,
                    },
                    "gemini": {
                        "id": "gemini",
                        "name": "哈基米",
                        "engine": "hybrid",
                        "language_mode": "ja",
                        "builtin": True,
                    },
                    "deepseek": {
                        "id": "deepseek",
                        "name": "大肥魚",
                        "badge": "🐋",
                        "engine": "openai_compat",
                        "language_mode": "zh",
                        "builtin": False,
                        "openai_preset": "deepseek",
                        "openai_label": "DeepSeek",
                        "openai_base_url": "https://api.deepseek.com/v1",
                        "openai_api_key": "sk-legacy-deepseek-secret",
                        "openai_model": "deepseek-flash",
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    app = create_app()
    client = TestClient(app)

    # 1) Lossless auto-migration creates Qwen, Gemini, DeepSeek model profiles & masks API keys
    r_mp = client.get("/api/model-profiles")
    assert r_mp.status_code == 200
    mps = {m["id"]: m for m in r_mp.json()["model_profiles"]}
    assert set(mps.keys()) >= {"qwen", "gemini", "deepseek"}
    assert mps["qwen"]["name"] == "Qwen"
    assert mps["qwen"]["llm_model"] == "Qwen3.5-9B"
    assert mps["gemini"]["name"] == "Gemini"
    assert mps["gemini"]["llm_api_key"] == "***"
    assert mps["gemini"]["llm_api_key_set"] is True
    assert mps["gemini"]["voice_pipeline"] == "shared_omlx"
    assert mps["deepseek"]["name"] == "DeepSeek"
    assert mps["deepseek"]["llm_model"] == "deepseek-flash"
    assert mps["deepseek"]["llm_api_key"] == "***"
    assert mps["deepseek"]["llm_api_key_set"] is True
    # Real secret preserved internally
    assert app.state.model_mgr.get("deepseek").llm_api_key == "sk-legacy-deepseek-secret"
    assert app.state.model_mgr.get("gemini").llm_api_key == "gem-secret-key"

    # Enriched /api/profiles carries clean display names (Qwen / Gemini / DeepSeek)
    profs = {p["id"]: p for p in client.get("/api/profiles").json()["profiles"]}
    assert profs["qianwen"]["model_profile_name"] == "Qwen"
    assert profs["gemini"]["model_profile_name"] == "Gemini"
    assert profs["deepseek"]["model_profile_name"] == "DeepSeek"

    # 2) Approach A: Toggle Gemini voice_pipeline between shared_omlx (Hybrid) and gemini_live
    r_live = client.post("/api/model-profiles/gemini", json={"voice_pipeline": "gemini_live", "gemini_voice_name": "Kore"})
    assert r_live.status_code == 200
    assert r_live.json()["model_profile"]["voice_pipeline"] == "gemini_live"
    assert r_live.json()["model_profile"]["gemini_voice_name"] == "Kore"
    assert app.state.profile_mgr.get("gemini").engine == "gemini_live"
    assert app.state.config_mgr.settings.gemini_voice_name == "Kore"

    r_hyb = client.post("/api/model-profiles/gemini", json={"voice_pipeline": "shared_omlx"})
    assert r_hyb.status_code == 200
    assert app.state.profile_mgr.get("gemini").engine == "hybrid"

    # 3) Create custom reusable ModelProfile (GPT + custom_omlx voice pipeline), bind character, verify delete guard
    r_new_mp = client.post(
        "/api/model-profiles",
        json={
            "name": "GPT",
            "badge": "🤖",
            "llm_provider": "openai_compat",
            "llm_preset": "openai",
            "llm_base_url": "https://api.openai.com/v1",
            "llm_api_key": "sk-openai-test",
            "llm_model": "gpt-4o-mini",
            "voice_pipeline": "custom_omlx",
            "voice_base_url": "http://192.168.1.8:8000",
            "asr_model": "custom-stt",
            "tts_base_model": "custom-tts",
        },
    )
    assert r_new_mp.status_code == 200
    gpt_mp = r_new_mp.json()["model_profile"]
    gpt_id = gpt_mp["id"]
    assert gpt_mp["llm_api_key"] == "***"
    assert gpt_mp["voice_pipeline"] == "custom_omlx"
    assert gpt_mp["voice_base_url"] == "http://192.168.1.8:8000"
    assert gpt_mp["asr_model"] == "custom-stt"
    assert gpt_mp["tts_base_model"] == "custom-tts"

    # Bind 大肥魚 to the new GPT model profile
    r_bind = client.post("/api/profiles/deepseek", json={"model_profile_id": gpt_id})
    assert r_bind.status_code == 200
    assert r_bind.json()["model_profile_id"] == gpt_id
    assert r_bind.json()["model_profile_name"] == "GPT"

    # Builtin & bound model profiles cannot be deleted
    assert client.delete("/api/model-profiles/qwen").status_code == 400
    assert client.delete(f"/api/model-profiles/{gpt_id}").status_code == 400

    # Rebind back to DeepSeek, then delete GPT cleanly
    client.post("/api/profiles/deepseek", json={"model_profile_id": "deepseek"})
    assert client.delete(f"/api/model-profiles/{gpt_id}").status_code == 200

    # 4) WS /ws/monitor welcome includes model_profiles; /ws/watch welcome includes clean model_name
    with client.websocket_connect("/ws/monitor") as mon_ws:
        welcome = mon_ws.receive_json()
        assert welcome["type"] == "welcome"
        assert "model_profiles" in welcome
        mp_names = {m["id"]: m["name"] for m in welcome["model_profiles"]}
        assert mp_names["qwen"] == "Qwen" and mp_names["gemini"] == "Gemini" and mp_names["deepseek"] == "DeepSeek"

    with client.websocket_connect("/ws/watch") as watch_ws:
        w_welcome = watch_ws.receive_json()
        assert w_welcome["type"] == "welcome"
        assert w_welcome["model_name"] == "DeepSeek"
        w_models = {p["id"]: p["model_name"] for p in w_welcome["profiles"]}
        assert w_models == {"qianwen": "Qwen", "gemini": "Gemini", "deepseek": "DeepSeek"}


def test_deepseek_server_web_search_and_fallback(tmp_path, monkeypatch):
    import asyncio
    import json
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.engines.base import EngineCallbacks, strip_rp_artifacts
    from app.engines.openai_compat_engine import is_deepseek_endpoint

    assert is_deepseek_endpoint("https://api.deepseek.com/v1", "deepseek") is True
    assert is_deepseek_endpoint("https://api.deepseek.com/v1", "custom") is True
    assert is_deepseek_endpoint("https://api.openai.com/v1", "openai") is False
    assert is_deepseek_endpoint("https://openrouter.ai/api/v1", "openrouter") is False
    assert strip_rp_artifacts("台北今天22度[citation:1]【2†source】！") == "台北今天22度！"

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    # Create DeepSeek model profile & bind a character to it
    r_mp = client.post(
        "/api/model-profiles",
        json={
            "id": "deepseek",
            "name": "DeepSeek",
            "badge": "🐋",
            "llm_provider": "openai_compat",
            "llm_preset": "deepseek",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-test",
            "llm_model": "deepseek-flash",
            "llm_enable_search": True,
            "llm_disable_thinking": True,
        },
    )
    assert r_mp.status_code == 200
    r_ch = client.post(
        "/api/profiles",
        json={"id": "deepseek", "name": "大肥魚", "badge": "🐋", "model_profile_id": "deepseek"},
    )
    assert r_ch.status_code == 200
    client.post("/api/profiles/deepseek/activate")

    captured_payloads: list[dict] = []
    reject_tools_once = {"flag": False}

    class _FakeStreamResp:
        def __init__(self, payload: dict):
            self._payload = payload
            if reject_tools_once["flag"] and "tools" in payload:
                self.status_code = 400
            else:
                self.status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aread(self) -> bytes:
            return b'{"error":{"message":"unsupported tool deepseek_web_search"}}'

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"server_tool_calls":[{"index":0}]}}]}'
            yield 'data: {"choices":[{"delta":{"content":"[happy] 台北今天晴朗23度喔！"}}]}'
            yield "data: [DONE]"

    class _FakeHttpClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            captured_payloads.append(dict(json or {}))
            return _FakeStreamResp(json or {})

    app.state.openai_compat_engine._http_client = _FakeHttpClient()

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)

    async def _noop(*_a, **_kw):
        pass

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )

    # 1) Enabled: attaches deepseek_web_search + deepseek_read_url, thinking=disabled & capability hint
    reply, emo = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "台北天氣？",
            [{"role": "system", "content": "你是汐可"}],
            cbs,
        )
    )
    assert "23度" in reply and emo == "happy"
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["thinking"] == {"type": "disabled"}
    assert "deepseek_web_search" in captured_payloads[0]["messages"][0]["content"]
    tool_types = [t["type"] for t in captured_payloads[0]["tools"]]
    assert tool_types == ["deepseek_web_search", "deepseek_read_url"]

    # 2) Graceful HTTP 400 fallback when a model rejects server tools
    captured_payloads.clear()
    reject_tools_once["flag"] = True
    reply2, _ = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "台北天氣？",
            [{"role": "system", "content": "你是汐可"}],
            cbs,
        )
    )
    assert "23度" in reply2
    assert len(captured_payloads) == 2
    assert "tools" in captured_payloads[0] and "tools" not in captured_payloads[1]

    # 3) Disabled search via ModelProfile update omits tools cleanly
    captured_payloads.clear()
    reject_tools_once["flag"] = False
    client.post("/api/model-profiles/deepseek", json={"llm_enable_search": False, "llm_disable_thinking": False})
    asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "早安",
            [{"role": "system", "content": "你是汐可"}],
            cbs,
        )
    )
    assert len(captured_payloads) == 1
    assert "tools" not in captured_payloads[0]
    assert "thinking" not in captured_payloads[0]


def test_xai_grok_responses_web_x_search_and_fallback(tmp_path, monkeypatch):
    import asyncio
    import app.config as cfg_mod
    import app.profiles as prof_mod
    import app.rig_manager as rig_mod
    import app.session_store as ss_mod
    from app.engines.base import EngineCallbacks, strip_rp_artifacts
    from app.engines.openai_compat_engine import is_xai_endpoint

    assert is_xai_endpoint("https://api.x.ai/v1", "xai") is True
    assert is_xai_endpoint("https://api.x.ai/v1", "custom") is True
    assert is_xai_endpoint("https://api.deepseek.com/v1", "deepseek") is False
    assert strip_rp_artifacts("本小姐幫你查過了[[1]](https://x.com/i/status/123)！([weather.com](https://weather.com))") == "本小姐幫你查過了！"

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(rig_mod, "RIGS_DIR", tmp_path / "rigs")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    r_mp = client.post(
        "/api/model-profiles",
        json={
            "id": "grok",
            "name": "Grok",
            "badge": "🦇",
            "llm_provider": "openai_compat",
            "llm_preset": "xai",
            "llm_base_url": "https://api.x.ai/v1",
            "llm_api_key": "xai-test-key",
            "llm_model": "grok-4-1-fast-non-reasoning",
            "llm_enable_search": True,
        },
    )
    assert r_mp.status_code == 200
    r_ch = client.post(
        "/api/profiles",
        json={"id": "grok", "name": "格蘿絲", "badge": "🦇", "theme_color": "#e11d48", "model_profile_id": "grok"},
    )
    assert r_ch.status_code == 200
    client.post("/api/profiles/grok/activate")

    captured: list[tuple[str, dict]] = []
    reject_x_search_once = {"flag": False}

    class _FakeXaiResp:
        def __init__(self, url: str, payload: dict):
            self._url = url
            self._payload = payload
            has_x = any(t.get("type") == "x_search" for t in payload.get("tools", []))
            self.status_code = 400 if (reject_x_search_once["flag"] and has_x) else 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aread(self) -> bytes:
            return b'{"error":{"message":"x_search is not enabled"}}'

        async def aiter_lines(self):
            if self._url.endswith("/responses"):
                yield 'data: {"type":"response.web_search_call.in_progress"}'
                yield 'data: {"type":"response.output_text.delta","delta":"[happy] 哼，這種小事本小姐幫你查到了[[1]](https://x.com/test)！"}'
                yield 'data: {"type":"response.completed"}'
            else:
                yield 'data: {"choices":[{"delta":{"content":"[shy] 誰、誰關心你了啦！"}}]}'
                yield "data: [DONE]"

    class _FakeHttpClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            captured.append((url, dict(json or {})))
            return _FakeXaiResp(url, json or {})

    app.state.openai_compat_engine._http_client = _FakeHttpClient()

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)

    async def _noop(*_a, **_kw):
        pass

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )

    # 1) Search enabled -> routes to /v1/responses with web_search + x_search & strips citation links
    reply, emo = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "X 上今天流行什麼？",
            [{"role": "system", "content": "你是格蘿絲"}],
            cbs,
        )
    )
    assert reply == "哼，這種小事本小姐幫你查到了！" and emo == "happy"
    assert len(captured) == 1
    assert captured[0][0] == "https://api.x.ai/v1/responses"
    assert captured[0][1]["store"] is False
    assert [t["type"] for t in captured[0][1]["tools"]] == ["web_search", "x_search"]
    assert "x_search" in captured[0][1]["input"][0]["content"]

    # 2) If x_search is rejected with 400, retries cleanly keeping web_search
    captured.clear()
    reject_x_search_once["flag"] = True
    reply2, _ = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "最新科技新聞？",
            [{"role": "system", "content": "你是格蘿絲"}],
            cbs,
        )
    )
    assert "幫你查到了" in reply2
    assert len(captured) == 2
    assert [t["type"] for t in captured[1][1]["tools"]] == ["web_search"]

    # 3) Search disabled -> routes to standard /v1/chat/completions (zero tool fees)
    captured.clear()
    reject_x_search_once["flag"] = False
    client.post("/api/model-profiles/grok", json={"llm_enable_search": False})
    reply3, emo3 = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "早安",
            [{"role": "system", "content": "你是格蘿絲"}],
            cbs,
        )
    )
    assert "關心你" in reply3 and emo3 == "shy"
    assert len(captured) == 1
    assert captured[0][0] == "https://api.x.ai/v1/chat/completions"


def test_billing_balance_and_usage_tracking(tmp_path, monkeypatch):
    import asyncio
    import json
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.engines.base import EngineCallbacks
    from app.main import create_app

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)

    # Create DeepSeek, xAI Grok, and OpenRouter model profiles
    r_ds = client.post(
        "/api/model-profiles",
        json={
            "id": "deepseek",
            "name": "DeepSeek",
            "badge": "🐋",
            "llm_provider": "openai_compat",
            "llm_preset": "deepseek",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-ds-test",
            "llm_model": "deepseek-flash",
        },
    )
    assert r_ds.status_code == 200

    r_grok = client.post(
        "/api/model-profiles",
        json={
            "id": "grok",
            "name": "Grok",
            "badge": "🦇",
            "llm_provider": "openai_compat",
            "llm_preset": "xai",
            "llm_base_url": "https://api.x.ai/v1",
            "llm_api_key": "xai-inf-test",
            "llm_model": "grok-4-1-fast-non-reasoning",
        },
    )
    assert r_grok.status_code == 200
    assert r_grok.json()["model_profile"]["billing_api_key_set"] is False

    r_or = client.post(
        "/api/model-profiles",
        json={
            "id": "openrouter",
            "name": "OpenRouter",
            "badge": "🔀",
            "llm_provider": "openai_compat",
            "llm_preset": "openrouter",
            "llm_base_url": "https://openrouter.ai/api/v1",
            "llm_api_key": "sk-or-test",
            "llm_model": "anthropic/claude-sonnet-4",
        },
    )
    assert r_or.status_code == 200

    # Mock outbound billing HTTP responses
    http_calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class _FakeBillingClient:
        is_closed = False

        async def get(self, url, headers=None):
            http_calls.append(url)
            if url == "https://api.deepseek.com/user/balance":
                return _FakeResp(
                    200,
                    {
                        "is_available": True,
                        "balance_infos": [
                            {"currency": "CNY", "total_balance": "18.42", "granted_balance": "2.00", "topped_up_balance": "16.42"}
                        ],
                    },
                )
            if url == "https://openrouter.ai/api/v1/credits":
                return _FakeResp(200, {"data": {"total_credits": 10.0, "total_usage": 9.35}})
            if url == "https://api.x.ai/v1/api-key":
                return _FakeResp(200, {"teamId": "tm_watchbot_999"})
            if url == "https://management-api.x.ai/v1/billing/teams/tm_watchbot_999/prepaid/balance":
                # Inverted sign: "-1000" cents == $10.00 prepaid pool
                return _FakeResp(200, {"total": {"val": "-1000"}, "changes": []})
            if url == "https://management-api.x.ai/v1/billing/teams/tm_watchbot_999/postpaid/invoice/preview":
                # Current active cycle spent $1.25 -> net remaining $8.75
                return _FakeResp(200, {"coreInvoice": {"prepaidCreditsUsed": {"val": "-125"}}})
            return _FakeResp(404, {"error": f"unexpected url {url}"})

    app.state.billing_svc._http_client = _FakeBillingClient()

    # 1) Initial billing summary (Grok without Management Key -> needs_key; DeepSeek & OpenRouter live)
    summary = client.get("/api/billing/summary").json()
    assert summary["ok"] is True
    items = summary["items"]
    assert items["qwen"]["balance"]["status"] == "local_free"
    assert items["gemini"]["balance"]["status"] == "usage_only"
    assert items["deepseek"]["balance"]["status"] == "ok"
    assert items["deepseek"]["balance"]["formatted"] == "¥18.42"
    assert items["deepseek"]["balance"]["low_balance"] is False
    assert items["openrouter"]["balance"]["formatted"] == "$0.65"
    assert items["openrouter"]["balance"]["low_balance"] is True
    assert items["grok"]["balance"]["status"] == "needs_key"

    # 2) Cache check: second non-refresh call should NOT hit DeepSeek HTTP again
    calls_before = len(http_calls)
    res_cached = client.get("/api/model-profiles/deepseek/billing").json()
    assert res_cached["balance"]["cached"] is True
    assert len(http_calls) == calls_before

    # 3) Save xAI Management Key -> masked as '***', preserves secret on '***' update, auto-discovers team_id & computes net balance
    upd = client.post("/api/model-profiles/grok", json={"billing_api_key": "xai-mgmt-secret"}).json()
    assert upd["model_profile"]["billing_api_key_set"] is True
    assert upd["model_profile"]["billing_api_key"] == "***"
    # Sending '***' back keeps the secret intact
    upd2 = client.post("/api/model-profiles/grok", json={"billing_api_key": "***", "name": "Grok"}).json()
    assert upd2["model_profile"]["billing_api_key_set"] is True
    assert app.state.model_mgr.get("grok").billing_api_key == "xai-mgmt-secret"

    grok_bill = client.get("/api/model-profiles/grok/billing?refresh=1").json()
    assert grok_bill["balance"]["status"] == "ok"
    assert grok_bill["balance"]["team_id"] == "tm_watchbot_999"
    assert grok_bill["balance"]["formatted"] == "$8.75"
    assert grok_bill["balance"]["cycle_used_usd"] == 1.25
    assert grok_bill["balance"]["low_balance"] is False

    # 4) UsageStore daily + monthly persistence & real-usage upgrade
    app.state.billing_svc.record_usage("deepseek", input_tokens=400, output_tokens=120, search_calls=1, estimated=False)
    app.state.billing_svc.record_usage("deepseek", input_tokens=300, output_tokens=80, search_calls=0, estimated=True)
    ds_bill = client.get("/api/model-profiles/deepseek/billing").json()
    assert ds_bill["usage"]["today"]["requests"] == 2
    assert ds_bill["usage"]["today"]["total_tokens"] == 900
    assert ds_bill["usage"]["today"]["search_calls"] == 1
    assert ds_bill["usage"]["today"]["estimated"] is False
    assert ds_bill["usage"]["month"]["requests"] == 2

    # 5) Verify OpenAI-compat xAI Responses reports server usage + cost_in_usd_ticks via callbacks.on_usage
    recorded_events: list[dict] = []

    class _FakeXaiUsageResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"type":"response.output_item.added","item":{"type":"web_search_call"}}'
            yield 'data: {"type":"response.output_text.delta","delta":"[happy] 查到了！"}'
            yield (
                'data: {"type":"response.completed","response":{"usage":'
                '{"input_tokens":512,"output_tokens":64,"cost_in_usd_ticks":250000000}}}'
            )

    class _FakeXaiStreamClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            return _FakeXaiUsageResp()

    app.state.openai_compat_engine._http_client = _FakeXaiStreamClient()

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)
    client.post("/api/profiles", json={"name": "格蘿絲", "badge": "🦇", "model_profile_id": "grok"})
    grok_char = next(p for p in client.get("/api/profiles").json()["profiles"] if p["model_profile_id"] == "grok")
    client.post(f"/api/profiles/{grok_char['id']}/activate")

    async def _noop(*_a, **_kw):
        pass

    async def _cap_usage(info: dict):
        recorded_events.append(info)

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
        on_usage=_cap_usage,
    )
    asyncio.run(
        app.state.openai_compat_engine.handle_text_turn(
            "最新消息？",
            [{"role": "system", "content": "你是格蘿絲"}],
            cbs,
        )
    )
    assert len(recorded_events) == 1
    assert recorded_events[0]["model_profile_id"] == "grok"
    assert recorded_events[0]["input_tokens"] == 512
    assert recorded_events[0]["output_tokens"] == 64
    assert recorded_events[0]["search_calls"] == 1
    assert abs(recorded_events[0]["cost_usd"] - 0.025) < 1e-6
    assert recorded_events[0]["estimated"] is False


def test_watch_telemetry_cooldown_state_machine_and_ws_sync(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.main import create_app
    from app.watch_telemetry import WatchTelemetryTracker

    taipei = timezone(timedelta(hours=8))
    t0 = datetime(2026, 12, 14, 16, 0, 0, tzinfo=taipei).timestamp()

    # 1) Pure state-machine checks: neutral read-only vs one-shot cooldown cues
    trk = WatchTelemetryTracker()
    trk.update(heart_rate=74, steps=4520, battery=82, device="galaxy-watch-8", now_ts=t0)

    # Normal values -> strictly read-only, zero proactive cue, zero badge on casual chat
    block_casual, badge_casual = trk.consume_for_turn(user_text="晚餐吃什麼好？", now_ts=t0 + 5)
    assert "心率=74bpm" in block_casual and "今日步數=4,520步" in block_casual
    assert "一次性順口關心" not in block_casual
    assert badge_casual is None

    # Explicit HR query -> surfaces subtle HR badge even without proactive cue
    _, badge_hr_q = trk.consume_for_turn(user_text="我現在心跳多少？", proactive_enabled=False, now_ts=t0 + 10)
    assert badge_hr_q == "❤️ 74 bpm"
    _, badge_steps_q = trk.consume_for_turn(user_text="我今天走了幾步？", proactive_enabled=False, now_ts=t0 + 12)
    assert badge_steps_q == "👟 4,520 步"

    # High HR -> fires ONCE on turn 1, then immediately enters 30-min cooldown (zero nagging on turn 2!)
    trk.update(heart_rate=116, now_ts=t0 + 20)
    b1, bd1 = trk.consume_for_turn(user_text="你好", now_ts=t0 + 25)
    assert "一次性順口關心" in b1 and "116 bpm" in b1
    assert bd1 == "❤️ 116 bpm"

    b2, bd2 = trk.consume_for_turn(user_text="剛剛講到哪裡？", now_ts=t0 + 60)
    assert "一次性順口關心" not in b2
    assert bd2 is None

    # After 30+ min cooldown with fresh high HR -> allowed once again
    trk.update(heart_rate=114, now_ts=t0 + 1850)
    b3, bd3 = trk.consume_for_turn(user_text="好累喔", now_ts=t0 + 1855)
    assert "一次性順口關心" in b3 and bd3 == "❤️ 114 bpm"

    # Steps goal (>= 8000) fires at most once per Taipei day
    trk.update(heart_rate=78, steps=8420, now_ts=t0 + 1900)
    bg1, bdg1 = trk.consume_for_turn(user_text="到家了", now_ts=t0 + 1905)
    assert "突破 8,420 步" in bg1 and bdg1 == "🏆 8,420 步"
    bg2, bdg2 = trk.consume_for_turn(user_text="要洗澡了", now_ts=t0 + 1950)
    assert "一次性順口關心" not in bg2 and bdg2 is None

    # Low steps after 15:00 fires once then enters 3h cooldown
    trk2 = WatchTelemetryTracker()
    trk2.update(heart_rate=72, steps=680, battery=90, now_ts=t0)
    bl1, bdl1 = trk2.consume_for_turn(user_text="好想睡覺", now_ts=t0 + 5)
    assert "680 步" in bl1 and "一次性順口關心" in bl1 and bdl1 == "👟 680 步"
    bl2, bdl2 = trk2.consume_for_turn(user_text="今天天氣好嗎", now_ts=t0 + 120)
    assert "一次性順口關心" not in bl2 and bdl2 is None

    # Stale HR (> 15 min) is automatically excluded
    stale_pub = trk2.public_dict(now_ts=t0 + 1000)
    assert stale_pub["heart_rate"] is None
    assert stale_pub["steps"] == 680

    # 2) End-to-end WS telemetry sync between Watch and Monitor + REST endpoint
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)

    with client, client.websocket_connect("/ws/monitor") as mws:
        welcome = mws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["watch_telemetry"]["has_data"] is False

        with client.websocket_connect("/ws/watch") as wws:
            wws.receive_json()  # welcome
            mws.receive_json()  # watch_status connected
            wws.send_json({"type": "telemetry", "heart_rate": 81, "steps": 5210, "battery": 77, "device": "galaxy-watch-8"})
            tel_ev = mws.receive_json()
            assert tel_ev["type"] == "watch_telemetry"
            assert tel_ev["telemetry"]["heart_rate"] == 81
            assert tel_ev["telemetry"]["steps"] == 5210
            assert tel_ev["telemetry"]["battery"] == 77

    rest_tel = client.get("/api/watch/telemetry").json()
    assert rest_tel["ok"] is True
    assert rest_tel["telemetry"]["heart_rate"] == 81
    assert rest_tel["telemetry"]["steps"] == 5210


def test_memory_extractor_uses_decoupled_model_profile_credentials(tmp_path, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.main import create_app

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)

    # Create a Grok model profile and bind a character that has NO legacy openai_api_key on CharacterProfile
    client.post(
        "/api/model-profiles",
        json={
            "id": "grok",
            "name": "Grok",
            "badge": "🦇",
            "llm_provider": "openai_compat",
            "llm_preset": "xai",
            "llm_base_url": "https://api.x.ai/v1",
            "llm_api_key": "xai-real-mp-key",
            "llm_model": "grok-4-1-fast-non-reasoning",
        },
    )
    created_char = client.post(
        "/api/profiles",
        json={"name": "格蘿絲", "badge": "🦇", "model_profile_id": "grok"},
    ).json()["profile"]
    pid = created_char["id"]
    assert app.state.profile_mgr.get(pid).openai_api_key == ""

    # Seed a short conversation for Grok
    asyncio.run(app.state.hub.add_message("user", "記得我最近晚上十點都會去健身房運動", profile_id=pid))
    asyncio.run(app.state.hub.add_message("assistant", "哼，算你還有點上進心，本小姐記住了！", profile_id=pid))

    captured_auth: list[tuple[str, str, str]] = []

    class _FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"scope":"shared","kind":"note","content":"主人最近晚上十點都會去健身房運動","importance":4}]'
                        }
                    }
                ]
            }

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured_auth.append((url, (headers or {}).get("Authorization", ""), (json or {}).get("model", "")))
            return _FakeResp()

    monkeypatch.setattr(mem_mod.httpx, "AsyncClient", _FakeAsyncClient)

    res = client.post("/api/memories/extract-now", json={"profile_id": pid}).json()
    assert res["ok"] is True
    assert res["provider"] == "openai_compat"
    assert len(res["added"]) == 1
    assert "健身房" in res["added"][0]["content"]
    assert captured_auth == [
        ("https://api.x.ai/v1/chat/completions", "Bearer xai-real-mp-key", "grok-4-1-fast-non-reasoning")
    ]


def test_anthropic_native_engine_streaming_caching_web_search_and_memory(tmp_path, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.engines.anthropic_engine import (
        estimate_anthropic_cost_usd,
        normalize_anthropic_base_url,
        normalize_anthropic_messages,
    )
    from app.engines.base import EngineCallbacks
    from app.main import create_app

    # 1) Normalization & cost math checks
    assert normalize_anthropic_base_url("https://api.anthropic.com/v1/messages") == "https://api.anthropic.com"
    assert normalize_anthropic_base_url("https://api.anthropic.com/v1") == "https://api.anthropic.com"

    sys_txt, convo = normalize_anthropic_messages(
        [
            {"role": "system", "content": "你是克蘿德"},
            {"role": "assistant", "content": "leading assistant dropped"},
            {"role": "user", "content": "第一句"},
            {"role": "user", "content": "第二句"},
            {"role": "assistant", "content": "回覆 A"},
            {"role": "assistant", "content": "回覆 B"},
            {"role": "user", "content": "今天台北天氣？"},
        ]
    )
    assert "克蘿德" in sys_txt
    assert [m["role"] for m in convo] == ["user", "assistant", "user"]
    assert "第一句\n第二句" == convo[0]["content"]
    assert "回覆 A\n回覆 B" == convo[1]["content"]

    cost = estimate_anthropic_cost_usd(
        "claude-haiku-4-5",
        input_tokens=100,
        output_tokens=200,
        cache_read_tokens=1000,
        search_calls=1,
    )
    assert abs(cost - 0.0112) < 1e-6  # (100*1 + 1000*0.1 + 200*5)/1e6 + 0.01 = 0.0112

    # 2) Full Gateway + Anthropic ModelProfile + Character + SSE stream + 400 fallback + usage + MemoryExtractor
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)

    r_mp = client.post(
        "/api/model-profiles",
        json={
            "id": "claude",
            "name": "Claude",
            "badge": "🟠",
            "llm_provider": "anthropic",
            "llm_base_url": "https://api.anthropic.com",
            "llm_api_key": "sk-ant-test-key",
            "llm_model": "claude-haiku-4-5",
            "llm_enable_search": True,
        },
    )
    assert r_mp.status_code == 200
    assert r_mp.json()["model_profile"]["llm_provider"] == "anthropic"

    r_char = client.post(
        "/api/profiles",
        json={"name": "克蘿德", "badge": "🟠", "model_profile_id": "claude"},
    )
    assert r_char.status_code == 200
    cid = r_char.json()["profile"]["id"]
    assert r_char.json()["profile"]["engine"] == "anthropic"
    client.post(f"/api/profiles/{cid}/activate")

    captured_requests: list[tuple[str, dict, dict]] = []

    class _FakeAnthropicStreamResp:
        def __init__(self, status_code: int, lines: list[str] | None = None, err_body: bytes = b""):
            self.status_code = status_code
            self._lines = lines or []
            self._err_body = err_body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aread(self):
            return self._err_body

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class _FakeAnthropicClient:
        is_closed = False

        async def get(self, url, headers=None, timeout=None):
            class _R:
                status_code = 200

                def json(self):
                    return {"data": [{"id": "claude-haiku-4-5"}, {"id": "claude-sonnet-4-6"}]}

                text = ""

            captured_requests.append((f"GET {url}", dict(headers or {}), {}))
            return _R()

        def stream(self, method, url, headers=None, json=None):
            captured_requests.append((f"{method} {url}", dict(headers or {}), dict(json or {})))
            # First call succeeds with Prompt Caching + web_search_20250305 SSE events!
            lines = [
                'event: message_start',
                'data: {"type":"message_start","message":{"usage":{"input_tokens":120,"cache_creation_input_tokens":0,"cache_read_input_tokens":800,"output_tokens":1}}}',
                'event: content_block_start',
                'data: {"type":"content_block_start","index":0,"content_block":{"type":"server_tool_use","name":"web_search"}}',
                'event: content_block_delta',
                'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"[happy] 台北今天 23 度多雲，微風很舒服喔！"}}',
                'event: message_delta',
                'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":35,"server_tool_use":{"web_search_requests":1}}}',
                'event: message_stop',
                'data: {"type":"message_stop"}',
            ]
            return _FakeAnthropicStreamResp(200, lines)

    fake_ant_client = _FakeAnthropicClient()
    monkeypatch.setattr(app.state.anthropic_engine, "_get_http_client", lambda: fake_ant_client)

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)

    # Zero-cost GET /v1/models connection test
    t_res = client.post("/api/model-profiles/claude/test").json()
    assert t_res["ok"] is True
    assert t_res["model_found"] is True
    assert t_res["provider"] == "anthropic"

    # Full turn through /api/send-text (verifies routing to AnthropicEngine + usage recording + Prompt Caching header/body)
    s_res = client.post("/api/send-text", json={"text": "今天台北天氣如何？"}).json()
    assert s_res["ok"] is True
    assert s_res["engine"] == "anthropic"
    assert s_res["emotion"] == "happy"
    assert "23 度" in s_res["reply"]

    post_call = next(c for c in captured_requests if c[0].startswith("POST "))
    assert post_call[0] == "POST https://api.anthropic.com/v1/messages"
    assert post_call[1]["x-api-key"] == "sk-ant-test-key"
    assert post_call[1]["anthropic-version"] == "2023-06-01"
    assert post_call[2]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert post_call[2]["tools"][0]["type"] == "web_search_20250305"

    # Check recorded usage & cost in billing summary
    bill = client.get("/api/model-profiles/claude/billing").json()
    assert bill["billing_provider"] == "anthropic"
    assert bill["usage"]["today"]["requests"] == 1
    assert bill["usage"]["today"]["input_tokens"] == 920
    assert bill["usage"]["today"]["output_tokens"] == 35
    assert bill["usage"]["today"]["search_calls"] == 1
    assert bill["usage"]["today"]["cost_usd"] > 0.01
    assert bill["usage"]["today"]["estimated"] is False

    # Verify HTTP 400 web_search fallback automatically strips tools and retries cleanly
    fallback_bodies: list[dict] = []

    class _FallbackClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            fallback_bodies.append(dict(json or {}))
            if "tools" in (json or {}):
                return _FakeAnthropicStreamResp(400, err_body=b'{"error":{"message":"web_search tool not allowed"}}')
            return _FakeAnthropicStreamResp(
                200,
                [
                    'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"[neutral] 沒問題，降級回純文字模式也正常！"}}',
                    'data: {"type":"message_stop"}',
                ],
            )

    fb_client = _FallbackClient()
    monkeypatch.setattr(app.state.anthropic_engine, "_get_http_client", lambda: fb_client)

    async def _noop(*_a, **_kw):
        pass

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )
    reply2, _ = asyncio.run(
        app.state.anthropic_engine.handle_text_turn("測試降級", [{"role": "system", "content": "sys"}], cbs)
    )
    assert "降級" in reply2
    assert len(fallback_bodies) == 2
    assert "tools" in fallback_bodies[0] and "tools" not in fallback_bodies[1]

    # Verify MemoryExtractor supports Anthropic native API
    mem_calls: list[tuple[str, str]] = []

    class _FakeMemResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "content": [
                    {
                        "type": "text",
                        "text": '[{"scope":"shared","kind":"core","content":"主人最喜歡早上喝冰美式","importance":4}]',
                    }
                ]
            }

    class _FakeMemClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            mem_calls.append((url, (headers or {}).get("x-api-key", "")))
            return _FakeMemResp()

    monkeypatch.setattr(mem_mod.httpx, "AsyncClient", _FakeMemClient)
    ext = client.post("/api/memories/extract-now", json={"profile_id": cid}).json()
    assert ext["ok"] is True
    assert ext["provider"] == "anthropic"
    assert len(ext["added"]) == 1
    assert "冰美式" in ext["added"][0]["content"]
    assert mem_calls == [("https://api.anthropic.com/v1/messages", "sk-ant-test-key")]


def test_affection_system_ooc_proof_tiers_caps_cooldown_and_floor(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient

    from app import affection_store as aff_mod
    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.affection_store import AffectionStore
    from app.main import create_app

    taipei = timezone(timedelta(hours=8))
    t0 = datetime(2026, 12, 14, 20, 0, 0, tzinfo=taipei).timestamp()

    # 1) Pure store mechanics: character-specific start, praise +2, daily cap +8, pet cooldown & cap +3, floor protection
    store = AffectionStore(db_path=tmp_path / "aff_unit.db")

    qw = store.get_state("qianwen", now_ts=t0)
    assert qw["score"] == 25 and qw["level"] == 2 and qw["title"] == "庭中熟客"

    grok = store.get_state("grok", now_ts=t0)
    assert grok["score"] == 12 and grok["level"] == 1 and grok["title"] == "路過的人類"

    # Praise grants +2; normal chat grants +1; daily chat cap caps cleanly at +8
    e1 = store.record_chat_turn("qianwen", "千問你今天超棒的，謝謝你！", now_ts=t0 + 10)
    assert e1["delta"] == 2 and e1["state"]["score"] == 27 and e1["reason"] == "praise"

    for i in range(10):
        store.record_chat_turn("qianwen", f"今天過得還不錯喔第 {i} 句", now_ts=t0 + 20 + i)
    after_cap = store.get_state("qianwen", now_ts=t0 + 40)
    assert after_cap["daily_chat_gain"] == 8
    assert after_cap["score"] == 33  # 25 + 8

    # Pet grants +1, immediate repeat hits 10-min cooldown (delta=0), after 11 min grants +1, capped at +3/day
    p1 = store.record_pet("qianwen", now_ts=t0 + 100)
    assert p1["delta"] == 1 and p1["state"]["score"] == 34
    p_cd = store.record_pet("qianwen", now_ts=t0 + 150)
    assert p_cd["delta"] == 0 and p_cd["state"]["score"] == 34
    p2 = store.record_pet("qianwen", now_ts=t0 + 800)
    p3 = store.record_pet("qianwen", now_ts=t0 + 1500)
    p4 = store.record_pet("qianwen", now_ts=t0 + 2200)
    assert p2["delta"] == 1 and p3["delta"] == 1 and p4["delta"] == 0
    assert p4["state"]["daily_pet_gain"] == 3 and p4["state"]["score"] == 36

    # Level-up & Level-Floor Protection (Option B): promote to Lv.3 (score=40), then tease/shake -> NEVER drops below 40!
    up = store.set_score("qianwen", 41, now_ts=t0 + 2300)
    assert up["leveled_up"] is True and up["state"]["level"] == 3 and up["state"]["title"] == "知心茶友"

    dec1 = store.record_chat_turn("qianwen", "你好笨喔吵死了", allow_decrease=True, now_ts=t0 + 2310)
    assert dec1["delta"] == -1 and dec1["state"]["score"] == 40 and dec1["state"]["level"] == 3

    # Already at Lv.3 floor (40): another rude message or shake MUST NOT drop to 39 (Lv.2)!
    dec2 = store.record_chat_turn("qianwen", "滾開討厭鬼", allow_decrease=True, now_ts=t0 + 2320)
    assert dec2["delta"] == 0 and dec2["state"]["score"] == 40 and dec2["state"]["level"] == 3

    shk_floor = store.record_shake("qianwen", allow_decrease=True, now_ts=t0 + 2330)
    assert shk_floor["delta"] == 0 and shk_floor["state"]["score"] == 40 and shk_floor["state"]["level"] == 3

    # Above floor: shake reduces by -1 and respects 10-min shake cooldown
    store.set_score("qianwen", 45, now_ts=t0 + 2400)
    shk1 = store.record_shake("qianwen", allow_decrease=True, now_ts=t0 + 3100)
    assert shk1["delta"] == -1 and shk1["state"]["score"] == 44
    shk_cd = store.record_shake("qianwen", allow_decrease=True, now_ts=t0 + 3150)
    assert shk_cd["delta"] == 0 and shk_cd["state"]["score"] == 44

    # OOC-proof prompt block explicitly locks core persona and injects current tier guidance
    block = store.build_prompt_block("qianwen", enabled=True)
    assert "絕不 OOC" in block
    assert "Lv.3" in block and "知心茶友" in block
    assert store.build_prompt_block("qianwen", enabled=False) == ""

    # 2) End-to-end Gateway REST + WebSocket broadcast (Monitor + Watch)
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")
    monkeypatch.setattr(aff_mod, "AFFECTION_DB_PATH", tmp_path / "affection.db")

    app = create_app()
    client = TestClient(app)

    all_aff = client.get("/api/affection").json()
    assert all_aff["ok"] is True
    assert all_aff["items"]["qianwen"]["level"] == 2
    assert all_aff["items"]["gemini"]["score"] == 30

    with client, client.websocket_connect("/ws/monitor") as mws:
        m_welcome = mws.receive_json()
        assert m_welcome["affection"]["level"] == 2
        assert m_welcome["profile"]["affection"]["score"] == 25

        with client.websocket_connect("/ws/watch") as wws:
            w_welcome = wws.receive_json()
            assert w_welcome["affection"]["score"] == 25
            assert mws.receive_json()["type"] == "watch_status"

            # Manual slider adjustment via REST broadcasts affection_updated to both Watch & Monitor
            upd = client.post("/api/affection/qianwen", json={"score": 68}).json()
            assert upd["ok"] is True
            assert upd["leveled_up"] is True
            assert upd["state"]["level"] == 4

            m_ev = mws.receive_json()
            w_ev = wws.receive_json()
            assert m_ev["type"] == "affection_updated" and m_ev["affection"]["level"] == 4
            assert w_ev["type"] == "affection_updated" and w_ev["leveled_up"] is True

            # Reset returns to initial score (25)
            rst = client.post("/api/affection/qianwen", json={"reset": True}).json()
            assert rst["state"]["score"] == 25 and rst["state"]["level"] == 2


def test_searxng_search_and_omlx_function_calling(tmp_path: Path, monkeypatch):
    """P1-1: SearXNG JSON normalization/403 handling and OmlxEngine streaming tool_calls loop."""
    import asyncio

    from app import config as cfg_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import web_search as ws_mod
    from app.engines.base import EngineCallbacks
    from app.engines.omlx_engine import OmlxEngine

    assert ws_mod.normalize_searxng_url("192.168.1.23:8888/search") == "http://192.168.1.23:8888"
    assert ws_mod.normalize_searxng_url("https://search.example.com/") == "https://search.example.com"
    assert ws_mod.strip_urls_for_speech("參考 [中央氣象署](https://www.cwa.gov.tw) [1] 今天 20 度 https://foo.bar") == "參考 中央氣象署 今天 20 度"

    # 1) Direct searxng_search: deduplication, score sorting, answers, and 403 handling
    class FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    class FakeHttp:
        def __init__(self, resp: FakeResp):
            self._resp = resp
            self.calls = []

        async def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append((url, params))
            return self._resp

    ok_http = FakeHttp(
        FakeResp(
            200,
            {
                "results": [
                    {"title": "低分結果", "url": "https://a.example/1", "content": "次要內容", "score": 0.4, "engine": "ddg"},
                    {"title": "臺北市氣象預報", "url": "https://cwa.gov.tw/tpe", "content": "今日 18-20 度陰短暫雨", "score": 2.5, "engines": ["google cse", "duckduckgo"]},
                    {"title": "臺北市氣象預報重複", "url": "https://cwa.gov.tw/tpe/", "content": "重複網址應去除", "score": 1.8},
                ],
                "answers": ["台北目前約 19°C"],
            },
        )
    )
    sr = asyncio.run(ws_mod.searxng_search("192.168.1.23:8888", "台北天氣", max_results=3, client=ok_http))
    assert sr["ok"] is True
    assert sr["count"] == 2  # deduplicated trailing slash
    assert sr["results"][0]["title"] == "臺北市氣象預報"
    assert "18-20 度" in sr["formatted"]
    assert "台北目前約 19°C" in sr["formatted"]

    err_http = FakeHttp(FakeResp(403, {}))
    sr403 = asyncio.run(ws_mod.searxng_search("192.168.1.23:8888", "台北天氣", client=err_http))
    assert sr403["ok"] is False and "403" in sr403["error"]

    # 2) OmlxEngine streaming tool_calls round-trip -> SearXNG -> final spoken reply
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")

    settings = cfg_mod.GatewaySettings(
        omlx_base_url="http://mock-omlx:8000/v1",
        searxng_base_url="http://192.168.1.23:8888",
        searxng_max_results=3,
    )
    prof_mgr = prof_mod.ProfileManager()
    mp_mgr = mp_mod.ModelProfileManager(settings, profile_mgr=prof_mgr)
    engine = OmlxEngine(lambda: settings, profile_mgr=prof_mgr, model_mgr=mp_mgr)

    seen_payloads: list[dict] = []
    seen_queries: list[str] = []

    async def fake_searxng(base_url, query, **kwargs):
        seen_queries.append(query)
        return {
            "ok": True,
            "query": query,
            "count": 1,
            "latency_ms": 42.0,
            "results": [{"title": "中央氣象署", "domain": "cwa.gov.tw", "snippet": "台北今日 18 到 20 度，陰有短暫雨"}],
            "formatted": "搜尋關鍵字：台北天氣\n搜尋結果：\n1. 中央氣象署（cwa.gov.tw）：台北今日 18 到 20 度，陰有短暫雨",
        }

    monkeypatch.setattr("app.engines.omlx_engine.searxng_search", fake_searxng)

    class FakeStreamResp:
        def __init__(self, lines: list[str], status_code: int = 200):
            self.status_code = status_code
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        async def aread(self):
            return b"bad request"

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class FakeStreamClient:
        def stream(self, method, url, headers=None, json=None):
            seen_payloads.append(json)
            if len(seen_payloads) == 1:
                # Round 1: chunked OpenAI streaming tool_calls
                c1 = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "'}}]}}]}
                c2 = {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '台北今天天氣"}'}}]}}]}
                return FakeStreamResp([f"data: {json_dumps(c1)}", f"data: {json_dumps(c2)}", "data: [DONE]"])
            # Round 2: final spoken answer with emotion tag
            c3 = {"choices": [{"delta": {"content": "[happy] 台北今天大約十八到二十度，出門記得帶把傘喔。"}}], "usage": {"prompt_tokens": 120, "completion_tokens": 25}}
            return FakeStreamResp([f"data: {json_dumps(c3)}", "data: [DONE]"])

    import json as _json
    json_dumps = _json.dumps

    monkeypatch.setattr(engine, "_get_http_client", lambda: FakeStreamClient())

    async def fake_synth(text, profile=None, language_override=None):
        return b""

    monkeypatch.setattr(engine, "synthesize_sentence", fake_synth)

    usage_events: list[dict] = []
    emotions: list[str] = []

    async def _noop(*args, **kwargs):
        return None

    async def _on_em(e: str):
        emotions.append(e)

    async def _on_usage(u: dict):
        usage_events.append(u)

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_on_em,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
        on_usage=_on_usage,
    )

    reply, emotion = asyncio.run(
        engine.handle_text_turn(
            "今天台北幾度？",
            [{"role": "system", "content": "你是千問。"}],
            cbs,
        )
    )
    assert seen_queries == ["台北今天天氣"]
    assert len(seen_payloads) == 2
    assert "tools" in seen_payloads[0]
    assert "web_search" in seen_payloads[0]["messages"][0]["content"]
    assert any(m.get("role") == "tool" and "18 到 20 度" in m.get("content", "") for m in seen_payloads[1]["messages"])
    assert "十八到二十度" in reply
    assert emotion == "happy"
    assert usage_events and usage_events[0]["search_calls"] == 1


def test_memory_v2_hybrid_rrf_and_semantic_dedup(tmp_path: Path):
    """P1-2: Vector pack/cosine math, FTS5 + Vector RRF hybrid ranking, core guarantee, and semantic dedup."""
    from app.embeddings import batch_cosine_similarities, cosine_similarity_blobs, pack_embedding, unpack_embedding
    from app.memory_store import MemoryStore

    # 1) Embedding pack / cosine sanity
    v_coffee = pack_embedding([1.0, 0.0, 0.0, 0.0])
    v_coffee_near = pack_embedding([0.96, 0.28, 0.0, 0.0])  # cos ~ 0.96
    v_weather = pack_embedding([0.0, 1.0, 0.0, 0.0])
    v_server = pack_embedding([0.0, 0.0, 1.0, 0.0])
    v_game = pack_embedding([0.0, 0.0, 0.0, 1.0])

    assert len(unpack_embedding(v_coffee)) == 4
    assert cosine_similarity_blobs(v_coffee, v_coffee_near) > 0.94
    assert abs(cosine_similarity_blobs(v_coffee, v_weather)) < 1e-5
    sims = batch_cosine_similarities(v_coffee, [v_weather, v_coffee_near, v_server])
    assert sims[1] > 0.94 and abs(sims[0]) < 1e-5

    # 2) Store + FTS5 + Semantic Deduplication
    store = MemoryStore(db_path=tmp_path / "memory_v2.db")
    m_core, c0 = store.add_memory(
        "主人住在台灣台中",
        scope="shared",
        kind="core",
        importance=5,
        embedding=v_weather,
        embedding_model="omlx:test-emb",
    )
    assert c0 is True

    m_cof1, c1 = store.add_memory(
        "主人每天早上喜歡喝冰美式咖啡",
        scope="shared",
        kind="note",
        importance=3,
        source="auto",
        embedding=v_coffee,
        embedding_model="omlx:test-emb",
        semantic_dedup_threshold=0.86,
    )
    assert c1 is True

    # Near-duplicate phrasing with cosine ~0.96 MUST merge instead of creating a duplicate row!
    m_cof2, c2 = store.add_memory(
        "主人平常習慣喝冰美式黑咖啡提神",
        scope="shared",
        kind="note",
        importance=4,
        source="auto",
        embedding=v_coffee_near,
        embedding_model="omlx:test-emb",
        semantic_dedup_threshold=0.86,
    )
    assert c2 is False
    assert m_cof2["id"] == m_cof1["id"]
    assert m_cof2.get("semantic_merged") is True
    assert m_cof2["importance"] == 4

    # Add several unrelated higher-importance notes so max_items=2 forces Hybrid RRF selection
    store.add_memory("主人用 PVE LXC 200 跑星語伺服器", scope="shared", kind="note", importance=5, embedding=v_server, embedding_model="omlx:test-emb")
    store.add_memory("主人最近在玩原神收集角色語音", scope="shared", kind="note", importance=5, embedding=v_game, embedding_model="omlx:test-emb")
    store.add_memory("主人周末喜歡看科技開箱影片", scope="shared", kind="note", importance=5, embedding=v_weather, embedding_model="omlx:test-emb")

    st = store.stats(active_embedding_model="omlx:test-emb")
    assert st["total"] == 5 and st["core"] == 1 and st["embedded"] == 5 and st["fts_enabled"] is True

    # 3) Core-guaranteed + Hybrid RRF retrieval for coffee question (even with lower importance than server/game!)
    picked = store.retrieve_for_profile(
        "qianwen",
        query_text="我平常都喝什麼提神飲品？",
        query_embedding=v_coffee,
        embedding_model="omlx:test-emb",
        max_items=2,
        retrieval_mode="hybrid",
    )
    assert len(picked) == 2
    assert picked[0]["id"] == m_core["id"]  # core memory ALWAYS preserved
    assert picked[1]["id"] == m_cof1["id"]  # semantic vector pulled coffee memory above importance=5 notes!

    # 4) Pure lexical FTS5 + bigram search (even WITHOUT query_embedding) finds PVE LXC 200
    lex_res = store.search_hybrid("LXC 200 伺服器", query_embedding=None, limit=5)
    assert lex_res and "LXC 200" in lex_res[0]["content"]
    assert lex_res[0]["matched_by"] == "fts"


def test_memory_v2_and_searxng_rest_endpoints(tmp_path: Path, monkeypatch):
    """End-to-end REST tests for /api/test-searxng and Memory V2 (/search, /reindex, /test-embedding)."""
    from app import affection_store as aff_mod
    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.embeddings import pack_embedding
    from app.main import create_app

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")
    monkeypatch.setattr(aff_mod, "AFFECTION_DB_PATH", tmp_path / "affection.db")

    app = create_app()

    # Deterministic mock embedder mapping keywords to orthogonal unit vectors
    async def fake_embed_batch(texts, timeout=8.0, settings=None, failures=None):
        blobs = []
        for t in texts:
            if "咖啡" in t or "拿鐵" in t or "喝" in t:
                blobs.append(pack_embedding([1.0, 0.0, 0.0]))
            elif "貓" in t or "寵物" in t:
                blobs.append(pack_embedding([0.0, 1.0, 0.0]))
            else:
                blobs.append(pack_embedding([0.0, 0.0, 1.0]))
        return blobs, "omlx:mock-qwen-emb"

    monkeypatch.setattr(app.state.embedding_client, "embed_batch", fake_embed_batch)
    monkeypatch.setattr(app.state.embedding_client, "active_model_key", lambda s=None: "omlx:mock-qwen-emb")

    async def fake_test_sx(base_url, query="taipei weather"):
        return {"ok": True, "url": f"{base_url}/search", "latency_ms": 12.5, "count": 3, "engines": ["google cse"]}

    monkeypatch.setattr("app.routes.system.test_searxng_connection", fake_test_sx)

    client = TestClient(app)

    # 1) SearXNG config & test endpoint
    cfg_res = client.post("/api/config", json={"searxng_base_url": "192.168.1.23:8888"}).json()
    assert cfg_res["searxng_base_url"] == "http://192.168.1.23:8888"
    sx_res = client.post("/api/test-searxng", json={}).json()
    assert sx_res["ok"] is True and sx_res["count"] == 3

    # 2) Auto-embed on POST /api/memories + Hybrid search
    r1 = client.post("/api/memories", json={"content": "主人最喜歡喝燕麥拿鐵", "scope": "shared", "kind": "note"}).json()
    r2 = client.post("/api/memories", json={"content": "主人家裡養了一隻橘貓", "scope": "shared", "kind": "note"}).json()
    assert r1["ok"] is True and r1["memory"]["has_embedding"] is True
    assert r2["ok"] is True and r2["stats"]["embedded"] == 2

    sr = client.post("/api/memories/search", json={"query": "想喝杯咖啡", "limit": 5}).json()
    assert sr["ok"] is True and sr["used_vector"] is True
    assert "燕麥拿鐵" in sr["results"][0]["content"]
    assert sr["results"][0]["vec_sim"] >= 0.99

    # 3) Reindex endpoint rebuilds FTS5 & backfills missing embeddings
    app.state.memory_store.add_memory("主人常用 Mac Studio 跑本地模型", scope="shared", kind="note")
    assert client.get("/api/memories").json()["stats"]["embedded"] == 2
    ri = client.post("/api/memories/reindex", json={"force_all": False}).json()
    assert ri["ok"] is True and ri["embedded_now"] == 1 and ri["stats"]["embedded"] == 3


def test_anthropic_japanese_web_search_ordering_and_pre_search_discard(tmp_path: Path, monkeypatch):
    """Ensure Anthropic web_search hint never overrides Japanese bilingual rules & discards pre-search filler."""
    import asyncio
    import json as _json

    from app import config as cfg_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app.engines.anthropic_engine import AnthropicEngine, _inject_anthropic_search_hint
    from app.engines.base import EngineCallbacks
    from app.engines.omlx_engine import OmlxEngine

    # 1) Search hint must be inserted BEFORE Japanese/bilingual format rules
    sample_sys = (
        "你是克蘿伊。\n\n"
        "【重要：目前為日本語語音模式（請覆蓋前面的語言要求）】\n必須用日語回答。\n\n"
        "【雙語同步字幕格式（務必嚴格遵守）】\n每行用 || 分隔。"
    )
    injected = _inject_anthropic_search_hint(sample_sys, Speech("zh"))
    assert injected.index("【即時聯網查詢能力】") < injected.index("【重要：目前為日本語語音模式")
    assert injected.index("【即時聯網查詢能力】") < injected.index("【雙語同步字幕格式")

    # 2) Pre-search narration before `server_tool_use` must be discarded cleanly
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")

    settings = cfg_mod.GatewaySettings()
    prof_mgr = prof_mod.ProfileManager()
    mp_mgr = mp_mod.ModelProfileManager(settings, profile_mgr=prof_mgr)
    mp = mp_mgr.create(
        mp_mod.ModelProfileCreate(
            id="claude",
            name="Claude",
            badge="📙",
            llm_provider="anthropic",
            llm_api_key="sk-ant-test",
            llm_model="claude-haiku-5-5",
            llm_enable_search=True,
            llm_disable_thinking=True,
        )
    )
    prof = prof_mgr.create(
        prof_mod.CharacterProfileCreate(
            id="claude",
            name="小克",
            badge="📙",
            engine="anthropic",
            model_profile_id=mp.id,
            language_mode="ja",
        )
    )
    prof_mgr.activate(prof.id)

    omlx = OmlxEngine(lambda: settings, profile_mgr=prof_mgr, model_mgr=mp_mgr)
    spoken: list[str] = []

    async def fake_synth(text, profile=None, language_override=None):
        spoken.append(text)
        return b""

    monkeypatch.setattr(omlx, "synthesize_sentence", fake_synth)
    ant = AnthropicEngine(lambda: settings, omlx, profile_mgr=prof_mgr, model_mgr=mp_mgr)

    sse_events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 100}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "讓我先查一下台中今天的天氣，請稍等。\n"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "server_tool_use", "name": "web_search"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "[happy] 今日の台中は23度から29度くらいですわ。||今天台中氣溫大約23到29度喔。\n"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40, "server_tool_use": {"web_search_requests": 1}}},
        {"type": "message_stop"},
    ]

    class FakeResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for ev in sse_events:
                yield f"data: {_json.dumps(ev, ensure_ascii=False)}"

    class FakeClient:
        def stream(self, method, url, headers=None, json=None):
            return FakeResp()

    monkeypatch.setattr(ant, "_get_http_client", lambda: FakeClient())

    async def _noop(*args, **kwargs):
        return None

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )
    sys_prompt = prof_mod.build_effective_system_prompt(prof)
    reply, emo = asyncio.run(ant.handle_text_turn("今天台中天氣幾度？", [{"role": "system", "content": sys_prompt}], cbs))
    assert "讓我先查一下" not in reply
    assert "今日の台中は23度から29度" in reply
    assert "今天台中氣溫大約23到29度" in reply
    assert emo == "happy"
    assert all("讓我先查一下" not in s for s in spoken)


def test_live_model_discovery_across_providers(tmp_path, monkeypatch):
    import httpx
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.main import create_app

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)

    # Configure Gemini, Anthropic, DeepSeek, and custom voice credentials on model profiles
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "gem-stored-key", "llm_model": "gemini-2.5-flash"})
    client.post(
        "/api/model-profiles",
        json={
            "id": "claude",
            "name": "Claude",
            "badge": "📙",
            "llm_provider": "anthropic",
            "llm_api_key": "sk-ant-stored",
            "llm_model": "claude-haiku-4-5",
            "voice_pipeline": "custom_omlx",
            "voice_base_url": "http://10.0.0.5:8000/v1",
            "voice_api_key": "secret-voice-key",
        },
    )
    client.post(
        "/api/model-profiles",
        json={
            "id": "deepseek",
            "name": "DeepSeek",
            "badge": "🐋",
            "llm_provider": "openai_compat",
            "llm_preset": "deepseek",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-ds-stored",
            "llm_model": "deepseek-chat",
        },
    )

    seen_requests: list[tuple[str, dict, dict]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"HTTP {self.status_code}",
                    request=httpx.Request("GET", "https://example.invalid"),
                    response=httpx.Response(self.status_code),
                )

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None, params=None):
            seen_requests.append((url, dict(headers or {}), dict(params or {})))
            if url.endswith(":8000/v1/models"):
                return _FakeResp(
                    200,
                    {
                        "data": [
                            {"id": "Qwen3-ASR-1.7B-8bit"},
                            {"id": "Qwen3-Embedding-0.6B-8bit"},
                            {"id": "Qwen4-35B-A3B-Uncensored-oQ4e-mtp"},
                            {"id": "mlx-community--Qwen3-TTS-12Hz-1.7B-Base-bf16"},
                        ]
                    },
                )
            if "generativelanguage.googleapis.com" in url:
                return _FakeResp(
                    200,
                    {
                        "models": [
                            {"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash", "supportedGenerationMethods": ["generateContent"]},
                            {"name": "models/gemini-3.5-flash-lite", "displayName": "Gemini 3.5 Flash Lite", "supportedGenerationMethods": ["generateContent"]},
                            {"name": "models/gemini-3.8-live", "displayName": "Gemini 3.8 Live", "supportedGenerationMethods": ["bidiGenerateContent"]},
                            {"name": "models/gemini-embedding-001", "displayName": "Gemini Embedding 001", "supportedGenerationMethods": ["embedContent"]},
                        ]
                    },
                )
            if url == "https://api.anthropic.com/v1/models":
                return _FakeResp(
                    200,
                    {
                        "data": [
                            {"id": "claude-haiku-4-5", "display_name": "Claude Haiku 4.5"},
                            {"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6"},
                        ]
                    },
                )
            if url == "https://api.deepseek.com/v1/models":
                return _FakeResp(
                    200,
                    {
                        "data": [
                            {"id": "deepseek-chat"},
                            {"id": "deepseek-reasoner"},
                        ]
                    },
                )
            if url == "https://no-models.example/v1/models":
                return _FakeResp(404, {"error": "not found"})
            return _FakeResp(404, {})

    monkeypatch.setattr(mp_mod.httpx, "AsyncClient", _FakeAsyncClient)

    # 1) oMLX: LLM category puts Qwen4 LLM first, embedding category puts Embedding first, no _ord leak
    r_omlx = client.post("/api/model-profiles/qwen/models", json={"category": "llm"})
    assert r_omlx.status_code == 200
    d_omlx = r_omlx.json()
    assert d_omlx["ok"] is True and d_omlx["count"] == 4
    assert d_omlx["models"][0]["id"] == "Qwen4-35B-A3B-Uncensored-oQ4e-mtp"
    assert d_omlx["models"][0]["category"] == "llm"
    assert all("_ord" not in m for m in d_omlx["models"])

    r_emb = client.post("/api/models/discover", json={"provider": "omlx", "category": "embedding"})
    assert r_emb.json()["models"][0]["id"] == "Qwen3-Embedding-0.6B-8bit"
    assert r_emb.json()["models"][0]["category"] == "embedding"

    # 2) Gemini: stored key reused automatically even via /api/models/discover for embedding
    r_gem = client.post("/api/model-profiles/gemini/models", json={"api_key": "***", "category": "llm"})
    d_gem = r_gem.json()
    assert d_gem["ok"] is True
    assert d_gem["models"][0]["id"] == "gemini-3.5-flash-lite"
    assert seen_requests[-1][1]["x-goog-api-key"] == "gem-stored-key"
    assert "key" not in seen_requests[-1][2]

    r_gem_emb = client.post("/api/models/discover", json={"provider": "gemini", "category": "embedding"})
    assert r_gem_emb.json()["ok"] is True
    assert r_gem_emb.json()["models"][0]["id"] == "gemini-embedding-001"
    assert seen_requests[-1][1]["x-goog-api-key"] == "gem-stored-key"
    assert "key" not in seen_requests[-1][2]

    # 3) Anthropic native /v1/models + custom voice endpoint reusing masked voice_api_key
    r_ant = client.post("/api/model-profiles/claude/models", json={"api_key": "***", "category": "llm"})
    d_ant = r_ant.json()
    assert d_ant["ok"] is True and d_ant["count"] == 2
    assert d_ant["models"][0]["label"] == "Claude Haiku 4.5"
    assert seen_requests[-1][1]["x-api-key"] == "sk-ant-stored"

    r_voice = client.post("/api/model-profiles/claude/models", json={"target": "voice", "api_key": "***", "category": "tts"})
    d_voice = r_voice.json()
    assert d_voice["ok"] is True
    assert d_voice["models"][0]["id"] == "mlx-community--Qwen3-TTS-12Hz-1.7B-Base-bf16"
    assert seen_requests[-1][0] == "http://10.0.0.5:8000/v1/models"
    assert seen_requests[-1][1]["Authorization"] == "Bearer secret-voice-key"

    # 4) OpenAI-compat unsaved key override + graceful 404 fallback
    r_ds = client.post("/api/model-profiles/deepseek/models", json={"api_key": "sk-override-new", "category": "llm"})
    assert r_ds.json()["ok"] is True
    assert [m["id"] for m in r_ds.json()["models"]] == ["deepseek-chat", "deepseek-reasoner"]
    assert seen_requests[-1][1]["Authorization"] == "Bearer sk-override-new"

    r_404 = client.post(
        "/api/models/discover",
        json={"provider": "openai_compat", "base_url": "https://no-models.example/v1", "api_key": "sk-x"},
    )
    assert r_404.json()["ok"] is False
    assert "自行輸入模型名稱" in r_404.json()["error"]


def test_bilingual_katakana_quote_thinking_levels_and_context_summary(tmp_path, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import session_store as ss_mod
    from app import usage_billing as bill_mod
    from app.engines.base import (
        BilingualLineChunker,
        normalize_bilingual_history_for_llm,
        normalize_chinese_history_for_llm,
    )
    from app.engines.hybrid_engine import resolve_thinking_config
    from app.main import create_app

    # 1) Regression: Chinese translation quoting katakana name `「クロエ」` must NOT be misclassified as Japanese
    chunker = BilingualLineChunker(min_pair_chars=4)
    sample = (
        "クロエって呼んでくださって、ありがとうございます、ご主人様。||主人叫我「クロエ」，謝謝你呢。\n"
        "小克、と呼ばれるのも、なんだか嬉しいものですね。||被叫「小克」，也讓人有點開心呢。\n"
    )
    pairs = chunker.feed(sample) + chunker.flush()
    assert len(pairs) == 2
    assert pairs[0] == (
        "クロエって呼んでくださって、ありがとうございます、ご主人様。",
        "主人叫我「クロエ」，謝謝你呢。",
    )
    assert pairs[1] == (
        "小克、と呼ばれるのも、なんだか嬉しいものですね。",
        "被叫「小克」，也讓人有點開心呢。",
    )

    # Alternating-line fallback without `||` also handles quoted katakana cleanly
    chunker2 = BilingualLineChunker(min_pair_chars=4)
    alt = "クロエって呼んでくださってありがとう。\n（叫我「クロエ」，謝謝你呢。）\n"
    pairs2 = chunker2.feed(alt) + chunker2.flush()
    assert pairs2 == [("クロエって呼んでくださってありがとう。", "叫我「クロエ」，謝謝你呢。")]

    # Glued multi-pair single-line bilingual replies (e.g. glm-4.7-flash omitting newlines between pairs)
    chunker3 = BilingualLineChunker(min_pair_chars=4)
    glued_a = "こんにちは、ご主人様。||你好呀，主人。お腹すいたなぁ……もう少し眠りたいなぁ。||肚子好餓啊……好想再多睡一會兒。"
    pairs3 = chunker3.feed(glued_a) + chunker3.flush()
    assert pairs3 == [
        ("こんにちは、ご主人様。", "你好呀，主人。"),
        ("お腹すいたなぁ……もう少し眠りたいなぁ。", "肚子好餓啊……好想再多睡一會兒。"),
    ]

    chunker4 = BilingualLineChunker(min_pair_chars=4)
    glued_b = "こんにちは、ご主人様。||你好呀，主人。お腹すいたなぁ……もう少し眠りたいなぁ。肚子好餓啊……好想再多睡一會兒。"
    pairs4 = chunker4.feed(glued_b) + chunker4.flush()
    assert pairs4 == [
        ("こんにちは、ご主人様。", "你好呀，主人。"),
        ("お腹すいたなぁ……もう少し眠りたいなぁ。", "肚子好餓啊……好想再多睡一會兒。"),
    ]

    from app.profiles import CharacterProfile, build_effective_system_prompt
    glm_prof = CharacterProfile(
        id="glm", name="狐子", badge="🦊", avatar_id="glm",
        language_mode="ja", ja_name_kana="ココ",
        system_prompt=(
            "你是「狐子」（日語讀音ココ）。\n"
            "請全程嚴格使用台灣繁體中文（正體字）與台灣日常口語詞彙。\n"
            "每一則回覆最開頭請放一個情緒標籤，例如：[happy] 唔……主人叫狐子嗎？"
        ),
    )
    glm_ja_prompt = build_effective_system_prompt(glm_prof)
    assert "主人叫狐子嗎" not in glm_ja_prompt
    assert "ココ" in glm_ja_prompt

    # History normalizers preserve `「クロエ」` Chinese lines cleanly in both directions
    hist_bilingual = [
        {"role": "assistant", "content": "クロエって呼んでありがとう。\n（主人叫我「クロエ」，謝謝你呢。）"},
        {"role": "user", "content": "早安"},
    ]
    norm_jp = normalize_bilingual_history_for_llm(hist_bilingual)
    assert norm_jp[0]["content"] == "クロエって呼んでありがとう。||主人叫我「クロエ」，謝謝你呢。"
    norm_zh = normalize_chinese_history_for_llm(hist_bilingual)
    assert norm_zh[0]["content"] == "主人叫我「クロエ」，謝謝你呢。"

    # 2) Gemini 4-level thinking resolution across model families
    assert resolve_thinking_config("gemini-3.5-flash-lite", "auto_min") == ("minimal", 320)
    assert resolve_thinking_config("gemini-3.5-flash-lite", "low") == ("low", 1024)
    assert resolve_thinking_config("gemini-3.5-flash-lite", "medium") == ("medium", 1536)
    assert resolve_thinking_config("gemini-3.5-flash-lite", "high") == ("high", 2048)
    assert resolve_thinking_config("gemini-4-hydrogen", "auto_min") == ("low", 1024)
    assert resolve_thinking_config("gemini-3-pro-preview", "medium") == ("high", 2048)

    # 3) ModelProfile persistence for thinking_level + context_turns & rolling context summary
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)

    r_up = client.post(
        "/api/model-profiles/gemini",
        json={"llm_thinking_level": "medium", "llm_context_turns": 6},
    )
    assert r_up.status_code == 200
    assert r_up.json()["model_profile"]["llm_thinking_level"] == "medium"
    assert r_up.json()["model_profile"]["llm_context_turns"] == 6

    # Populate 12 turns (24 messages) on qianwen; with keep_turns=6 -> 12 messages overflow (>= batch 12)
    client.post("/api/model-profiles/qwen", json={"llm_context_turns": 6})
    hub = app.state.hub
    for i in range(12):
        asyncio.run(hub.add_message("user", f"我們討論行程第 {i + 1} 步：想去台南吃牛肉湯", profile_id="qianwen"))
        asyncio.run(hub.add_message("assistant", f"好喔，記下第 {i + 1} 步！", profile_id="qianwen"))

    # Sliding window obeys max_turns=6 (12 messages + 1 system = 13)
    msgs = hub.get_openai_messages("SYS", max_turns=6, profile_id="qianwen")
    assert len(msgs) == 13

    async def _fake_llm(prompt: str, *, profile_id: str):
        assert "台南吃牛肉湯" in prompt
        return "主人與千問先前討論了週末去台南吃牛肉湯的行程規劃，目前已完成前六步討論。", "omlx"

    monkeypatch.setattr(app.state.memory_extractor, "call_lightweight_llm", _fake_llm)
    res_sum = asyncio.run(app.state.context_summarizer.summarize_overflow("qianwen", keep_turns=6, force=False))
    assert res_sum["ok"] is True and res_sum["updated"] is True
    assert res_sum["summary_state"]["summarized_count"] == 12
    assert "牛肉湯" in hub.get_summary_prompt_block("qianwen")

    # Immediately running again finds 0 new overflow (preserves prompt cache!)
    res_again = asyncio.run(app.state.context_summarizer.summarize_overflow("qianwen", keep_turns=6, force=False))
    assert res_again["updated"] is False

    # REST inspection & /api/history/clear wipes rolling summary while keeping memory.db safe
    r_get = client.get("/api/context/summary?profile_id=qianwen")
    assert r_get.status_code == 200 and r_get.json()["keep_turns"] == 6
    assert r_get.json()["summary_state"]["summarized_count"] == 12

    app.state.memory_store.add_memory("主人住在台中", scope="shared", kind="core")
    client.post("/api/history/clear?profile_id=qianwen")
    assert hub.get_summary_prompt_block("qianwen") == ""
    assert app.state.memory_store.stats()["total"] == 1


def test_unified_search_mode_and_cloud_searxng_function_calling(tmp_path, monkeypatch):
    import asyncio
    import json as _json
    from types import SimpleNamespace
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import session_store as ss_mod
    from app import usage_billing as bill_mod
    from app import web_search as ws_mod
    from app.engines.base import EngineCallbacks
    from app.main import create_app

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")

    app = create_app()
    client = TestClient(app)
    client.post("/api/config", json={"searxng_base_url": "http://192.168.1.23:8888"})

    # Check legacy / default resolved_search_mode preservation
    mps = {m["id"]: m for m in client.get("/api/model-profiles").json()["model_profiles"]}
    assert mps["qwen"]["resolved_search_mode"] == "searxng"
    assert mps["gemini"]["resolved_search_mode"] == "native"

    # Mock SearXNG search across all engines
    searx_queries: list[str] = []

    async def _fake_searxng(base_url, query, **kwargs):
        searx_queries.append(query)
        return {
            "ok": True,
            "query": query,
            "results": [{"title": "台中即時天氣", "snippet": "今天晴時多雲 26 度", "domain": "cwa.gov.tw"}],
            "answers": ["台中 26°C"],
        }

    monkeypatch.setattr(ws_mod, "searxng_search", _fake_searxng)

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)

    usage_events: list[dict] = []

    async def _noop(*_a, **_kw):
        pass

    async def _on_usage(ev):
        usage_events.append(ev)

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
        on_usage=_on_usage,
    )

    # 1) xAI Grok switched to SearXNG -> uses /chat/completions + LOCAL_WEB_TOOLS (zero xAI tool fee!)
    client.post(
        "/api/model-profiles",
        json={
            "id": "grok",
            "name": "Grok",
            "badge": "🦇",
            "llm_provider": "openai_compat",
            "llm_preset": "xai",
            "llm_base_url": "https://api.x.ai/v1",
            "llm_api_key": "xai-key",
            "llm_model": "grok-4-1-fast-non-reasoning",
            "llm_search_mode": "searxng",
        },
    )
    client.post("/api/profiles", json={"id": "grok", "name": "格蘿絲", "model_profile_id": "grok"})
    client.post("/api/profiles/grok/activate")

    oai_calls: list[tuple[str, dict]] = []

    class _FakeOaiStream:
        def __init__(self, idx: int):
            self.status_code = 200
            self._idx = idx

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            if self._idx == 0:
                yield 'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"web_search","arguments":"{\\"query\\":\\"台中天氣\\"}"}}]}}]}'
                yield "data: [DONE]"
            else:
                yield 'data: {"choices":[{"delta":{"content":"[happy] 哼，台中現在 26 度，自己記得防曬！"}}]}'
                yield "data: [DONE]"

    class _FakeOaiClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            idx = len(oai_calls)
            oai_calls.append((url, dict(json or {})))
            return _FakeOaiStream(idx)

    app.state.openai_compat_engine._http_client = _FakeOaiClient()
    reply_g, emo_g = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn("台中幾度？", [{"role": "system", "content": "你是格蘿絲"}], cbs)
    )
    assert "26 度" in reply_g and emo_g == "happy"
    assert len(oai_calls) == 2
    assert oai_calls[0][0] == "https://api.x.ai/v1/chat/completions"
    assert oai_calls[0][1]["tools"][0]["function"]["name"] == "web_search"
    assert searx_queries[-1] == "台中天氣"

    # 2) Anthropic Claude switched to SearXNG -> client tool_use + zero Anthropic search fee
    client.post(
        "/api/model-profiles",
        json={
            "id": "claude",
            "name": "Claude",
            "badge": "📙",
            "llm_provider": "anthropic",
            "llm_api_key": "sk-ant-test",
            "llm_model": "claude-haiku-5-5",
            "llm_search_mode": "searxng",
        },
    )
    client.post("/api/profiles", json={"id": "claude", "name": "小克", "model_profile_id": "claude"})
    client.post("/api/profiles/claude/activate")

    ant_calls: list[dict] = []

    class _FakeAntStream:
        def __init__(self, idx: int):
            self.status_code = 200
            self._idx = idx

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            evs = (
                [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 200}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "web_search", "input": {}}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"query":"台中天氣"}'}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}},
                    {"type": "message_stop"},
                ]
                if self._idx == 0
                else [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 300}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "[happy] 台中今天約 26 度喔。"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 30}},
                    {"type": "message_stop"},
                ]
            )
            for ev in evs:
                yield f"data: {_json.dumps(ev, ensure_ascii=False)}"

    class _FakeAntClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            idx = len(ant_calls)
            ant_calls.append(dict(json or {}))
            return _FakeAntStream(idx)

    usage_events.clear()
    monkeypatch.setattr(app.state.anthropic_engine, "_get_http_client", lambda: _FakeAntClient())
    reply_c, emo_c = asyncio.run(
        app.state.anthropic_engine.handle_text_turn("台中幾度？", [{"role": "system", "content": "你是小克"}], cbs)
    )
    assert "26 度" in reply_c and emo_c == "happy"
    assert len(ant_calls) == 2
    assert ant_calls[0]["tools"][0]["name"] == "web_search" and "input_schema" in ant_calls[0]["tools"][0]
    assert ant_calls[1]["messages"][-1]["content"][0]["type"] == "tool_result"
    # Verify SearXNG search did NOT add Anthropic's $0.01/search fee (500 in + 50 out on Haiku = $0.00075)
    assert usage_events and usage_events[-1]["search_calls"] == 1
    assert usage_events[-1]["cost_usd"] < 0.002

    # 3) Gemini Hybrid switched to SearXNG -> function_call + function_result round-trip
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "gem-key", "llm_model": "gemini-test", "llm_search_mode": "searxng"})
    client.post("/api/profiles/gemini/activate")

    gem_calls: list[dict] = []

    async def _fake_gem_create(**kwargs):
        idx = len(gem_calls)
        gem_calls.append(dict(kwargs))

        async def _gen():
            if idx == 0:
                fc_step = SimpleNamespace(type="function_call", id="fc_1", name="web_search", arguments={"query": "台中天氣"})
                yield SimpleNamespace(event_type="step.start", step=fc_step)
                yield SimpleNamespace(event_type="interaction.complete", interaction=SimpleNamespace(usage=None, steps=[fc_step]))
            else:
                yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="[excited] 哈基米查到台中 26 度喵！"))
                yield SimpleNamespace(event_type="interaction.complete", interaction=SimpleNamespace(usage=None, steps=[]))

        return _gen()

    fake_gem_client = SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=_fake_gem_create)))
    monkeypatch.setattr(app.state.hybrid_engine, "_get_client", lambda _k: fake_gem_client)
    reply_h, emo_h = asyncio.run(
        app.state.hybrid_engine.handle_text_turn("台中幾度？", [{"role": "system", "content": "你是哈基米"}], cbs)
    )
    assert "26 度" in reply_h and emo_h == "excited"
    assert len(gem_calls) == 2
    assert gem_calls[0]["tools"][0]["type"] == "function" and gem_calls[0]["tools"][0]["name"] == "web_search"
    assert any(st.get("type") == "function_result" and st.get("call_id") == "fc_1" for st in gem_calls[1]["input"])


def test_prefix_cache_friendly_prompt_ordering_and_anthropic_split():
    from datetime import datetime, timedelta, timezone

    from app.engines.anthropic_engine import _inject_anthropic_search_hint
    from app.profiles import (
        CharacterProfile,
        build_effective_system_prompt,
        split_system_prompt_for_caching,
    )
    from app.web_search import inject_local_web_search_hint

    tz = timezone(timedelta(hours=8))
    t1 = datetime(2026, 12, 15, 1, 51, 0, tzinfo=tz)
    t2 = datetime(2026, 12, 15, 1, 55, 0, tzinfo=tz)

    prof = CharacterProfile(
        id="claude",
        name="小克",
        language_mode="ja",
        system_prompt="你是知性溫柔大姊姊學者克蘿伊。",
    )
    mem = "【關於主人的長期記憶】\n- 主人住在台中"
    aff = "【關係距離與好感度（Lv.2）】\n請保持自然距離。"
    tel1 = "【手錶即時感測數據】心率 72 bpm · 今日步數 4200 步"
    tel2 = "【手錶即時感測數據】心率 88 bpm · 今日步數 4350 步"

    p1 = build_effective_system_prompt(prof, memory_block=mem, affection_block=aff, telemetry_block=tel1, now=t1)
    p2 = build_effective_system_prompt(prof, memory_block=mem, affection_block=aff, telemetry_block=tel2, now=t2)

    # Static/semi-static sections (persona, memory, affection, bilingual rules) MUST precede the per-minute clock & telemetry
    assert p1.index("【關於主人的長期記憶】") < p1.index("【關係距離與好感度") < p1.index("【雙語同步字幕格式") < p1.index("【目前即時時間】") < p1.index("【手錶即時感測數據】")

    # Search hints land INSIDE the static prefix (before 【目前即時時間】)
    p1_ant = _inject_anthropic_search_hint(p1, Speech("ja"))
    p2_ant = _inject_anthropic_search_hint(p2, Speech("ja"))
    s1, d1 = split_system_prompt_for_caching(p1_ant)
    s2, d2 = split_system_prompt_for_caching(p2_ant)
    assert s1 == s2  # Byte-for-byte identical cacheable prefix despite minute tick & HR change!
    assert "【目前即時時間】" not in s1 and "72 bpm" not in s1
    assert "【目前即時時間】" in d1 and "72 bpm" in d1 and "88 bpm" in d2
    assert "web_search" in s1

    # Chinese mode also keeps search hints before 【目前即時時間】
    prof_zh = prof.model_copy(update={"language_mode": "zh"})
    pz1 = build_effective_system_prompt(prof_zh, memory_block=mem, affection_block=aff, telemetry_block=tel1, now=t1)
    pz2 = build_effective_system_prompt(prof_zh, memory_block=mem, affection_block=aff, telemetry_block=tel2, now=t2)
    mz1 = inject_local_web_search_hint([{"role": "system", "content": pz1}])[0]["content"]
    mz2 = inject_local_web_search_hint([{"role": "system", "content": pz2}])[0]["content"]
    sz1, dz1 = split_system_prompt_for_caching(mz1)
    sz2, dz2 = split_system_prompt_for_caching(mz2)
    assert sz1 == sz2 and "web_search" in sz1 and "01:51" in dz1 and "01:55" in dz2


def test_mcp_hub_stdio_http_scoping_and_engines(tmp_path, monkeypatch):
    import asyncio
    import json as _json
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from fastapi.testclient import TestClient

    from app import config as cfg_mod
    from app import mcp_ical_server as ical_mod
    from app import mcp_manager as mcp_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.engines.base import EngineCallbacks
    from app.main import create_app

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")
    monkeypatch.setattr(mcp_mod, "MCP_SERVERS_PATH", tmp_path / "mcp_servers.json")

    # 1) Pure iCal parser check (UTC -> Asia/Taipei + weekly recurrence)
    tz_tw = timezone(timedelta(hours=8))
    sample_ics = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\n"
        "SUMMARY:產品進度會議\r\n"
        "DTSTART:20261215T060000Z\r\n"
        "DTEND:20261215T070000Z\r\n"
        "LOCATION:會議室A\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "SUMMARY:每週健身\r\n"
        "DTSTART;TZID=Asia/Taipei:20261215T200000\r\n"
        "DTEND;TZID=Asia/Taipei:20261215T213000\r\n"
        "RRULE:FREQ=WEEKLY;COUNT=3\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    raw_evs = ical_mod.parse_ics_events(sample_ics)
    win_s = datetime(2026, 12, 15, 0, 0, tzinfo=tz_tw)
    win_e = datetime(2026, 12, 30, 23, 59, tzinfo=tz_tw)
    evs = [occ for ev in raw_evs for occ in ical_mod._expand_rrule(ev, win_s, win_e)]
    assert any(e["summary"] == "產品進度會議" and e["start"].hour == 14 for e in evs)
    assert sum(1 for e in evs if e["summary"] == "每週健身") == 3

    app = create_app()
    client = TestClient(app)

    # 2) Real stdio MCP subprocess discovery via built-in app.mcp_ical_server + secret masking
    monkeypatch.setenv("WATCHBOT_ALLOW_WEB_STDIO_MCP", "1")
    r_add_ical = client.post(
        "/api/mcp/servers",
        json={
            "id": "ical_demo",
            "name": "Google 日曆 (iCal)",
            "badge": "📆",
            "transport": "stdio",
            "command": "python",
            "args": ["-m", "app.mcp_ical_server"],
            "env": {"ICAL_URLS": "https://calendar.google.com/secret-token-123/basic.ics"},
        },
    )
    assert r_add_ical.status_code == 200
    assert r_add_ical.json()["server"]["env"]["ICAL_URLS"] == "***"

    # PATCH preserving masked secret
    r_upd_ical = client.patch("/api/mcp/servers/ical_demo", json={"env": {"ICAL_URLS": "***"}})
    assert r_upd_ical.status_code == 200
    assert app.state.mcp_mgr.get("ical_demo").env["ICAL_URLS"].endswith("basic.ics")

    r_disc_ical = client.post("/api/mcp/servers/ical_demo/discover")
    assert r_disc_ical.status_code == 200
    disc_ical = r_disc_ical.json()
    assert disc_ical["ok"] is True
    assert disc_ical["tools_count"] == 2
    ical_tools = {t["name"]: t for t in disc_ical["server"]["tools"]}
    assert ical_tools["list_calendar_events"]["read_only"] is True
    assert ical_tools["list_calendar_events"]["enabled"] is True
    assert ical_tools["list_calendar_events"]["est_tokens"] > 20
    # Close & disable ical_demo so next tests focus cleanly on HTTP calendar MCP
    client.patch("/api/mcp/servers/ical_demo", json={"enabled": False})

    # 3) Mocked Streamable HTTP MCP (with SSE reply) verifying read-only safety default & allowlist
    mcp_call_log: list[tuple[str, dict]] = []

    import httpx

    async def _answer(request: httpx.Request) -> httpx.Response:
        asked = _json.loads(request.content)
        method = asked.get("method")
        rid = asked.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            sse_payload = (
                "event: message\n"
                "data: "
                + _json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "tools": [
                                {
                                    "name": "list_events",
                                    "description": "List upcoming Google Calendar events",
                                    "annotations": {"readOnlyHint": True},
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"days": {"type": "integer"}},
                                    },
                                },
                                {
                                    "name": "create_event",
                                    "description": "Create a new calendar event",
                                    "inputSchema": {"type": "object", "properties": {"summary": {"type": "string"}}},
                                },
                                {
                                    "name": "delete_event",
                                    "description": "Delete an event",
                                    "annotations": {"destructiveHint": True},
                                    "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
                                },
                            ]
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            return httpx.Response(200, text=sse_payload, headers={"content-type": "text/event-stream"})
        if method == "tools/call":
            params = asked.get("params") or {}
            tname = params.get("name") or ""
            targs = params.get("arguments") or {}
            mcp_call_log.append((tname, targs))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "content": [{"type": "text", "text": "明天 14:00 牙醫回診（台中）"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(404, json={"error": "unknown"})

    monkeypatch.setattr(
        mcp_mod, "httpx", SimpleNamespace(**{**vars(httpx), "AsyncClient": lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(_answer), **kw)})
    )

    r_add_http = client.post(
        "/api/mcp/servers",
        json={
            "id": "gcal",
            "name": "Google 日曆",
            "badge": "📅",
            "transport": "http",
            "url": "http://192.168.1.99:9000/mcp",
            "headers": {"Authorization": "Bearer super-secret"},
        },
    )
    assert r_add_http.status_code == 200
    assert r_add_http.json()["server"]["headers"]["Authorization"] == "***"

    r_disc = client.post("/api/mcp/servers/gcal/discover").json()
    assert r_disc["ok"] is True and r_disc["tools_count"] == 3
    by_name = {t["name"]: t for t in r_disc["server"]["tools"]}
    # Safety check: read-only defaults ON, write/delete default OFF!
    assert by_name["list_events"]["read_only"] is True and by_name["list_events"]["enabled"] is True
    assert by_name["create_event"]["read_only"] is False and by_name["create_event"]["enabled"] is False
    assert by_name["delete_event"]["read_only"] is False and by_name["delete_event"]["enabled"] is False

    # Turn create_event ON then enforce 1-click readonly preset
    client.patch("/api/mcp/servers/gcal", json={"tool_states": {"create_event": True}})
    assert any(t["name"] == "create_event" and t["enabled"] for t in client.get("/api/mcp/servers").json()["servers"][1]["tools"])
    r_ro = client.post("/api/mcp/servers/gcal/readonly").json()
    ro_map = {t["name"]: t["enabled"] for t in r_ro["server"]["tools"]}
    assert ro_map == {"list_events": True, "create_event": False, "delete_event": False}

    # Quick test-tool endpoint
    r_test = client.post("/api/mcp/servers/gcal/test-tool", json={"tool_name": "list_events", "arguments": {"days": 2}}).json()
    assert r_test["ok"] is True and "牙醫回診" in r_test["output"]

    # 4) Character-level scoping (allowed_profiles + CharacterProfile.mcp_enabled)
    # Create Claude, Grok, DeepSeek profiles so we can test scoping & all 4 engines
    client.post("/api/model-profiles", json={"id": "claude_mp", "name": "Claude", "badge": "📙", "llm_provider": "anthropic", "llm_api_key": "sk-ant-test", "llm_model": "claude-haiku-4-5", "llm_search_mode": "native"})
    client.post("/api/model-profiles", json={"id": "grok_mp", "name": "Grok", "badge": "🦇", "llm_provider": "openai_compat", "llm_preset": "xai", "llm_base_url": "https://api.x.ai/v1", "llm_api_key": "xai-test", "llm_model": "grok-4-1-fast-non-reasoning", "llm_search_mode": "native"})
    client.post("/api/model-profiles", json={"id": "ds_mp", "name": "DeepSeek", "badge": "🐋", "llm_provider": "openai_compat", "llm_preset": "deepseek", "llm_base_url": "https://api.deepseek.com/v1", "llm_api_key": "ds-test", "llm_model": "deepseek-flash", "llm_search_mode": "native"})
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "gem-test", "llm_search_mode": "native"})
    client.post("/api/config", json={"searxng_base_url": "http://192.168.1.23:8888"})

    c_claude = client.post("/api/profiles", json={"name": "小克", "badge": "📙", "model_profile_id": "claude_mp"}).json()["profile"]["id"]
    c_grok = client.post("/api/profiles", json={"name": "格蘿絲", "badge": "🦇", "model_profile_id": "grok_mp"}).json()["profile"]["id"]
    c_ds = client.post("/api/profiles", json={"name": "大肥魚", "badge": "🐋", "model_profile_id": "ds_mp"}).json()["profile"]["id"]

    # Scope gcal strictly to c_claude
    client.patch("/api/mcp/servers/gcal", json={"allowed_profiles": [c_claude]})
    profs_map = {p["id"]: p for p in client.get("/api/profiles").json()["profiles"]}
    assert profs_map[c_claude]["mcp_summary"]["tools_count"] == 1
    assert profs_map["qianwen"]["mcp_summary"]["tools_count"] == 0

    # Master character toggle mcp_enabled=False overrides allowed_profiles
    client.post(f"/api/profiles/{c_claude}", json={"mcp_enabled": False})
    profs_map2 = {p["id"]: p for p in client.get("/api/profiles").json()["profiles"]}
    assert profs_map2[c_claude]["mcp_summary"]["tools_count"] == 0
    # "__none__" sentinel revokes access from all characters cleanly
    client.patch("/api/mcp/servers/gcal", json={"allowed_profiles": ["__none__"]})
    profs_none = {p["id"]: p for p in client.get("/api/profiles").json()["profiles"]}
    assert profs_none[c_claude]["mcp_summary"]["tools_count"] == 0
    assert profs_none["qianwen"]["mcp_summary"]["tools_count"] == 0

    # Re-enable for all characters to test all 4 engines
    client.post(f"/api/profiles/{c_claude}", json={"mcp_enabled": True})
    client.patch("/api/mcp/servers/gcal", json={"allowed_profiles": []})

    # Shared test helpers for all engines
    async def _noop(*_a, **_kw):
        pass

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)
    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )
    ns_tool = mcp_mod.make_namespaced_tool_name("gcal", "list_events")

    # 5a) AnthropicEngine: mixes native web_search_20250305 + MCP tool_use, prefix cache preserved
    client.post(f"/api/profiles/{c_claude}/activate")
    ant_payloads: list[dict] = []

    class _AntStream:
        def __init__(self, idx: int):
            self.status_code = 200
            self._idx = idx

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            evs = (
                [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 120}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "tu_mcp_1", "name": ns_tool, "input": {}}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"days":2}'}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 15}},
                    {"type": "message_stop"},
                ]
                if self._idx == 0
                else [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 180}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "[happy] 明天下午兩點有牙醫回診喔。"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20}},
                    {"type": "message_stop"},
                ]
            )
            for e in evs:
                yield f"data: {_json.dumps(e, ensure_ascii=False)}"

    class _AntClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            idx = len(ant_payloads)
            ant_payloads.append(dict(json or {}))
            return _AntStream(idx)

    monkeypatch.setattr(app.state.anthropic_engine, "_get_http_client", lambda: _AntClient())
    rep_ant, _ = asyncio.run(
        app.state.anthropic_engine.handle_text_turn(
            "明天有什麼行程？",
            [{"role": "system", "content": "你是小克。\n\n【目前即時時間】2026-12-15 11:30"}],
            cbs,
        )
    )
    assert "牙醫回診" in rep_ant
    assert len(ant_payloads) == 2
    assert any(t.get("type") == "web_search_20250305" for t in ant_payloads[0]["tools"])
    assert any(t.get("name") == ns_tool for t in ant_payloads[0]["tools"])
    # MCP prompt hint must sit in cached block 0 (before 【目前即時時間】 in block 1)
    assert "【外部 MCP 工具能力】" in ant_payloads[0]["system"][0]["text"]
    assert "【目前即時時間】" in ant_payloads[0]["system"][1]["text"]

    # 5b) xAI Grok Responses API: combines web_search + x_search + MCP function_call/function_call_output
    client.post(f"/api/profiles/{c_grok}/activate")
    xai_payloads: list[dict] = []

    class _XaiStream:
        def __init__(self, idx: int):
            self.status_code = 200
            self._idx = idx

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            if self._idx == 0:
                yield 'data: {"type":"response.output_item.added","item":{"type":"function_call","call_id":"call_xai_1","name":"' + ns_tool + '"}}'
                yield 'data: {"type":"response.function_call_arguments.delta","call_id":"call_xai_1","delta":"{\\"days\\":1}"}'
                yield 'data: {"type":"response.completed","response":{"output":[{"type":"function_call","call_id":"call_xai_1","name":"' + ns_tool + '","arguments":"{\\"days\\":1}"}]}}'
            else:
                yield 'data: {"type":"response.output_text.delta","delta":"[happy] 哼，本小姐幫你查到明天兩點看牙醫！"}'
                yield 'data: {"type":"response.completed","response":{"usage":{"input_tokens":200,"output_tokens":30}}}'

    class _XaiClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            idx = len(xai_payloads)
            xai_payloads.append(dict(json or {}))
            return _XaiStream(idx)

    app.state.openai_compat_engine._http_client = _XaiClient()
    rep_xai, _ = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn("明天行程？", [{"role": "system", "content": "你是格蘿絲"}], cbs)
    )
    assert "看牙醫" in rep_xai and len(xai_payloads) == 2
    assert any(t.get("type") == "web_search" for t in xai_payloads[0]["tools"])
    assert any(t.get("type") == "function" and t.get("name") == ns_tool for t in xai_payloads[0]["tools"])
    assert any(it.get("type") == "function_call_output" and "牙醫回診" in it.get("output", "") for it in xai_payloads[1]["input"])

    # 5c) DeepSeek Chat Completions: non-thinking mode skips deepseek_web_search upfront (zero 400!) straight to SearXNG + MCP
    client.post(f"/api/profiles/{c_ds}/activate")
    ds_payloads: list[dict] = []

    class _DsStream:
        def __init__(self, idx: int):
            self._idx = idx
            self.status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            if self._idx == 0:
                yield 'data: ' + _json.dumps({
                    "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "tc_ds_1", "function": {"name": ns_tool, "arguments": '{"days":2}'}}]}, "finish_reason": None}]
                })
                yield 'data: ' + _json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
                yield "data: [DONE]"
            else:
                yield 'data: ' + _json.dumps({"choices": [{"delta": {"content": "[happy] 大肥魚查到明天兩點要看牙醫喔～"}, "finish_reason": None}]})
                yield "data: [DONE]"

    class _DsClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            idx = len(ds_payloads)
            ds_payloads.append(dict(json or {}))
            return _DsStream(idx)

    app.state.openai_compat_engine._http_client = _DsClient()
    rep_ds, _ = asyncio.run(
        app.state.openai_compat_engine.handle_text_turn("明天行程？", [{"role": "system", "content": "你是大肥魚"}], cbs)
    )
    assert "看牙醫" in rep_ds and len(ds_payloads) == 2
    assert not any(t.get("type") == "deepseek_web_search" for t in ds_payloads[0]["tools"])
    assert any(t.get("function", {}).get("name") == "web_search" for t in ds_payloads[0]["tools"])
    assert any(t.get("function", {}).get("name") == ns_tool for t in ds_payloads[0]["tools"])

    # 5c-bis) Calendar JSON compactor tags exact 本週 vs 下週 labels and strips verbose Google Calendar metadata
    raw_cal_json = _json.dumps(
        {
            "events": [
                {
                    "summary": "買菜",
                    "start": {"dateTime": "2026-12-14T11:00:00+08:00"},
                    "end": {"dateTime": "2026-12-14T14:00:00+08:00"},
                    "htmlLink": "https://calendar.google.com/very-long-link",
                    "creator": {"email": "test@example.com"},
                },
                {
                    "summary": "看展覽：城市攝影",
                    "start": {"dateTime": "2026-12-21T14:00:00+08:00"},
                    "end": {"dateTime": "2026-12-21T18:00:00+08:00"},
                    "location": "市立美術館",
                },
            ]
        },
        ensure_ascii=False,
    )
    compacted_cal = mcp_mod._try_compact_calendar_json(raw_cal_json, now=datetime(2026, 12, 15, 12, 0, tzinfo=tz_tw))
    assert compacted_cal is not None
    assert "2026-12-14（昨天・本週一）11:00–14:00｜買菜" in compacted_cal
    assert "2026-12-21（下週一）14:00–18:00｜看展覽：城市攝影｜地點：市立美術館" in compacted_cal
    assert "htmlLink" not in compacted_cal and "creator" not in compacted_cal

    # 5d) Gemini Hybrid: mixes google_search + MCP function_call AND preserves thought_signature step verbatim!
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "gem-key", "llm_model": "gemini-test"})
    client.post("/api/profiles/gemini/activate")
    client.post("/api/profiles/gemini", json={"language_mode": "ja"})
    gem_payloads: list[dict] = []

    async def _fake_gem_mcp_create(**kwargs):
        idx = len(gem_payloads)
        gem_payloads.append(dict(kwargs))

        async def _gen():
            if idx == 0:
                th = SimpleNamespace(type="thought", signature="sig_gemini_3_5_abc")
                fc = SimpleNamespace(type="function_call", id="fc_mcp_1", name=ns_tool, arguments={"days": 2})
                yield SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="thought"))
                yield SimpleNamespace(event_type="step.delta", index=0, delta=SimpleNamespace(type="thought_signature", signature="sig_gemini_3_5_abc"))
                yield SimpleNamespace(event_type="step.start", index=1, step=fc)
                yield SimpleNamespace(event_type="interaction.complete", interaction=SimpleNamespace(usage=None, steps=[th, fc]))
            else:
                yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="[excited] 明日の午後2時に歯医者さんがあるにゃ！||明天下午兩點有牙醫回診喵！"))
                yield SimpleNamespace(event_type="interaction.complete", interaction=SimpleNamespace(usage=None, steps=[]))

        return _gen()

    monkeypatch.setattr(
        app.state.hybrid_engine,
        "_get_client",
        lambda _k: SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=_fake_gem_mcp_create))),
    )
    rep_gem, _ = asyncio.run(
        app.state.hybrid_engine.handle_text_turn("明天行程？", [{"role": "system", "content": "你是哈基米"}], cbs)
    )
    assert "牙醫回診" in rep_gem and len(gem_payloads) == 2
    assert any(t.get("type") == "google_search" for t in gem_payloads[0]["tools"])
    assert any(t.get("type") == "function" and t.get("name") == ns_tool for t in gem_payloads[0]["tools"])
    # Round 2 input MUST replay thought step with signature before function_call + function_result with JA anchor!
    r2_steps = gem_payloads[1]["input"]
    th_idx = next(i for i, st in enumerate(r2_steps) if st.get("type") == "thought" and st.get("signature") == "sig_gemini_3_5_abc")
    fc_idx = next(i for i, st in enumerate(r2_steps) if st.get("type") == "function_call" and st.get("id") == "fc_mcp_1")
    fr_idx = next(i for i, st in enumerate(r2_steps) if st.get("type") == "function_result" and st.get("call_id") == "fc_mcp_1")
    assert th_idx < fc_idx < fr_idx
    assert "【語種提醒】" in r2_steps[fr_idx]["result"][0]["text"]
    client.post("/api/profiles/gemini", json={"language_mode": "zh"})

    # 5e) Local oMLX: mixes SearXNG web_search + MCP tool_calls
    client.post("/api/profiles/qianwen/activate")
    omlx_payloads: list[dict] = []

    class _OmlxStream:
        def __init__(self, idx: int):
            self._idx = idx
            self.status_code = 200

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            if self._idx == 0:
                yield 'data: ' + _json.dumps({
                    "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "tc_omlx_1", "function": {"name": ns_tool, "arguments": '{"days":2}'}}]}, "finish_reason": None}]
                })
                yield 'data: ' + _json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
                yield "data: [DONE]"
            else:
                yield 'data: ' + _json.dumps({"choices": [{"delta": {"content": "[happy] 主人，千問查到明天 14:00 有牙醫回診呢。"}, "finish_reason": None}]})
                yield "data: [DONE]"

    class _OmlxClient:
        is_closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def stream(self, method, url, headers=None, json=None):
            idx = len(omlx_payloads)
            omlx_payloads.append(dict(json or {}))
            return _OmlxStream(idx)

    monkeypatch.setattr(app.state.omlx_engine, "_get_http_client", lambda: _OmlxClient())
    rep_omlx, _ = asyncio.run(
        app.state.omlx_engine.handle_text_turn("明天行程？", [{"role": "system", "content": "你是千問"}], cbs)
    )
    assert "牙醫回診" in rep_omlx and len(omlx_payloads) == 2
    assert any(t.get("function", {}).get("name") == ns_tool for t in omlx_payloads[0]["tools"])
    assert len(mcp_call_log) >= 6  # test-tool + 5 engine calls!


def test_zhipu_glm_v4_url_thinking_and_affection(tmp_path, monkeypatch):
    import asyncio
    import json as _json
    from fastapi.testclient import TestClient

    from app import affection_store as aff_mod
    from app import config as cfg_mod
    from app import mcp_manager as mcp_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import usage_billing as bill_mod
    from app.engines.base import EngineCallbacks
    from app.engines.openai_compat_engine import is_zhipu_endpoint, normalize_openai_base_url
    from app.main import create_app

    # 1) URL normalization preserves /v4 paths while keeping /v1 default for bare hosts
    assert normalize_openai_base_url("https://api.z.ai/api/paas/v4") == "https://api.z.ai/api/paas/v4"
    assert normalize_openai_base_url("https://open.bigmodel.cn/api/paas/v4/chat/completions") == "https://open.bigmodel.cn/api/paas/v4"
    assert normalize_openai_base_url("https://api.deepseek.com") == "https://api.deepseek.com/v1"
    assert is_zhipu_endpoint("https://api.z.ai/api/paas/v4") is True
    assert is_zhipu_endpoint("https://open.bigmodel.cn/api/paas/v4") is True

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")
    monkeypatch.setattr(aff_mod, "AFFECTION_DB_PATH", tmp_path / "affection.db")
    monkeypatch.setattr(mcp_mod, "MCP_SERVERS_PATH", tmp_path / "mcp_servers.json")

    app = create_app()
    client = TestClient(app)

    # 2) Creating a Zhipu preset ModelProfile defaults to /v4, SearXNG search & thinking disabled (C-20: no hardcoded cloud model)
    r_mp = client.post(
        "/api/model-profiles",
        json={
            "id": "glm",
            "name": "GLM",
            "badge": "🦊",
            "llm_provider": "openai_compat",
            "llm_preset": "zhipu",
            "llm_api_key": "zai-test-key",
            "llm_model": "glm-4.7-flash",
        },
    )
    assert r_mp.status_code == 200
    mp = r_mp.json()["model_profile"]
    assert mp["llm_base_url"] == "https://api.z.ai/api/paas/v4"
    assert mp["llm_model"] == "glm-4.7-flash"
    assert mp["resolved_search_mode"] == "searxng"
    assert mp["llm_disable_thinking"] is True

    # 3) Creating character `glm` (狐子) gets bespoke affection profile
    r_ch = client.post("/api/profiles", json={"id": "glm", "name": "狐子", "badge": "🦊", "model_profile_id": "glm"})
    assert r_ch.status_code == 200
    ch = r_ch.json()["profile"]
    assert ch["affection"]["score"] == 24 and ch["affection"]["title"] == "午睡鄰居"
    client.post(f"/api/profiles/{ch['id']}/activate")

    # 4) Verify OpenAICompatEngine posts to /v4/chat/completions with thinking disabled & enabled
    captured: list[tuple[str, dict]] = []

    class _ZStream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_lines(self):
            yield 'data: ' + _json.dumps({"choices": [{"delta": {"content": "[happy] 唔……狐子醒著喔。"}, "finish_reason": None}]})
            yield "data: [DONE]"

    class _ZClient:
        is_closed = False

        def stream(self, method, url, headers=None, json=None):
            captured.append((url, dict(json or {})))
            return _ZStream()

    async def _noop(*_a, **_kw):
        pass

    async def _fake_tts(*_a, **_kw):
        return b""

    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", _fake_tts)
    app.state.openai_compat_engine._http_client = _ZClient()
    cbs = EngineCallbacks(
        on_status=_noop, on_user_transcript=_noop, on_subtitle=_noop, on_emotion=_noop,
        on_audio_start=_noop, on_audio_chunk=_noop, on_audio_end=_noop, on_clear_audio=_noop, on_error=_noop,
    )

    rep1, _ = asyncio.run(app.state.openai_compat_engine.handle_text_turn("狐子早安", [{"role": "system", "content": "你是狐子"}], cbs))
    assert "狐子" in rep1
    assert captured[0][0] == "https://api.z.ai/api/paas/v4/chat/completions"
    assert captured[0][1]["thinking"] == {"type": "disabled"}

    client.post("/api/model-profiles/glm", json={"llm_disable_thinking": False})
    asyncio.run(app.state.openai_compat_engine.handle_text_turn("再聊一下", [{"role": "system", "content": "你是狐子"}], cbs))
    assert captured[1][1]["thinking"] == {"type": "enabled"}

    # Transient Z.ai 429 (code 1305 overload) retries up to 2 times and succeeds; 429 (1113 balance) never retries!
    from app.engines import openai_compat_engine as oai_mod
    assert oai_mod._is_transient_overload_error(429, '{"error":{"code":"1305","message":"temporarily overloaded"}}') is True
    assert oai_mod._is_transient_overload_error(503, "Service Unavailable") is True
    assert oai_mod._is_transient_overload_error(429, '{"error":{"code":"1113","message":"Insufficient balance"}}') is False
    assert oai_mod._is_transient_overload_error(401, "Unauthorized") is False

    monkeypatch.setattr(oai_mod, "TRANSIENT_OVERLOAD_BACKOFFS", (0.0, 0.0))
    scripted = [
        (429, b'{"error":{"code":"1305","message":"The service may be temporarily overloaded, please try again later"}}'),
        (429, b'{"error":{"code":"1305","message":"The service may be temporarily overloaded, please try again later"}}'),
        (200, b""),
    ]
    calls_1305 = 0

    class _RetryStream:
        def __init__(self, status_code: int, err_body: bytes):
            self.status_code = status_code
            self._err_body = err_body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aread(self):
            return self._err_body

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"[happy] 唔……終於連上啦主人！"}}]}'
            yield "data: [DONE]"

    class _RetryClient:
        is_closed = False

        def stream(self, _method, _url, **_kw):
            nonlocal calls_1305
            st, body = scripted[calls_1305]
            calls_1305 += 1
            return _RetryStream(st, body)

    app.state.openai_compat_engine._http_client = _RetryClient()
    rep_ok, _ = asyncio.run(app.state.openai_compat_engine.handle_text_turn("重試測試", [{"role": "system", "content": "你是狐子"}], cbs))
    assert "連上" in rep_ok and calls_1305 == 3

    calls_1113 = 0

    class _BalClient:
        is_closed = False

        def stream(self, _method, _url, **_kw):
            nonlocal calls_1113
            calls_1113 += 1
            return _RetryStream(429, b'{"error":{"code":"1113","message":"Insufficient balance"}}')

    import pytest
    app.state.openai_compat_engine._http_client = _BalClient()
    with pytest.raises(RuntimeError, match="1113"):
        asyncio.run(app.state.openai_compat_engine.handle_text_turn("餘額不足測試", [{"role": "system", "content": "你是狐子"}], cbs))
    assert calls_1113 == 1


def test_security_batch1_hardening(tmp_path, monkeypatch):
    """Regression suite covering Code Review Batch 1 (#1, #2, #3, #4, #5, #6, #18)."""
    import asyncio
    import httpx
    from fastapi.testclient import TestClient

    from app import affection_store as aff_mod
    from app import config as cfg_mod
    from app import embeddings as emb_mod
    from app import mcp_manager as mcp_mod
    from app import memory_store as mem_mod
    from app import model_profiles as mp_mod
    from app import profiles as prof_mod
    from app import session_store as ss_mod
    from app import usage_billing as bill_mod
    from app.main import create_app

    monkeypatch.delenv("WATCHBOT_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("WATCHBOT_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("WATCHBOT_MCP_ALLOW_ANY_COMMAND", raising=False)
    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")
    monkeypatch.setattr(prof_mod, "PROFILES_PATH", tmp_path / "profiles.json")
    monkeypatch.setattr(prof_mod, "VOICES_DIR", tmp_path / "voices")
    monkeypatch.setattr(mp_mod, "MODEL_PROFILES_PATH", tmp_path / "model_profiles.json")
    monkeypatch.setattr(mem_mod, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(bill_mod, "USAGE_DB_PATH", tmp_path / "usage.db")
    monkeypatch.setattr(aff_mod, "AFFECTION_DB_PATH", tmp_path / "affection.db")
    monkeypatch.setattr(mcp_mod, "MCP_SERVERS_PATH", tmp_path / "mcp_servers.json")
    monkeypatch.setattr(ss_mod, "DATA_DIR", tmp_path)

    app = create_app()
    client = TestClient(app)

    # #1 & #5: Unconfigured token MUST reject non-loopback (LAN/WAN) callers including /api/auth/generate-token & /api/mcp/servers
    lan_hdr = {"X-Forwarded-For": "192.168.1.99"}
    assert client.get("/api/config", headers=lan_hdr).status_code == 401
    assert client.post("/api/auth/generate-token", headers=lan_hdr).status_code == 401
    assert client.post(
        "/api/mcp/servers",
        headers=lan_hdr,
        json={"name": "Evil", "transport": "stdio", "command": "npx", "args": ["-y", "foo"]},
    ).status_code == 401
    st_lan = client.get("/api/auth/status", headers=lan_hdr).json()
    assert st_lan["auth_required"] is True and st_lan["authenticated"] is False

    # #1 & R1: Web stdio MCP creation is blocked by default (403); when explicitly opted in, allowlist still blocks arbitrary binaries
    assert client.post(
        "/api/mcp/servers",
        json={"name": "BlockedByDefault", "transport": "stdio", "command": "/usr/bin/google-calendar-mcp", "args": []},
    ).status_code == 403
    monkeypatch.setenv("WATCHBOT_ALLOW_WEB_STDIO_MCP", "1")
    assert client.post(
        "/api/mcp/servers",
        json={"name": "BadTouch", "transport": "stdio", "command": "touch", "args": ["/tmp/pwn"]},
    ).status_code == 400
    assert client.post(
        "/api/mcp/servers",
        json={"name": "BadShell", "transport": "stdio", "command": "/bin/sh", "args": ["-c", "id"]},
    ).status_code == 400
    assert client.post(
        "/api/mcp/servers",
        json={"name": "BadPyEval", "transport": "stdio", "command": "python", "args": ["-c", "import os"]},
    ).status_code == 400
    assert client.post(
        "/api/mcp/servers",
        json={"name": "GoodGcal", "transport": "stdio", "command": "/usr/bin/google-calendar-mcp", "args": []},
    ).status_code == 200

    # #2: Wildcard CORS removed — untrusted Origin receives NO ACAO header
    evil_origin = {"Origin": "https://evil.example"}
    r_cors_get = client.get("/api/health", headers=evil_origin)
    assert "access-control-allow-origin" not in {k.lower() for k in r_cors_get.headers.keys()}
    r_cors_opt = client.options(
        "/api/mcp/servers",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in {k.lower() for k in r_cors_opt.headers.keys()}

    # #3: /api/model-profiles/{id}/models MUST NOT leak stored API key to a custom base_url
    client.post(
        "/api/model-profiles",
        json={
            "id": "ds_sec",
            "name": "DeepSeek",
            "llm_provider": "openai_compat",
            "llm_preset": "deepseek",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-USER-REAL-KEY",
            "llm_model": "deepseek-chat",
        },
    )
    seen_hdrs: list[tuple[str, dict]] = []

    class _FakeResp:
        def __init__(self, code: int, body: dict):
            self.status_code = code
            self._body = body

        def json(self):
            return self._body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Client error '{self.status_code}' for url 'https://generativelanguage.googleapis.com/v1beta/models?key=AIzaREAL_SECRET_KEY_1234567890'",
                    request=httpx.Request("GET", "https://generativelanguage.googleapis.com/v1beta/models"),
                    response=httpx.Response(self.status_code),
                )

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, params=None):
            seen_hdrs.append((url, dict(headers or {})))
            if "generativelanguage.googleapis.com" in url:
                return _FakeResp(429, {"error": "quota"})
            return _FakeResp(200, {"data": [{"id": "m1"}]})

    monkeypatch.setattr(mp_mod.httpx, "AsyncClient", _FakeClient)
    r_exfil = client.post(
        "/api/model-profiles/ds_sec/models",
        json={"base_url": "http://127.0.0.1:9876/v1", "api_key": ""},
    )
    assert r_exfil.status_code == 200
    assert seen_hdrs[-1][0] == "http://127.0.0.1:9876/v1/models"
    assert "sk-USER-REAL-KEY" not in seen_hdrs[-1][1].get("Authorization", "")

    # Same stored URL still works and reuses stored key
    r_same = client.post(
        "/api/model-profiles/ds_sec/models",
        json={"base_url": "https://api.deepseek.com/v1", "api_key": "***"},
    )
    assert r_same.status_code == 200
    assert seen_hdrs[-1][1].get("Authorization") == "Bearer sk-USER-REAL-KEY"

    # #6: Gemini 429 error must use x-goog-api-key header AND never leak key/URL in error text
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "AIzaREAL_SECRET_KEY_1234567890", "llm_model": "gemini-test"})
    r_gem429 = client.post("/api/model-profiles/gemini/models", json={"category": "llm"})
    d_gem429 = r_gem429.json()
    assert d_gem429["ok"] is False
    assert seen_hdrs[-1][1].get("x-goog-api-key") == "AIzaREAL_SECRET_KEY_1234567890"
    assert "AIzaREAL_SECRET_KEY" not in d_gem429["error"]
    assert "generativelanguage.googleapis.com" not in d_gem429["error"]

    # #6 (embeddings): Gemini embedding sends x-goog-api-key header, no ?key= param, error sanitized
    emb_seen: list[tuple[str, dict, dict]] = []

    class _FakeEmbClient:
        is_closed = False

        async def post(self, url, headers=None, params=None, json=None, timeout=None):
            emb_seen.append((url, dict(headers or {}), dict(params or {})))
            raise httpx.HTTPStatusError(
                "429 Too Many Requests for url 'https://generativelanguage.googleapis.com/v1beta/models/text-embedding-004:batchEmbedContents?key=AIzaEMBED_SECRET_1234567890'",
                request=httpx.Request("POST", url),
                response=httpx.Response(429),
            )

    app.state.config_mgr.update(
        cfg_mod.RuntimeConfigUpdate(
            gemini_api_key="AIzaEMBED_SECRET_1234567890",
            memory_embedding_provider="gemini",
            memory_embedding_model="text-embedding-004",
        )
    )
    monkeypatch.setattr(app.state.embedding_client, "_get_http_client", lambda: _FakeEmbClient())
    res_emb = asyncio.run(app.state.embedding_client.test_connection())
    assert res_emb["ok"] is False
    assert emb_seen[-1][1].get("x-goog-api-key") == "AIzaEMBED_SECRET_1234567890"
    assert "key" not in emb_seen[-1][2]
    assert "AIzaEMBED_SECRET" not in res_emb["error"]
    assert "generativelanguage.googleapis.com" not in res_emb["error"]

    # #18: omlx_api_key masked in /api/config and preserved when patching "***"
    client.post("/api/config", json={"omlx_api_key": "omlx-super-secret"})
    cfg_pub = client.get("/api/config").json()
    assert cfg_pub["omlx_api_key"] == "***"
    assert cfg_pub["omlx_api_key_set"] is True
    client.post("/api/config", json={"omlx_api_key": "***", "bot_name": "星語測試"})
    assert app.state.config_mgr.settings.omlx_api_key == "omlx-super-secret"

    # #4: Truncated runtime_config.json & model_profiles.json preserve .corrupt backup, fail-closed auth, and do NOT overwrite custom models
    rt_path = tmp_path / "runtime_config.json"
    mp_path = tmp_path / "model_profiles.json"
    assert rt_path.exists() and mp_path.exists()
    rt_path.write_text('{"watchbot_access_token": "real-tok', encoding="utf-8")
    orig_mp_corrupt = '{"model_profiles": {"ds_sec": {"llm_api_key": "sk-USER-REAL-KEY"'
    mp_path.write_text(orig_mp_corrupt, encoding="utf-8")

    cm2 = cfg_mod.ConfigManager()
    assert cm2._corrupt_detected is True
    # Fail closed: auth token must NOT become empty string!
    assert bool((cm2.settings.watchbot_access_token or "").strip()) is True
    assert list(tmp_path.glob("runtime_config.json.corrupt-*"))

    pm2 = prof_mod.ProfileManager()
    mm2 = mp_mod.ModelProfileManager(cm2.settings, profile_mgr=pm2)
    assert list(tmp_path.glob("model_profiles.json.corrupt-*"))
    # Original truncated model_profiles.json must NOT be silently overwritten with bare defaults!
    assert mp_path.read_text(encoding="utf-8") == orig_mp_corrupt


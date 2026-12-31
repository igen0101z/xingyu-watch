from __future__ import annotations

from pathlib import Path


def _write_pre_c4_characters(data_dir: Path) -> dict[str, dict]:
    """Characters stored the pre-C-4 way (voice settings on the character itself), with made-up recordings.

    Not the owner's real `gateway/data/`: his recordings are Git LFS files (absent in CI), and characters may be added
    or re-recorded at any time without breaking a test.
    """
    import json

    from app.protocol import pcm16_to_wav_bytes

    def character(pid: str, name: str, **voice: str) -> dict:
        empty = dict.fromkeys(
            ("tts_instruct", "tts_instruct_ja", "ref_audio_file", "ref_text", "ref_audio_file_ja", "ref_text_ja"), ""
        )
        return {"id": pid, "name": name, "tts_mode": "voice_clone", **empty, **voice}

    characters = {
        # Chinese + Japanese recordings
        "qianwen": character(
            "qianwen",
            "千問",
            tts_instruct="溫婉端莊的少女聲線",
            tts_instruct_ja="上品で優しい少女の声",
            ref_audio_file="qianwen_ref.wav",
            ref_text="這是第一段中文樣本。",
            ref_audio_file_ja="qianwen_ref_ja.wav",
            ref_text_ja="これは日本語のサンプルです。",
        ),
        # Chinese recording only: Japanese replies fall back to it
        "gemini": character("gemini", "哈基米", ref_audio_file="gemini_ref.wav", ref_text="這是第二段中文樣本。"),
        # No recording, voice described in words
        "design": character("design", "設計聲線", tts_mode="voice_design", tts_instruct="低沉穩重", tts_instruct_ja="低い声"),
        # Clone mode, but the recording is missing on disk
        "missing": character("missing", "缺檔角色", ref_audio_file="gone.wav", ref_text="檔案不見了。"),
    }
    voices_dir = data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    for i, filename in enumerate(("qianwen_ref.wav", "qianwen_ref_ja.wav", "gemini_ref.wav"), start=1):
        (voices_dir / filename).write_bytes(pcm16_to_wav_bytes(bytes([i, 0]) * 1200, sample_rate=24000))
    (data_dir / "profiles.json").write_text(
        json.dumps({"active_id": "qianwen", "profiles": characters}, ensure_ascii=False), encoding="utf-8"
    )
    return characters


def test_c4_voice_modules_send_the_same_mac_tts_requests_as_before(isolate_gateway_data_dir: Path) -> None:
    """C-4: moving voices into modules must not change a single byte of what the Mac receives (zh/ja, clone + design)."""
    import asyncio
    import base64
    import json

    import httpx

    from app.config import GatewaySettings
    from app.engines.omlx_engine import OmlxEngine
    from app.model_profiles import ModelProfileManager
    from app.profiles import ProfileManager
    from app.protocol import pcm16_to_wav_bytes
    from app.voice_profiles import VoiceProfileManager, VoiceProfileUpdate

    characters = _write_pre_c4_characters(isolate_gateway_data_dir)
    settings = GatewaySettings(
        omlx_base_url="http://127.0.0.1:8000/v1",
        omlx_api_key="test-mac-key",
        omlx_tts_base_model="mlx-community--Qwen3-TTS-12Hz-1.7B-Base-8bit",
        omlx_tts_model="mlx-community--Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit",
        omlx_tts_voice="alloy",
        omlx_tts_temperature=0.65,
        omlx_tts_top_k=40,
        omlx_tts_top_p=0.85,
        omlx_tts_repetition_penalty=1.05,
        dual_track_opencc=True,
    )
    wav_reply = pcm16_to_wav_bytes(b"\x00\x01" * 600, sample_rate=24000)

    async def _capture(*, use_modules: bool) -> dict[str, dict]:
        prof_mgr = ProfileManager()
        voice_mgr = VoiceProfileManager(prof_mgr) if use_modules else None
        engine = OmlxEngine(
            lambda: settings,
            profile_mgr=prof_mgr,
            model_mgr=ModelProfileManager(settings, prof_mgr),
            voice_mgr=voice_mgr,
        )
        sent: list[dict] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            assert str(req.url) == "http://127.0.0.1:8000/v1/audio/speech"
            assert req.headers.get("authorization") == "Bearer test-mac-key"
            sent.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, content=wav_reply, headers={"content-type": "audio/wav"})

        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        engine._http_loop = asyncio.get_running_loop()
        captured: dict[str, dict] = {}

        async def _speak(key: str, pid: str) -> None:
            for lang, text in (("zh", "主人早安，今天天氣真好！"), ("ja", "ご主人様、おはようございます！")):
                sent.clear()
                await engine.synthesize_sentence(text, profile=prof_mgr.get(pid), language_override=lang)
                assert len(sent) == 1
                captured[f"{key}:{lang}"] = sent[0]

        try:
            for pid in characters:
                await _speak(pid, pid)
            # Same character switched from cloning to a described voice
            if voice_mgr is not None:
                voice_mgr.update(prof_mgr.get("qianwen").voice_profile_id, VoiceProfileUpdate(tts_mode="voice_design"))
            else:
                prof_mgr._profiles["qianwen"] = prof_mgr.get("qianwen").model_copy(update={"tts_mode": "voice_design"})
            await _speak("qianwen_switched", "qianwen")
        finally:
            await engine._http_client.aclose()
        return captured

    before = asyncio.run(_capture(use_modules=False))
    after = asyncio.run(_capture(use_modules=True))
    assert after == before

    def recording(filename: str) -> str:
        return base64.b64encode((isolate_gateway_data_dir / "voices" / filename).read_bytes()).decode("ascii")

    # The exact request, so a change to the format is noticed too
    assert after["qianwen:zh"] == {
        "model": "mlx-community--Qwen3-TTS-12Hz-1.7B-Base-8bit",
        "input": "主人早安，今天天气真好！",
        "ref_audio": recording("qianwen_ref.wav"),
        "ref_text": "这是第一段中文样本。",
        "temperature": 0.65,
        "top_k": 40,
        "top_p": 0.85,
        "repetition_penalty": 1.05,
        "max_tokens": 120,
        "response_format": "wav",
        "language": "Chinese",
    }
    # Every character speaks with its own recording
    assert after["qianwen:ja"]["ref_audio"] == recording("qianwen_ref_ja.wav")
    assert after["qianwen:ja"]["ref_text"] == "これは日本語のサンプルです。"
    assert after["gemini:zh"]["ref_audio"] == after["gemini:ja"]["ref_audio"] == recording("gemini_ref.wav")
    for key in ("design:zh", "design:ja", "missing:zh", "missing:ja", "qianwen_switched:zh", "qianwen_switched:ja"):
        assert "ref_audio" not in after[key]
        assert after[key]["model"].endswith("VoiceDesign-8bit")


def test_c4_auto_migration_idempotent_and_preserves_legacy_fields(isolate_gateway_data_dir: Path) -> None:
    """C-4: First startup migrates each character's voice without moving audio or deleting legacy fields; restarts never duplicate."""
    from app.profiles import ProfileManager
    from app.voice_profiles import VoiceProfileManager

    characters = _write_pre_c4_characters(isolate_gateway_data_dir)
    voices_dir = isolate_gateway_data_dir / "voices"
    orig_voice_files = {p.name: p.read_bytes() for p in voices_dir.iterdir()}
    voice_fields = (
        "tts_mode",
        "tts_instruct",
        "tts_instruct_ja",
        "ref_audio_file",
        "ref_text",
        "ref_audio_file_ja",
        "ref_text_ja",
    )

    # 1st startup: one voice per character
    pm1 = ProfileManager()
    vm1 = VoiceProfileManager(pm1)
    assert set(vm1._voices) == set(characters)
    assert (isolate_gateway_data_dir / "voice_profiles.json").is_file()
    # Audio files in data/voices/ MUST remain completely untouched
    assert {p.name: p.read_bytes() for p in voices_dir.iterdir()} == orig_voice_files

    for pid, orig_p in characters.items():
        migrated_p = pm1.get(pid)
        assert migrated_p is not None
        assert migrated_p.voice_profile_id == pid
        vp = vm1.get(migrated_p.voice_profile_id)
        assert vp is not None
        for field in voice_fields:
            # Legacy fields on CharacterProfile MUST be preserved untouched, and the voice mirrors them
            assert getattr(migrated_p, field) == orig_p[field]
            assert getattr(vp, field) == orig_p[field]

    # 2nd restart: ZERO duplicate voice profiles
    vm2 = VoiceProfileManager(ProfileManager())
    assert set(vm2._voices) == set(characters)

    # Even if profiles.json loses voice_profile_id (e.g. restored legacy copy), re-migration must NOT duplicate
    _write_pre_c4_characters(isolate_gateway_data_dir)
    pm3 = ProfileManager()
    assert all(not p.voice_profile_id for p in pm3._profiles.values())
    vm3 = VoiceProfileManager(pm3)
    assert set(vm3._voices) == set(characters)
    assert all(pm3.get(pid).voice_profile_id == pid for pid in characters)


def test_c4_voice_profiles_crud_sharing_deletion_guard_and_audio_ref_safety(isolate_gateway_data_dir: Path) -> None:
    """C-4: CRUD, multi-character sharing, in-use delete block, and shared audio file protection."""
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.protocol import pcm16_to_wav_bytes

    app = create_app()
    dummy_wav = pcm16_to_wav_bytes(b"\x01\x00" * 1200, sample_rate=24000)

    with TestClient(app) as client:
        # Initial migrated voice profiles exist
        r_list = client.get("/api/voice-profiles")
        assert r_list.status_code == 200
        initial_ids = {v["id"] for v in r_list.json()["voice_profiles"]}
        assert {"qianwen", "gemini"}.issubset(initial_ids)

        # Create a new reusable voice profile
        r_create = client.post(
            "/api/voice-profiles",
            json={
                "id": "shared_sweet",
                "name": "清甜通用聲線",
                "tts_mode": "voice_design",
                "tts_instruct": "清甜活潑少女聲",
                "openai_voice": "nova",
                "gemini_voice_name": "Aoede",
            },
        )
        assert r_create.status_code == 200
        vp = r_create.json()["voice_profile"]
        assert vp["id"] == "shared_sweet"
        assert vp["name"] == "清甜通用聲線"
        assert vp["openai_voice"] == "nova"

        # Upload zh & ja ref audio to the new voice profile
        up_zh = client.post(
            "/api/voice-profiles/shared_sweet/ref-audio?lang=zh",
            files={"file": ("sweet_zh.wav", dummy_wav, "audio/wav")},
        )
        assert up_zh.status_code == 200
        assert up_zh.json()["voice_profile"]["has_ref_audio"] is True
        zh_filename = up_zh.json()["voice_profile"]["ref_audio_file"]
        assert (isolate_gateway_data_dir / "voices" / zh_filename).is_file()

        # Bind BOTH qianwen and gemini to shared_sweet
        r_b1 = client.post("/api/profiles/qianwen", json={"voice_profile_id": "shared_sweet"})
        r_b2 = client.post("/api/profiles/gemini", json={"voice_profile_id": "shared_sweet"})
        assert r_b1.status_code == 200 and r_b2.status_code == 200
        assert r_b1.json()["voice_profile_id"] == "shared_sweet"
        assert r_b2.json()["voice_profile_id"] == "shared_sweet"

        # used_by reports both characters
        vps = {v["id"]: v for v in client.get("/api/voice-profiles").json()["voice_profiles"]}
        assert {c["id"] for c in vps["shared_sweet"]["used_by"]} == {"qianwen", "gemini"}

        # Deletion guard: MUST reject deleting an in-use voice profile
        r_del_blocked = client.delete("/api/voice-profiles/shared_sweet")
        assert r_del_blocked.status_code == 400
        assert "千問" in r_del_blocked.json()["detail"]
        assert "哈基米" in r_del_blocked.json()["detail"]

        # Create a second voice profile referencing the exact same audio filename to test shared-file protection
        vm = app.state.voice_mgr
        r_clone = client.post("/api/voice-profiles", json={"id": "shared_alias", "name": "共享音檔別名"})
        assert r_clone.status_code == 200
        alias_vp = vm._voices["shared_alias"]
        alias_langs = {k: v.model_copy() for k, v in alias_vp.languages.items()}
        alias_langs["zh"] = alias_langs["zh"].model_copy(update={"ref_audio_file": zh_filename, "source": "voice_clone"})
        vm._voices["shared_alias"] = alias_vp.model_copy(update={"languages": alias_langs})
        vm._save()

        # Rebind both characters back to their own voices so shared_sweet is unused
        client.post("/api/profiles/qianwen", json={"voice_profile_id": "qianwen"})
        client.post("/api/profiles/gemini", json={"voice_profile_id": "gemini"})

        # Delete shared_sweet -> succeeds, MUST NOT delete zh_filename because shared_alias still references it!
        r_del_1 = client.delete("/api/voice-profiles/shared_sweet")
        assert r_del_1.status_code == 200
        assert (isolate_gateway_data_dir / "voices" / zh_filename).is_file()

        # Now delete shared_alias (last reference) -> MUST clean up zh_filename from disk!
        r_del_2 = client.delete("/api/voice-profiles/shared_alias")
        assert r_del_2.status_code == 200
        assert not (isolate_gateway_data_dir / "voices" / zh_filename).exists()


def test_c4_openai_voice_override_per_voice_profile_with_model_fallback() -> None:
    """C-4: Standard OpenAI TTS uses VoiceProfile.openai_voice when set, falling back to ModelProfile.voice_tts_voice."""
    import asyncio
    import json
    import httpx
    from app.config import GatewaySettings
    from app.engines.omlx_engine import OmlxEngine
    from app.model_profiles import ModelProfileCreate, ModelProfileManager
    from app.profiles import CharacterProfileUpdate, ProfileManager
    from app.protocol import pcm16_to_wav_bytes
    from app.voice_profiles import VoiceProfileManager, VoiceProfileUpdate

    async def _run() -> None:
        settings = GatewaySettings(dual_track_opencc=False)
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        voice_mgr = VoiceProfileManager(prof_mgr)

        mp = model_mgr.create(
            ModelProfileCreate(
                id="shared_oai_audio",
                name="Shared OpenAI Audio",
                llm_provider="openai_compat",
                voice_pipeline="openai_audio",
                voice_base_url="http://tts.local:8880/v1",
                voice_tts_model="tts-1",
                voice_tts_voice="alloy",
            )
        )
        # Both qianwen and gemini share the SAME OpenAI audio ModelProfile
        prof_mgr.update("qianwen", CharacterProfileUpdate(model_profile_id=mp.id))
        prof_mgr.update("gemini", CharacterProfileUpdate(model_profile_id=mp.id))
        # qianwen's VoiceProfile overrides openai_voice="nova"; gemini's stays blank -> falls back to "alloy"
        voice_mgr.update("qianwen", VoiceProfileUpdate(openai_voice="nova"))
        voice_mgr.update("gemini", VoiceProfileUpdate(openai_voice=""))

        sent_voices: list[str] = []
        wav_reply = pcm16_to_wav_bytes(b"\x01\x00" * 600, sample_rate=24000)

        def _handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            sent_voices.append(body["voice"])
            return httpx.Response(200, content=wav_reply, headers={"content-type": "audio/wav"})

        engine = OmlxEngine(lambda: settings, profile_mgr=prof_mgr, model_mgr=model_mgr, voice_mgr=voice_mgr)
        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        engine._http_loop = asyncio.get_running_loop()
        try:
            await engine.synthesize_sentence("你好", profile=prof_mgr.get("qianwen"), language_override="zh")
            await engine.synthesize_sentence("你好", profile=prof_mgr.get("gemini"), language_override="zh")
        finally:
            await engine._http_client.aclose()

        assert sent_voices == ["nova", "alloy"]

    asyncio.run(_run())


def test_profile_ids_are_chosen_when_creating_and_never_change(isolate_gateway_data_dir: Path) -> None:
    """Model and voice IDs are shown in the console; one can be chosen when creating, renaming keeps it."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as client:
        for kind, body in (("voice", {"name": "小雪元氣版"}), ("model", {"name": "工作用", "llm_provider": "omlx"})):
            url, key = f"/api/{kind}-profiles", f"{kind}_profile"
            assert client.post(url, json={**body, "id": "my_id"}).json()[key]["id"] == "my_id"
            renamed = client.post(f"{url}/my_id", json={"id": "other", "name": "新名字"})
            assert renamed.status_code == 200
            items = {x["id"]: x["name"] for x in client.get(url).json()[f"{key}s"]}
            assert items["my_id"] == "新名字" and "other" not in items
            # Nothing usable in a Chinese name: the ID is generated
            assert client.post(url, json=body).json()[key]["id"] == kind

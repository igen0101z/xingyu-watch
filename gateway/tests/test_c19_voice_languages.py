"""C-19 tests: per-language voice profiles, v1->v2 migration, resolution rules 1-4, and API compatibility."""
from __future__ import annotations

import asyncio
import itertools
import json
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import GatewaySettings
from app.main import create_app
from app.profiles import ProfileManager
from app.protocol import pcm16_to_wav_bytes
from app.text_convert import converter
from app.voice_profiles import (
    DEFAULT_PRESET_VOICE_JA,
    DEFAULT_PRESET_VOICE_ZH,
    SUPPORTED_VOICE_LANGUAGES,
    VoiceLanguageConfig,
    VoiceLanguagePatch,
    VoiceProfile,
    VoiceProfileCreate,
    VoiceProfileManager,
    VoiceProfileUpdate,
    _migrate_v1_voice_entry,
    derive_ja_source_from_legacy,
)
from app.spoken import is_chinese
from app.voice_providers import VoiceServiceConfig, VoiceSynthesisContext, get_voice_provider
from app.voice_service import (
    VoiceService,
    _clean_for_tts,
    _detect_tts_language,
    apply_ja_name_phonetics,
)

REPO_GATEWAY_DATA = Path(__file__).resolve().parent.parent / "data"
DUMMY_WAV_24K = pcm16_to_wav_bytes(b"\x02\x00" * 480, sample_rate=24000)
DUMMY_WAV_16K = pcm16_to_wav_bytes(b"\x02\x00" * 1600, sample_rate=16000)

SAMPLES = {
    "zh": "主人早安，今天天氣真好！",
    "ja": "ご主人様、おはようございます！",
}


def _make_settings() -> GatewaySettings:
    return GatewaySettings(
        omlx_base_url="http://127.0.0.1:8000/v1",
        omlx_api_key="test-key",
        omlx_stt_model="Qwen3-ASR-1.7B",
        omlx_tts_model="Qwen3-TTS-VoiceDesign",
        omlx_tts_base_model="Qwen3-TTS-Base",
        omlx_tts_custom_voice_model="Qwen3-TTS-CustomVoice",
        omlx_tts_instruct="溫柔自然的女聲",
        omlx_tts_voice="alloy",
        dual_track_opencc=True,
    )


def _provider_configs() -> dict[str, VoiceServiceConfig]:
    return {
        "omlx": VoiceServiceConfig(
            provider="omlx",
            asr_base_url="http://127.0.0.1:8000/v1",
            asr_api_key="test-key",
            tts_base_model="Qwen3-TTS-Base",
            tts_design_model="Qwen3-TTS-VoiceDesign",
            tts_custom_voice_model="Qwen3-TTS-CustomVoice",
            tts_voice="alloy",
        ),
        "vllm_omni": VoiceServiceConfig(
            provider="vllm_omni",
            asr_base_url="http://127.0.0.1:8001/v1",
            tts_base_url="http://127.0.0.1:8002/v1",
            tts_base_model="Qwen/Qwen3-TTS-Base",
            tts_design_model="Qwen/Qwen3-TTS-VoiceDesign",
            tts_custom_voice_model="Qwen/Qwen3-TTS-CustomVoice",
        ),
        "openai_audio": VoiceServiceConfig(
            provider="openai_audio",
            asr_base_url="http://127.0.0.1:8003/v1",
            tts_base_url="http://127.0.0.1:8003/v1",
            tts_model="tts-1",
            tts_voice="alloy",
        ),
    }


def _legacy_v1_build_ctx(
    vdata: dict[str, Any],
    lang_mode: str,
    settings: GatewaySettings,
    voice_mgr: VoiceProfileManager,
    *,
    voice_id: str = "v1",
) -> VoiceSynthesisContext:
    """Exact pre-C-19 flat VoiceProfile resolution logic for parity verification."""
    cleaned = _clean_for_tts(SAMPLES[lang_mode])
    is_ja_mode = (lang_mode == "ja") and not is_chinese(cleaned)
    lang = "Japanese" if is_ja_mode else _detect_tts_language(cleaned)
    tts_text = (
        apply_ja_name_phonetics(cleaned)
        if is_ja_mode
        else (converter.to_simplified(cleaned) if settings.dual_track_opencc and lang == "Chinese" else cleaned)
    )
    safe_max_tokens = min(300, max(120, len(tts_text) * 8))
    eff_tts_mode = str(vdata.get("tts_mode") or "voice_design")

    ref_b64: str | None = None
    ref_filename = ""
    ref_text_tts = ""
    if eff_tts_mode == "voice_clone":
        ref_text_raw = ""
        has_ja_ref = False
        if is_ja_mode:
            ref_b64 = voice_mgr.get_ref_audio_base64_for_file(str(vdata.get("ref_audio_file_ja") or ""))
            ref_filename = Path(str(vdata.get("ref_audio_file_ja") or "")).name if vdata.get("ref_audio_file_ja") else ""
            ref_text_raw = str(vdata.get("ref_text_ja") or "").strip()
            has_ja_ref = bool(ref_b64)
        if not (ref_b64 and ref_text_raw):
            ref_b64 = voice_mgr.get_ref_audio_base64_for_file(str(vdata.get("ref_audio_file") or ""))
            ref_filename = Path(str(vdata.get("ref_audio_file") or "")).name if vdata.get("ref_audio_file") else ""
            ref_text_raw = str(vdata.get("ref_text") or "").strip()
        if ref_b64 and ref_text_raw:
            ref_lang = "Japanese" if (is_ja_mode and has_ja_ref) else _detect_tts_language(ref_text_raw)
            ref_text_tts = (
                ref_text_raw
                if ref_lang == "Japanese"
                else (converter.to_simplified(ref_text_raw) if settings.dual_track_opencc and ref_lang == "Chinese" else ref_text_raw)
            )
        else:
            ref_b64 = None
            ref_filename = ""
            ref_text_tts = ""

    raw_ja = str(vdata.get("tts_instruct_ja") or "").strip()
    raw_zh = str(vdata.get("tts_instruct") or "").strip()
    instruct = raw_ja if (is_ja_mode and raw_ja) else (raw_zh if raw_zh else settings.omlx_tts_instruct).strip()

    return VoiceSynthesisContext(
        tts_text=tts_text,
        language=lang,
        speaks="ja" if is_ja_mode else "zh",
        tts_mode=eff_tts_mode,
        safe_max_tokens=safe_max_tokens,
        settings=settings,
        ref_audio_b64=ref_b64,
        ref_audio_filename=ref_filename,
        ref_text=ref_text_tts,
        instruct=instruct,
        openai_voice=str((is_ja_mode and vdata.get("openai_voice_ja")) or vdata.get("openai_voice") or ""),
        preset_voice=(str(vdata.get("preset_voice_ja") or "") or DEFAULT_PRESET_VOICE_JA)
        if is_ja_mode
        else (str(vdata.get("preset_voice") or "") or DEFAULT_PRESET_VOICE_ZH),
        voice_id=voice_id,
        state={},
    )


async def _capture_provider_request(
    provider_name: str,
    cfg: VoiceServiceConfig,
    ctx: VoiceSynthesisContext,
) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []

    class _FakeClient:
        async def post(self, url: str, headers: dict[str, str] | None = None, json: Any = None, **_: Any) -> Any:
            h_norm = {k.lower(): v for k, v in (headers or {}).items() if k.lower() != "content-type"}
            calls.append({"url": url, "headers": h_norm, "body": json})
            resp = MagicMock()
            resp.status_code = 200
            resp.content = DUMMY_WAV_24K
            resp.headers = {"content-type": "audio/wav"}
            resp.raise_for_status = MagicMock()
            return resp

    prov = get_voice_provider(provider_name)
    await prov.synthesize(_FakeClient(), cfg, ctx)
    assert len(calls) == 1
    return calls[0]


def test_c19_v1_migration_table_and_combination_matrix(isolate_gateway_data_dir: Path) -> None:
    """Every row of C-19's migration table and field combination produces identical requests (except the fixed JA-fallback OpenCC bug)."""
    voices_dir = isolate_gateway_data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    (voices_dir / "zh.wav").write_bytes(DUMMY_WAV_24K)
    (voices_dir / "ja.wav").write_bytes(DUMMY_WAV_24K)

    # Explicitly assert all 5 rows of the migration table
    assert derive_ja_source_from_legacy("voice_clone", has_zh_ref=True, has_ja_ref=True, tts_instruct_ja="") == "voice_clone"
    assert derive_ja_source_from_legacy("voice_clone", has_zh_ref=False, has_ja_ref=True, tts_instruct_ja="") == "voice_clone"
    assert derive_ja_source_from_legacy("voice_clone", has_zh_ref=True, has_ja_ref=False, tts_instruct_ja="優しい") == ""
    assert derive_ja_source_from_legacy("voice_clone", has_zh_ref=False, has_ja_ref=False, tts_instruct_ja="優しい") == "voice_design"
    assert derive_ja_source_from_legacy("voice_clone", has_zh_ref=False, has_ja_ref=False, tts_instruct_ja="") == ""
    assert derive_ja_source_from_legacy("voice_design", has_zh_ref=False, has_ja_ref=False, tts_instruct_ja="優しい") == "voice_design"
    assert derive_ja_source_from_legacy("voice_design", has_zh_ref=False, has_ja_ref=False, tts_instruct_ja="") == ""
    assert derive_ja_source_from_legacy("preset", has_zh_ref=True, has_ja_ref=True, tts_instruct_ja="優しい") == "preset"

    settings = _make_settings()
    pcfg_map = _provider_configs()
    voice_mgr = VoiceProfileManager(profile_mgr=None)
    vs = VoiceService(lambda: settings, voice_mgr=voice_mgr)

    # Full combination matrix covering all 5 migration rows, missing files, empty instructs, presets, and openai voices
    zh_ref_states = [
        ("", ""),
        ("zh.wav", "歡迎回來，今天過得還順心嗎？"),
        ("zh.wav", ""),
        ("missing.wav", "檔案不在"),
    ]
    ja_ref_states = [
        ("", ""),
        ("ja.wav", "おかえりなさい、今日も元気？"),
        ("ja.wav", ""),
        ("missing_ja.wav", "ファイルなし"),
    ]

    async def _run_matrix() -> tuple[int, int]:
        checked = 0
        opencc_fix_hits = 0
        for (mode, (zf, zt), (jf, jt), zi, ji, zp, jp, zo, jo) in itertools.product(
            ("voice_clone", "voice_design", "preset"),
            zh_ref_states,
            ja_ref_states,
            ("", "溫柔中文"),
            ("", "優しい日本語"),
            ("", "Vivian"),
            ("", "Ono_Anna"),
            ("", "nova"),
            ("", "shimmer"),
        ):
            # Prune irrelevant dimensions for non-matching modes so pytest runs in < 2s while keeping 100% coverage of every table row
            if mode == "voice_clone" and (zp or jp or zo or jo):
                continue
            if mode == "voice_design" and (zf or zt or jf or jt or zp or jp):
                continue
            if mode == "preset" and (zf or zt or jf or jt or zi or ji):
                continue

            vdata = {
                "name": "矩陣測試",
                "tts_mode": mode,
                "tts_instruct": zi,
                "tts_instruct_ja": ji,
                "ref_audio_file": zf,
                "ref_text": zt,
                "ref_audio_file_ja": jf,
                "ref_text_ja": jt,
                "preset_voice": zp,
                "preset_voice_ja": jp,
                "openai_voice": zo,
                "openai_voice_ja": jo,
                "backup_voices": {},
            }
            vp = _migrate_v1_voice_entry("v1", vdata)
            own_chinese, own_japanese = (voice_mgr._slot_is_complete(vp.lang_cfg(lang))[0] for lang in ("zh", "ja"))
            for lang_mode in ("zh", "ja"):
                old_ctx = _legacy_v1_build_ctx(vdata, lang_mode, settings, voice_mgr)
                new_ctx = vs._build_synthesis_context(SAMPLES[lang_mode], language_override=lang_mode, voice_profile=vp)
                assert new_ctx is not None
                for pname, pcfg in pcfg_map.items():
                    checked += 1
                    old_req = await _capture_provider_request(pname, pcfg, old_ctx)
                    new_req = await _capture_provider_request(pname, pcfg, new_ctx)
                    if lang_mode == "zh" and new_ctx.speaks == "zh" and not own_chinese and own_japanese:
                        continue  # C-36: nothing for Chinese, so the Japanese voice speaks it, and not one that nobody chose
                    if old_req != new_req:
                        # The ONLY permitted difference is the known C-19 fix:
                        # JA had audio without transcript -> fell back to ZH ref, and C-19 properly OpenCC-converts ZH ref_text
                        assert lang_mode == "ja"
                        assert mode == "voice_clone"
                        assert jf == "ja.wav" and jt == ""
                        assert zf == "zh.wav" and zt != ""
                        assert pname in ("omlx", "vllm_omni")
                        assert old_req["body"]["ref_text"] == zt
                        assert new_req["body"]["ref_text"] == converter.to_simplified(zt)
                        old_rest = {k: v for k, v in old_req["body"].items() if k != "ref_text"}
                        new_rest = {k: v for k, v in new_req["body"].items() if k != "ref_text"}
                        assert old_rest == new_rest
                        opencc_fix_hits += 1
        return checked, opencc_fix_hits

    checked, opencc_fix_hits = asyncio.run(_run_matrix())
    assert checked > 500
    assert opencc_fix_hits > 0


def test_c19_resolution_rules_1_to_4_and_backup_isolation(isolate_gateway_data_dir: Path) -> None:
    """Verify C-19 per-language resolution rules 1-4 including mixed sources and strict backup_voice non-inheritance."""
    voices_dir = isolate_gateway_data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    (voices_dir / "zh_only.wav").write_bytes(DUMMY_WAV_24K)

    settings = _make_settings()
    voice_mgr = VoiceProfileManager(profile_mgr=None)
    vs = VoiceService(lambda: settings, voice_mgr=voice_mgr)

    # Rule 1: ZH uses voice_clone, JA independently selects preset (with blank preset_voice -> Ono_Anna default!)
    vp_mixed = VoiceProfile(
        id="mixed",
        name="混合聲線",
        languages={
            "zh": VoiceLanguageConfig(
                source="voice_clone",
                ref_audio_file="zh_only.wav",
                ref_text="你好，歡迎回來！",
                preset_voice="Vivian",
                openai_voice="nova",
                backup_voice="zf_001",
            ),
            "ja": VoiceLanguageConfig(
                source="preset",
                preset_voice="",
                openai_voice="",
                backup_voice="",
            ),
        },
    )
    res_zh = voice_mgr.resolve_for_language(vp_mixed, "zh", global_default_instruct=settings.omlx_tts_instruct)
    assert res_zh.used_lang == "zh"
    assert res_zh.tts_mode == "voice_clone"
    assert res_zh.ref_audio_b64 is not None
    assert res_zh.openai_voice == "nova"
    assert res_zh.backup_voice == "zf_001"

    res_ja = voice_mgr.resolve_for_language(vp_mixed, "ja", global_default_instruct=settings.omlx_tts_instruct)
    assert res_ja.used_lang == "ja"
    assert res_ja.tts_mode == "preset"
    assert res_ja.preset_voice == DEFAULT_PRESET_VOICE_JA  # Rule 4: blank preset_voice -> language default Ono_Anna
    assert res_ja.openai_voice == "nova"  # Rule 4: blank ja.openai_voice inherits zh.openai_voice
    assert res_ja.backup_voice == ""  # Rule 4: blank ja.backup_voice NEVER inherits zh.backup_voice!

    # Also verify VoiceService._build_backup_synthesis_context never inherits zh.backup_voice or primary openai_voice
    ja_ctx = vs._build_synthesis_context(SAMPLES["ja"], language_override="ja", voice_profile=vp_mixed)
    assert ja_ctx is not None
    backup_cfg = VoiceServiceConfig(provider="openai_audio", tts_base_url="http://127.0.0.1:18766/v1", tts_voice="jf_alpha")
    bk_ja_ctx = vs._build_backup_synthesis_context(ja_ctx, vp_mixed, backup_cfg)
    assert bk_ja_ctx.openai_voice == ""
    assert get_voice_provider("openai_audio").resolve_voice_name(backup_cfg, bk_ja_ctx) == "jf_alpha"

    # Rule 2: JA source="" ("和中文一樣") follows ZH's preset_voice="Vivian", yet JA openai_voice="shimmer" still wins (Rule 4)
    vp_follow = VoiceProfile(
        id="follow",
        name="跟隨中文",
        languages={
            "zh": VoiceLanguageConfig(source="preset", preset_voice="Vivian", openai_voice="nova", backup_voice="zf_002"),
            "ja": VoiceLanguageConfig(source="", preset_voice="Ono_Anna", openai_voice="shimmer", backup_voice=""),
        },
    )
    res_follow_ja = voice_mgr.resolve_for_language(vp_follow, "ja", global_default_instruct=settings.omlx_tts_instruct)
    assert res_follow_ja.used_lang == "zh"
    assert res_follow_ja.tts_mode == "preset"
    assert res_follow_ja.preset_voice == "Vivian"
    assert res_follow_ja.openai_voice == "shimmer"
    assert res_follow_ja.backup_voice == ""

    # Rule 2 (incomplete JA) + Rule 3 (incomplete ZH -> voice_design -> zh.instruct -> global default)
    vp_incomplete = VoiceProfile(
        id="incomplete",
        name="不齊全回退",
        languages={
            "zh": VoiceLanguageConfig(source="voice_clone", ref_audio_file="gone.wav", ref_text="不見了", instruct=""),
            "ja": VoiceLanguageConfig(source="voice_design", instruct=""),
        },
    )
    res_inc_ja = voice_mgr.resolve_for_language(vp_incomplete, "ja", global_default_instruct="全域預設描述")
    assert res_inc_ja.used_lang == "zh"
    assert res_inc_ja.tts_mode == "voice_design"
    assert res_inc_ja.instruct == "全域預設描述"


@pytest.mark.skipif(not (REPO_GATEWAY_DATA / "voice_profiles.json").exists(), reason="the characters of the owner are only in the private repository")
def test_c19_real_characters_migrated_requests_match_pre_c19_baseline(isolate_gateway_data_dir: Path) -> None:
    """All real characters (ZH & JA across oMLX, vLLM-Omni, OpenAI Audio) produce byte-for-byte identical requests after C-19."""
    # Copy real repo profiles.json & voice_profiles.json into isolated tmp_path (NEVER mutate repo files!)
    shutil.copy2(REPO_GATEWAY_DATA / "profiles.json", isolate_gateway_data_dir / "profiles.json")
    repo_v2_data = json.loads((REPO_GATEWAY_DATA / "voice_profiles.json").read_text(encoding="utf-8"))
    assert "gemini_voice_name" not in json.dumps(repo_v2_data)

    voices_dir = isolate_gateway_data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    real_voices_dir = REPO_GATEWAY_DATA / "voices"

    # Reconstruct v1 flat voice_profiles.json from the repo characters so we test the actual v1->v2 migration path too
    v1_entries: dict[str, dict[str, Any]] = {}
    for vid, v2 in repo_v2_data["voice_profiles"].items():
        zh = v2["languages"]["zh"]
        ja = v2["languages"]["ja"]
        for fname in (zh["ref_audio_file"], ja["ref_audio_file"]):
            if not fname:
                continue
            src = real_voices_dir / fname
            if src.is_file() and src.read_bytes()[:4] == b"RIFF":
                shutil.copy2(src, voices_dir / fname)
            else:
                # CI fallback when Git LFS audio files are pointer stubs
                (voices_dir / fname).write_bytes(DUMMY_WAV_24K)
        v1_entries[vid] = {
            "id": vid,
            "name": v2["name"],
            "tts_mode": zh["source"],
            "tts_instruct": zh["instruct"],
            "tts_instruct_ja": ja["instruct"],
            "ref_audio_file": zh["ref_audio_file"],
            "ref_text": zh["ref_text"],
            "ref_audio_file_ja": ja["ref_audio_file"],
            "ref_text_ja": ja["ref_text"],
            "openai_voice": zh["openai_voice"],
            "openai_voice_ja": ja["openai_voice"],
            "preset_voice": zh["preset_voice"],
            "preset_voice_ja": ja["preset_voice"],
            "gemini_voice_name": "Aoede",
        }

    assert set(v1_entries.keys()) >= {"qianwen", "gemini", "deepseek", "grok", "claude", "glm", "gpt"}
    (isolate_gateway_data_dir / "voice_profiles.json").write_text(
        json.dumps({"voice_profiles": v1_entries}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    profile_mgr = ProfileManager()
    voice_mgr = VoiceProfileManager(profile_mgr=profile_mgr)
    migrated_v2 = json.loads((isolate_gateway_data_dir / "voice_profiles.json").read_text(encoding="utf-8"))
    english = [voice["languages"].pop("en") for voice in migrated_v2["voice_profiles"].values()]
    assert {slot["source"] for slot in english} == {""}  # none of them had an English voice before there was English
    assert migrated_v2 == repo_v2_data

    settings = _make_settings()
    pcfg_map = _provider_configs()
    vs = VoiceService(lambda: settings, profile_mgr=profile_mgr, voice_mgr=voice_mgr)

    async def _verify_all() -> int:
        count = 0
        for pid in sorted(v1_entries.keys()):
            prof = profile_mgr.get(pid)
            assert prof is not None
            for lang_mode in ("zh", "ja"):
                old_ctx = _legacy_v1_build_ctx(v1_entries[pid], lang_mode, settings, voice_mgr, voice_id=pid)
                new_ctx = vs._build_synthesis_context(SAMPLES[lang_mode], profile=prof, language_override=lang_mode)
                assert new_ctx is not None
                for pname, pcfg in pcfg_map.items():
                    old_req = await _capture_provider_request(pname, pcfg, old_ctx)
                    new_req = await _capture_provider_request(pname, pcfg, new_ctx)
                    assert new_req == old_req, f"Mismatch for {pid}/{pname}/{lang_mode}"
                    count += 1
        return count

    assert asyncio.run(_verify_all()) == len(v1_entries) * 2 * 3


def test_c19_double_migration_idempotent_v1_backup_and_corrupt_file(isolate_gateway_data_dir: Path) -> None:
    """Migrating twice produces identical output without overwriting voice_profiles.v1.json; corrupt files preserve backup."""
    vp_path = isolate_gateway_data_dir / "voice_profiles.json"
    v1_backup = isolate_gateway_data_dir / "voice_profiles.v1.json"

    original_v1 = {
        "voice_profiles": {
            "demo": {
                "id": "demo",
                "name": "示範聲線",
                "tts_mode": "voice_design",
                "tts_instruct": "溫柔女聲",
                "tts_instruct_ja": "優しい声",
                "openai_voice": "nova",
                "gemini_voice_name": "Leda",
                "backup_voices": {"zh": "zf_001", "ja": "jf_alpha"},
            }
        }
    }
    raw_v1_text = json.dumps(original_v1, ensure_ascii=False, indent=2)
    vp_path.write_text(raw_v1_text, encoding="utf-8")

    # 1) First load migrates v1 -> v2 and writes voice_profiles.v1.json
    mgr1 = VoiceProfileManager(profile_mgr=None)
    assert v1_backup.exists()
    assert v1_backup.read_text(encoding="utf-8") == raw_v1_text
    v2_bytes_first = vp_path.read_bytes()
    v2_doc = json.loads(v2_bytes_first.decode("utf-8"))
    assert "gemini_voice_name" not in json.dumps(v2_doc)
    assert v2_doc["voice_profiles"]["demo"]["languages"]["zh"]["backup_voice"] == "zf_001"
    assert v2_doc["voice_profiles"]["demo"]["languages"]["ja"]["source"] == "voice_design"
    assert v2_doc["voice_profiles"]["demo"]["languages"]["ja"]["backup_voice"] == "jf_alpha"

    # 2) Mark v1 backup, reload again -> v2 unchanged, v1 backup NOT overwritten
    v1_backup.write_text('{"sentinel": "must-not-overwrite"}', encoding="utf-8")
    mgr2 = VoiceProfileManager(profile_mgr=None)
    assert vp_path.read_bytes() == v2_bytes_first
    assert json.loads(v1_backup.read_text(encoding="utf-8")) == {"sentinel": "must-not-overwrite"}
    assert mgr2.get("demo") == mgr1.get("demo")

    # 3) Corrupt voice_profiles.json -> backed up to .corrupt-* without crashing or overwriting with empty defaults
    vp_path.write_text("{corrupt json!!!", encoding="utf-8")
    mgr3 = VoiceProfileManager(profile_mgr=None)
    assert mgr3.list_public() == []
    corrupt_backups = list(isolate_gateway_data_dir.glob("voice_profiles.json.corrupt-*"))
    assert len(corrupt_backups) == 1
    assert corrupt_backups[0].read_text(encoding="utf-8") == "{corrupt json!!!"
    # Must NOT overwrite the corrupt file with empty defaults
    assert vp_path.read_text(encoding="utf-8") == "{corrupt json!!!"


def test_c19_api_partial_languages_and_legacy_console_compatibility(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify API schema, partial languages updates, invalid lang rejection, and legacy console non-clobbering."""
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "")
    app = create_app()
    with TestClient(app) as client:
        # 1) Create voice profile with explicit per-language settings
        r_create = client.post(
            "/api/voice-profiles",
            json={
                "id": "custom_v",
                "name": "雙語測試",
                "languages": {
                    "zh": {"source": "voice_design", "instruct": "清亮中文", "openai_voice": "nova", "backup_voice": "zf_001"},
                    "ja": {"source": "preset", "preset_voice": "Ono_Anna", "backup_voice": "jf_alpha"},
                },
            },
        )
        assert r_create.status_code == 200
        vp = r_create.json()["voice_profile"]
        assert "gemini_voice_name" not in vp
        assert vp["tts_mode"] == "voice_design"
        assert vp["languages"]["zh"]["source"] == "voice_design"
        assert vp["languages"]["zh"]["has_ref_audio"] is False
        assert vp["languages"]["zh"]["ref_audio_size"] == 0
        assert vp["languages"]["ja"]["source"] == "preset"
        assert vp["languages"]["ja"]["preset_voice"] == "Ono_Anna"

        # 2) Partial languages update touches ONLY the specified language & field
        r_part = client.post(
            "/api/voice-profiles/custom_v",
            json={"languages": {"ja": {"preset_voice": "Vivian"}}},
        )
        assert r_part.status_code == 200
        vp2 = r_part.json()["voice_profile"]
        assert vp2["languages"]["ja"]["source"] == "preset"
        assert vp2["languages"]["ja"]["preset_voice"] == "Vivian"
        assert vp2["languages"]["ja"]["backup_voice"] == "jf_alpha"
        assert vp2["languages"]["zh"]["instruct"] == "清亮中文"

        # 3) Unsupported language code is rejected with 400
        r_bad = client.post(
            "/api/voice-profiles/custom_v",
            json={"languages": {"fr": {"source": "preset"}}},
        )
        assert r_bad.status_code == 400

        # 4) Old console full-form save changing ONLY `name` (echoing unchanged tts_mode + legacy gemini_voice_name)
        # MUST NOT clobber JA's custom `source="preset"`!
        r_legacy_rename = client.post(
            "/api/voice-profiles/custom_v",
            json={
                "name": "改名後聲線",
                "tts_mode": vp2["tts_mode"],
                "tts_instruct": vp2["tts_instruct"],
                "tts_instruct_ja": vp2["tts_instruct_ja"],
                "ref_text": vp2["ref_text"],
                "ref_text_ja": vp2["ref_text_ja"],
                "openai_voice": vp2["openai_voice"],
                "openai_voice_ja": vp2["openai_voice_ja"],
                "preset_voice": vp2["preset_voice"],
                "preset_voice_ja": vp2["preset_voice_ja"],
                "backup_voices": vp2["backup_voices"],
                "gemini_voice_name": "Aoede",
            },
        )
        assert r_legacy_rename.status_code == 200
        vp3 = r_legacy_rename.json()["voice_profile"]
        assert vp3["name"] == "改名後聲線"
        assert "gemini_voice_name" not in vp3
        assert vp3["languages"]["ja"]["source"] == "preset"
        assert vp3["languages"]["ja"]["preset_voice"] == "Vivian"

        # 5) Uploading ZH ref audio sets ONLY zh.source="voice_clone"; JA's custom source="preset" is untouched!
        r_up_zh = client.post(
            "/api/voice-profiles/custom_v/ref-audio?lang=zh",
            files={"file": ("zh_sample.wav", DUMMY_WAV_16K, "audio/wav")},
        )
        assert r_up_zh.status_code == 200
        vp4 = r_up_zh.json()["voice_profile"]
        assert vp4["languages"]["zh"]["source"] == "voice_clone"
        assert vp4["languages"]["zh"]["has_ref_audio"] is True
        assert vp4["languages"]["zh"]["ref_audio_size"] == len(DUMMY_WAV_16K)
        assert vp4["languages"]["ja"]["source"] == "preset"

        # 6) Clearing ZH ref audio leaves JA's custom source="preset" untouched
        r_del_zh = client.delete("/api/voice-profiles/custom_v/ref-audio?lang=zh")
        assert r_del_zh.status_code == 200
        vp5 = r_del_zh.json()["voice_profile"]
        assert vp5["languages"]["zh"]["has_ref_audio"] is False
        assert vp5["languages"]["ja"]["source"] == "preset"

        # 7) Clearing JA ref audio also leaves JA's source untouched
        r_del_ja = client.delete("/api/voice-profiles/custom_v/ref-audio?lang=ja")
        assert r_del_ja.status_code == 200
        assert r_del_ja.json()["voice_profile"]["languages"]["ja"]["source"] == "preset"

        # 8) Uploading JA ref audio sets ONLY ja.source="voice_clone" (leaves zh.source untouched!)
        client.post("/api/voice-profiles/custom_v", json={"languages": {"zh": {"source": "voice_design"}}})
        r_up_ja = client.post(
            "/api/voice-profiles/custom_v/ref-audio?lang=ja",
            files={"file": ("ja_sample.wav", DUMMY_WAV_16K, "audio/wav")},
        )
        assert r_up_ja.status_code == 200
        vp6 = r_up_ja.json()["voice_profile"]
        assert vp6["languages"]["zh"]["source"] == "voice_design"
        assert vp6["languages"]["ja"]["source"] == "voice_clone"
        assert vp6["languages"]["ja"]["has_ref_audio"] is True

        # 9) When old console TRULY changes `tts_mode`, JA source IS recomputed via migration table
        r_change_mode = client.post(
            "/api/voice-profiles/custom_v",
            json={"tts_mode": "preset", "tts_instruct_ja": "優しい声"},
        )
        assert r_change_mode.status_code == 200
        vp7 = r_change_mode.json()["voice_profile"]
        assert vp7["languages"]["zh"]["source"] == "preset"
        assert vp7["languages"]["ja"]["source"] == "preset"

        r_change_design = client.post(
            "/api/voice-profiles/custom_v",
            json={"tts_mode": "voice_design", "tts_instruct_ja": ""},
        )
        assert r_change_design.status_code == 200
        vp8 = r_change_design.json()["voice_profile"]
        assert vp8["languages"]["zh"]["source"] == "voice_design"
        assert vp8["languages"]["ja"]["source"] == ""

        # 10) Verify persisted voice_profiles.json on disk contains zero gemini_voice_name
        disk_text = (isolate_gateway_data_dir / "voice_profiles.json").read_text(encoding="utf-8")
        assert "gemini_voice_name" not in disk_text


def test_c19_check_switch_impact_respects_active_language_openai_voice(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check_switch_impact recognizes per-language openai_voice (active lang or ZH fallback)."""
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "")
    app = create_app()
    with TestClient(app) as client:
        r_prof = client.post("/api/profiles/qianwen", json={"language_mode": "ja"})
        assert r_prof.status_code == 200
        vp_id = r_prof.json()["voice_profile_id"]
        assert vp_id
        r_vp = client.post(
            f"/api/voice-profiles/{vp_id}",
            json={"languages": {"zh": {"openai_voice": ""}, "ja": {"openai_voice": "nova"}}},
        )
        assert r_vp.status_code == 200
        res = client.get("/api/voice-service/switch-impact", params={"target_provider": "openai_audio"}).json()
        affected_ids = {item["profile_id"] for item in res["affected_characters"]}
        assert "qianwen" not in affected_ids


def test_c19_japanese_description_typed_in_the_original_console_is_used(isolate_gateway_data_dir: Path) -> None:
    """The original console never shows the Japanese source, so filling in the Japanese description has to be enough."""
    mgr = VoiceProfileManager()
    vp = mgr.create(VoiceProfileCreate(name="新聲線", tts_mode="voice_design", tts_instruct="溫柔"))

    def spoken() -> tuple[str, str]:
        res = mgr.resolve_for_language(mgr.get(vp.id), "ja")
        return res.used_lang, res.instruct

    form = {"name": "新聲線", "tts_mode": "voice_design", "tts_instruct": "溫柔", "tts_instruct_ja": "やさしい声"}
    mgr.update(vp.id, VoiceProfileUpdate(**form))
    assert spoken() == ("ja", "やさしい声")
    mgr.update(vp.id, VoiceProfileUpdate(**{**form, "tts_instruct_ja": ""}))
    assert spoken() == ("zh", "溫柔")

    # A source picked on purpose in the new console stays, whatever the original console saves
    mgr.update(vp.id, VoiceProfileUpdate(languages={"ja": VoiceLanguagePatch(source="preset")}))
    mgr.update(vp.id, VoiceProfileUpdate(**{**form, "name": "改名"}))
    assert mgr.get(vp.id).languages["ja"].source == "preset"
    assert mgr.get(vp.id).languages["ja"].instruct == "やさしい声"

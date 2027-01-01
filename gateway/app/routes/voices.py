from __future__ import annotations

import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, File, HTTPException, Response, UploadFile
import httpx
from pydantic import BaseModel

from ..context import AppContext
from ..host import speech_installer
from ..lang import tr
from ..languages import SPOKEN, spoken_language
from ..model_profiles import ModelProfileManager
from ..protocol import WATCH_OUTPUT_SAMPLE_RATE, pcm16_to_wav_bytes
from ..storage import what_failed
from ..voice_profiles import VoiceLanguagePatch, VoiceProfileCreate, VoiceProfileUpdate, preset_voices
from ..voice_providers import audio_mime_for_filename
from ..voice_service import (
    explain_service_error,
    format_service_error,
    list_voice_providers_public,
    normalize_openai_audio_base_url,
)

logger = logging.getLogger("watchbot.gateway")


def language_of_clip(asked: str) -> str:
    """`ja-JP` as well. For a language that nobody speaks here there is no clip, least of all the Chinese one."""
    if (short := asked.strip().lower().partition("-")[0]) not in SPOKEN:
        raise HTTPException(status_code=400, detail=tr("不支援的聲線語言代碼：{lang}", lang=asked))
    return short


DEFAULT_LOCAL_VOICE_CPU_URLS: tuple[str, ...] = (
    "http://127.0.0.1:18766",
    "http://voice-cpu:18766",
)


SAMPLES = {
    "zh": "嗨，你好呀，我是你的隨身小搭檔，今天也要開開心心、順順利利的喔。",
    "ja": "ご主人様、こんにちは。今日も一緒におしゃべりしましょうね！",
    "en": "Hi there! I’m the little companion on your wrist. I hope you have a lovely day today.",
}


class TestVoiceRequest(BaseModel):
    text: str = ""
    lang: str = "zh"
    profile_id: str | None = None
    target: Literal["primary", "backup"] = "primary"


class DiscoverVoicesRequest(BaseModel):
    base_url: str = ""
    api_key: str = ""
    target: Literal["primary", "backup"] = "primary"
    model_profile_id: str = ""  # the voice service of this model instead of the shared one
    voice_pipeline: str = ""  # its type in the form, which may not be saved yet


def _local_voice_cpu_candidates() -> list[str]:
    raw = (os.environ.get("WATCHBOT_VOICE_CPU_URLS") or "").strip()
    if raw:
        items = [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]
        if items:
            return items
    return list(DEFAULT_LOCAL_VOICE_CPU_URLS)


def _normalize_voices_payload(payload: Any) -> dict[str, Any]:
    """Normalize `/v1/voices` responses from voice-cpu, Kokoro-FastAPI, or OpenAI-compatible servers."""
    voices: list[dict[str, str]] = []
    by_lang: dict[str, list[str]] = {}
    defaults: dict[str, str] = {}
    if isinstance(payload, dict):
        raw_defaults = payload.get("default_voices")
        if isinstance(raw_defaults, dict):
            defaults = {str(k): str(v) for k, v in raw_defaults.items() if k and v}
        raw_by_lang = payload.get("by_language")
        if isinstance(raw_by_lang, dict):
            for lang_k, arr in raw_by_lang.items():
                if isinstance(arr, list):
                    clean_arr = [str(v).strip() for v in arr if str(v).strip()]
                    if clean_arr:
                        by_lang[str(lang_k)] = clean_arr
        raw_list = payload.get("voices") if isinstance(payload.get("voices"), list) else payload.get("data")
    elif isinstance(payload, list):
        raw_list = payload
    else:
        raw_list = []

    seen: set[str] = set()
    for item in raw_list or []:
        if isinstance(item, str):
            vid = item.strip()
            meta = {"id": vid, "language": "", "gender": "", "model": ""}
        elif isinstance(item, dict):
            vid = str(item.get("id") or item.get("voice") or item.get("name") or "").strip()
            meta = {
                "id": vid,
                "language": str(item.get("language") or "").strip(),
                "gender": str(item.get("gender") or "").strip(),
                "model": str(item.get("model") or "").strip(),
            }
        else:
            continue
        if not vid or vid in seen:
            continue
        seen.add(vid)
        voices.append(meta)
    return {"voices": voices, "by_language": by_lang, "default_voices": defaults}


def build_voices_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/voice-profiles")
    async def list_voice_profiles() -> dict[str, Any]:
        return {
            "voice_profiles": ctx.voice_mgr.list_public(ctx.profile_mgr),
            "preset_voices": preset_voices(),
        }

    @router.post("/api/voice-profiles")
    async def create_voice_profile(req: VoiceProfileCreate) -> dict[str, Any]:
        try:
            created = ctx.voice_mgr.create(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pub_voices = ctx.voice_mgr.list_public(ctx.profile_mgr)
        await ctx.hub.broadcast_monitors({"type": "voice_profiles_updated", "voice_profiles": pub_voices})
        return {
            "ok": True,
            "voice_profile": ctx.voice_mgr.public_dict(created, ctx.profile_mgr),
            "voice_profiles": pub_voices,
        }

    @router.post("/api/voice-profiles/{vp_id}")
    async def update_voice_profile(vp_id: str, patch: VoiceProfileUpdate) -> dict[str, Any]:
        try:
            updated = ctx.voice_mgr.update(vp_id, patch)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此聲線，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pub_voices = ctx.voice_mgr.list_public(ctx.profile_mgr)
        await ctx.hub.broadcast_monitors({"type": "voice_profiles_updated", "voice_profiles": pub_voices})
        await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
        return {
            "ok": True,
            "voice_profile": ctx.voice_mgr.public_dict(updated, ctx.profile_mgr),
            "voice_profiles": pub_voices,
        }

    @router.delete("/api/voice-profiles/{vp_id}")
    async def delete_voice_profile(vp_id: str) -> dict[str, Any]:
        try:
            ctx.voice_mgr.delete(vp_id, profile_mgr=ctx.profile_mgr)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此聲線，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pub_voices = ctx.voice_mgr.list_public(ctx.profile_mgr)
        await ctx.hub.broadcast_monitors({"type": "voice_profiles_updated", "voice_profiles": pub_voices})
        return {"ok": True, "deleted_id": vp_id, "voice_profiles": pub_voices}

    @router.get("/api/voice-profiles/{vp_id}/ref-audio")
    async def get_voice_profile_ref_audio(vp_id: str, lang: str = "zh") -> Response:
        vp = ctx.voice_mgr.get(vp_id)
        if vp is None:
            raise HTTPException(status_code=404, detail=tr("找不到此聲線，可能已被刪除"))
        norm_lang = language_of_clip(lang)
        path = ctx.voice_mgr.get_ref_audio_path(vp, lang=norm_lang)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail=tr("尚未上傳參考音"))
        return Response(
            content=path.read_bytes(),
            media_type=audio_mime_for_filename(path.name),
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/voice-profiles/{vp_id}/ref-audio")
    async def upload_voice_profile_ref_audio(vp_id: str, file: UploadFile = File(...), lang: str = "zh") -> dict[str, Any]:
        norm_lang = language_of_clip(lang)
        raw = await file.read()
        try:
            updated = ctx.voice_mgr.save_ref_audio(vp_id, file.filename or "ref.wav", raw, lang=norm_lang, profile_mgr=ctx.profile_mgr)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此聲線，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        auto_ref_text = ""
        if raw[:4] == b"RIFF":
            try:
                from ..protocol import wav_bytes_to_pcm16

                pcm16 = wav_bytes_to_pcm16(raw, target_rate=16000)
                auto_ref_text = (await ctx.voice_service.transcribe(pcm16, convert_display=(norm_lang != "ja"))).strip()
            except Exception as exc:
                logger.info("Auto-ASR on uploaded voice profile ref audio skipped: %s", what_failed(exc))

        updated = ctx.voice_mgr.update(
            vp_id,
            VoiceProfileUpdate(languages={norm_lang: VoiceLanguagePatch(ref_text=auto_ref_text)}),
        )
        pub_voices = ctx.voice_mgr.list_public(ctx.profile_mgr)
        await ctx.hub.broadcast_monitors({"type": "voice_profiles_updated", "voice_profiles": pub_voices})
        await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
        return {
            "ok": True,
            "lang": norm_lang,
            "voice_profile": ctx.voice_mgr.public_dict(updated, ctx.profile_mgr),
            "voice_profiles": pub_voices,
            "auto_ref_text": auto_ref_text,
        }

    @router.delete("/api/voice-profiles/{vp_id}/ref-audio")
    async def delete_voice_profile_ref_audio(vp_id: str, lang: str = "zh") -> dict[str, Any]:
        norm_lang = language_of_clip(lang)
        try:
            updated = ctx.voice_mgr.clear_ref_audio(vp_id, lang=norm_lang, profile_mgr=ctx.profile_mgr)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此聲線，可能已被刪除"))
        pub_voices = ctx.voice_mgr.list_public(ctx.profile_mgr)
        await ctx.hub.broadcast_monitors({"type": "voice_profiles_updated", "voice_profiles": pub_voices})
        await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
        return {
            "ok": True,
            "lang": norm_lang,
            "voice_profile": ctx.voice_mgr.public_dict(updated, ctx.profile_mgr),
            "voice_profiles": pub_voices,
        }

    @router.post("/api/voice-profiles/{vp_id}/test")
    async def test_voice_profile(vp_id: str, req: TestVoiceRequest) -> Response:
        vp = ctx.voice_mgr.get(vp_id)
        if vp is None:
            raise HTTPException(status_code=404, detail=tr("找不到此聲線，可能已被刪除"))
        ctx_prof = ctx.profile_mgr.get(req.profile_id) if req.profile_id else ctx.profile_mgr.active_profile
        if ctx_prof is None:
            ctx_prof = ctx.profile_mgr.active_profile
        norm_lang = spoken_language(req.lang)
        sample_text = req.text.strip() or SAMPLES[norm_lang]
        if req.target == "backup":
            target_cfg = ctx.voice_service.resolve_backup_config()
            if not ctx.voice_service.is_tts_configured(target_cfg):
                raise HTTPException(status_code=400, detail=tr("尚未設定備用語音服務"))
        else:
            target_cfg = ctx.voice_service.resolve_service_config(ctx_prof)
            if not ctx.voice_service.is_tts_configured(target_cfg):
                raise HTTPException(status_code=400, detail=tr("尚未設定語音服務（目前為純文字模式）"))
        try:
            pcm24 = await ctx.voice_service.synthesize_sentence(
                sample_text,
                profile=ctx_prof,
                language_override=norm_lang,
                voice_profile=vp,
                service_config=target_cfg,
                allow_backup=False,
                for_backup=(req.target == "backup"),
            )
            if not pcm24:
                raise RuntimeError(tr("TTS 回傳空白音訊"))
            wav_bytes = pcm16_to_wav_bytes(pcm24, sample_rate=WATCH_OUTPUT_SAMPLE_RATE)
            return Response(content=wav_bytes, media_type="audio/wav")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=tr("試聽失敗：{why}", why=format_service_error(exc, kind='voice')))

    @router.get("/api/voice-providers")
    async def list_voice_providers() -> dict[str, Any]:
        shared_cfg = ctx.voice_service.resolve_shared_config()
        return {
            "providers": list_voice_providers_public(),
            "shared_provider": shared_cfg.provider,
            "preset_voices": preset_voices(),
        }

    @router.get("/api/voice-service/switch-impact")
    async def voice_service_switch_impact(
        target_provider: str,
        scope: str = "shared",
        model_profile_id: str = "",
    ) -> dict[str, Any]:
        return ctx.voice_service.check_switch_impact(
            target_provider,
            scope=scope,
            model_profile_id=model_profile_id,
        )

    @router.get("/api/voice-service/local-cpu")
    async def detect_local_cpu_voice() -> dict[str, Any]:
        """Probe local host and Docker `voice-cpu` health endpoints (browsers cannot reach Docker hostnames)."""
        candidates = _local_voice_cpu_candidates()
        checked: list[str] = []
        timeout = httpx.Timeout(1.5, connect=1.5)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for base in candidates:
                health_url = f"{base}/health"
                checked.append(health_url)
                try:
                    resp = await client.get(health_url)
                    if resp.status_code != 200:
                        continue
                    data = resp.json()
                    if not isinstance(data, dict) or not data.get("ok") or data.get("service") != "watchbot-voice-cpu":
                        continue
                except Exception:
                    continue

                voices_info: dict[str, Any] = {"voices": [], "by_language": {}, "default_voices": {}}
                try:
                    v_resp = await client.get(f"{base}/v1/voices")
                    if v_resp.status_code == 200:
                        voices_info = _normalize_voices_payload(v_resp.json())
                except Exception:
                    pass

                return {
                    "found": True,
                    "base_url": f"{base}/v1",
                    "health_url": health_url,
                    "version": str(data.get("version") or ""),
                    "kokoro_variant": str(data.get("kokoro_variant") or "fp16"),
                    "installed": data.get("installed") if isinstance(data.get("installed"), dict) else {},
                    "default_voices": data.get("default_voices")
                    if isinstance(data.get("default_voices"), dict)
                    else voices_info["default_voices"],
                    "components": data.get("components") if isinstance(data.get("components"), dict) else {},
                    "voices": voices_info["voices"],
                    "by_language": voices_info["by_language"],
                }

        return {
            "found": False,
            "installer": speech_installer(),
            "checked": checked,
            "installed": {},
            "default_voices": {},
            "components": {},
            "voices": [],
            "by_language": {},
        }

    @router.post("/api/voice-service/voices")
    async def list_remote_voices(req: DiscoverVoicesRequest) -> dict[str, Any]:
        """Fetch `/v1/voices` (or `/v1/audio/voices`) from an OpenAI-compatible voice server with R5 key scoping."""
        if req.model_profile_id:
            mp = ctx.model_mgr.get(req.model_profile_id)
            if mp is None:
                raise HTTPException(status_code=404, detail=tr("找不到此模型，可能已被刪除"))
            if req.voice_pipeline and req.voice_pipeline != mp.voice_pipeline:  # the stored address and keys are of another type
                mp = mp.model_copy(update={"voice_pipeline": req.voice_pipeline, "voice_base_url": "", "voice_api_key": "", "voice_tts_base_url": "", "voice_tts_api_key": ""})
            cfg = ctx.voice_service.resolve_service_config(model_profile=mp)
        elif req.target == "backup":
            cfg = ctx.voice_service.resolve_backup_config()
        else:
            cfg = ctx.voice_service.resolve_shared_config()
        # An address that was sent empty is an emptied box in the form: a key that was typed there is not for the stored address
        emptied = "base_url" in req.model_fields_set and not req.base_url.strip()
        raw_base = "" if emptied else (req.base_url or "").strip() or (cfg.tts_base_url or "").strip() or (cfg.asr_base_url or "").strip()
        if not raw_base:
            return {"ok": False, "error": tr("尚未設定語音伺服器網址"), "voices": [], "by_language": {}, "default_voices": {}}
        eff_base = normalize_openai_audio_base_url(raw_base)

        raw_key = (req.api_key or "").strip()
        eff_key = ""
        if raw_key and raw_key != "***":
            eff_key = raw_key
        else:
            # R5: Only reuse a stored key when the requested URL shares the exact same origin
            eff_origin = ModelProfileManager._url_origin_key(eff_base)
            stored_asr = normalize_openai_audio_base_url(cfg.asr_base_url) if (cfg.asr_base_url or "").strip() else ""
            stored_tts = normalize_openai_audio_base_url(cfg.tts_base_url) if (cfg.tts_base_url or "").strip() else stored_asr
            if stored_tts and cfg.tts_api_key and ModelProfileManager._url_origin_key(stored_tts) == eff_origin:
                eff_key = cfg.tts_api_key.strip()
            elif stored_asr and cfg.asr_api_key and ModelProfileManager._url_origin_key(stored_asr) == eff_origin:
                eff_key = cfg.asr_api_key.strip()

        headers: dict[str, str] = {}
        if eff_key and eff_key != "not-needed":
            headers["Authorization"] = f"Bearer {eff_key}"

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=3.0)) as client:
                resp = await client.get(f"{eff_base}/voices", headers=headers)
                if resp.status_code == 404:
                    resp = await client.get(f"{eff_base}/audio/voices", headers=headers)
                resp.raise_for_status()
                norm = _normalize_voices_payload(resp.json())
            return {"ok": True, **norm}
        except Exception as exc:
            return {
                "ok": False,
                "error": explain_service_error(exc, kind="voice"),
                "voices": [],
                "by_language": {},
                "default_voices": {},
            }

    return router

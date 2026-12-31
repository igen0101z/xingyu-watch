from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import RuntimeConfigUpdate
from ..context import AppContext
from ..lang import tr
from ..memory_store import NO_MODEL
from ..model_profiles import (
    ModelProfileCreate,
    ModelProfileManager,
    ModelProfileUpdate,
    discover_provider_models,
    gemini_model_of,
    missing_model_message,
)
from ..storage import all_or_nothing
from ..voice_providers import OPENAI_AUDIO_DEFAULT_BASE_URL


class ModelDiscoverRequest(BaseModel):
    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    preset: str = ""
    category: str = "llm"
    target: str = "llm"
    voice_pipeline: str = ""  # the type of voice service in the form, which may not be saved yet


def build_models_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/model-profiles")
    async def list_model_profiles() -> dict[str, Any]:
        return {
            "model_profiles": ctx.model_mgr.list_public(ctx.config_mgr.settings),
            "openai_presets": ctx.profile_mgr.list_public()["openai_presets"],
        }

    def give(mp_id: str) -> list[str]:
        """The first model goes to every character, as long as nobody has ever answered here. Later on, nobody gets another one unasked."""
        return [] if ctx.billing_svc.usage_store.ever_used() else ctx.model_mgr.give_to_everybody(ctx.profile_mgr, mp_id, ctx.config_mgr.settings)

    async def tell_about_characters(now_other: bool) -> None:
        """`now_other`: the active character has another model than before, or its model has changed."""
        if now_other:
            await ctx.broadcast_profile_change()
        else:
            await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
            await ctx.hub.broadcast_watches({"type": "profiles_updated", "profiles": ctx.profile_mgr.list_watch_compact(ctx.model_mgr)})

    @router.post("/api/model-profiles")
    async def create_model_profile(req: ModelProfileCreate) -> dict[str, Any]:
        try:
            with all_or_nothing(ctx.model_mgr, ctx.profile_mgr):
                created = ctx.model_mgr.create(req)
                given = give(created.id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pub_models = ctx.model_mgr.list_public(ctx.config_mgr.settings)
        await ctx.hub.broadcast_monitors({"type": "model_profiles_updated", "model_profiles": pub_models})
        if given:
            await tell_about_characters(ctx.profile_mgr.active_id in given)
        return {
            "ok": True,
            "given_to": given,
            "model_profile": ctx.model_mgr.public_dict(created, ctx.config_mgr.settings),
            "model_profiles": pub_models,
        }

    @router.post("/api/model-profiles/{mp_id}")
    async def update_model_profile(mp_id: str, patch: ModelProfileUpdate) -> dict[str, Any]:
        before = ctx.model_mgr.get(mp_id)
        try:
            with all_or_nothing(ctx.model_mgr, ctx.config_mgr, ctx.profile_mgr):
                updated = ctx.model_mgr.update(mp_id, patch)

                # Mirror primary built-in settings back into RuntimeConfig for smooth legacy compatibility
                cfg_patch_kwargs: dict[str, Any] = {}
                if mp_id == "qwen" and updated.llm_provider == "omlx":
                    if updated.llm_model:
                        cfg_patch_kwargs["omlx_llm_model"] = updated.llm_model
                    cfg_patch_kwargs["omlx_disable_thinking"] = updated.llm_disable_thinking
                    cfg_patch_kwargs["omlx_temperature"] = updated.llm_temperature
                    cfg_patch_kwargs["omlx_max_tokens"] = updated.llm_max_tokens
                elif mp_id == "gemini" and updated.llm_provider == "gemini":
                    # An empty key removes it, but not when the model comes back from another service: other models still use it
                    if updated.llm_api_key or (patch.llm_api_key == "" and before is not None and before.llm_provider == "gemini"):
                        cfg_patch_kwargs["gemini_api_key"] = updated.llm_api_key
                    if updated.llm_model or (patch.llm_model == "" and before is not None and before.llm_provider == "gemini"):
                        cfg_patch_kwargs["gemini_text_model"] = updated.llm_model
                    if updated.gemini_live_model or (patch.gemini_live_model == "" and before is not None and before.llm_provider == "gemini"):
                        cfg_patch_kwargs["gemini_live_model"] = updated.gemini_live_model
                    if updated.gemini_voice_name:
                        cfg_patch_kwargs["gemini_voice_name"] = updated.gemini_voice_name
                    cfg_patch_kwargs["gemini_enable_search"] = updated.llm_enable_search
                if cfg_patch_kwargs:
                    ctx.config_mgr.update(RuntimeConfigUpdate(**cfg_patch_kwargs))
                touched = ctx.model_mgr.sync_bound_characters(ctx.profile_mgr, mp_id)
                given = give(mp_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此模型，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if cfg_patch_kwargs:
            await ctx.hub.broadcast_monitors({"type": "config_updated", "config": ctx.config_mgr.public_dict()})
        await ctx.voice_service.on_config_changed()
        ctx.billing_svc.invalidate(mp_id)
        pub_models = ctx.model_mgr.list_public(ctx.config_mgr.settings)
        await ctx.hub.broadcast_monitors({"type": "model_profiles_updated", "model_profiles": pub_models})
        await tell_about_characters(ctx.profile_mgr.active_id in touched or ctx.profile_mgr.active_profile.model_profile_id == mp_id)
        return {
            "ok": True,
            "given_to": given,
            "model_profile": ctx.model_mgr.public_dict(updated, ctx.config_mgr.settings),
            "model_profiles": pub_models,
        }

    @router.delete("/api/model-profiles/{mp_id}")
    async def delete_model_profile(mp_id: str) -> dict[str, Any]:
        reads_memories = ctx.config_mgr.settings.memory_extract_model_profile_id == mp_id
        try:
            with all_or_nothing(ctx.model_mgr, ctx.config_mgr):
                ctx.model_mgr.delete(mp_id, profile_mgr=ctx.profile_mgr)
                if reads_memories:
                    # Never fall back to "follow the character" here: that could send memories to a cloud model. So could the
                    # built-in one, now or when it is set up for another service later (C-63). Somebody has to choose.
                    ctx.config_mgr.update(RuntimeConfigUpdate(memory_extract_model_profile_id=NO_MODEL))
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此模型，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if reads_memories:
            await ctx.hub.broadcast_monitors({"type": "config_updated", "config": ctx.config_mgr.public_dict()})
        pub_models = ctx.model_mgr.list_public(ctx.config_mgr.settings)
        ctx.billing_svc.invalidate(mp_id)
        await ctx.hub.broadcast_monitors({"type": "model_profiles_updated", "model_profiles": pub_models})
        return {"ok": True, "deleted_id": mp_id, "model_profiles": pub_models}

    @router.get("/api/billing/summary")
    async def get_billing_summary(refresh: bool = False) -> dict[str, Any]:
        items = await ctx.billing_svc.get_all_billing(
            list(ctx.model_mgr._models.values()),
            force_refresh=bool(refresh),
        )
        return {"ok": True, "items": items}

    @router.get("/api/model-profiles/{mp_id}/billing")
    async def get_model_profile_billing(mp_id: str, refresh: bool = False) -> dict[str, Any]:
        mp = ctx.model_mgr.get(mp_id)
        if mp is None:
            raise HTTPException(status_code=404, detail=tr("找不到此模型，可能已被刪除"))
        data = await ctx.billing_svc.get_profile_billing(mp, force_refresh=bool(refresh))
        return {"ok": True, **data}

    @router.post("/api/models/discover")
    async def discover_models(req: ModelDiscoverRequest) -> dict[str, Any]:
        eff_prov = (req.provider or "omlx").strip().lower()
        raw_req_key = (req.api_key or "").strip()
        eff_key = "" if raw_req_key == "***" else raw_req_key
        if eff_prov == "gemini" and not eff_key:
            gem_mp = ctx.model_mgr.get("gemini")
            if gem_mp and (gem_mp.llm_api_key or "").strip():
                eff_key = gem_mp.llm_api_key.strip()
            else:
                for m in ctx.model_mgr._models.values():
                    if m.llm_provider == "gemini" and (m.llm_api_key or "").strip():
                        eff_key = m.llm_api_key.strip()
                        break
        elif eff_prov == "omlx" and raw_req_key == "***":
            s = ctx.config_mgr.settings  # one address for listening and speaking. The key of the main service is looked up with its address
            same = ModelProfileManager._url_origin_key(req.base_url) == ModelProfileManager._url_origin_key(s.backup_voice_asr_base_url)
            if (req.target or "").startswith("backup_voice") and s.backup_voice_provider == "omlx" and req.base_url.strip() and same:
                eff_key = s.backup_voice_asr_api_key.strip()
        elif eff_prov == "openai_compat" and raw_req_key == "***":
            s = ctx.config_mgr.settings
            cat = (req.category or "").strip().lower()
            tgt = (req.target or "").strip().lower()

            def _tts_pair(asr_u: str, asr_k: str, tts_u: str, tts_k: str) -> tuple[str, str]:
                if (tts_u or "").strip():
                    if (tts_k or "").strip():
                        return tts_u, tts_k
                    if (asr_u or "").strip() and ModelProfileManager._url_origin_key(tts_u) == ModelProfileManager._url_origin_key(asr_u):
                        return tts_u, asr_k
                    return tts_u, ""
                return asr_u, (tts_k or asr_k)

            # Without an address this kind of service is the one of OpenAI, and the stored keys are for there
            shared_asr = s.shared_voice_asr_base_url.strip() or (OPENAI_AUDIO_DEFAULT_BASE_URL if s.shared_voice_provider == "openai_audio" else "")
            backup_asr = s.backup_voice_asr_base_url.strip() or (OPENAI_AUDIO_DEFAULT_BASE_URL if s.backup_voice_provider == "openai_audio" else "")
            pair_map = {
                "shared_voice_asr": (shared_asr, s.shared_voice_asr_api_key),
                "shared_voice_tts": _tts_pair(shared_asr, s.shared_voice_asr_api_key, s.shared_voice_tts_base_url, s.shared_voice_tts_api_key),
                "backup_voice_asr": (backup_asr, s.backup_voice_asr_api_key),
                "backup_voice_tts": _tts_pair(backup_asr, s.backup_voice_asr_api_key, s.backup_voice_tts_base_url, s.backup_voice_tts_api_key),
            }
            if tgt in pair_map:
                stored_u, stored_k = pair_map[tgt]
                req_u = (req.base_url or "").strip() or (stored_u or "").strip()
                if (stored_u or "").strip() and (stored_k or "").strip() and ModelProfileManager._url_origin_key(req_u) == ModelProfileManager._url_origin_key(stored_u):
                    eff_key = stored_k.strip()
            elif cat == "embedding":
                stored_emb_url = (s.memory_embedding_base_url or "").strip()
                req_emb_url = (req.base_url or "").strip() or stored_emb_url
                if stored_emb_url and ModelProfileManager._url_origin_key(req_emb_url) == ModelProfileManager._url_origin_key(stored_emb_url):
                    eff_key = (s.memory_embedding_api_key or "").strip()
        return await discover_provider_models(
            provider=eff_prov,
            settings=ctx.config_mgr.settings,
            base_url=req.base_url,
            api_key=eff_key,
            preset=req.preset,
            category=req.category or "llm",
        )

    @router.post("/api/model-profiles/{mp_id}/models")
    async def list_model_profile_models(mp_id: str, req: ModelDiscoverRequest | None = None) -> dict[str, Any]:
        from urllib.parse import urlparse

        from ..engines.anthropic_engine import ANTHROPIC_DEFAULT_BASE_URL, normalize_anthropic_base_url
        from ..engines.openai_compat_engine import normalize_openai_base_url

        mp = ctx.model_mgr.get(mp_id)
        if mp is None:
            raise HTTPException(status_code=404, detail=tr("找不到此模型，可能已被刪除"))

        def _url_matches_stored(req_url: str, stored_url: str, prov: str) -> bool:
            if not (req_url or "").strip():
                return True
            if not (stored_url or "").strip():
                return False
            if prov == "anthropic":
                n_req = normalize_anthropic_base_url(req_url)
                n_sto = normalize_anthropic_base_url(stored_url or ANTHROPIC_DEFAULT_BASE_URL)
            elif prov == "openai_compat":
                n_req = normalize_openai_base_url(req_url)
                n_sto = normalize_openai_base_url(stored_url)
            else:
                n_req = req_url.strip().rstrip("/")
                n_sto = stored_url.strip().rstrip("/")
            p_req, p_sto = urlparse(n_req), urlparse(n_sto)
            return (
                p_req.scheme.lower() == p_sto.scheme.lower()
                and p_req.netloc.lower() == p_sto.netloc.lower()
                and p_req.path.rstrip("/") == p_sto.path.rstrip("/")
            )

        # The form may show another service than the stored one. The stored address and key are not for that one, and
        # what was typed for it must not go to the stored address.
        if req and req.voice_pipeline.strip() and req.voice_pipeline.strip() != mp.voice_pipeline:
            mp = mp.model_copy(update={"voice_pipeline": req.voice_pipeline.strip(), "voice_base_url": "", "voice_api_key": "", "voice_tts_base_url": "", "voice_tts_api_key": ""})
        if req and req.provider.strip() and req.target.strip().lower() in ("", "llm"):
            moved = req.provider.strip() != mp.llm_provider or (mp.llm_provider == "openai_compat" and req.preset.strip() not in ("", mp.llm_preset))
            if moved:
                mp = mp.model_copy(update={"llm_provider": req.provider.strip(), "llm_preset": req.preset.strip(), "llm_base_url": "", "llm_api_key": ""})

        # An address box that was emptied means the usual address, and not the stored one. A stored key comes along only
        # when that is the same place.
        if req and "base_url" in req.model_fields_set and not req.base_url.strip():
            home, origins = ModelProfileManager._llm_key_home, ModelProfileManager._voice_origins
            before, after = origins(mp.voice_pipeline, mp.voice_base_url, mp.voice_tts_base_url), origins(mp.voice_pipeline, "", "")
            mp = mp.model_copy(update={
                "llm_api_key": mp.llm_api_key if home(mp.llm_provider, mp.llm_base_url) == home(mp.llm_provider, "") else "",
                "voice_api_key": mp.voice_api_key if before[0] == after[0] else "",
                "voice_tts_api_key": mp.voice_tts_api_key if before[1] == after[1] else "",
                "llm_base_url": "", "voice_base_url": "", "voice_tts_base_url": "",
            })

        raw_key = (req.api_key or "").strip() if req else ""
        req_base = (req.base_url or "").strip() if req else ""
        target = (req.target if req and req.target.strip() else "llm").strip().lower()
        if target == "voice_tts":
            eff_prov = "openai_compat"
            stored_tts_base = (mp.voice_tts_base_url or "").strip()
            official = "" if mp.voice_pipeline in ("vllm_omni", "sglang_omni") else "https://api.openai.com/v1"
            stored_asr_base = (mp.voice_base_url or "").strip() or official
            stored_base = stored_tts_base or stored_asr_base
            eff_base = req_base or stored_base
            if raw_key and raw_key != "***":
                eff_key = raw_key
            elif mp.voice_tts_api_key and _url_matches_stored(eff_base, stored_base, "openai_compat"):
                eff_key = mp.voice_tts_api_key
            elif _url_matches_stored(eff_base, stored_asr_base, "openai_compat"):
                eff_key = mp.voice_api_key
            else:
                eff_key = ""
            eff_preset = ""
            eff_cat = (req.category if req and req.category.strip() else "tts")
        elif target == "voice" and (
            mp.voice_pipeline in ("openai_audio", "vllm_omni", "sglang_omni")
            or (req is not None and (req.provider or "").strip().lower() == "openai_compat")
        ):
            eff_prov = "openai_compat"
            default_voice_base = "https://api.openai.com/v1" if mp.voice_pipeline == "openai_audio" else ""
            stored_base = (mp.voice_base_url or "").strip() or default_voice_base
            eff_base = req_base or stored_base
            can_reuse_key = _url_matches_stored(req_base, stored_base, "openai_compat") if stored_base else False
            if raw_key and raw_key != "***":
                eff_key = raw_key
            elif can_reuse_key:
                eff_key = mp.voice_api_key
            else:
                eff_key = ""
            eff_preset = ""
            eff_cat = (req.category if req and req.category.strip() else "asr")
        elif target == "voice":
            eff_prov = "omlx"
            stored_base = mp.voice_base_url or ctx.config_mgr.settings.omlx_base_url
            eff_base = req_base or stored_base
            can_reuse_key = _url_matches_stored(req_base, stored_base, "omlx")
            if raw_key and raw_key != "***":
                eff_key = raw_key
            elif can_reuse_key:
                eff_key = mp.voice_api_key
            else:
                eff_key = ""
            eff_preset = ""
            eff_cat = (req.category if req and req.category.strip() else "asr")
        else:
            eff_prov = (req.provider if req and req.provider.strip() else mp.llm_provider)
            stored_base = mp.llm_base_url
            if eff_prov == "anthropic" and not stored_base:
                stored_base = ANTHROPIC_DEFAULT_BASE_URL
            elif eff_prov == "omlx" and not stored_base:
                stored_base = ctx.config_mgr.settings.omlx_base_url
            eff_base = req_base or stored_base
            # The form may already show another provider than the saved one; the stored key belongs to the saved one
            can_reuse_key = eff_prov == mp.llm_provider and (
                eff_prov == "gemini" or _url_matches_stored(req_base, stored_base, eff_prov)
            )
            if raw_key and raw_key != "***":
                eff_key = raw_key
            elif can_reuse_key:
                eff_key = mp.llm_api_key
            else:
                eff_key = ""
            eff_preset = (req.preset if req and req.preset.strip() else mp.llm_preset)
            eff_cat = (req.category if req and req.category.strip() else "llm")
        if eff_prov == "omlx" and not (req_base or (mp.voice_base_url if target == "voice" else mp.llm_base_url).strip()):
            eff_key = ""  # the shared one, and that has its own key (C-69)
        return await discover_provider_models(
            provider=eff_prov,
            settings=ctx.config_mgr.settings,
            base_url=eff_base,
            api_key=eff_key,
            preset=eff_preset,
            category=eff_cat,
        )

    @router.post("/api/model-profiles/{mp_id}/test")
    async def test_model_profile(mp_id: str) -> dict[str, Any]:
        mp = ctx.model_mgr.get(mp_id)
        if mp is None:
            raise HTTPException(status_code=404, detail=tr("找不到此模型，可能已被刪除"))

        voice_res: dict[str, Any] | None = None
        if mp.voice_pipeline in ("custom_omlx", "vllm_omni", "sglang_omni", "openai_audio"):
            voice_cfg = ctx.voice_service.resolve_service_config(model_profile=mp)
            voice_res = await ctx.voice_service.test_voice_roundtrip(voice_cfg)
            voice_res["pipeline"] = mp.voice_pipeline

        if mp.llm_provider == "omlx" and not (mp.llm_model or ctx.config_mgr.settings.omlx_llm_model).strip():
            llm_res = {"ok": False, "error": missing_model_message(mp.name)}  # like the others: nothing is asked before one is chosen
        elif mp.llm_provider == "omlx":
            llm_res = await ctx.omlx_engine.test_connection(
                base_url=mp.llm_base_url,
                api_key=mp.llm_api_key,
                llm_model=mp.llm_model,
                stt_model=mp.asr_model if mp.voice_pipeline == "custom_omlx" else None,
                tts_base_model=mp.tts_base_model if mp.voice_pipeline == "custom_omlx" else None,
                tts_design_model=mp.tts_design_model if mp.voice_pipeline == "custom_omlx" else None,
            )
        elif mp.llm_provider == "gemini":
            if mp.voice_pipeline == "gemini_live":
                llm_res = await ctx.gemini_engine.test_connection(
                    api_key=mp.llm_api_key,
                    live_model=gemini_model_of(mp, ctx.config_mgr.settings, live=True),
                    voice_name=mp.gemini_voice_name,
                    profile_name=mp.name,
                )
            else:
                llm_res = await ctx.hybrid_engine.test_connection(
                    api_key=mp.llm_api_key,
                    model_name=gemini_model_of(mp, ctx.config_mgr.settings),
                    profile_name=mp.name,
                )
        elif mp.llm_provider == "anthropic":
            llm_res = await ctx.anthropic_engine.test_connection(model_profile=mp)
        elif mp.llm_provider == "muse_bridge":
            llm_res = await ctx.muse_client.test_connection()
        else:
            llm_res = await ctx.openai_compat_engine.test_connection(model_profile=mp)

        out = {**llm_res, "provider": mp.llm_provider, "voice_pipeline": mp.voice_pipeline}
        if voice_res is not None:
            out["voice_test"] = voice_res
        return out

    return router

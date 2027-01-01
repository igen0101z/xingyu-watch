from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..context import AppContext, CharacterNotForgottenError, has_affection
from ..lang import tr
from ..languages import spoken_language
from ..profiles import CharacterProfileCreate, CharacterProfileUpdate, templates
from ..rig_manager import NO_RIG
from ..storage import StoreUnavailableError, all_or_nothing
from ..voice_profiles import VoiceProfileUpdate


class AffectionUpdateRequest(BaseModel):
    score: int | None = None
    reset: bool = False


def build_profiles_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    def checked_avatar(avatar_id: str) -> str:
        aid = ctx.resolve_avatar_id(avatar_id)
        if aid.lower() == NO_RIG:
            return NO_RIG
        if not ctx.rig_mgr.has_rig(aid):
            raise HTTPException(status_code=400, detail=tr("找不到此立繪，可能已被刪除"))
        return aid

    @router.get("/api/profiles")
    async def list_profiles() -> dict[str, Any]:
        return ctx.list_profiles_public()

    @router.get("/api/templates")
    async def list_templates() -> dict[str, Any]:
        """Who a new character can be made from."""
        return {"ok": True, "templates": templates()}

    @router.post("/api/profiles")
    async def create_profile(req: CharacterProfileCreate) -> dict[str, Any]:
        # If caller picked an existing reusable ModelProfile, derive engine automatically from it
        if req.model_profile_id:
            mp = ctx.model_mgr.get(req.model_profile_id)
            if mp is None:
                raise HTTPException(status_code=400, detail=tr("找不到模型設定檔：{model_profile_id}", model_profile_id=req.model_profile_id))
            derived_eng = mp.resolved_engine_mode()
            req = req.model_copy(
                update={
                    "engine": derived_eng,
                    "enabled_engines": ["hybrid", "gemini_live"] if mp.llm_provider == "gemini" else [derived_eng],
                    "openai_preset": mp.llm_preset if mp.llm_provider == "openai_compat" else "custom",
                }
            )
        if req.voice_profile_id is not None and req.voice_profile_id.strip():
            if ctx.voice_mgr.get(req.voice_profile_id.strip()) is None:
                raise HTTPException(status_code=400, detail=tr("找不到聲線設定檔：{voice_profile_id}", voice_profile_id=req.voice_profile_id))
        if req.avatar_id is not None:
            req = req.model_copy(update={"avatar_id": checked_avatar(req.avatar_id)})
        if req.language_mode is None:
            req = req.model_copy(update={"language_mode": spoken_language(ctx.config_mgr.settings.ui_language)})
        nobody_yet = not ctx.profile_mgr.active_id
        try:
            with all_or_nothing(ctx.profile_mgr, ctx.voice_mgr, ctx.model_mgr):  # or she would be there without a voice, and once more after the next try
                created = ctx.profile_mgr.create(req, leftovers=ctx.has_leftovers)
                # Ensure newly created legacy-API character also links cleanly to a ModelProfile and VoiceProfile
                if not created.model_profile_id:
                    ctx.model_mgr._load_and_migrate(ctx.config_mgr.settings, ctx.profile_mgr)
                    created = ctx.profile_mgr.get(created.id) or created
                if not created.voice_profile_id:
                    ctx.voice_mgr.ensure_character_voice(created, ctx.profile_mgr)
                    created = ctx.profile_mgr.get(created.id) or created
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        pub_list = ctx.list_profiles_public()
        if nobody_yet:
            await ctx.broadcast_profile_change()
        else:
            await ctx.hub.broadcast_monitors({"type": "profiles_updated", **pub_list})
            await ctx.hub.broadcast_watches({"type": "profiles_updated", "profiles": ctx.profile_mgr.list_watch_compact(ctx.model_mgr)})
        return {"ok": True, "profile": ctx.enrich_profile_dict(created), **pub_list}

    @router.post("/api/profiles/{profile_id}")
    async def update_profile(profile_id: str, patch: CharacterProfileUpdate) -> dict[str, Any]:
        profile_id = ctx.resolve_profile_id(profile_id) or profile_id
        if patch.model_profile_id is not None and patch.model_profile_id.strip():
            mp = ctx.model_mgr.get(patch.model_profile_id.strip())
            if mp is None:
                raise HTTPException(status_code=400, detail=tr("找不到模型設定檔：{model_profile_id}", model_profile_id=patch.model_profile_id))
            derived_eng = mp.resolved_engine_mode()
            patch = patch.model_copy(
                update={
                    "model_profile_id": mp.id,
                    "engine": derived_eng,
                    "enabled_engines": ["hybrid", "gemini_live"] if mp.llm_provider == "gemini" else [derived_eng],
                }
            )
        if patch.voice_profile_id is not None and patch.voice_profile_id.strip():
            if ctx.voice_mgr.get(patch.voice_profile_id.strip()) is None:
                raise HTTPException(status_code=400, detail=tr("找不到聲線設定檔：{voice_profile_id}", voice_profile_id=patch.voice_profile_id))
            patch = patch.model_copy(update={"voice_profile_id": patch.voice_profile_id.strip()})
        now = ctx.profile_mgr.get(profile_id)
        if patch.avatar_id is not None and now is not None and patch.avatar_id != now.avatar_id:
            patch = patch.model_copy(update={"avatar_id": checked_avatar(patch.avatar_id)})
        try:
            with all_or_nothing(ctx.profile_mgr, ctx.voice_mgr):
                updated = ctx.profile_mgr.update(profile_id, patch)
                # Backwards compatibility: if a legacy caller updates voice fields directly on /api/profiles/{id}
                # without switching voice_profile_id, keep the bound VoiceProfile in sync.
                if patch.voice_profile_id is None and updated.voice_profile_id:
                    vp_updates: dict[str, Any] = {}
                    for field in ("tts_mode", "tts_instruct", "tts_instruct_ja", "ref_text", "ref_text_ja"):
                        val = getattr(patch, field, None)
                        if val is not None:
                            vp_updates[field] = val
                    if vp_updates and ctx.voice_mgr.get(updated.voice_profile_id) is not None:
                        ctx.voice_mgr.update(updated.voice_profile_id, VoiceProfileUpdate(**vp_updates))
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if profile_id == ctx.profile_mgr.active_id:
            await ctx.broadcast_profile_change()
        else:
            await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
            await ctx.hub.broadcast_watches({"type": "profiles_updated", "profiles": ctx.profile_mgr.list_watch_compact(ctx.model_mgr)})
        return ctx.enrich_profile_dict(updated)

    @router.get("/api/profiles/{profile_id}/belongings")
    async def get_profile_belongings(profile_id: str) -> dict[str, Any]:
        if ctx.profile_mgr.get(profile_id) is None:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        try:
            return ctx.belongings(profile_id)
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

    @router.delete("/api/profiles/{profile_id}")
    async def delete_profile(profile_id: str) -> dict[str, Any]:
        ended = False
        try:
            ctx.profile_mgr.check_removable(profile_id)
            async with ctx.turn_lock:
                was_active = profile_id == ctx.profile_mgr.active_id
                ended = await ctx.stop_turns(profile_id=profile_id, for_good=True)  # what she still says would be written down again
                tools = ctx.forget_character(profile_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except CharacterNotForgottenError as exc:
            if ended:
                await ctx.broadcast_idle()
            raise HTTPException(status_code=500, detail=str(exc))
        if tools:
            await ctx.hub.broadcast_monitors({"type": "mcp_updated", "servers": ctx.mcp_mgr.list_public(), "stats": ctx.mcp_mgr.global_stats()})
        if was_active:
            await ctx.broadcast_profile_change()
            if ended:
                await ctx.broadcast_idle()
        else:
            await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
            await ctx.hub.broadcast_watches({"type": "profiles_updated", "profiles": ctx.profile_mgr.list_watch_compact(ctx.model_mgr)})
        await ctx.hub.broadcast_monitors({"type": "memory_updated", "stats": ctx.memory_stats()})
        return {"ok": True, "deleted_id": profile_id, **ctx.list_profiles_public()}

    @router.post("/api/profiles/{profile_id}/test-llm")
    async def test_profile_llm(profile_id: str) -> dict[str, Any]:
        prof = ctx.profile_mgr.get(profile_id)
        if prof is None:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        if prof.engine == "anthropic":
            return await ctx.anthropic_engine.test_connection(model_profile=ctx.model_mgr.resolve_for_character(prof))
        if prof.engine == "muse_bridge":
            return await ctx.muse_client.test_connection()
        return await ctx.openai_compat_engine.test_connection(prof)

    @router.post("/api/profiles/{profile_id}/reset-prompt")
    async def reset_profile_prompt(profile_id: str) -> dict[str, Any]:
        async with ctx.turn_lock:
            if ctx.profile_mgr.get(profile_id) is None:
                raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
            ended = await ctx.stop_turns(profile_id=profile_id, for_good=True)
            try:
                with all_or_nothing(ctx.profile_mgr):  # who she is and what she has said belong together
                    updated = ctx.profile_mgr.reset_prompt_to_default(profile_id)
                    await ctx.empty_conversation(profile_id)
                # Only now: whoever asked may not wait for the pages to be told, and then both have happened all the same
                ctx.hybrid_engine.reset_conversation(profile_id)
                await ctx.tell_cleared(profile_id)
            except StoreUnavailableError as exc:
                raise HTTPException(status_code=503, detail=str(exc))
            finally:
                if ended:
                    await ctx.broadcast_idle()
        if profile_id == ctx.profile_mgr.active_id:
            await ctx.broadcast_profile_change()
        else:
            await ctx.hub.broadcast_monitors({"type": "profiles_updated", **ctx.list_profiles_public()})
        return {"ok": True, "profile": ctx.enrich_profile_dict(updated)}

    @router.post("/api/profiles/{profile_id}/activate")
    async def activate_profile(profile_id: str) -> dict[str, Any]:
        profile_id = ctx.resolve_profile_id(profile_id) or profile_id
        if ctx.profile_mgr.get(profile_id) is None:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        async with ctx.turn_lock:
            if ctx.profile_mgr.get(profile_id) is None:  # deleted while this was waiting
                raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
            ended = profile_id != ctx.profile_mgr.active_id and await ctx.stop_turns(for_good=True)
            try:
                ctx.profile_mgr.activate(profile_id)
            except OSError:
                if ended:
                    await ctx.broadcast_idle()
                raise
        pub = await ctx.broadcast_profile_change()
        if ended:
            await ctx.broadcast_idle()
        return {"ok": True, "profile": pub, "history": ctx.hub.history_for_pages(profile_id)}

    # ---------------- Character Affection / Bond ----------------

    @router.get("/api/affection")
    async def get_all_affection() -> dict[str, Any]:
        pids = list(ctx.profile_mgr._profiles.keys())
        return {"ok": True, "items": ctx.affection_store.get_all(pids)}

    @router.post("/api/affection/{profile_id}")
    async def update_affection(profile_id: str, req: AffectionUpdateRequest) -> dict[str, Any]:
        profile_id = ctx.resolve_profile_id(profile_id) or profile_id
        if ctx.profile_mgr.get(profile_id) is None:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        if not has_affection(ctx.profile_mgr.get(profile_id)):
            raise HTTPException(status_code=409, detail=tr("使用 Meta Muse 的角色不計算好感度，變更對話模型後才能調整。"))
        try:
            if req.reset:
                ev = ctx.affection_store.reset(profile_id)
            elif req.score is not None:
                ev = ctx.affection_store.set_score(profile_id, req.score)
            else:
                ev = {"state": ctx.affection_store.get_state(profile_id), "delta": 0, "leveled_up": False, "reason": "noop"}
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        await ctx.emit_affection_event(profile_id, ev, force_broadcast=True)
        return {"ok": True, **ev}

    return router

"""Can she be talked to right now? What the home page of the console shows (C-24).

Nobody is made to answer for this. A service is only asked which models it has, and that costs nothing."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .config import omlx_key_for
from .lang import tr
from .model_profiles import OPENAI_COMPAT_PRESETS, ModelProfile, discover_provider_models, gemini_model_of, is_local_endpoint
from .storage import key_in_use
from .voice_service import format_service_error

if TYPE_CHECKING:
    from .context import AppContext
    from .profiles import CharacterProfile

ASK_SEC = 6.0


def first_time(ctx: AppContext) -> bool:
    """Nobody has ever been talked to here. Clearing the conversations does not bring this back."""
    return not ctx.billing_svc.usage_store.ever_used() and not ctx.hub.last_messages([p.id for p in ctx.profile_mgr.all()])


async def model_state(ctx: AppContext, mp: ModelProfile) -> dict[str, str]:
    """`ok`, `away` (set up, but it cannot answer now) or `unset`, and why."""
    if mp.llm_provider == "muse_bridge":
        muse = ctx.muse_client.status_dict()
        if not muse["paired"]:
            return {"state": "unset", "error": ""}
        return {"state": "ok", "error": ""} if muse["connected"] else {"state": "away", "error": muse["last_error"] or ""}

    settings, provider = ctx.config_mgr.settings, mp.llm_provider
    model, key, url = mp.llm_model.strip(), mp.llm_api_key.strip(), mp.llm_base_url.strip()
    if provider == "omlx":
        model = model or settings.omlx_llm_model.strip()
        key = key or omlx_key_for(settings, url)
    elif provider == "gemini":  # speaking itself, it uses another model than for text
        model = gemini_model_of(mp, settings, live=mp.resolved_engine_mode() == "gemini_live")
        key = key or settings.gemini_api_key.strip()
    if not model:
        return {"state": "unset", "error": tr("尚未選擇模型")}
    key_in_use.set(key)
    try:
        found = await asyncio.wait_for(
            discover_provider_models(provider=provider, settings=settings, base_url=url, api_key=key, preset=mp.llm_preset, timeout=ASK_SEC - 1, raise_errors=True),
            ASK_SEC,
        )
    except TimeoutError:
        return {"state": "away", "error": tr("對話模型沒有回應")}
    except Exception as exc:
        return {"state": "away", "error": format_service_error(exc, kind="llm")}
    if not found["ok"] and not found.get("no_list"):
        return {"state": "away" if key else "unset", "error": found["error"]}
    # A computer at home has only the models that were put on it. The lists of cloud services leave some names out.
    names = {m["id"] for m in found["models"]}
    at_home = provider == "omlx" or is_local_endpoint(url or str(OPENAI_COMPAT_PRESETS.get(mp.llm_preset, {}).get("base_url") or ""))
    if names and at_home and not names & {model, f"{model}:latest"}:
        return {"state": "away", "error": tr("主機上找不到模型「{model}」", model=model)}
    return {"state": "ok", "error": ""}


async def voice_state(ctx: AppContext, mp: ModelProfile, profile: CharacterProfile) -> dict[str, str]:
    """`main`, `backup`, `offline` or `none`, the worse of listening and speaking; `live` when the model does both itself."""
    if mp.resolved_engine_mode() == "gemini_live":
        return {"state": "live", "error": ""}
    asr, tts, error = await ctx.voice_service.ask_now(profile)
    return {"state": next(s for s in ("offline", "backup", "main", "none") if s in (asr, tts)), "error": error}


async def look(ctx: AppContext) -> dict[str, Any]:
    profile = ctx.profile_mgr.active_profile
    if not profile.id:
        return {"ok": True, "profile_id": "", "model_profile_id": "", "model": {"state": "unset", "error": ""}, "voice": {"state": "none", "error": ""}, "first_time": first_time(ctx)}
    mp = ctx.model_mgr.resolve_for_character(profile)
    model, voice = await asyncio.gather(model_state(ctx, mp), voice_state(ctx, mp, profile))
    return {"ok": True, "profile_id": profile.id, "model_profile_id": mp.id, "model": model, "voice": voice, "first_time": first_time(ctx)}

from __future__ import annotations

import asyncio
import logging
import socket
from dataclasses import replace
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .. import __version__
from ..auth import (
    AUTH_COOKIE_NAME,
    keep_signed_in,
    normalize_watch_ws_url,
    watch_would_use,
)
from ..config import RuntimeConfigUpdate
from ..context import NO_CHARACTER, ApiTurn, AppContext, Exchange
from ..engines import EngineCallbacks
from ..engines.reply_pipeline import NO_ANSWER
from .. import clock
from ..host import in_container
from ..lang import tr
from ..profiles import CharacterProfileUpdate
from ..readiness import look
from ..storage import StoreUnavailableError, what_failed
from ..updates import UpdatesUnknownError
from ..voice_service import format_service_error
from ..web_search import SEARXNG_IN_DOCKER, normalize_searxng_url, test_searxng_connection, try_search

logger = logging.getLogger("watchbot.gateway")


def get_lan_ips() -> list[str]:
    if in_container():
        return []
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        primary = s.getsockname()[0]
        s.close()
        if primary and not primary.startswith("127."):
            ips.append(primary)
    except Exception:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


class PushRemoteWatchRequest(BaseModel):
    remote_url: str = ""


class TestSearxngRequest(BaseModel):
    base_url: str = ""
    query: str = "taipei weather"


class FirstVisit(BaseModel):
    ui_language: Literal["zh-TW", "zh-CN", "en"]
    timezone: str = Field(max_length=64)


class PetRequest(BaseModel):
    x: float = 0.5
    y: float = 0.35
    with_reply: bool = False


class TextTurnRequest(BaseModel):
    text: str
    source: str = "web"


def build_system_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    def checked_public_url(raw: str) -> str:
        """One that was saved before the watch's rule was checked here stays until it is changed: it must not hold up the rest."""
        url = normalize_watch_ws_url(raw)
        if url and not watch_would_use(url) and url != normalize_watch_ws_url(ctx.config_mgr.settings.watchbot_public_url):
            url = ""
        if raw and not url:
            raise HTTPException(status_code=400, detail=tr("外網網址格式錯誤，須以 https 或 wss 開頭"))
        return url

    @router.post("/api/remote/push-watch")
    async def push_remote_to_watch(req: PushRemoteWatchRequest) -> dict[str, Any]:
        raw_url = (req.remote_url or ctx.config_mgr.settings.watchbot_public_url or "").strip()
        ws_url = checked_public_url(raw_url)
        if raw_url:
            ctx.config_mgr.update(RuntimeConfigUpdate(watchbot_public_url=ws_url))
        token = ctx.expected_token()
        watches = list(ctx.hub._watches)
        sent_shared_token = False
        for ws in watches:
            if ctx.hub.is_paired_watch_ws(ws):
                # Paired watches keep their own per-device token (C-17); only sync remote_url.
                payload: dict[str, Any] = {"type": "sync_remote_config", "remote_url": ws_url}
            else:
                payload = {"type": "sync_remote_config", "remote_url": ws_url, "access_token": token}
                if token:
                    sent_shared_token = True
            try:
                await ws.send_json(payload)
            except Exception:
                ctx.hub.unregister_watch(ws)
        pub = ctx.config_mgr.public_dict()
        await ctx.hub.broadcast_monitors({"type": "config_updated", "config": pub})
        return {
            "ok": True,
            "watch_count": ctx.hub.watch_count,
            "remote_url": ws_url,
            "token_synced": sent_shared_token if watches else bool(token),
        }

    @router.get("/api/health")
    async def health(request: Request) -> dict[str, Any]:
        expected, auth = ctx.expected_token(), ctx.authorize(request)
        if not auth.allowed:
            return {
                "ok": True,
                "version": __version__,
                "auth_required": True,
                "authenticated": False,
            }
        ips = get_lan_ips()
        server = request.scope.get("server")  # the port that is really open; the one in the settings can be an old one (C-67)
        port = server[1] if server and server[1] else ctx.config_mgr.settings.watchbot_port
        prof = ctx.profile_mgr.active_profile
        public_ws = normalize_watch_ws_url(ctx.config_mgr.settings.watchbot_public_url)
        watch_urls = [f"ws://{ip}:{port}/ws/watch" for ip in ips]
        if public_ws and public_ws not in watch_urls:
            watch_urls.append(public_ws)
        return {
            "ok": True,
            "version": __version__,
            "auth_required": bool(expected),
            "authenticated": True,
            "active_profile": prof.id,
            "active_name": prof.name,
            "engine": prof.engine,
            "watch_connected": ctx.hub.watch_count > 0,
            "watch_count": ctx.hub.watch_count,
            "monitor_count": ctx.hub.monitor_count,
            "in_container": in_container(),
            "lan_ips": ips,
            "public_ws_url": public_ws,
            "watch_ws_urls": watch_urls,
            "web_urls": [f"http://{ip}:{port}" for ip in ips],
        }

    @router.get("/api/ready")
    async def ready() -> dict[str, Any]:
        """Whether the present character can be talked to, for the home page. Costs nothing, see `readiness`."""
        return await look(ctx)

    @router.post("/api/updates/check")
    async def check_for_updates() -> dict[str, Any]:
        """Now, and not only once a day (C-79). It also works while the daily one is turned off."""
        try:
            await ctx.updates.check()
        except UpdatesUnknownError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return ctx.updates.public()

    @router.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return ctx.config_mgr.public_dict()

    @router.post("/api/config")
    async def update_config(patch: RuntimeConfigUpdate, request: Request, response: Response) -> dict[str, Any]:
        if patch.watchbot_public_url is not None:
            patch.watchbot_public_url = checked_public_url(patch.watchbot_public_url.strip())
        if patch.timezone and not clock.known(patch.timezone):
            raise HTTPException(status_code=400, detail=tr("不支援的時區：{name}", name=patch.timezone))
        new_key = (patch.watchbot_access_token or "").strip()
        if new_key and new_key != "***" and new_key != ctx.expected_token() and len(new_key) < 16:
            raise HTTPException(status_code=400, detail=tr("存取金鑰至少需要 16 個字元"))
        if patch.watchbot_access_token is not None and not new_key and in_container():
            # Without a key only this computer gets in, and in Docker nobody is on this computer: its browser comes from outside (C-61)
            raise HTTPException(status_code=400, detail=tr("在 Docker 中無法清除存取金鑰，請改為產生新的金鑰"))
        if patch.searxng_base_url is not None:
            raw_sx = patch.searxng_base_url.strip()
            patch.searxng_base_url = normalize_searxng_url(raw_sx) if raw_sx else ""
        key_before = ctx.expected_token()
        ctx.config_mgr.update(patch)
        if patch.model_fields_set & {"omlx_base_url", "omlx_api_key", "omlx_llm_model", "search_service", "tavily_api_key", "searxng_base_url"}:
            ctx.offer_tools_again()
        await ctx.voice_service.on_config_changed()
        if (key_now := ctx.expected_token()) != key_before:
            if key_now:
                keep_signed_in(request, response, ctx.config_mgr.settings)
            else:
                response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
            asyncio.create_task(ctx.hub.let_pages_sign_in_again())  # without a key only this computer comes back
        if patch.watchbot_engine is not None and ctx.profile_mgr.active_id:
            ctx.profile_mgr.update(ctx.profile_mgr.active_id, CharacterProfileUpdate(engine=patch.watchbot_engine))
        pub = ctx.config_mgr.public_dict()
        await ctx.hub.broadcast_monitors({"type": "config_updated", "config": pub})
        await ctx.broadcast_profile_change()
        return pub

    @router.post("/api/config/first-visit")
    async def first_visit(browser: FirstVisit, request: Request, response: Response) -> dict[str, Any]:
        """Takes the language and the time zone of the browser where there are none yet. Of two at once, the first one counts."""
        now = ctx.config_mgr.settings
        found = {"ui_language": browser.ui_language, "timezone": browser.timezone if clock.known(browser.timezone) else ""}  # some say "Etc/Unknown"
        missing = {k: v for k, v in found.items() if v and not getattr(now, k)}
        return await update_config(RuntimeConfigUpdate(**missing), request, response) if missing else ctx.config_mgr.public_dict()

    @router.get("/api/watch/telemetry")
    async def get_watch_telemetry() -> dict[str, Any]:
        return {
            "ok": True,
            "watch_connected": ctx.hub.watch_count > 0,
            "telemetry": ctx.telemetry_tracker.public_dict(),
        }

    @router.get("/api/storage/warnings")
    async def get_storage_warnings() -> dict[str, Any]:
        return {"ok": True, "warnings": ctx.collect_storage_warnings()}

    # ---------------- History & Context Summary ----------------

    def somebody(profile_id: str | None) -> str:
        """Whose conversation is meant. Nothing is written for nobody, or for one who was deleted on another page."""
        pid = profile_id or ctx.profile_mgr.active_id
        if not pid:
            raise HTTPException(status_code=409, detail=tr(NO_CHARACTER))
        if ctx.profile_mgr.get(pid) is None:
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        return pid

    @router.get("/api/history")
    async def get_history(profile_id: str | None = None) -> dict[str, Any]:
        pid = profile_id or ctx.profile_mgr.active_id
        return {"profile_id": pid, "messages": ctx.hub.history_for_pages(pid)}

    @router.post("/api/history/clear")
    async def clear_history(profile_id: str | None = None) -> dict[str, Any]:
        pid = somebody(profile_id)
        async with ctx.turn_lock:
            ended = await ctx.stop_turns(profile_id=pid, for_good=True)
            try:
                await ctx.clear_conversation(pid)
            except StoreUnavailableError as exc:
                raise HTTPException(status_code=503, detail=str(exc))
            finally:
                if ended:
                    await ctx.broadcast_idle()
        ctx.hybrid_engine.reset_conversation(pid)
        return {"ok": True, "profile_id": pid}

    @router.get("/api/context/summary")
    async def get_context_summary(profile_id: str | None = None) -> dict[str, Any]:
        pid = profile_id or ctx.profile_mgr.active_id
        prof = ctx.profile_mgr.get(pid)
        keep_turns = ctx.context_turns_for(prof)
        overflow, _ = ctx.hub.get_overflow_for_summary(pid, keep_turns=keep_turns)
        return {
            "ok": True,
            "profile_id": pid,
            "enabled": ctx.config_mgr.settings.context_summary_enabled,
            "keep_turns": keep_turns,
            "pending_overflow": len(overflow),
            "summary_state": ctx.hub.get_session_summary(pid),
        }

    @router.post("/api/context/summarize")
    async def trigger_context_summary(profile_id: str | None = None) -> dict[str, Any]:
        pid = somebody(profile_id)
        prof = ctx.profile_mgr.get(pid)
        keep_turns = ctx.context_turns_for(prof)
        return await ctx.context_summarizer.summarize_overflow(pid, keep_turns=keep_turns, force=True)

    # ---------------- Connection Tests & Quick Actions ----------------

    @router.post("/api/test-omlx")
    @router.post("/api/test-voice-service")
    async def test_omlx(
        req: RuntimeConfigUpdate | None = None,
        target: Literal["primary", "backup"] = "primary",
    ) -> dict[str, Any]:
        """Speak one sentence and transcribe it back. With a body, try those settings without saving them.

        Pass `?target=backup` to test the backup voice service directly; primary and backup never fail over here.
        """
        settings = ctx.config_mgr.preview(req) if req is not None else None
        if target == "backup":
            cfg = ctx.voice_service.resolve_backup_config(settings)
            return await ctx.voice_service.test_voice_roundtrip(cfg, for_backup=True)
        return await ctx.voice_service.test_voice_roundtrip(ctx.voice_service.resolve_shared_config(settings))

    @router.post("/api/test-gemini")
    async def test_gemini() -> dict[str, Any]:
        return await ctx.gemini_engine.test_connection()

    @router.post("/api/test-searxng")
    async def test_searxng(req: TestSearxngRequest | None = None) -> dict[str, Any]:
        target_url = (req.base_url if req and req.base_url.strip() else ctx.config_mgr.settings.searxng_base_url)
        q = (req.query if req and req.query.strip() else "taipei weather")
        return await test_searxng_connection(target_url, query=q)

    @router.post("/api/test-search")
    async def test_search(req: RuntimeConfigUpdate | None = None) -> dict[str, Any]:
        """One search with what is on the page, without saving it. Without a key, the stored one is used."""
        req = req or RuntimeConfigUpdate()
        req.tavily_api_key = (req.tavily_api_key or "").strip() or None
        return await try_search(ctx.config_mgr.preview(req))

    @router.post("/api/find-searxng")
    async def find_searxng() -> dict[str, Any]:
        """Whether the one of our docker-compose.yml is there. The page enters the address, and the user saves it."""
        return {**await test_searxng_connection(SEARXNG_IN_DOCKER), "url": SEARXNG_IN_DOCKER}

    @router.post("/api/pet")
    async def trigger_pet(req: PetRequest) -> dict[str, Any]:
        pid = ctx.profile_mgr.active_id
        if not pid:
            raise HTTPException(status_code=409, detail=tr(NO_CHARACTER))
        await ctx.hub.set_emotion("shy")
        await ctx.hub.broadcast_watches({"type": "pet", "x": req.x, "y": req.y})
        await ctx.hub.broadcast_watches({"type": "emotion", "emotion": "shy"})
        await ctx.hub.broadcast_monitors({"type": "pet_event", "source": "web", "profile_id": pid})
        aff_ev: dict[str, Any] | None = None
        if ctx.uses_affection(ctx.profile_mgr.active_profile):
            aff_ev = ctx.affection_store.record_pet(pid)
            await ctx.emit_affection_event(pid, aff_ev)
        return {"ok": True, "emotion": "shy", "affection": aff_ev["state"] if aff_ev else None}

    @router.post("/api/send-text")
    async def send_text(req: TextTurnRequest) -> dict[str, Any]:
        text = req.text.strip()
        if not text:
            return {"ok": False, "error": tr("請輸入文字")}
        first_watch = next(iter(ctx.hub._watches), None)
        callbacks = ctx.make_callbacks(first_watch, broadcast_audio_to_monitors=True)
        async with ctx.turn_lock:
            prof = ctx.profile_mgr.active_profile
            if not prof.id:
                return {"ok": False, "error": tr(NO_CHARACTER)}
            await ctx.stop_turns()
            await ctx.stop_voices()
            exchange = Exchange(ctx, prof, ctx.active_engine().name, req.source, text)
            turn = ApiTurn(exchange, first_watch, callbacks, answer(exchange, callbacks))
            ctx.sessions.add(turn)
        try:
            await asyncio.wait({turn.task})
        finally:
            ctx.sessions.discard(turn)
        if not turn.task.cancelled():
            return turn.task.result()
        if exchange.shown is None:
            return {"ok": False, "error": tr("回答已中斷")}
        return said(exchange)  # only not spoken to the end

    def said(exchange: Exchange) -> dict[str, Any]:
        reply, emotion = exchange.shown
        return {"ok": True, "reply": reply, "emotion": emotion, "engine": exchange.engine, "profile_id": exchange.prof.id}

    async def answer(exchange: Exchange, callbacks: EngineCallbacks) -> dict[str, Any]:
        engine, prof, text = ctx.active_engine(), exchange.prof, exchange.question
        await exchange.keep()
        eff_prompt, tel_badge = await ctx.build_prompt_with_telemetry(prof, user_text=text)
        if tel_badge:
            badge_msg = {"type": "telemetry_badge", "text": tel_badge, "profile_id": prof.id}
            await ctx.hub.broadcast_watches(badge_msg)
            await ctx.hub.broadcast_monitors(badge_msg)
        ctx_turns = ctx.context_turns_for(prof)
        history = ctx.hub.get_openai_messages(eff_prompt, max_turns=ctx_turns, profile_id=prof.id)
        llm_text = (
            ctx.hub.annotate_turn_input(
                text,
                profile_id=prof.id,
                exclude_latest=True,
                gap_threshold_hours=ctx.config_mgr.settings.conversation_gap_notice_hours,
            )
            if engine.name in ("omlx", "openai_compat", "anthropic", "hybrid")
            else text
        )
        told: list[str] = []

        async def on_error(why: str) -> None:
            told.append(why)
            await callbacks.on_error(why)

        try:
            exchange.answered(*await engine.handle_text_turn(llm_text, history[:-1], exchange.noting(replace(callbacks, on_error=on_error))))
            await exchange.keep()
            return said(exchange) if exchange.shown is not None else {"ok": False, "error": told[-1] if told else tr(NO_ANSWER)}
        except Exception as exc:
            logger.error("Text turn failed (%s): %s", engine.name, what_failed(exc))
            await exchange.keep()
            err_msg = format_service_error(exc, kind="llm")
            await callbacks.on_error(err_msg)
            await callbacks.on_status("idle")
            return {"ok": False, "error": err_msg}

    return router

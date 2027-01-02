from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Coroutine
from dataclasses import replace
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from .affection_store import PET_VOICE_COOLDOWN_SEC, pet_prompt_for_level, shake_prompt_for_level
from .auth import AuthResult
from .config import RuntimeConfigUpdate
from .context import NO_CHARACTER, AppContext, Exchange, send_in_time
from .engines.gemini_live_engine import GeminiLiveSession
from .host import in_container
from .lang import tr
from .languages import SPOKEN
from .profiles import CharacterProfileUpdate
from .protocol import boost_pcm16, compute_pcm16_rms
from .readiness import first_time
from .storage import CANNOT_SAVE, NotSavedError, StoreUnavailableError, what_failed
from .usage_billing import estimate_tokens_for_text
from .voice_profiles import preset_voices
from .voice_service import (
    VoiceServiceNotConfiguredError,
    format_service_error,
    list_voice_providers_public,
)

logger = logging.getLogger("watchbot.gateway")

NO_TICKET = 4403  # close code: signed in, but without a ticket. With 4401 a page from before C-49 would connect again at once, for ever
MAX_RECORDING_SEC = 300  # after that she answers what was said so far. It takes 2 MB a minute.


class VoiceWebSocketSession:
    """Per-connection WebSocket voice/chat session.

    Holds connection-local state (`recording`, `audio_buffer`, `active_task`, `live_session`, etc.)
    strictly on each instance so concurrent watch/monitor connections never share turn state.

    She answers one thing at a time, though: what is said on one connection ends the answer that is still being made
    for another one (`AppContext.stop_turns`).
    """

    def __init__(self, ctx: AppContext, ws: WebSocket, *, is_watch: bool) -> None:
        self.ctx = ctx
        self.ws = ws
        self.is_watch = is_watch
        self.source = "watch" if is_watch else "web"
        self.callbacks = ctx.make_callbacks(ws, broadcast_audio_to_monitors=not is_watch, is_watch=is_watch)
        self.audio_buffer = bytearray()
        self.recording = False
        self.live_audio_bytes = 0
        self.live_audio_peak_rms = 0.0
        self.active_task: asyncio.Task | None = None
        self.turn_profile_id = ""  # whom the running turn belongs to
        self.exchange: Exchange | None = None  # of the running turn
        self.live_session: GeminiLiveSession | None = None
        self.connecting = asyncio.Lock()
        self.watch_id: str | None = None
        self.watch_device_id: str = ""

    async def _stop_active_turn(self) -> bool:
        """Stop the running turn and wait until it is over; returns whether one was running.

        A turn clears its own audio when it is stopped. Waiting for that keeps a late `clear_audio`
        from cutting off the reply that comes next. The status that follows is up to the caller.
        What the user said stays in the conversation, also when the turn had not come that far, and so does an answer
        that was shown and only not spoken to the end.
        """
        task, self.active_task = self.active_task, None
        if task is None or task.done():
            return False
        task.cancel()
        await asyncio.wait({task}, timeout=1.0)
        if self.exchange is not None:
            await self.exchange.keep()
        return True

    def turn_running(self) -> bool:
        return self.active_task is not None and not self.active_task.done()

    def busy_with(self, profile_id: str) -> bool:
        live = self.live_session
        if self.ctx.is_playing(self.ws) and self.ctx.profile_mgr.active_id == profile_id:  # a console plays what was asked at another one as well
            return True
        going_on = self.turn_running() or self.recording
        return (going_on and self.turn_profile_id == profile_id) or (live is not None and live._bound_profile_id == profile_id)

    def _drop_recording(self) -> bool:
        """What was recorded so far is not used, and the rest is not listened to; returns whether there was a recording."""
        was, self.recording = self.recording, False
        self.audio_buffer.clear()
        return was

    async def _silence_here(self) -> None:
        """For what is said at the watch. `on_clear_audio` tells all the consoles, and they can still be saying something else."""
        if not self.is_watch:  # what one console says is heard at all of them
            await self.callbacks.on_clear_audio()
            return
        self.ctx.playback_until.pop(self.ws, None)
        # At the consoles her mouth can be moving for the watch. They do not wait for a slow one: it would reach them during the next answer.
        await asyncio.gather(send_in_time(self.ws, {"type": "clear_audio"}, self.ctx.hub), self.ctx.hub.broadcast_monitors({"type": "audio_end", "remaining": 0}))

    async def _not_heard(self, why: str) -> None:
        """There is nothing to answer. Only who spoke is told: it is no news to the others."""
        await send_in_time(self.ws, {"type": "error", "message": why}, self.ctx.hub)

    async def _rest(self, *, clear_audio: bool = False) -> None:
        """Nothing goes on here any more. While somebody else is answered or heard, the others do not hear of it."""
        if self.turn_running():
            return
        if not self.ctx.occupied(besides=self):
            if clear_audio:
                elsewhere = any(self.ctx.is_playing(ws) for ws in self.ctx.playback_until if ws is not self.ws)  # that was not stopped here
                await (self._silence_here() if elsewhere else self.callbacks.on_clear_audio())
            await self.callbacks.on_status("idle")
        elif self.is_watch:
            prof = self.ctx.profile_mgr.active_profile
            self.ctx.playback_until.pop(self.ws, None)
            for event in ([{"type": "clear_audio"}] if clear_audio else []) + [{"type": "status", "state": "idle", "engine": prof.engine, "profile_id": prof.id}]:
                await send_in_time(self.ws, event)

    async def _begin_turn(self, turn: Coroutine[Any, Any, None], *, question: str = "", touched: bool = False) -> None:
        ctx = self.ctx
        pid = ctx.profile_mgr.active_id
        async with ctx.turn_lock:  # two connections may begin in the same moment
            if ctx.profile_mgr.active_id != pid:  # somebody changed the character while this one waited: it was not said to the new one
                turn.close()
                if question and ctx.profile_mgr.get(pid) is not None:
                    await ctx.hub.add_message("user", question, source=self.source, profile_id=pid)
                await self._rest()
                return
            await self._stop_active_turn()
            await ctx.stop_turns(besides=self)
            if not touched:
                await ctx.stop_voices(asking=self)
            elif ctx.is_playing(self.ws):  # what she says to a shake ends only what is said at the same place
                await self._silence_here()
            self.turn_profile_id = pid
            self.exchange = Exchange(ctx, ctx.profile_mgr.active_profile, ctx.active_engine().name if question else "", self.source, question)
            self.active_task = asyncio.create_task(turn)

    async def end_turn(self, *, for_good: bool = False) -> bool:
        """Something else goes on, from another connection. `for_good`: with another character, or after a fresh start."""
        was = await self._stop_active_turn()
        if not for_good and not self.recording and await self._stop_live_answer():
            await self.callbacks.on_clear_audio()
            was = True
        if for_good and self._drop_recording():
            was = True
            if self.is_watch:  # it would go on recording. The consoles see it from what has changed.
                await send_in_time(self.ws, {"type": "recording_dropped"})
        silenced = for_good and self.ctx.is_playing(self.ws)
        if silenced:  # all of the answer was sent, but not all of it was heard
            await self.callbacks.on_clear_audio()
        if for_good and self.live_session is not None:
            await self._close_live_session()
            await self.callbacks.on_clear_audio()
            was = True
        if was or silenced:
            await self.tell_the_watch_it_is_over()
        return was

    async def tell_the_watch_it_is_over(self) -> None:
        """The consoles hear what goes on from whoever ended it. The watch put the first `idle` aside because it was still playing,
        and forgot it with `clear_audio`: it would go on looking as if she spoke, and take the next press for "stop"."""
        if self.is_watch and not self.recording:
            prof = self.ctx.profile_mgr.active_profile
            await send_in_time(self.ws, {"type": "status", "state": "idle", "engine": prof.engine, "profile_id": prof.id})

    async def _send_welcome(self) -> None:
        ctx = self.ctx
        prof = ctx.profile_mgr.active_profile
        all_profiles = ctx.list_profiles_public()
        await self.ws.send_json(
            {
                "type": "welcome",
                "engine": prof.engine,
                "model_name": ctx.model_mgr.resolve_for_character(prof).name,
                "language_mode": prof.language_mode,
                "bot_name": prof.name or tr(NO_CHARACTER),
                "profile_id": prof.id,
                "avatar_id": prof.avatar_id,
                "badge": prof.badge,
                "theme_color": prof.theme_color,
                "purr_style": prof.purr_style,
                "affection": ctx.watch_affection_compact(prof.id),
                "profile": ctx.enrich_profile_dict(prof),
                "profiles": ctx.profile_mgr.list_watch_compact(ctx.model_mgr) if self.is_watch else all_profiles["profiles"],
                "model_profiles": all_profiles["model_profiles"],
                **({} if self.is_watch else {"voice_profiles": all_profiles["voice_profiles"]}),
                "openai_presets": all_profiles["openai_presets"],
                "rigs": ctx.rigs_public(),
                "watch_connected": ctx.hub.watch_count > 0,
                "watch_telemetry": ctx.telemetry_tracker.public_dict(),
                "config": ctx.config_mgr.public_dict(),
                "history": ctx.hub.get_history(prof.id) if self.is_watch else ctx.hub.history_for_pages(prof.id),
                "memory_stats": ctx.memory_stats(),
                **({} if self.is_watch else {
                    "mcp_servers": ctx.mcp_mgr.list_public(),
                    "mcp_stats": ctx.mcp_mgr.global_stats(),
                    "muse_status": ctx.muse_client.status_dict(),
                    "storage_warnings": ctx.collect_storage_warnings(),
                    "first_time": first_time(ctx),
                    "in_container": in_container(),
                    "drawings": ctx.drawings.public(),
                    "updates": ctx.updates.public(),
                    "voice_providers": list_voice_providers_public(),
                    "voice_service_status": ctx.voice_service.status_dict(),
                    "preset_voices": preset_voices(),
                    "last_messages": ctx.hub.last_messages([p["id"] for p in all_profiles["profiles"]]),
                    "watches_state": ctx.watch_mgr.public_state(connected_watch_ids=ctx.hub.connected_watch_ids()),
                }),
            }
        )

    async def _on_live_turn_finished(self, user_text: str, assistant_text: str, emotion: str) -> None:
        ctx = self.ctx
        pid = ctx.profile_mgr.active_id
        if user_text:
            await ctx.hub.add_message("user", user_text, engine="gemini_live", source=self.source, profile_id=pid)
        if assistant_text:
            await ctx.hub.add_message("assistant", assistant_text, emotion=emotion, engine="gemini_live", source=self.source, profile_id=pid)
            ctx.memory_extractor.schedule(pid)
            await ctx.count_talk(ctx.profile_mgr.get(pid), user_text)
            try:
                mp_id = ctx.model_mgr.resolve_for_character(ctx.profile_mgr.active_profile).id
                usage_stats = ctx.billing_svc.record_usage(
                    mp_id,
                    requests=1,
                    input_tokens=estimate_tokens_for_text(user_text or "") + 80,
                    output_tokens=estimate_tokens_for_text(assistant_text),
                    search_calls=0,
                    estimated=True,
                )
                await ctx.hub.broadcast_monitors(
                    {"type": "usage_updated", "model_profile_id": mp_id, "usage": usage_stats}
                )
            except Exception as exc:
                logger.debug("Gemini Live usage record skipped: %s", exc)

    async def _close_live_session(self) -> None:
        if self.live_session is not None:
            live, self.live_session = self.live_session, None
            await live.close()

    async def _start_live_anew(self) -> None:
        """What was sent cannot be taken back, so the next question gets a connection of its own."""
        await self._close_live_session()
        asyncio.create_task(self._prewarm_live_session())

    async def _stop_live_answer(self) -> bool:
        live = self.live_session
        if live is None or not live.busy:
            return False
        if not await live.stop_answer():
            await self._start_live_anew()
        return True

    async def _ensure_live_session(self) -> GeminiLiveSession:
        async with self.connecting:  # it is wanted twice at once when the watch comes on and somebody speaks right away
            return await self._live_session_of_now()

    async def _live_session_of_now(self) -> GeminiLiveSession:
        ctx = self.ctx
        current_prof = ctx.profile_mgr.active_profile
        if self.live_session is not None and (
            self.live_session._bound_profile_id != current_prof.id
            or self.live_session._bound_language_mode != current_prof.language_mode
        ):
            await self._close_live_session()
        if self.live_session is None or not self.live_session.is_connected:
            live = self.live_session = ctx.gemini_engine.create_session(self.callbacks, self._on_live_turn_finished)
            await live.connect()
            if self.live_session is not live:  # nobody wants it any more
                await live.close()
                raise RuntimeError(tr("回答已中斷"))
        return self.live_session

    async def _prewarm_live_session(self) -> None:
        if self.ctx.active_engine_mode() == "gemini_live" and self.ctx.config_mgr.settings.gemini_api_key.strip():
            try:
                await self._ensure_live_session()
            except Exception as exc:
                logger.warning("Gemini Live pre-warm skipped: %s", exc)

    async def _run_batch_audio(self, pcm_bytes: bytes) -> None:
        ctx = self.ctx
        callbacks = self.callbacks
        cur_prof = ctx.profile_mgr.active_profile
        engine = ctx.active_engine()
        exchange = self.exchange
        exchange.engine = engine.name
        stage = "asr"
        try:
            user_text = ""
            used_asr_first = False
            tried_asr_for_hybrid = False
            if engine.name in ("omlx", "openai_compat", "anthropic", "hybrid", "muse_bridge"):
                await callbacks.on_status("thinking")
                try:
                    user_text = (await ctx.voice_service.transcribe(pcm_bytes, profile=cur_prof)).strip()
                    used_asr_first = True
                except Exception as asr_exc:
                    if engine.name != "hybrid":
                        raise
                    tried_asr_for_hybrid = True
                    logger.info("ASR-first skipped for hybrid (%s); falling back to Gemini inline audio", what_failed(asr_exc))

            stage = "llm"
            if used_asr_first:
                if not user_text:
                    await self._not_heard(tr("無法辨識語音內容，請再說一次"))
                    await callbacks.on_status("idle")
                    return
                exchange.heard(user_text)
                await callbacks.on_user_transcript(user_text, True)
                if engine.name == "muse_bridge":
                    # Pure Muse Bridge: do not inject WatchBot persona/memory/telemetry prompts
                    exchange.answered(*await engine.handle_text_turn(user_text, [], exchange.noting(callbacks)))
                else:
                    eff_prompt, tel_badge = await ctx.build_prompt_with_telemetry(cur_prof, user_text=user_text)
                    if tel_badge:
                        badge_msg = {"type": "telemetry_badge", "text": tel_badge, "profile_id": cur_prof.id}
                        await ctx.hub.broadcast_watches(badge_msg)
                        await ctx.hub.broadcast_monitors(badge_msg)
                    ctx_turns = ctx.context_turns_for(cur_prof)
                    history = ctx.hub.get_openai_messages(eff_prompt, max_turns=ctx_turns, profile_id=cur_prof.id)
                    llm_text = ctx.hub.annotate_turn_input(
                        user_text,
                        profile_id=cur_prof.id,
                        exclude_latest=False,
                        gap_threshold_hours=ctx.config_mgr.settings.conversation_gap_notice_hours,
                    )
                    exchange.answered(*await engine.handle_text_turn(llm_text, history, exchange.noting(callbacks)))
            else:
                eff_prompt, tel_badge = await ctx.build_prompt_with_telemetry(cur_prof)
                if tel_badge:
                    badge_msg = {"type": "telemetry_badge", "text": tel_badge, "profile_id": cur_prof.id}
                    await ctx.hub.broadcast_watches(badge_msg)
                    await ctx.hub.broadcast_monitors(badge_msg)
                ctx_turns = ctx.context_turns_for(cur_prof)
                history = ctx.hub.get_openai_messages(eff_prompt, max_turns=ctx_turns, profile_id=cur_prof.id)
                if engine.name == "hybrid":
                    prev_ts = ctx.hub.last_message_timestamp(cur_prof.id)
                    user_text, reply_text, emotion = await engine.handle_audio_turn(
                        pcm_bytes,
                        history,
                        exchange.noting(callbacks),
                        prev_timestamp=prev_ts,
                        skip_asr=tried_asr_for_hybrid,
                    )
                elif engine.name in ("omlx", "openai_compat", "anthropic"):
                    prev_ts = ctx.hub.last_message_timestamp(cur_prof.id)
                    user_text, reply_text, emotion = await engine.handle_audio_turn(
                        pcm_bytes, history, exchange.noting(callbacks), prev_timestamp=prev_ts
                    )
                else:
                    user_text, reply_text, emotion = await engine.handle_audio_turn(pcm_bytes, history, exchange.noting(callbacks))
                exchange.heard(user_text)
                exchange.answered(reply_text, emotion)

            await exchange.keep()
        except asyncio.CancelledError:
            await callbacks.on_clear_audio()  # whoever stopped this turn sends the next status
        except VoiceServiceNotConfiguredError as exc:
            logger.info("Audio turn skipped (%s): %s", engine.name, exc)
            await exchange.keep()
            await callbacks.on_error(str(exc))
            await callbacks.on_status("idle")
        except Exception as exc:
            logger.error("Audio turn failed (%s, stage=%s): %s", engine.name, stage, what_failed(exc))
            await exchange.keep()
            err_kind = "voice" if stage == "asr" else "llm"
            await callbacks.on_error(format_service_error(exc, kind=err_kind))
            await callbacks.on_status("idle")

    async def _run_text(self, user_text: str, *, ephemeral: bool = False) -> None:
        ctx = self.ctx
        callbacks = self.callbacks
        cur_prof = ctx.profile_mgr.active_profile
        mode = cur_prof.engine
        exchange = self.exchange
        try:
            if mode == "gemini_live":
                if ephemeral:
                    # C-6 #5: Skip ephemeral shake/pet prompts on Gemini Live until E-11 #3 is fixed
                    return
                sess = await self._ensure_live_session()
                exchange.waits = False  # the session keeps it, and adds it together with the answer
                await sess.send_text(user_text)
                return
            engine = ctx.active_engine()
            if mode == "muse_bridge":
                if ephemeral:
                    # Do not send WatchBot-internal pet/shake meta-prompts into the user's Meta Muse chat
                    return
                await exchange.keep()
                exchange.answered(*await engine.handle_text_turn(user_text, [], exchange.noting(callbacks)))
                await exchange.keep()
                return
            eff_prompt, tel_badge = await ctx.build_prompt_with_telemetry(cur_prof, user_text=user_text, ephemeral=ephemeral)
            if tel_badge and not ephemeral:
                badge_msg = {"type": "telemetry_badge", "text": tel_badge, "profile_id": cur_prof.id}
                await ctx.hub.broadcast_watches(badge_msg)
                await ctx.hub.broadcast_monitors(badge_msg)
            ctx_turns = ctx.context_turns_for(cur_prof)
            if ephemeral:
                # Ephemeral easter egg: speak out loud without polluting normal chat history
                history = ctx.hub.get_openai_messages(eff_prompt, max_turns=ctx_turns, profile_id=cur_prof.id)
                llm_text = ctx.hub.annotate_turn_input(
                    user_text,
                    profile_id=cur_prof.id,
                    exclude_latest=False,
                    gap_threshold_hours=ctx.config_mgr.settings.conversation_gap_notice_hours,
                )
                await engine.handle_text_turn(llm_text, history, replace(callbacks, asked=False))
                return
            await exchange.keep()
            history = ctx.hub.get_openai_messages(eff_prompt, max_turns=ctx_turns, profile_id=cur_prof.id)
            llm_text = ctx.hub.annotate_turn_input(
                user_text,
                profile_id=cur_prof.id,
                exclude_latest=True,
                gap_threshold_hours=ctx.config_mgr.settings.conversation_gap_notice_hours,
            )
            exchange.answered(*await engine.handle_text_turn(llm_text, history[:-1], exchange.noting(callbacks)))
            await exchange.keep()
        except asyncio.CancelledError:  # whoever stopped this turn sends the next status
            await (self._silence_here() if ephemeral else callbacks.on_clear_audio())
        except VoiceServiceNotConfiguredError as exc:
            logger.info("Audio turn skipped (%s): %s", engine.name, exc)
            await exchange.keep()
            await callbacks.on_error(str(exc))
            await callbacks.on_status("idle")
        except Exception as exc:
            logger.error("Text turn failed (%s): %s", mode, what_failed(exc))
            await exchange.keep()
            await callbacks.on_error(format_service_error(exc, kind="llm"))
            await callbacks.on_status("idle")

    async def _handle_binary_chunk(self, chunk: bytes) -> None:
        if not chunk or not self.recording:
            return
        if self.is_watch:
            chunk = boost_pcm16(chunk, gain=6.0)
        chunk_rms = compute_pcm16_rms(chunk)
        if chunk_rms > self.live_audio_peak_rms:
            self.live_audio_peak_rms = chunk_rms
        if self.ctx.active_engine_mode() == "gemini_live":
            try:
                sess = await self._ensure_live_session()
                await sess.send_audio_chunk(chunk)
                self.live_audio_bytes += len(chunk)
            except Exception as exc:
                await self.callbacks.on_error(format_service_error(exc, kind="llm"))
                await self.callbacks.on_status("idle")
        else:
            self.audio_buffer.extend(chunk)
        if max(len(self.audio_buffer), self.live_audio_bytes) >= MAX_RECORDING_SEC * 32000:
            if not self.is_watch:  # a page would go on recording. The watch ends by itself before that, and does not know this message
                full = tr("錄音已達 {minutes} 分鐘上限，已自動送出", minutes=MAX_RECORDING_SEC // 60)
                await send_in_time(self.ws, {"type": "recording_full", "message": full}, self.ctx.hub)
            await self._handle_control_message({"type": "audio_end"})

    async def _handle_control_message(self, data: dict[str, Any]) -> None:
        ctx = self.ctx
        callbacks = self.callbacks
        mtype = data.get("type")

        if not ctx.profile_mgr.active_id and mtype in ("audio_start", "audio_end", "pet", "shake", "text", "set_language", "set_engine"):
            if mtype in ("audio_start", "text"):  # somebody waits for an answer
                await callbacks.on_error(tr("尚未新增角色，請先在控制台新增"))
            if mtype in ("audio_start", "audio_end", "text"):  # the watch shows that she thinks as soon as the button is let go
                await callbacks.on_status("idle")
            return

        if mtype == "ping":
            await self.ws.send_json({"type": "pong"})

        elif mtype == "hello":
            logger.info("Client hello: device=%s model=%s app=%s", data.get("device"), data.get("model"), data.get("app_version"))
            if self.is_watch:
                hello_dev_id = str(data.get("device_id") or "").strip()
                if hello_dev_id:
                    self.watch_device_id = hello_dev_id
                    ctx.hub.update_watch_meta(self.ws, device_id=hello_dev_id)
                await ctx.handle_watch_identity(watch_id=self.watch_id, device_id=self.watch_device_id)
                if self.watch_id:
                    meta_changed = ctx.watch_mgr.update_watch_metadata(
                        self.watch_id,
                        name=str(data.get("name") or ""),
                        model=str(data.get("model") or ""),
                        app_version=str(data.get("app_version") or ""),
                    )
                    if meta_changed:
                        await ctx.broadcast_watches_updated()
                if any(k in data for k in ("heart_rate", "steps", "battery")):
                    pub_tel = ctx.telemetry_tracker.update(
                        heart_rate=data.get("heart_rate"),
                        heart_rate_age=data.get("heart_rate_age"),
                        steps=data.get("steps"),
                        battery=data.get("battery"),
                        device=data.get("device") or data.get("model"),
                    )
                    await ctx.hub.broadcast_monitors({"type": "watch_telemetry", "telemetry": pub_tel})

        elif mtype == "telemetry":
            if self.is_watch and not self.watch_id and not self.watch_device_id and ctx._last_watch_identity is None:
                ctx._last_watch_identity = "legacy"
            pub_tel = ctx.telemetry_tracker.update(
                heart_rate=data.get("heart_rate"),
                heart_rate_age=data.get("heart_rate_age"),
                steps=data.get("steps"),
                battery=data.get("battery"),
                device=data.get("device"),
            )
            await ctx.hub.broadcast_monitors({"type": "watch_telemetry", "telemetry": pub_tel})

        elif mtype == "audio_start":
            async with ctx.turn_lock:
                await self._stop_active_turn()
                await ctx.stop_turns(besides=self)
                self.audio_buffer.clear()
                self.live_audio_bytes = 0
                self.live_audio_peak_rms = 0.0
                self.turn_profile_id = ctx.profile_mgr.active_id
                self.recording = True
                await callbacks.on_clear_audio()
                await ctx.stop_voices(asking=self)
                await callbacks.on_status("listening")  # before anybody can end it, or the consoles would go on listening
            if ctx.active_engine_mode() == "gemini_live":
                try:
                    await self._ensure_live_session()
                except Exception as exc:
                    await callbacks.on_error(str(exc))
                    await callbacks.on_status("idle")

        elif mtype == "audio_end":
            if not self.recording:  # it was ended by something else in the meantime
                await self._rest()
                return
            self.recording = False
            if ctx.active_engine_mode() == "gemini_live":
                if self.live_session and self.live_session.is_connected:
                    dur_sec = self.live_audio_bytes / 32000.0
                    logger.info(
                        "Gemini Live audio_end: streamed %d bytes (%.2fs, peak_rms=%.4f)",
                        self.live_audio_bytes,
                        dur_sec,
                        self.live_audio_peak_rms,
                    )
                    if self.live_audio_bytes < 12800 or self.live_audio_peak_rms < 0.0005:
                        logger.info("Ignoring short/silent Gemini Live clip (%.2fs, rms=%.4f)", dur_sec, self.live_audio_peak_rms)
                        await self._start_live_anew()
                        await callbacks.on_status("idle")
                    else:
                        await callbacks.on_status("thinking")
                        await self.live_session.end_audio_stream(expect_reply=True)
                else:
                    await callbacks.on_status("idle")
            else:
                pcm_copy = bytes(self.audio_buffer)
                self.audio_buffer.clear()
                if len(pcm_copy) < 12800 or self.live_audio_peak_rms < 0.0005:
                    logger.info("Ignoring short/silent audio clip (%d bytes, rms=%.4f)", len(pcm_copy), self.live_audio_peak_rms)
                    await self._not_heard(tr("錄音太短，請再說一次") if len(pcm_copy) < 12800 else tr("沒有收到聲音，請檢查麥克風"))
                    await self._rest()
                else:
                    await self._begin_turn(self._run_batch_audio(pcm_copy))

        elif mtype == "interrupt":
            was_speaking = self._drop_recording()
            async with ctx.turn_lock:  # or what she said is written behind the next question, or after everything was cleared
                await self._stop_active_turn()
            if was_speaking and self.live_session is not None:
                await self._start_live_anew()
            else:
                await self._stop_live_answer()
            await self._rest(clear_audio=True)

        elif mtype == "pet":
            await callbacks.on_emotion("shy")
            pid = ctx.profile_mgr.active_id
            if self.source == "web":
                try:
                    px = float(data.get("x", 0.5))
                    py = float(data.get("y", 0.35))
                except (TypeError, ValueError):
                    px, py = 0.5, 0.35
                await ctx.hub.broadcast_watches({"type": "pet", "x": px, "y": py})
                await ctx.hub.broadcast_watches({"type": "emotion", "emotion": "shy"})
            await ctx.hub.broadcast_monitors({"type": "pet_event", "source": self.source, "profile_id": pid})
            aff_level: int | None = None  # stays None (neutral wording) while her affection is not used
            if ctx.uses_affection(ctx.profile_mgr.active_profile):
                aff_ev = ctx.affection_store.record_pet(pid)
                aff_level = aff_ev["state"]["level"]
                await ctx.emit_affection_event(pid, aff_ev)
            mode = ctx.active_engine_mode()
            is_busy = ctx.occupied() or ctx.is_playing(self.ws)
            now_ts = time.time()
            last_spoken = ctx.pet_voice_last_at.get(pid, 0.0)
            cooldown_ok = last_spoken <= 0.0 or (now_ts - last_spoken) >= PET_VOICE_COOLDOWN_SEC
            if (
                ctx.config_mgr.settings.affection_pet_voice_enabled
                and mode not in ("muse_bridge", "gemini_live")
                and not is_busy
                and cooldown_ok
            ):
                ctx.pet_voice_last_at[pid] = now_ts
                await self._begin_turn(self._run_text(pet_prompt_for_level(aff_level), ephemeral=True), touched=True)

        elif mtype == "shake":
            pid = ctx.profile_mgr.active_id
            await ctx.hub.broadcast_monitors({"type": "shake_event", "source": self.source, "profile_id": pid})
            aff_level = None
            if ctx.uses_affection(ctx.profile_mgr.active_profile):
                aff_ev = ctx.affection_store.record_shake(
                    pid,
                    allow_decrease=ctx.config_mgr.settings.affection_allow_decrease,
                )
                aff_level = aff_ev["state"]["level"]
                await ctx.emit_affection_event(pid, aff_ev)
            mode = ctx.active_engine_mode()
            if (
                data.get("voice_reply", True)
                and not self.recording
                and not ctx.occupied(besides=self)  # a shake does not end what is said at the computer
                and mode not in ("muse_bridge", "gemini_live")
            ):
                await self._begin_turn(self._run_text(shake_prompt_for_level(aff_level), ephemeral=True), touched=True)

        elif mtype == "text":
            user_text = (data.get("text") or "").strip()
            if user_text:
                self._drop_recording()  # written instead of spoken
                cmd = user_text.lower()
                if cmd in ("/reset", "/clear", "/new"):
                    async with ctx.turn_lock:
                        cur_prof = ctx.profile_mgr.active_profile
                        await self._stop_active_turn()
                        await ctx.stop_turns(besides=self, for_good=True)
                        await self._close_live_session()
                        await ctx.clear_conversation(cur_prof.id)
                    ctx.hybrid_engine.reset_conversation(cur_prof.id)
                    await callbacks.on_clear_audio()
                    await callbacks.on_status("idle")
                    await callbacks.on_subtitle(tr("已清空對話"), False, True)
                    if self.is_watch:  # it gets the words of a character with her voice. `system`: these are not hers
                        await send_in_time(self.ws, {"type": "subtitle", "text": tr("已清空對話"), "append": False, "final": True, "system": True}, ctx.hub)
                    if ctx.active_engine_mode() == "gemini_live":
                        asyncio.create_task(self._prewarm_live_session())
                else:
                    await self._begin_turn(self._run_text(user_text), question=user_text)

        elif mtype == "set_profile":
            pid = ctx.resolve_profile_id(data.get("profile_id"))
            if pid and ctx.profile_mgr.get(pid) is not None:
                async with ctx.turn_lock:
                    if ctx.profile_mgr.get(pid) is None:  # deleted while this was waiting
                        return
                    self._drop_recording()
                    await self._stop_active_turn()
                    await self._close_live_session()
                    await ctx.stop_turns(besides=self, for_good=True)
                    await ctx.stop_voices(asking=self)  # here too: some of it can still be on its way, and as long as she speaks, a pat is not answered
                    ctx.profile_mgr.activate(pid)
                    await ctx.broadcast_profile_change()
                await callbacks.on_status("idle")
                if ctx.active_engine_mode() == "gemini_live":
                    asyncio.create_task(self._prewarm_live_session())

        elif mtype == "set_language":
            new_lang = data.get("language")
            if new_lang in SPOKEN:
                await self._close_live_session()
                ctx.profile_mgr.update(ctx.profile_mgr.active_id, CharacterProfileUpdate(language_mode=new_lang))
                await ctx.broadcast_profile_change()
                if not ctx.occupied():  # she finishes the answer she has begun
                    await callbacks.on_status("idle")
                if ctx.active_engine_mode() == "gemini_live":
                    asyncio.create_task(self._prewarm_live_session())

        elif mtype == "set_engine":
            new_engine = data.get("engine")
            if new_engine in ("omlx", "gemini_live", "hybrid", "openai_compat", "anthropic", "muse_bridge"):
                async with ctx.turn_lock:
                    self._drop_recording()
                    await self._stop_active_turn()
                    await self._close_live_session()
                    await ctx.stop_turns(besides=self, for_good=True)
                    target_pid = ctx.profile_mgr.active_id
                    cur_prof_obj = ctx.profile_mgr.active_profile
                    if new_engine not in ctx.profile_mgr.effective_enabled_engines(cur_prof_obj):
                        # Route to a character that has this engine enabled
                        for candidate in ctx.profile_mgr.list_public()["profiles"]:
                            cid = candidate["id"]
                            if new_engine in candidate.get("allowed_engines", []):
                                target_pid = cid
                                ctx.profile_mgr.activate(cid)
                                break
                    ctx.profile_mgr.update(target_pid, CharacterProfileUpdate(engine=new_engine))
                    ctx.config_mgr.update(RuntimeConfigUpdate(watchbot_engine=new_engine))
                    await ctx.hub.broadcast_monitors({"type": "config_updated", "config": ctx.config_mgr.public_dict()})
                    await ctx.broadcast_profile_change()
                await callbacks.on_status("idle")
                if new_engine == "gemini_live":
                    asyncio.create_task(self._prewarm_live_session())

    def _device_id(self, auth: AuthResult) -> str:
        """A watch with the shared key says itself which one it is. Older versions of the app do not."""
        return str((auth.watch.get("device_id") if auth.watch else self.ws.headers.get("x-watchbot-device")) or "").strip()[:128]

    async def _join_as_watch(self, auth: AuthResult) -> None:
        """Take over from the watch that was connected before: one watch at a time."""
        ctx = self.ctx
        self.watch_device_id = self._device_id(auth)
        self.watch_id = auth.watch["id"] if auth.watch else ctx.watch_mgr.on_key_connected(self.watch_device_id)
        prev_paired_ids = ctx.hub.connected_watch_ids()
        ctx.hub.register_watch(
            self.ws,
            watch_id=self.watch_id,
            device_id=self.watch_device_id,
            auth_kind="watch" if auth.kind == "watch" else "shared",
            by_cookie=auth.by_cookie,
        )
        await ctx.handle_watch_identity(watch_id=self.watch_id, device_id=self.watch_device_id)
        if auth.watch:
            ctx.watch_mgr.on_watch_connected(self.watch_id, old_key=auth.watch["old_key"])
        await ctx.hub.broadcast_monitors({"type": "watch_status", "connected": True, "watch_count": ctx.hub.watch_count})
        if self.watch_id or prev_paired_ids:
            await ctx.broadcast_watches_updated()

    async def run(self) -> None:
        ctx = self.ctx
        auth = ctx.authorize(self.ws, is_watch_ws=self.is_watch)
        if not auth.allowed or (self.is_watch and not auth.watch and ctx.watch_mgr.was_removed(self._device_id(auth))):
            await self.ws.accept()
            if no_ticket := auth.by_cookie and not auth.allowed:  # a page from before C-49 knows only this way to say it at the top
                await self.ws.send_json({"type": "storage_warning", "warnings": [{"message": tr("網頁已更新，請重新整理")}]})
            await self.ws.close(code=NO_TICKET if no_ticket else 4401, reason="Unauthorized")
            return

        await self.ws.accept()
        ctx.sessions.add(self)
        try:
            if self.is_watch:
                await self._join_as_watch(auth)
            else:
                ctx.hub.register_monitor(self.ws)

            await self._send_welcome()
            asyncio.create_task(ctx.on_client_connected())

            if self.is_watch:
                asyncio.create_task(self._prewarm_live_session())

            while True:
                msg = await self.ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if self.is_watch and not ctx.hub.has_watch(self.ws):
                    break  # removed or replaced: what it still sends before the line is closed no longer counts

                if msg.get("bytes") is not None:
                    await self._handle_binary_chunk(msg["bytes"])
                    continue

                text_raw = msg.get("text")
                if not text_raw:
                    continue
                try:
                    data = json.loads(text_raw)
                except json.JSONDecodeError:
                    continue
                try:
                    await self._handle_control_message(data)
                except (NotSavedError, StoreUnavailableError) as exc:  # nothing has changed, and the line stays open
                    await self.callbacks.on_error(tr(CANNOT_SAVE) if isinstance(exc, NotSavedError) else str(exc))
                    await self._rest()
        except WebSocketDisconnect:
            pass
        finally:
            if self.is_watch:
                ctx.hub.unregister_watch(self.ws)
                if self.watch_id:
                    ctx.watch_mgr.on_watch_disconnected(self.watch_id)
            else:
                ctx.hub.unregister_monitor(self.ws)
            ctx.voice_service.on_client_disconnected()
            try:
                async with ctx.turn_lock:  # as for `interrupt`. Whoever holds it already still finds this turn, and ends it
                    was_busy = await self._stop_active_turn() or self._drop_recording()
            finally:
                ctx.sessions.discard(self)
            ctx.playback_until.pop(self.ws, None)
            await self._close_live_session()
            if self.is_watch:
                await ctx.hub.broadcast_monitors({"type": "watch_status", "connected": ctx.hub.watch_count > 0, "watch_count": ctx.hub.watch_count})
                if self.watch_id:
                    await ctx.broadcast_watches_updated()
            if was_busy and not ctx.occupied():
                # Otherwise the open consoles keep showing 思考中 / 聆聽中 until the next conversation
                await self.callbacks.on_status("idle")
            await ctx.hub.wait_until_closed(self.ws)


async def handle_voice_ws(ctx: AppContext, ws: WebSocket, *, is_watch: bool) -> None:
    session = VoiceWebSocketSession(ctx, ws, is_watch=is_watch)
    await session.run()

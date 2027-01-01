from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any

from ..config import GatewaySettings
from ..lang import tr
from ..languages import as_heard, on_screen
from ..model_profiles import (
    LLMHTTPError,
    ModelNotSelectedError,
    ModelProfile,
    ModelProfileManager,
    classify_llm_http_error,
    format_llm_http_error,
    gemini_model_of,
    missing_model_message,
)
from ..profiles import CharacterProfile, ProfileManager, build_effective_system_prompt
from ..protocol import WATCH_OUTPUT_SAMPLE_RATE
from ..storage import key_in_use, sanitize_error_message
from .base import EngineCallbacks, VoiceEngine, infer_emotion_from_text

logger = logging.getLogger("watchbot.gemini_live")

REPLY_TIMEOUT_SEC = 15.0  # without a sign of an answer, or of the rest of it. Those that think for long get three times that.

_EMOTION_BRACKET_RE = re.compile(r"\[(neutral|happy|shy|excited|thinking|surprised)\]", re.IGNORECASE)


def _import_genai():
    from google import genai
    from google.genai import types

    return genai, types


class GeminiLiveSession:
    """Persistent bidirectional Gemini 3.8 Live session synced to the active CharacterProfile."""

    def __init__(
        self,
        get_settings,
        profile_mgr: ProfileManager | None,
        callbacks: EngineCallbacks,
        on_turn_finished,
        get_memory_block=None,
        get_telemetry_block=None,
        get_affection_block=None,
        model_mgr: ModelProfileManager | None = None,
    ) -> None:
        self._get_settings = get_settings
        self._profile_mgr = profile_mgr
        self._model_mgr = model_mgr
        self._callbacks = callbacks
        self._on_turn_finished = on_turn_finished
        self._get_memory_block = get_memory_block
        self._get_telemetry_block = get_telemetry_block
        self._get_affection_block = get_affection_block
        self._session_cm = None
        self._session = None
        self._recv_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._closed = False
        self._activity_open = False
        self._resumption_handle: str | None = None
        self._bound_profile_id: str | None = None
        self._bound_language_mode: str = "zh"
        self._user_buf: list[str] = []
        self._assistant_buf: list[str] = []
        self._audio_started = False
        self._last_emotion = "neutral"
        self._live_model = ""
        # Of an answer that nobody waits for any more: "answer" while the rest of it may still come, "end" when only its end
        # is missing. Google sends `interrupted` and then `turn_complete` for it, and the next answer comes after that.
        self._leftover = ""

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    @property
    def active_profile(self) -> CharacterProfile | None:
        return self._profile_mgr.active_profile if self._profile_mgr is not None else None

    @property
    def is_connected(self) -> bool:
        return self._session is not None and not self._closed

    def _to_display(self, text: str, so_far: str = "") -> str:
        return text if self._bound_language_mode == "ja" else on_screen(self.settings, text, so_far)

    def _heard(self) -> str:
        """What the user has said in this turn."""
        text = "".join(self._user_buf).strip()
        return text if self._bound_language_mode == "ja" else as_heard(self.settings, text)

    def _is_extended_thinking_model(self, model_name: str) -> bool:
        return "extended-thinking" in (model_name or "").lower()

    def _build_live_instruction(self) -> str:
        prof = self.active_profile
        s = self.settings
        mem_block = ""
        if prof is not None and self._get_memory_block is not None:
            try:
                mem_block = self._get_memory_block(prof) or ""
            except Exception:
                mem_block = ""
        tel_block = ""
        if self._get_telemetry_block is not None:
            try:
                tel_block = self._get_telemetry_block() or ""
            except Exception:
                tel_block = ""
        aff_block = ""
        if prof is not None and self._get_affection_block is not None:
            try:
                aff_block = self._get_affection_block(prof) or ""
            except Exception:
                aff_block = ""
        if prof is not None and prof.system_prompt.strip():
            effective = build_effective_system_prompt(
                prof,
                for_live_audio=True,
                memory_block=mem_block,
                telemetry_block=tel_block,
                affection_block=aff_block,
            )
            # Strip bracket-tag prompt line so native Live audio never speaks "[happy]" aloud
            lines = [
                ln
                for ln in effective.splitlines()
                if "[neutral]" not in ln and "情緒標籤" not in ln
            ]
            base = "\n".join(lines).strip()
            if prof.language_mode != "zh":
                return base
            return base + "\n請直接用自然口語回答，絕對不要唸出任何方括號標籤或系統指令。"
        return (
            f"你是戴在使用者手腕上的隨身可愛 AI 夥伴「{s.bot_name}」。"
            "請全程用自然、親切、簡短口語化的台灣繁體中文回應（每次 1 到 3 句話，適合手錶播放），"
            "不要念出任何方括號標籤或系統指令，也不要使用簡體字或兒化音。"
        )

    async def connect(self) -> None:
        s = self.settings
        prof = self.active_profile
        mp: ModelProfile | None = self._model_mgr.resolve_for_character(prof) if self._model_mgr else None
        mp_is_gemini = mp is not None and mp.llm_provider == "gemini"
        live_model = gemini_model_of(mp, s, live=True)
        if not live_model:
            raise ModelNotSelectedError(missing_model_message(mp.name if mp else "Gemini"))
        eff_api_key = ((mp.llm_api_key if mp_is_gemini else "") or "").strip() or s.gemini_api_key.strip()
        if not eff_api_key:
            raise RuntimeError(tr("尚未設定 Gemini API Key，請前往「設定 → 對話模型」設定。"))

        enable_search = mp.llm_enable_search if mp_is_gemini else s.gemini_enable_search
        voice_name = (
            ((mp.gemini_voice_name if mp_is_gemini else "") or "").strip()
            or (prof.gemini_voice_name if prof and prof.gemini_voice_name else "")
            or s.gemini_voice_name
            or "Aoede"
        )
        self._live_model, self._leftover = live_model, ""
        self._bound_profile_id = prof.id if prof else None
        self._bound_language_mode = prof.language_mode if prof else "zh"

        genai, types = _import_genai()
        client = genai.Client(
            api_key=eff_api_key,
            http_options={"api_version": "v1beta"},
        )

        config_kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "system_instruction": types.Content(parts=[types.Part(text=self._build_live_instruction())]),
            "speech_config": types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
                )
            ),
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
            "realtime_input_config": types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(disabled=True)
            ),
            "context_window_compression": types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            "session_resumption": types.SessionResumptionConfig(handle=self._resumption_handle),
        }

        if enable_search:
            config_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]

        if self._is_extended_thinking_model(live_model):
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="low")

        config = types.LiveConnectConfig(**config_kwargs)

        self._session_cm = client.aio.live.connect(model=live_model, config=config)
        try:
            self._session = await self._session_cm.__aenter__()
        except Exception as api_exc:
            code = int(getattr(api_exc, "code", None) or getattr(api_exc, "status_code", None) or 0)
            msg_str = str(api_exc)
            if code in (400, 404, 422):
                raise LLMHTTPError(code, msg_str, content_type="application/json", model=live_model) from api_exc
            if classify_llm_http_error(404, msg_str, content_type="application/json", model=live_model) == "model_not_found":
                raise LLMHTTPError(404, msg_str, content_type="application/json", model=live_model) from api_exc
            raise
        self._closed = False
        self._activity_open = False
        self._recv_task = asyncio.create_task(self._receive_loop())
        logger.info(
            "Connected to Gemini Live model: %s (profile=%s, voice=%s, resumed=%s)",
            live_model,
            self._bound_profile_id,
            voice_name,
            bool(self._resumption_handle),
        )

    async def begin_audio_stream(self) -> None:
        if not self.is_connected:
            await self.connect()
        if not self._activity_open:
            _, types = _import_genai()
            await self._next_question()
            await self._session.send_realtime_input(activity_start=types.ActivityStart())
            self._activity_open = True

    async def send_audio_chunk(self, pcm16_16k: bytes) -> None:
        if not self.is_connected:
            return
        _, types = _import_genai()
        if not self._activity_open:
            await self._next_question()
            await self._session.send_realtime_input(activity_start=types.ActivityStart())
            self._activity_open = True
        await self._session.send_realtime_input(
            audio=types.Blob(data=pcm16_16k, mime_type="audio/pcm;rate=16000")
        )

    async def end_audio_stream(self, expect_reply: bool = True) -> None:
        if not self.is_connected:
            return
        if self._activity_open:
            _, types = _import_genai()
            self._activity_open = False
            await self._session.send_realtime_input(activity_end=types.ActivityEnd())
            if expect_reply:
                self._start_reply_watchdog()

    def _start_reply_watchdog(self) -> None:
        self._cancel_reply_watchdog()

        async def _watch() -> None:
            try:
                await asyncio.sleep(REPLY_TIMEOUT_SEC * (3 if self._is_extended_thinking_model(self._live_model) else 1))
            except asyncio.CancelledError:
                return
            if self._closed:
                return
            self._watchdog_task = None  # `close` would stop this one
            logger.warning("Gemini Live says nothing any more; connecting anew for the next question.")
            if self._audio_started:
                await self._callbacks.on_audio_end()
            await self._put_away()
            await self.close()
            await self._callbacks.on_error(tr("Gemini Live 回應逾時，請再試一次"))
            await self._callbacks.on_status("idle")

        self._watchdog_task = asyncio.create_task(_watch())

    def _cancel_reply_watchdog(self) -> None:
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()

    @property
    def busy(self) -> bool:
        """Whether a question waits for its answer, or for the rest of it."""
        waiting = self._watchdog_task is not None and not self._watchdog_task.done()
        return waiting or self._audio_started or bool(self._user_buf or self._assistant_buf)

    async def _put_away(self) -> None:
        """Writes down the question and what there is of the answer. From here on, both belong to the next one."""
        user, answer, emotion = self._heard(), self._to_display(_EMOTION_BRACKET_RE.sub("", "".join(self._assistant_buf)).strip()), self._last_emotion
        self._user_buf, self._assistant_buf, self._audio_started, self._last_emotion = [], [], False, "neutral"
        if user or answer:
            await self._on_turn_finished(user, answer, emotion)

    async def stop_answer(self) -> bool:
        """Nobody listens any more. Returns whether the connection can go on: only when the answer has begun is it certain
        that Google says where it ends."""
        self._cancel_reply_watchdog()
        begun = self._audio_started or bool(self._assistant_buf)
        await self._put_away()
        if begun:
            self._leftover = "answer"
        return begun

    async def _next_question(self) -> None:
        if self._audio_started:
            await self._callbacks.on_clear_audio()
        await self.stop_answer()

    async def send_text(self, text: str) -> None:
        if not self.is_connected:
            await self.connect()
        _, types = _import_genai()
        await self._next_question()
        self._user_buf = [text]
        await self._callbacks.on_status("thinking")
        await self._session.send_client_content(
            turns=types.Content(role="user", parts=[types.Part(text=text)]),
            turn_complete=True,
        )
        self._start_reply_watchdog()

    async def _finalize_turn(self) -> None:
        self._cancel_reply_watchdog()
        if self._audio_started:
            await self._callbacks.on_audio_end()
            self._audio_started = False
        user_text = self._heard()
        raw_assistant = _EMOTION_BRACKET_RE.sub("", "".join(self._assistant_buf)).strip()
        assistant_text = self._to_display(raw_assistant)
        logger.info("Gemini Live turn finished (%d and %d characters)", len(user_text), len(assistant_text))  # not the words: logs are kept
        final_emo = infer_emotion_from_text(assistant_text) if assistant_text else self._last_emotion
        self._user_buf, self._assistant_buf, self._last_emotion = [], [], "neutral"  # the next question may come while this is told
        if user_text:
            await self._callbacks.on_user_transcript(user_text, True)
        if assistant_text:
            await self._callbacks.on_subtitle(assistant_text, False, True)
        await self._callbacks.on_emotion(final_emo)
        await self._callbacks.on_status("idle")
        if user_text or assistant_text:
            await self._on_turn_finished(user_text, assistant_text, final_emo)

    async def _turn_over(self) -> None:
        """Google says that an answer is over: the one that is waited for, or the one before it."""
        leftover, self._leftover = self._leftover, ""
        if leftover == "answer" or (leftover and not self._audio_started and not self._assistant_buf):
            return
        await self._finalize_turn()

    async def _receive_loop(self) -> None:
        is_extended = self._is_extended_thinking_model(self._live_model)
        try:
            while not self._closed and self._session is not None:
                async for response in self._session.receive():
                    if self._closed:
                        return

                    resumption = getattr(response, "session_resumption_update", None)
                    if resumption and getattr(resumption, "resumable", False) and getattr(resumption, "new_handle", None):
                        self._resumption_handle = resumption.new_handle

                    go_away = getattr(response, "go_away", None)
                    if go_away:
                        logger.info("Gemini Live GoAway received (time_left=%s); handle saved.", getattr(go_away, "time_left", None))

                    server_content = getattr(response, "server_content", None)
                    if server_content:
                        if getattr(server_content, "interrupted", False):
                            if self._audio_started:
                                await self._callbacks.on_audio_end()
                                self._audio_started = False
                            await self._callbacks.on_clear_audio()
                            self._leftover = "end"
                            continue

                        in_trans = getattr(server_content, "input_transcription", None)
                        if in_trans and getattr(in_trans, "text", None):
                            self._user_buf.append(in_trans.text)
                            await self._callbacks.on_user_transcript(self._heard(), False)

                        mine = self._leftover != "answer"
                        out_trans = getattr(server_content, "output_transcription", None)
                        if mine and out_trans and getattr(out_trans, "text", None):
                            piece = _EMOTION_BRACKET_RE.sub("", out_trans.text)
                            is_first = len(self._assistant_buf) == 0
                            self._assistant_buf.append(piece)
                            so_far = "".join(self._assistant_buf)
                            delta, joined = self._to_display(piece, so_far), self._to_display(so_far).strip()
                            emo = infer_emotion_from_text(joined)
                            if emo != self._last_emotion:
                                self._last_emotion = emo
                                await self._callbacks.on_emotion(emo)
                            if delta:
                                await self._callbacks.on_subtitle(delta, not is_first, False)
                                if self._callbacks.on_audio_cue is not None:
                                    # Show only the active current sentence on the watch face
                                    parts = [p.strip() for p in re.split(r"(?<=[。！？!?\n])", joined) if p.strip()]
                                    if parts:
                                        await self._callbacks.on_audio_cue(parts[-1])

                        model_turn = getattr(server_content, "model_turn", None)
                        if mine and model_turn and getattr(model_turn, "parts", None):
                            for part in model_turn.parts:
                                inline = getattr(part, "inline_data", None)
                                if inline and getattr(inline, "data", None):
                                    raw = inline.data
                                    if isinstance(raw, str):
                                        raw = base64.b64decode(raw)
                                    if not self._audio_started:
                                        self._audio_started = True
                                        await self._callbacks.on_status("speaking")
                                        await self._callbacks.on_audio_start(WATCH_OUTPUT_SAMPLE_RATE)
                                    await self._callbacks.on_audio_chunk(raw)

                        if mine and (out_trans or model_turn) and self._watchdog_task is not None and not self._watchdog_task.done():
                            self._start_reply_watchdog()  # the rest has as much time again

                        if getattr(server_content, "turn_complete", False) and not is_extended:
                            await self._turn_over()

                    interaction_status = getattr(response, "interaction_status", None)
                    if is_extended and interaction_status == "IDLE":
                        await self._turn_over()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Gemini Live receive loop ended with error")
            if not self._closed:
                await self._put_away()
                await self._callbacks.on_error(tr("Gemini Live 連線中斷：{why}", why=exc))
                await self._callbacks.on_status("idle")
        finally:
            self._cancel_reply_watchdog()
            self._session = None
            self._activity_open = False

    async def close(self) -> None:
        self._closed = True
        self._activity_open = False
        self._cancel_reply_watchdog()
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
        if self._session_cm is not None:
            try:
                await self._session_cm.__aexit__(None, None, None)
            except Exception:
                pass
        self._session_cm = None
        self._session = None


class GeminiLiveEngine(VoiceEngine):
    """Gemini 3.8 Live API engine helper + connection tester + one-shot fallback."""

    name = "gemini_live"

    def __init__(
        self,
        get_settings,
        profile_mgr: ProfileManager | None = None,
        get_memory_block=None,
        get_telemetry_block=None,
        get_affection_block=None,
        model_mgr: ModelProfileManager | None = None,
    ) -> None:
        self._get_settings = get_settings
        self._profile_mgr = profile_mgr
        self._get_memory_block = get_memory_block
        self._get_telemetry_block = get_telemetry_block
        self._get_affection_block = get_affection_block
        self._model_mgr = model_mgr

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def create_session(self, callbacks: EngineCallbacks, on_turn_finished) -> GeminiLiveSession:
        return GeminiLiveSession(
            self._get_settings,
            self._profile_mgr,
            callbacks,
            on_turn_finished,
            get_memory_block=self._get_memory_block,
            get_telemetry_block=self._get_telemetry_block,
            get_affection_block=self._get_affection_block,
            model_mgr=self._model_mgr,
        )

    async def test_connection(
        self,
        *,
        api_key: str | None = None,
        live_model: str | None = None,
        voice_name: str | None = None,
        profile_name: str = "Gemini",
    ) -> dict[str, Any]:
        s = self.settings
        eff_key = (api_key or "").strip() or s.gemini_api_key.strip()
        eff_model = (s.gemini_live_model if live_model is None else live_model).strip()
        if not eff_model:
            return {"ok": False, "live_model": "", "error": missing_model_message(profile_name)}
        if not eff_key:
            return {"ok": False, "error": tr("尚未設定 Gemini API Key")}
        key_in_use.set(eff_key)
        try:
            genai, types = _import_genai()
            client = genai.Client(
                api_key=eff_key,
                http_options={"api_version": "v1beta"},
            )
            config = types.LiveConnectConfig(response_modalities=[types.Modality.AUDIO])
            async with client.aio.live.connect(model=eff_model, config=config):
                pass
            prof = self._profile_mgr.active_profile if self._profile_mgr else None
            voice = (voice_name or "").strip() or (prof.gemini_voice_name if prof else s.gemini_voice_name)
            return {
                "ok": True,
                "live_model": eff_model,
                "voice": voice,
            }
        except Exception as exc:
            code = int(getattr(exc, "code", None) or getattr(exc, "status_code", None) or 0)
            msg_str = str(exc)
            if code in (400, 404, 422) or classify_llm_http_error(404, msg_str, content_type="application/json", model=eff_model) == "model_not_found":
                return {
                    "ok": False,
                    "live_model": eff_model,
                    "error": format_llm_http_error(code or 404, msg_str, content_type="application/json", model=eff_model),
                }
            return {
                "ok": False,
                "live_model": eff_model,
                "error": sanitize_error_message(exc, strip_urls=True),
            }

    async def handle_audio_turn(
        self,
        pcm16_16k: bytes,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str, str]:
        done = asyncio.Event()
        result: dict[str, str] = {"user": "", "assistant": "", "emotion": "neutral"}

        async def _done(u: str, a: str, e: str) -> None:
            result["user"] = u
            result["assistant"] = a
            result["emotion"] = e
            done.set()

        session = self.create_session(callbacks, _done)
        try:
            await session.connect()
            await session.begin_audio_stream()
            chunk_size = 6400
            for i in range(0, len(pcm16_16k), chunk_size):
                await session.send_audio_chunk(pcm16_16k[i : i + chunk_size])
            await session.end_audio_stream()
            await asyncio.wait_for(done.wait(), timeout=30.0)
            return result["user"], result["assistant"], result["emotion"]
        finally:
            await session.close()

    async def handle_text_turn(
        self,
        user_text: str,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        done = asyncio.Event()
        result: dict[str, str] = {"assistant": "", "emotion": "neutral"}

        async def _done(u: str, a: str, e: str) -> None:
            result["assistant"] = a
            result["emotion"] = e
            done.set()

        session = self.create_session(callbacks, _done)
        try:
            await session.connect()
            await session.send_text(user_text)
            await asyncio.wait_for(done.wait(), timeout=30.0)
            return result["assistant"], result["emotion"]
        finally:
            await session.close()

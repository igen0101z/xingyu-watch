"""Meta Muse Bridge VoiceEngine — pure persona passthrough + Mac Studio Qwen3-ASR / Qwen3-TTS.

In bridge mode, Meta Muse owns the persona, long-term memory, and cloud tools.
WatchBot does NOT inject its own character system prompt, memory.db context, or
``[emotion]`` prompt directives into Muse; instead it:
1. Transcribes Galaxy Watch 8 microphone PCM via Mac Studio Qwen3-ASR.
2. Streams the user's message to the user's paired Meta Muse via ``MuseBridgeClient``.
3. Streams Muse's reply chunks directly into ``SentenceChunker`` -> Mac Studio
   Qwen3-TTS (using the active character's cloned voice or VoiceDesign) while
   driving the Watch 8 2.5D avatar expression via ``infer_emotion_from_text()``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from ..config import GatewaySettings
from ..lang import tr
from ..language_rules import for_muse
from ..languages import Speech, on_screen, speech_of
from ..model_profiles import ModelProfile, ModelProfileManager
from ..muse_bridge import MuseBridgeClient
from ..profiles import CharacterProfile, ProfileManager
from ..protocol import WATCH_OUTPUT_SAMPLE_RATE
from ..spoken import Reply
from ..storage import what_failed
from ..usage_billing import estimate_tokens_for_text
from ..web_search import strip_urls_for_speech
from .base import (
    BilingualLineChunker,
    EngineCallbacks,
    SentenceChunker,
    VoiceEngine,
    infer_emotion_from_text,
    strip_rp_artifacts,
)
from ..voice_service import VoiceService, format_service_error, voice_turn_scope
from .reply_pipeline import NO_ANSWER, PARTLY_SPOKEN, PCM_CHUNK_BYTES, LeftOut

logger = logging.getLogger("watchbot.muse_engine")

_MD_LINK_RE = re.compile(r"\[([^\]]{1,120})\]\(https?://[^)]+\)")
_MD_DECOR_RE = re.compile(r"(?:```[\s\S]*?```|`([^`]+)`|\*\*([^*]+)\*\*|__([^_]+)__|~~([^~]+)~~)")
_MD_HEADING_BULLET_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+|[-*•]\s+|\d+\.\s+)")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")


def clean_muse_text_for_speech(text: str) -> str:
    """Strip markdown decorations & URLs while keeping natural spoken punctuation."""
    if not text:
        return ""
    s = _MD_LINK_RE.sub(r"\1", text)
    s = _MD_DECOR_RE.sub(lambda m: m.group(1) or m.group(2) or m.group(3) or m.group(4) or "", s)
    s = _MD_HEADING_BULLET_RE.sub("", s)
    s = strip_rp_artifacts(s)
    s = strip_urls_for_speech(s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def build_muse_outbound_message(user_text: str, speech: Speech, before: Speech | None = None) -> str:
    """Attach a lightweight language-routing hint, unless the answer is to be in Chinese alone like the one `before`."""
    clean = (user_text or "").strip()
    hint = for_muse(speech, before)
    return f"{clean}\n\n{hint}" if clean and hint else clean


class MuseBridgeEngine(VoiceEngine):
    """VoiceEngine bridging Galaxy Watch 8 + Mac Qwen3-ASR/TTS directly to the user's Meta Muse."""

    name = "muse_bridge"

    def __init__(
        self,
        get_settings,
        voice_service: VoiceService,
        muse_client: MuseBridgeClient,
        profile_mgr: ProfileManager | None = None,
        model_mgr: ModelProfileManager | None = None,
    ) -> None:
        self._get_settings = get_settings
        self._voice = voice_service
        self._muse = muse_client
        self._profile_mgr = profile_mgr
        self._model_mgr = model_mgr
        self._last_speech: dict[str, Speech] = {}  # how the last answer of every character was asked for

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def _active_profile(self) -> CharacterProfile | None:
        return self._profile_mgr.active_profile if self._profile_mgr is not None else None

    def _active_model_profile(self, prof: CharacterProfile | None = None) -> ModelProfile | None:
        if self._model_mgr is None:
            return None
        target = prof if prof is not None else self._active_profile()
        return self._model_mgr.resolve_for_character(target)

    def _format_display(self, text: str, so_far: str = "") -> str:
        return on_screen(self.settings, text, so_far) if text else ""

    async def _run_muse_turn(
        self,
        user_text: str,
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        s = self.settings
        prof = self._active_profile()
        mp = self._active_model_profile(prof)

        session_id = (getattr(mp, "muse_session_id", "") or "").strip() if mp is not None else ""
        wearable_hint = bool(getattr(mp, "muse_wearable_hint", True)) if mp is not None else True
        max_spoken = mp.muse_max_spoken_sentences if mp is not None else 5  # 0: all of them

        speech = speech_of(prof, s)
        prof_key = prof.id if prof is not None else "__default__"
        outbound_text = build_muse_outbound_message(user_text, speech, self._last_speech.get(prof_key))
        # Muse writes what it likes in Chinese mode, and a sentence with kana is then read in Japanese
        sentence_lang = speech.say if speech.say != "zh" else None

        sentence_queue: asyncio.Queue[tuple[str, str, str | None] | None] = asyncio.Queue()
        audio_started = False
        tts_errors: list[str] = []
        left_out = LeftOut(speech)
        t_start = time.perf_counter()
        ttft_sec: float | None = None
        first_audio_sec: float | None = None

        async def tts_worker() -> None:
            nonlocal audio_started, first_audio_sec
            with voice_turn_scope():
                try:
                    while True:
                        item = await sentence_queue.get()
                        if item is None:
                            break
                        tts_sent, cue_sub, lang_override = item
                        eff_lang = lang_override if lang_override is not None else ("ja" if _KANA_RE.search(tts_sent) else None)
                        try:
                            pcm_data = await self._voice.synthesize_sentence(
                                tts_sent,
                                profile=prof,
                                language_override=eff_lang,
                            )
                        except Exception as exc:
                            logger.warning("TTS synthesis failed (Muse Bridge): %s", what_failed(exc))
                            tts_errors.append(format_service_error(exc, kind="voice"))
                            pcm_data = b""
                        if not pcm_data:
                            shown = left_out.without_sound(tts_sent, cue_sub, tts_errors)
                            if shown and audio_started and callbacks.on_audio_cue is not None:
                                await callbacks.on_audio_cue(shown)  # the watch shows what comes with a cue
                            continue
                        if not audio_started:
                            audio_started = True
                            first_audio_sec = time.perf_counter() - t_start
                            await callbacks.on_status("speaking")
                            await callbacks.on_audio_start(WATCH_OUTPUT_SAMPLE_RATE)
                        if callbacks.on_audio_cue is not None:
                            await callbacks.on_audio_cue(left_out.with_the_next(cue_sub))
                        for offset in range(0, len(pcm_data), PCM_CHUNK_BYTES):
                            await callbacks.on_audio_chunk(pcm_data[offset : offset + PCM_CHUNK_BYTES])
                            await asyncio.sleep(0)
                finally:
                    if audio_started:
                        await callbacks.on_audio_end()

        worker_task = asyncio.create_task(tts_worker())
        min_chunk_chars = max(4, int(s.omlx_tts_min_chunk_chars))
        chunker = SentenceChunker(
            first_chunk_min_chars=min_chunk_chars,
            normal_min_chars=max(min_chunk_chars + 6, 16),
            english=speech.say == "en",
        )
        bilingual_chunker = BilingualLineChunker(min_pair_chars=min_chunk_chars, speech=speech)
        streamed_parts: list[str] = []  # as Muse wrote them
        bilingual_pairs: list[tuple[str, str]] = []
        spoken_count = 0
        first_subtitle = True
        emitted_emotion: str | None = None

        def _shown(text: str) -> str:
            return text if speech.say == "ja" else self._format_display(text, "".join(streamed_parts))

        async def _enqueue_sentence(raw_sent: str, *, lang_override: str | None = None) -> None:
            nonlocal spoken_count
            if max_spoken > 0 and spoken_count >= max_spoken:
                return
            speech_clean = clean_muse_text_for_speech(raw_sent)
            if not speech_clean:
                return
            shown = _shown(speech_clean)
            spoken_count += 1
            await sentence_queue.put((shown, shown, lang_override))

        async def _enqueue_bilingual_pairs(pairs: list[tuple[str, str]]) -> None:
            nonlocal spoken_count, first_subtitle, emitted_emotion
            for jp_raw, zh_raw in pairs:
                jp_clean = clean_muse_text_for_speech(jp_raw)
                zh_clean = clean_muse_text_for_speech(zh_raw)
                if not jp_clean and not zh_clean:
                    continue
                if not jp_clean:
                    jp_clean = zh_clean
                if speech.say == "zh":
                    jp_clean, zh_clean = self._format_display(jp_clean), "" if zh_clean == jp_clean else zh_clean
                zh_disp = self._format_display(zh_clean) if (zh_clean and zh_clean != jp_clean) else jp_clean
                bilingual_pairs.append((jp_clean, zh_disp))
                if emitted_emotion is None:
                    cand = infer_emotion_from_text(f"{jp_clean} {zh_disp}")
                    if cand != "neutral":
                        emitted_emotion = cand
                        await callbacks.on_emotion(cand)
                await callbacks.on_subtitle(zh_disp, False, False)
                first_subtitle = False
                if max_spoken == 0 or spoken_count < max_spoken:
                    spoken_count += 1
                    tts_lang = "ja" if _KANA_RE.search(jp_clean) else "en" if speech.say == "en" else None
                    await sentence_queue.put((jp_clean, zh_disp, tts_lang))

        async def _on_delta(delta: str) -> None:
            nonlocal ttft_sec, first_subtitle, emitted_emotion
            if not delta:
                return
            if ttft_sec is None:
                ttft_sec = time.perf_counter() - t_start
            streamed_parts.append(delta)
            if speech.translated:
                pairs = bilingual_chunker.feed(delta)
                if pairs:
                    await _enqueue_bilingual_pairs(pairs)
                return
            await callbacks.on_subtitle(_shown(delta), not first_subtitle, False)
            first_subtitle = False
            if emitted_emotion is None:
                cand = infer_emotion_from_text(_shown("".join(streamed_parts)))
                if cand != "neutral":
                    emitted_emotion = cand
                    await callbacks.on_emotion(cand)
            for sent in chunker.feed(delta):
                await _enqueue_sentence(sent, lang_override=sentence_lang)

        def _used(text: str) -> dict[str, Any]:
            return {
                "model_profile_id": mp.id,
                "provider": "muse_bridge",
                "model": self._muse.status_dict().get("muse_name") or "Meta Muse",
                "input_tokens": estimate_tokens_for_text(user_text),
                "output_tokens": estimate_tokens_for_text(text),
                "search_calls": 0,
                "cost_usd": 0.0,
                "estimated": True,
            }

        counted = False
        try:
            await callbacks.on_status("thinking")
            final_raw = await self._muse.stream_chat_turn(
                outbound_text,
                session_id=session_id,
                wearable_hint=wearable_hint,
                on_delta=_on_delta,
            )
            self._last_speech[prof_key] = speech

            if speech.translated:
                rem_pairs = bilingual_chunker.flush()
                if rem_pairs:
                    await _enqueue_bilingual_pairs(rem_pairs)
                if not bilingual_pairs and final_raw:
                    fb_bi = BilingualLineChunker(min_pair_chars=min_chunk_chars, speech=speech)
                    fb_pairs = fb_bi.feed(final_raw)
                    fb_pairs.extend(fb_bi.flush())
                    if fb_pairs:
                        await _enqueue_bilingual_pairs(fb_pairs)
                full_text = Reply.in_two(bilingual_pairs, speech.said_in, speech.show, said=spoken_count)
                watch_final = " ".join(zh for _, zh in bilingual_pairs).strip() or full_text
            else:
                rem = chunker.flush()
                if rem:
                    await _enqueue_sentence(rem, lang_override=sentence_lang)
                streamed_joined = _shown("".join(streamed_parts)).strip()
                formatted_raw = (final_raw if speech.say == "ja" else self._format_display(final_raw)).strip() if final_raw else ""
                full_text = formatted_raw or streamed_joined
                full_text = Reply(full_text, say_lang=speech.said_in)
                if not streamed_joined and full_text:
                    await callbacks.on_subtitle(full_text, False, False)
                    fallback_chunker = SentenceChunker(
                        first_chunk_min_chars=min_chunk_chars,
                        normal_min_chars=max(min_chunk_chars + 6, 16),
                        english=speech.say == "en",
                    )
                    for sent in fallback_chunker.feed(full_text):
                        await _enqueue_sentence(sent, lang_override=sentence_lang)
                    if rem_fb := fallback_chunker.flush():
                        await _enqueue_sentence(rem_fb, lang_override=sentence_lang)
                watch_final = full_text

            final_emotion = emitted_emotion or infer_emotion_from_text(full_text)
            if full_text and callbacks.on_answer is not None:  # before it is sent: a page that does not read holds that up
                await callbacks.on_answer(full_text, final_emotion)
            if callbacks.on_usage is not None and mp is not None:
                counted = True
                await callbacks.on_usage(_used(full_text))
            await callbacks.on_emotion(final_emotion)
            await callbacks.on_subtitle(watch_final, False, True)

            await sentence_queue.put(None)
            await worker_task

            if not watch_final:
                await callbacks.on_error(tr(NO_ANSWER))
            if not audio_started and watch_final and callbacks.on_watch_fallback_subtitle is not None:
                await callbacks.on_watch_fallback_subtitle(watch_final)
            if tts_errors and not audio_started:
                err_msg = f"{tr('語音合成失敗（仍已顯示字幕）：')}{tts_errors[0]}"
                if watch_final and callbacks.on_tts_error is not None:
                    await callbacks.on_tts_error(err_msg)
                else:
                    await callbacks.on_error(err_msg)
            elif left_out.any:
                await (callbacks.on_tts_error or callbacks.on_error)(tr(PARTLY_SPOKEN, reason=tts_errors[0]))

            logger.info(
                "Muse Bridge [%s] done | session=%s wearable=%s spoken=%d ttft=%.2fs first_audio=%s total=%.2fs",
                self._muse.status_dict().get("muse_name") or "Muse",
                session_id or "main",
                wearable_hint,
                spoken_count,
                ttft_sec or 0.0,
                f"{first_audio_sec:.2f}s" if first_audio_sec is not None else "n/a",
                time.perf_counter() - t_start,
            )
            await callbacks.on_status("idle")
            return full_text, final_emotion
        except asyncio.CancelledError:
            worker_task.cancel()
            if streamed_parts and not counted and callbacks.on_usage is not None and mp is not None:  # not waited for, as in `ReplyPipeline`
                asyncio.create_task(callbacks.on_usage(_used("".join(streamed_parts))))
            raise
        except Exception:
            await sentence_queue.put(None)
            worker_task.cancel()
            raise

    async def handle_audio_turn(
        self,
        pcm16_16k: bytes,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str, str]:
        await callbacks.on_status("thinking")
        prof = self._active_profile()
        user_text = await self._voice.transcribe(pcm16_16k, profile=prof)
        if not user_text:
            await callbacks.on_status("idle")
            return "", "", "neutral"
        await callbacks.on_user_transcript(user_text, True)
        # Pure bridge mode: Meta Muse keeps its own chat history & memory; send only current utterance.
        assistant_text, emotion = await self._run_muse_turn(user_text, callbacks)
        return user_text, assistant_text, emotion

    async def handle_text_turn(
        self,
        user_text: str,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        return await self._run_muse_turn(user_text, callbacks)

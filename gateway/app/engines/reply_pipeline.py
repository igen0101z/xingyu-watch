from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..lang import tr
from ..languages import Speech, language_of
from ..profiles import CharacterProfile
from ..protocol import WATCH_OUTPUT_SAMPLE_RATE
from ..spoken import Reply, same
from ..storage import what_failed
from ..voice_service import format_service_error, voice_turn_scope
from .base import (
    BilingualLineChunker,
    EmotionParser,
    EngineCallbacks,
    SentenceChunker,
    StreamingRepetitionGuard,
    StreamingThinkFilter,
    infer_emotion_from_text,
    last_end,
    only_actions,
    strip_rp_artifacts,
)

PCM_CHUNK_BYTES = 4800  # 100ms of 24kHz 16-bit mono PCM

FALLBACKS = {
    "ja": "あっ、すみません……少しぼーっとしてしまいました。",
    "zh": "啊、抱歉……剛才稍微分神了一下，可以再說一次嗎？",
    "en": "Oh, sorry… my mind wandered for a moment. Could you say that again?",
}
REASONING_ONLY_NOTICE_ZH = "模型將輸出額度全部用於思考，沒有產生回答。請關閉深度思考，或提高回答長度上限。"

TRUNCATION_STOP_REASONS = frozenset(
    {
        "max_tokens",  # Anthropic Messages API
        "length",  # OpenAI / DeepSeek / Zhipu / oMLX Chat Completions API
        "max_output_tokens",  # xAI / OpenAI Responses API incomplete_details.reason
        "incomplete",  # Gemini Interactions API / Responses incomplete fallback
        "budget_exceeded",  # Gemini Interactions API token budget cap
    }
)

_LAST_SENTENCE_END_RE = re.compile(r"^(.*[。！？!?][」』\"'）)]*)\s*(.*)$", re.DOTALL)


def is_length_truncated(stop_reason: str) -> bool:
    """Return True when the provider stopped generation because it hit the output token limit."""
    return (stop_reason or "").strip().lower() in TRUNCATION_STOP_REASONS


_KNOWN_STOP_REASONS = TRUNCATION_STOP_REASONS | {
    "stop", "end_turn", "stop_sequence", "eos", "completed", "tool_calls", "function_call", "tool_use", "pause_turn", "requires_action",
    "content_filter", "refusal", "sensitive", "model_length", "model_context_window_exceeded",
}  # fmt: skip


def reason_for_log(stop_reason: str) -> str:
    """Services write there what they like, also what was said to them, and logs are kept (C-52)."""
    reason = (stop_reason or "").strip().lower()
    return reason if reason in _KNOWN_STOP_REASONS else "other" if reason else "none"


def _split_complete_sentence_prefix(text: str) -> tuple[str, str]:
    """Split `text` into `(complete_prefix_ending_with_punctuation, trailing_unfinished_fragment)`."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "", ""
    if language_of(cleaned) == "en":
        end = last_end(cleaned)
        return cleaned[:end].strip(), cleaned[end:].strip()
    m = _LAST_SENTENCE_END_RE.match(cleaned)
    if not m:
        return "", cleaned
    return m.group(1).strip(), (m.group(2) or "").strip()


def _has_sentence_ending(text: str) -> bool:
    complete, trailing = _split_complete_sentence_prefix(text)
    return bool(complete) and not trailing


_default_logger = logging.getLogger("watchbot.pipeline")


@dataclass(frozen=True)
class ReplyPipelineResult:
    """Summary returned by `ReplyPipeline.finish()` for engine logging and turn return values."""

    full_text: str
    watch_final: str
    final_emotion: str
    repetition_tripped: bool
    audio_started: bool
    ttft_sec: float | None
    first_audio_sec: float | None
    stop_reason: str


class ReplyPipeline:
    """Shared streaming reply pipeline used by oMLX, OpenAI-compat, Anthropic, and Hybrid engines.

    Owns the full text -> emotion -> sentence/bilingual chunking -> background TTS worker ->
    watch/web subtitle & audio callback lifecycle so every engine only handles API transport,
    token extraction, and tool calling.
    """

    def __init__(
        self,
        *,
        callbacks: EngineCallbacks,
        synthesize_sentence: Callable[..., Awaitable[bytes]],
        profile: CharacterProfile | None,
        speech: Speech,
        to_display: Callable[[str, str], str],
        min_chunk_chars: int = 8,
        normal_min_chars: int | None = None,
        use_think_filter: bool = True,
        engine_label: str = "LLM",
        repetition_fallback_text: str | None = None,
        repetition_fallback_bilingual: tuple[str, str] | None = None,
        strip_final_text: bool = True,
        logger_obj: logging.Logger | None = None,
    ) -> None:
        self._callbacks = callbacks
        self._synthesize_sentence = synthesize_sentence
        self._profile = profile
        self._speech = speech
        self._bilingual_sub = speech.translated
        self._to_display = to_display
        self._use_think_filter = use_think_filter
        self._engine_label = engine_label
        self._repetition_fallback_text = (
            repetition_fallback_text
            if repetition_fallback_text is not None
            else FALLBACKS[speech.say]
        )
        self._repetition_fallback_bilingual = (
            repetition_fallback_bilingual
            if repetition_fallback_bilingual is not None
            else (FALLBACKS[speech.say], FALLBACKS.get(speech.reads, ""))
        )
        self._strip_final_text = strip_final_text
        self._logger = logger_obj or _default_logger

        first_min = max(4, int(min_chunk_chars))
        eff_normal_min = normal_min_chars if normal_min_chars is not None else max(14, first_min + 8)
        self._think_filter = StreamingThinkFilter()
        self._emotion_parser = EmotionParser()
        self._rep_guard = StreamingRepetitionGuard.for_speech(speech)
        self._chunker = SentenceChunker(first_chunk_min_chars=first_min, normal_min_chars=eff_normal_min, english=speech.say == "en")
        self._bilingual_chunker = BilingualLineChunker(min_pair_chars=first_min, speech=speech)

        self._sentence_queue: asyncio.Queue[tuple[int, str, str] | None] = asyncio.Queue()
        self._tts_gen: int = 0
        self._audio_started: bool = False
        self._tts_errors: list[str] = []
        self._worker_task: asyncio.Task[None] | None = None
        self._finished: bool = False

        self._written = ""  # all the Chinese so far as the model wrote it: tells whether it writes Simplified
        self._full_text_parts: list[str] = []  # as the model wrote them
        self._emitted_sentences: list[str] = []
        self._bilingual_pairs: list[tuple[str, str]] = []
        self._emitted_emotion: str | None = None
        self._first_subtitle: bool = True
        self._repetition_tripped: bool = False
        self._saw_hidden_reasoning: bool = False

        self._t_start: float = time.perf_counter()
        self._ttft_sec: float | None = None
        self._first_audio_sec: float | None = None

    @property
    def repetition_tripped(self) -> bool:
        return self._repetition_tripped

    @property
    def repetition_reason(self) -> str:
        return self._rep_guard.reason

    @property
    def ttft_sec(self) -> float | None:
        return self._ttft_sec

    @property
    def first_audio_sec(self) -> float | None:
        return self._first_audio_sec

    @property
    def audio_started(self) -> bool:
        return self._audio_started

    @property
    def start_time(self) -> float:
        return self._t_start

    def mark_reasoning_seen(self) -> None:
        """Record that the model emitted reasoning/thinking tokens (e.g. reasoning_content)."""
        self._saw_hidden_reasoning = True

    def start(self) -> None:
        if self._worker_task is None:
            self._t_start = time.perf_counter()
            self._worker_task = asyncio.create_task(self._tts_worker())

    async def __aenter__(self) -> ReplyPipeline:
        self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._worker_task is None or self._finished:
            return
        if exc_type is asyncio.CancelledError:
            self._worker_task.cancel()
            return
        if exc_type is not None:
            await self._sentence_queue.put(None)
            self._worker_task.cancel()
            return
        # Clean exit if caller left the context without calling finish()
        await self._sentence_queue.put(None)
        self._worker_task.cancel()

    async def _tts_worker(self) -> None:
        with voice_turn_scope():
            try:
                while True:
                    item = await self._sentence_queue.get()
                    if item is None:
                        break
                    item_gen, tts_sent, cue_sub = item
                    if item_gen != self._tts_gen:
                        continue
                    try:
                        pcm_data = await self._synthesize_sentence(
                            tts_sent,
                            profile=self._profile,
                            language_override=self._speech.say,
                        )
                    except Exception as exc:
                        self._logger.warning("%s TTS failed: %s", self._engine_label, what_failed(exc))
                        self._tts_errors.append(format_service_error(exc, kind="voice"))
                        continue
                    if item_gen != self._tts_gen:
                        continue
                    if not pcm_data:
                        if self._audio_started and self._callbacks.on_audio_cue is not None and only_actions(tts_sent):
                            await self._callbacks.on_audio_cue(cue_sub)  # the watch shows what comes with a cue
                        continue
                    if not self._audio_started:
                        self._audio_started = True
                        self._first_audio_sec = time.perf_counter() - self._t_start
                        await self._callbacks.on_status("speaking")
                        await self._callbacks.on_audio_start(WATCH_OUTPUT_SAMPLE_RATE)
                    if self._callbacks.on_audio_cue is not None:
                        await self._callbacks.on_audio_cue(cue_sub)
                    for offset in range(0, len(pcm_data), PCM_CHUNK_BYTES):
                        await self._callbacks.on_audio_chunk(pcm_data[offset : offset + PCM_CHUNK_BYTES])
                        await asyncio.sleep(0)
            finally:
                if self._audio_started:
                    await self._callbacks.on_audio_end()

    def _shown(self, text: str) -> str:
        return text if self._speech.say == "ja" else self._to_display(text, self._written)

    async def _enqueue_sentence(self, sent: str) -> None:
        self._emitted_sentences.append(sent)
        shown = self._shown(sent)
        await self._sentence_queue.put((self._tts_gen, shown, shown))

    async def _enqueue_bilingual_pairs(self, pairs: list[tuple[str, str]]) -> None:
        for jp_sent, zh_sent in pairs:
            self._written += jp_sent if self._speech.say == "zh" else zh_sent
            jp_sent, zh_sent = self._shown(jp_sent), self._to_display(zh_sent, self._written) if zh_sent != jp_sent else ""
            zh_disp = zh_sent or jp_sent
            self._bilingual_pairs.append((jp_sent, zh_disp))
            await self._sentence_queue.put((self._tts_gen, jp_sent, zh_disp))
            await self._callbacks.on_subtitle(zh_disp, False, False)
            self._first_subtitle = False

    async def _emit_clean(self, clean: str) -> None:
        if not clean:
            return
        if self._bilingual_sub:
            pairs = self._bilingual_chunker.feed(clean)
            if pairs:
                await self._enqueue_bilingual_pairs(pairs)
            return
        self._written += clean
        self._full_text_parts.append(clean)
        await self._callbacks.on_subtitle(self._shown(clean), not self._first_subtitle, False)
        self._first_subtitle = False
        for sent in self._chunker.feed(clean):
            await self._enqueue_sentence(sent)

    async def feed(self, token: str) -> bool:
        """Feed one streamed text delta.

        Returns True to keep streaming, or False when the repetition circuit breaker trips.
        """
        if self._repetition_tripped:
            return False
        if not token:
            return True
        if self._ttft_sec is None:
            self._ttft_sec = time.perf_counter() - self._t_start
        visible = self._think_filter.feed(token) if self._use_think_filter else token
        if not visible:
            return True
        if self._rep_guard.feed(visible):
            self._logger.warning(
                "Repetition circuit breaker tripped (%s); aborting %s stream.",
                self._rep_guard.reason,
                self._engine_label,
            )
            self._repetition_tripped = True
            return False
        clean, emo = self._emotion_parser.feed(visible)
        if emo and emo != self._emitted_emotion:
            self._emitted_emotion = emo
            await self._callbacks.on_emotion(emo)
        await self._emit_clean(clean)
        return True

    async def reset_for_tool_round(self, *, clear_buffers: bool = True) -> None:
        """Reset stream parsers (and optionally clear pre-tool audio/subtitle buffers) before another tool round."""
        if clear_buffers:
            self._tts_gen += 1
            while not self._sentence_queue.empty():
                try:
                    self._sentence_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            if self._full_text_parts or self._bilingual_pairs or self._emitted_sentences:
                self._full_text_parts.clear()
                self._emitted_sentences.clear()
                self._bilingual_pairs.clear()
                if self._audio_started:
                    self._audio_started = False
                    await self._callbacks.on_clear_audio()
            self._bilingual_chunker.discard_pending()
            self._chunker.discard_pending()
            self._emitted_emotion = None
            self._first_subtitle = True
        self._think_filter = StreamingThinkFilter()
        self._emotion_parser = EmotionParser()
        self._rep_guard = StreamingRepetitionGuard.for_speech(self._speech)
        self._saw_hidden_reasoning = False

    async def finish(
        self,
        *,
        stop_reason: str = "",
        usage_builder: Callable[[str], dict[str, Any]] | None = None,
    ) -> ReplyPipelineResult:
        """Flush buffered text, await TTS drain, emit final callbacks & usage, and transition to idle."""
        if self._worker_task is None:
            self.start()

        truncated = (not self._repetition_tripped) and is_length_truncated(stop_reason)
        truncated_discarded = False

        if self._repetition_tripped:
            self._bilingual_chunker.discard_pending()
            self._chunker.discard_pending()
        else:
            if self._use_think_filter:
                tail = self._think_filter.flush()
                if tail:
                    clean_tail, emo_tail = self._emotion_parser.feed(tail)
                    if emo_tail and emo_tail != self._emitted_emotion:
                        self._emitted_emotion = emo_tail
                        await self._callbacks.on_emotion(emo_tail)
                    await self._emit_clean(clean_tail)

            ep_tail = self._emotion_parser.flush()
            if ep_tail:
                await self._emit_clean(ep_tail)

            if self._bilingual_sub:
                rem_pairs = self._bilingual_chunker.flush()
                if rem_pairs:
                    if truncated:
                        kept_pairs: list[tuple[str, str]] = []
                        for jp_s, zh_s in rem_pairs:
                            # after lines with a translation, one without was cut off before it
                            alone = same(jp_s, zh_s) and any(not same(a, b) for a, b in (*self._bilingual_pairs, *kept_pairs))
                            if _has_sentence_ending(jp_s) and _has_sentence_ending(zh_s) and not alone:
                                kept_pairs.append((jp_s, zh_s))
                            else:
                                truncated_discarded = True
                                self._logger.warning(
                                    "Reply truncated (%s, stop_reason=%s); discarding an unfinished bilingual line.",
                                    self._engine_label,
                                    stop_reason,
                                )
                        if kept_pairs:
                            await self._enqueue_bilingual_pairs(kept_pairs)
                    else:
                        await self._enqueue_bilingual_pairs(rem_pairs)
            else:
                rem = self._chunker.flush()
                if rem:
                    if truncated:
                        complete_prefix, unfinished_tail = _split_complete_sentence_prefix(rem)
                        if complete_prefix:
                            await self._enqueue_sentence(complete_prefix)
                        if unfinished_tail:
                            truncated_discarded = True
                            self._logger.warning(
                                "Reply truncated (%s, stop_reason=%s); discarding the unfinished end (%d characters).",
                                self._engine_label,
                                stop_reason,
                                len(unfinished_tail),
                            )
                    else:
                        await self._enqueue_sentence(rem)

        reasoning_only = False
        has_hidden_reasoning = self._saw_hidden_reasoning or self._think_filter.had_think_content
        need_empty_fallback = self._repetition_tripped or truncated
        if self._bilingual_sub:
            if not self._bilingual_pairs and has_hidden_reasoning and not self._repetition_tripped:
                reasoning_only = True
                self._logger.warning(
                    "Reply contained only reasoning/thinking tokens with no visible output (%s, stop_reason=%s); "
                    "try disabling thinking or increasing max_tokens.",
                    self._engine_label,
                    reason_for_log(stop_reason),
                )
            elif (
                need_empty_fallback
                and not self._bilingual_pairs
                and self._repetition_fallback_bilingual
            ):
                if truncated:
                    self._logger.warning(
                        "Reply truncated (%s, stop_reason=%s) before any complete bilingual line; using fallback.",
                        self._engine_label,
                        stop_reason,
                    )
                await self._enqueue_bilingual_pairs([self._repetition_fallback_bilingual])
            full_text = Reply.in_two(self._bilingual_pairs, self._speech.said_in, self._speech.show)
            watch_final = " ".join(zh for _, zh in self._bilingual_pairs).strip() or full_text
            if reasoning_only and not watch_final:
                watch_final = tr(REASONING_ONLY_NOTICE_ZH)
        else:
            if not self._repetition_tripped and not truncated_discarded:
                raw_joined = strip_rp_artifacts("".join(self._full_text_parts))
                if self._strip_final_text:
                    raw_joined = raw_joined.strip()
            else:
                raw_joined = strip_rp_artifacts((" " if self._speech.say == "en" else "").join(self._emitted_sentences))
                if self._strip_final_text:
                    raw_joined = raw_joined.strip()
            if not raw_joined and has_hidden_reasoning and not self._repetition_tripped:
                reasoning_only = True
                self._logger.warning(
                    "Reply contained only reasoning/thinking tokens with no visible output (%s, stop_reason=%s); "
                    "try disabling thinking or increasing max_tokens.",
                    self._engine_label,
                    reason_for_log(stop_reason),
                )
            elif need_empty_fallback and not raw_joined and self._repetition_fallback_text:
                if truncated:
                    self._logger.warning(
                        "Reply truncated (%s, stop_reason=%s) before any complete sentence; using fallback.",
                        self._engine_label,
                        stop_reason,
                    )
                raw_joined = self._repetition_fallback_text
                await self._sentence_queue.put((self._tts_gen, raw_joined, raw_joined))
            full_text = self._shown(raw_joined)
            full_text = Reply(full_text, say_lang=self._speech.said_in)
            watch_final = full_text or (tr(REASONING_ONLY_NOTICE_ZH) if reasoning_only else "")

        final_emotion = self._emitted_emotion or infer_emotion_from_text(full_text)
        if self._emitted_emotion is None:
            await self._callbacks.on_emotion(final_emotion)
        await self._callbacks.on_subtitle(watch_final, False, True)

        await self._sentence_queue.put(None)
        assert self._worker_task is not None
        await self._worker_task
        self._finished = True

        if reasoning_only:
            await self._callbacks.on_error(tr(REASONING_ONLY_NOTICE_ZH))
        if not self._audio_started and watch_final and self._callbacks.on_watch_fallback_subtitle is not None:
            await self._callbacks.on_watch_fallback_subtitle(watch_final)
        if self._tts_errors and not self._audio_started:
            err_msg = f"{tr('語音合成失敗（仍已顯示字幕）：')}{self._tts_errors[0]}"
            if watch_final and self._callbacks.on_tts_error is not None:
                await self._callbacks.on_tts_error(err_msg)
            else:
                await self._callbacks.on_error(err_msg)

        if usage_builder is not None and self._callbacks.on_usage is not None:
            await self._callbacks.on_usage(usage_builder(full_text))

        await self._callbacks.on_status("idle")
        return ReplyPipelineResult(
            full_text=full_text,
            watch_final=watch_final,
            final_emotion=final_emotion,
            repetition_tripped=self._repetition_tripped,
            audio_started=self._audio_started,
            ttft_sec=self._ttft_sec,
            first_audio_sec=self._first_audio_sec,
            stop_reason=stop_reason,
        )

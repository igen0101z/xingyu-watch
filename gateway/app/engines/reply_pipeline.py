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
    CLAUSE_END_CHARS,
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
NO_ANSWER = "模型沒有回答，請再試一次"
NOT_ALLOWED = "因內容限制，模型沒有回答"
NOT_ALLOWED_TO_FINISH = "因內容限制，模型的回答不完整"
TOO_LONG_TO_FINISH = "回答已達長度上限，內容不完整"
TOOL_NOT_RUN = "回答已達長度上限，工具沒有執行"
TOO_LONG = "回答已達長度上限，沒有完整的內容。請提高回答長度上限。"
PARTLY_SPOKEN = "部分內容沒有播放語音：{reason}"

TRUNCATION_STOP_REASONS = frozenset(
    {
        "max_tokens",  # Anthropic Messages API
        "length",  # OpenAI / DeepSeek / Zhipu / oMLX Chat Completions API
        "max_output_tokens",  # xAI / OpenAI Responses API incomplete_details.reason
        "incomplete",  # Gemini Interactions API / Responses incomplete fallback
        "budget_exceeded",  # Gemini Interactions API token budget cap
        "model_context_window_exceeded",  # Anthropic Messages API
        "model_length",  # Mistral
    }
)

_LAST_SENTENCE_END_RE = re.compile(r"^(.*[。！？!?][」』\"'）)]*)\s*(.*)$", re.DOTALL)


def is_length_truncated(stop_reason: str) -> bool:
    """Return True when the provider stopped generation because it hit the output token limit."""
    return (stop_reason or "").strip().lower() in TRUNCATION_STOP_REASONS


def conversation_is_full(stop_reason: str) -> bool:
    """That is a limit of the model. With a higher one for the answer it would end at the same place."""
    return (stop_reason or "").strip().lower() in ("model_context_window_exceeded", "model_length")


def blocked_by_gemini(code: Any) -> bool:
    """The Interactions API has no reason for the end that says so: what it does not allow is an error, before the answer or in the middle of it.

    With `recitation` it is the answer that resembles something. Google says to change the question all the same."""
    return str(code or "").strip().lower() in ("safety", "prohibited_content", "blocklist", "jailbreak", "recitation", "spii", "content_blocked")


def held_back(stop_reason: str) -> bool:
    """Whether the service did not let the model answer, or not to the end. Some add what for: `content_filter: SAFETY`.
    That can come behind the call of a tool as well. No tool is run then: Anthropic says so, and the next round would hide it."""
    return (stop_reason or "").strip().lower().startswith(("content_filter", "refusal", "sensitive"))


def no_tool_now(stop_reason: str) -> bool:
    """Without room for more, what a tool was asked for can be incomplete, even when it can be read."""
    return held_back(stop_reason) or is_length_truncated(stop_reason)


_KNOWN_STOP_REASONS = TRUNCATION_STOP_REASONS | {
    "stop", "end_turn", "stop_sequence", "eos", "completed", "tool_calls", "function_call", "tool_use", "pause_turn", "requires_action",
    "content_filter", "refusal", "sensitive",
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

CUE_ROOM = 160  # letters, or half as many Chinese characters. The watch cuts off the end of what is much longer


class LeftOut:
    """The sentences that could not be spoken.

    The watch shows only what comes with a cue, and not the first of two with no sound between them. So their words
    stay until the next sentence that is spoken, and are shown together with it if there is room for both."""

    def __init__(self, speech: Speech) -> None:
        self.any = False
        self._words: list[str] = []
        self._between = " " if speech.translated or speech.say == "en" else ""

    def without_sound(self, sent: str, cue: str, errors: list[str]) -> str:
        """What to show for a sentence that made no sound. Once a service was given up, it is silent without an error."""
        if only_actions(sent):
            return self._add(cue) if self._words else cue
        if not errors or not re.search(r"\w", sent):
            return ""
        self.any = True
        return self._add(cue)

    def with_the_next(self, cue: str) -> str:
        words, self._words = [*self._words, cue], []
        return self._between.join(words) if self._fits(words) else cue

    def _add(self, cue: str) -> str:
        self._words.append(cue)
        while len(self._words) > 1 and not self._fits(self._words):
            del self._words[0]
        return self._between.join(self._words)

    def _fits(self, words: list[str]) -> bool:
        return sum(1 if ch.isascii() else 2 for ch in self._between.join(words)) <= CUE_ROOM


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
        self._left_out = LeftOut(speech)
        self._worker_task: asyncio.Task[None] | None = None
        self._finished: bool = False
        # What the answer has used. The engine sets it when the service has taken the question: from then on it costs something,
        # also when somebody stops the answer. Gets the words, and `stopped` when the rest of them does not come
        self.usage_builder: Callable[..., dict[str, Any]] | None = None

        self._written = ""  # all the Chinese so far as the model wrote it: tells whether it writes Simplified
        self._full_text_parts: list[str] = []  # as the model wrote them
        self._before_a_tool: tuple[str, str | None] = ("", None)  # the last words there were before one, and the expression for them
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
            if self.usage_builder is not None and self._callbacks.on_usage is not None:
                used = self.usage_builder("".join(self._full_text_parts), stopped=True)
                asyncio.create_task(self._callbacks.on_usage(used))  # the next question does not wait until every page knows it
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
                        pcm_data = b""
                    if item_gen != self._tts_gen:
                        continue
                    if not pcm_data:
                        shown = self._left_out.without_sound(tts_sent, cue_sub, self._tts_errors)
                        if shown and self._audio_started and self._callbacks.on_audio_cue is not None:
                            await self._callbacks.on_audio_cue(shown)  # the watch shows what comes with a cue
                        continue
                    if not self._audio_started:
                        self._audio_started = True
                        self._first_audio_sec = time.perf_counter() - self._t_start
                        await self._callbacks.on_status("speaking")
                        if item_gen == self._tts_gen:
                            await self._callbacks.on_audio_start(WATCH_OUTPUT_SAMPLE_RATE)
                    # A tool can be wanted at any moment here. What came after `clear_audio` would still be heard, and the watch
                    # would wait for the end of it
                    if item_gen == self._tts_gen and self._callbacks.on_audio_cue is not None:
                        await self._callbacks.on_audio_cue(self._left_out.with_the_next(cue_sub))
                    for offset in range(0, len(pcm_data), PCM_CHUNK_BYTES):
                        if item_gen != self._tts_gen:
                            break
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
        self._full_text_parts.append(clean)
        if self._bilingual_sub:
            pairs = self._bilingual_chunker.feed(clean)
            if pairs:
                await self._enqueue_bilingual_pairs(pairs)
            return
        self._written += clean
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

    def _has_words(self) -> bool:
        """Since the last tool. An expression, a gesture or a blank is none."""
        return bool(strip_rp_artifacts("".join(self._full_text_parts)).strip())

    async def reset_for_tool_round(self, *, clear_buffers: bool = True) -> None:
        """Reset stream parsers (and optionally clear pre-tool audio/subtitle buffers) before another tool round."""
        if clear_buffers:
            if self._has_words():
                self._before_a_tool = "".join(self._full_text_parts), self._emitted_emotion
            self._tts_gen += 1
            self._left_out = LeftOut(self._speech)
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

    async def _flush_rest(self, truncated: bool, stop_reason: str) -> tuple[bool, str]:
        """Send what was still waiting for its end. Returns whether something unfinished was left out, and what of it still stands in the text."""
        discarded, unfinished_tail = False, ""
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
                            discarded = True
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
                        discarded = True
                        self._logger.warning(
                            "Reply truncated (%s, stop_reason=%s); discarding the unfinished end (%d characters).",
                            self._engine_label,
                            stop_reason,
                            len(unfinished_tail),
                        )
                else:
                    await self._enqueue_sentence(rem)
        return discarded, unfinished_tail

    async def _take_up_what_was_before_the_tool(self) -> str | None:
        """It had said what the tool does, and has nothing to add. Called no answer, it would be asked for again, and done twice."""
        said, emotion = self._before_a_tool
        self._full_text_parts.clear()
        self._bilingual_chunker.discard_pending()
        self._chunker.discard_pending()
        self._first_subtitle = True
        await self._emit_clean(said)
        return emotion

    async def finish(
        self,
        *,
        stop_reason: str = "",
        usage_builder: Callable[..., dict[str, Any]] | None = None,
        after_a_tool: bool = False,
        wanted_a_tool: bool = False,
    ) -> ReplyPipelineResult:
        """Flush buffered text, emit final callbacks & usage, await TTS drain, and transition to idle.

        The next question can end this at any moment while it is spoken. So what has to be known of an answer comes
        before that, and that it is there comes before it is sent: a page that does not read holds that up (C-61)."""
        if self._worker_task is None:
            self.start()
        self.usage_builder = usage_builder

        truncated = (not self._repetition_tripped) and is_length_truncated(stop_reason)
        truncated_discarded = too_long = only_before = False
        emotion_before: str | None = None
        unfinished_tail = ""
        if wanted_a_tool:
            too_long, truncated = truncated, False  # the call of the tool was cut off, and not the words before it
        not_done = too_long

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

            not_done = not_done and self._has_words()
            if self._before_a_tool[0] and not self._has_words() and not held_back(stop_reason):
                emotion_before = await self._take_up_what_was_before_the_tool()
                only_before = too_long = too_long or truncated  # not this was cut off, but what should have come after the tool
                truncated = False

            truncated_discarded, unfinished_tail = await self._flush_rest(truncated, stop_reason)
            if truncated_discarded and self._before_a_tool[0] and not self._emitted_sentences and not self._bilingual_pairs:
                emotion_before = await self._take_up_what_was_before_the_tool()  # only half a sentence came after the tool
                await self._flush_rest(False, stop_reason)
                only_before, too_long, truncated, truncated_discarded, unfinished_tail = True, True, False, False, ""

        reasoning_only = False
        has_hidden_reasoning = (self._saw_hidden_reasoning or self._think_filter.had_think_content) and not held_back(stop_reason)
        if not self._callbacks.asked and not truncated:  # it thought first, and then there was nothing to say
            has_hidden_reasoning = False
        if self._has_words() or too_long or conversation_is_full(stop_reason):  # it had begun to do something, or a higher limit would not help
            has_hidden_reasoning = False
        if self._bilingual_sub:
            if not self._bilingual_pairs and has_hidden_reasoning and not self._repetition_tripped:
                reasoning_only = True
                self._logger.warning(
                    "Reply contained only reasoning/thinking tokens with no visible output (%s, stop_reason=%s); "
                    "try disabling thinking or increasing max_tokens.",
                    self._engine_label,
                    reason_for_log(stop_reason),
                )
            elif self._repetition_tripped and not self._bilingual_pairs and self._repetition_fallback_bilingual:
                await self._enqueue_bilingual_pairs([self._repetition_fallback_bilingual])
            full_text = Reply.in_two(self._bilingual_pairs, self._speech.said_in, self._speech.show)
            watch_final = " ".join(zh for _, zh in self._bilingual_pairs).strip() or full_text
            if reasoning_only and not watch_final:
                watch_final = tr(REASONING_ONLY_NOTICE_ZH)
        else:
            raw_joined = strip_rp_artifacts("".join(self._full_text_parts))
            if unfinished_tail and raw_joined.rstrip().endswith(unfinished_tail):  # the sentences for the voice have no line breaks
                raw_joined = raw_joined.rstrip()[: -len(unfinished_tail)].rstrip()
            elif self._repetition_tripped or truncated_discarded:
                raw_joined = strip_rp_artifacts((" " if self._speech.say == "en" else "").join(self._emitted_sentences))
            if self._strip_final_text:
                raw_joined = raw_joined.strip()
            if not raw_joined.strip():  # only the space behind a gesture that was taken away
                raw_joined = ""
            if not raw_joined and has_hidden_reasoning and not self._repetition_tripped:
                reasoning_only = True
                self._logger.warning(
                    "Reply contained only reasoning/thinking tokens with no visible output (%s, stop_reason=%s); "
                    "try disabling thinking or increasing max_tokens.",
                    self._engine_label,
                    reason_for_log(stop_reason),
                )
            elif self._repetition_tripped and not raw_joined and self._repetition_fallback_text:
                raw_joined = self._repetition_fallback_text
                await self._sentence_queue.put((self._tts_gen, raw_joined, raw_joined))
            full_text = self._shown(raw_joined)
            full_text = Reply(full_text, say_lang=self._speech.said_in)
            watch_final = full_text or (tr(REASONING_ONLY_NOTICE_ZH) if reasoning_only else "")

        # with a comma at the end there was more to come as well
        too_long = too_long or truncated and (truncated_discarded or full_text.rstrip()[-1:] in CLAUSE_END_CHARS)
        final_emotion = self._emitted_emotion or emotion_before or infer_emotion_from_text(full_text)
        if held_back(stop_reason) and self._callbacks.on_refused is not None:
            await self._callbacks.on_refused(not after_a_tool)
        if full_text and self._callbacks.on_answer is not None:
            await self._callbacks.on_answer(full_text, final_emotion)
        if usage_builder is not None and self._callbacks.on_usage is not None:
            self.usage_builder = None  # only once, also when it is stopped from here on
            await self._callbacks.on_usage(usage_builder(full_text))
        if self._emitted_emotion is None:
            await self._callbacks.on_emotion(final_emotion)
        await self._callbacks.on_subtitle(watch_final, False, True)
        if watch_final and held_back(stop_reason):  # the watch shows what there is of the answer
            await (self._callbacks.on_tts_error or self._callbacks.on_error)(tr(NOT_ALLOWED_TO_FINISH))
        elif watch_final and not_done and self._callbacks.asked:  # the watch as well: "I have noted it down" is whole, and not true
            await self._callbacks.on_error(tr(TOOL_NOT_RUN))
        elif full_text and too_long and self._callbacks.asked:  # and with "I will have a look" it would wait for what was found
            await (self._callbacks.on_error if only_before else self._callbacks.on_tts_error or self._callbacks.on_error)(tr(TOO_LONG_TO_FINISH))

        await self._sentence_queue.put(None)
        assert self._worker_task is not None
        await self._worker_task
        self._finished = True

        if reasoning_only:
            await self._callbacks.on_error(tr(REASONING_ONLY_NOTICE_ZH))
        elif not watch_final and (self._callbacks.asked or held_back(stop_reason)):
            no_room = TOO_LONG_TO_FINISH if conversation_is_full(stop_reason) else TOO_LONG
            await self._callbacks.on_error(tr(NOT_ALLOWED if held_back(stop_reason) else no_room if truncated or too_long else NO_ANSWER))
        # with `reasoning_only` it is the notice that was just sent, not what the character says
        if not self._audio_started and watch_final and not reasoning_only and self._callbacks.on_watch_fallback_subtitle is not None:
            await self._callbacks.on_watch_fallback_subtitle(watch_final)
        if self._tts_errors and not self._audio_started:
            err_msg = f"{tr('語音合成失敗（仍已顯示字幕）：')}{self._tts_errors[0]}"
            if watch_final and self._callbacks.on_tts_error is not None:
                await self._callbacks.on_tts_error(err_msg)
            else:
                await self._callbacks.on_error(err_msg)
        elif self._left_out.any:
            await (self._callbacks.on_tts_error or self._callbacks.on_error)(tr(PARTLY_SPOKEN, reason=self._tts_errors[0]))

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

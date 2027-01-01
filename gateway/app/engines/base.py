from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..languages import WORD_RE, Speech, language_of, letters
from ..protocol import VALID_EMOTIONS
from ..spoken import CJK_RE as _CJK_RE
from ..spoken import looks_japanese as _looks_japanese

EMOTION_TAG_RE = re.compile(r"^\s*\[([a-zA-Z_]+)\]\s*")
INLINE_EMOTION_TAG_RE = re.compile(r"\[(neutral|happy|shy|excited|thinking|surprised)\]", re.IGNORECASE)
_ASCII_BRACKET_TAG_RE = re.compile(r"^\[([a-zA-Z][a-zA-Z0-9_\-\s]{0,24})\]$")
_RP_OOC_PAREN_RE = re.compile(r"[\(（]\s*\[?\s*ooc\b[^\)）\n]{0,48}[\)）]?", re.IGNORECASE)
_RP_EMPTY_PAREN_RE = re.compile(r"\(\s*\)|（\s*）")
_RP_ASTERISK_ACTION_RE = re.compile(r"\*([a-zA-Z][a-zA-Z\s\-]{1,24})\*")
_CITATION_MARKER_RE = re.compile(
    r"\s*\[\[\d+\]\]\(https?://[^)]+\)"
    r"|\s*\(\s*\[[^\]]{1,60}\]\(https?://[^)]+\)\s*\)"
    r"|\[citation:\s*\d+\]|【\d+†[^】]{0,24}】",
    re.IGNORECASE,
)
_COMPACT_WS_RE = re.compile(r"[\s|｜]+")


def strip_rp_artifacts(text: str) -> str:
    """Strip leaked RP stage directions and inline web-citation markers."""
    if not text:
        return ""
    cleaned = _RP_OOC_PAREN_RE.sub("", text)
    cleaned = _RP_ASTERISK_ACTION_RE.sub("", cleaned)
    cleaned = _CITATION_MARKER_RE.sub("", cleaned)
    cleaned = _RP_EMPTY_PAREN_RE.sub("", cleaned)
    return cleaned


# What she does instead of saying it: （鼓起腮幫子）, (smiles softly), *wags her tail*. It is shown and not spoken (C-78).
_ACTION_RE = re.compile(r"[（(]([^（）()\n]{1,80})[）)]|(?<![\w*])\*(?![\s*])([^*\n]{1,80})(?<!\s)\*(?![\w*])")
_ACTION_BEGUN_RE = re.compile(r"(?:(?<![:：;])[（(][^（）()\n]{0,80}|(?<![\w*])\*(?![\s*])[^*\n]{0,80})\Z")
_PART_OF_A_WORD_RE = re.compile(r"[\w：:）)」』”’\"'*%]\Z")  # what comes before: 台北（Taipei）
_WHEN = "零〇一二三四五六七八九十兩半點時分秒年月日號週周曜星期禮拜天上下中早晚午前後今明昨約左右到至"
# A sentence of its own, a number or time, or a label such as （一） and （株）
_SAID_IN_BRACKETS_RE = re.compile(rf"[。！？!?]\Z|(?<!\.)\.\Z|\d|\A[{_WHEN}～~、\s-]+\Z|\A[^笑汗泣哭嘆驚羞怒]\Z")


def without_actions(text: str) -> str:
    """`text` as it is spoken. Only what stands on its own is an action, and when in doubt it is said."""
    said, at = "", 0
    for m in _ACTION_RE.finditer(text):
        before = said + text[at : m.start()]
        if _PART_OF_A_WORD_RE.search(before.rstrip(" \t")) or _SAID_IN_BRACKETS_RE.search((m[1] or m[2]).strip()):
            continue
        said, at = before, m.end()
    return said + text[at:]


def only_actions(text: str) -> bool:
    return bool(re.search(r"\w", text)) and not re.search(r"\w", without_actions(text))

# Split cleanly on Chinese/Japanese/English sentence endings for fast first-sentence TTS
SENTENCE_END_CHARS = set("。！？!?\n")
CLAUSE_END_CHARS = set("，,、；;：:")
_MAY_CUT = SENTENCE_END_CHARS | CLAUSE_END_CHARS | set(".…")
_CLOSING = "\"'”’)」』）"
_CLOSED_AFTER_RE = re.compile(r"[」』”’）)]+|[\"']+$")
_NOT_AN_END_RE = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|St|Mt|Ave|Rd|Blvd|Jr|Sr|vs|etc|e\.g|i\.e|a\.m|p\.m)|\b[A-Z])\.$")
_NUMBER_RE = re.compile(r"\bNo\.\s+(?:\d|$)")


def end_of_sentence(text: str, idx: int) -> int:
    """Where the English sentence ends whose mark is at `idx`, or 0 when it is none: 3.5, Mr., or nothing after it yet.

    What closes there belongs to it: “Stop right there!” he said."""
    end, calls = idx + 1, text[idx] in "!?"
    while end < len(text) and (text[end] in _CLOSING or calls and text[end] in "!?"):
        end += 1
    if end >= len(text) or not calls and (not text[end].isspace() or _NOT_AN_END_RE.search(text[: idx + 1])):
        return 0
    return 0 if _NUMBER_RE.match(text, max(0, idx - 2)) else end  # No. 5, and not 「No.」


def last_end(text: str) -> int:
    """Where the last English sentence in `text` ends that is complete, or 0."""
    return max((end_of_sentence(f"{text} ", i) for i, ch in enumerate(text) if ch in ".…!?"), default=0)


def infer_emotion_from_text(text: str) -> str:
    """Fallback heuristic emotion classifier for native voice models without explicit tags."""
    lower = text.lower()
    if any(k in text for k in ("害羞", "討厭啦", "恥ずかし", "照れ", "えへへ", "嘿嘿", "摸頭", "謝謝誇獎")):
        return "shy"
    if any(k in text for k in ("太棒", "好耶", "超讚", "やった", "すごい", "太好", "好開心", "！")):
        return "excited" if ("!!" in text or "！！" in text or "太棒" in text or "やった" in text) else "happy"
    if any(k in text for k in ("咦", "真的嗎", "嚇", "えっ", "びっくり", "居然", "哇")):
        return "surprised"
    if any(k in text for k in ("讓我想想", "嗯...", "うーん", "查詢", "確認", "思考")):
        return "thinking"
    if re.search(r"\b(?:wow|oh my)\b", lower):
        return "surprised"
    if re.search(r"\bhmm+\b|\blet me (?:think|see|check)\b", lower):
        return "thinking"
    if any(k in lower for k in ("haha", "awesome", "yay", "glad", "love", "開心", "高興", "不客氣", "どういたしまして", "沒問題")):
        return "happy"
    return "neutral"


class StreamingThinkFilter:
    """Strips <think>...</think> reasoning blocks emitted by Qwen/DeepSeek thinking models."""

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""
        self.had_think_content = False

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        out: list[str] = []
        while self._buf:
            if self._in_think:
                end_idx = self._buf.find("</think>")
                if end_idx != -1:
                    self._buf = self._buf[end_idx + len("</think>") :]
                    self._in_think = False
                else:
                    # Keep tail in case </think> is split across chunks
                    if len(self._buf) > 10:
                        self._buf = self._buf[-10:]
                    break
            else:
                start_idx = self._buf.find("<think>")
                if start_idx != -1:
                    if start_idx > 0:
                        out.append(self._buf[:start_idx])
                    self._buf = self._buf[start_idx + len("<think>") :]
                    self._in_think = True
                    self.had_think_content = True
                else:
                    # Hold back potential partial "<think>" prefix at end of buffer
                    partial = 0
                    for i in range(1, min(len("<think>"), len(self._buf)) + 1):
                        if "<think>".startswith(self._buf[-i:]):
                            partial = i
                    if partial:
                        if len(self._buf) > partial:
                            out.append(self._buf[:-partial])
                            self._buf = self._buf[-partial:]
                        break
                    out.append(self._buf)
                    self._buf = ""
        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._buf = ""
            return ""
        rem = self._buf
        self._buf = ""
        return rem


class EmotionParser:
    """Streaming extractor for [emotion] tags that also strips leaked ASCII RP tags like [yawn] / [ooc]."""

    def __init__(self) -> None:
        self._bracket_buf = ""
        self._in_bracket = False
        self._seen_visible = False
        self.last_emotion: str = "neutral"

    def feed(self, chunk: str) -> tuple[str, str | None]:
        """Returns (clean_text, detected_emotion_or_none)."""
        if not chunk:
            return "", None

        out: list[str] = []
        emotion: str | None = None

        for ch in chunk:
            if self._in_bracket:
                if ch == "\n" or len(self._bracket_buf) >= 28:
                    # Not a compact bracket tag; emit raw buffer + current char
                    out.append(self._bracket_buf)
                    self._bracket_buf = ""
                    self._in_bracket = False
                    if ch == "[":
                        self._in_bracket = True
                        self._bracket_buf = "["
                    else:
                        if ch.strip():
                            self._seen_visible = True
                        out.append(ch)
                    continue

                self._bracket_buf += ch
                if ch == "]":
                    m = _ASCII_BRACKET_TAG_RE.match(self._bracket_buf)
                    if m:
                        cand = m.group(1).strip().lower()
                        if cand in VALID_EMOTIONS:
                            emotion = cand
                            self.last_emotion = cand
                        # Strip both valid emotion tags and stray ASCII RP tags ([yawn], [ooc], etc.)
                    else:
                        # Non-ASCII or non-RP brackets like [重要] or [1]: preserve verbatim
                        self._seen_visible = True
                        out.append(self._bracket_buf)
                    self._bracket_buf = ""
                    self._in_bracket = False
            else:
                if ch == "[":
                    self._in_bracket = True
                    self._bracket_buf = "["
                else:
                    if not self._seen_visible:
                        if ch in (" ", "\t", "\r", "\n"):
                            continue
                        self._seen_visible = True
                    out.append(ch)

        return "".join(out), emotion

    def flush(self) -> str:
        if not self._bracket_buf:
            return ""
        rem = self._bracket_buf
        self._bracket_buf = ""
        self._in_bracket = False
        return rem


class StreamingRepetitionGuard:
    """Real-time circuit breaker that aborts degenerate LLM repetition loops during streaming."""

    def __init__(
        self,
        *,
        bilingual_mode: bool = False,
        max_bilingual_seps_per_line: int = 4,
        ngram_len: int = 8,
        ngram_max_count: int = 4,
        window_chars: int = 180,
        min_tail: int = 6,
    ) -> None:
        self._min_tail = min_tail
        self._bilingual_mode = bilingual_mode
        self._max_seps_per_line = max_bilingual_seps_per_line
        self._ngram_len = ngram_len
        self._ngram_max_count = ngram_max_count
        self._window_chars = window_chars
        self._raw = ""
        self._current_line = ""
        self.tripped = False
        self.reason = ""

    @classmethod
    def for_speech(cls, speech: Speech) -> StreamingRepetitionGuard:
        """An English word is as long as a Chinese sentence: 「really, really, really」 is no loop."""
        more = {"ngram_len": 24, "min_tail": 16, "window_chars": 320} if "en" in (speech.say, speech.reads) else {}
        return cls(bilingual_mode=speech.translated, **more)

    def feed(self, chunk: str) -> bool:
        """Feed visible streamed text. Returns True as soon as a repetition loop is detected."""
        if self.tripped:
            return True
        if not chunk:
            return False

        self._raw += chunk
        if len(self._raw) > 1200:
            self._raw = self._raw[-1200:]

        if "\n" in chunk:
            self._current_line = chunk.rsplit("\n", 1)[-1]
        else:
            self._current_line += chunk

        # 1) Single-line `||` spam (valid bilingual lines only have one `||`)
        if self._bilingual_mode:
            sep_count = self._current_line.count("||") + self._current_line.count("｜｜")
            if sep_count >= self._max_seps_per_line:
                self.tripped = True
                self.reason = f"excessive_bilingual_separators({sep_count})"
                return True

        compact = _COMPACT_WS_RE.sub("", self._raw)
        if len(compact) < 18:
            return False

        # 2) Exact consecutive 3x suffix repeat (length 6..64, >=3 distinct chars so '哈哈哈'/'……' never trip)
        max_l = min(64, len(compact) // 3)
        for length in range(self._min_tail, max_l + 1):
            tail = compact[-length:]
            if tail == compact[-2 * length : -length] == compact[-3 * length : -2 * length]:
                if len(set(tail)) >= 3:
                    self.tripped = True
                    self.reason = f"exact_tail_repeat(len={length})"
                    return True

        # 3) Near-exact rolling-window core phrase repeat (catches e.g. 'eyeball が重いんです……' / 'Eyes が重いんです……')
        recent = compact[-self._window_chars :]
        k = self._ngram_len
        if len(recent) >= k * self._ngram_max_count:
            seen: set[str] = set()
            limit = len(recent) - k + 1
            for i in range(limit):
                sub = recent[i : i + k]
                if sub in seen or len(set(sub)) < 3:
                    continue
                seen.add(sub)
                if recent.count(sub) >= self._ngram_max_count:
                    self.tripped = True
                    self.reason = f"phrase_repetition_loop(len={len(sub)})"
                    return True

        return False


class SentenceChunker:
    """Buffers streaming text into natural short chunks for ultra-low-latency TTS."""

    def __init__(self, first_chunk_min_chars: int = 8, normal_min_chars: int = 16, *, english: bool = False) -> None:
        self._english = english  # a full stop ends a sentence, and everything takes more letters
        if english:
            first_chunk_min_chars, normal_min_chars = first_chunk_min_chars * 2, normal_min_chars * 2
        self._buf = ""
        self._emitted_count = 0
        self._first_min = first_chunk_min_chars
        self._normal_min = normal_min_chars

    def feed(self, text: str) -> list[str]:
        if not text:
            return []
        self._buf += text
        sentences: list[str] = []

        while self._buf:
            cut_idx = -1
            for idx, ch in enumerate(self._buf):
                if ch not in _MAY_CUT:
                    continue
                head = self._buf[: idx + 1]
                if _ACTION_BEGUN_RE.search(head) or ch == "\n" and only_actions(head):
                    continue  # an action stays in one piece, and together with what is said after it
                length = len(without_actions(head).lstrip())
                if ch in SENTENCE_END_CHARS and not (self._english and ch in "!?"):
                    # Avoid sending ultra-short fragments (e.g. "早安！" / "はい！") solo to Qwen3-TTS-Base,
                    # which can destabilize zero-shot voice timbre; merge them with the following sentence.
                    # Intentional: sentence-ending punctuation always uses `_first_min` to guard only against
                    # ultra-short fragments; `_normal_min` only applies to clause/comma splitting below.
                    if ch == "\n" or length >= self._first_min:
                        cut_idx = idx + 1
                        break
                    continue
                if self._english and ch in ".…!?" and length >= self._first_min and (end := end_of_sentence(self._buf, idx)):
                    cut_idx = end
                    break
                if self._english and ch in ",;:" and not self._buf[idx + 1 : idx + 2].isspace():
                    continue  # 9:30 and $1,000,000, or nothing after it yet
                # Flush on comma/pause for the very first chunk to cut time-to-first-audio!
                if (
                    self._emitted_count == 0
                    and ch in CLAUSE_END_CHARS
                    and length >= self._first_min
                ):
                    cut_idx = idx + 1
                    break
                if ch in CLAUSE_END_CHARS and length >= max(self._normal_min * 2, 32):
                    cut_idx = idx + 1
                    break
            if cut_idx == -1:
                break
            chunk = strip_rp_artifacts(self._buf[:cut_idx]).strip()
            self._buf = self._buf[cut_idx:].lstrip()
            if chunk:
                sentences.append(chunk)
                self._emitted_count += 1
        return sentences

    def flush(self) -> str | None:
        rem = strip_rp_artifacts(self._buf).strip()
        self._buf = ""
        return rem if rem else None

    def discard_pending(self) -> None:
        self._buf = ""


_BILINGUAL_SEP_RE = re.compile(r"\|\||｜｜")


def normalize_bilingual_history_for_llm(history_messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Convert stored `JP\\n（ZH）` assistant bubbles back to `JP||ZH` so LLMs keep following `||` format."""
    out: list[dict[str, str]] = []
    for msg in history_messages or []:
        if msg.get("role") != "assistant":
            out.append(msg)
            continue
        raw = (msg.get("content") if "content" in msg else msg.get("text") or "").strip()
        if not raw or "||" in raw:
            out.append(msg)
            continue
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        rebuilt: list[str] = []
        i = 0
        while i < len(lines):
            cur = lines[i]
            if i + 1 < len(lines):
                nxt = lines[i + 1]
                nxt_stripped = nxt.strip("（）()")
                if _looks_japanese(cur) and not _looks_japanese(nxt_stripped) and _CJK_RE.search(nxt_stripped):
                    rebuilt.append(f"{cur}||{nxt_stripped}")
                    i += 2
                    continue
            rebuilt.append(cur)
            i += 1
        new_text = "\n".join(rebuilt)
        cloned = dict(msg)
        if "content" in cloned:
            cloned["content"] = new_text
        if "text" in cloned:
            cloned["text"] = new_text
        out.append(cloned)

    # If the user just toggled CN -> JP mid-conversation, previous assistant turns are pure Chinese
    # and can bias models (like DeepSeek) to keep replying in Chinese. Add a transient turn-level nudge
    # on the final user message (never persisted to chat history) to switch cleanly on the very first turn!
    last_assistant = next((m for m in reversed(out) if m.get("role") == "assistant"), None)
    if last_assistant is not None and out and out[-1].get("role") == "user":
        prev_txt = str(last_assistant.get("content") if "content" in last_assistant else last_assistant.get("text") or "")
        if prev_txt and not _looks_japanese(prev_txt):
            last_user = dict(out[-1])
            u_txt = str(last_user.get("content") if "content" in last_user else last_user.get("text") or "")
            nudge = "\n（系統提醒：已切換為日本語語音模式，即使前面歷史是中文，這一輪請務必嚴格用「純日語||台灣繁體中文」格式回覆）"
            if "content" in last_user:
                last_user["content"] = u_txt + nudge
            if "text" in last_user:
                last_user["text"] = u_txt + nudge
            out[-1] = last_user
    return out


def normalize_chinese_history_for_llm(history_messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Strip Japanese lines from stored bilingual `JP\\n（ZH）` assistant turns when replying in pure Chinese mode.

    Never mutates the caller's stored chat history. Also attaches a transient turn-level reminder on the
    final user message whenever the immediately preceding assistant turn contained Japanese kana, so
    models switching JP -> CN mid-conversation reply 100% in Traditional Chinese from sentence 1.
    """
    orig_last_assistant = next(
        (m for m in reversed(history_messages or []) if m.get("role") == "assistant"),
        None,
    )
    prev_had_kana = False
    if orig_last_assistant is not None:
        orig_txt = str(
            orig_last_assistant.get("content")
            if "content" in orig_last_assistant
            else orig_last_assistant.get("text") or ""
        )
        prev_had_kana = bool(_looks_japanese(orig_txt))

    out: list[dict[str, str]] = []
    for msg in history_messages or []:
        if msg.get("role") != "assistant":
            out.append(msg)
            continue
        raw = (msg.get("content") if "content" in msg else msg.get("text") or "").strip()
        if not raw or not _looks_japanese(raw):
            out.append(msg)
            continue

        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        zh_lines: list[str] = []
        i = 0
        while i < len(lines):
            cur = lines[i]
            if _BILINGUAL_SEP_RE.search(cur):
                parts = [p.strip() for p in _BILINGUAL_SEP_RE.split(cur) if p.strip()]
                zh_cands = [p.strip("（）()") for p in parts if not _looks_japanese(p) and _CJK_RE.search(p)]
                if zh_cands:
                    zh_lines.append("".join(zh_cands))
                i += 1
                continue
            if i + 1 < len(lines):
                nxt = lines[i + 1]
                nxt_stripped = nxt.strip("（）()")
                if _looks_japanese(cur) and not _looks_japanese(nxt_stripped) and _CJK_RE.search(nxt_stripped):
                    zh_lines.append(nxt_stripped)
                    i += 2
                    continue
            if not _looks_japanese(cur):
                stripped = cur.strip("（）()")
                if stripped:
                    zh_lines.append(stripped)
            i += 1

        new_text = "\n".join(zh_lines).strip()
        if not new_text:
            # Pure-Japanese turn with no Chinese translation line: replace with neutral marker so kana won't bias LLM
            new_text = "（前一段為日語回覆）"
        cloned = dict(msg)
        if "content" in cloned:
            cloned["content"] = new_text
        if "text" in cloned:
            cloned["text"] = new_text
        out.append(cloned)

    if prev_had_kana and out and out[-1].get("role") == "user":
        last_user = dict(out[-1])
        u_txt = str(last_user.get("content") if "content" in last_user else last_user.get("text") or "")
        nudge = "\n（系統提醒：已切換回純台灣繁體中文模式，即使前面曾用日語聊過，這一輪請務必全程只用自然台灣繁體中文回覆，絕對不要輸出任何日文假名或雙語格式）"
        if "content" in last_user:
            last_user["content"] = u_txt + nudge
        if "text" in last_user:
            last_user["text"] = u_txt + nudge
        out[-1] = last_user
    return out


_IN_BRACKETS_AFTER_RE = re.compile(r"^(.+?)\s*[（(]([^（()）]+)[)）]$")


def _apart(text: str, beside: str) -> str:
    """Without the words that stand on both sides: names say nothing about the language of either (開 Mac Studio oMLX)."""
    names = {word.lower() for word in WORD_RE.findall(beside)}
    own = WORD_RE.sub(lambda word: "" if word.group().lower() in names else word.group(), text)
    return own if any(letters(own)) else text


_APOSTROPHE_RE = re.compile(r"(?<=\w)'(?=\w)")


def without_stray_quotes(text: str) -> str:
    """Quotes around the whole, or only one half of them. Those of a word inside stay: 他說「等等！」"""
    while text:
        marks = _APOSTROPHE_RE.sub("", text)
        if len(text) > 1 and (text[0] == "「" and text[-1] == "」" and _closed(text[1:-1]) or text[0] == text[-1] and text[0] in "\"'" and text[0] not in marks[1:-1]):
            text = text[1:-1].strip()
        elif text[0] == "」" or text[0] == "「" and text.count("「") > text.count("」"):
            text = text[1:].strip()
        elif text[-1] == "「" or text[-1] == "」" and text.count("」") > text.count("「"):
            text = text[:-1].strip()
        elif text[0] in "\"'" and marks.count(text[0]) % 2:
            text = text[1:].strip()
        elif text[-1] in "\"'" and marks.count(text[-1]) % 2:
            text = text[:-1].strip()
        else:
            break
    return text


def _closed(text: str) -> bool:
    depth = 0
    for char in text:
        depth += (char == "「") - (char == "」")
        if depth < 0:
            return False
    return depth == 0


class BilingualLineChunker:
    """Streams `Japanese||TW_Chinese` lines into paired `(tts_japanese, display_subtitle)` items.

    - Splits immediately on newline for low-latency first-sentence Japanese TTS when `||` is present.
    - If a line contains multiple Japanese & Chinese sentences with matching counts, pairs them
      sentence-by-sentence so Watch 8 subtitles still advance per sentence.
    - Even if the LLM omits `||` and outputs alternating lines (Japanese line followed by pure
      Chinese translation line), automatically pairs them so Chinese translation is never spoken!
    """

    def __init__(self, min_pair_chars: int = 0, speech: Speech | None = None) -> None:
        """`speech`: which languages stand on the left and on the right, Japanese and Chinese unless it says otherwise.

        Below, `jp` is what is spoken and `zh` what is shown."""
        self._say, self._reads = (speech.say, speech.reads) if speech is not None else ("ja", "zh")
        self._english = "en" in (self._say, self._reads)
        self._gaps = {"jp": " " if self._say == "en" else "", "zh": " " if self._reads == "en" else ""}
        self._buf = ""
        self._pending_jp: str | None = None
        self._min_pair_chars = max(0, min_pair_chars)

    def _is_spoken(self, text: str) -> bool:
        if (self._say, self._reads) == ("ja", "zh"):
            return _looks_japanese(text)
        return language_of(text) in ((self._say, "zh") if self._say == "ja" else (self._say,))

    def _is_translation(self, text: str, said: str) -> bool:
        """For what stands on the right of `said`: a translation with names in the other script (開 oMLX Pro Max) is still one."""
        han, words = letters(_apart(text, said))
        return self._english and (0 < han and words <= 3 * han if self._reads == "zh" else 0 < words and han <= 3 * words)

    def _is_shown(self, text: str) -> bool:
        """For what is not in the language that is spoken."""
        return bool(_CJK_RE.search(text)) if self._reads == "zh" else language_of(text) == "en"

    def _side(self, text: str) -> str:
        """Beside English, kanji alone are Japanese when she speaks that: 本当？||Really?"""
        found = language_of(text)
        return "ja" if self._say == "ja" and found == "zh" else found

    def _in_order(self, line: str) -> str:
        """A line with English in it that a model wrote as `Hello!（你好！）`, or the wrong way round."""
        parts = [p.strip() for p in _BILINGUAL_SEP_RE.split(line) if p.strip()]
        if len(parts) == 1 and (inside := _IN_BRACKETS_AFTER_RE.match(parts[0])):
            parts = [inside.group(1), inside.group(2)]
            if {self._side(p) for p in parts} != {self._say, self._reads}:
                return line
        if len(parts) == 2 and (self._side(_apart(*parts)), self._side(_apart(*parts[::-1]))) == (self._reads, self._say):
            parts.reverse()
        return "||".join(parts) if len(parts) == 2 else line

    def _split_sentences(self, text: str) -> list[str]:
        if self._english:
            parts, rest = [], text.strip()
            idx = 0
            while idx < len(rest):
                end = idx + 1 if rest[idx] in "。！？" else end_of_sentence(rest, idx) if rest[idx] in ".…!?" else 0
                while end and end < len(rest) and rest[end] in _CLOSING:
                    end += 1
                if end:
                    parts.append(rest[:end].strip())
                    rest, idx = rest[end:].lstrip(), 0
                else:
                    idx += 1
            return [*parts, *([rest] if rest else [])]
        parts = []
        for part in re.split(r"(?<=[。！？!?])", text.strip()):
            if parts and (closed := _CLOSED_AFTER_RE.match(part)):  # 「待って！」 ends after the quote
                parts[-1] += closed.group()
                part = part[closed.end():]
            if part.strip():
                parts.append(part.strip())
        return parts

    def _merge_short_pairs(self, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Merge ultra-short Japanese fragments (< min_pair_chars) into adjacent pair to stabilize TTS voice."""
        if self._min_pair_chars <= 0 or len(pairs) <= 1:
            return pairs
        merged: list[tuple[str, str]] = []
        i = 0
        while i < len(pairs):
            jp, zh = pairs[i]
            while len(jp) < self._min_pair_chars and i + 1 < len(pairs):
                i += 1
                n_jp, n_zh = pairs[i]
                jp = f"{jp} {n_jp}".strip()
                zh = f"{zh}{self._gaps['zh']}{n_zh}" if zh and n_zh else (zh or n_zh)
            if len(jp) < self._min_pair_chars and merged:
                p_jp, p_zh = merged[-1]
                merged[-1] = (f"{p_jp} {jp}".strip(), f"{p_zh}{self._gaps['zh']}{zh}")
            else:
                merged.append((jp, zh))
            i += 1
        return merged

    def _strip_stray_wrapping(self, text: str) -> str:
        s = _BILINGUAL_SEP_RE.sub("", text).strip()
        # Strip symmetric or unmatched outer quotes/parens frequently leaked by RP fine-tunes
        s = without_stray_quotes(s)
        if s.startswith(("(", "（")) and s.endswith((")", "）")):
            s = s[1:-1].strip()
        elif s.startswith(("(", "（")) and ")" not in s and "）" not in s:
            s = s[1:].strip()
        elif s.endswith((")", "）")) and "(" not in s and "（" not in s:
            s = s[:-1].strip()
        return s

    def _pair_jp_zh(self, jp: str, zh: str) -> list[tuple[str, str]]:
        jp_c = self._strip_stray_wrapping(jp)
        zh_c = self._strip_stray_wrapping(zh)
        if not jp_c and not zh_c:
            return []
        if not jp_c:
            return [(zh_c, zh_c)]
        if not zh_c:
            return [(jp_c, jp_c)]
        jp_parts = self._split_sentences(jp_c)
        zh_parts = self._split_sentences(zh_c)
        if len(jp_parts) == len(zh_parts) and len(jp_parts) > 1:
            return self._merge_short_pairs(list(zip(jp_parts, zh_parts)))
        return [(jp_c, zh_c)]

    def _split_inline_bilingual_runs(self, raw_parts: list[str]) -> list[tuple[str, str]]:
        """Split one line containing multiple glued `JP||ZH` pairs into ordered `(lang, text)` runs.

        Handles fast models (e.g. glm-4.7-flash) that omit newlines between bilingual pairs, such as:
        - `JP1||ZH1。JP2||ZH2`
        - `JP1||ZH1。JP2。ZH2`
        - `JP1||ZH1||JP2||ZH2`
        """
        runs: list[tuple[str, str]] = []

        def _append_run(lang: str, seg: str) -> None:
            seg_c = self._strip_stray_wrapping(seg)
            if not seg_c:
                return
            if runs and runs[-1][0] == lang:
                prev_lang, prev_txt = runs[-1]
                joiner = " " if (lang == "jp" and prev_txt and not prev_txt[-1] in "。！？!?…") else self._gaps[lang]
                runs[-1] = (prev_lang, f"{prev_txt}{joiner}{seg_c}")
            else:
                runs.append((lang, seg_c))

        for idx, part in enumerate(raw_parts):
            part_c = self._strip_stray_wrapping(part)
            if not part_c:
                continue
            # Keep pure-single-language parts intact (preserves kanji-only JP callouts like `ご主人様！` on left)
            sents = self._split_sentences(part_c)
            if len(sents) <= 1:
                if idx == 0 and self._is_spoken(part_c):
                    _append_run("jp", part_c)
                elif self._is_spoken(part_c):
                    _append_run("jp", part_c)
                else:
                    _append_run("zh", part_c)
                continue

            sent_langs: list[str] = []
            for s in sents:
                if self._is_spoken(s):
                    sent_langs.append("jp")
                elif self._is_shown(s):
                    sent_langs.append("zh")
                else:
                    sent_langs.append(sent_langs[-1] if sent_langs else ("jp" if idx == 0 else "zh"))

            # If part 0 has at least one JP sentence and no later sentence clearly switches to ZH translation,
            # keep all sentences in part 0 as JP (e.g. `ご主人様！おはようございます！||主人！早安！`)
            if idx == 0 and "jp" in sent_langs and not (sent_langs[0] == "jp" and "zh" in sent_langs[1:]):
                _append_run("jp", part_c)
                continue

            for s, lang in zip(sents, sent_langs):
                _append_run(lang, s)

        return runs

    def _consume_line(self, line: str) -> list[tuple[str, str]]:
        cleaned = strip_rp_artifacts(line).strip()
        if not cleaned:
            return []
        if self._english:
            cleaned = self._in_order(cleaned)
        out: list[tuple[str, str]] = []

        # Explicit `||` (or full-width `｜｜`) separator on the same line
        if _BILINGUAL_SEP_RE.search(cleaned):
            raw_parts = [p.strip() for p in _BILINGUAL_SEP_RE.split(cleaned) if p.strip()]
            if not raw_parts:
                return []
            if len(raw_parts) >= 2:
                def _is_pure_jp_part(part: str) -> bool:
                    sents = self._split_sentences(part)
                    if not sents or not self._is_spoken(part):
                        return False
                    return all(self._is_spoken(s) or not self._is_shown(s) for s in sents)

                all_have_kana = all(_is_pure_jp_part(p) for p in raw_parts) and not self._is_translation((self._split_sentences(raw_parts[1]) or [""])[0], raw_parts[0])
                none_have_kana = all(not self._is_spoken(p) for p in raw_parts)
                if all_have_kana:
                    # Model used `||` between multiple Japanese sentences on one line; hold to pair with next ZH line
                    merged_jp = self._strip_stray_wrapping(self._gaps["jp"].join(raw_parts))
                    if self._pending_jp is not None:
                        self._pending_jp = f"{self._pending_jp} {merged_jp}".strip()
                    else:
                        self._pending_jp = merged_jp
                    return out
                if none_have_kana and self._pending_jp is not None:
                    # Matching Chinese line that also used `||` between sentences
                    jp = self._pending_jp
                    self._pending_jp = None
                    merged_zh = self._strip_stray_wrapping(self._gaps["zh"].join(raw_parts))
                    out.extend(self._pair_jp_zh(jp, merged_zh))
                    return out

            if self._pending_jp is not None:
                out.extend((s, s) for s in self._split_sentences(self._pending_jp))
                self._pending_jp = None

            # Detect multiple glued bilingual pairs on one line (3+ `||` segments OR JP sentences leaked inside right side)
            right_joined = self._gaps["zh"].join(raw_parts[1:])
            said = len(self._split_sentences(raw_parts[0]))
            right_has_jp = any(self._is_spoken(s) and not (i < said and self._is_translation(s, raw_parts[0])) for i, s in enumerate(self._split_sentences(right_joined)))
            if len(raw_parts) >= 3 or (len(raw_parts) == 2 and right_has_jp):
                runs = self._split_inline_bilingual_runs(raw_parts)
                pairs: list[tuple[str, str]] = []
                i = 0
                while i < len(runs):
                    lang, txt = runs[i]
                    if lang == "jp":
                        if i + 1 < len(runs) and runs[i + 1][0] == "zh":
                            pairs.extend(self._pair_jp_zh(txt, runs[i + 1][1]))
                            i += 2
                            continue
                        if i == len(runs) - 1:
                            # Trailing unpaired JP at end of line: wait briefly in case next line is its ZH
                            self._pending_jp = txt
                            i += 1
                            continue
                        pairs.append((txt, txt))
                    else:
                        pairs.append((txt, txt))
                    i += 1
                out.extend(self._merge_short_pairs(pairs))
                return out

            left = raw_parts[0]
            right = right_joined
            out.extend(self._pair_jp_zh(left, right))
            return out

        cleaned = self._strip_stray_wrapping(cleaned)
        if not cleaned:
            return []

        has_kana = self._is_spoken(cleaned)
        has_cjk = self._is_shown(cleaned)

        # Alternating-line fallback: previous line was Japanese, this line is pure Chinese translation!
        if self._pending_jp is not None:
            if not has_kana and has_cjk:
                jp = self._pending_jp
                self._pending_jp = None
                out.extend(self._pair_jp_zh(jp, cleaned))
                return out
            # Previous line was standalone Japanese; if this line is ALSO Japanese, append so multi-line JP pairs cleanly
            if has_kana:
                self._pending_jp = f"{self._pending_jp} {cleaned}".strip()
                return out
            out.extend((s, s) for s in self._split_sentences(self._pending_jp))
            self._pending_jp = None

        if has_kana:
            # Hold briefly in case the very next line is a Chinese translation without `||`
            self._pending_jp = cleaned
            return out

        out.extend((s, s) for s in self._split_sentences(cleaned))
        return out

    def feed(self, text: str) -> list[tuple[str, str]]:
        if not text:
            return []
        self._buf += text
        pairs: list[tuple[str, str]] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            pairs.extend(self._consume_line(line))
        return pairs

    def flush(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        if self._buf.strip():
            rem = self._buf
            self._buf = ""
            pairs.extend(self._consume_line(rem))
        else:
            self._buf = ""
        if self._pending_jp is not None:
            jp = self._pending_jp
            self._pending_jp = None
            pairs.extend((s, s) for s in self._split_sentences(jp))
        return pairs

    def discard_pending(self) -> None:
        self._buf = ""
        self._pending_jp = None


@dataclass
class EngineCallbacks:
    on_status: Callable[[str], Awaitable[None]]
    on_user_transcript: Callable[[str, bool], Awaitable[None]]
    on_subtitle: Callable[[str, bool, bool], Awaitable[None]]  # (text, append, final)
    on_emotion: Callable[[str], Awaitable[None]]
    on_audio_start: Callable[[int], Awaitable[None]]
    on_audio_chunk: Callable[[bytes], Awaitable[None]]
    on_audio_end: Callable[[], Awaitable[None]]
    on_clear_audio: Callable[[], Awaitable[None]]
    on_error: Callable[[str], Awaitable[None]]
    on_audio_cue: Callable[[str], Awaitable[None]] | None = None
    on_watch_fallback_subtitle: Callable[[str], Awaitable[None]] | None = None
    on_tts_error: Callable[[str], Awaitable[None]] | None = None
    on_usage: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    on_answer: Callable[[str, str], Awaitable[None]] | None = None  # (text, emotion): all of it is there. Speaking it can take much longer
    # The rules of the service do not allow it. Comes before `on_answer`, if there is one. False: it is not because of the
    # question, which the service had taken, but of what a tool found
    on_refused: Callable[[bool], Awaitable[None]] | None = None
    asked: bool = True  # False: somebody only touched her, and an expression without words is an answer to that
    # Worth knowing, but the answer comes all the same. Returns whether there was somebody to read it
    on_notice: Callable[[str], Awaitable[bool]] | None = None


class VoiceEngine(ABC):
    name: str = "base"

    @abstractmethod
    async def handle_audio_turn(
        self,
        pcm16_16k: bytes,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str, str]:
        """Process a voice turn. Returns (user_text, assistant_text, final_emotion)."""

    @abstractmethod
    async def handle_text_turn(
        self,
        user_text: str,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        """Process a text turn. Returns (assistant_text, final_emotion)."""

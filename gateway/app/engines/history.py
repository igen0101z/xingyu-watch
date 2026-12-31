"""The conversation as a model gets it, in the form its next answer has to have (C-33).

What a character said is kept as it was said, `English\\n（中文）`. After the language or the subtitles were changed, models go on
in the form they see, so what is in another form is cut down to one language. Nothing here changes what is stored.
"""
from __future__ import annotations

from typing import Any

from ..language_rules import after_a_change
from ..languages import Speech, language_of
from ..spoken import in_brackets, is_chinese
from .base import last_end, normalize_bilingual_history_for_llm, normalize_chinese_history_for_llm

Message = dict[str, Any]


def _text(message: Message) -> str:
    return str((message.get("content") if "content" in message else message.get("text")) or "").strip()


def _with(message: Message, text: str) -> Message:
    return {**message, **{key: text for key in ("content", "text") if key in message}}


def _lines(text: str) -> list[tuple[str, str]]:
    """Each line that was said, with its translation or nothing."""
    out: list[tuple[str, str]] = []
    for row in (r.strip() for r in text.splitlines()):
        inside = in_brackets(row)
        if inside and out and not out[-1][1] and language_of(inside) not in ("", language_of(out[-1][0])):
            out[-1] = (out[-1][0], inside)
        elif row:
            out.append((row, ""))
    return out


def _is_english(text: str) -> bool:
    """A whole answer in English, or with it on one side. 「OK！」 and 「Google Calendar」 in a Chinese conversation are neither."""
    lines, words = _lines(text), len(text.split())
    return any("en" in (language_of(say), language_of(show)) for say, show in lines if show) or (
        language_of(text) == "en" and (words >= 4 or words >= 2 and last_end(text) == len(text))
    )


def _said_in(text: str, language: str) -> bool:
    """Japanese in kanji alone (本当？) looks like Chinese at first."""
    found = language_of(text)
    return found in (language, "") or language == "ja" and found == "zh" and not is_chinese(text)


def _one_side(text: str, *languages: str) -> str:
    """Every line in the first of these languages that it has."""
    rows = []
    for say, show in _lines(text):
        sides = {language_of(side): side for side in (show, say) if side}
        rows.append(next((sides[lang] for lang in languages if lang in sides), say))
    return "\n".join(rows)


def _in_two(text: str, speech: Speech) -> str:
    rows = []
    for say, show in _lines(text):
        fits = show and language_of(show) == speech.reads and _said_in(say, speech.say)
        rows.append(f"{say}||{show}" if fits else _one_side(f"{say}\n（{show}）" if show else say, speech.say, speech.reads))
    return "\n".join(rows)


def _already_so(text: str, speech: Speech) -> bool:
    """Whether the last answer looked the way the next one should."""
    lines = _lines(text)
    if any(bool(show) != speech.translated for _, show in lines):
        return False
    return all(_said_in(say, speech.say) and (not show or language_of(show) == speech.reads) for say, show in lines)


def for_model(messages: list[Message], speech: Speech) -> list[Message]:
    messages = list(messages or [])
    last = next((_text(m) for m in reversed(messages) if m.get("role") == "assistant"), "")
    if speech.say == "en" or speech.reads == "en":
        out = [
            m if m.get("role") != "assistant" else _with(m, _in_two(_text(m), speech) if speech.translated else _one_side(_text(m), speech.say, "zh"))
            for m in messages
        ]
        return _remind(out, speech) if last and not _already_so(last, speech) else out

    # Chinese and Japanese, as it has been since the beginning. Only what was said with English in it is cut down first.
    was_english = _is_english(last)
    keep = ("zh", "ja") if speech.say == "zh" else ("ja", "zh")
    messages = [_with(m, _one_side(_text(m), *keep)) if m.get("role") == "assistant" and _is_english(_text(m)) else m for m in messages]
    if speech.translated:
        return normalize_bilingual_history_for_llm(messages)
    if speech.say == "zh":
        out = normalize_chinese_history_for_llm(messages)
        return _remind(out, speech) if was_english and out == messages else out
    return _remind(messages, speech) if was_english else messages


def _remind(messages: list[Message], speech: Speech) -> list[Message]:
    if not messages or messages[-1].get("role") != "user":
        return messages
    return [*messages[:-1], _with(messages[-1], _text(messages[-1]) + after_a_change(speech))]

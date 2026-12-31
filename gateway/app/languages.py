"""What a character speaks, and what is shown for it (C-33).

Both are chosen on the page 「語言」: what is spoken for every character, the subtitles for all of them. Everything that
depends on a language asks for the `Speech` of a character, and nobody compares `language_mode` with a language alone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .spoken import CJK_RE, looks_japanese
from .text_convert import converter

if TYPE_CHECKING:
    from .config import GatewaySettings
    from .profiles import CharacterProfile

LanguageMode = Literal["zh", "ja", "en"]
SPOKEN: tuple[LanguageMode, ...] = ("zh", "ja", "en")

WORD_RE = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")


def letters(text: str) -> tuple[int, int]:
    """How many Chinese characters, and how many words in Latin letters."""
    return len(CJK_RE.findall(text)), len(WORD_RE.findall(text))


def language_of(text: str) -> str:
    """`ja`, `zh`, `en`, or nothing. Japanese in kanji alone counts as Chinese. A name in another script changes nothing."""
    if looks_japanese(text):
        return "ja"
    characters, words = letters(text)
    if characters and characters >= words:
        return "zh"
    return "en" if words else ""


def spoken_language(asked: str | None) -> LanguageMode:
    """What a page asks for, `ja-JP` as well, and Chinese when it says nothing."""
    short = (asked or "").strip().lower()[:2]
    return short if short in SPOKEN else "zh"  # type: ignore[return-value]


@dataclass(frozen=True)
class Speech:
    say: LanguageMode = "zh"
    show: str = "zh-TW"  # zh-TW, zh-CN, ja or en
    script: str = "zh-TW"  # the characters for Chinese, wherever it is on the screen: zh-TW or zh-CN

    @property
    def reads(self) -> str:
        """The language of the subtitles, however it is written."""
        return self.show.partition("-")[0]

    @property
    def translated(self) -> bool:
        return self.reads != self.say

    @property
    def said_in(self) -> str:
        """`say`, as the pages want to know it."""
        return self.script if self.say == "zh" else self.say


def script_of(settings: GatewaySettings) -> str:
    wanted = settings.subtitle_language
    if wanted not in ("zh-TW", "zh-CN"):
        wanted = settings.ui_language
    return "zh-CN" if wanted == "zh-CN" else "zh-TW"


def speech_of(profile: CharacterProfile | None, settings: GatewaySettings) -> Speech:
    say = profile.language_mode if profile is not None else "zh"
    script = script_of(settings)
    show = settings.subtitle_language
    if show == "ui":
        show = settings.ui_language or "zh-TW"
    if show == "original" or show.startswith("zh") and say == "zh":
        show = script if say == "zh" else say
    return Speech(say, show, script)


def on_screen(settings: GatewaySettings, text: str, so_far: str = "") -> str:
    """What a character says, in the characters for the reader. Other languages stay as they are.

    Simplified changes the characters only: the subtitles have to say what is heard."""
    if script_of(settings) == "zh-CN":
        return converter.to_simplified(text)
    return converter.to_tw_display(text, so_far) if settings.dual_track_opencc else text


def as_heard(settings: GatewaySettings, text: str) -> str:
    """What the user said."""
    if script_of(settings) == "zh-CN":
        return converter.to_simplified(text)
    return converter.to_tw_heard(text) if settings.dual_track_opencc else text

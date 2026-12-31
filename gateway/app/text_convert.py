"""Simplified and Traditional Chinese.

Speech recognition and some models write Simplified Chinese. The screen shows Traditional Chinese the way Taiwan
writes it, or Simplified for who wants that. Speech gets Simplified, because Qwen3-TTS reads Traditional text as Cantonese.

What is Traditional already keeps its words (E-18). OpenCC's s2twp is made for software: it also turns 「支持」 into
「支援」, 「打開」 into 「開啟」 and 「文件」 into 「檔案」, which are ordinary words in Taiwan.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger("watchbot.text_convert")

_JAPANESE_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ALSO_IN_TAIWAN = frozenset("晒雇霉肴虱苧")  # Simplified to OpenCC, but everyday characters here as well: 發霉, 雇用


def _entries(dictionary: Path) -> list[tuple[str, list[str]]]:
    """The single characters of an OpenCC dictionary, each with what it can become."""
    rows = (line.partition("\t") for line in dictionary.read_text(encoding="utf-8").splitlines())
    return [(char, others.split(" ")) for char, _, others in rows if len(char) == 1 and others]


def _in_big5(char: str) -> bool:
    try:
        return bool(char.encode("big5"))
    except UnicodeEncodeError:
        return False


def _everyday(text: str) -> str:
    """OpenCC writes 臺灣 and 陽臺, as official papers do. Everyone else writes 台灣 and 陽台."""
    return text.replace("臺", "台")


class DualTrackConverter:
    """Leaves Japanese (anything with kana) and text without Chinese characters alone."""

    def __init__(self) -> None:
        self._words = self._characters = self._to_simplified = None
        try:
            import opencc

            words, characters, to_simplified = (opencc.OpenCC(name) for name in ("s2twp", "s2tw", "tw2s"))
            tables = Path(opencc.__file__).resolve().parent / "dictionary"
            # Characters that only one script uses. 里, 后 and 台 belong to both. 床, 群 and 秘 are what Taiwan writes too:
            # OpenCC's own standard has another character for them, but the way back to Taiwan ends at the same one.
            self._simplified = frozenset(
                char for char, others in _entries(tables / "STCharacters.txt") if char not in others and characters.convert(char) != char
            ) - _ALSO_IN_TAIWAN
            self._traditional = frozenset(char for char, others in _entries(tables / "TSCharacters.txt") if char not in others)
            # Other forms of Traditional characters that Taiwan never writes: 着, 裏, 爲
            self._foreign = self._simplified | {char for char, _ in _entries(tables / "TWVariants.txt") if not _in_big5(char)}
            self._words, self._characters, self._to_simplified = words, characters, to_simplified
        except Exception as exc:
            logger.warning("OpenCC unavailable (%s); Chinese text is left as it is.", exc)

    @property
    def available(self) -> bool:
        return self._words is not None

    def _is_chinese(self, text: str) -> bool:
        return bool(self.available and text and _CJK_RE.search(text) and not _JAPANESE_KANA_RE.search(text))

    def _lean(self, text: str) -> int:
        """Above zero for text written in Simplified, below zero for Traditional, zero when it does not show (「你好」)."""
        return sum((char in self._simplified) - (char in self._traditional) for char in text)

    def _keep_words(self, text: str) -> str:
        """Replace only the characters that Taiwan never writes, such as a stray 这 or 着."""
        if not any(char in self._foreign for char in text):
            return text
        changed = self._characters.convert(text)  # looks at the words around: 头发 has another 发 than 发现
        return "".join(new if old in self._foreign else old for old, new in zip(text, changed))

    def to_tw_display(self, text: str, so_far: str = "") -> str:
        """What a character says, for the screen and the history.

        A reply arrives in pieces, and a piece such as 「以后」 does not show that the reply is written in Simplified.
        Give `so_far`, the reply up to and including this piece, so that each piece is judged by all of it.
        """
        if not self._is_chinese(text):
            return text
        return _everyday(self._words.convert(text)) if self._lean(so_far or text) > 0 else self._keep_words(text)

    def to_tw_heard(self, text: str) -> str:
        """What the user said. Speech recognition mostly writes Simplified, but the words are the user's own."""
        if not self._is_chinese(text):
            return text
        return self._keep_words(text) if self._lean(text) < 0 else _everyday(self._characters.convert(text))

    def to_simplified(self, text: str) -> str:
        """The characters of mainland China, the words as they are. Speech gets this too: Qwen3-TTS reads it in Mandarin."""
        return self._to_simplified.convert(text) if self._is_chinese(text) else text


converter = DualTrackConverter()

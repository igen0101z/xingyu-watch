"""Text to the phonemes Kokoro was trained on: Chinese, Japanese, and the English words inside both.

`misaki` does most of the work. This adds what a chat on a watch needs and what it gets wrong: English words (dropped
from Chinese, garbled in Japanese), clock times, `1,234`, `%` and `°C`, 兩點 instead of 二點, 四時 as よじ.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from functools import cache
from types import SimpleNamespace
from typing import Callable

_WIDE = {code: code - 0xFEE0 for start, end in ((0xFF10, 0xFF19), (0xFF21, 0xFF3A), (0xFF41, 0xFF5A)) for code in range(start, end + 1)}
_PLAIN = str.maketrans({**_WIDE, "％": "%", "℃": "°C", "’": "'", "～": "~", "〜": "~"})
_ENGLISH = r"[A-Za-z]+(?:['-][A-Za-z]+)*(?:\s+[A-Za-z]+(?:['-][A-Za-z]+)*)*"
_UNITS = {
    "zh": {"°C": "度", "km": "公里", "kg": "公斤", "cm": "公分"},
    "ja": {"%": "パーセント", "°C": "度", "km": "キロ", "kg": "キロ", "cm": "センチ"},
}

_espeak_lock = threading.Lock()  # espeak-ng keeps its state globally: two calls at once mix up their phonemes


def _common(text: str, lang: str) -> str:
    hour, minute = {"zh": ("点", "分"), "ja": ("時", "分")}[lang]
    units = _UNITS[lang]
    out = text.translate(_PLAIN)
    out = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", out)
    out = re.sub(r"(?<![\d:])(\d{1,2}):([0-5]\d)(?![\d:])", lambda m: f"{int(m[1])}{hour}" + (f"{m[2]}{minute}" if int(m[2]) else ""), out)
    return re.sub(rf"(?<=\d)\s*({'|'.join(units)})(?![A-Za-z])", lambda m: units[m[1]], out)


# ---------------- Chinese ----------------

_ZH_RULES = (
    (r"点0(?=[1-9]分)", "点零"),
    (r"(?<=\d)\s*~\s*(?=\d)", "到"),
    (r"(?<![\dA-Za-z])-(?=\d+(?:\.\d+)?度)", "零下"),
    (r"(?<![\d.第])2(?=点|个|位|只|次|天|周|人|步|小时|分钟|公里|公斤|年(?!级)|岁|杯|份|件|张|条|句|倍|到)", "两"),
)


def chinese_words(text: str) -> str:
    """Expects Simplified Chinese."""
    out = _common(text, "zh")
    for pattern, spoken in _ZH_RULES:
        out = re.sub(pattern, spoken, out)
    # telephone numbers and codes, one digit after the other
    return re.sub(r"(?<![\d.])0\d{4,}", lambda m: "".join("零一二三四五六七八九"[int(d)] for d in m[0]), out)


# ---------------- Japanese ----------------

_JA_THINGS = "ひとつ ふたつ みっつ よっつ いつつ むっつ ななつ やっつ ここのつ とお".split()
_JA_DAYS = {
    2: "ふつか", 3: "みっか", 4: "よっか", 5: "いつか", 6: "むいか", 7: "なのか", 8: "ようか", 9: "ここのか",
    10: "とおか", 14: "じゅうよっか", 20: "はつか", 24: "にじゅうよっか",
}  # fmt: skip
_JA_SHORTENED = {"いち": "いっ", "ろく": "ろっ", "はち": "はっ", "じゅう": "じゅっ", "ひゃく": "ひゃっ"}
_JA_SOUNDS = {"分": ("ふん", "ぷん"), "歩": ("ほ", "ぽ"), "回": ("かい", "かい")}


def _ja_date(m: re.Match[str]) -> str:
    month, day = m[1], m[2]
    first = "ついたち" if month else "いちにち"
    spoken = "" if not day else first if day == "1" else _JA_DAYS.get(int(day)) or f"{_kana(day)}にち"
    return (_irregular(_kana(month), "月") + "がつ" if month else "") + spoken


def _ja_counted(m: re.Match[str]) -> str:
    n, unit, during = int(m[1]), m[2], "かん" if m[3] else ""
    if unit == "つ":
        return _JA_THINGS[n - 1] if 1 <= n <= 10 else m[0]
    if unit == "人" and n in (1, 2):
        return ("ひとり", "ふたり")[n - 1]
    number = _kana(m[1])
    if unit in "時人":
        return _irregular(number, unit) + {"時": "じ", "人": "にん"}[unit] + during
    soft, hard = _JA_SOUNDS[unit]
    for full, short in _JA_SHORTENED.items():
        if number.endswith(full):
            return number[: -len(full)] + short + hard + during
    return number + (hard if number.endswith("ん") else soft) + during


def _irregular(number: str, unit: str) -> str:
    """四時 よじ, 七時 しちじ, 九月 くがつ, 四人 よにん"""
    changes = {"時": {"よん": "よ", "なな": "しち", "きゅう": "く"}, "月": {"よん": "し", "なな": "しち", "きゅう": "く"}, "人": {"よん": "よ"}}
    for full, short in changes[unit].items():
        if number.endswith(full):
            return number[: -len(full)] + short
    return number


def _kana(digits: str) -> str:
    from misaki.num2kana import Convert

    return Convert(str(int(digits))).replace(" ", "")


def japanese_words(text: str) -> str:
    out = _common(text, "ja")
    out = re.sub(r"(?<!\d)-(?=\d)", "マイナス", out)
    out = re.sub(r"(?<!\d)(1[0-2]|0?[1-9])月(?:(3[01]|[12]\d|0?[1-9])日)?", _ja_date, out)
    out = re.sub(r"(?<!\d)()(3[01]|[12]\d|0?[1-9])日", _ja_date, out)
    return re.sub(r"(?<![\d.])(\d+)(時|分|人|つ|歩|回)(間)?", _ja_counted, out)


# ---------------- Phonemes ----------------


@cache  # once
def espeak_reads_any_folder() -> None:
    """Windows. espeak-ng cannot open a path with a folder such as 小明 in it, and then ends this whole process without a word.
    From the folder this service runs in, the rest of the path is always in English."""
    from phonemizer.backend.espeak.api import EspeakAPI

    usual = getattr(EspeakAPI, "_data_path_argument", None)
    if usual is None:  # another version of phonemizer: folders with English names go on working
        return

    def from_here(data_path, *rest) -> bytes:
        try:
            path = os.path.relpath(data_path)
        except ValueError:  # on another drive
            path = str(data_path)
        if path.isascii() and len(path) < 160:  # it keeps no longer ones
            return path.encode()
        if str(data_path).isascii():
            return usual(data_path, *rest)
        raise RuntimeError(f"espeak-ng cannot read its files in {data_path}. Move voice-cpu to a folder with an English name")

    EspeakAPI._data_path_argument = staticmethod(from_here)


def english() -> Callable[[str], str]:
    from misaki.espeak import EspeakFallback

    if sys.platform == "win32":
        espeak_reads_any_folder()
    espeak = EspeakFallback(british=False)

    def to_phonemes(text: str) -> str:
        with _espeak_lock:
            return espeak(SimpleNamespace(text=text))[0] or ""

    return to_phonemes


def chinese() -> Callable[[str], str]:
    from misaki.zh import ZHG2P
    from opencc import OpenCC

    # Words are looked up in Simplified Chinese. In Traditional, 銀行 and 睡不著覺 are not found and get the wrong reading.
    simplified, g2p = OpenCC("tw2s"), ZHG2P(version="1.1", en_callable=english())
    return lambda text: g2p(chinese_words(simplified.convert(text)))[0]


def japanese() -> Callable[[str], str]:
    from misaki.cutlet import Cutlet

    g2p, en = Cutlet(), english()

    def to_phonemes(text: str) -> str:
        parts = re.split(f"({_ENGLISH})", japanese_words(text))
        spoken = [en(part) if i % 2 else g2p(part.strip())[0] for i, part in enumerate(parts) if part.strip()]
        return " ".join(p for p in spoken if p)

    return to_phonemes

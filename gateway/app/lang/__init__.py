"""What the Gateway says to people, in the language of the console (C-33).

The code is written with the words for Taiwan: `tr("尚未選擇模型")`, or `tr("找不到模型「{name}」", name=name)`. English
stands in `en.py` under the same words. Simplified Chinese is made by OpenCC, with the words in `zh_cn.py` put right.
What characters say and what is written to a model never goes through here.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from contextvars import ContextVar
from functools import lru_cache

from .en import EN
from .zh_cn import after, before

logger = logging.getLogger("watchbot.lang")

LANGUAGES = ("zh-TW", "zh-CN", "en")
_chosen = ""
_asked: ContextVar[str] = ContextVar("language of the browser", default="")


def use(language: str) -> None:
    """There is one language for the whole Gateway. Empty: nobody has opened the console yet."""
    global _chosen
    _chosen = language if language in LANGUAGES else ""


def answer_like(accept_language: str) -> None:
    """What this request is answered in while no language is chosen: the one that the page has taken, see `wanted` in
    console/lang/index.js. A program that asks for none gets the first one."""
    tags = [tag.partition(";")[0].strip().lower() for tag in accept_language.split(",")]
    known = [("zh-TW" if re.search(r"\b(?:hant|tw|hk|mo)\b", tag) else "zh-CN") if re.match(r"zh\b", tag) else "en" for tag in tags if re.match(r"(?:zh|en)\b", tag)]
    _asked.set((known or ["en"])[0] if any(tag not in ("", "*") for tag in tags) else "")


def current() -> str:
    return _chosen or _asked.get() or LANGUAGES[0]


def tr(text: str, **values: object) -> str:
    now = current()
    said = EN.get(text, text) if now == "en" else simplified(text) if now == "zh-CN" else text
    return said.format(**values) if values else said


def listed(names: Iterable[str]) -> str:
    return (", " if current() == "en" else "、").join(names)


@lru_cache(maxsize=1)
def _opencc():
    try:
        import opencc

        return opencc.OpenCC("tw2sp")
    except Exception as exc:
        logger.warning("OpenCC unavailable (%s); messages stay in Traditional Chinese.", exc)
        return None


@lru_cache(maxsize=2000)
def simplified(text: str) -> str:
    """The way software is written in mainland China. Only for words of ours, never for what somebody typed."""
    converter = _opencc()
    return after(converter.convert(before(text))) if converter is not None else text

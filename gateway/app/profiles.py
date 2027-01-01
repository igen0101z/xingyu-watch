from __future__ import annotations

import base64
import copy
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from . import clock, lang as interface
from .affection_store import default_bond_profile_dict, normalize_bond_profile, strip_bond_samples
from .config import DATA_DIR, EngineMode
from .lang import tr
from .language_rules import (
    DEFAULT_JA_EXAMPLE,
    calls_master,
    common_rules,
    default_ja_persona_body,
    format_rules,
    is_whole,
    live_rules,
    name_in_subtitles,
    name_line,
    persona_rules,
    says_how_to_call,
    says_master,
    without_calling,
    without_master,
)
from .languages import SPOKEN, LanguageMode, Speech
from .storage import InFile, NotSavedError, atomic_write_bytes, backup_corrupt_file, is_there, load_json_safe

TTSMode = Literal["voice_design", "voice_clone", "preset"]
PurrStyle = Literal["heartbeat", "cat"]

PROFILES_PATH = DATA_DIR / "profiles.json"
VOICES_DIR = DATA_DIR / "voices"
CHARACTER_DEFAULTS_PATH = Path(__file__).resolve().parent / "character_defaults.json"
ENGLISH_DEFAULTS_PATH = CHARACTER_DEFAULTS_PATH.with_name("character_defaults.en.json")
PROFILES_SCHEMA_VERSION = 2
_CHAR_RE, _USER_RE = re.compile(r"\{\{\s*char\s*\}\}", re.I), re.compile(r"\{\{\s*user\s*\}\}", re.I)
_HAN_RE = re.compile("[\u3400-\u9fff]")
_TAG_RE = re.compile(r"\[[a-z]+\]")
_IN_A_SENTENCE_RE = re.compile(r"^\s*(?:\[\w+\]\s*)?[^\s「『“].*[「『“][^」』”]*$")
logger = logging.getLogger("watchbot.profiles")

_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
NOT_AN_ID = ("shared", "global", "all", "default")  # they mean everybody, where memories and tools are kept
_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")
_CHARACTER_DEFAULTS_CACHE: dict[str, dict[str, Any]] | None = None


def load_character_defaults(*, force_reload: bool = False) -> dict[str, dict[str, Any]]:
    """Load default persona/ja_persona/bond entries from `character_defaults.json`."""
    global _CHARACTER_DEFAULTS_CACHE
    if _CHARACTER_DEFAULTS_CACHE is not None and not force_reload:
        return _CHARACTER_DEFAULTS_CACHE
    if not CHARACTER_DEFAULTS_PATH.is_file():
        _CHARACTER_DEFAULTS_CACHE = {}
        return _CHARACTER_DEFAULTS_CACHE
    raw = json.loads(CHARACTER_DEFAULTS_PATH.read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for cid, entry in raw.items():
            if isinstance(entry, dict):
                out[str(cid)] = entry
    _CHARACTER_DEFAULTS_CACHE = out
    return _CHARACTER_DEFAULTS_CACHE


@lru_cache(maxsize=1)
def _english_defaults() -> dict[str, dict[str, Any]]:
    return json.loads(ENGLISH_DEFAULTS_PATH.read_text(encoding="utf-8"))


def get_character_default(profile_id: str, language: str = "") -> dict[str, Any] | None:
    """The texts of a character that comes with the program, by her exact id, in the language of the console."""
    pid = (profile_id or "").strip()
    entry = load_character_defaults().get(pid)
    if entry is None:
        return None
    english = _english_defaults().get(pid, {}) if (language or interface.current()) == "en" else {}
    return copy.deepcopy({**entry, **english})


def _checked_color(raw: str) -> str:
    """The color goes into style sheets and to the watch, so nothing but `#rrggbb` is kept."""
    color = str(raw or "").strip()
    if not _COLOR_RE.fullmatch(color):
        raise ValueError(tr("代表色格式錯誤，請使用 #rrggbb 格式，例如 #3b82f6"))
    return color.lower()


MAX_CALLED = 24


def _checked_names(raw: Any) -> dict[str, str]:
    """What a character is called in each language, without those that say nothing."""
    names = {lang: str((raw or {}).get(lang) or "").strip()[:MAX_CALLED].strip() for lang in SPOKEN}
    return {lang: name for lang, name in names.items() if name}


def _checked_styles(raw: Any) -> dict[str, str]:
    """How a character speaks in each language, without those that say nothing."""
    styles = {lang: str((raw or {}).get(lang) or "").strip() for lang in SPOKEN}
    return {lang: style for lang, style in styles.items() if style}


def _is_example(line: str) -> bool:
    """Both languages, `お帰り。||歡迎回來。`, and not a sentence about them: 請用「純日語||台灣繁體中文」格式回覆。"""
    said, both, _ = line.partition("||")
    return bool(both) and not _IN_A_SENTENCE_RE.search(said) and said.count("`") % 2 == 0


def _lines(style: str, *, examples: bool) -> str:
    """The examples, or everything else, which is a description."""
    return "\n".join(line for line in style.splitlines() if _is_example(line) == examples).strip()


def _joined(description: str | None, examples: str | None) -> str:
    """Two fields from before C-37 as one text. An example without a translation has to say that it is one."""
    rows = [line if _is_example(line) or line.startswith("例如") else f"例如：{line}" for row in (examples or "").splitlines() if (line := row.strip())]
    return "\n".join(part for part in ((description or "").strip(), *rows) if part)


# OpenAI-compatible API provider presets (Local runtimes + Cloud providers)
OPENAI_COMPAT_PRESETS: dict[str, dict[str, Any]] = {
    # Local OpenAI-compatible runtimes (C-7: grouped under 🏠 本地 alongside oMLX)
    "ollama": {
        "group": "local",
        "label": "🦙 Ollama（本機）",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
    "lmstudio": {
        "group": "local",
        "label": "🧪 LM Studio（本機）",
        "base_url": "http://127.0.0.1:1234/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
    "llamacpp": {
        "group": "local",
        "label": "⚙️ llama.cpp（本機）",
        "base_url": "http://127.0.0.1:8080/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
    "vllm": {
        "group": "local",
        "label": "🚀 vLLM（本機）",
        "base_url": "http://127.0.0.1:8000/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
    "sglang": {
        "group": "local",
        "label": "⚡ SGLang（本機）",
        "base_url": "http://127.0.0.1:30000/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
    # Cloud providers (C-20: never hardcode cloud model names; users pick from the provider's live list)
    "deepseek": {
        "group": "cloud",
        "label": "🐋 DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": True,
    },
    "xai": {
        "group": "cloud",
        "label": "🦇 xAI Grok 官方",
        "base_url": "https://api.x.ai/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": True,
    },
    "zhipu": {
        "group": "cloud",
        "label": "🦊 智譜 Z.ai (GLM)",
        "base_url": "https://api.z.ai/api/paas/v4",
        "default_model": "",
        "models": [],
        "requires_api_key": True,
    },
    "openai": {
        "group": "cloud",
        "label": "🟢 OpenAI 官方",
        "base_url": "https://api.openai.com/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": True,
    },
    "openrouter": {
        "group": "cloud",
        "label": "🔀 OpenRouter（Claude / GPT / 多模型）",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": True,
    },
    "custom": {
        "group": "cloud",
        "label": "🔌 自訂 OpenAI 相容服務",
        "base_url": "",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
}

# All supported engine modes (any character may bind to any ModelProfile / engine)
VALID_ENGINE_MODES: tuple[EngineMode, ...] = (
    "omlx",
    "hybrid",
    "gemini_live",
    "openai_compat",
    "anthropic",
    "muse_bridge",
)


def allowed_engines_for(profile_id: str) -> tuple[EngineMode, ...]:
    return VALID_ENGINE_MODES


def default_enabled_engines_for(profile_id: str, primary_engine: EngineMode) -> list[EngineMode]:
    if profile_id == "qianwen":
        return ["omlx"]
    if profile_id in ("gemini", "hajimi"):
        return ["hybrid", "gemini_live"]
    return [primary_engine]


def effective_openai_label(preset: str, custom_label: str = "") -> str:
    clean = (custom_label or "").strip()
    if clean:
        return clean
    p = (preset or "").strip().lower()
    if p == "deepseek":
        return "🐋 DeepSeek"
    if p == "xai":
        return "🦇 xAI Grok"
    if p == "zhipu":
        return "🦊 智譜 GLM"
    if p == "openai":
        return "🟢 OpenAI"
    if p == "openrouter":
        return "🔀 OpenRouter"
    return "🔌 OpenAI 相容"


def build_default_custom_prompt() -> str:
    """For a character nobody has written anything about yet. Her name and all rules are added when it is used."""
    if interface.current() == "en":
        return "A caring companion: warm, bright and funny, and as easy to talk to as a good friend."
    return "貼心的隨身夥伴，溫柔、聰明、風趣，像好朋友一樣自然地聊天。"


class CharacterProfile(BaseModel):
    id: str
    template: str = ""  # which of the characters that come with the program she was made from (C-39)
    name: str
    badge: str = "✨"
    tagline: str = ""
    avatar_id: str = "qianwen"  # maps to Watch built-in theme & data/rigs/<avatar_id>/
    theme_color: str = "#3b82f6"
    engine: EngineMode = "omlx"
    model_profile_id: str = ""  # Bound reusable ModelProfile ID (e.g. "qwen", "gemini", "deepseek")
    voice_profile_id: str = ""  # Bound reusable VoiceProfile ID (data/voice_profiles.json)
    enabled_engines: list[EngineMode] | None = None  # Custom subset of engines shown in UI for this character
    language_mode: LanguageMode = "zh"  # what she speaks
    purr_style: PurrStyle = "heartbeat"  # "heartbeat" | "cat" (Watch long-press haptics)
    # What she is called when she speaks: {"ja": "シモツキ", "en": "Shimotsuki"}. `name` stands on every screen, whatever language
    # it is in, and is also what she is called in the languages that are missing here (C-36).
    called: dict[str, str] = Field(default_factory=dict)
    system_prompt: str = ""
    bond: dict[str, Any] | None = None  # Per-character 5-stage bond profile (None -> generic default)
    # How she speaks in each language, only where the persona is not enough: 自稱「わたくし」. Lines with `||` are examples (C-37)
    speaking: dict[str, str] = Field(default_factory=dict)
    # Per-character OpenAI-compatible API endpoint (DeepSeek / OpenAI / OpenRouter / custom relays)
    openai_preset: str = "deepseek"
    openai_label: str = ""  # Custom display tag for openai_compat button (e.g. "🐋 DeepSeek")
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = ""
    openai_temperature: float = 0.75
    openai_max_tokens: int = 320
    # Voice settings
    tts_mode: TTSMode = "voice_design"  # "voice_design" | "voice_clone"
    tts_instruct: str = ""
    tts_instruct_ja: str = ""
    ref_audio_file: str = ""  # Chinese reference audio inside gateway/data/voices/
    ref_text: str = ""  # verbatim transcript for Chinese Qwen3-TTS-Base cloning
    ref_audio_file_ja: str = ""  # Japanese reference audio inside gateway/data/voices/
    ref_text_ja: str = ""  # verbatim Japanese transcript for Qwen3-TTS-Base cloning
    gemini_voice_name: str = "Aoede"
    mcp_enabled: bool = True  # Per-character master switch for authorized MCP tools

    @model_validator(mode="before")
    @classmethod
    def _from_before(cls, data: Any) -> Any:
        """There were settings for Japanese and nothing for other languages (before C-36 and C-37)."""
        if isinstance(data, dict) and "called" not in data and "ja_name_kana" in data:
            data = {**data, "called": {"ja": data["ja_name_kana"]}}
        if isinstance(data, dict) and "speaking" not in data and ("ja_persona" in data or "ja_example" in data):
            data = {**data, "speaking": {"ja": _joined(data.get("ja_persona"), data.get("ja_example"))}}
        return data

    @field_validator("called", mode="before")
    @classmethod
    def _names(cls, value: Any) -> dict[str, str]:
        return _checked_names(value)

    @field_validator("speaking", mode="before")
    @classmethod
    def _styles(cls, value: Any) -> dict[str, str]:
        return _checked_styles(value)

    # These are written into the file too: an older version finds them there, and the original console uses them
    @computed_field
    @property
    def ja_name_kana(self) -> str:
        return self.called.get("ja", "")

    @computed_field
    @property
    def ja_persona(self) -> str:
        return _lines(self.speaking.get("ja", ""), examples=False)

    @computed_field
    @property
    def ja_example(self) -> str:
        return _lines(self.speaking.get("ja", ""), examples=True)


class CharacterProfileCreate(BaseModel):
    id: str | None = None
    template: str = ""  # whatever is not said here is taken from that character
    name: str
    avatar_id: str | None = None  # which drawing; "none" for none. Left out: the one with her id, if there is one
    badge: str | None = None
    tagline: str = ""
    theme_color: str | None = None
    engine: EngineMode = "openai_compat"
    model_profile_id: str | None = None
    voice_profile_id: str | None = None
    enabled_engines: list[EngineMode] | None = None
    language_mode: LanguageMode | None = None  # left out: the one of the console
    purr_style: PurrStyle | None = None
    called: dict[str, str] | None = None
    ja_name_kana: str = ""
    system_prompt: str = ""
    bond: dict[str, Any] | None = None
    speaking: dict[str, str] | None = None
    ja_persona: str = ""
    ja_example: str = ""
    openai_preset: str = "deepseek"
    openai_label: str = ""
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = ""
    openai_temperature: float = Field(default=0.75, ge=0.0, le=2.0)
    openai_max_tokens: int = Field(default=320, ge=64, le=2048)
    tts_mode: TTSMode = "voice_design"
    tts_instruct: str = ""
    tts_instruct_ja: str = ""
    gemini_voice_name: str = ""
    mcp_enabled: bool = True


class CharacterProfileUpdate(BaseModel):
    name: str | None = None
    badge: str | None = None
    tagline: str | None = None
    avatar_id: str | None = None
    theme_color: str | None = None
    engine: EngineMode | None = None
    model_profile_id: str | None = None
    voice_profile_id: str | None = None
    enabled_engines: list[EngineMode] | None = None
    language_mode: LanguageMode | None = None
    purr_style: PurrStyle | None = None
    called: dict[LanguageMode, str] | None = None  # only those that change
    ja_name_kana: str | None = None
    system_prompt: str | None = None
    bond: dict[str, Any] | None = None
    speaking: dict[LanguageMode, str] | None = None  # only those that change
    ja_persona: str | None = None
    ja_example: str | None = None
    openai_preset: str | None = None
    openai_label: str | None = None
    openai_base_url: str | None = None
    openai_api_key: str | None = None
    openai_model: str | None = None
    openai_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    openai_max_tokens: int | None = Field(default=None, ge=64, le=2048)
    tts_mode: TTSMode | None = None
    tts_instruct: str | None = None
    tts_instruct_ja: str | None = None
    ref_text: str | None = None
    ref_text_ja: str | None = None
    gemini_voice_name: str | None = None
    mcp_enabled: bool | None = None


def format_current_time(now: datetime | None = None) -> str:
    """The date and the time where the user is, in Traditional Chinese."""
    dt = clock.local(now)
    weekdays = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")
    h = dt.hour
    if h < 5:
        period = "凌晨"
    elif h < 8:
        period = "清晨"
    elif h < 11:
        period = "上午"
    elif h < 14:
        period = "中午"
    elif h < 18:
        period = "下午"
    elif h < 21:
        period = "晚上"
    else:
        period = "深夜"
    this_mon = dt.date() - timedelta(days=dt.weekday())
    this_sun = this_mon + timedelta(days=6)
    next_mon = this_mon + timedelta(days=7)
    next_sun = this_mon + timedelta(days=13)
    week_span = (
        f"（本週 {this_mon.month}/{this_mon.day} 週一～{this_sun.month}/{this_sun.day} 週日；"
        f"下週 {next_mon.month}/{next_mon.day} 週一～{next_sun.month}/{next_sun.day} 週日）"
    )
    return f"{dt.year}年{dt.month}月{dt.day}日（{weekdays[dt.weekday()]}）{dt:%H:%M} {period}（{clock.place(dt)}）{week_span}"


def format_compact_time(now: datetime | None = None) -> str:
    """Return a concise time tag for the latest user turn (e.g. `12/19 週六 16:33`)."""
    dt = clock.local(now)
    weekdays = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")
    return f"{dt.month}/{dt.day} {weekdays[dt.weekday()]} {dt:%H:%M}"


def format_conversation_gap(gap_seconds: float) -> str:
    """Format a conversation gap duration in natural Traditional Chinese."""
    secs = max(0.0, float(gap_seconds))
    if secs >= 86400.0:
        days = max(1, round(secs / 86400.0))
        return f"約 {days} 天"
    if secs >= 3600.0:
        hours = max(1, round(secs / 3600.0))
        return f"約 {hours} 小時"
    mins = max(1, round(secs / 60.0))
    return f"約 {mins} 分鐘"


def annotate_user_message_with_time(
    user_text: str,
    *,
    now: datetime | None = None,
    prev_timestamp: float | None = None,
    gap_threshold_hours: float = 3.0,
) -> str:
    """Attach a transient current-time suffix (and optional gap reminder prefix) to an LLM-bound user message copy.

    Never persisted to chat history and never shown in user transcript subtitles.
    """
    txt = str(user_text or "")
    if "（現在時間：" in txt:
        return txt
    dt = clock.local(now)
    now_ts = dt.timestamp()
    prefix = ""
    if (
        prev_timestamp is not None
        and prev_timestamp > 0
        and gap_threshold_hours > 0
    ):
        gap_sec = now_ts - float(prev_timestamp)
        if gap_sec >= float(gap_threshold_hours) * 3600.0:
            prefix = f"（距離上一段對話已經過了{format_conversation_gap(gap_sec)}，以上是先前的對話）\n"
    suffix = f"（現在時間：{format_compact_time(dt)}）"
    return f"{prefix}{txt}\n{suffix}" if txt else f"{prefix}{suffix}"


DYNAMIC_PROMPT_MARKER = "【目前即時時間】"


def split_system_prompt_for_caching(sys_text: str) -> tuple[str, str]:
    """Split a system prompt into `(static_prefix, dynamic_tail)` at `DYNAMIC_PROMPT_MARKER`.

    Keeping the per-minute clock and live watch telemetry in `dynamic_tail` allows
    Anthropic Prompt Caching and prefix KV caches (Gemini / DeepSeek / Grok / oMLX)
    to reuse the entire persona + bilingual rules + memory prefix across turns.
    """
    txt = (sys_text or "").strip()
    if not txt or DYNAMIC_PROMPT_MARKER not in txt:
        return txt, ""
    idx = txt.index(DYNAMIC_PROMPT_MARKER)
    static_part = txt[:idx].rstrip()
    dynamic_part = txt[idx:].strip()
    if not static_part:
        return txt, ""
    return static_part, dynamic_part


def build_effective_system_prompt(
    profile: CharacterProfile,
    speech: Speech | None = None,
    *,
    for_live_audio: bool = False,
    memory_block: str = "",
    telemetry_block: str = "",
    affection_block: str = "",
    now: datetime | None = None,
) -> str:
    """Build the runtime system prompt with cache-friendly ordering:
    static persona & language rules -> semi-static memory/bond -> dynamic clock & watch telemetry tail.
    """
    speech = speech or Speech(profile.language_mode)
    name, called = profile.name, profile.called.get(speech.say, "")

    def filled(text: str) -> str:
        """Character cards from elsewhere have these in place of the names."""
        return _USER_RE.sub("使用者", _CHAR_RE.sub(lambda _: called or name, text or "")).strip()

    persona, style = filled(profile.system_prompt), profile.speaking.get(speech.say, "")
    if persona and not says_master(persona):
        style, affection_block = _in_her_words(profile, persona, style, affection_block)
    style = filled(style)
    description, example = _lines(style, examples=False), _lines(style, examples=True)
    if not speech.translated or (speech.reads == "zh") != bool(_HAN_RE.search(example.partition("\n")[0].partition("||")[2])):
        # Its subtitles are in another language than those she has now. What she says there is still how she speaks.
        if example and not is_whole(description):
            said = " ".join(_TAG_RE.sub("", line.partition("||")[0]).strip() for line in example.splitlines())
            description = f"{description}\n例如：{said}".strip()
        example = ""
    master = says_master(persona, style)

    def ours(rules: str) -> str:
        return rules if master else without_master(rules)

    mem_section = f"\n\n{memory_block.strip()}" if memory_block and memory_block.strip() else ""
    aff_section = strip_bond_samples(f"\n\n{filled(affection_block)}", speech.say) if affection_block and affection_block.strip() else ""
    dynamic_tail = ours(
        f"\n\n{DYNAMIC_PROMPT_MARKER}{format_current_time(now)}。"
        "若主人詢問現在幾點、今天幾號或星期幾，請直接以此為準；平常聊天可依時段自然關心，不需每句刻意報時。"
    )
    if telemetry_block and telemetry_block.strip():
        dynamic_tail += f"\n\n{telemetry_block.strip()}"

    lines = persona.splitlines()
    if speech.say != "ja":
        # Directives for Japanese alone (e.g. 【日語模式稱呼補充】) bleed Japanese words into every other language
        lines = [ln for ln in lines if not any(m in ln for m in ("【日語模式", "日語模式", "切換為日語", "切換成日語", "日本語模式"))]
    if speech.say != "zh":
        # Remove the instructions to write Mandarin and the Chinese examples of answers, or models drift back into Chinese,
        # above all after search results in Chinese
        lines = [
            ln
            for ln in lines
            if not ("全程" in ln and ("繁體中文" in ln or "台灣日常口語" in ln or "中文" in ln))
            and not ("情緒標籤" in ln and "例如：" in ln)
        ]
    own = "\n".join(lines).strip()
    who = name_line(speech, own, name, called)
    if speech.say == "zh":
        own = f"{own or persona}\n{description}".strip()
    in_subtitles = "" if for_live_audio else name_in_subtitles(speech, own, name, profile.called)
    static = "\n".join(filter(None, (who, in_subtitles, own, common_rules(speech, f"{persona}\n{description}", master, for_live_audio)))) + mem_section
    form = ours(live_rules(speech) if for_live_audio else format_rules(speech, example))
    if speech.say == "zh":
        return static + aff_section + form + dynamic_tail
    if speech.say == "ja" and name not in own:
        name, called = called or name, ""  # nothing above says the other one
    return static + aff_section + persona_rules(speech, name, called, description, master) + form + dynamic_tail


def _in_her_words(profile: CharacterProfile, persona: str, style: str, stage: str) -> tuple[str, str]:
    """How she speaks and the stage of the affection, when only the persona was changed: 「稱呼使用者為「阿明」」, or 「主人」 is
    just gone. What came with her still says it there. What the user wrote stays as it is, and when it has 「主人」 in it and
    the persona does not say how to call the user, nothing is changed at all."""
    ours = [first for language in interface.LANGUAGES if (first := get_character_default(profile.template or profile.id, language))]
    lines = {line for first in ours for text in first["speaking"].values() for line in text.splitlines()}
    guidances = {tier["guidance"] for first in ours for tier in first["bond"]["tiers"].values()}
    if not says_how_to_call(persona):
        written = "\n".join([stage, *(tier["guidance"] for tier in ((profile.bond or {}).get("tiers") or {}).values())])
        for guidance in guidances:
            written = written.replace(guidance, "")
        if calls_master(written) or any(says_master(row) for row in style.splitlines() if row not in lines):
            return style, stage
    rows = [row for row in style.splitlines() if row not in lines or not says_master(row) or "||" not in row]
    if len(rows) < len(style.splitlines()):  # without its first line the others have no emotion tag
        rows = [row for row in rows if row not in lines or "||" not in row]
    for guidance in guidances:
        if guidance in stage:
            stage = stage.replace(guidance, without_calling(guidance))
    return "\n".join(without_calling(row) if row in lines else row for row in rows).strip(), stage


def shown_name(first: dict[str, Any]) -> str:
    """The name of a character that comes with the program, on the pages of the console."""
    english = (first.get("called") or {}).get("en")
    return english if english and interface.current() == "en" else tr(first["name"])


def templates() -> list[dict[str, str]]:
    """Who a new character can be made from (C-39)."""
    return [
        {"id": pid, "name": shown_name(first), "about": tr(first["about"]), "theme_color": first["theme_color"]}
        for pid in load_character_defaults()
        if (first := get_character_default(pid))
    ]


NOBODY = CharacterProfile(id="", name="", avatar_id="none", engine="omlx", theme_color="#3b82f6")  # before the first character was added


def default_profiles() -> dict[str, CharacterProfile]:
    """The two characters that every Gateway had before C-39. What their entries in an old file do not say is taken from here."""
    qw_def = get_character_default("qianwen") or {}
    gm_def = get_character_default("gemini") or {}
    return {
        "qianwen": CharacterProfile(
            id="qianwen",
            name="千問",
            badge="🌸",
            tagline=str(qw_def.get("tagline") or "溫柔端莊大小姐 · 雪月星庭"),
            avatar_id="qianwen",
            theme_color="#3b82f6",
            engine="omlx",
            purr_style="heartbeat",
            called=qw_def.get("called"),
            system_prompt=str(qw_def.get("system_prompt") or build_default_custom_prompt()),
            bond=normalize_bond_profile(qw_def.get("bond")),
            speaking=qw_def.get("speaking"),
            tts_mode="voice_design",
            tts_instruct="溫婉端莊、清澈柔和的日系大小姐少女聲線，語調優雅從容、帶點輕柔氣息感與溫暖關懷，清晰標準國語發音",
            tts_instruct_ja="上品で優しく透明感のあるお嬢様系のアニメ少女の声、丁寧で落ち着いた自然な日本語発音",
            ref_audio_file="",
            ref_text="",
            ref_audio_file_ja="",
            ref_text_ja="",
            gemini_voice_name="Leda",
        ),
        "gemini": CharacterProfile(
            id="gemini",
            name="哈基米",
            badge="🐾",
            tagline=str(gm_def.get("tagline") or "活潑四角星貓娘 · Gemini"),
            avatar_id="gemini",
            theme_color="#a855f7",
            engine="hybrid",
            purr_style="cat",
            called=gm_def.get("called"),
            system_prompt=str(gm_def.get("system_prompt") or build_default_custom_prompt()),
            bond=normalize_bond_profile(gm_def.get("bond")),
            speaking=gm_def.get("speaking"),
            tts_mode="voice_design",
            tts_instruct="元氣活潑、清亮俏皮的日系動漫貓娘少女聲線，語速輕快有朝氣、帶點可愛撒嬌尾音與笑意，清晰標準國語發音",
            tts_instruct_ja="元気で明るく少し甘えた可愛い猫娘アニメ少女の声、軽快で愛らしい自然な日本語発音",
            ref_audio_file="",
            ref_text="",
            ref_audio_file_ja="",
            ref_text_ja="",
            gemini_voice_name="Zephyr",
        ),
    }


def _names_with(first: dict[str, Any], name: str) -> dict[str, str]:
    """What one of our characters is called in each language, or nothing when she has got another name."""
    ours = {"zh": first.get("name", ""), **(first.get("called") or {})}
    if name in (first.get("name"), interface.simplified(first.get("name", ""))):
        return dict(first.get("called") or {})
    return {lang: called for lang, called in ours.items() if called != name} if name and name == ours.get("en") else {}


def _names_after(prof: CharacterProfile, name: str) -> dict[str, str]:
    """What a character is called in each language after she got another name. What we called her goes with the old one."""
    first = get_character_default(prof.template or prof.id) or {}
    ours = {(lang, called) for names in ({"zh": first.get("name")}, first.get("called") or {}) for lang, called in names.items()}
    return {**_names_with(first, name), **{lang: called for lang, called in prof.called.items() if (lang, called) not in ours}}


class ProfileManager(InFile):
    """Manages multi-character profiles (千問 × 哈基米) and their Qwen3-TTS-Base reference audio clips."""

    _kept_in_file = ("_profiles", "_active_id")

    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        self._profiles: dict[str, CharacterProfile] = {}
        self._active_id: str = ""  # nobody is there until the first one is added
        self.damaged = False  # the file could not be read, so somebody may miss her characters
        self._schema_version: int = PROFILES_SCHEMA_VERSION
        self._b64_cache: dict[tuple[str, float], str] = {}
        self._load()
        self._as_in_file()

    def _load(self) -> None:
        if not is_there(PROFILES_PATH):
            self._save()
            return
        raw, was_corrupt = load_json_safe(PROFILES_PATH, kind=dict)
        if was_corrupt:
            self.damaged = True
            return
        try:
            active = raw.get("active_id")
            items = raw.get("profiles") or {}
            file_version = int(raw.get("schema_version") or 1)
            defaults = default_profiles()
            qw_default_prompt = defaults["qianwen"].system_prompt
            merged: dict[str, CharacterProfile] = {}
            migrated = False
            for pid, pdef in defaults.items():
                if pid in items and isinstance(items[pid], dict):
                    pdef_dump = pdef.model_dump()
                    if file_version >= PROFILES_SCHEMA_VERSION:
                        # Respect user-cleared fields once C-5 migration has completed
                        pdef_dump["bond"] = None
                    for new, old in (("called", ("ja_name_kana",)), ("speaking", ("ja_persona", "ja_example"))):
                        if new not in items[pid]:  # an older file: what it has for Japanese is taken over, and nothing of ours
                            for key in (new, *old):
                                del pdef_dump[key]
                    merged_data = {**pdef_dump, **items[pid], "id": pid}
                    # Gently migrate old immersion-breaking "Mac Studio" Qianwen prompt on existing deployments
                    if pid == "qianwen" and file_version < PROFILES_SCHEMA_VERSION:
                        sp = merged_data.get("system_prompt")
                        if isinstance(sp, str) and "Mac Studio" in sp:
                            merged_data["system_prompt"] = qw_default_prompt
                            migrated = True
                        if merged_data.get("tagline") == "溫柔端莊大小姐 · Mac Studio":
                            merged_data["tagline"] = "溫柔端莊大小姐 · 雪月星庭"
                            migrated = True
                    raw_engine = merged_data.get("engine", pdef.engine)
                    merged_data["engine"] = raw_engine if raw_engine in VALID_ENGINE_MODES else pdef.engine
                    merged[pid] = CharacterProfile(**merged_data)
            # Keep any additional user-added profiles too
            for pid, pdata in items.items():
                if pid not in merged and isinstance(pdata, dict):
                    merged[pid] = CharacterProfile(**{**pdata, "id": pid})

            # From before C-36: the characters that come with it know what they are called in other languages as well
            for pid, prof in merged.items():
                cdef = get_character_default(pid) or {}
                if "called" not in (items.get(pid) or {"called": 1}) and cdef.get("name") == prof.name:
                    others = {lang: name for lang, name in (cdef.get("called") or {}).items() if lang != "ja"}
                    merged[pid] = prof.model_copy(update={"called": {**others, **prof.called}})

            # One-time C-5 migration (v1 -> v2): populate the bond and how they speak Japanese for exact-ID default characters
            if file_version < PROFILES_SCHEMA_VERSION:
                char_defaults = load_character_defaults()
                for pid, prof in list(merged.items()):
                    cdef = char_defaults.get(pid)
                    if not cdef:
                        continue
                    patch_fields: dict[str, Any] = {}
                    if prof.bond is None and cdef.get("bond"):
                        patch_fields["bond"] = normalize_bond_profile(cdef.get("bond"))
                    if not prof.speaking.get("ja") and (cdef.get("speaking") or {}).get("ja"):
                        patch_fields["speaking"] = {**prof.speaking, "ja": cdef["speaking"]["ja"]}
                    if patch_fields:
                        merged[pid] = prof.model_copy(update=patch_fields)
                self._schema_version = PROFILES_SCHEMA_VERSION
                migrated = True
            else:
                self._schema_version = file_version

            self._profiles = merged
            self._active_id = active if active in merged else next(iter(merged), "")
            if migrated:
                self._save()
        except NotSavedError as exc:  # they are all there, only not in the new form
            logger.warning("The characters could not be saved: %s", exc)
        except Exception as exc:
            backup_corrupt_file(PROFILES_PATH, exc)
            self._profiles, self._active_id, self.damaged = {}, "", True

    def _file(self) -> Path:
        return PROFILES_PATH

    def _save(self) -> None:
        payload = {
            "schema_version": self._schema_version,
            "active_id": self._active_id,
            "profiles": {pid: p.model_dump() for pid, p in self._profiles.items()},
        }
        self._write_or_undo(payload)

    @property
    def active_id(self) -> str:
        return self._active_id

    @property
    def active_profile(self) -> CharacterProfile:
        return self._profiles.get(self._active_id, NOBODY)

    def all(self) -> list[CharacterProfile]:
        return list(self._profiles.values())

    def get(self, profile_id: str) -> CharacterProfile | None:
        return self._profiles.get(profile_id)

    def list_public(self) -> dict[str, Any]:
        return {
            "active_id": self._active_id,
            "profiles": [self.profile_public_dict(p) for p in self._profiles.values()],
            "openai_presets": OPENAI_COMPAT_PRESETS,
        }

    def list_watch_compact(self, model_mgr: Any = None) -> list[dict[str, Any]]:
        """Compact profile roster sent over Watch WebSocket for dynamic character pickers."""
        items: list[dict[str, Any]] = []
        for p in self._profiles.values():
            if model_mgr is not None:
                mp = model_mgr.resolve_for_character(p)
                model_name = mp.name
            elif p.engine == "omlx":
                model_name = "Qwen"
            elif p.engine in ("hybrid", "gemini_live"):
                model_name = "Gemini"
            elif p.engine == "anthropic":
                model_name = "Claude"
            else:
                model_name = (p.openai_label or "DeepSeek").strip()
            items.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "badge": p.badge,
                    "avatar_id": p.avatar_id,
                    "theme_color": p.theme_color,
                    "engine": p.engine,
                    "model_name": model_name,
                    "language_mode": p.language_mode,
                    "purr_style": p.purr_style,
                }
            )
        return items

    def effective_enabled_engines(self, profile: CharacterProfile) -> list[EngineMode]:
        raw = profile.enabled_engines
        if raw:
            valid_order: list[EngineMode] = []
            for e in raw:
                if e in VALID_ENGINE_MODES and e not in valid_order:
                    valid_order.append(e)
            if valid_order:
                if profile.engine not in valid_order:
                    valid_order.insert(0, profile.engine)
                return valid_order
        return default_enabled_engines_for(profile.id, profile.engine)

    def profile_public_dict(self, profile: CharacterProfile) -> dict[str, Any]:
        data = profile.model_dump()
        has_oai_key = bool((data.get("openai_api_key") or "").strip())
        data["openai_api_key_set"] = has_oai_key
        data["openai_api_key"] = "***" if has_oai_key else ""
        data["openai_label_display"] = effective_openai_label(profile.openai_preset, profile.openai_label)
        data["builtin"] = False  # the original console asks: everybody can be deleted
        cdef = get_character_default(profile.template or profile.id)
        data["has_character_default"] = cdef is not None
        data["default_ja_persona"] = default_ja_persona_body(profile.name, profile.ja_name_kana)
        data["default_ja_example"] = DEFAULT_JA_EXAMPLE
        data["default_bond"] = default_bond_profile_dict()
        data["character_default_bond"] = (
            normalize_bond_profile(cdef.get("bond")) if cdef and cdef.get("bond") else None
        )
        data["allowed_engines"] = self.effective_enabled_engines(profile)
        data["enabled_engines"] = self.effective_enabled_engines(profile)
        ref_path = self.get_ref_audio_path(profile, lang="zh")
        data["has_ref_audio"] = ref_path is not None and ref_path.exists()
        data["ref_audio_size"] = ref_path.stat().st_size if data["has_ref_audio"] and ref_path else 0
        ref_path_ja = self.get_ref_audio_path(profile, lang="ja")
        data["has_ref_audio_ja"] = ref_path_ja is not None and ref_path_ja.exists()
        data["ref_audio_size_ja"] = ref_path_ja.stat().st_size if data["has_ref_audio_ja"] and ref_path_ja else 0
        return data

    def _generate_unique_id(
        self,
        requested_id: str | None,
        preset: str,
        name: str,
        *,
        model_profile_id: str = "",
        engine: str = "",
        leftovers: Callable[[str], bool] | None = None,
    ) -> str:
        raw = (requested_id or "").strip().lower()
        if not raw:
            ascii_name = _SLUG_SAFE_RE.sub("_", name.strip().lower()).strip("_")
            mp_slug = _SLUG_SAFE_RE.sub("_", (model_profile_id or "").strip().lower()).strip("_")
            if len(ascii_name) >= 2:
                base = ascii_name
            elif len(mp_slug) >= 2:
                base = mp_slug
            elif engine == "openai_compat" and preset and preset != "custom":
                base = preset
            else:
                base = "char"
        else:
            base = _SLUG_SAFE_RE.sub("_", raw).strip("_") or "char"
        base = base[:24]
        taken = {*NOT_AN_ID, *self._profiles}
        if not raw:
            # An id made from the model name (e.g. "gemini") must not turn an empty character into one of ours, not even
            # when she has got the same name. Whoever wants one of ours says so: with the template, or with her id.
            taken |= set(load_character_defaults())

        def free(cid: str) -> bool:
            if cid in taken:
                return False
            # Characters used to leave their conversation behind when they were deleted. Nobody inherits that by accident.
            return bool(raw) or leftovers is None or not leftovers(cid)

        candidate = base
        idx = 2
        while not free(candidate):
            candidate = f"{base}_{idx}"
            idx += 1
        return candidate

    def create(self, req: CharacterProfileCreate, *, leftovers: Callable[[str], bool] | None = None) -> CharacterProfile:
        name = (req.name or "").strip()
        if not name:
            raise ValueError(tr("請輸入角色名稱"))
        if req.template and get_character_default(req.template) is None:
            raise ValueError(tr("找不到此模板"))
        preset_key = (req.openai_preset or "deepseek").strip().lower()
        preset_info = OPENAI_COMPAT_PRESETS.get(preset_key, OPENAI_COMPAT_PRESETS["custom"])
        pid = self._generate_unique_id(
            req.id or req.template,
            preset_key,
            name,
            model_profile_id=req.model_profile_id or "",
            engine=req.engine,
            leftovers=leftovers,
        )
        base_url = (req.openai_base_url or "").strip() or str(preset_info.get("base_url") or "")
        model = (req.openai_model or "").strip() or str(preset_info.get("default_model") or "")
        first = get_character_default(req.template or pid) or {}
        if not req.template and first.get("name") != name:
            first = {}  # same id, different character: use the generic texts
        theme_color = _checked_color(req.theme_color or first.get("theme_color") or "#06b6d4")
        voice = first.get("voice") or {}
        prompt = (req.system_prompt or "").strip() or first.get("system_prompt") or build_default_custom_prompt()
        tagline = (req.tagline or "").strip() or first.get("tagline") or f"{preset_info.get('label', '自訂角色')}"
        in_japanese = _joined(req.ja_persona, req.ja_example)
        eff_enabled = list(dict.fromkeys(req.enabled_engines)) if req.enabled_engines else [req.engine]
        eff_engine = req.engine if req.engine in eff_enabled else eff_enabled[0]
        prof = CharacterProfile(
            id=pid,
            template=req.template,
            name=name[:20],
            badge=(req.badge or first.get("badge") or "✨").strip()[:4] or "✨",
            tagline=tagline[:40],
            avatar_id=req.avatar_id or req.template or pid,
            theme_color=theme_color,
            engine=eff_engine,
            model_profile_id=(req.model_profile_id or "").strip(),
            voice_profile_id=(req.voice_profile_id or "").strip(),
            enabled_engines=eff_enabled,
            language_mode=req.language_mode or "zh",
            purr_style=req.purr_style or first.get("purr_style") or "heartbeat",
            called={**_names_with(first, name), **({"ja": req.ja_name_kana} if req.ja_name_kana else {}), **(req.called or {})},
            system_prompt=prompt,
            bond=normalize_bond_profile(req.bond if req.bond is not None else first.get("bond")),
            speaking={**(first.get("speaking") or {}), **({"ja": in_japanese} if in_japanese else {}), **(req.speaking or {})},
            openai_preset=preset_key if preset_key in OPENAI_COMPAT_PRESETS else "custom",
            openai_label=(req.openai_label or "").strip()[:24],
            openai_base_url=base_url,
            openai_api_key=(req.openai_api_key or "").strip(),
            openai_model=model,
            openai_temperature=req.openai_temperature,
            openai_max_tokens=req.openai_max_tokens,
            tts_mode=req.tts_mode,
            tts_instruct=(req.tts_instruct or "").strip()
            or voice.get("zh")
            or "清亮溫柔、自然親切的日系動漫少女聲線，語速從容清晰，標準國語發音",
            tts_instruct_ja=(req.tts_instruct_ja or "").strip()
            or voice.get("ja")
            or "落ち着いた優しく透明感のあるアニメ少女の声、自然な日本語発音",
            gemini_voice_name=req.gemini_voice_name or first.get("gemini_voice_name") or "Aoede",
        )
        self._profiles[pid] = prof
        self._active_id = self._active_id or pid
        self._save()
        return prof

    def check_removable(self, profile_id: str) -> None:
        if profile_id not in self._profiles:
            raise KeyError(f"Unknown profile: {profile_id}")

    def delete(self, profile_id: str) -> bool:
        self.check_removable(profile_id)
        self._profiles = {pid: prof for pid, prof in self._profiles.items() if pid != profile_id}
        if self._active_id == profile_id:
            self._active_id = next(iter(self._profiles), "")
        self._save()
        return True

    def activate(self, profile_id: str) -> CharacterProfile:
        if profile_id not in self._profiles:
            raise KeyError(f"Unknown profile: {profile_id}")
        self._active_id = profile_id
        self._save()
        return self._profiles[profile_id]

    def reset_prompt_to_default(self, profile_id: str) -> CharacterProfile:
        """Who a character is and how she speaks, as when she came. Voice clips and settings stay."""
        if profile_id not in self._profiles:
            raise KeyError(f"Unknown profile: {profile_id}")
        prof = self._profiles[profile_id]
        cdef = get_character_default(prof.template or profile_id) or {}
        upd: dict[str, Any] = {
            "system_prompt": cdef.get("system_prompt") or build_default_custom_prompt(),
            "speaking": _checked_styles(cdef.get("speaking")),
        }
        if cdef.get("tagline"):
            upd["tagline"] = str(cdef["tagline"])[:40]
        updated = prof.model_copy(update=upd)
        self._profiles[profile_id] = updated
        self._save()
        return updated

    def update(self, profile_id: str, patch: CharacterProfileUpdate) -> CharacterProfile:
        if profile_id not in self._profiles:
            raise KeyError(f"Unknown profile: {profile_id}")
        prof = self._profiles[profile_id]
        updates = patch.model_dump(exclude_none=True)
        if "bond" in patch.model_fields_set and patch.bond is None:
            updates["bond"] = None
        elif "bond" in updates:
            updates["bond"] = normalize_bond_profile(updates["bond"])
        # The same limits as for a new character
        if "name" in updates:
            updates["name"] = str(updates["name"]).strip()[:20]
            if not updates["name"]:
                raise ValueError(tr("請輸入角色名稱"))
        if "badge" in updates:
            updates["badge"] = str(updates["badge"]).strip()[:4] or "✨"
        if "ja_name_kana" in updates:
            updates["called"] = {"ja": updates.pop("ja_name_kana"), **updates.get("called", {})}
        kept = _names_after(prof, updates["name"]) if updates.get("name", prof.name) != prof.name else prof.called
        updates["called"] = _checked_names({**kept, **updates.get("called", {})})
        if "theme_color" in updates:
            updates["theme_color"] = _checked_color(updates["theme_color"])
        styles = updates.pop("speaking", {})
        if "ja_persona" in updates or "ja_example" in updates:
            styles = {"ja": _joined(updates.pop("ja_persona", prof.ja_persona), updates.pop("ja_example", prof.ja_example)), **styles}
        if styles:
            updates["speaking"] = _checked_styles({**prof.speaking, **styles})
        if updates.get("openai_api_key") == "***":
            updates.pop("openai_api_key", None)
        if "openai_label" in updates:
            updates["openai_label"] = str(updates["openai_label"]).strip()[:24]
        if "enabled_engines" in updates:
            dedup: list[EngineMode] = []
            for e in updates["enabled_engines"]:
                if e in VALID_ENGINE_MODES and e not in dedup:
                    dedup.append(e)
            if not dedup:
                dedup = default_enabled_engines_for(profile_id, prof.engine)
            updates["enabled_engines"] = dedup
            target_eng = updates.get("engine", prof.engine)
            if target_eng not in dedup:
                updates["engine"] = dedup[0]
        elif "engine" in updates:
            if "model_profile_id" not in updates:
                current_allowed = self.effective_enabled_engines(prof)
                if updates["engine"] not in current_allowed:
                    updates["engine"] = current_allowed[0]
        updated = prof.model_copy(update=updates)
        self._profiles[profile_id] = updated
        self._save()
        return updated

    def save_ref_audio(
        self,
        profile_id: str,
        original_name: str,
        content: bytes,
        lang: LanguageMode = "zh",
    ) -> CharacterProfile:
        if profile_id not in self._profiles:
            raise KeyError(f"Unknown profile: {profile_id}")
        if not content:
            raise ValueError(tr("音檔沒有內容"))
        if len(content) > 18 * 1024 * 1024:
            raise ValueError(tr("參考音檔不得超過 18 MB"))

        ext = Path(original_name).suffix.lower()
        if ext not in (".wav", ".mp3", ".m4a", ".flac", ".ogg"):
            ext = ".wav"
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        suffix = "_ref_ja" if lang == "ja" else "_ref"
        safe_name = f"{profile_id}{suffix}{ext}"
        dest = VOICES_DIR / safe_name
        atomic_write_bytes(dest, content)

        # Invalidate cache for this profile
        self._b64_cache = {k: v for k, v in self._b64_cache.items() if k[0] != str(dest)}

        prof = self._profiles[profile_id]
        field_name = "ref_audio_file_ja" if lang == "ja" else "ref_audio_file"
        updated = prof.model_copy(update={field_name: safe_name, "tts_mode": "voice_clone"})
        self._profiles[profile_id] = updated
        self._save()
        return updated

    def get_ref_audio_path(self, profile: CharacterProfile, lang: LanguageMode = "zh") -> Path | None:
        raw_name = profile.ref_audio_file_ja if lang == "ja" else profile.ref_audio_file
        if not raw_name:
            return None
        p = VOICES_DIR / Path(raw_name).name
        return p if p.exists() else None

    def get_ref_audio_base64(self, profile: CharacterProfile, lang: LanguageMode = "zh") -> str | None:
        p = self.get_ref_audio_path(profile, lang=lang)
        if p is None:
            return None
        key = (str(p), p.stat().st_mtime)
        if key not in self._b64_cache:
            self._b64_cache[key] = base64.b64encode(p.read_bytes()).decode("ascii")
        return self._b64_cache[key]

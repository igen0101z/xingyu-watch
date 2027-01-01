from __future__ import annotations

import base64
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import config as _cfg_mod
from . import profiles as _profiles_mod
from .lang import listed, tr
from .languages import SPOKEN, LanguageMode
from .profiles import CharacterProfile, ProfileManager, TTSMode, get_character_default
from .storage import InFile, NotSavedError, atomic_write_bytes, backup_corrupt_file, is_there, load_json_safe

VOICE_PROFILES_PATH: Path | None = None
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
_ALLOWED_AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".flac", ".ogg")
_MAX_AUDIO_BYTES = 18 * 1024 * 1024

SUPPORTED_VOICE_LANGUAGES: tuple[str, ...] = SPOKEN
VoiceLangSource = Literal["", "voice_design", "voice_clone", "preset"]
_VALID_LANG_SOURCES: frozenset[str] = frozenset({"", "voice_design", "voice_clone", "preset"})

DEFAULT_PRESET_VOICE_ZH = "Serena"
DEFAULT_PRESET_VOICE_JA = "Ono_Anna"
DEFAULT_PRESET_VOICE_EN = "Ryan"
DEFAULT_PRESET_VOICES: dict[str, str] = {
    "zh": DEFAULT_PRESET_VOICE_ZH,
    "ja": DEFAULT_PRESET_VOICE_JA,
    "en": DEFAULT_PRESET_VOICE_EN,
}

# Official Qwen3-TTS CustomVoice 9 built-in speakers (native language labelled; official docs recommend native matching)
QWEN3_TTS_PRESET_VOICES: tuple[dict[str, str], ...] = (
    {"id": "Serena", "native_lang": "中文", "label": "Serena（中文・溫柔年輕女聲，中文預設）"},
    {"id": "Vivian", "native_lang": "中文", "label": "Vivian（中文・明亮帶個性女聲）"},
    {"id": "Uncle_Fu", "native_lang": "中文", "label": "Uncle_Fu（中文・低沉溫潤成熟男聲）"},
    {"id": "Dylan", "native_lang": "中文／北京腔", "label": "Dylan（中文北京腔・清爽青年男聲）"},
    {"id": "Eric", "native_lang": "中文／四川腔", "label": "Eric（中文四川腔・活潑微啞男聲）"},
    {"id": "Ono_Anna", "native_lang": "日語", "label": "Ono_Anna（日語・輕快俏皮女聲，日語預設）"},
    {"id": "Ryan", "native_lang": "英語", "label": "Ryan（英語・節奏明快男聲）"},
    {"id": "Aiden", "native_lang": "英語", "label": "Aiden（英語・陽光清朗美式男聲）"},
    {"id": "Sohee", "native_lang": "韓語", "label": "Sohee（韓語・溫暖富情感女聲）"},
)


def preset_voices() -> list[dict[str, str]]:
    """For the pages, in their language."""
    return [{**v, "native_lang": tr(v["native_lang"]), "label": tr(v["label"])} for v in QWEN3_TTS_PRESET_VOICES]


VALID_QWEN3_PRESET_VOICE_IDS: frozenset[str] = frozenset(v["id"] for v in QWEN3_TTS_PRESET_VOICES)


def _resolve_voice_profiles_path() -> Path:
    if VOICE_PROFILES_PATH is not None:
        return VOICE_PROFILES_PATH
    return _cfg_mod.DATA_DIR / "voice_profiles.json"


def _resolve_voices_dir() -> Path:
    return _profiles_mod.VOICES_DIR


def _ref_audio_file_exists(filename: str) -> bool:
    if not (filename or "").strip():
        return False
    return (_resolve_voices_dir() / Path(filename).name).is_file()


def _normalize_backup_voices(raw: dict[str, Any] | None) -> dict[str, str]:
    """Normalize language-keyed backup voice mapping (e.g. {'zh': 'zf_001', 'ja': 'jf_alpha'})."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for raw_k, raw_v in raw.items():
        k = str(raw_k or "").strip().lower()[:16]
        v = str(raw_v or "").strip()[:64]
        if k in SUPPORTED_VOICE_LANGUAGES and v:
            out[k] = v
    return out


def derive_ja_source_from_legacy(
    tts_mode: str,
    *,
    has_zh_ref: bool,
    has_ja_ref: bool,
    tts_instruct_ja: str,
) -> VoiceLangSource:
    """Map legacy single `tts_mode` + per-language fields onto `languages['ja'].source` (C-19 table)."""
    mode = (tts_mode or "voice_design").strip()
    if mode == "preset":
        return "preset"
    if mode == "voice_design":
        return "voice_design" if (tts_instruct_ja or "").strip() else ""
    # mode == "voice_clone"
    if has_ja_ref:
        return "voice_clone"
    if has_zh_ref:
        return ""
    return "voice_design" if (tts_instruct_ja or "").strip() else ""


class VoiceLanguageConfig(BaseModel):
    """Per-language voice configuration stored inside `VoiceProfile.languages[lang]` (C-19)."""

    source: VoiceLangSource = ""
    instruct: str = ""
    ref_audio_file: str = ""
    ref_text: str = ""
    preset_voice: str = ""
    openai_voice: str = ""
    backup_voice: str = ""


class VoiceLanguagePatch(BaseModel):
    """Partial per-language update accepted inside `POST /api/voice-profiles` and `/{id}`."""

    source: VoiceLangSource | None = None
    instruct: str | None = None
    ref_text: str | None = None
    preset_voice: str | None = None
    openai_voice: str | None = None
    backup_voice: str | None = None


def _default_languages_dict() -> dict[str, VoiceLanguageConfig]:
    return {
        "zh": VoiceLanguageConfig(source="voice_design", preset_voice=DEFAULT_PRESET_VOICE_ZH),
        "ja": VoiceLanguageConfig(source="", preset_voice=DEFAULT_PRESET_VOICE_JA),
        "en": VoiceLanguageConfig(source="", preset_voice=DEFAULT_PRESET_VOICE_EN),
    }


def _normalize_languages(raw: dict[str, Any] | None) -> dict[str, VoiceLanguageConfig]:
    """Ensure `languages` contains normalized configs for every language in `SUPPORTED_VOICE_LANGUAGES`."""
    defaults = _default_languages_dict()
    src_map = raw if isinstance(raw, dict) else {}
    out: dict[str, VoiceLanguageConfig] = {}
    for lang in SUPPORTED_VOICE_LANGUAGES:
        entry = src_map.get(lang)
        if isinstance(entry, VoiceLanguageConfig):
            cfg = entry.model_copy()
        elif isinstance(entry, dict):
            cleaned = {
                "source": str(entry.get("source") or "").strip(),
                "instruct": str(entry.get("instruct") or "").strip(),
                "ref_audio_file": Path(str(entry.get("ref_audio_file") or "").strip()).name
                if str(entry.get("ref_audio_file") or "").strip()
                else "",
                "ref_text": str(entry.get("ref_text") or "").strip(),
                "preset_voice": str(entry.get("preset_voice") or "").strip()[:64],
                "openai_voice": str(entry.get("openai_voice") or "").strip()[:64],
                "backup_voice": str(entry.get("backup_voice") or "").strip()[:64],
            }
            if cleaned["source"] not in _VALID_LANG_SOURCES:
                cleaned["source"] = "voice_design" if lang == "zh" else ""
            cfg = VoiceLanguageConfig(**cleaned)
        else:
            cfg = defaults[lang]
        out[lang] = cfg
    return out


def _migrate_v1_voice_entry(vid: str, vdata: dict[str, Any]) -> VoiceProfile:
    """Convert a v1 flat voice profile dict into v2 per-language `VoiceProfile`."""
    raw_mode = str(vdata.get("tts_mode") or "voice_design").strip()
    zh_source: TTSMode = raw_mode if raw_mode in ("voice_design", "voice_clone", "preset") else "voice_design"
    zh_instruct = str(vdata.get("tts_instruct") or "").strip()
    ja_instruct = str(vdata.get("tts_instruct_ja") or "").strip()
    zh_file = Path(str(vdata.get("ref_audio_file") or "").strip()).name if str(vdata.get("ref_audio_file") or "").strip() else ""
    zh_text = str(vdata.get("ref_text") or "").strip()
    ja_file = Path(str(vdata.get("ref_audio_file_ja") or "").strip()).name if str(vdata.get("ref_audio_file_ja") or "").strip() else ""
    ja_text = str(vdata.get("ref_text_ja") or "").strip()
    zh_preset = str(vdata.get("preset_voice") or "").strip()[:64] or DEFAULT_PRESET_VOICE_ZH
    ja_preset = str(vdata.get("preset_voice_ja") or "").strip()[:64] or DEFAULT_PRESET_VOICE_JA
    zh_openai = str(vdata.get("openai_voice") or "").strip()[:64]
    ja_openai = str(vdata.get("openai_voice_ja") or "").strip()[:64]
    backup_map = _normalize_backup_voices(vdata.get("backup_voices"))

    has_zh_ref = _ref_audio_file_exists(zh_file) and bool(zh_text)
    has_ja_ref = _ref_audio_file_exists(ja_file) and bool(ja_text)
    ja_source = derive_ja_source_from_legacy(
        zh_source,
        has_zh_ref=has_zh_ref,
        has_ja_ref=has_ja_ref,
        tts_instruct_ja=ja_instruct,
    )

    name = str(vdata.get("name") or vid).strip()[:24] or vid
    return VoiceProfile(
        id=vid,
        name=name,
        languages=_normalize_languages({
            "zh": VoiceLanguageConfig(
                source=zh_source,
                instruct=zh_instruct,
                ref_audio_file=zh_file,
                ref_text=zh_text,
                preset_voice=zh_preset,
                openai_voice=zh_openai,
                backup_voice=backup_map.get("zh", ""),
            ),
            "ja": VoiceLanguageConfig(
                source=ja_source,
                instruct=ja_instruct,
                ref_audio_file=ja_file,
                ref_text=ja_text,
                preset_voice=ja_preset,
                openai_voice=ja_openai,
                backup_voice=backup_map.get("ja", ""),
            ),
        }),
    )


@dataclass
class ResolvedVoiceForLanguage:
    """Resolved voice synthesis parameters for speaking a specific target language (C-19 rules 1-4)."""

    target_lang: str
    used_lang: str
    tts_mode: TTSMode
    ref_audio_b64: str | None
    ref_audio_filename: str
    ref_text_raw: str
    instruct: str
    preset_voice: str
    openai_voice: str
    backup_voice: str


class VoiceProfile(BaseModel):
    """Reusable per-language voice profile decoupled from CharacterProfile (C-19)."""

    id: str
    name: str
    languages: dict[str, VoiceLanguageConfig] = Field(default_factory=_default_languages_dict)

    def lang_cfg(self, lang: str) -> VoiceLanguageConfig:
        if lang in self.languages:
            return self.languages[lang]
        if "zh" in self.languages:
            return self.languages["zh"]
        return _default_languages_dict()["zh"]

    # Read-only compatibility properties mirroring legacy flat attributes
    @property
    def tts_mode(self) -> TTSMode:
        src = self.lang_cfg("zh").source
        return src if src in ("voice_design", "voice_clone", "preset") else "voice_design"

    @property
    def tts_instruct(self) -> str:
        return self.lang_cfg("zh").instruct

    @property
    def tts_instruct_ja(self) -> str:
        return self.lang_cfg("ja").instruct

    @property
    def ref_audio_file(self) -> str:
        return self.lang_cfg("zh").ref_audio_file

    @property
    def ref_text(self) -> str:
        return self.lang_cfg("zh").ref_text

    @property
    def ref_audio_file_ja(self) -> str:
        return self.lang_cfg("ja").ref_audio_file

    @property
    def ref_text_ja(self) -> str:
        return self.lang_cfg("ja").ref_text

    @property
    def preset_voice(self) -> str:
        return self.lang_cfg("zh").preset_voice or DEFAULT_PRESET_VOICE_ZH

    @property
    def preset_voice_ja(self) -> str:
        return self.lang_cfg("ja").preset_voice or DEFAULT_PRESET_VOICE_JA

    @property
    def openai_voice(self) -> str:
        return self.lang_cfg("zh").openai_voice

    @property
    def openai_voice_ja(self) -> str:
        return self.lang_cfg("ja").openai_voice

    @property
    def backup_voices(self) -> dict[str, str]:
        return {
            lang: cfg.backup_voice
            for lang in SUPPORTED_VOICE_LANGUAGES
            if (cfg := self.languages.get(lang)) is not None and cfg.backup_voice
        }


class VoiceProfileCreate(BaseModel):
    id: str | None = None
    name: str
    languages: dict[str, VoiceLanguagePatch] | None = None
    # Legacy flat fields (kept until old console is removed in C-13 Stage 5)
    tts_mode: TTSMode | None = None
    tts_instruct: str | None = None
    tts_instruct_ja: str | None = None
    ref_text: str | None = None
    ref_text_ja: str | None = None
    openai_voice: str | None = None
    openai_voice_ja: str | None = None
    preset_voice: str | None = None
    preset_voice_ja: str | None = None
    backup_voices: dict[str, str] | None = None


class VoiceProfileUpdate(BaseModel):
    name: str | None = None
    languages: dict[str, VoiceLanguagePatch] | None = None
    # Legacy flat fields (unchanged values are ignored so legacy console saves never clobber per-lang source)
    tts_mode: TTSMode | None = None
    tts_instruct: str | None = None
    tts_instruct_ja: str | None = None
    ref_text: str | None = None
    ref_text_ja: str | None = None
    openai_voice: str | None = None
    openai_voice_ja: str | None = None
    preset_voice: str | None = None
    preset_voice_ja: str | None = None
    backup_voices: dict[str, str] | None = None


class VoiceProfileManager(InFile):
    """Manages reusable per-language Voice Profiles in `data/voice_profiles.json`."""

    _kept_in_file = ("_voices",)

    def __init__(self, profile_mgr: ProfileManager | None = None) -> None:
        self._voices: dict[str, VoiceProfile] = {}
        self._b64_cache: dict[tuple[str, float], str] = {}
        self._load_and_migrate(profile_mgr)
        self._as_in_file()

    @staticmethod
    def _validate_languages_keys(languages: dict[str, Any] | None) -> None:
        if languages is None:
            return
        invalid = [k for k in languages if k not in SUPPORTED_VOICE_LANGUAGES]
        if invalid:
            raise ValueError(
                tr("不支援的聲線語言代碼：{names}（目前支援：{names2}）", names=', '.join(invalid), names2=', '.join(SUPPORTED_VOICE_LANGUAGES))
            )

    def _load_and_migrate(self, profile_mgr: ProfileManager | None) -> None:
        store_path = _resolve_voice_profiles_path()
        existed = is_there(store_path)
        corrupt_loaded = False
        changed = False
        migrated_from_v1 = False

        if existed:
            raw, was_corrupt = load_json_safe(store_path, kind=dict)
            if was_corrupt:
                corrupt_loaded = True
                self._voices = {}
            else:
                try:
                    items = raw.get("voice_profiles") or {}
                    if not isinstance(items, dict):
                        items = {}
                    loaded: dict[str, VoiceProfile] = {}
                    for vid, vdata in items.items():
                        if not isinstance(vdata, dict):
                            continue
                        if isinstance(vdata.get("languages"), dict):
                            loaded[vid] = VoiceProfile(
                                id=vid,
                                name=str(vdata.get("name") or vid).strip()[:24] or vid,
                                languages=_normalize_languages(vdata.get("languages")),
                            )
                        else:
                            loaded[vid] = _migrate_v1_voice_entry(vid, vdata)
                            migrated_from_v1 = True
                            changed = True
                    self._voices = loaded
                except Exception as exc:
                    backup_corrupt_file(store_path, exc)
                    corrupt_loaded = True
                    self._voices = {}

        if migrated_from_v1 and existed and not corrupt_loaded:
            v1_backup = store_path.with_name("voice_profiles.v1.json")
            if not is_there(v1_backup):
                shutil.copy2(store_path, v1_backup)

        if profile_mgr is not None and not corrupt_loaded:
            profiles_changed = False
            for prof in list(profile_mgr._profiles.values()):
                target_vid = (prof.voice_profile_id or "").strip()
                if target_vid and target_vid in self._voices:
                    continue

                # Idempotent matching: never create duplicate voice profiles on repeated startup
                matched_id = self._find_idempotent_match(prof)
                if matched_id is not None:
                    target_vid = matched_id
                else:
                    target_vid = self._generate_unique_id(prof.id, prof.name)
                    self._voices[target_vid] = self._voice_from_character(target_vid, prof)
                    changed = True

                if prof.voice_profile_id != target_vid:
                    # Keep legacy voice fields intact on CharacterProfile; only link voice_profile_id
                    profile_mgr._profiles[prof.id] = prof.model_copy(
                        update={"voice_profile_id": target_vid}
                    )
                    profiles_changed = True

            if profiles_changed:
                profile_mgr._save()

        if not corrupt_loaded and (changed or not existed):
            self._save()

    def _find_idempotent_match(self, prof: CharacterProfile) -> str | None:
        """Return an existing VoiceProfile id matching `prof`'s legacy voice fields to prevent duplicate migration."""
        sig = (
            prof.tts_mode,
            prof.tts_instruct,
            prof.tts_instruct_ja,
            prof.ref_audio_file,
            prof.ref_text,
            prof.ref_audio_file_ja,
            prof.ref_text_ja,
        )
        same_id = self._voices.get(prof.id)
        if same_id is not None:
            same_sig = (
                same_id.tts_mode,
                same_id.tts_instruct,
                same_id.tts_instruct_ja,
                same_id.ref_audio_file,
                same_id.ref_text,
                same_id.ref_audio_file_ja,
                same_id.ref_text_ja,
            )
            if (
                same_sig == sig
                or (prof.ref_audio_file and same_id.ref_audio_file == prof.ref_audio_file)
                or (prof.ref_audio_file_ja and same_id.ref_audio_file_ja == prof.ref_audio_file_ja)
            ):
                return same_id.id

        if prof.ref_audio_file or prof.ref_audio_file_ja:
            for v in self._voices.values():
                v_sig = (
                    v.tts_mode,
                    v.tts_instruct,
                    v.tts_instruct_ja,
                    v.ref_audio_file,
                    v.ref_text,
                    v.ref_audio_file_ja,
                    v.ref_text_ja,
                )
                if v_sig == sig:
                    return v.id
        return None

    @staticmethod
    def _voice_from_character(voice_id: str, prof: CharacterProfile) -> VoiceProfile:
        base_name = (prof.name or voice_id).strip()
        label = base_name if base_name.endswith("聲線") else tr("{name}聲線", name=base_name)
        return _migrate_v1_voice_entry(
            voice_id,
            {
                "name": label[:24],
                "tts_mode": prof.tts_mode,
                "tts_instruct": prof.tts_instruct,
                "tts_instruct_ja": prof.tts_instruct_ja,
                "ref_audio_file": prof.ref_audio_file,
                "ref_text": prof.ref_text,
                "ref_audio_file_ja": prof.ref_audio_file_ja,
                "ref_text_ja": prof.ref_text_ja,
                "openai_voice": "",
                "preset_voice": DEFAULT_PRESET_VOICE_ZH,
                "preset_voice_ja": DEFAULT_PRESET_VOICE_JA,
            },
        )

    def ensure_character_voice(self, prof: CharacterProfile, profile_mgr: ProfileManager) -> VoiceProfile:
        """Ensure a newly created character has a bound VoiceProfile without duplicating existing ones."""
        existing = self.resolve_for_character(prof)
        if existing is not None:
            return existing
        vid = self._generate_unique_id(prof.id, prof.name)
        vp = self._voice_from_character(vid, prof)
        if english := (get_character_default(prof.template) or {}).get("voice", {}).get("en"):
            vp.languages["en"] = VoiceLanguageConfig(source="voice_design", instruct=english)
        self._voices[vid] = vp
        self._save()
        profile_mgr._profiles[prof.id] = prof.model_copy(update={"voice_profile_id": vid})
        profile_mgr._save()
        return vp

    def _file(self) -> Path:
        return _resolve_voice_profiles_path()

    def _save(self) -> None:
        payload = {"voice_profiles": {vid: v.model_dump() for vid, v in self._voices.items()}}
        self._write_or_undo(payload)

    def _generate_unique_id(self, requested_id: str | None, name: str) -> str:
        raw = (requested_id or "").strip().lower()
        if not raw:
            ascii_name = _SLUG_SAFE_RE.sub("_", name.strip().lower()).strip("_")
            base = ascii_name if len(ascii_name) >= 2 else "voice"
        else:
            base = _SLUG_SAFE_RE.sub("_", raw).strip("_") or "voice"
        base = base[:24]
        cand = base
        idx = 2
        while cand in self._voices or cand in ("all", "default", "shared"):
            cand = f"{base}_{idx}"
            idx += 1
        return cand

    def get(self, voice_profile_id: str | None) -> VoiceProfile | None:
        if not voice_profile_id:
            return None
        return self._voices.get(voice_profile_id)

    def resolve_for_character(self, profile: CharacterProfile | None) -> VoiceProfile | None:
        """Resolve the VoiceProfile bound to a character, or None to fall back to legacy character fields."""
        if profile is None:
            return None
        vid = (profile.voice_profile_id or "").strip()
        if vid and vid in self._voices:
            return self._voices[vid]
        return None

    def get_ref_audio_filename(self, vp: VoiceProfile, lang: LanguageMode = "zh") -> str:
        raw_name = vp.lang_cfg(lang).ref_audio_file
        return Path(raw_name).name if raw_name else ""

    def get_ref_audio_path_for_file(self, filename: str) -> Path | None:
        if not filename:
            return None
        p = _resolve_voices_dir() / Path(filename).name
        return p if p.is_file() else None

    def get_ref_audio_path(self, vp: VoiceProfile, lang: LanguageMode = "zh") -> Path | None:
        return self.get_ref_audio_path_for_file(vp.lang_cfg(lang).ref_audio_file)

    def get_ref_audio_base64_for_file(self, filename: str) -> str | None:
        p = self.get_ref_audio_path_for_file(filename)
        if p is None:
            return None
        key = (str(p), p.stat().st_mtime)
        if key not in self._b64_cache:
            self._b64_cache[key] = base64.b64encode(p.read_bytes()).decode("ascii")
        return self._b64_cache[key]

    def get_ref_audio_base64(self, vp: VoiceProfile, lang: LanguageMode = "zh") -> str | None:
        return self.get_ref_audio_base64_for_file(vp.lang_cfg(lang).ref_audio_file)

    def _slot_is_complete(self, slot: VoiceLanguageConfig) -> tuple[bool, str | None, str]:
        """Check C-19 rule 1 completeness: clone needs existing audio + ref_text; design needs instruct; preset always ok."""
        src = (slot.source or "").strip()
        if src == "preset":
            return True, None, ""
        if src == "voice_design":
            return bool((slot.instruct or "").strip()), None, ""
        if src == "voice_clone":
            b64 = self.get_ref_audio_base64_for_file(slot.ref_audio_file)
            txt = (slot.ref_text or "").strip()
            if b64 and txt:
                return True, b64, Path(slot.ref_audio_file).name
            return False, None, ""
        return False, None, ""

    def resolve_for_language(
        self,
        vp: VoiceProfile,
        target_lang: str,
        *,
        global_default_instruct: str = "",
    ) -> ResolvedVoiceForLanguage:
        """Resolve effective voice config for speaking `target_lang` following C-19 rules 1-4.

        C-36: a language without a voice of its own uses the first one there is, Chinese before the others."""
        lang = (target_lang or "zh").strip().lower()
        zh = vp.lang_cfg("zh")
        own = vp.languages.get(lang)

        # Rules 1-3: the group of the language, or else another one; without any, a voice from the general description
        used_lang, used_slot = "zh", zh
        eff_mode: TTSMode = "voice_design"
        ref_b64: str | None = None
        ref_fn = ""
        for key in (lang, "zh", *SUPPORTED_VOICE_LANGUAGES):
            slot = vp.languages.get(key)
            complete, b64, filename = self._slot_is_complete(slot) if slot is not None else (False, None, "")
            if complete:
                used_lang, used_slot, eff_mode, ref_b64, ref_fn = key, slot, slot.source, b64, filename  # type: ignore[assignment]
                break

        ref_text_raw = (used_slot.ref_text or "").strip() if eff_mode == "voice_clone" else ""
        if eff_mode == "voice_design":
            instruct = (used_slot.instruct or "").strip() or (global_default_instruct or "").strip()
        else:
            instruct = (
                (used_slot.instruct or "").strip()
                or (zh.instruct or "").strip()
                or (global_default_instruct or "").strip()
            )

        # Rule 4: regardless of which group is used:
        # - openai_voice: own -> used group -> zh -> service default (empty string here lets provider apply service default)
        # - backup_voice: own only (NEVER zh when speaking another language)
        # - preset_voice: used group's preset_voice, or language default (Serena, Ono_Anna, Ryan) if blank
        lang_preset_default = DEFAULT_PRESET_VOICES.get(used_lang, DEFAULT_PRESET_VOICE_ZH)
        resolved_preset = (used_slot.preset_voice or "").strip() or lang_preset_default
        resolved_openai = next((v for slot in (own, used_slot, zh) if slot is not None and (v := (slot.openai_voice or "").strip())), "")
        resolved_backup = (own.backup_voice or "").strip() if own is not None else ""

        return ResolvedVoiceForLanguage(
            target_lang=lang,
            used_lang=used_lang,
            tts_mode=eff_mode,
            ref_audio_b64=ref_b64 if eff_mode == "voice_clone" else None,
            ref_audio_filename=ref_fn if eff_mode == "voice_clone" else "",
            ref_text_raw=ref_text_raw,
            instruct=instruct,
            preset_voice=resolved_preset,
            openai_voice=resolved_openai,
            backup_voice=resolved_backup,
        )

    def used_by_characters(
        self,
        voice_profile_id: str,
        profile_mgr: ProfileManager | None = None,
    ) -> list[dict[str, str]]:
        if profile_mgr is None:
            return []
        return [
            {"id": p.id, "name": p.name, "badge": p.badge}
            for p in profile_mgr._profiles.values()
            if p.voice_profile_id == voice_profile_id
        ]

    def public_dict(
        self,
        vp: VoiceProfile,
        profile_mgr: ProfileManager | None = None,
    ) -> dict[str, Any]:
        langs_pub: dict[str, dict[str, Any]] = {}
        for lang in SUPPORTED_VOICE_LANGUAGES:
            cfg = vp.lang_cfg(lang)
            ref_p = self.get_ref_audio_path_for_file(cfg.ref_audio_file)
            has_ref = ref_p is not None and ref_p.exists()
            langs_pub[lang] = {
                **cfg.model_dump(),
                "has_ref_audio": has_ref,
                "ref_audio_size": ref_p.stat().st_size if has_ref and ref_p else 0,
            }

        zh_pub = langs_pub["zh"]
        ja_pub = langs_pub["ja"]
        return {
            "id": vp.id,
            "name": vp.name,
            "languages": langs_pub,
            # Legacy flat fields kept until old console is retired (C-13 Stage 5)
            "tts_mode": vp.tts_mode,
            "tts_instruct": vp.tts_instruct,
            "tts_instruct_ja": vp.tts_instruct_ja,
            "ref_audio_file": vp.ref_audio_file,
            "ref_text": vp.ref_text,
            "ref_audio_file_ja": vp.ref_audio_file_ja,
            "ref_text_ja": vp.ref_text_ja,
            "openai_voice": vp.openai_voice,
            "openai_voice_ja": vp.openai_voice_ja,
            "preset_voice": vp.preset_voice,
            "preset_voice_ja": vp.preset_voice_ja,
            "backup_voices": vp.backup_voices,
            "has_ref_audio": zh_pub["has_ref_audio"],
            "ref_audio_size": zh_pub["ref_audio_size"],
            "has_ref_audio_ja": ja_pub["has_ref_audio"],
            "ref_audio_size_ja": ja_pub["ref_audio_size"],
            "used_by": self.used_by_characters(vp.id, profile_mgr=profile_mgr),
        }

    def list_public(self, profile_mgr: ProfileManager | None = None) -> list[dict[str, Any]]:
        return [self.public_dict(v, profile_mgr=profile_mgr) for v in self._voices.values()]

    @staticmethod
    def _apply_lang_patch(lang: str, cur: VoiceLanguageConfig, lpatch: VoiceLanguagePatch) -> VoiceLanguageConfig:
        updates: dict[str, Any] = {}
        for field_name in lpatch.model_fields_set:
            val = getattr(lpatch, field_name)
            if val is None:
                continue
            if field_name == "source":
                src = str(val).strip()
                if src not in _VALID_LANG_SOURCES:
                    raise ValueError(tr("無效的聲音來源：{src}", src=src))
                updates["source"] = src
            elif field_name in ("instruct", "ref_text"):
                updates[field_name] = str(val).strip()
            elif field_name in ("preset_voice", "openai_voice", "backup_voice"):
                updates[field_name] = str(val).strip()[:64]
        return cur.model_copy(update=updates) if updates else cur

    def create(self, req: VoiceProfileCreate) -> VoiceProfile:
        name = (req.name or "").strip()[:24]
        if not name:
            raise ValueError(tr("請輸入聲線名稱"))
        self._validate_languages_keys(req.languages)
        vid = self._generate_unique_id(req.id, name)

        langs = _default_languages_dict()
        zh = langs["zh"]
        ja = langs["ja"]

        # Apply legacy flat fields first if supplied
        legacy_backup = _normalize_backup_voices(req.backup_voices) if req.backup_voices is not None else {}
        zh_updates: dict[str, Any] = {}
        ja_updates: dict[str, Any] = {}
        if req.tts_mode is not None:
            zh_updates["source"] = req.tts_mode
        if req.tts_instruct is not None:
            zh_updates["instruct"] = req.tts_instruct.strip()
        if req.tts_instruct_ja is not None:
            ja_updates["instruct"] = req.tts_instruct_ja.strip()
        if req.ref_text is not None:
            zh_updates["ref_text"] = req.ref_text.strip()
        if req.ref_text_ja is not None:
            ja_updates["ref_text"] = req.ref_text_ja.strip()
        if req.openai_voice is not None:
            zh_updates["openai_voice"] = req.openai_voice.strip()[:64]
        if req.openai_voice_ja is not None:
            ja_updates["openai_voice"] = req.openai_voice_ja.strip()[:64]
        if req.preset_voice is not None:
            zh_updates["preset_voice"] = req.preset_voice.strip()[:64] or DEFAULT_PRESET_VOICE_ZH
        if req.preset_voice_ja is not None:
            ja_updates["preset_voice"] = req.preset_voice_ja.strip()[:64] or DEFAULT_PRESET_VOICE_JA
        if req.backup_voices is not None:
            zh_updates["backup_voice"] = legacy_backup.get("zh", "")
            ja_updates["backup_voice"] = legacy_backup.get("ja", "")

        if zh_updates:
            zh = zh.model_copy(update=zh_updates)
        if ja_updates:
            ja = ja.model_copy(update=ja_updates)

        explicit_ja_source = bool(
            req.languages and "ja" in req.languages and "source" in req.languages["ja"].model_fields_set and req.languages["ja"].source is not None
        )
        if req.tts_mode is not None and not explicit_ja_source:
            ja = ja.model_copy(
                update={
                    "source": derive_ja_source_from_legacy(
                        zh.source,
                        has_zh_ref=False,
                        has_ja_ref=False,
                        tts_instruct_ja=ja.instruct,
                    )
                }
            )

        langs["zh"] = zh
        langs["ja"] = ja

        # Apply explicit per-language patches on top
        if req.languages:
            for lang_k, lpatch in req.languages.items():
                langs[lang_k] = self._apply_lang_patch(lang_k, langs[lang_k], lpatch)

        vp = VoiceProfile(id=vid, name=name, languages=langs)
        self._voices[vid] = vp
        self._save()
        return vp

    @staticmethod
    def _legacy_ja_source(tts_mode: str, zh: VoiceLanguageConfig, ja: VoiceLanguageConfig) -> VoiceLangSource:
        return derive_ja_source_from_legacy(
            tts_mode,
            has_zh_ref=_ref_audio_file_exists(zh.ref_audio_file) and bool((zh.ref_text or "").strip()),
            has_ja_ref=_ref_audio_file_exists(ja.ref_audio_file) and bool((ja.ref_text or "").strip()),
            tts_instruct_ja=ja.instruct,
        )

    def update(self, voice_profile_id: str, patch: VoiceProfileUpdate) -> VoiceProfile:
        if voice_profile_id not in self._voices:
            raise KeyError(f"Unknown voice profile: {voice_profile_id}")
        self._validate_languages_keys(patch.languages)
        cur = self._voices[voice_profile_id]

        new_name = cur.name
        if patch.name is not None:
            clean_name = str(patch.name).strip()[:24]
            if not clean_name:
                raise ValueError(tr("請輸入聲線名稱"))
            new_name = clean_name

        langs = {k: v.model_copy() for k, v in cur.languages.items()}
        for lang in SUPPORTED_VOICE_LANGUAGES:
            if lang not in langs:
                langs[lang] = _default_languages_dict()[lang]

        # 1) Legacy flat fields: values equal to current state are ignored (legacy console submits whole form)
        zh = langs["zh"]
        ja = langs["ja"]
        zh_updates: dict[str, Any] = {}
        ja_updates: dict[str, Any] = {}

        if patch.tts_instruct is not None:
            v = patch.tts_instruct.strip()
            if v != cur.tts_instruct:
                zh_updates["instruct"] = v
        if patch.tts_instruct_ja is not None:
            v = patch.tts_instruct_ja.strip()
            if v != cur.tts_instruct_ja:
                ja_updates["instruct"] = v
        if patch.ref_text is not None:
            v = patch.ref_text.strip()
            if v != cur.ref_text:
                zh_updates["ref_text"] = v
        if patch.ref_text_ja is not None:
            v = patch.ref_text_ja.strip()
            if v != cur.ref_text_ja:
                ja_updates["ref_text"] = v
        if patch.openai_voice is not None:
            v = patch.openai_voice.strip()[:64]
            if v != cur.openai_voice:
                zh_updates["openai_voice"] = v
        if patch.openai_voice_ja is not None:
            v = patch.openai_voice_ja.strip()[:64]
            if v != cur.openai_voice_ja:
                ja_updates["openai_voice"] = v
        if patch.preset_voice is not None:
            v = patch.preset_voice.strip()[:64] or DEFAULT_PRESET_VOICE_ZH
            if v != cur.preset_voice:
                zh_updates["preset_voice"] = v
        if patch.preset_voice_ja is not None:
            v = patch.preset_voice_ja.strip()[:64] or DEFAULT_PRESET_VOICE_JA
            if v != cur.preset_voice_ja:
                ja_updates["preset_voice"] = v
        if patch.backup_voices is not None:
            norm_bk = _normalize_backup_voices(patch.backup_voices)
            if norm_bk != cur.backup_voices:
                zh_updates["backup_voice"] = norm_bk.get("zh", "")
                ja_updates["backup_voice"] = norm_bk.get("ja", "")

        # The original console has one source for both languages and never shows the Japanese one. Unless someone picked
        # that one on purpose, it follows what is filled in: a Japanese description typed there has to be heard.
        ja_follows = ja.source == self._legacy_ja_source(cur.tts_mode, zh, ja)

        if zh_updates:
            zh = zh.model_copy(update=zh_updates)
        if ja_updates:
            ja = ja.model_copy(update=ja_updates)

        # A changed legacy `tts_mode` always recomputes ja.source via the table; other legacy fields only when it follows
        explicit_zh_source = bool(
            patch.languages and "zh" in patch.languages and "source" in patch.languages["zh"].model_fields_set and patch.languages["zh"].source is not None
        )
        explicit_ja_source = bool(
            patch.languages and "ja" in patch.languages and "source" in patch.languages["ja"].model_fields_set and patch.languages["ja"].source is not None
        )
        mode_changed = patch.tts_mode is not None and patch.tts_mode != cur.tts_mode
        if mode_changed and not explicit_zh_source:
            zh = zh.model_copy(update={"source": patch.tts_mode})
        if not explicit_ja_source and (mode_changed or (ja_follows and (zh_updates or ja_updates))):
            ja = ja.model_copy(update={"source": self._legacy_ja_source(patch.tts_mode or cur.tts_mode, zh, ja)})

        langs["zh"] = zh
        langs["ja"] = ja

        # 2) Explicit per-language partial updates (only touches supplied languages & fields)
        if patch.languages:
            for lang_k, lpatch in patch.languages.items():
                langs[lang_k] = self._apply_lang_patch(lang_k, langs[lang_k], lpatch)

        updated = VoiceProfile(id=cur.id, name=new_name, languages=langs)
        self._voices[voice_profile_id] = updated
        self._save()
        return updated

    def is_audio_file_referenced(
        self,
        filename: str,
        *,
        exclude_voice_id: str | None = None,
        profile_mgr: ProfileManager | None = None,
    ) -> bool:
        """Return True if any other VoiceProfile (or unmigrated CharacterProfile) still references `filename`."""
        target = Path(filename or "").name
        if not target:
            return False
        for vid, vp in self._voices.items():
            if exclude_voice_id is not None and vid == exclude_voice_id:
                continue
            for cfg in vp.languages.values():
                if Path(cfg.ref_audio_file or "").name == target:
                    return True
        if profile_mgr is not None:
            for prof in profile_mgr._profiles.values():
                if not (prof.voice_profile_id or "").strip():
                    if (
                        Path(prof.ref_audio_file or "").name == target
                        or Path(prof.ref_audio_file_ja or "").name == target
                    ):
                        return True
        return False

    def _delete_audio_file_if_unreferenced(
        self,
        filename: str,
        *,
        exclude_voice_id: str | None = None,
        profile_mgr: ProfileManager | None = None,
    ) -> bool:
        target = Path(filename or "").name
        if not target:
            return False
        if self.is_audio_file_referenced(target, exclude_voice_id=exclude_voice_id, profile_mgr=profile_mgr):
            return False
        path = _resolve_voices_dir() / target
        self._b64_cache = {k: v for k, v in self._b64_cache.items() if k[0] != str(path)}
        if path.is_file():
            path.unlink()
            return True
        return False

    def save_ref_audio(
        self,
        voice_profile_id: str,
        original_name: str,
        content: bytes,
        lang: LanguageMode = "zh",
        *,
        profile_mgr: ProfileManager | None = None,
    ) -> VoiceProfile:
        if voice_profile_id not in self._voices:
            raise KeyError(f"Unknown voice profile: {voice_profile_id}")
        if lang not in SUPPORTED_VOICE_LANGUAGES:
            raise ValueError(tr("不支援的聲線語言代碼：{lang}", lang=lang))
        if not content:
            raise ValueError(tr("音檔沒有內容"))
        if len(content) > _MAX_AUDIO_BYTES:
            raise ValueError(tr("參考音檔不得超過 18 MB"))

        ext = Path(original_name).suffix.lower()
        if ext not in _ALLOWED_AUDIO_EXTS:
            ext = ".wav"
        voices_dir = _resolve_voices_dir()
        voices_dir.mkdir(parents=True, exist_ok=True)
        suffix = "_ref" if lang == "zh" else f"_ref_{lang}"
        safe_name = f"{voice_profile_id}{suffix}{ext}"
        if self.is_audio_file_referenced(safe_name, exclude_voice_id=voice_profile_id, profile_mgr=profile_mgr):
            safe_name = f"{voice_profile_id}{suffix}_{int(time.time() * 1000)}{ext}"

        cur = self._voices[voice_profile_id]
        langs = {k: v.model_copy() for k, v in cur.languages.items()}
        slot = langs.get(lang, _default_languages_dict()[lang])
        old_name = slot.ref_audio_file
        if is_there(voices_dir / safe_name) and Path(old_name).name == safe_name:  # the old clip stays until the new one is saved
            safe_name = f"{voice_profile_id}{suffix}_{time.time_ns() // 1_000_000}{ext}"
        dest = voices_dir / safe_name
        atomic_write_bytes(dest, content)
        self._b64_cache = {k: v for k, v in self._b64_cache.items() if k[0] != str(dest)}
        # C-19: uploading reference audio only sets THAT language's source to voice_clone
        langs[lang] = slot.model_copy(update={"ref_audio_file": safe_name, "source": "voice_clone"})
        updated = VoiceProfile(id=cur.id, name=cur.name, languages=langs)
        self._voices[voice_profile_id] = updated
        try:
            self._save()
        except NotSavedError:
            self._delete_audio_file_if_unreferenced(safe_name, profile_mgr=profile_mgr)
            raise

        if old_name and Path(old_name).name != safe_name:
            self._delete_audio_file_if_unreferenced(old_name, profile_mgr=profile_mgr)
        return updated

    def clear_ref_audio(
        self,
        voice_profile_id: str,
        lang: LanguageMode = "zh",
        *,
        profile_mgr: ProfileManager | None = None,
    ) -> VoiceProfile:
        if voice_profile_id not in self._voices:
            raise KeyError(f"Unknown voice profile: {voice_profile_id}")
        if lang not in SUPPORTED_VOICE_LANGUAGES:
            raise ValueError(tr("不支援的聲線語言代碼：{lang}", lang=lang))
        cur = self._voices[voice_profile_id]
        langs = {k: v.model_copy() for k, v in cur.languages.items()}
        slot = langs.get(lang, _default_languages_dict()[lang])
        old_name = slot.ref_audio_file
        langs[lang] = slot.model_copy(update={"ref_audio_file": "", "ref_text": ""})
        updated = VoiceProfile(id=cur.id, name=cur.name, languages=langs)
        self._voices[voice_profile_id] = updated
        self._save()
        if old_name:
            self._delete_audio_file_if_unreferenced(old_name, profile_mgr=profile_mgr)
        return updated

    def delete(
        self,
        voice_profile_id: str,
        profile_mgr: ProfileManager | None = None,
    ) -> bool:
        if voice_profile_id not in self._voices:
            raise KeyError(f"Unknown voice profile: {voice_profile_id}")
        in_use = [c["name"] for c in self.used_by_characters(voice_profile_id, profile_mgr=profile_mgr)]
        if in_use:
            raise ValueError(tr("無法刪除使用中的聲線（{names}），請先變更角色的聲線", names=listed(in_use)))
        removed = self._voices.pop(voice_profile_id)
        self._save()
        for cfg in removed.languages.values():
            if cfg.ref_audio_file:
                self._delete_audio_file_if_unreferenced(cfg.ref_audio_file, profile_mgr=profile_mgr)
        return True

"""CPU-only ONNX TTS (Kokoro v1.1-zh + v1.0) and ASR (SenseVoice int8) runtime wrappers.

All heavy ONNX libraries (`onnxruntime`, `kokoro_onnx`, `misaki`, `sherpa_onnx`, `soundfile`) are
imported lazily on first inference so unit tests and health checks can run without models installed.
"""

from __future__ import annotations

import io
import logging
import re
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from . import phonemes
from .catalog import inspect_installed, resolve_component_paths
from .config import VoiceCpuSettings

logger = logging.getLogger("watchbot.voice_cpu")

_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")

# Standard OpenAI placeholder voice names that should automatically map to the language default
OPENAI_PLACEHOLDER_VOICES: frozenset[str] = frozenset(
    {"", "auto", "default", "alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse"}
)

KOKORO_SAMPLE_RATE = 24000


class ComponentUnavailableError(RuntimeError):
    """Raised when a requested language/ASR model is not installed on disk."""

    def __init__(self, message: str, part: str = "") -> None:
        super().__init__(message)
        self.part = part  # asr, zh or ja: the Gateway says it in the language of its console


class InvalidVoiceError(ValueError):
    """Raised when a caller explicitly passes an unknown non-placeholder voice ID."""


def pcm_float_to_wav_bytes(samples: Any, sample_rate: int = KOKORO_SAMPLE_RATE) -> bytes:
    """Convert mono float32 waveform in [-1, 1] into a 16-bit PCM WAV byte string."""
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    pcm16 = np.round(np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def pcm_float_to_pcm16_bytes(samples: Any) -> bytes:
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    return np.round(np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def detect_target_language(
    text: str,
    *,
    voice: str = "",
    language_hint: str = "",
    zh_installed: bool = True,
    ja_installed: bool = True,
) -> str:
    """Determine whether synthesis should route to `'zh'` (Kokoro v1.1-zh) or `'ja'` (Kokoro v1.0)."""
    hint = (language_hint or "").strip().lower()
    if hint.startswith("ja") or hint == "japanese":
        return "ja"
    if hint.startswith("zh") or hint in ("chinese", "mandarin"):
        return "zh"
    if hint.startswith("en"):
        return "ja" if ja_installed else "zh"  # both have English speakers, v1.0 the better ones

    clean = (text or "").strip()
    if _KANA_RE.search(clean):
        return "ja"
    v = (voice or "").strip().lower()
    if v.startswith(("jf_", "jm_")):
        return "ja"  # before looking at kanji: 「了解。」 and 「大丈夫！」 could be either language, the chosen voice cannot
    if _HAN_RE.search(clean) or v.startswith(("zf_", "zm_")):
        return "zh"
    if v.startswith(("af_", "am_", "bf_", "bm_", "ef_", "em_", "ff_", "hf_", "hm_", "if_", "im_", "pf_", "pm_")):
        # Both v1.1-zh and v1.0 include English speakers; prefer v1.0 if installed, else v1.1-zh
        return "ja" if ja_installed else "zh"

    if zh_installed:
        return "zh"
    if ja_installed:
        return "ja"
    return "zh"


def classify_voice_metadata(voice_id: str, model_id: str) -> dict[str, str]:
    """Derive human-readable language & gender tags from standard Kokoro voice naming (`zf_001`, `jf_alpha`)."""
    prefix = voice_id[:2].lower() if len(voice_id) >= 2 else ""
    lang_map = {"z": "zh", "j": "ja", "a": "en-us", "b": "en-gb", "e": "es", "f": "fr", "h": "hi", "i": "it", "p": "pt"}
    gender_map = {"f": "female", "m": "male"}
    return {
        "id": voice_id,
        "language": lang_map.get(prefix[:1], "other"),
        "gender": gender_map.get(prefix[1:2], "unknown"),
        "model": model_id,
    }


def resolve_voice_for_model(
    requested_voice: str,
    available_voices: Sequence[str],
    *,
    target_lang: str,
    default_voice: str,
) -> str:
    """Pick the actual Kokoro speaker ID for a request.

    - Exact match in `available_voices` -> use it directly.
    - Blank / OpenAI placeholder (`alloy`, `nova`, ...) -> use `default_voice`.
    - Cross-language Kokoro voice (e.g., `zf_001` sent when character speaks Japanese and `openai_voice_ja`
      was left blank) -> seamlessly fall back to `default_voice` for `target_lang`.
    - Anything else -> raise `InvalidVoiceError`.
    """
    avail_set = set(available_voices)
    req = (requested_voice or "").strip()
    if req in avail_set:
        return req
    low = req.lower()
    if low in OPENAI_PLACEHOLDER_VOICES:
        return default_voice if default_voice in avail_set else next(iter(available_voices))
    # Cross-language Kokoro prefix fallback (e.g. zf_001 passed for Japanese text -> jf_alpha)
    is_kokoro_voice_pattern = bool(re.match(r"^[abefhijpz][fm]_[a-z0-9_]+$", low))
    if is_kokoro_voice_pattern:
        return default_voice if default_voice in avail_set else next(iter(available_voices))
    sample_list = ", ".join(list(available_voices)[:6])
    raise InvalidVoiceError(f"找不到聲音名稱 {req!r}（{target_lang} 可用範例：{sample_list}）")


@dataclass(frozen=True)
class SynthesisResult:
    audio_bytes: bytes
    sample_rate: int
    voice: str
    model: str
    language: str
    media_type: str


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    language: str
    duration_sec: float


class VoiceEngineBackend(Protocol):
    """Protocol implemented by both the real ONNX CPU backend and test fakes."""

    def health_info(self) -> dict[str, Any]: ...

    def list_models(self) -> list[dict[str, Any]]: ...

    def list_voices(self) -> dict[str, Any]: ...

    def synthesize(
        self,
        text: str,
        *,
        voice: str = "",
        speed: float = 1.0,
        response_format: str = "wav",
        language_hint: str = "",
    ) -> SynthesisResult: ...

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "audio.wav",
        language: str = "",
    ) -> TranscriptionResult: ...


class _KokoroHolder:
    """Lazy thread-safe wrapper for one Kokoro ONNX model (`v1.1-zh` or `v1.0`)."""

    def __init__(self, lang: str, model_id: str, paths: dict[str, Path], threads: int) -> None:
        self.lang = lang
        self.model_id = model_id
        self.paths = paths
        self.threads = threads
        self._lock = threading.Lock()
        self._kokoro: Any = None
        self._to_phonemes: Callable[[str], str] | None = None
        self._voices_cache: list[str] | None = None

    def available_voices(self) -> list[str]:
        if self._voices_cache is not None:
            return self._voices_cache
        import numpy as np

        with np.load(str(self.paths["voices"])) as data:
            self._voices_cache = sorted(data.files)
        return self._voices_cache

    def _ensure_loaded(self) -> None:
        if self._kokoro is not None:
            return
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = self.threads
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3  # suppress harmless fp16 constant-folding warnings
        sess = ort.InferenceSession(
            str(self.paths["model"]),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        vocab_cfg = str(self.paths["config"]) if "config" in self.paths else None
        kokoro = Kokoro.from_session(sess, str(self.paths["voices"]), vocab_config=vocab_cfg)
        self._voices_cache = sorted(kokoro.voices.files)
        self._to_phonemes = phonemes.chinese() if self.lang == "zh" else phonemes.japanese()
        self._kokoro = kokoro  # last: from here on it counts as loaded
        logger.info("Loaded %s (%s) on CPU (%d threads)", self.model_id, self.paths["model"].name, self.threads)

    @property
    def is_loaded(self) -> bool:
        return self._kokoro is not None

    def _no_sound(self) -> str:
        name = self.paths["model"].name
        return f"{name} gave no sound" + (". Try the full model: VOICE_CPU_KOKORO_VARIANT=fp32" if ".fp16." in name else "")

    def synthesize(self, text: str, voice: str, speed: float) -> tuple[Any, int]:
        with self._lock:
            self._ensure_loaded()
            spoken = self._kokoro.tokenizer.known(self._to_phonemes(text))
            if not any(c.isalpha() for c in spoken):
                raise ValueError("這段文字沒有可以唸的內容")
            try:
                samples, rate = self._kokoro.create(spoken, voice=voice, speed=speed, is_phonemes=True)
            except ValueError as exc:  # not because of the text, which is checked by now: it cannot cut a sound that is no number
                raise RuntimeError(self._no_sound()) from exc
            if not len(samples):
                raise RuntimeError(self._no_sound())
            return samples, rate


NOBODY_SPOKE = "그"  # what SenseVoice hears in a quiet room, in noise and in a knock on the table: this one Korean syllable (C-68)
# A fan or a hum becomes one short word: "Yeah.", "The.", "我。". Only then is the detector asked: quiet speech can escape it,
# and a whole sentence was surely spoken by somebody
_ONE_SHORT_WORD = re.compile(r"[a-z']{1,6}|[^\x00-\x7f]{1,2}", re.IGNORECASE)
_SOMEBODY_SPEAKS = 0.3  # of 1. At 0.5 it also misses short words that are spoken quietly, at 0.2 a fan passes


class _SenseVoiceHolder:
    """Lazy thread-safe wrapper for `sherpa-onnx` SenseVoice int8 CPU ASR."""

    def __init__(self, paths: dict[str, Path], threads: int) -> None:
        self.paths = paths
        self.threads = threads
        self._lock = threading.Lock()
        self._recognizer: Any = None
        self._detector: Any = None
        if "detector" not in paths:  # installed before 2027, and updated since then
            logger.warning("There is no voice detector (silero_vad.onnx): noise is sometimes taken for a word. Run the installer again to get it.")

    @property
    def is_loaded(self) -> bool:
        return self._recognizer is not None

    def _somebody_speaks(self, data: Any, sr: int) -> bool:
        if "detector" not in self.paths or self._detector is False:
            return True
        try:
            import numpy as np
            import sherpa_onnx

            if self._detector is None:
                config = sherpa_onnx.VadModelConfig()
                config.silero_vad.model = str(self.paths["detector"])
                config.silero_vad.threshold = _SOMEBODY_SPEAKS
                config.silero_vad.min_speech_duration = 0.05
                config.silero_vad.min_silence_duration = 0.1
                config.sample_rate = 16000  # the only one it knows, and what the Gateway sends
                self._detector = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=30)
            if sr != 16000:
                data = np.interp(np.arange(0, len(data), sr / 16000), np.arange(len(data)), data)
            data, step = np.concatenate([data, np.zeros(1024)]).astype(np.float32), 512
            self._detector.reset()
            for at in range(0, len(data) - step + 1, step):
                self._detector.accept_waveform(data[at : at + step])
                if self._detector.is_speech_detected():
                    return True
            return False
        except Exception as exc:  # a damaged file must not cost the recognition
            logger.warning("The voice detector does not work (%s)", type(exc).__name__)
            self._detector = False
            return True

    def _ensure_loaded(self) -> None:
        if self._recognizer is not None:
            return
        import sherpa_onnx

        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(self.paths["model"]),
            tokens=str(self.paths["tokens"]),
            num_threads=self.threads,
            use_itn=True,
            provider="cpu",
        )
        logger.info("Loaded SenseVoice ASR (%s) on CPU (%d threads)", self.paths["model"].name, self.threads)

    def transcribe(self, audio_bytes: bytes, *, language: str = "") -> TranscriptionResult:
        import soundfile as sf

        try:
            data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32")
        except sf.LibsndfileError as exc:
            raise ValueError("讀不了這個音檔，請用 WAV、FLAC、OGG 或 MP3") from exc
        if data.ndim > 1:
            data = data.mean(axis=1)
        duration = len(data) / float(sr) if sr else 0.0
        if len(data) == 0:
            return TranscriptionResult(text="", language="", duration_sec=0.0)

        with self._lock:
            self._ensure_loaded()
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sr, data)  # converts other sample rates to 16 kHz itself
            self._recognizer.decode_stream(stream)
            text = (stream.result.text or "").strip()
            word = re.sub(r"[^\w']", "", text)
            if word == NOBODY_SPOKE or ((not word or _ONE_SHORT_WORD.fullmatch(word)) and not self._somebody_speaks(data, int(sr))):
                text = ""
            raw_lang = str(getattr(stream.result, "lang", "") or "")
            clean_lang = raw_lang.replace("<|", "").replace("|>", "").strip()
            return TranscriptionResult(text=text, language=clean_lang or language, duration_sec=round(duration, 3))


class OnnxVoiceBackend:
    """Real CPU-only backend backed by Kokoro ONNX (`zh` / `ja`) + SenseVoice (`asr`)."""

    def __init__(self, settings: VoiceCpuSettings) -> None:
        self.settings = settings
        self._zh: _KokoroHolder | None = None
        self._ja: _KokoroHolder | None = None
        self._asr: _SenseVoiceHolder | None = None
        self.refresh_installed()

    def refresh_installed(self) -> None:
        s = self.settings
        zh_paths = resolve_component_paths(s.models_dir, "zh", kokoro_variant=s.kokoro_variant)
        ja_paths = resolve_component_paths(s.models_dir, "ja", kokoro_variant=s.kokoro_variant)
        asr_paths = resolve_component_paths(s.models_dir, "asr", kokoro_variant=s.kokoro_variant)

        if zh_paths and (self._zh is None or self._zh.paths != zh_paths):
            self._zh = _KokoroHolder("zh", "kokoro-v1.1-zh", zh_paths, s.cpu_threads)
        elif not zh_paths:
            self._zh = None

        if ja_paths and (self._ja is None or self._ja.paths != ja_paths):
            self._ja = _KokoroHolder("ja", "kokoro-v1.0", ja_paths, s.cpu_threads)
        elif not ja_paths:
            self._ja = None

        if asr_paths and (self._asr is None or self._asr.paths != asr_paths):
            self._asr = _SenseVoiceHolder(asr_paths, s.cpu_threads)
        elif not asr_paths:
            self._asr = None

    def health_info(self) -> dict[str, Any]:
        s = self.settings
        status = inspect_installed(s.models_dir, kokoro_variant=s.kokoro_variant)
        return {
            "ok": True,
            "service": "watchbot-voice-cpu",
            "device": "cpu",
            "cpu_threads": s.cpu_threads,
            "kokoro_variant": s.kokoro_variant,
            "default_voices": {
                "zh": s.default_voice_zh,
                "ja": s.default_voice_ja,
                "en": s.default_voice_en,
            },
            "installed": {
                "asr": self._asr is not None,
                "zh": self._zh is not None,
                "ja": self._ja is not None,
            },
            "loaded": {
                "asr": bool(self._asr and self._asr.is_loaded),
                "zh": bool(self._zh and self._zh.is_loaded),
                "ja": bool(self._ja and self._ja.is_loaded),
            },
            "components": status,
        }

    def list_models(self) -> list[dict[str, Any]]:
        models: list[dict[str, Any]] = []
        if self._asr is not None:
            models.append({"id": "sensevoice-small-int8", "object": "model", "owned_by": "funaudiollm"})
            models.append({"id": "whisper-1", "object": "model", "owned_by": "watchbot-voice-cpu"})
        if self._zh is not None:
            models.append({"id": "kokoro-v1.1-zh", "object": "model", "owned_by": "hexgrad"})
        if self._ja is not None:
            models.append({"id": "kokoro-v1.0", "object": "model", "owned_by": "hexgrad"})
        if self._zh is not None or self._ja is not None:
            models.append({"id": "tts-1", "object": "model", "owned_by": "watchbot-voice-cpu"})
        return models

    def list_voices(self) -> dict[str, Any]:
        voices: list[dict[str, str]] = []
        by_lang: dict[str, list[str]] = {"zh": [], "ja": [], "en": []}
        if self._zh is not None:
            for vid in self._zh.available_voices():
                meta = classify_voice_metadata(vid, "kokoro-v1.1-zh")
                voices.append(meta)
                if meta["language"] == "zh":
                    by_lang["zh"].append(vid)
                elif meta["language"].startswith("en"):
                    by_lang["en"].append(vid)
        if self._ja is not None:
            for vid in self._ja.available_voices():
                meta = classify_voice_metadata(vid, "kokoro-v1.0")
                voices.append(meta)
                if meta["language"] == "ja":
                    by_lang["ja"].append(vid)
                elif meta["language"].startswith("en") and vid not in by_lang["en"]:
                    by_lang["en"].append(vid)
        return {
            "default_voices": {
                "zh": self.settings.default_voice_zh,
                "ja": self.settings.default_voice_ja,
                "en": self.settings.default_voice_en,
            },
            "installed_languages": [lang for lang, h in (("zh", self._zh), ("ja", self._ja)) if h is not None],
            "by_language": by_lang,
            "voices": voices,
        }

    def synthesize(
        self,
        text: str,
        *,
        voice: str = "",
        speed: float = 1.0,
        response_format: str = "wav",
        language_hint: str = "",
    ) -> SynthesisResult:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("input 不可為空白")
        clamped_speed = max(0.5, min(2.0, float(speed)))
        target = detect_target_language(
            clean,
            voice=voice,
            language_hint=language_hint,
            zh_installed=self._zh is not None,
            ja_installed=self._ja is not None,
        )
        holder = self._zh if target == "zh" else self._ja
        if holder is None:
            if target == "zh":
                raise ComponentUnavailableError("尚未安裝中文語音模型（Kokoro v1.1-zh），請執行安裝腳本並選擇 zh", "zh")
            raise ComponentUnavailableError("尚未安裝日文語音模型（Kokoro v1.0），請執行安裝腳本並選擇 ja", "ja")

        is_english_only = (not _KANA_RE.search(clean)) and (not _HAN_RE.search(clean))
        in_english = (language_hint or "").strip().lower().startswith("en")
        if in_english and re.match(r"[zj][fm]_", voice.strip().lower()):
            voice = ""  # the Chinese voice of a character that has none for English
        if in_english:
            default_voice = self.settings.default_voice_en
        elif target == "zh":
            default_voice = self.settings.default_voice_zh
        elif is_english_only:
            default_voice = self.settings.default_voice_en
        else:
            default_voice = self.settings.default_voice_ja

        resolved_voice = resolve_voice_for_model(
            voice,
            holder.available_voices(),
            target_lang=target,
            default_voice=default_voice,
        )
        samples, sr = holder.synthesize(clean, resolved_voice, clamped_speed)
        fmt = (response_format or "wav").strip().lower()
        if fmt == "pcm":
            return SynthesisResult(
                audio_bytes=pcm_float_to_pcm16_bytes(samples),
                sample_rate=sr,
                voice=resolved_voice,
                model=holder.model_id,
                language=target,
                media_type=f"audio/pcm; rate={sr}",
            )
        if fmt != "wav":
            raise ValueError(f"不支援的 response_format={fmt!r}（支援 wav、pcm）")
        return SynthesisResult(
            audio_bytes=pcm_float_to_wav_bytes(samples, sample_rate=sr),
            sample_rate=sr,
            voice=resolved_voice,
            model=holder.model_id,
            language=target,
            media_type="audio/wav",
        )

    def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "audio.wav",
        language: str = "",
    ) -> TranscriptionResult:
        if not audio_bytes:
            raise ValueError("上傳音檔為空")
        if self._asr is None:
            raise ComponentUnavailableError("尚未安裝語音辨識模型（SenseVoice），請執行安裝腳本並選擇 asr", "asr")
        return self._asr.transcribe(audio_bytes, language=language)

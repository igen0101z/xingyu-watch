from __future__ import annotations

import hashlib
import io
import math
import struct
import sys
import tarfile
import wave
from http.client import BadStatusLine
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from app.catalog import (
    build_catalog,
    format_download_plan,
    inspect_installed,
    install_components,
    parse_components,
    resolve_component_paths,
    uninstall_components,
)
from app.catalog import main as catalog_main
from app.config import VoiceCpuSettings
from app.engines import (
    ComponentUnavailableError,
    InvalidVoiceError,
    KOKORO_SAMPLE_RATE,
    OnnxVoiceBackend,
    SynthesisResult,
    TranscriptionResult,
    _KokoroHolder,
    _SenseVoiceHolder,
    classify_voice_metadata,
    detect_target_language,
    pcm_float_to_pcm16_bytes,
    pcm_float_to_wav_bytes,
    resolve_voice_for_model,
)
from app.main import create_app


@pytest.mark.parametrize("python", ["3.12", "3.11"])
def test_what_a_package_needs_is_in_the_list_too(python: str) -> None:
    """Otherwise everybody gets the newest one of that, and not what was tested. The tests of the Gateway look at this list as well, but
    what a package needs is only known where it is installed, in the very same version. An installation from before can have Python 3.11."""
    asked = []
    for name in ("requirements.in", "requirements.txt"):
        text = (Path(__file__).parents[1] / name).read_text(encoding="utf-8")
        asked += [Requirement(line) for line in text.splitlines() if line and not line.startswith("#")]
    env = {"python_version": python, "python_full_version": f"{python}.0", "extra": ""}
    exact = {canonicalize_name(one.name): str(one.specifier)[2:] for one in asked if str(one.specifier).startswith("==") and (one.marker is None or one.marker.evaluate(env))}
    for who in asked:  # it grows
        try:
            here = metadata.distribution(who.name)
        except metadata.PackageNotFoundError:
            continue
        if here.version != exact.get(canonicalize_name(who.name)):
            continue
        assert SpecifierSet(here.metadata.get("Requires-Python") or "").contains(env["python_full_version"]), f"{who.name} cannot be installed with it"
        for one in map(Requirement, here.requires or []):
            if one.marker is None or any(one.marker.evaluate({**env, "extra": extra}) for extra in ("", *who.extras)):
                assert (needed := canonicalize_name(one.name)) in exact and one.specifier.contains(exact[needed], prereleases=True), f"{who.name} needs {one}"
                if one.extras and one not in asked:
                    asked.append(one)


def _make_sine_wav(freq: float = 440.0, dur_sec: float = 0.25, sr: int = 16000) -> bytes:
    n = int(sr * dur_sec)
    samples = [int(10000 * math.sin(2.0 * math.pi * freq * i / sr)) for i in range(n)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return buf.getvalue()


class _FakeVoiceBackend:
    """In-memory fake backend implementing `VoiceEngineBackend` without downloading any ONNX weights."""

    def __init__(
        self,
        *,
        asr_installed: bool = True,
        zh_installed: bool = True,
        ja_installed: bool = True,
        default_zh: str = "zf_001",
        default_ja: str = "jf_alpha",
    ) -> None:
        self.asr_installed = asr_installed
        self.zh_installed = zh_installed
        self.ja_installed = ja_installed
        self.default_zh = default_zh
        self.default_ja = default_ja
        self.zh_voices = ["zf_001", "zf_002", "zm_009", "af_maple"]
        self.ja_voices = ["jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro", "jm_kumo", "af_heart"]
        self.synth_calls: list[dict[str, Any]] = []
        self.asr_calls: list[dict[str, Any]] = []

    def health_info(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "watchbot-voice-cpu",
            "device": "cpu",
            "cpu_threads": 4,
            "kokoro_variant": "fp16",
            "default_voices": {"zh": self.default_zh, "ja": self.default_ja, "en": "af_heart"},
            "installed": {"asr": self.asr_installed, "zh": self.zh_installed, "ja": self.ja_installed},
            "loaded": {"asr": self.asr_installed, "zh": self.zh_installed, "ja": self.ja_installed},
        }

    def list_models(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.asr_installed:
            out.append({"id": "sensevoice-small-int8", "object": "model", "owned_by": "funaudiollm"})
            out.append({"id": "whisper-1", "object": "model", "owned_by": "watchbot-voice-cpu"})
        if self.zh_installed:
            out.append({"id": "kokoro-v1.1-zh", "object": "model", "owned_by": "hexgrad"})
        if self.ja_installed:
            out.append({"id": "kokoro-v1.0", "object": "model", "owned_by": "hexgrad"})
        if self.zh_installed or self.ja_installed:
            out.append({"id": "tts-1", "object": "model", "owned_by": "watchbot-voice-cpu"})
        return out

    def list_voices(self) -> dict[str, Any]:
        voices: list[dict[str, str]] = []
        by_lang: dict[str, list[str]] = {"zh": [], "ja": [], "en": []}
        if self.zh_installed:
            for vid in self.zh_voices:
                meta = classify_voice_metadata(vid, "kokoro-v1.1-zh")
                voices.append(meta)
                if meta["language"] == "zh":
                    by_lang["zh"].append(vid)
                elif meta["language"].startswith("en"):
                    by_lang["en"].append(vid)
        if self.ja_installed:
            for vid in self.ja_voices:
                meta = classify_voice_metadata(vid, "kokoro-v1.0")
                voices.append(meta)
                if meta["language"] == "ja":
                    by_lang["ja"].append(vid)
                elif meta["language"].startswith("en") and vid not in by_lang["en"]:
                    by_lang["en"].append(vid)
        return {
            "default_voices": {"zh": self.default_zh, "ja": self.default_ja, "en": "af_heart"},
            "installed_languages": [l for l, ok in (("zh", self.zh_installed), ("ja", self.ja_installed)) if ok],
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
        target = detect_target_language(
            clean,
            voice=voice,
            language_hint=language_hint,
            zh_installed=self.zh_installed,
            ja_installed=self.ja_installed,
        )
        if target == "zh" and not self.zh_installed:
            raise ComponentUnavailableError("尚未安裝中文語音模型（Kokoro v1.1-zh）", "zh")
        if target == "ja" and not self.ja_installed:
            raise ComponentUnavailableError("尚未安裝日文語音模型（Kokoro v1.0）", "ja")
        avail = self.zh_voices if target == "zh" else self.ja_voices
        default_v = self.default_zh if target == "zh" else self.default_ja
        resolved = resolve_voice_for_model(voice, avail, target_lang=target, default_voice=default_v)
        model_id = "kokoro-v1.1-zh" if target == "zh" else "kokoro-v1.0"
        self.synth_calls.append({"text": clean, "voice": resolved, "requested_voice": voice, "lang": target, "speed": speed})
        samples = np.full(2400, 0.1, dtype=np.float32)
        fmt = (response_format or "wav").strip().lower()
        if fmt == "pcm":
            return SynthesisResult(
                audio_bytes=pcm_float_to_pcm16_bytes(samples),
                sample_rate=KOKORO_SAMPLE_RATE,
                voice=resolved,
                model=model_id,
                language=target,
                media_type="audio/pcm; rate=24000",
            )
        if fmt != "wav":
            raise ValueError(f"不支援的 response_format={fmt!r}")
        return SynthesisResult(
            audio_bytes=pcm_float_to_wav_bytes(samples, sample_rate=KOKORO_SAMPLE_RATE),
            sample_rate=KOKORO_SAMPLE_RATE,
            voice=resolved,
            model=model_id,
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
        if not self.asr_installed:
            raise ComponentUnavailableError("尚未安裝語音辨識模型（SenseVoice）", "asr")
        self.asr_calls.append({"size": len(audio_bytes), "filename": filename, "language": language})
        text = "こんにちは" if language.startswith("ja") else "你好，語音辨識正常。"
        return TranscriptionResult(text=text, language=language or "zh", duration_sec=0.25)


# ==============================================================================
# 1. Catalog, Download Plan, SHA-256 Verification, Safe Extract & Clean Uninstall
# ==============================================================================


def test_catalog_metadata_sizes_checksums_and_licenses() -> None:
    fp16 = build_catalog("fp16")
    fp32 = build_catalog("fp32")
    assert set(fp16.keys()) == {"asr", "zh", "ja"}
    assert fp16["zh"].total_download_bytes < fp32["zh"].total_download_bytes
    assert fp16["ja"].total_download_bytes < fp32["ja"].total_download_bytes
    assert fp16["zh"].license_name == "Apache-2.0"
    assert fp16["ja"].license_name == "Apache-2.0"
    assert "FunASR" in fp16["asr"].license_name
    for cat in (fp16, fp32):
        for spec in cat.values():
            for art in spec.artifacts:
                assert len(art.sha256) == 64
                assert art.url.startswith("https://")

    plan = format_download_plan(["asr", "zh"], kokoro_variant="fp16")
    assert "FunASR" in plan and "Apache-2.0" in plan and "SHA-256" in plan
    assert "Kokoro v1.0" not in plan
    assert "No models will be downloaded" in format_download_plan([])
    assert parse_components("all") == ["asr", "zh", "ja"]
    assert parse_components("zh, asr, zh") == ["zh", "asr"]
    with pytest.raises(ValueError):
        parse_components("unknown_part")


@pytest.mark.parametrize("machine, usual", [("x86_64", "fp16"), ("AMD64", "fp16"), ("aarch64", "fp32"), ("arm64", "fp32"), ("ARM64", "fp32")])
def test_on_arm_the_full_models_are_the_usual_ones(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, machine: str, usual: str) -> None:
    """ARM computes in half precision, and many sentences then have no sound (C-86)."""
    monkeypatch.setattr("platform.machine", lambda: machine)
    for chosen, used in ((None, usual), ("", usual), ("nonsense", usual), ("fp16", "fp16"), ("FP32", "fp32")):
        monkeypatch.delenv("VOICE_CPU_KOKORO_VARIANT", raising=False) if chosen is None else monkeypatch.setenv("VOICE_CPU_KOKORO_VARIANT", chosen)
        assert VoiceCpuSettings.from_env().kokoro_variant == used
    downloads: list[str] = []
    monkeypatch.setattr("app.catalog.install_components", lambda *_, kokoro_variant: downloads.append(kokoro_variant))
    for command in (["plan"], ["install", "--components", "ja", "--models-dir", str(tmp_path), "--yes"]):  # Docker asks for the second one
        capsys.readouterr()
        assert catalog_main(command) == 0 and f"Kokoro precision: {usual}" in capsys.readouterr().out
    assert downloads == [usual] and "KOKORO_VARIANT" not in (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert catalog_main(["status", "--models-dir", str(tmp_path)]) == 0
    assert (f'"download_bytes": {build_catalog(usual)["ja"].total_download_bytes}') in capsys.readouterr().out


@pytest.mark.parametrize("variant, end", [("fp16", ".fp16.onnx"), ("fp32", ".onnx")])
def test_with_both_sizes_there_the_one_that_was_chosen_speaks(tmp_path: Path, variant: str, end: str) -> None:
    """Who had the half-sized models on ARM gets the full ones next to them."""
    for name in ("kokoro-v1.1-zh/kokoro-v1.1-zh", "kokoro-v1.0/kokoro-v1.0"):
        for model in (f"{name}.onnx", f"{name}.fp16.onnx"):
            (tmp_path / model).parent.mkdir(exist_ok=True)
            (tmp_path / model).touch()
    for name in ("kokoro-v1.1-zh/voices-v1.1-zh.bin", "kokoro-v1.1-zh/config.json", "kokoro-v1.0/voices-v1.0.bin"):
        (tmp_path / name).touch()
    backend = OnnxVoiceBackend(VoiceCpuSettings(models_dir=tmp_path, kokoro_variant=variant))
    assert backend._zh and backend._ja and [b.paths["model"].name for b in (backend._zh, backend._ja)] == [f"kokoro-v1.1-zh{end}", f"kokoro-v1.0{end}"]


def test_install_verifies_sha256_extracts_safely_and_uninstall_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import catalog as cat_mod

    # Build a tiny valid tar.bz2 archive in memory with model.int8.onnx + tokens.txt
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:bz2") as tf:
        for rel, data in [
            ("sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/model.int8.onnx", b"FAKE-SV-MODEL"),
            ("sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/tokens.txt", b"0 <blk>\n"),
        ]:
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    tar_bytes = tar_buf.getvalue()
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()

    fake_files = {
        "kokoro-v1.1-zh.fp16.onnx": b"FAKE-KOKORO-ZH-FP16",
        "voices-v1.1-zh.bin": b"FAKE-VOICES-ZH",
        "config.json": b'{"vocab": {}}',
        "silero_vad.onnx": b"FAKE-DETECTOR",
        "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2": tar_bytes,
    }
    shas = {k: hashlib.sha256(v).hexdigest() for k, v in fake_files.items()}
    shas["sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2"] = tar_sha

    real_build = cat_mod.build_catalog

    def _patched_catalog(kokoro_variant: str = "fp16"):
        base = real_build(kokoro_variant=kokoro_variant)
        out = {}
        for cid, spec in base.items():
            new_arts = []
            for a in spec.artifacts:
                if a.filename in shas:
                    new_arts.append(
                        cat_mod.ModelArtifact(
                            filename=a.filename,
                            url=a.url,
                            size_bytes=len(fake_files[a.filename]),
                            sha256=shas[a.filename],
                            extract_tar_bz2=a.extract_tar_bz2,
                            extracted_dir=a.extracted_dir,
                            required_files=a.required_files,
                            optional=a.optional,
                        )
                    )
                else:
                    new_arts.append(a)
            out[cid] = cat_mod.ComponentSpec(
                id=spec.id,
                name=spec.name,
                role=spec.role,
                languages=spec.languages,
                subdir=spec.subdir,
                source_name=spec.source_name,
                source_url=spec.source_url,
                license_name=spec.license_name,
                license_note=spec.license_note,
                artifacts=tuple(new_arts),
            )
        return out

    monkeypatch.setattr(cat_mod, "build_catalog", _patched_catalog)

    models_dir = tmp_path / "models"

    # 1) Corrupted download MUST fail SHA-256 check and delete the partial/bad file
    def _bad_downloader(url: str, dest: Path) -> None:
        dest.write_bytes(b"CORRUPTED-PAYLOAD")

    with pytest.raises(RuntimeError, match="SHA-256"):
        install_components(models_dir, ["zh"], downloader=_bad_downloader)
    assert not (models_dir / "kokoro-v1.1-zh" / "kokoro-v1.1-zh.fp16.onnx").exists()

    # 2) Valid download installs only selected components (`asr` + `zh`, NOT `ja`)
    def _good_downloader(url: str, dest: Path) -> None:
        dest.write_bytes(fake_files[dest.name])

    res = install_components(models_dir, ["asr", "zh"], downloader=_good_downloader)
    assert res["ok"] is True
    assert res["status"]["asr"]["installed"] is True
    assert res["status"]["zh"]["installed"] is True
    assert res["status"]["ja"]["installed"] is False
    # Archive deleted after extraction
    assert not (models_dir / "sensevoice" / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2").exists()
    assert resolve_component_paths(models_dir, "asr")["model"].name == "model.int8.onnx"
    assert resolve_component_paths(models_dir, "zh")["model"].name == "kokoro-v1.1-zh.fp16.onnx"
    assert resolve_component_paths(models_dir, "ja") == {}
    detector = resolve_component_paths(models_dir, "asr")["detector"]

    # An installation from before the detector gets only that. Without a connection everything stays as it was
    def _no_connection(url: str, dest: Path) -> None:
        asked.append(dest.name)
        raise OSError("no connection")

    asked: list[str] = []
    assert inspect_installed(models_dir)["asr"]["missing"] == []
    detector.unlink()
    assert inspect_installed(models_dir)["asr"]["missing"] == ["silero_vad.onnx"] and inspect_installed(tmp_path)["asr"]["missing"] == []
    assert install_components(models_dir, ["asr", "zh"], downloader=_no_connection)["status"]["asr"]["installed"] is True
    assert asked == ["silero_vad.onnx"] and "detector" not in resolve_component_paths(models_dir, "asr")
    install_components(models_dir, ["asr", "zh"], downloader=_bad_downloader)
    assert not detector.exists()  # a damaged one is not kept

    def _broken_proxy(url: str, dest: Path) -> None:
        raise BadStatusLine("?")

    install_components(models_dir, ["asr", "zh"], downloader=_broken_proxy)
    waits: list[float] = []
    with monkeypatch.context() as patch:  # Docker runs this before every start: where the connection hangs it must not take minutes
        patch.setattr("urllib.request.urlopen", lambda *args, timeout, **_kw: waits.append(timeout) or _no_connection("", detector))
        install_components(models_dir, ["asr", "zh"])
    assert waits == [10]
    install_components(models_dir, ["asr", "zh"], downloader=_good_downloader)
    assert detector.read_bytes() == b"FAKE-DETECTOR"

    # 3) Uninstall cleans everything including empty models directory
    rm = uninstall_components(models_dir)
    assert set(rm["removed"]) == {"asr", "zh"}
    assert not models_dir.exists()


def test_it_can_be_unpacked_with_an_older_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Python 3.11.2 of Debian 12 has no filters. It is still used while the new one cannot be downloaded (C-88)."""
    from app.catalog import _safe_extract_tar_bz2

    archive = tmp_path / "a.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tf:
        tf.addfile(tarfile.TarInfo("model/tokens.txt"))
    unpack = tarfile.TarFile.extractall
    monkeypatch.setattr(tarfile.TarFile, "extractall", lambda self, path: unpack(self, path))
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    _safe_extract_tar_bz2(archive, tmp_path)
    assert (tmp_path / "model/tokens.txt").exists()


def test_safe_extract_rejects_path_traversal(tmp_path: Path) -> None:
    from app.catalog import _safe_extract_tar_bz2

    bad_tar = tmp_path / "evil.tar.bz2"
    with tarfile.open(bad_tar, "w:bz2") as tf:
        info = tarfile.TarInfo(name="../escape.txt")
        data = b"nope"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="outside target dir"):
        _safe_extract_tar_bz2(bad_tar, tmp_path / "dest")


# ==============================================================================
# 2. Language Routing & Voice Selection Rules
# ==============================================================================


def test_a_character_that_speaks_english(tmp_path: Path) -> None:
    """The Gateway says so. With the Chinese voice of a character that has none for English, an English one speaks."""
    spoke: list[tuple[str, str]] = []

    class Model:
        def __init__(self, name: str, voices: list[str]) -> None:
            self.model_id, self.voices = name, voices

        def available_voices(self) -> list[str]:
            return self.voices

        def synthesize(self, _text: str, voice: str, _speed: float) -> tuple[np.ndarray, int]:
            spoke.append((self.model_id, voice))
            return np.zeros(240, dtype=np.float32), KOKORO_SAMPLE_RATE

    backend = OnnxVoiceBackend(VoiceCpuSettings(models_dir=tmp_path))
    backend._zh = Model("zh", ["zf_001", "zf_002", "af_maple"])  # type: ignore[assignment]
    backend._ja = Model("v1.0", ["jf_alpha", "af_heart", "bf_emma"])  # type: ignore[assignment]
    for voice in ("", "zf_002", "alloy", "bf_emma"):
        backend.synthesize("Good morning, Master!", voice=voice, language_hint="en")
    assert spoke == [("v1.0", "af_heart"), ("v1.0", "af_heart"), ("v1.0", "af_heart"), ("v1.0", "bf_emma")]
    spoke.clear()
    backend.synthesize("Good morning, Master!", voice="zf_002")  # as before, without the hint
    assert spoke == [("zh", "zf_002")]
    with pytest.raises(InvalidVoiceError):
        backend.synthesize("Good morning!", voice="nobody", language_hint="en")


@pytest.mark.parametrize("gives", [ValueError("zero-size array to reduction operation maximum which has no identity"), np.zeros(0, dtype=np.float32)])
def test_a_model_that_gives_no_sound_is_not_the_fault_of_the_text(tmp_path: Path, caplog: pytest.LogCaptureFixture, gives: Any) -> None:
    """Both come from a sound that is no number. It was a 400 that said nothing in the log, or a file without any sound."""
    def create(*_: Any, **__: Any) -> tuple[Any, int]:
        if isinstance(gives, Exception):
            raise gives
        return gives, KOKORO_SAMPLE_RATE

    holder = _KokoroHolder("ja", "kokoro-v1.0", {"model": tmp_path / "kokoro-v1.0.fp16.onnx"}, 1)
    holder._kokoro = SimpleNamespace(tokenizer=SimpleNamespace(known=lambda text: text), create=create)
    holder._to_phonemes = lambda text: text
    holder._voices_cache = ["jf_alpha"]
    backend = OnnxVoiceBackend(VoiceCpuSettings(models_dir=tmp_path))
    backend._ja = holder
    with TestClient(create_app(settings=VoiceCpuSettings(models_dir=tmp_path), backend=backend)) as service:
        said = service.post("/v1/audio/speech", json={"input": "こんにちは", "voice": "jf_alpha"})
        assert said.status_code == 500 and "kokoro-v1.0.fp16.onnx gave no sound" in said.json()["detail"] and "fp32" in said.json()["detail"]
        assert "gave no sound" in caplog.text and (not isinstance(gives, Exception) or str(gives) in caplog.text)  # and why
        assert service.post("/v1/audio/speech", json={"input": "……", "voice": "jf_alpha"}).status_code == 400


def test_language_detection_and_voice_resolution() -> None:
    assert detect_target_language("今天天氣真不錯") == "zh"
    assert detect_target_language("こんにちは、元気ですか？") == "ja"
    assert detect_target_language("Hello", voice="jf_alpha") == "ja"
    # Kanji alone could be either language, so the chosen voice decides
    assert detect_target_language("了解。", voice="jf_alpha") == "ja"
    assert detect_target_language("了解。", voice="zf_002") == detect_target_language("了解。") == "zh"
    assert detect_target_language("Hello", voice="zf_002") == "zh"
    assert detect_target_language("Hello", zh_installed=False, ja_installed=True) == "ja"

    zh_voices = ["zf_001", "zf_002", "zm_009"]
    ja_voices = ["jf_alpha", "jf_nezumi", "jm_kumo"]
    # Blank / OpenAI placeholders map to defaults
    assert resolve_voice_for_model("", zh_voices, target_lang="zh", default_voice="zf_001") == "zf_001"
    assert resolve_voice_for_model("alloy", zh_voices, target_lang="zh", default_voice="zf_001") == "zf_001"
    assert resolve_voice_for_model("alloy", ja_voices, target_lang="ja", default_voice="jf_alpha") == "jf_alpha"
    # Explicit character voice preserved
    assert resolve_voice_for_model("zf_002", zh_voices, target_lang="zh", default_voice="zf_001") == "zf_002"
    assert resolve_voice_for_model("jf_nezumi", ja_voices, target_lang="ja", default_voice="jf_alpha") == "jf_nezumi"
    # Cross-language Kokoro voice (e.g. character only set openai_voice=zf_002 and spoke Japanese) -> default ja
    assert resolve_voice_for_model("zf_002", ja_voices, target_lang="ja", default_voice="jf_alpha") == "jf_alpha"
    # Unknown arbitrary voice name raises
    with pytest.raises(InvalidVoiceError):
        resolve_voice_for_model("nonexistent_voice_xyz", zh_voices, target_lang="zh", default_voice="zf_001")


# ==============================================================================
# 3. FastAPI OpenAI-Compatible API Endpoints, Partial Installs & Auth
# ==============================================================================


@pytest.mark.parametrize(("heard", "text"), [("그.", ""), (" 그 ", ""), ("그。", ""), ("", ""), ("그래.", "그래."), ("Yeah.", "Yeah."), ("好。", "好。"), ("그 사람 누구야?", "그 사람 누구야?")])
def test_a_recording_in_which_nobody_speaks_has_no_text(monkeypatch: pytest.MonkeyPatch, heard: str, text: str) -> None:
    """SenseVoice always hears something. In a quiet room it is one Korean syllable, and the character answered it (C-68)."""
    monkeypatch.setitem(sys.modules, "soundfile", SimpleNamespace(read=lambda file, dtype: (np.zeros(16000, dtype=dtype), 16000), LibsndfileError=ValueError))
    listener = _SenseVoiceHolder({}, 1)
    result = SimpleNamespace(text=heard, lang="<|ko|>")
    listener._recognizer = SimpleNamespace(create_stream=lambda: SimpleNamespace(accept_waveform=lambda rate, data: None, result=result), decode_stream=lambda stream: None)
    assert listener.transcribe(_make_sine_wav()).text == text


@pytest.mark.parametrize(("heard", "somebody", "text", "asked"), [
    ("Yeah.", False, "", True), ("The.", False, "", True), ("我。", False, "", True), (".", False, "", True), ("嗯。", False, "", True),
    ("Yeah.", True, "Yeah.", True), ("好。", True, "好。", True), ("不要。", True, "不要。", True),
    ("Thanks.", False, "", True), ("I'm.", False, "", True),
    ("今天天氣如何？", False, "今天天氣如何？", False), ("Good morning.", False, "Good morning.", False), ("おはよ。", False, "おはよ。", False),
])
def test_noise_is_not_taken_for_a_short_word(monkeypatch: pytest.MonkeyPatch, heard: str, somebody: bool, text: str, asked: bool) -> None:
    """A fan or a hum becomes "Yeah." or "The." (C-68). The detector decides, but never about a whole sentence: it misses some that are spoken quietly."""
    steps: list[int] = []
    detector = SimpleNamespace(reset=lambda: None, accept_waveform=lambda data: steps.append(len(data)), is_speech_detected=lambda: somebody and len(steps) > 3)
    config = SimpleNamespace(silero_vad=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(VadModelConfig=lambda: config, VoiceActivityDetector=lambda config, buffer_size_in_seconds: detector))
    for rate in (16000, 24000):
        steps.clear()
        monkeypatch.setitem(sys.modules, "soundfile", SimpleNamespace(read=lambda file, dtype, rate=rate: (np.zeros(rate, dtype=dtype), rate), LibsndfileError=ValueError))
        listener = _SenseVoiceHolder({"detector": Path("silero_vad.onnx")}, 1)
        result = SimpleNamespace(text=heard, lang="<|en|>")
        listener._recognizer = SimpleNamespace(create_stream=lambda: SimpleNamespace(accept_waveform=lambda rate, data: None, result=result), decode_stream=lambda stream: None)
        assert listener.transcribe(_make_sine_wav()).text == text
        assert bool(steps) is asked and set(steps) <= {512}
        if asked and not somebody:
            assert 31 <= len(steps) <= 34  # one second and a little silence, at the only rate the detector knows


def test_the_detector_forgets_the_recording_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is left in the middle of a word. Without a reset the noise after it would be taken for somebody as well."""
    config = SimpleNamespace(silero_vad=SimpleNamespace())

    class Detector:
        heard = False

        def reset(self) -> None:
            self.heard = False

        def accept_waveform(self, data: np.ndarray) -> None:
            self.heard = self.heard or bool(data.any())

        def is_speech_detected(self) -> bool:
            return self.heard

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(VadModelConfig=lambda: config, VoiceActivityDetector=lambda config, buffer_size_in_seconds: Detector()))
    listener = _SenseVoiceHolder({"detector": Path("silero_vad.onnx")}, 1)
    somebody, noise = np.ones(16000, dtype=np.float32), np.zeros(16000, dtype=np.float32)
    assert [listener._somebody_speaks(data, 16000) for data in (somebody, noise, somebody)] == [True, False, True]
    # Tried with the real model: at 0.5 it misses short words that are spoken quietly, and with a longer minimum the short ones
    assert vars(config.silero_vad) | {"model": ""} == {"model": "", "threshold": 0.3, "min_speech_duration": 0.05, "min_silence_duration": 0.1}


def test_the_log_says_that_there_is_no_detector(caplog: pytest.LogCaptureFixture) -> None:
    """After an update the models are still the ones from before. Nothing else would say why noise gets an answer."""
    _SenseVoiceHolder({"detector": Path("silero_vad.onnx")}, 1)
    assert not caplog.messages
    _SenseVoiceHolder({}, 1)
    assert "silero_vad.onnx" in caplog.text


def test_the_precision_can_be_written_in_capitals(tmp_path: Path) -> None:
    """The service reads it like that from .env, and the installer passes on what stands there."""
    for command in (["plan"], ["status", "--models-dir", str(tmp_path)], ["install", "--models-dir", str(tmp_path)]):
        assert catalog_main([*command, "--variant", "FP32", *(["--components", ""] if command[0] != "status" else [])]) == 0


def test_a_detector_that_does_not_work_costs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[int] = []
    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(VadModelConfig=lambda: tried.append(1) or 1 / 0))
    listener = _SenseVoiceHolder({"detector": Path("silero_vad.onnx")}, 1)
    assert [listener._somebody_speaks(np.zeros(16000, dtype=np.float32), 16000) for _ in range(3)] == [True] * 3
    assert tried == [1]


def test_api_full_flow_wav_pcm_voices_models_and_asr() -> None:
    fake = _FakeVoiceBackend()
    app = create_app(settings=VoiceCpuSettings(), backend=fake)
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200 and h.json()["ok"] is True
        assert h.json()["installed"] == {"asr": True, "zh": True, "ja": True}

        m = client.get("/v1/models")
        assert m.status_code == 200
        model_ids = {item["id"] for item in m.json()["data"]}
        assert {"sensevoice-small-int8", "whisper-1", "kokoro-v1.1-zh", "kokoro-v1.0", "tts-1"} == model_ids

        for path in ("/v1/voices", "/v1/audio/voices"):
            v = client.get(path)
            assert v.status_code == 200
            vd = v.json()
            assert vd["default_voices"]["zh"] == "zf_001"
            assert vd["default_voices"]["ja"] == "jf_alpha"
            assert "zf_002" in vd["by_language"]["zh"]
            assert "jf_nezumi" in vd["by_language"]["ja"]

        # Chinese TTS with OpenAI default placeholder -> resolves to zf_001 & returns valid 24kHz RIFF WAV
        r_zh = client.post(
            "/v1/audio/speech",
            json={"model": "tts-1", "input": "今天天氣真好！", "voice": "alloy", "response_format": "wav"},
        )
        assert r_zh.status_code == 200
        assert r_zh.headers["content-type"].startswith("audio/wav")
        assert r_zh.headers["x-voice-id"] == "zf_001"
        assert r_zh.headers["x-voice-model"] == "kokoro-v1.1-zh"
        assert r_zh.content[:4] == b"RIFF"
        with wave.open(io.BytesIO(r_zh.content), "rb") as wf:
            assert wf.getframerate() == 24000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2

        # Japanese TTS with explicit voice & raw PCM
        r_ja = client.post(
            "/v1/audio/speech",
            json={"model": "tts-1", "input": "おはようございます！", "voice": "jf_nezumi", "response_format": "pcm"},
        )
        assert r_ja.status_code == 200
        assert r_ja.headers["x-voice-id"] == "jf_nezumi"
        assert r_ja.headers["x-voice-model"] == "kokoro-v1.0"
        assert r_ja.headers["content-type"].startswith("audio/pcm")
        assert len(r_ja.content) == 2400 * 2

        # Cross-language fallback when character only configured zh voice
        r_ja_fb = client.post(
            "/v1/audio/speech",
            json={"model": "tts-1", "input": "こんにちは！", "voice": "zf_002", "response_format": "wav"},
        )
        assert r_ja_fb.status_code == 200 and r_ja_fb.headers["x-voice-id"] == "jf_alpha"

        # Kanji alone could be Chinese; the gateway says which language the character speaks
        for headers, voice_id in (({}, "zf_001"), ({"X-Voice-Language": "ja"}, "jf_alpha")):
            assert client.post("/v1/audio/speech", json={"input": "了解！"}, headers=headers).headers["x-voice-id"] == voice_id

        assert client.post("/v1/audio/speech", json={"input": "好" * 4097}).status_code == 422

        # Invalid explicit voice -> HTTP 400
        r_bad = client.post(
            "/v1/audio/speech",
            json={"model": "tts-1", "input": "你好", "voice": "totally_invalid_speaker"},
        )
        assert r_bad.status_code == 400

        # ASR transcription: json, text, verbose_json
        wav_bytes = _make_sine_wav()
        r_asr = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            data={"model": "whisper-1"},
        )
        assert r_asr.status_code == 200 and r_asr.json() == {"text": "你好，語音辨識正常。"}

        r_asr_txt = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            data={"response_format": "text", "language": "ja"},
        )
        assert r_asr_txt.status_code == 200 and r_asr_txt.text == "こんにちは"

        r_asr_v = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            data={"response_format": "verbose_json"},
        )
        assert r_asr_v.status_code == 200
        assert {"task", "language", "duration", "text"} == set(r_asr_v.json().keys())


def test_single_language_and_empty_installs_behave_cleanly(tmp_path: Path) -> None:
    # Real OnnxVoiceBackend with empty models_dir MUST start cleanly with zero downloads!
    real_empty = OnnxVoiceBackend(VoiceCpuSettings(models_dir=tmp_path / "empty_models"))
    app_empty = create_app(settings=VoiceCpuSettings(models_dir=tmp_path / "empty_models"), backend=real_empty)
    with TestClient(app_empty) as client:
        assert client.get("/health").json()["installed"] == {"asr": False, "zh": False, "ja": False}
        assert client.get("/v1/models").json()["data"] == []
        assert client.get("/v1/voices").json()["voices"] == []
        assert client.post("/v1/audio/speech", json={"input": "你好"}).status_code == 503
        r_asr = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", _make_sine_wav(), "audio/wav")})
        assert r_asr.status_code == 503

    # Chinese-only install: Chinese works, Japanese returns clear HTTP 503
    zh_only = _FakeVoiceBackend(asr_installed=False, zh_installed=True, ja_installed=False)
    app_zh = create_app(settings=VoiceCpuSettings(), backend=zh_only)
    with TestClient(app_zh) as client:
        assert client.post("/v1/audio/speech", json={"input": "中文正常"}).status_code == 200
        r_ja = client.post("/v1/audio/speech", json={"input": "こんにちは"})
        assert r_ja.status_code == 503 and "Kokoro v1.0" in r_ja.json()["detail"]
        assert r_ja.headers["x-voice-missing"] == "ja"
        r_asr = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", _make_sine_wav(), "audio/wav")})
        assert r_asr.status_code == 503 and "SenseVoice" in r_asr.json()["detail"]
        assert r_asr.headers["x-voice-missing"] == "asr"

    # Japanese-only install: Japanese works, Chinese returns clear HTTP 503
    ja_only = _FakeVoiceBackend(asr_installed=True, zh_installed=False, ja_installed=True)
    app_ja = create_app(settings=VoiceCpuSettings(), backend=ja_only)
    with TestClient(app_ja) as client:
        assert client.post("/v1/audio/speech", json={"input": "おはようございます"}).status_code == 200
        r_zh = client.post("/v1/audio/speech", json={"input": "中文沒裝"})
        assert r_zh.status_code == 503 and "Kokoro v1.1-zh" in r_zh.json()["detail"]
        assert r_zh.headers["x-voice-missing"] == "zh"


def test_optional_bearer_auth_protects_v1_but_leaves_health_open() -> None:
    fake = _FakeVoiceBackend()
    app = create_app(settings=VoiceCpuSettings(api_key="secret-cpu-token"), backend=fake)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/models").status_code == 401
        assert client.get("/v1/voices", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/v1/models", headers={"Authorization": "Bearer secret-cpu-token"}).status_code == 200
        assert (
            client.post(
                "/v1/audio/speech",
                headers={"Authorization": "Bearer secret-cpu-token"},
                json={"input": "驗證通過"},
            ).status_code
            == 200
        )

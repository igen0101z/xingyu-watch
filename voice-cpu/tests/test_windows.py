"""C-83. What is different on Windows, and what both uninstallers do with the Gateway."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
import re
import ssl
import subprocess
import sys
import tarfile
import urllib.error
from pathlib import Path
from types import ModuleType

import pytest

from app import catalog, phonemes
from app.gateway_config import reset


@pytest.fixture
def espeak(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type:
    class EspeakAPI:
        @staticmethod
        def _data_path_argument(data_path, version, tempdir=None) -> bytes:
            return b"as before"

    for name in ("phonemizer", "phonemizer.backend", "phonemizer.backend.espeak", "phonemizer.backend.espeak.api"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sys.modules["phonemizer.backend.espeak.api"].EspeakAPI = EspeakAPI
    phonemes.espeak_reads_any_folder.cache_clear()
    phonemes.espeak_reads_any_folder()
    yield EspeakAPI
    phonemes.espeak_reads_any_folder.cache_clear()


def test_english_is_read_in_a_folder_named_in_another_language(espeak: type, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """espeak-ng found no files below a folder named 小明 and ended the whole service at the first sentence."""
    here = tmp_path / "小明" / "voice-cpu"
    here.mkdir(parents=True)
    monkeypatch.chdir(here)
    found = espeak._data_path_argument(here / ".venv" / "espeak-ng-data", (1, 52), None)
    assert found == os.path.join(".venv", "espeak-ng-data").encode()


def test_a_folder_it_cannot_read_is_an_error_and_not_the_end(espeak: type, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="English name"):
        espeak._data_path_argument(tmp_path / "小明" / "espeak-ng-data", (1, 52), None)
    assert espeak._data_path_argument("x" * 200, (1, 52), None) == b"as before"  # what is too long is for phonemizer


def test_another_phonemizer_is_left_as_it_is(espeak: type) -> None:
    del espeak._data_path_argument
    phonemes.espeak_reads_any_folder.cache_clear()
    phonemes.espeak_reads_any_folder()
    assert not hasattr(espeak, "_data_path_argument")


OURS = {"shared_voice_provider": "openai_audio", "shared_voice_asr_base_url": "http://127.0.0.1:18766/v1", "shared_voice_tts_base_url": "http://127.0.0.1:18766/v1"}
NONE = {"shared_voice_provider": "none", "shared_voice_asr_base_url": "", "shared_voice_tts_base_url": ""}


@pytest.mark.parametrize(("settings", "mode", "result"), [
    (OURS, "auto", "reset"),
    ({**OURS, "shared_voice_asr_base_url": "http://voice-cpu:18766/v1", "shared_voice_tts_base_url": ""}, "auto", "reset"),
    ({**OURS, "shared_voice_asr_base_url": "http://192.168.1.20:187660/v1", "shared_voice_tts_base_url": ""}, "auto", "other"),
    ({**OURS, "shared_voice_provider": "omlx"}, "auto", "other"),
    ({**OURS, "shared_voice_asr_base_url": "http://localhost:18766/v1", "shared_voice_tts_base_url": "http://[::1]:18766/v1"}, "auto", "reset"),
    ({**OURS, "shared_voice_asr_base_url": "http://192.168.1.20:18766/v1", "shared_voice_tts_base_url": "http://192.168.1.20:18766/v1"}, "auto", "other"),
    ({**OURS, "shared_voice_provider": "omlx"}, "yes", "reset"),
])
def test_only_a_gateway_that_used_it_goes_back_to_text(tmp_path: Path, settings: dict, mode: str, result: str) -> None:
    path = tmp_path / "runtime_config.json"
    path.write_text(json.dumps({**settings, "bot": "星語"}), encoding="utf-8")
    assert reset(str(path), "18766", mode) == result
    assert json.loads(path.read_text(encoding="utf-8")) == {**(NONE if result == "reset" else settings), "bot": "星語"}
    assert [p.name for p in tmp_path.iterdir()] == ["runtime_config.json"]


def test_a_backup_that_was_removed_is_no_longer_one(tmp_path: Path) -> None:
    """It said that the Gateway was not using this service, and the backup went on pointing at it."""
    path = tmp_path / "runtime_config.json"
    main = {"shared_voice_provider": "omlx", "shared_voice_tts_base_url": "http://192.168.1.20:8000/v1"}
    path.write_text(json.dumps({**main, **{k.replace("shared", "backup"): v for k, v in OURS.items()}}), encoding="utf-8")
    assert reset(str(path), "18766") == "backup"
    assert json.loads(path.read_text(encoding="utf-8")) == {**main, **{k.replace("shared", "backup"): v for k, v in NONE.items()}}
    assert reset(str(path), "18766") == "other"


def test_settings_that_cannot_be_written_are_named_and_stay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the right to change them, removing ended in the middle with a traceback."""
    path = tmp_path / "runtime_config.json"
    path.write_text(json.dumps(OURS), encoding="utf-8")

    def refused(*_: object) -> None:
        raise PermissionError("not yours")

    monkeypatch.setattr(os, "replace", refused)
    assert reset(str(path), "18766") == "unwritable: not yours"
    assert json.loads(path.read_text(encoding="utf-8")) == OURS and [p.name for p in tmp_path.iterdir()] == ["runtime_config.json"]


def test_settings_that_cannot_be_read_stay_as_they_are(tmp_path: Path) -> None:
    path = tmp_path / "runtime_config.json"
    path.write_text("{", encoding="utf-8")
    assert reset(str(path), "18766").startswith("unreadable: ")
    assert path.read_text(encoding="utf-8") == "{"


def test_a_windows_that_knows_no_authorities_can_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A new Windows only had 14, and every download ended with CERTIFICATE_VERIFY_FAILED."""
    monkeypatch.setattr(ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    used = []

    def urlopen(request, timeout, context):
        used.append(context)
        raise urllib.error.URLError("no network in a test")

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.URLError):
        catalog._default_download("https://example.com/model.onnx", tmp_path / "model.onnx")
    assert used[0].verify_mode == ssl.CERT_REQUIRED and used[0].check_hostname and len(used[0].get_ca_certs()) > 50


def test_a_failed_download_is_one_sentence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def failed(url: str, dest: Path) -> None:
        raise urllib.error.URLError("no network in a test")

    monkeypatch.setattr(catalog, "_default_download", failed)
    assert catalog.main(["install", "--models-dir", str(tmp_path), "--components", "zh", "--yes"]) == 1
    said = capsys.readouterr().err
    assert "no network in a test" in said and "Run this again" in said and "Traceback" not in said


def test_without_the_list_of_mozilla_the_computer_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """After an update by hand, `certifi` can be missing."""
    monkeypatch.setitem(sys.modules, "certifi", None)
    context = catalog._trusted()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_a_model_that_was_half_unpacked_is_unpacked_again(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The window was closed while SenseVoice was unpacked. Its files were there, so installing again took them for complete."""
    spec = catalog.build_catalog()["asr"]
    folder, buffer = spec.artifacts[0].extracted_dir, io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:bz2") as tar:
        for name, data in (("tokens.txt", b"tokens"), ("model.int8.onnx", b"the whole model")):
            info = tarfile.TarInfo(f"{folder}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    archive = dataclasses.replace(spec.artifacts[0], sha256=hashlib.sha256(buffer.getvalue()).hexdigest())
    monkeypatch.setattr(catalog, "build_catalog", lambda **_: {"asr": dataclasses.replace(spec, artifacts=(archive,))})
    unpack = tarfile.TarFile.extractall

    def closed(tar: tarfile.TarFile, to: Path, *_: object, **__: object) -> None:
        unpack(tar, to)
        (Path(to) / folder / "model.int8.onnx").write_bytes(b"the wh")
        raise KeyboardInterrupt

    monkeypatch.setattr(tarfile.TarFile, "extractall", closed)
    with pytest.raises(KeyboardInterrupt):
        catalog.install_components(tmp_path, ["asr"], downloader=lambda url, dest: dest.write_bytes(buffer.getvalue()))
    monkeypatch.setattr(tarfile.TarFile, "extractall", unpack)
    catalog.install_components(tmp_path, ["asr"], downloader=lambda url, dest: dest.write_bytes(buffer.getvalue()))
    assert (tmp_path / "sensevoice" / folder / "model.int8.onnx").read_bytes() == b"the whole model"
    assert [p.name for p in (tmp_path / "sensevoice").iterdir()] == [folder]


@pytest.mark.skipif(sys.platform == "win32", reason="the script is for Linux")
@pytest.mark.parametrize(("line", "value"), [
    ("MODELS=/srv/my models", "/srv/my models"), ('MODELS="/srv/models"', "/srv/models"), (" MODELS = '/srv/a # b' # note", "/srv/a # b"),
    ("MODELS=/srv/models # note", "/srv/models"), ("MODELS=1\nMODELS=2", "2"), ("MODELS=", ""), ("OTHER_MODELS=1", ""),
])
@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh"])
def test_linux_reads_the_settings_as_windows_does(tmp_path: Path, name: str, line: str, value: str) -> None:
    """Models in a folder that was written with quotes stayed on the disk after "Removed."."""
    (tmp_path / ".env").write_text(line + "\n", encoding="utf-8")
    script = (Path(__file__).parents[1] / name).read_text(encoding="utf-8")
    read = re.search(r"^from_env\(\) \{.*?^\}", script, re.M | re.S)[0]
    ran = subprocess.run(["bash", "-euo", "pipefail", "-c", f"ENV_FILE='{tmp_path}/.env'\n{read}\nprintf %s \"$(from_env MODELS)\""], capture_output=True, text=True)
    assert (ran.stdout, ran.returncode) == (value, 0), ran.stderr

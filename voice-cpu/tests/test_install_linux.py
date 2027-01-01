"""What `install.sh` does with the choices of the last time. Nothing is installed: other programs stand in for the real ones."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the script is for Linux")
USUAL = {"VOICE_CPU_HOST": "127.0.0.1", "VOICE_CPU_PORT": "18766", "VOICE_CPU_KOKORO_VARIANT": "fp16"}
CHOSEN = {"VOICE_CPU_HOST": "0.0.0.0", "VOICE_CPU_PORT": "18800", "VOICE_CPU_KOKORO_VARIANT": "fp32"}


@pytest.fixture
def install(tmp_path: Path):
    here = tmp_path / "voice-cpu"
    here.mkdir()
    shutil.copy(Path(__file__).parents[1] / "install.sh", here)
    for name, does in (("bin/id", "echo 1000"), ("bin/python3", 'echo "asked: $*"'), ("voice-cpu/.venv/bin/python", f'echo "$*" >> "{tmp_path}/ran"')):
        program = tmp_path / name
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text(f"#!/bin/sh\n{does}\n")
        program.chmod(0o755)

    def run(before: str | None, *options: str, models: str = str(here / "models"), **more: str) -> tuple[dict[str, str], str]:
        """The settings afterwards as the service reads them, and what was said."""
        if before is not None:
            (here / ".env").write_bytes(before.encode())
        env = {k: v for k, v in os.environ.items() if not k.startswith("VOICE_CPU_")} | {"PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", **more}
        ran = subprocess.run(["bash", str(here / "install.sh"), "--yes", *options], env=env, capture_output=True, text=True, timeout=60)
        assert ran.returncode == 0, ran.stdout + ran.stderr
        after = dict(line.split("=", 1) for line in (here / ".env").read_text(encoding="utf-8").splitlines() if "=" in line)
        assert after.pop("VOICE_CPU_MODELS_DIR") == f'"{models}"'  # systemd takes a note behind it for a part of it
        assert f"--models-dir {models} --components" in (tmp_path / "ran").read_text(encoding="utf-8").splitlines()[-1]
        return after, ran.stdout

    return run


@pytest.mark.parametrize("before", [
    "VOICE_CPU_HOST=0.0.0.0\nVOICE_CPU_PORT=18800\nVOICE_CPU_KOKORO_VARIANT=fp32\nVOICE_CPU_API_KEY=one of mine\n",
    "VOICE_CPU_HOST=0.0.0.0\r\nVOICE_CPU_PORT=18800\r\nVOICE_CPU_KOKORO_VARIANT=fp32\r\nVOICE_CPU_API_KEY=one of mine\r\n",
    "VOICE_CPU_HOST=\"0.0.0.0\" # everybody\nVOICE_CPU_PORT=1\nVOICE_CPU_KOKORO_VARIANT='fp32'\nVOICE_CPU_PORT=18800 # free\nVOICE_CPU_API_KEY=one of mine",
])
def test_installing_again_keeps_what_was_chosen_before(install, before: str) -> None:
    """The port and the address went back to the usual ones, and the Gateway no longer reached the service."""
    after, said = install(before)
    assert after == {**CHOSEN, "VOICE_CPU_API_KEY": "one of mine"}
    assert "--variant fp32" in said and ":18800/health" in said
    assert install(None)[0] == after  # and once more


def test_an_option_wins_then_the_environment_then_the_last_time(install) -> None:
    before = "".join(f"{name}={value}\n" for name, value in CHOSEN.items())
    after, _ = install(before, "--port", "18900", VOICE_CPU_PORT="18901", VOICE_CPU_KOKORO_VARIANT="fp16")
    assert after == {"VOICE_CPU_HOST": "0.0.0.0", "VOICE_CPU_PORT": "18900", "VOICE_CPU_KOKORO_VARIANT": "fp16"}


@pytest.mark.parametrize("before", ["VOICE_CPU_MODELS_DIR=/srv/models\n", "VOICE_CPU_MODELS_DIR=\"/srv/my models\" # the big disk\n", "VOICE_CPU_PORT=18800\r\nVOICE_CPU_MODELS_DIR=/srv/models\r\n"])
def test_the_models_stay_in_the_folder_that_was_chosen(install, before: str) -> None:
    """All of them were downloaded again, into the usual folder, and the setting was gone."""
    folder = "/srv/my models" if "my" in before else "/srv/models"
    for again in (before, None):
        install(again, models=folder)
    for other in ("/srv/others", "/srv/R&D | models"):
        install(None, models=other, VOICE_CPU_MODELS_DIR=other)
        install(None, models=other)


def test_after_the_folder_was_moved_the_models_in_it_are_used(install, tmp_path: Path) -> None:
    """The old place was still in the settings, and everything was downloaded there again."""
    (tmp_path / "voice-cpu" / "models").mkdir()
    install(f"VOICE_CPU_MODELS_DIR={tmp_path}/before/voice-cpu/models\n")
    (tmp_path / "disk").mkdir()  # one of one's own stays, also when there is a usual one
    install(f"VOICE_CPU_MODELS_DIR={tmp_path}/disk\n", models=str(tmp_path / "disk"))


@pytest.mark.parametrize("before", [None, "VOICE_CPU_HOST=\nVOICE_CPU_PORT= # none\n"])
def test_the_first_time_it_is_the_usual_one(install, before: str | None) -> None:
    assert install(before)[0] == USUAL

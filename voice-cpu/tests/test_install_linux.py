"""What `install.sh` does with the choices of the last time. Nothing is installed: other programs stand in for the real ones."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the script is for Linux")
PYTHON = re.search(r"^FROM python:(.+)-slim$", (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8"), re.M)[1]
USUAL = {"VOICE_CPU_HOST": "127.0.0.1", "VOICE_CPU_PORT": "18766", "VOICE_CPU_KOKORO_VARIANT": "fp16"}
CHOSEN = {"VOICE_CPU_HOST": "0.0.0.0", "VOICE_CPU_PORT": "18800", "VOICE_CPU_KOKORO_VARIANT": "fp32"}


@pytest.fixture
def install(tmp_path: Path):
    here = tmp_path / "voice-cpu"
    here.mkdir()
    shutil.copy(Path(__file__).parents[1] / "install.sh", here)
    for name, does in (("bin/id", "echo 1000"), ("bin/python3", 'echo "asked: $*"'), ("voice-cpu/.venv/bin/python", f'case "$*" in *python_version*) echo {PYTHON} ;; *) echo "$*" >> "{tmp_path}/ran" ;; esac')):
        program = tmp_path / name
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text(f"#!/bin/sh\n{does}\n")
        program.chmod(0o755)

    def run(before: str | None, *options: str, models: str = str(here / "models"), machine: str = "x86_64", **more: str) -> tuple[dict[str, str], str]:
        """The settings afterwards as the service reads them, and what was said."""
        (tmp_path / "bin/uname").write_text(f"#!/bin/sh\necho {machine}\n")
        (tmp_path / "bin/uname").chmod(0o755)
        if before is not None:
            (here / ".env").write_bytes(before.encode())
        env = {k: v for k, v in os.environ.items() if not k.startswith("VOICE_CPU_")} | {"PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", **more}
        ran = subprocess.run(["bash", str(here / "install.sh"), "--yes", *options], env=env, capture_output=True, text=True, timeout=60)
        assert ran.returncode == 0, ran.stdout + ran.stderr
        after = dict(line.split("=", 1) for line in (here / ".env").read_text(encoding="utf-8").splitlines() if "=" in line)
        assert after.pop("VOICE_CPU_MODELS_DIR") == f'"{models}"'  # systemd takes a note behind it for a part of it
        assert f"--models-dir {models} --components" in (line := (tmp_path / "ran").read_text(encoding="utf-8").splitlines()[-1]) and f"--variant {after['VOICE_CPU_KOKORO_VARIANT']} " in line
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
    assert install(None, "--variant", "fp32", VOICE_CPU_KOKORO_VARIANT="fp16")[0]["VOICE_CPU_KOKORO_VARIANT"] == "fp32"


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


@pytest.mark.parametrize("machine", ["aarch64", "arm64"])
def test_on_arm_the_usual_one_is_the_full_model(install, machine: str) -> None:
    """The half-sized models give no sound for many sentences there (C-86)."""
    after, said = install(None, machine=machine)
    assert after == {**USUAL, "VOICE_CPU_KOKORO_VARIANT": "fp32"} and "--variant fp32" in said and "354 MB" in said
    assert install("VOICE_CPU_KOKORO_VARIANT=fp16\n", machine=machine)[0]["VOICE_CPU_KOKORO_VARIANT"] == "fp16"  # somebody's choice


@pytest.mark.parametrize("chosen", [None, "", "fp16", "fp32"])
def test_in_docker_the_usual_one_is_left_to_the_program(tmp_path: Path, chosen: str | None) -> None:
    for name in ("python", "uvicorn"):
        (tmp_path / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{tmp_path}/ran"\n')
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "VOICE_CPU_COMPONENTS": "asr,ja"} | ({} if chosen is None else {"VOICE_CPU_KOKORO_VARIANT": chosen})
    subprocess.run(["sh", str(Path(__file__).parents[1] / "entrypoint.sh")], env=env, check=True, timeout=60)
    ran = (tmp_path / "ran").read_text().splitlines()
    assert ran[0] == "python -m app.catalog install --models-dir /app/models --components asr,ja" + (f" --variant {chosen}" if chosen else "") + " --yes"
    assert ran[1].startswith("uvicorn app.main:app")


@pytest.mark.parametrize("machine", ["x86_64", "aarch64", "arm64"])
def test_the_image_brings_a_compiler_only_where_a_package_has_to_be_built(tmp_path: Path, machine: str) -> None:
    """mojimoji has no ready file for ARM, and the whole image failed there."""
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8")
    step = re.search(r"^COPY requirements\.txt \.\n(?:#.*\n)*RUN ((?:.*\\\n)*.*)", dockerfile, re.M)[1]
    for name in ("apt-get", "pip", "rm"):
        (tmp_path / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{tmp_path}/ran"\n')
    (tmp_path / "uname").write_text(f"#!/bin/sh\necho {machine}\n")
    for program in tmp_path.iterdir():
        program.chmod(0o755)
    subprocess.run(["sh", "-c", step], env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}, check=True, timeout=60)
    ran = (tmp_path / "ran").read_text().splitlines()
    packages = next(i for i, line in enumerate(ran) if line.startswith("pip") and "-r requirements.txt" in line)
    before, after = " ".join(ran[:packages]), " ".join(ran[packages + 1:])
    assert ("install" in before and "g++" in before, "purge" in after and "g++" in after) == ((False, False) if machine == "x86_64" else (True, True))

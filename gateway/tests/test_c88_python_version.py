"""C-88: everybody runs the version of Python that was tested. It is downloaded, and when that fails the one from before is used."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

GATEWAY = Path(__file__).resolve().parents[1]
REPO = GATEWAY.parent


def text(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize(("folder", "windows", "linux"), [("gateway", "gateway/run.ps1", "gateway/deploy/install-lxc.sh"), ("voice-cpu", "voice-cpu/install.ps1", "voice-cpu/install.sh")])
def test_it_is_the_same_version_everywhere(folder: str, windows: str, linux: str) -> None:
    """With only two numbers, Docker keeps what the computer has, and uv takes an older one that is there."""
    version = re.search(r"^FROM python:(\d+\.\d+\.\d+)-slim$", text(f"{folder}/Dockerfile"), re.M)[1]
    assert f'$Needed = "{version}"' in text(windows) and f'\nPYTHON="{version}"\n' in text(linux)
    for checks in (".github/workflows/ci.yml", "public/.github/workflows/ci.yml"):
        if (REPO / checks).exists():
            assert f'python-version: "{version}"' in text(checks), checks
            assert set(re.findall(r'python-version: "(.+)"', text(checks))) <= {"3.14.11", "3.12.16"}, checks


@pytest.mark.parametrize(("folder", "windows", "linux"), [("gateway", "gateway/run.ps1", "gateway/deploy/install-lxc.sh"), ("voice-cpu", "voice-cpu/install.ps1", "voice-cpu/install.sh")])
def test_the_packages_can_be_installed_with_the_oldest_one_that_is_still_used(folder: str, windows: str, linux: str) -> None:
    """When the new Python cannot be downloaded, the one from before gets the same list of packages. And on Windows the speech service
    keeps its Python until somebody installs it again: every start tried to update its packages and filled the window with errors."""
    oldest = re.search(r"--python-version (\S+)", text(f"{folder}/requirements.txt"))[1]
    assert re.search(r'^Update-Venv \$\w+ \$Needed "(.+)"$', text(windows), re.M)[1] == oldest == re.search(r'^OLDEST="(.+)"$', text(linux), re.M)[1]


VENV = "uv venv --quiet --seed --managed-python --python 3.14.11 .venv"  # without the version it takes any, and without --seed there is no pip
STAND_INS = r"""$ErrorActionPreference = "Stop"
. "{shared}"
$GatewayDir = $PSScriptRoot
Set-Location -LiteralPath $GatewayDir
function Get-VenvVersion {{ if (Test-Path ".venv\version") {{ return [IO.File]::ReadAllText((Join-Path $PSScriptRoot ".venv\version")) }}; return "" }}
function Get-Uv {{ if ("{fails}" -eq "download") {{ throw "no network" }} }}
function Invoke-Uv {{
    "uv $args in $env:UV_PYTHON_INSTALL_DIR" | Out-Host
    $global:LASTEXITCODE = [int]("{fails}" -eq $args[0])
    if ($args[0] -eq "python") {{ New-Item -ItemType Directory -Force ".python\cpython-3.14.11-windows" | Out-Null }}
    if ($args[0] -eq "venv") {{ New-Item -ItemType Directory ".venv" | Out-Null; [IO.File]::WriteAllText((Join-Path $PSScriptRoot ".venv\version"), "3.14.11") }}
}}
if ("{fails}" -ne "start") {{ function Install-Packages {{
    $now = Get-VenvVersion
    "packages for $now" | Out-Host
    if ("{fails}" -eq "wait") {{ "x" > busy; foreach ($i in 1..300) {{ if (Test-Path "go") {{ break }}; Start-Sleep -Milliseconds 100 }} }}
    if ("{fails}" -eq "delete") {{ $script:InUse = [IO.File]::Open((Join-Path $PSScriptRoot ".venv-before\pyvenv.cfg"), "Open", "Read", "Read") }}
    $global:LASTEXITCODE = [int]("{fails}" -eq "packages" -and $now -eq "3.14.11" -or "{fails}" -eq "all packages")
}} }}
{lines}
"READY"
if ($IsNew) {{ "NEW" }}
if ("{fails}" -eq "wait") {{ Update-Venv $GatewayDir $Needed "3.11"; "AGAIN" }}
"""


def environment(folder: Path, name: str, version: str) -> None:
    """`version` can end with "ready", as it is once its packages are there, or "half" when only a part of it was deleted."""
    version, _, state = version.partition(" ")
    (folder / name).mkdir()
    (folder / name / "pyvenv.cfg").write_text("home = somewhere")
    if state != "half":
        (folder / name / "version").write_text(version)
    if state == "ready":
        (folder / name / "xingyu-ready").write_text(version)


def window(folder: Path, fails: str) -> subprocess.Popen[str]:
    """Runs the lines of run.ps1 itself, with something else in place of what needs the network."""
    lines = re.search(r'^\$Needed = .*?^\$IsNew = .*?$', text("gateway/run.ps1"), re.M | re.S)[0]
    script = folder / f"try {fails}.ps1"
    script.write_text(STAND_INS.format(shared=REPO / "scripts/windows-python.ps1", fails=fails, lines=lines), encoding="utf-8-sig")
    return subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")


def start_on_windows(folder: Path, fails: str) -> tuple[str, int]:
    opened = window(folder, fails)
    return opened.communicate(timeout=60)[0], opened.returncode


def version_in(folder: Path) -> str:
    return (folder / ".venv/version").read_text() if (folder / ".venv/version").exists() else ""


on_windows = pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")


@on_windows
@pytest.mark.parametrize(("before", "fails", "after", "ready"), [
    ({}, "", "3.14.11", True),
    ({".venv": "3.14.11 ready"}, "download", "3.14.11", True),  # nothing to download
    ({".venv": "3.11.9"}, "", "3.14.11", True),
    ({".venv": "3.15.3"}, "", "3.14.11", True),  # a newer one was not tested
    ({".venv": "3.14.10 ready"}, "", "3.14.11", True),
    ({".venv": "3.11.9"}, "download", "3.11.9", True),
    ({".venv": "3.11.9"}, "python", "3.11.9", True),
    ({".venv": "3.11.9"}, "venv", "3.11.9", True),
    ({".venv": "3.11.9"}, "packages", "3.11.9", True),
    ({".venv": "3.11.9"}, "all packages", "3.11.9", False),
    ({".venv": "3.11.9"}, "start", "3.11.9", False),  # nothing named python.exe is in these, as when it was blocked or removed
    ({".venv": "3.10.12"}, "download", "3.10.12", False),
    ({}, "download", "", False),
    ({}, "packages", "3.14.11", False),
    ({".venv": "3.14.11", ".venv-before": "3.11.9"}, "", "3.14.11", True),  # the window was closed before the packages were there
    ({".venv": "3.14.11", ".venv-before": "3.11.9"}, "download", "3.11.9", True),
    ({".venv": "3.14.11", ".venv-before": "3.11.9"}, "packages", "3.11.9", True),
    ({".venv-before": "3.11.9"}, "download", "3.11.9", True),
    ({".venv-before": "3.11.9"}, "packages", "3.11.9", True),
    ({".venv": "3.14.11 ready", ".venv-before": "3.11.9 half"}, "download", "3.14.11", True),  # closed while the old one was deleted
])
def test_what_is_used_on_windows_afterwards(tmp_path: Path, before: dict[str, str], fails: str, after: str, ready: bool) -> None:
    """The environment from before was deleted first. Without a network XingYu could then no longer start."""
    folder = tmp_path / "my [new] files"
    folder.mkdir()
    environment(folder, ".venv-old", "3.11.9")  # somebody's own
    for name, version in before.items():
        environment(folder, name, version)
    said, code = start_on_windows(folder, fails)
    assert ("READY" in said, code) == (ready, 0 if ready else 1), said
    assert version_in(folder) == after, said
    assert not (folder / ".venv-before").exists() or not ready, said
    assert (folder / ".venv-old/version").exists() and not (folder / ".venv-lock").exists()
    assert ("NEW" in said) == (ready and after == "3.14.11" and before.get(".venv") != "3.14.11 ready"), "Windows asks about a new one"
    if "uv " in said:
        assert f"uv python install --quiet --no-bin --no-registry 3.14.11 in {folder}\\.python" in said, "nothing outside of the folder"
        assert (folder / ".python/cpython-3.14.11-windows").exists() == (fails != "venv"), "uv does not repair a damaged one"
    if "uv venv" in said:
        assert f"{VENV} in {folder}\\.python" in said


@on_windows
def test_a_file_in_use_does_not_bring_the_old_one_back(tmp_path: Path) -> None:
    """Only its pyvenv.cfg stayed. That was the sign of an update that is not complete, so the next start put it in the place of
    the new one."""
    environment(tmp_path, ".venv", "3.11.9")
    said, code = start_on_windows(tmp_path, "delete")
    assert code == 0 and [p.name for p in (tmp_path / ".venv-before").iterdir()] == ["pyvenv.cfg"], said
    said, code = start_on_windows(tmp_path, "download")
    assert (version_in(tmp_path), code) == ("3.14.11", 0) and not (tmp_path / ".venv-before").exists(), said


@on_windows
def test_after_the_folder_was_moved_windows_asks_again(tmp_path: Path) -> None:
    """Its .venv looks for Python in the place from before, so it does not run and is made again."""
    environment(tmp_path, ".venv", "3.14.11 ready")
    (tmp_path / ".venv/version").write_text("")
    said, code = start_on_windows(tmp_path, "")
    assert (version_in(tmp_path), code) == ("3.14.11", 0) and "NEW" in said, said


@on_windows
def test_a_second_window_does_not_take_the_files_away(tmp_path: Path) -> None:
    """It put the one from before back while the first one was still filling the new one."""
    environment(tmp_path, ".venv", "3.11.9")
    first = window(tmp_path, "wait")
    for _ in range(300):
        if (tmp_path / "busy").exists() or first.poll() is not None:
            break
        time.sleep(0.1)
    said, code = start_on_windows(tmp_path, "")
    assert code == 1 and "Another window is already doing this" in said and "uv " not in said, said
    assert version_in(tmp_path) == "3.14.11" and (tmp_path / ".venv-before/version").exists()
    (tmp_path / "go").touch()
    said = first.communicate(timeout=60)[0]
    assert first.returncode == 0 and "AGAIN" in said and version_in(tmp_path) == "3.14.11", said


@on_windows
def test_a_real_environment_is_recognised_on_windows(tmp_path: Path) -> None:
    """Nothing stands in for anything here. One without pip was interrupted while it was made (C-73)."""
    folder = tmp_path / "my [new] files"
    subprocess.run([sys.executable, "-m", "venv", str(folder / ".venv")], check=True, timeout=120)
    (folder / "requirements.txt").write_text("pip")
    (folder / "try.ps1").write_text(rf"""$ErrorActionPreference = "Stop"
. "{REPO / 'scripts/windows-python.ps1'}"
Set-Location -LiteralPath $PSScriptRoot
"with [$(Get-VenvVersion $PSScriptRoot)]"
Install-Packages (Join-Path $PSScriptRoot ".venv\Scripts\python.exe")
"packages $LASTEXITCODE"
Remove-Item -Recurse -Force ".venv\Lib\site-packages\pip"
"without [$(Get-VenvVersion $PSScriptRoot)]"
""", encoding="utf-8-sig")
    ran = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(folder / "try.ps1")], capture_output=True, text=True, errors="replace", timeout=120)
    version = "%d.%d.%d" % sys.version_info[:3]
    assert ran.stdout.splitlines() == [f"with [{version}]", "packages 0", "without []"], ran.stdout + ran.stderr


def test_windows_does_not_wait_forever_for_the_download() -> None:
    """Invoke-WebRequest has no limit of its own in Windows PowerShell, and only an error brings the one from before back."""
    assert re.search(r"Invoke-WebRequest .*-TimeoutSec \d+ .*\$UvUrl", text("scripts/windows-python.ps1"))


def same_lines(script: str) -> str:
    return re.search(r"^# These lines are the same in .*?^# The end of these lines$", text(script), re.M | re.S)[0]


def test_both_linux_installers_do_it_in_the_same_way() -> None:
    assert same_lines("gateway/deploy/install-lxc.sh") == same_lines("voice-cpu/install.sh")


def program(path: Path, does: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{does}\n")
    path.chmod(0o755)


def python_that_says(version: str, fails: str = "") -> str:
    """`fails`: "packages", "pip" when there is none, or a signal that comes while the packages are installed, and then once more."""
    return f"""case "$*" in
*python_version*) echo {version} ;;
"-m pip "*) [ "{fails}" != pip ] || exit 1
  if [ "$3" = install ]; then echo "packages for {version}: $*"; case "{fails}" in packages) exit 1 ;; HUP|INT|TERM) touch ../again; kill -{fails} 0; sleep 5 ;; esac; fi ;;
esac"""


def install_on_linux(tmp_path: Path, before: dict[str, str], fails: str, *, stop: str = "") -> tuple[str, int, str, list[str]]:
    """Runs what both installers have in common. What it said, how it ended, which version is there, and what the service was told."""
    here = tmp_path / "my [new] files"
    here.mkdir(exist_ok=True)
    for name, version in before.items():
        environment(here, name, version)
        program(here / name / "bin/python", python_that_says(version.split()[0], "pip" if version.endswith("no pip") else ""))
    program(tmp_path / "new-python", python_that_says("3.14.11", fails))
    program(tmp_path / "uv", f"""echo "uv $* in $UV_PYTHON_INSTALL_DIR"
case "$*" in
"python install"*) [ "{fails}" != download ] && mkdir -p .python/cpython-3.14.11-linux ;;
venv*) if [ "{fails}" = "HUP early" ]; then touch ../again; kill -HUP 0; sleep 5; fi
  [ "{fails}" != venv ] && mkdir -p .venv/bin && cp "{tmp_path}/new-python" .venv/bin/python ;;
esac""")
    program(tmp_path / "bin/python3", f"""mkdir -p .uv/bin && cp "{tmp_path}/uv" .uv/bin/uv && printf '#!/bin/bash\\n[ "$4" = uv==0.14.0 ] && [ "{fails}" != uv ]\\n' > .uv/bin/pip && chmod +x .uv/bin/pip""")
    program(tmp_path / "bin/systemctl", f"""[ "$1" != is-active ] || exit 0
echo "$1 with $(.venv/bin/python python_version)" >> "{tmp_path}/service"; [ "$1" != "{stop}" ]""")
    program(tmp_path / "bin/id", "echo 0")
    program(tmp_path / "bin/rm", f"""if [ -e ../again ]; then /bin/rm ../again; kill -{fails.split()[0] if fails else 'HUP'} 0; sleep 0.2; fi
exec /bin/rm "$@\"""")
    (here / "try.sh").write_text(f"""set -euo pipefail
SERVICE_NAME=watchbot PYTHON=3.14.11 OLDEST=3.11
{same_lines("gateway/deploy/install-lxc.sh")}
echo READY""")
    ran = subprocess.run(["bash", "try.sh"], cwd=here, env={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}, capture_output=True, text=True, timeout=60, start_new_session=True)
    now, told = here / ".venv/bin/python", tmp_path / "service"
    version = subprocess.run([now, "python_version"], capture_output=True, text=True).stdout.strip() if now.exists() else ""
    return ran.stdout + ran.stderr, ran.returncode, version, told.read_text().splitlines() if told.exists() else []


on_linux = pytest.mark.skipif(sys.platform == "win32", reason="the scripts are for Linux")


@on_linux
@pytest.mark.parametrize(("before", "fails", "after", "ready", "stopped"), [
    ({}, "", "3.14.11", True, True),
    ({".venv": "3.14.11 ready"}, "download", "3.14.11", True, False),
    ({".venv": "3.14.11 no pip"}, "", "3.14.11", True, True),  # interrupted while it was made
    ({".venv": "3.11.9"}, "", "3.14.11", True, True),
    ({".venv": "3.15.3"}, "", "3.14.11", True, True),
    ({".venv": "3.14.10 ready"}, "", "3.14.11", True, True),
    ({".venv": "3.11.9"}, "uv", "3.11.9", True, False),
    ({".venv": "3.11.9"}, "download", "3.11.9", True, False),
    ({".venv": "3.11.9"}, "venv", "3.11.9", True, True),
    ({".venv": "3.11.9"}, "packages", "3.11.9", True, True),
    ({".venv": "3.10.12"}, "download", "3.10.12", False, False),
    ({".venv": "3.9.2"}, "packages", "3.9.2", False, True),
    ({}, "download", "", False, False),
    ({}, "packages", "3.14.11", False, True),
    ({".venv": "3.14.11", ".venv-before": "3.11.9"}, "", "3.14.11", True, True),
    ({".venv": "3.14.11", ".venv-before": "3.11.9"}, "download", "3.11.9", True, False),
    ({".venv": "3.14.11", ".venv-before": "3.11.9"}, "packages", "3.11.9", True, True),
    ({".venv-before": "3.11.9"}, "packages", "3.11.9", True, True),
    ({".venv": "3.14.11 ready", ".venv-before": "3.11.9 half"}, "download", "3.14.11", True, False),
])
def test_what_is_used_on_linux_afterwards(tmp_path: Path, before: dict[str, str], fails: str, after: str, ready: bool, stopped: bool) -> None:
    """Nothing is replaced and the service is not stopped before the download is there. Whatever happens, it runs again in the end."""
    here = tmp_path / "my [new] files"
    here.mkdir()
    environment(here, ".venv-old", "3.11.9")  # somebody's own
    said, code, version, service = install_on_linux(tmp_path, before, fails)
    assert ("READY" in said, code, version) == (ready, 0 if ready else 1, after), said
    assert not (here / ".venv-before").exists() or not ready, said
    assert (here / ".venv-old/version").exists()
    assert [line.split()[0] for line in service] == (["stop", "start"] if stopped else []) and service[1:] == [f"start with {after}"] * stopped, said
    assert (here / ".venv/xingyu-ready").exists() == (ready and after == "3.14.11"), said
    if ready:
        assert f"packages for {after}: -m pip install --quiet --disable-pip-version-check -r requirements.txt" in said
    if "uv python" in said:
        assert f"uv python install --quiet --no-bin 3.14.11 in {here}/.python" in said, "nothing outside of the folder"
        assert (here / ".python/cpython-3.14.11-linux").exists() == (fails not in ("venv", "download")), "uv does not repair a damaged one"
    if "uv venv" in said:
        assert f"{VENV} in {here}/.python" in said


@on_linux
@pytest.mark.parametrize("when", ["HUP", "INT", "TERM", "HUP early"])
def test_the_service_runs_with_the_one_from_before_after_a_lost_connection(tmp_path: Path, when: str) -> None:
    """It was started with the new one, which had no packages yet, and failed again every three seconds. Or not at all: the
    signal comes twice, from the shell and from the terminal, and the second one came while the one from before was put back."""
    said, code, version, service = install_on_linux(tmp_path, {".venv": "3.11.9"}, when)
    assert not (tmp_path / "again").exists(), "the second signal did not come"
    assert code and "READY" not in said and version == "3.11.9", said
    assert service == ["stop with 3.11.9", "start with 3.11.9"], said
    said, code, version, _ = install_on_linux(tmp_path, {}, "")
    assert (code, version) == (0, "3.14.11") and not (tmp_path / "my [new] files/.venv-before").exists(), said


@on_linux
def test_nothing_is_replaced_under_a_service_that_cannot_be_stopped(tmp_path: Path) -> None:
    said, code, version, _ = install_on_linux(tmp_path, {".venv": "3.11.9"}, "", stop="stop")
    assert (code, version) == (0, "3.11.9") and "uv venv" not in said, said


@on_linux
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root may change everything")
def test_what_belongs_to_root_is_not_replaced_without_sudo(tmp_path: Path) -> None:
    """Its folder can be renamed, but not deleted: everything was downloaded, and then it ended with an error."""
    here = tmp_path / "my [new] files"
    here.mkdir()
    environment(here, ".venv", "3.11.9")
    program(here / ".venv/bin/python", python_that_says("3.11.9"))
    (here / ".venv").chmod(0o555)
    said, code, version, service = install_on_linux(tmp_path, {}, "")
    assert (code, version, service) == (0, "3.11.9", []) and "belongs to another user" in said and "uv " not in said, said

"""C-83: speech on the processor of a Windows computer, without Docker. The Gateway starts and stops it."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app import host

REPO = Path(__file__).resolve().parents[2]
POWERSHELL = pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")


@pytest.mark.parametrize(("platform", "inside", "installer"), [("win32", "", "windows"), ("linux", "", "linux"), ("linux", "1", "docker"), ("darwin", "", "")])
def test_the_console_is_told_which_installer_fits(monkeypatch: pytest.MonkeyPatch, platform: str, inside: str, installer: str) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("WATCHBOT_IN_CONTAINER", inside)
    assert host.speech_installer() == installer


def powershell(script: Path, *args: str, **more) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
                          capture_output=True, text=True, errors="replace", timeout=60, **more)


@POWERSHELL
def test_the_scripts_can_be_read_by_the_powershell_of_windows(tmp_path: Path) -> None:
    """The one that comes with Windows is older and does not know every form."""
    (tmp_path / "check.ps1").write_text("""foreach ($file in $args) {
    $errors = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$null, [ref]$errors)
    foreach ($e in $errors) { "$file $($e.Extent.StartLineNumber): $($e.Message)" }
}""")
    files = [str(p) for folder in ("gateway", "voice-cpu", "scripts") for p in (REPO / folder).glob("*.ps1")]
    assert len(files) >= 4
    assert powershell(tmp_path / "check.ps1", *files).stdout == ""


@POWERSHELL
@pytest.mark.parametrize(("terminal", "arguments"), [("", "--no-use-colors"), ("one", "")])
def test_one_more_argument_for_the_server_stays_one(tmp_path: Path, terminal: str, arguments: str) -> None:
    """It arrived as "- - n o - u s e ...": a list of one is a text in PowerShell, and a text was handed over letter by letter."""
    script = (REPO / "gateway/run.ps1").read_text(encoding="utf-8-sig")
    (tmp_path / "check.ps1").write_text(re.search(r"^ *\$Plain = .*$", script, re.M)[0] + f"\n& '{sys.executable}' -c 'import sys; print(sys.argv[1:])' @Plain")
    env = {k: v for k, v in os.environ.items() if k not in ("WT_SESSION", "TERM_PROGRAM")} | ({"WT_SESSION": terminal} if terminal else {})
    assert powershell(tmp_path / "check.ps1", env=env).stdout.strip() == repr([arguments] if arguments else [])


@POWERSHELL
def test_whatever_happens_next_the_speech_service_is_stopped(tmp_path: Path) -> None:
    """It was only stopped once the server ran. An error between the two left it behind."""
    (tmp_path / "check.ps1").write_text("""$tree = [System.Management.Automation.Language.Parser]::ParseFile($args[0], [ref]$null, [ref]$null)
$starts = $tree.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and "$($args[0])" -like "Start-Process -FilePath `$VoicePython*" }, $true)
for ($at = $starts.Parent; $at; $at = $at.Parent) { if ($at.Finally -and "$($at.Finally)" -like "*Stop-Process -Id `$Voice.Id*") { "stopped" } }""")
    assert powershell(tmp_path / "check.ps1", str(REPO / "gateway/run.ps1")).stdout.split() == ["stopped"]


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """Only the scripts, in a folder with a name that needs care."""
    repo = tmp_path / "my [new] 星語"
    for name in ("scripts/windows-python.ps1", "voice-cpu/install.ps1", "voice-cpu/uninstall.ps1", "voice-cpu/app/__init__.py", "voice-cpu/app/catalog.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / name, repo / name)
    return repo


@POWERSHELL
@pytest.mark.parametrize(("answers", "says"), [("0\n", "Canceled. Nothing was downloaded."), ("2\nn\n", "Canceled. Nothing was downloaded."), ("7\n", "Not an option: 7")])
def test_nothing_is_downloaded_without_a_yes(copy: Path, answers: str, says: str) -> None:
    ran = powershell(copy / "voice-cpu/install.ps1", input=answers)
    assert says in ran.stdout, ran.stdout + ran.stderr
    assert ran.returncode == (1 if "Not an option" in says else 0)
    assert {p.name for p in (copy / "voice-cpu").iterdir()} == {"app", "install.ps1", "uninstall.ps1"}


@POWERSHELL
def test_installing_again_keeps_what_was_chosen_before(copy: Path) -> None:
    (copy / "voice-cpu/.env").write_text("VOICE_CPU_PORT=18800\nVOICE_CPU_KOKORO_VARIANT=fp32\n")
    env = {k: v for k, v in os.environ.items() if k != "VOICE_CPU_KOKORO_VARIANT"}
    assert "Kokoro precision: fp32" in powershell(copy / "voice-cpu/install.ps1", input="0\n", env=env).stdout
    assert "Kokoro precision: fp16" in powershell(copy / "voice-cpu/install.ps1", "-Variant", "fp16", input="0\n", env=env).stdout
    install = (REPO / "voice-cpu/install.ps1").read_text(encoding="utf-8")
    assert "if (-not $Port) { $Port = $Used }" in install and "--models-dir $Models" in install


@POWERSHELL
@pytest.mark.parametrize(("line", "value"), [
    ("PORT=18770", "18770"), (' PORT = "18770"', "18770"), ("PORT='a # b' # note", "a # b"), ("PORT=18770 # note", "18770"),
    ("PORT=D:\\模型\\my models", "D:\\模型\\my models"), ("PORT=1\nPORT=2", "2"), ("PORT=", "usual"), ("PORT= # note", "usual"), ("OTHER_PORT=1", "usual"),
])
def test_settings_are_read_as_the_service_reads_them(copy: Path, line: str, value: str) -> None:
    """Models in a folder with a Chinese name, or with a note behind it, stayed on the disk after "Removed."."""
    (copy / ".env").write_text(line + "\n", encoding="utf-8")
    script = copy / "check.ps1"
    script.write_text(""". (Join-Path $PSScriptRoot "scripts\\windows-python.ps1")
[IO.File]::WriteAllText((Join-Path $PSScriptRoot "said.txt"), (Get-EnvSetting (Join-Path $PSScriptRoot ".env") "PORT" "usual"))""")
    ran = powershell(script)
    assert (copy / "said.txt").read_text(encoding="utf-8") == value, ran.stdout + ran.stderr


@POWERSHELL
def test_removing_asks_first_and_never_touches_other_files(copy: Path) -> None:
    voice = copy / "voice-cpu"
    (voice / ".env").write_text("VOICE_CPU_PORT=1\n")
    (voice / "mine.txt").write_text("mine")
    for name in (".venv-before", ".python"):  # as after an update that was interrupted
        (voice / name / "lib").mkdir(parents=True)
    assert "Canceled. Nothing was removed." in powershell(voice / "uninstall.ps1", input="\n").stdout
    assert (voice / ".env").exists()
    ran = powershell(voice / "uninstall.ps1", "-Yes")
    assert ran.returncode == 0 and "Removed." in ran.stdout, ran.stdout + ran.stderr
    assert not (voice / ".env").exists() and (voice / "mine.txt").exists() and (voice / "app").exists()
    assert not (voice / ".venv-before").exists() and not (voice / ".python").exists()


@POWERSHELL
@pytest.mark.parametrize("there", [True, False])
def test_what_a_new_windows_lacks_is_named_before_the_question(copy: Path, there: bool) -> None:
    """Without the C++ files of Microsoft the speech packages do not load. Only a Windows without other programs showed it."""
    with (copy / "scripts/windows-python.ps1").open("a", encoding="utf-8") as f:
        f.write(f"\nfunction Test-CppRuntime {{ ${there} }}\n")
    ran = powershell(copy / "voice-cpu/install.ps1", input="1\nn\n")
    assert ("Microsoft Visual C++ Runtime: about 19 MB" in ran.stdout) is not there, ran.stdout + ran.stderr
    assert "Canceled. Nothing was downloaded." in ran.stdout


@POWERSHELL
def test_old_or_missing_cpp_files_are_noticed(copy: Path) -> None:
    (copy / "none").mkdir()
    (copy / "old").mkdir()
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll"):
        (copy / "old" / name).write_bytes(b"no version")
    (copy / "check.ps1").write_text(""". (Join-Path $PSScriptRoot "scripts\\windows-python.ps1")
foreach ($name in "none", "old") { "$name $(Test-CppRuntime (Join-Path $PSScriptRoot $name))" }""")
    assert powershell(copy / "check.ps1").stdout.split() == ["none", "False", "old", "False"]


@POWERSHELL
@pytest.mark.parametrize("signed", [False, True])
def test_only_an_installer_signed_by_microsoft_is_started(copy: Path, signed: bool) -> None:
    """Also not one with a good signature of somebody else, such as the Python Software Foundation."""
    other = Path(sys.base_prefix, "python.exe") if signed else copy / "voice-cpu/install.ps1"
    (copy / "check.ps1").write_text(f""". (Join-Path $PSScriptRoot "scripts\\windows-python.ps1")
function Invoke-WebRequest {{ param([switch]$UseBasicParsing, $Uri, $OutFile) "to $(Split-Path $OutFile)" | Out-Host; Copy-Item -LiteralPath '{other}' $OutFile }}
function Start-Process {{ "STARTED" | Out-Host }}
Install-CppRuntime""", encoding="utf-8-sig")
    ran = powershell(copy / "check.ps1")
    assert ran.returncode == 1 and "is not signed by Microsoft" in ran.stdout and "STARTED" not in ran.stdout, ran.stdout + ran.stderr
    assert not Path(re.search(r"^to (.*xingyu-.*)$", ran.stdout, re.M)[1].strip()).exists()


def test_what_starts_the_service_and_what_installs_it_agree() -> None:
    """`run.ps1` starts it once `.env` is there, so the installer must write that last."""
    install, run = (REPO / "voice-cpu/install.ps1").read_text(encoding="utf-8"), (REPO / "gateway/run.ps1").read_text(encoding="utf-8-sig")
    assert install.index("Install-CppRuntime") < install.index("Update-Venv ") < install.index("import onnxruntime") < install.index("app.catalog install") < install.index("WriteAllLines(")
    assert '(Test-Path -LiteralPath $VoiceEnv)' in run
    assert run.index("$Voice = Start-Process") < run.index("app.main:app --host 0.0.0.0") < run.index("Stop-Process -Id $Voice.Id")

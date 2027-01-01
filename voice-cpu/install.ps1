# Installs the XingYu speech service for the CPU (Kokoro + SenseVoice) on Windows, without Docker.
# Everything stays in this folder. gateway\run.ps1 then starts it together with XingYu.
#
#   powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1
#   ... -Components asr,zh   only these: asr (recognition), zh (Chinese), ja (Japanese and English)
#   ... -Variant fp32        Kokoro in full precision, about twice the size
#   ... -Port 18800          the port it listens on, on this computer only (18766 the first time, then the same as before)
#   ... -Yes                 without questions
param(
    [string[]]$Components = @(),
    [ValidateSet("", "fp16", "fp32")][string]$Variant = $env:VOICE_CPU_KOKORO_VARIANT,
    [ValidateRange(1, 65535)][int]$Port,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$VoiceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoDir = Split-Path -Parent $VoiceDir
Set-Location -LiteralPath $VoiceDir
. (Join-Path $RepoDir "scripts\windows-python.ps1")
$EnvFile = Join-Path $VoiceDir ".env"
if (-not $Variant) { $Variant = Get-EnvSetting $EnvFile "VOICE_CPU_KOKORO_VARIANT" "fp16" }

Write-Host "====================================================="
Write-Host "  XingYu speech service for the CPU (voice-cpu)"
Write-Host "====================================================="
Write-Host ""
Write-Host "Components (Kokoro precision: $Variant):"
Write-Host "  [asr] SenseVoice int8      Recognition (zh, ja, en, ko, yue)        163 MB  FunASR Model License (not open source)"
if ($Variant -eq "fp32") {
    Write-Host "  [zh]  Kokoro v1.1-zh       Chinese speech (100 voices)              379 MB  Apache-2.0"
    Write-Host "  [ja]  Kokoro v1.0          Japanese speech (5 voices) and English   354 MB  Apache-2.0"
} else {
    Write-Host "  [zh]  Kokoro v1.1-zh fp16  Chinese speech (100 voices)              217 MB  Apache-2.0"
    Write-Host "  [ja]  Kokoro v1.0 fp16     Japanese speech (5 voices) and English   192 MB  Apache-2.0"
}
Write-Host ""

$Wanted = ($Components -join ",").Trim()
if (-not $Wanted) {
    if ($Yes) {
        $Wanted = "asr,zh,ja"
    } else {
        Write-Host "What do you want to install?"
        Write-Host "  1) Everything (recognition, Chinese and Japanese)"
        Write-Host "  2) Recognition and Chinese"
        Write-Host "  3) Recognition, Japanese and English"
        Write-Host "  4) Speech only, without recognition"
        Write-Host "  0) Cancel"
        $Choice = (Read-Host "Enter a number [1]").Trim()
        switch ($Choice) {
            { $_ -in "", "1" } { $Wanted = "asr,zh,ja" }
            "2" { $Wanted = "asr,zh" }
            "3" { $Wanted = "asr,ja" }
            "4" { $Wanted = "zh,ja" }
            "0" { Write-Host "Canceled. Nothing was downloaded."; exit 0 }
            default { Write-Host "Not an option: $Choice" -ForegroundColor Red; exit 1 }
        }
    }
}

# Its files cannot be replaced while it runs
$Used = [int](Get-EnvSetting $EnvFile "VOICE_CPU_PORT" "18766")
if (-not $Port) { $Port = $Used }
if ((Test-Path ".venv") -and ((Test-Speech $Used) -or (Test-Speech $Port))) {
    Write-Host "[voice-cpu] The speech service is running. Close XingYu first, then run this again." -ForegroundColor Red
    exit 1
}

# misaki, which turns text into sounds, supports Python 3.10 to 3.12. The one of the Gateway usually fits.
$Python = $null
foreach ($candidate in (Join-Path $RepoDir "gateway\.venv\Scripts\python.exe"), "python") {
    $version = Get-PythonVersion $candidate
    if ($version -ge [version]"3.10" -and $version -lt [version]"3.13") { $Python = $candidate; break }
}

if ($Python) {
    & $Python -m app.catalog plan --components $Wanted --variant $Variant
    Stop-WhenFailed "Reading the list of the models"
} else {
    Write-Host "Components to install: $Wanted. Where they come from is in voice-cpu\README.md."
    Write-Host "  Python 3.11: about 45 MB, into this folder only"
}
Write-Host "  Python packages: about 160 MB to download, 660 MB once installed"
$HasCpp = Test-CppRuntime
if (-not $HasCpp) { Write-Host "  Microsoft Visual C++ Runtime: about 19 MB, for the whole computer. Windows asks for permission" }

if (-not $Yes) {
    Write-Host ""
    if ((Read-Host "Install to ${VoiceDir}? [y/N]").Trim() -notin "y", "yes") {
        Write-Host "Canceled. Nothing was downloaded."
        exit 0
    }
}

if (-not $HasCpp) {
    Write-Host "[voice-cpu] Installing the Microsoft Visual C++ Runtime. Windows asks for permission..." -ForegroundColor Cyan
    Install-CppRuntime
}

$VenvPython = Join-Path $VoiceDir ".venv\Scripts\python.exe"
$Now = if (Test-Path -LiteralPath $VenvPython) { Get-PythonVersion $VenvPython } else { $null }
if (-not $Now -or -not (Test-Pip $VenvPython)) {
    Write-Host "[voice-cpu] Creating the Python virtual environment (.venv)..." -ForegroundColor Cyan
    if (Test-Path ".venv") { Remove-Item -Recurse -Force ".venv" }
    if ($Python) {
        & $Python -m venv .venv
        Stop-WhenFailed "Creating the virtual environment"
    } else {
        New-VenvWithPython $VoiceDir
    }
}

Write-Host "[voice-cpu] Installing the Python packages (CPU only, without PyTorch)..." -ForegroundColor Cyan
& $VenvPython -m pip install -q --disable-pip-version-check -r requirements.txt
Stop-WhenFailed "Installing the Python packages"
& $VenvPython -c "import onnxruntime, sherpa_onnx, mojimoji"  # before the long download of the models
Stop-WhenFailed "Loading the Python packages"

$Models = Get-EnvSetting $EnvFile "VOICE_CPU_MODELS_DIR" (Join-Path $VoiceDir "models")
Write-Host "[voice-cpu] Downloading the models and checking their SHA-256. This can take a few minutes..." -ForegroundColor Cyan
& $VenvPython -m app.catalog install --models-dir $Models --components $Wanted --variant $Variant --yes | Out-Null
Stop-WhenFailed "Downloading the models"

# Installing again with other options changes these lines and keeps everything else in the file.
# It comes last: gateway\run.ps1 starts the service once this file is here.
$Lines = @(if (Test-Path -LiteralPath $EnvFile) { [IO.File]::ReadAllLines($EnvFile) })
foreach ($setting in @("VOICE_CPU_PORT", "$Port"), @("VOICE_CPU_KOKORO_VARIANT", $Variant)) {
    $Lines = @($Lines | Where-Object { $_ -notmatch "^\s*$($setting[0])\s*=" }) + "$($setting[0])=$($setting[1])"
}
[IO.File]::WriteAllLines($EnvFile, [string[]]$Lines)  # UTF-8 without a mark at the beginning

Write-Host ""
Write-Host "=====================================================" -ForegroundColor Green
Write-Host "  voice-cpu is installed" -ForegroundColor Green
Write-Host "  1. Close XingYu if it is running, and start it again. The speech service starts with it."
if ($Port -eq 18766) {
    Write-Host "  2. In the console, go to Settings > Speech and choose `"The Gateway's host (CPU)`"."
} else {
    Write-Host "  2. In the console, choose `"OpenAI-compatible speech service`" in Settings > Speech and enter this as both server URLs: http://127.0.0.1:$Port/v1"
}
Write-Host "  To remove it: powershell -ExecutionPolicy Bypass -File .\voice-cpu\uninstall.ps1"
Write-Host "=====================================================" -ForegroundColor Green

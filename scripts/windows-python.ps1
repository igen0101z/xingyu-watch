# Python for the scripts that run on Windows. gateway\run.ps1 and voice-cpu\install.ps1 load this file.
# In a folder such as "my [new] files", whole paths need -LiteralPath, and names such as ".venv" are only found without it.

# The version of a Python, or $null when it does not run: "python" can be missing, or only point to the Microsoft Store
function Get-PythonVersion([string]$Python) {
    $ErrorActionPreference = "Continue"
    try { $found = & $Python -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null } catch { return $null }
    if ($LASTEXITCODE -eq 0 -and $found -match "^\d+\.\d+\.\d+$") { return [version]$found }
    return $null
}

function Stop-WhenFailed([string]$What) {
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[XingYu] $What failed. See the messages above." -ForegroundColor Red
        exit 1
    }
}

# Without pip the virtual environment was interrupted while it was made
function Test-Pip([string]$Python) {
    $ErrorActionPreference = "Continue"  # or a warning of a pip that works would end up in the catch
    try { & $Python -m pip --version 2>&1 | Out-Null } catch { return $false }
    return $LASTEXITCODE -eq 0
}

# uv downloads Python and needs none itself. Always this version, and only if it is the file that was checked.
$UvUrl = "https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip"
$UvHash = "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"
function Get-Uv([string]$Folder) {
    if (Test-Path ".uv") { Remove-Item -Recurse -Force ".uv" }
    New-Item -ItemType Directory -Force ".uv" | Out-Null
    $ProgressPreference = "SilentlyContinue"  # the progress bar makes the download many times slower
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    # Without a limit it waits forever for a server that takes the call and says nothing. A slow download is not cut off.
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 30 -Uri $UvUrl -OutFile ".uv\uv.zip"
    if ((Get-FileHash ".uv\uv.zip" -Algorithm SHA256).Hash -ne $UvHash) { throw "The downloaded file is not the expected one." }
    # Not Expand-Archive: Windows cannot load it when it has no texts for it in the language of the user.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $Folder ".uv\uv.zip"), (Join-Path $Folder ".uv"))
}

function Invoke-Uv { & ".uv\uv.exe" @args }
function Install-Packages([string]$Python) {
    try { & $Python -m pip install -q --disable-pip-version-check -r requirements.txt } catch {
        # An antivirus program can have blocked or removed it
        Write-Host "[XingYu] $($_.Exception.Message)" -ForegroundColor Red
        $global:LASTEXITCODE = 1
    }
}

# The version of .venv, or "" when there is none that works. One that was interrupted while it was made has no pip.
function Get-VenvVersion([string]$Folder) {
    $python = Join-Path $Folder ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $python) -or -not (Test-Pip $python)) { return "" }
    return "$(Get-PythonVersion $python)"
}

# While .venv is replaced, the one from before is .venv-before. The new one is complete once xingyu-ready is in it.
function Test-Unfinished { return (Test-Path ".venv-before") -and -not (Test-Path ".venv\xingyu-ready") }
function Restore-Venv([string]$Folder) {
    if (-not (Test-Unfinished)) { return }
    if (Test-Path ".venv") { Remove-Item -Recurse -Force ".venv" }
    [IO.Directory]::Move((Join-Path $Folder ".venv-before"), (Join-Path $Folder ".venv"))
}

# The one from before is used when it is new enough. Otherwise this is the end.
function Use-VenvFromBefore([string]$Folder, [string]$Version, [string]$Oldest, [string]$Why) {
    Write-Host "[XingYu] Python $Version could not be installed: $Why" -ForegroundColor Red
    Restore-Venv $Folder
    $now = Get-VenvVersion $Folder
    if (-not $now -or [version]$now -lt [version]$Oldest) {
        Write-Host "[XingYu] Check the network, then run this again." -ForegroundColor Red
        exit 1
    }
    Write-Host "[XingYu] Python $now is used for now. The next time, it is tried again." -ForegroundColor Yellow
}

# Leaves in $Folder, the current one, a .venv with exactly this version of Python and the packages of requirements.txt.
# That Python is downloaded into the folder whatever the computer has, and the one of the computer stays as it is.
function Update-Venv([string]$Folder, [string]$Version, [string]$Oldest) {
    # Two at the same time would take the files away from each other. Windows removes this one, however the script ends.
    try {
        $only = [IO.FileStream]::new((Join-Path $Folder ".venv-lock"), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None, 1, [IO.FileOptions]::DeleteOnClose)
    } catch [IO.IOException] {
        Write-Host "[XingYu] Another window is already doing this. Wait until it is done." -ForegroundColor Red
        exit 1
    }
    try { Update-VenvAlone $Folder $Version $Oldest } finally { $only.Dispose() }
}

function Update-VenvAlone([string]$Folder, [string]$Version, [string]$Oldest) {
    $python = Join-Path $Folder ".venv\Scripts\python.exe"
    $isTested = $true
    Restore-Venv $Folder  # the last time was interrupted
    if ((Get-VenvVersion $Folder) -ne $Version) {
        Write-Host "[XingYu] Downloading Python $Version into this folder (about 40 MB)..." -ForegroundColor Cyan
        try {
            Get-Uv $Folder
            $env:UV_PYTHON_INSTALL_DIR = Join-Path $Folder ".python"
            Invoke-Uv python install --quiet --no-bin --no-registry $Version
            if ($LASTEXITCODE -ne 0) { throw "The download failed. See the messages above." }
            # Nothing has changed until here
            if (Test-Path ".venv-before") { Remove-Item -Recurse -Force ".venv-before" }
            if (Test-Path ".venv") { [IO.Directory]::Move((Join-Path $Folder ".venv"), (Join-Path $Folder ".venv-before")) }
            Invoke-Uv venv --quiet --seed --managed-python --python $Version .venv
            if ($LASTEXITCODE -ne 0) {
                Remove-Item -Recurse -Force ".python\cpython-$Version-*" -ErrorAction SilentlyContinue  # uv does not repair a damaged one
                throw "The virtual environment could not be created. See the messages above."
            }
        } catch {
            Use-VenvFromBefore $Folder $Version $Oldest $_.Exception.Message
            $isTested = $false
        } finally {
            Remove-Item Env:UV_PYTHON_INSTALL_DIR -ErrorAction SilentlyContinue
            if (Test-Path ".uv") { Remove-Item -Recurse -Force ".uv" -ErrorAction SilentlyContinue }
        }
    }
    Write-Host "[XingYu] Checking the Python packages..." -ForegroundColor Cyan
    Install-Packages $python
    if ($LASTEXITCODE -ne 0 -and (Test-Unfinished)) {
        Use-VenvFromBefore $Folder $Version $Oldest "its packages could not be installed. See the messages above."
        $isTested = $false
        Install-Packages $python
    }
    Stop-WhenFailed "Installing the Python packages"
    if ($isTested) { [IO.File]::WriteAllText((Join-Path $Folder ".venv\xingyu-ready"), $Version) }
    if (Test-Path ".venv-before") { Remove-Item -Recurse -Force ".venv-before" -ErrorAction SilentlyContinue }
}

# The C++ files of Microsoft, which the speech packages need. Most computers have them from another program, a new Windows
# does not. Programs made with the tools of today stop at once when these are older than 14.40.
function Test-CppRuntime([string]$Folder = [Environment]::SystemDirectory) {
    foreach ($name in "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll") {
        if (-not (Test-Path -LiteralPath (Join-Path $Folder $name))) { return $false }
    }
    $has = [Diagnostics.FileVersionInfo]::GetVersionInfo((Join-Path $Folder "msvcp140.dll"))
    return [version]"$($has.FileMajorPart).$($has.FileMinorPart)" -ge [version]"14.40"
}

# Installs them for the whole computer with the installer of Microsoft, so Windows asks for permission
$CppUrl = "https://aka.ms/vc14/vc_redist.x64.exe"
function Install-CppRuntime {
    $ProgressPreference = "SilentlyContinue"
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $folder = Join-Path ([IO.Path]::GetTempPath()) "xingyu-$([guid]::NewGuid())"
    $file = Join-Path $folder "vc_redist.x64.exe"
    try {
        [void][IO.Directory]::CreateDirectory($folder)
        Invoke-WebRequest -UseBasicParsing -Uri $CppUrl -OutFile $file
        $signature = Get-AuthenticodeSignature -LiteralPath $file
        if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Subject -notmatch "(^|, )O=Microsoft Corporation(,|$)") { throw "The downloaded file is not signed by Microsoft." }
        $setup = Start-Process -FilePath $file -ArgumentList "/install", "/passive", "/norestart" -Verb RunAs -Wait -PassThru
        if (-not (Test-CppRuntime)) { throw "The installer ended with code $($setup.ExitCode). Restarting the computer may help." }
    } catch {
        Write-Host "[XingYu] Installing the Microsoft Visual C++ Runtime failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "[XingYu] You can install it yourself from $CppUrl and then run this again." -ForegroundColor Red
        exit 1
    } finally {
        if (Test-Path -LiteralPath $folder) { Remove-Item -LiteralPath $folder -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

# A setting in a file like .env, read as the programs do, or $Default when it is missing or empty. $File is a whole path.
function Get-EnvSetting([string]$File, [string]$Name, [string]$Default = "") {
    $value = ""
    if (Test-Path -LiteralPath $File) {
        $line = [IO.File]::ReadAllLines($File) | Where-Object { $_ -match "^\s*$Name\s*=" } | Select-Object -Last 1
        if ($line) { $value = ($line -split "=", 2)[1].Trim() }
        if ($value -match "^(['`"])(.*?)\1") { $value = $Matches[2] } else { $value = ($value -replace "(^|\s)#.*$", "").Trim() }
    }
    if ($value) { return $value }
    return $Default
}

# Whether the speech service (voice-cpu) answers on this port
function Test-Speech([int]$Port) {
    $ProgressPreference = "SilentlyContinue"
    try { return (Invoke-RestMethod -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:$Port/health").service -eq "watchbot-voice-cpu" } catch { return $false }
}

param(
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
$GatewayDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $GatewayDir

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[XingYu] Created .env from .env.example. Set up the models and speech in the web console." -ForegroundColor Yellow
}

if ($Port -le 0) {
    $envPortLine = Get-Content ".env" -ErrorAction SilentlyContinue | Where-Object { $_ -match "^\s*WATCHBOT_PORT\s*=\s*(\d+)" } | Select-Object -First 1
    if ($envPortLine -and $envPortLine -match "(\d+)") {
        $Port = [int]$Matches[1]
    } else {
        $Port = 18765
    }
}

$VenvPython = Join-Path $GatewayDir ".venv\Scripts\python.exe"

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
function Get-Uv {
    New-Item -ItemType Directory -Force ".uv" | Out-Null
    $ProgressPreference = "SilentlyContinue"  # the progress bar makes the download many times slower
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $UvUrl -OutFile ".uv\uv.zip"
        if ((Get-FileHash ".uv\uv.zip" -Algorithm SHA256).Hash -ne $UvHash) { throw "The downloaded file is not the expected one." }
        # Not Expand-Archive: Windows cannot load it when it has no texts for it in the language of the user.
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $GatewayDir ".uv\uv.zip"), (Join-Path $GatewayDir ".uv"))
    } catch {
        Write-Host "[XingYu] Downloading Python failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "[XingYu] Check the network, or install Python 3.11 or later from https://www.python.org/downloads/ and select 'Add python.exe to PATH'." -ForegroundColor Red
        exit 1
    }
}

# The Gateway needs Python 3.11. Without one, or with an older one, a Python of its own is downloaded into this folder;
# the one of the computer stays as it is.
$Needed = [version]"3.11"
$Now = if (Test-Path $VenvPython) { Get-PythonVersion $VenvPython } else { $null }
if (-not $Now -or $Now -lt $Needed -or -not (Test-Pip $VenvPython)) {
    $Installed = Get-PythonVersion "python"
    Write-Host "[XingYu] Creating the Python virtual environment (.venv)..." -ForegroundColor Cyan
    if (Test-Path ".venv") { Remove-Item -Recurse -Force ".venv" }
    if ($Installed -ge $Needed) {
        python -m venv .venv
        Stop-WhenFailed "Creating the virtual environment"
    } else {
        $Has = if ($Installed) { "has $Installed" } else { "has none" }
        Write-Host "[XingYu] XingYu needs Python 3.11 or later, and this computer $Has. Downloading Python 3.11 into this folder (about 45 MB)..." -ForegroundColor Yellow
        if (Test-Path ".uv") { Remove-Item -Recurse -Force ".uv" }
        Get-Uv
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $GatewayDir ".python"
        & ".uv\uv.exe" venv --quiet --seed --managed-python --python 3.11 .venv
        Stop-WhenFailed "Downloading Python"
        Remove-Item Env:UV_PYTHON_INSTALL_DIR
        Remove-Item -Recurse -Force ".uv"
    }
}

Write-Host "[XingYu] Checking the Python packages..." -ForegroundColor Cyan
& $VenvPython -m pip install -q -r requirements.txt
Stop-WhenFailed "Installing the Python packages"

$PrimaryIp = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue |
    Sort-Object RouteMetric |
    Select-Object -First 1 |
    ForEach-Object {
        (Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
    }

Write-Host ""
Write-Host "=====================================================" -ForegroundColor Green
Write-Host "  Starting the XingYu Gateway (port $Port)" -ForegroundColor Green
Write-Host "  Web console        : http://127.0.0.1:$Port" -ForegroundColor Cyan
if ($PrimaryIp) {
    Write-Host "  From other devices : http://${PrimaryIp}:$Port" -ForegroundColor Cyan
    Write-Host "  Address for a watch: ws://${PrimaryIp}:$Port/ws/watch" -ForegroundColor Yellow
}
Write-Host "=====================================================" -ForegroundColor Green
Write-Host ""

$ForwardedAllowIps = $env:WATCHBOT_FORWARDED_ALLOW_IPS
if (-not $ForwardedAllowIps) {
    $envFwdLine = Get-Content ".env" -ErrorAction SilentlyContinue | Where-Object { $_ -match "^\s*WATCHBOT_FORWARDED_ALLOW_IPS\s*=\s*(.+)" } | Select-Object -First 1
    if ($envFwdLine -and $envFwdLine -match "=\s*(.+)$") {
        $ForwardedAllowIps = $Matches[1].Trim()
    } else {
        $ForwardedAllowIps = "127.0.0.1"
    }
}

& $VenvPython -m uvicorn app.main:app --host 0.0.0.0 --port $Port --proxy-headers --forwarded-allow-ips="$ForwardedAllowIps"

param(
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
$GatewayDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $GatewayDir

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[WatchBot] Created .env from .env.example. Set up the models and speech in the web console." -ForegroundColor Yellow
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

# The version of a Python, or $null when it does not run: "python" can be missing, or only open the Microsoft Store
function Get-PythonVersion([string]$Python) {
    try { $found = & $Python -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" } catch { return $null }
    if ($LASTEXITCODE -eq 0 -and $found -match "^\d+\.\d+\.\d+$") { return [version]$found }
    return $null
}

function Stop-WhenFailed([string]$What) {
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[WatchBot] $What failed. See the messages above." -ForegroundColor Red
        exit 1
    }
}

# Without pip the virtual environment was interrupted while it was made
function Test-Pip([string]$Python) {
    $ErrorActionPreference = "Continue"  # or a warning of a pip that works would end up in the catch
    try { & $Python -m pip --version 2>&1 | Out-Null } catch { return $false }
    return $LASTEXITCODE -eq 0
}

# The Gateway needs Python 3.11. A virtual environment has the version of the Python that made it, so with an older one
# a Python of its own is downloaded into this folder; the one of the computer stays as it is.
$Needed = [version]"3.11"
$Now = if (Test-Path $VenvPython) { Get-PythonVersion $VenvPython } else { $null }
if (-not $Now -or $Now -lt $Needed -or -not (Test-Pip $VenvPython)) {
    $Installed = Get-PythonVersion "python"
    if (-not $Installed) {
        Write-Host "[WatchBot] Python was not found. Install Python 3.11 or later from https://www.python.org/downloads/ and select 'Add python.exe to PATH'." -ForegroundColor Red
        exit 1
    }
    Write-Host "[WatchBot] Creating the Python virtual environment (.venv)..." -ForegroundColor Cyan
    if (Test-Path ".venv") { Remove-Item -Recurse -Force ".venv" }
    if ($Installed -ge $Needed) {
        python -m venv .venv
        Stop-WhenFailed "Creating the virtual environment"
    } else {
        Write-Host "[WatchBot] XingYu needs Python 3.11 or later, and this computer has $Installed. Downloading Python 3.11 into this folder (about 30 MB)..." -ForegroundColor Yellow
        if (Test-Path ".uv") { Remove-Item -Recurse -Force ".uv" }
        python -m venv .uv
        Stop-WhenFailed "Creating the virtual environment"
        & ".uv\Scripts\python.exe" -m pip install -q uv
        Stop-WhenFailed "Downloading Python"
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $GatewayDir ".python"
        & ".uv\Scripts\uv.exe" venv --quiet --seed --managed-python --python 3.11 .venv
        Stop-WhenFailed "Downloading Python"
        Remove-Item Env:UV_PYTHON_INSTALL_DIR
        Remove-Item -Recurse -Force ".uv"
    }
}

Write-Host "[WatchBot] Checking the Python packages..." -ForegroundColor Cyan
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
Write-Host "  Starting the WatchBot Gateway (port $Port)" -ForegroundColor Green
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

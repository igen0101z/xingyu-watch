param(
    [int]$Port = 0,
    [switch]$Open  # opens the console in the browser; start-windows.bat does this
)

$ErrorActionPreference = "Stop"
$GatewayDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoDir = Split-Path -Parent $GatewayDir
Set-Location -LiteralPath $GatewayDir
. (Join-Path $RepoDir "scripts\windows-python.ps1")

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

# Started twice: show the one that runs
try {
    $Running = (Invoke-RestMethod -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:$Port/api/health").ok
} catch { $Running = $false }
if ($Running) {
    Write-Host "[XingYu] XingYu is already running: http://localhost:$Port" -ForegroundColor Yellow
    if ($Open) { Start-Process "http://localhost:$Port" }
    exit 0
}

$VenvPython = Join-Path $GatewayDir ".venv\Scripts\python.exe"

# The Gateway needs Python 3.11. Without one, or with an older one, a Python of its own is downloaded into this folder;
# the one of the computer stays as it is.
$Needed = [version]"3.11"
$Now = if (Test-Path -LiteralPath $VenvPython) { Get-PythonVersion $VenvPython } else { $null }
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
        New-VenvWithPython $GatewayDir
    }
}

Write-Host "[XingYu] Checking the Python packages..." -ForegroundColor Cyan
& $VenvPython -m pip install -q -r requirements.txt
Stop-WhenFailed "Installing the Python packages"

# Speech on this computer, once voice-cpu\install.ps1 has installed it (.env is what it writes last). It shares this window
# and ends with it. XingYu also starts without it.
$VoiceDir = Join-Path $RepoDir "voice-cpu"
$VoicePython = Join-Path $VoiceDir ".venv\Scripts\python.exe"
$VoiceEnv = Join-Path $VoiceDir ".env"
$Voice = $null
try {
    if ((Test-Path -LiteralPath $VoicePython) -and (Test-Path -LiteralPath $VoiceEnv)) {
        try {
            $VoicePort = [int](Get-EnvSetting $VoiceEnv "VOICE_CPU_PORT" "18766")
            $VoiceHost = Get-EnvSetting $VoiceEnv "VOICE_CPU_HOST" "127.0.0.1"
            if (-not (Test-Speech $VoicePort)) {
                Write-Host "[XingYu] Starting the speech service (voice-cpu)..." -ForegroundColor Cyan
                # An update can bring other versions
                & $VoicePython -m pip install -q --disable-pip-version-check -r (Join-Path $VoiceDir "requirements.txt")
                # Start-Process takes [ ] in whole paths for wildcards, and then finds no place for the log
                Set-Location -LiteralPath $VoiceDir
                $Voice = Start-Process -FilePath $VoicePython -WorkingDirectory ([WildcardPattern]::Escape($VoiceDir)) -NoNewWindow -PassThru `
                    -RedirectStandardError "voice.log" `
                    -ArgumentList "-m uvicorn app.main:app --host $VoiceHost --port $VoicePort --env-file .env --log-level warning"
                $null = $Voice.Handle  # without it, HasExited stays empty in Windows PowerShell
                $Until = (Get-Date).AddSeconds(30)  # by the clock: asking a port where nobody listens takes Windows two seconds
                while ((Get-Date) -lt $Until -and -not $Voice.HasExited -and -not (Test-Speech $VoicePort)) { Start-Sleep -Milliseconds 500 }
                if ($Voice.HasExited) { throw "The reason is in voice-cpu\voice.log." }
                if (-not (Test-Speech $VoicePort)) { Write-Host "[XingYu] The speech service is still starting. It can be used as soon as it is ready." -ForegroundColor Yellow }
            }
        } catch {
            Write-Host "[XingYu] The speech service did not start. XingYu starts without it. $($_.Exception.Message)" -ForegroundColor Yellow
        }
        Set-Location -LiteralPath $GatewayDir
    }

    $PrimaryIp = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue |
        Sort-Object RouteMetric |
        Select-Object -First 1 |
        ForEach-Object {
            (Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
        }

    Write-Host ""
    Write-Host "=====================================================" -ForegroundColor Green
    Write-Host "  Starting the XingYu Gateway (port $Port)" -ForegroundColor Green
    Write-Host "  Web console        : http://localhost:$Port" -ForegroundColor Cyan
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

    if ($Open) {
        $null = Start-Job -ArgumentList $Port {
            param($Port)
            foreach ($i in 1..120) {
                try {
                    $null = Invoke-RestMethod -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:$Port/api/health"
                    Start-Process "http://localhost:$Port"
                    return
                } catch { Start-Sleep -Milliseconds 500 }
            }
        }
    }

    # The older console window of Windows shows the codes for colours as text
    $Plain = @(if (-not ($env:WT_SESSION -or $env:TERM_PROGRAM)) { "--no-use-colors" })
    & $VenvPython -m uvicorn app.main:app --host 0.0.0.0 --port $Port --proxy-headers --forwarded-allow-ips="$ForwardedAllowIps" @Plain
} finally {
    if ($Voice -and -not $Voice.HasExited) { Stop-Process -Id $Voice.Id -Force -ErrorAction SilentlyContinue }
}
exit $LASTEXITCODE

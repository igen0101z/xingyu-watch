param(
    [string]$WatchAddress = "",
    [string]$PairAddress = "",
    [string]$PairCode = "",
    [string]$GatewayUrl = "",
    [switch]$Release,
    [switch]$AllowIntentOverrides
)

$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$ApkPath = if ($Release) {
    Join-Path $RootDir "wear-app\app\build\outputs\apk\release\app-release.apk"
} else {
    Join-Path $RootDir "wear-app\app\build\outputs\apk\debug\app-debug.apk"
}
$Adb = Join-Path $env:LOCALAPPDATA "Android\Sdk\platform-tools\adb.exe"

if (-not (Test-Path $Adb)) {
    $cmd = Get-Command adb -ErrorAction SilentlyContinue
    if ($cmd) { $Adb = $cmd.Source } else { throw "adb.exe was not found. Install the Android SDK Platform-Tools." }
}

# An APK from before the last `git pull` would put the old app on the watch again
$NewestSource = Get-ChildItem (Join-Path $RootDir "wear-app\app\src"), (Join-Path $RootDir "wear-app\app\build.gradle*") -Recurse -File |
    Sort-Object LastWriteTime | Select-Object -Last 1
if (-not (Test-Path $ApkPath) -or $NewestSource.LastWriteTime -gt (Get-Item $ApkPath).LastWriteTime) {
    Write-Host "[WatchBot] The APK is missing or older than the source code. Running build-apk.ps1 first..." -ForegroundColor Yellow
    $buildParams = @{}
    if ($Release) { $buildParams["Release"] = $true }
    if ($AllowIntentOverrides) { $buildParams["AllowIntentOverrides"] = $true }
    & (Join-Path $RootDir "scripts\build-apk.ps1") @buildParams
}

if ($PairAddress -and $PairCode) {
    Write-Host "[WatchBot] Pairing with the watch ($PairAddress)..." -ForegroundColor Cyan
    & $Adb pair $PairAddress $PairCode
}

if ($WatchAddress) {
    Write-Host "[WatchBot] Connecting to the watch ($WatchAddress)..." -ForegroundColor Cyan
    & $Adb connect $WatchAddress
}

Write-Host "[WatchBot] Connected ADB devices:" -ForegroundColor Cyan
& $Adb devices

if (-not $GatewayUrl) {
    $Port = 18765
    $envFile = Join-Path $RootDir "gateway\.env"
    if (Test-Path $envFile) {
        $line = Get-Content $envFile | Where-Object { $_ -match "^\s*WATCHBOT_PORT\s*=\s*(\d+)" } | Select-Object -First 1
        if ($line -and $line -match "(\d+)") { $Port = [int]$Matches[1] }
    }
    $LanIp = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue |
        Sort-Object RouteMetric |
        Select-Object -First 1 |
        ForEach-Object {
            (Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
        }
    if ($LanIp) {
        $GatewayUrl = "ws://${LanIp}:${Port}/ws/watch"
    }
}

$TargetArgs = @()
if ($WatchAddress) {
    $TargetArgs = @("-s", $WatchAddress)
}

Write-Host "[WatchBot] Installing the app on the watch..." -ForegroundColor Cyan
& $Adb @TargetArgs install -r $ApkPath
if ($LASTEXITCODE -ne 0) {
    throw "ADB could not install the app. Turn on Wireless debugging on the watch and pass -PairAddress, -PairCode and -WatchAddress."
}

Write-Host "[WatchBot] Launching WatchBot..." -ForegroundColor Green
if ($AllowIntentOverrides -and $GatewayUrl) {
    Write-Host "[WatchBot] Passing Gateway URL override ($GatewayUrl)..." -ForegroundColor Yellow
    & $Adb @TargetArgs shell am start -n com.watchbot.wear/.MainActivity --es gateway_url $GatewayUrl
} else {
    & $Adb @TargetArgs shell am start -n com.watchbot.wear/.MainActivity
}

Write-Host ""
Write-Host "Done. Allow the microphone on the watch." -ForegroundColor Green

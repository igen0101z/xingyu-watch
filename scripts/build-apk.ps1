param(
    [switch]$Offline,
    [switch]$Release,
    [switch]$AllowIntentOverrides
)

$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$WearDir = Join-Path $RootDir "wear-app"

# Locate JDK (prefer Android Studio bundled JBR)
if (-not $env:JAVA_HOME -or -not (Test-Path $env:JAVA_HOME)) {
    $jbr = "C:\Program Files\Android\Android Studio\jbr"
    if (Test-Path $jbr) {
        $env:JAVA_HOME = $jbr
    }
}

# Locate Android SDK
if (-not $env:ANDROID_HOME -or -not (Test-Path $env:ANDROID_HOME)) {
    $sdk = Join-Path $env:LOCALAPPDATA "Android\Sdk"
    if (Test-Path $sdk) {
        $env:ANDROID_HOME = $sdk
        $env:ANDROID_SDK_ROOT = $sdk
    }
}

# Write local.properties if missing
$localProps = Join-Path $WearDir "local.properties"
$hasSdk = (Test-Path $localProps) -and (Select-String -Path $localProps -Pattern '^\s*sdk\.dir\s*=' -Quiet)
if ($env:ANDROID_HOME -and -not $hasSdk) {
    $escapedSdk = $env:ANDROID_HOME.Replace("\", "\\").Replace(":", "\:")
    Add-Content -Path $localProps -Value "`r`nsdk.dir=$escapedSdk" -Encoding ASCII  # the file can also hold the signing settings
}

# Locate Gradle (prefer wrapper -> cached 9.2.1 -> newest cached distribution)
$gradleBat = $null
$gradlew = Join-Path $WearDir "gradlew.bat"
if (Test-Path $gradlew) {
    $gradleBat = $gradlew
} else {
    $distsRoot = Join-Path $env:USERPROFILE ".gradle\wrapper\dists"
    $preferredDir = Join-Path $distsRoot "gradle-9.2.1-bin"
    if (Test-Path $preferredDir) {
        $cached = Get-ChildItem $preferredDir -Recurse -Filter "gradle.bat" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cached) {
            $gradleBat = $cached.FullName
        }
    }
    if (-not $gradleBat -and (Test-Path $distsRoot)) {
        $cached = Get-ChildItem $distsRoot -Recurse -Filter "gradle.bat" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1
        if ($cached) {
            $gradleBat = $cached.FullName
        }
    }
}

if (-not $gradleBat) {
    throw "Gradle was not found. Install Android Studio, or run Gradle Sync there once."
}

Write-Host "[WatchBot] JAVA_HOME    = $env:JAVA_HOME" -ForegroundColor Cyan
Write-Host "[WatchBot] ANDROID_HOME = $env:ANDROID_HOME" -ForegroundColor Cyan
Write-Host "[WatchBot] Gradle       = $gradleBat" -ForegroundColor Cyan

Push-Location $WearDir
try {
    $taskName = if ($Release) { "assembleRelease" } else { "assembleDebug" }
    $argsList = @($taskName, "--no-daemon")
    if ($Offline) { $argsList += "--offline" }
    if ($AllowIntentOverrides) { $argsList += "-PallowIntentOverrides=true" }
    & $gradleBat @argsList
    if ($LASTEXITCODE -ne 0) {
        throw "The Gradle build failed (exit code $LASTEXITCODE)"
    }
} finally {
    Pop-Location
}

$apk = if ($Release) {
    $signed = Join-Path $WearDir "app\build\outputs\apk\release\app-release.apk"
    if (Test-Path $signed) { $signed } else { Join-Path $WearDir "app\build\outputs\apk\release\app-release-unsigned.apk" }
} else {
    Join-Path $WearDir "app\build\outputs\apk\debug\app-debug.apk"
}
if (Test-Path $apk) {
    Write-Host ""
    Write-Host "[WatchBot] The APK is ready." -ForegroundColor Green
    Write-Host "  Path: $apk" -ForegroundColor Yellow
} else {
    throw "The build finished, but the APK was not found: $apk"
}

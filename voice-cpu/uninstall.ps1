# Removes the XingYu speech service for the CPU from Windows: its models, its Python packages and its settings.
# If the Gateway in this folder was using it, the Gateway goes back to "no voice" (text only).
#
#   powershell -ExecutionPolicy Bypass -File .\voice-cpu\uninstall.ps1
#   ... -KeepGatewayConfig   leaves the settings of the Gateway as they are
#   ... -Yes                 without questions
param(
    [switch]$KeepGatewayConfig,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$VoiceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoDir = Split-Path -Parent $VoiceDir
Set-Location -LiteralPath $VoiceDir
. (Join-Path $RepoDir "scripts\windows-python.ps1")

$Port = [int](Get-EnvSetting (Join-Path $VoiceDir ".env") "VOICE_CPU_PORT" "18766")
$Models = Get-EnvSetting (Join-Path $VoiceDir ".env") "VOICE_CPU_MODELS_DIR" (Join-Path $VoiceDir "models")
$VenvPython = Join-Path $VoiceDir ".venv\Scripts\python.exe"

Write-Host "This will be removed:"
Write-Host "  - The speech models: $Models"
Write-Host "  - The Python environment and the settings: .venv, .python and .env in $VoiceDir"

if (-not $Yes) {
    Write-Host ""
    if ((Read-Host "Remove voice-cpu completely? [y/N]").Trim() -notin "y", "yes") {
        Write-Host "Canceled. Nothing was removed."
        exit 0
    }
}

if ((Test-Path ".venv") -and (Test-Speech $Port)) {
    Write-Host "[voice-cpu] The speech service is running. Close XingYu first, then run this again." -ForegroundColor Red
    exit 1
}

if (Get-PythonVersion $VenvPython) {
    if (-not (Test-Path -LiteralPath $Models)) { Write-Host "[voice-cpu] The folder of the models was not found: $Models" -ForegroundColor Yellow }
    # Removes only the folders this service created, also when the models are somewhere else
    & $VenvPython -m app.catalog uninstall --models-dir $Models | Out-Null
    Stop-WhenFailed "Removing the models"
    $GatewayConfig = Join-Path $RepoDir "gateway\data\runtime_config.json"
    if (-not $KeepGatewayConfig -and (Test-Path -LiteralPath $GatewayConfig)) {
        $Result = & $VenvPython -m app.gateway_config $GatewayConfig $Port auto
        switch -Wildcard ($Result) {
            "reset" { Write-Host "[voice-cpu] The Gateway is set back to text only. If it is running, restart it to apply this." }
            "backup" { Write-Host "[voice-cpu] It was the Gateway's backup speech service and was removed there. If the Gateway is running, restart it to apply this." }
            "other" { Write-Host "[voice-cpu] The Gateway was not using this service. Its settings were not changed." }
            default { Write-Host "[voice-cpu] The Gateway's settings could not be changed ($Result). Change them in the console." }
        }
    }
} else {
    Write-Host "[voice-cpu] Its Python environment is missing. Delete the folder $Models yourself, and change the speech service in the console." -ForegroundColor Yellow
}
foreach ($name in ".venv", ".venv-before", ".python", ".uv", ".env", "voice.log") {
    if (Test-Path $name) { Remove-Item -Recurse -Force $name }
}
Write-Host "[voice-cpu] Removed."

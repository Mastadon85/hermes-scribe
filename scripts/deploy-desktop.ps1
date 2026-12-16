<#
.SYNOPSIS
    Deploys desktop/plugin.js to the local Windows Hermes Desktop plugins folder
    for remote-gateway development against a remote Hermes gateway.
.EXAMPLE
    .\scripts\deploy-desktop.ps1
#>
[CmdletBinding()]
param(
    [string]$TargetDir = (Join-Path $env:LOCALAPPDATA "hermes\desktop-plugins\hermes-scribe"),
    [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$DesktopDir = Join-Path $RepoRoot "desktop"
$SourceFile = Join-Path $DesktopDir "plugin.js"

if (-not (Test-Path $SourceFile)) {
    throw "Source plugin file not found: $SourceFile"
}

if (-not $SkipCheck) {
    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    if ($nodeCmd) {
        Write-Host "Validating ESM syntax via node --check plugin.js..." -ForegroundColor Cyan
        Push-Location $DesktopDir
        try {
            & node --check plugin.js
            if ($LASTEXITCODE -ne 0) {
                throw "node --check plugin.js failed with exit code $LASTEXITCODE"
            }
        } finally {
            Pop-Location
        }
    } else {
        Write-Warning "node not found on PATH; skipping syntax check."
    }
}

New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
$DestFile = Join-Path $TargetDir "plugin.js"
$ParentDir = Split-Path -Parent $TargetDir
$StageFile = Join-Path $ParentDir ".hermes-scribe.plugin.tmp.js"
Copy-Item -Path $SourceFile -Destination $StageFile -Force
Move-Item -Path $StageFile -Destination $DestFile -Force

# Write Hermes Desktop's unified package marker (.hermes-package.json) so the
# local Desktop half pairs with a remote Agent half into ONE card.
$PluginYaml = Join-Path $RepoRoot "plugin.yaml"
$PluginVersion = "0.1.0"
if (Test-Path $PluginYaml) {
    $verMatch = Select-String -Path $PluginYaml -Pattern '^\s*version:\s*["'']?([^"''\s]+)' | Select-Object -First 1
    if ($verMatch) { $PluginVersion = $verMatch.Matches[0].Groups[1].Value }
}
$SourceMtimeMs = [int64]((Get-Item $SourceFile).LastWriteTimeUtc - [datetime]'1970-01-01T00:00:00Z').TotalMilliseconds
$MarkerObj = [ordered]@{
    package       = "hermes-scribe"
    source        = $DesktopDir
    sourceMtimeMs = $SourceMtimeMs
    version       = $PluginVersion
    repo          = "https://github.com/Mastadon85/hermes-scribe"
}
$MarkerPath = Join-Path $TargetDir ".hermes-package.json"
$MarkerJson = ($MarkerObj | ConvertTo-Json -Depth 4) + "`n"
[System.IO.File]::WriteAllText($MarkerPath, $MarkerJson, (New-Object System.Text.UTF8Encoding($false)))

$hash = (Get-FileHash $DestFile -Algorithm SHA256).Hash.Substring(0, 12).ToLower()
Write-Host "Deployed hermes-scribe Desktop plugin (unified package marker v$PluginVersion):" -ForegroundColor Green
Write-Host "  Source: $SourceFile"
Write-Host "  Target: $DestFile"
Write-Host "  Marker: $MarkerPath"
Write-Host "  SHA256: $hash..."
Write-Host ""
Write-Host "Next step in Hermes Desktop:" -ForegroundColor Yellow
Write-Host "  1. Enable 'Hermes Scribe' under Capabilities / Hermes Market -> Plugins (if first install)."
Write-Host "  2. Press Ctrl+K -> 'Reload desktop plugins' to hot-load updates immediately."

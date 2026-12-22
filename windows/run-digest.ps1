#requires -Version 5.1
param(
  [string]$BotHome = $(if ($env:PI_JIRA_BOT_HOME) { $env:PI_JIRA_BOT_HOME } else { Join-Path $env:USERPROFILE ".pi\jira-bot" })
)
$ErrorActionPreference = "Stop"

$qqConfigPath = Join-Path $env:USERPROFILE ".pi\qqbot\pi-qqbot.json"
if (-not (Test-Path $qqConfigPath)) {
  throw "pi-qqbot config not found: $qqConfigPath"
}
$qq = Get-Content -Raw -Path $qqConfigPath | ConvertFrom-Json
$stateDir = [string]$qq.stateDir
if (-not $stateDir) { $stateDir = "~/.pi/qqbot/state" }
if ($stateDir.StartsWith("~/") -or $stateDir.StartsWith("~\")) {
  $stateDir = Join-Path $env:USERPROFILE $stateDir.Substring(2)
}
$proactiveDir = Join-Path $stateDir "proactive"
New-Item -ItemType Directory -Force -Path $proactiveDir | Out-Null

$promptPath = Join-Path $PSScriptRoot "digest-prompt.txt"
$text = Get-Content -Raw -Path $promptPath -Encoding UTF8
$item = @{ text = $text.Trim() }
$peer = $env:PI_QQBOT_PEER
if (-not $peer -and $qq.allow -and $qq.allow.Count -gt 0) {
  $peer = "c2c:" + [string]$qq.allow[0]
}
if ($peer) { $item.peer = $peer }

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$name = "jira-bug-digest-$stamp.json"
$tmp = Join-Path $proactiveDir ($name + ".tmp")
$dest = Join-Path $proactiveDir $name
$json = $item | ConvertTo-Json -Compress
[System.IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
Move-Item -Force -Path $tmp -Destination $dest
Write-Host "Wrote digest trigger: $dest"

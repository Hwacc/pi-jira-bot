#requires -Version 5.1
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $env:PI_JIRA_BOT_HOME) {
  $env:PI_JIRA_BOT_HOME = Join-Path $env:USERPROFILE ".pi\jira-bot"
}
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw "python not found in PATH" }
Set-Location $repo
& $py -u (Join-Path $repo "service\cloudflared-tunnel.py")
exit $LASTEXITCODE

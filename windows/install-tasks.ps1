#requires -Version 5.1
param(
  [string]$DigestTime = "09:00",
  [string]$DigestTaskName = "JiraBot-Digest",
  [string]$ServiceTaskName = "JiraBot-Service"
)
$ErrorActionPreference = "Stop"
$runDigest = Join-Path $PSScriptRoot "run-digest.ps1"
$runService = Join-Path $PSScriptRoot "run-service.ps1"

$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive

$digestAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File \"$runDigest\""
$digestTrigger = New-ScheduledTaskTrigger -Daily -At $DigestTime
Register-ScheduledTask -TaskName $DigestTaskName -Action $digestAction -Trigger $digestTrigger -Principal $principal -Settings $settings -Description "Pi Jira Bot daily digest via pi-qqbot proactive trigger" -Force | Out-Null

$serviceAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File \"$runService\""
$serviceTrigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName $ServiceTaskName -Action $serviceAction -Trigger $serviceTrigger -Principal $principal -Settings $settings -Description "Pi Jira Bot cloudflared tunnel + bitbucket adapter" -Force | Out-Null

Write-Host "Registered tasks: $DigestTaskName (daily $DigestTime), $ServiceTaskName (at logon)" -ForegroundColor Green

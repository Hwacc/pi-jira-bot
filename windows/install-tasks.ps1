#requires -Version 5.1
param(
  [string]$DigestTime = "09:00",
  [string]$DigestTaskName = "JiraBot-Digest"
)
$ErrorActionPreference = "Stop"
$runDigest = Join-Path $PSScriptRoot "run-digest.ps1"
$runService = Join-Path $PSScriptRoot "run-service.ps1"

# Daily digest: requires Task Scheduler permission; may need an elevated shell.
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$digestArgs = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $runDigest + '"'
$digestAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $digestArgs
$digestTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $DigestTime
try {
  Register-ScheduledTask -TaskName $DigestTaskName -Action $digestAction -Trigger $digestTrigger -Settings $settings -Description "Pi Jira Bot daily digest via pi-qqbot proactive trigger" -Force | Out-Null
  Write-Host "Registered task: $DigestTaskName (weekdays $DigestTime)" -ForegroundColor Green
} catch {
  Write-Host "WARN: could not register $DigestTaskName (run elevated if needed): $($_.Exception.Message)" -ForegroundColor Yellow
}

# Logon service: use the per-user Startup folder (no elevation required).
$startup = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
New-Item -ItemType Directory -Force -Path $startup | Out-Null
$vbsPath = Join-Path $startup "pi-jira-bot-service.vbs"
$vbs = @"
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File ""$runService""", 0, False
"@
Set-Content -Path $vbsPath -Value $vbs -Encoding ASCII
Write-Host "Created Startup launcher: $vbsPath" -ForegroundColor Green

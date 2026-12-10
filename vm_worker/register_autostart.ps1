param(
    [string]$WorkerDir = "C:\cua_worker",
    [int]$Port = 18765,
    [string]$Token = "CHANGE_ME_LOCAL_TOKEN"
)

New-Item -ItemType Directory -Force -Path $WorkerDir | Out-Null
New-Item -ItemType Directory -Force -Path "C:\xshell_logs" | Out-Null

$taskName = "RemoteCUA-Worker"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$WorkerDir\worker.ps1`" -Port $Port -Token `"$Token`""
$trigger = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 365)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "[OK] Registered and started scheduled task '$taskName' in interactive session."

param(
    [string]$Username = "OpsAdmin",
    [string]$Password = "CHANGE_ME_PASSWORD",
    [int]$Port = 18765,
    [string]$Token = "CHANGE_ME_LOCAL_TOKEN"
)

$ErrorActionPreference = "Continue"
$workerDir = "C:\cua_worker"
New-Item -ItemType Directory -Force -Path $workerDir | Out-Null
New-Item -ItemType Directory -Force -Path "C:\xshell_logs" | Out-Null

# 1. Configure AutoAdminLogon so nogui boots directly into interactive desktop
$winlogon = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
Set-ItemProperty -Path $winlogon -Name "AutoAdminLogon" -Value "1" -Type String
Set-ItemProperty -Path $winlogon -Name "DefaultUserName" -Value $Username -Type String
Set-ItemProperty -Path $winlogon -Name "DefaultPassword" -Value $Password -Type String
Set-ItemProperty -Path $winlogon -Name "DefaultDomainName" -Value $env:COMPUTERNAME -Type String

$sysPol = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
Set-ItemProperty -Path $sysPol -Name "DisableCAD" -Value 1 -Type DWord

# 2. Disable display sleep, standby, and screensaver
powercfg /change monitor-timeout-ac 0 | Out-Null
powercfg /change standby-timeout-ac 0 | Out-Null

# 3. Allow inbound TCP on Worker port
$ruleName = "RemoteCUA-Worker-$Port"
if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
}

# 4. Register interactive AtLogOn scheduled task
$taskName = "RemoteCUA-Worker"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$workerDir\worker.ps1`" -Port $Port -Token `"$Token`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $Username
$principal = New-ScheduledTaskPrincipal -UserId $Username -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 365)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

# 5. Start task if user session is already logged in
Start-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
"SETUP_OK $(Get-Date -Format o)" | Out-File -FilePath "$workerDir\setup.log" -Encoding UTF8

#requires -Version 7.0
[CmdletBinding()]
param([switch]$RecordBaseline)

$ErrorActionPreference = 'Stop'
$evidence = Join-Path $PSScriptRoot 'evidence'
$baselinePath = Join-Path $evidence 'AWAC-Windows-Startup-Baseline.json'
$launcherPath = 'C:\Program Files\AWAC\Start-AWACController.ps1'
$controllerName = 'Custom - AWAC - Controller'
$boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
$launcher = (Get-FileHash -LiteralPath $launcherPath).Hash
$task = Get-ScheduledTask -TaskPath '\' -TaskName $controllerName
$taskPrincipal = $task.Principal.UserId
if ($taskPrincipal -notin @('SYSTEM', 'NT AUTHORITY\SYSTEM', 'S-1-5-18') -or
    $task.Principal.RunLevel -ne 'Highest' -or $task.Settings.RestartCount -ne 3 -or
    -not ($task.Triggers | Where-Object { $_.Enabled -and $_.CimClass.CimClassName -eq 'MSFT_TaskBootTrigger' })) {
    throw 'The AWAC SYSTEM boot task does not match the reviewed startup policy.'
}

$run = Get-ItemPropertyValue -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'AWAC.Native'
if ($run -notmatch '^"([^\"]+)"(?: --tray| --minimized)?$') {
    throw 'AWAC has no supported desktop sign-in registration for this Windows user.'
}
$desktop = Get-Item -LiteralPath $Matches[1]
$desktopRoot = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'AWAC\Desktop')) + [IO.Path]::DirectorySeparatorChar
if (-not $desktop.FullName.StartsWith($desktopRoot, [StringComparison]::OrdinalIgnoreCase) -or
    $desktop.Name -ine 'AWAC.exe') {
    throw 'The AWAC desktop sign-in target is outside the installed package.'
}
$assembly = (Get-FileHash -LiteralPath (Join-Path $desktop.DirectoryName 'AWAC.dll')).Hash

$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$logons = @(Get-WinEvent -FilterHashtable @{
    LogName='System'; ProviderName='Microsoft-Windows-Winlogon'; Id=7001; StartTime=$boot
} | ForEach-Object {
    $fields = ([xml]$_.ToXml()).Event.EventData.Data
    if (($fields | Where-Object Name -eq 'UserSid').'#text' -eq $sid) {
        [pscustomobject]@{ Time=$_.TimeCreated; Record=$_.RecordId; Session=[int]($fields | Where-Object Name -eq 'TSId').'#text' }
    }
} | Sort-Object Time)
if (-not $logons.Count) { throw 'A Windows sign-in event for the current user is missing.' }
$logon = $logons[0]
$tray = @(Get-Process AWAC -ErrorAction SilentlyContinue | Where-Object {
    $_.SessionId -eq $logon.Session -and $_.Path -ieq $desktop.FullName
})
if ($tray.Count -ne 1) { throw 'Expected one matching AWAC tray process in the signed-in session.' }

$result = [ordered]@{
    Recorded=(Get-Date -Format o); Boot=$boot.ToString('o'); LogonRecord=$logon.Record; Logon=$logon.Time.ToString('o')
    TrayProcess=$tray[0].Id; TrayStarted=$tray[0].StartTime.ToString('o'); DesktopAssembly=$assembly; Launcher=$launcher
}
if ($RecordBaseline) {
    $result | ConvertTo-Json | Out-File -LiteralPath $baselinePath -Encoding utf8 -NoClobber
    $result | ConvertTo-Json
    return
}

$baseline = Get-Content -LiteralPath $baselinePath -Raw | ConvertFrom-Json -DateKind String
if ($boot -le [datetime]::Parse($baseline.Boot) -or $logon.Record -le $baseline.LogonRecord -or
    $tray[0].StartTime -lt $logon.Time -or $assembly -ne $baseline.DesktopAssembly -or $launcher -ne $baseline.Launcher) {
    throw 'The current Windows boot, sign-in or AWAC package does not match the expected startup test.'
}
$controllerBoot = Get-WinEvent -FilterHashtable @{
    LogName='Microsoft-Windows-TaskScheduler/Operational'; Id=118; StartTime=$boot
} | Where-Object {
    (([xml]$_.ToXml()).Event.EventData.Data | Where-Object Name -eq 'TaskName').'#text' -ceq "\$controllerName"
} | Select-Object -First 1
if (-not $controllerBoot -or $task.State -ne 'Running') { throw 'The SYSTEM controller has not been verified running from its boot trigger.' }

$models = @((Invoke-RestMethod 'http://127.0.0.1:11434/api/ps' -TimeoutSec 8).models)
if ($models.Count -ne 1 -or $models[0].name -cne 'qwen3.5:4b-q4_K_M' -or
    $models[0].device -cne 'CUDA0' -or $models[0].context_length -ne 32768) {
    throw 'Post-boot readiness requires RTX 4B at 32K and an unloaded 27B.'
}
$readiness = Get-ScheduledTaskInfo -TaskPath '\' -TaskName 'Custom - Ollama - Inference Readiness'
if ($readiness.LastRunTime -lt $boot -or $readiness.LastTaskResult -ne 0) {
    throw 'The scheduled Ollama readiness probe has not passed since the reboot.'
}
$crashes = @(Get-WinEvent -FilterHashtable @{LogName='Application';Id=1000,1026;StartTime=$logon.Time} -ErrorAction SilentlyContinue |
    Where-Object { $_.Message -match '(?i)\bAWAC\.exe\b' })
if ($crashes.Count) { throw 'The Application event log contains an AWAC desktop crash after sign-in.' }

$result.ControllerBootRecord = $controllerBoot.RecordId
$result.ControllerBootTrigger = $controllerBoot.TimeCreated.ToString('o')
$result.ReadinessLastRun = $readiness.LastRunTime.ToString('o')
$result.ResidencyEpoch = $models[0].residency_epoch
$result | ConvertTo-Json | Out-File -LiteralPath (Join-Path $evidence 'AWAC-Windows-Startup-Verified.json') -Encoding utf8 -NoClobber
$result | ConvertTo-Json

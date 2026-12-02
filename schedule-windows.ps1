[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$taskName = 'Neptune Auto Recharge'

if ((Get-TimeZone).Id -ne 'China Standard Time') {
    throw 'Set Windows to China Standard Time before registering the 05:53 task.'
}

if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Scheduled task '$taskName' already exists."
}

$gh = Get-Command gh.exe -CommandType Application -ErrorAction Stop
$action = New-ScheduledTaskAction -Execute $gh.Source -Argument (
    'workflow run auto-charge.yml --repo kenqia/neptune-auto-charger --ref main -f dry_run=false'
)
$trigger = New-ScheduledTaskTrigger -Daily -At '05:53'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 2)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -ErrorAction Stop | Out-Null
Get-ScheduledTaskInfo -TaskName $taskName

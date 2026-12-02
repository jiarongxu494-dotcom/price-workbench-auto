param([string]$Root = $PSScriptRoot, [string]$DataDir = (Join-Path $env:LOCALAPPDATA 'TOPDON\PriceWorkbenchAuto'))
$ErrorActionPreference = 'Stop'
$taskExe = Join-Path $Root 'PriceWorkbenchAuto.exe'
if (-not (Test-Path -LiteralPath $taskExe)) { throw '未找到自动版组件，请完整安装自动版启动包。' }
$taskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskEscape = { param($value) [Security.SecurityElement]::Escape($value) }
$taskDay = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('yyyy-MM-dd')
$taskTriggers = foreach ($taskClock in @('02:00:00', '08:00:00', '20:00:00')) {
    '<CalendarTrigger><StartBoundary>' + $taskDay + 'T' + $taskClock + '+08:00</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>'
}
$taskArgs = '--run-due --root "' + $Root + '" --data-dir "' + $DataDir + '"'
$taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
 <RegistrationInfo><Description>价格工作台自动版：北京时间每日02:00、08:00、20:00抓取已启用的ASIN；个人数据仅保存本机。</Description></RegistrationInfo>
 <Triggers>$($taskTriggers -join '')<LogonTrigger><Enabled>true</Enabled><UserId>$(& $taskEscape $taskUser)</UserId></LogonTrigger></Triggers>
 <Principals><Principal id="User"><UserId>$(& $taskEscape $taskUser)</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
 <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable><IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings><AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>true</Hidden><WakeToRun>true</WakeToRun><ExecutionTimeLimit>PT0S</ExecutionTimeLimit></Settings>
 <Actions Context="User"><Exec><Command>$(& $taskEscape $taskExe)</Command><Arguments>$(& $taskEscape $taskArgs)</Arguments><WorkingDirectory>$(& $taskEscape $Root)</WorkingDirectory></Exec></Actions>
</Task>
"@
Register-ScheduledTask -TaskName 'TOPDON-PriceWorkbench-Auto' -Xml $taskXml -Force | Out-Null
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
$taskStatus = @{ installed=$true; taskName='TOPDON-PriceWorkbench-Auto'; timezone='Asia/Shanghai'; times=@('02:00','08:00','20:00'); root=$Root; installedAt=[DateTimeOffset]::Now.ToString('o') }
$taskStatus | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $DataDir 'schedule-status.json') -Encoding UTF8
Write-Output '已启用每日02:00、08:00、20:00（北京时间）的自动任务。'

param([string]$Root = $PSScriptRoot, [string]$DataDir = (Join-Path $env:LOCALAPPDATA 'TOPDON\PriceWorkbenchAuto'))
$ErrorActionPreference = 'Stop'
$taskExe = Join-Path $Root 'PriceWorkbenchAuto.exe'
if (-not (Test-Path -LiteralPath $taskExe)) { throw '未找到自动版组件，请完整安装自动版启动包。' }
$taskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskEscape = { param($value) [Security.SecurityElement]::Escape($value) }
$taskDay = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('yyyy-MM-dd')
$taskPriceTimes = @('02:00','08:00','20:00')
$taskSalesTimes = @('09:00','20:00')
$taskWatchTimes = @()
$taskAdaptiveTimes = @('03:05','04:05','09:05','10:05','14:55','15:05','15:55','16:05','21:05','22:05')
$taskTimesFile = Join-Path $DataDir 'schedule-times.json'
if (Test-Path -LiteralPath $taskTimesFile) {
    $taskSavedTimes = Get-Content -LiteralPath $taskTimesFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $taskPriceTimes = @($taskSavedTimes.priceTimes)
    $taskSalesTimes = @($taskSavedTimes.salesTimes)
    if ($taskSavedTimes.PSObject.Properties.Name -contains 'adaptiveTimes') { $taskAdaptiveTimes = @($taskSavedTimes.adaptiveTimes) }
}
foreach ($taskSourceTimes in @(@{items=$taskPriceTimes},@{items=$taskSalesTimes})) {
    if ($taskSourceTimes.items.Count -lt 1 -or $taskSourceTimes.items.Count -gt 8) { throw '每种采集需设置1至8个时间。' }
    foreach ($taskClock in $taskSourceTimes.items) {
        if ($taskClock -notmatch '^([01]\d|2[0-3]):[0-5]\d$') { throw '采集时间格式无效。' }
    }
}
foreach ($taskClock in $taskAdaptiveTimes) { if ($taskClock -notmatch '^([01]\d|2[0-3]):[0-5]\d$') { throw '自适应采集时间格式无效。' } }
$taskTimes = @(@($taskPriceTimes + $taskSalesTimes + $taskAdaptiveTimes) | Sort-Object -Unique)
$taskTriggers = foreach ($taskClock in $taskTimes) {
    '<CalendarTrigger><StartBoundary>' + $taskDay + 'T' + $taskClock + ':00+08:00</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>'
}
$taskArgs = '--run-due --root "' + $Root + '" --data-dir "' + $DataDir + '"'
$taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
 <RegistrationInfo><Description>价格工作台自动版：价格按场景自动合并采集，领星按设置的北京时间同步销量；美国节点自动适配夏令时。</Description></RegistrationInfo>
 <Triggers>$($taskTriggers -join '')<LogonTrigger><Enabled>true</Enabled><UserId>$(& $taskEscape $taskUser)</UserId></LogonTrigger></Triggers>
 <Principals><Principal id="User"><UserId>$(& $taskEscape $taskUser)</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
 <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable><IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings><AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>true</Hidden><WakeToRun>true</WakeToRun><ExecutionTimeLimit>PT0S</ExecutionTimeLimit></Settings>
 <Actions Context="User"><Exec><Command>$(& $taskEscape $taskExe)</Command><Arguments>$(& $taskEscape $taskArgs)</Arguments><WorkingDirectory>$(& $taskEscape $Root)</WorkingDirectory></Exec></Actions>
</Task>
"@
Register-ScheduledTask -TaskName 'TOPDON-PriceWorkbench-Auto' -Xml $taskXml -Force | Out-Null
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
$taskStatus = @{ installed=$true; taskName='TOPDON-PriceWorkbench-Auto'; timezone='Asia/Shanghai'; times=$taskTimes; priceTimes=$taskPriceTimes; salesTimes=$taskSalesTimes; watchTimes=@(); adaptiveTimes=$taskAdaptiveTimes; adaptiveVersion=1; root=$Root; installedAt=[DateTimeOffset]::Now.ToString('o') }
$taskStatus | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $DataDir 'schedule-status.json') -Encoding UTF8
Write-Output ('已启用北京时间采集：价格 ' + ($taskPriceTimes -join '、') + '；领星销量 ' + ($taskSalesTimes -join '、'))

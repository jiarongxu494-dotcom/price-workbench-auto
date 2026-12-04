$ErrorActionPreference = 'Stop'
$taskSource = $PSScriptRoot
$taskInstall = Join-Path $env:LOCALAPPDATA 'TOPDON\PriceWorkbenchAutoApp'
$taskData = Join-Path $env:LOCALAPPDATA 'TOPDON\PriceWorkbenchAuto'
New-Item -ItemType Directory -Path $taskInstall -Force | Out-Null
if ([IO.Path]::GetFullPath($taskSource).TrimEnd('\') -ne [IO.Path]::GetFullPath($taskInstall).TrimEnd('\')) {
    foreach ($taskName in @('PriceWorkbenchAuto.exe','index.html','browser_worker.mjs','login_helpers.mjs','register_schedule.ps1','启动自动版.ps1','使用说明.md')) {
        $taskFile = Join-Path $taskSource $taskName
        if (Test-Path -LiteralPath $taskFile) { Copy-Item -LiteralPath $taskFile -Destination (Join-Path $taskInstall $taskName) -Force }
    }
    Copy-Item -LiteralPath (Join-Path $taskSource 'runtime') -Destination $taskInstall -Recurse -Force
}
$taskExe = Join-Path $taskInstall 'PriceWorkbenchAuto.exe'
Start-Process -FilePath $taskExe -WorkingDirectory $taskInstall -WindowStyle Hidden
& (Join-Path $taskInstall 'register_schedule.ps1') -Root $taskInstall -DataDir $taskData
for ($taskTry=0; $taskTry -lt 60; $taskTry++) {
    try {
        $taskHealth=Invoke-RestMethod -Uri 'http://127.0.0.1:8770/health' -TimeoutSec 1
        if ($taskHealth.service -eq 'price-workbench-auto') { Start-Process 'https://jiarongxu494-dotcom.github.io/price-workbench-auto/'; exit 0 }
    } catch { }
    Start-Sleep -Milliseconds 500
}
throw '自动版本地组件未能启动，请确认启动包完整、8770端口可用。'

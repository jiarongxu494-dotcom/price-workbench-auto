$ErrorActionPreference='Stop'
Start-Process -FilePath (Join-Path $PSScriptRoot 'Start.exe') -WorkingDirectory $PSScriptRoot

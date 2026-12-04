@echo off
setlocal
if not exist "%~dp0Start.exe" (
 echo Please extract the complete ZIP, then run Start.exe.
 pause
 exit /b 1
)
start "" "%~dp0Start.exe"

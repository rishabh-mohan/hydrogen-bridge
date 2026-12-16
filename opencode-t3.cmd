@echo off
rem Use as the OpenCode "Binary path" of a T3 Code provider instance (see README, "Use in T3 Code").
rem It points OpenCode at this folder's opencode.json and, when T3 starts an OpenCode server,
rem starts the bridge first if it isn't already running. Every argument goes to OpenCode unchanged.
setlocal
set "OPENCODE_CONFIG=%~dp0opencode.json"
if not defined HYDROGEN_PORT set "HYDROGEN_PORT=8766"
if /i "%~1"=="serve" powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -BridgeOnly -Detach -Port %HYDROGEN_PORT% >nul 2>&1
rem Run OpenCode's own executable, not npm's opencode.cmd shim, so T3 can stop it cleanly.
set "OC=%APPDATA%\npm\node_modules\opencode-ai\bin\opencode.exe"
if not exist "%OC%" set "OC=opencode"
"%OC%" %*
exit /b %errorlevel%

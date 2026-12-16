@echo off
rem apiKeyHelper for Claude Code profiles that use the bridge: start the bridge if needed, then print a dummy key.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -BridgeOnly -Detach >nul 2>&1
echo bridge

@echo off
rem Claude Code on Gemini Enterprise models, through the local bridge.
rem   claude-ge                       -> Claude Code on Gemini 4 Neon
rem   set GE_MODEL=gemini-4-hydrogen  -> pick another model first (any id from opencode.json)
rem   set GE_EFFORT=high              -> effort low / medium (default) / high; "auto" lets /effort in Claude Code decide
rem   claude-ge -p "question"         -> any claude arguments pass through
setlocal
if not defined HYDROGEN_PORT set "HYDROGEN_PORT=8766"
if not defined GE_MODEL set "GE_MODEL=gemini-4-neon"
if not defined GE_FAST_MODEL set "GE_FAST_MODEL=gemini-3.8-flash-low"
if not defined GE_EFFORT set "GE_EFFORT=medium"
rem Lower effort is the biggest speedup (Neon: about 6s low vs 10s high for a short reply).
set "GE_MAIN=%GE_MODEL%-%GE_EFFORT%"
if /i "%GE_EFFORT%"=="auto" set "GE_MAIN=%GE_MODEL%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -BridgeOnly -Detach -Port %HYDROGEN_PORT% >nul 2>&1
set "ANTHROPIC_BASE_URL=http://127.0.0.1:%HYDROGEN_PORT%"
set "ANTHROPIC_AUTH_TOKEN=bridge"
set "ANTHROPIC_MODEL=%GE_MAIN%"
set "ANTHROPIC_DEFAULT_OPUS_MODEL=%GE_MAIN%"
set "ANTHROPIC_DEFAULT_SONNET_MODEL=%GE_MAIN%"
set "ANTHROPIC_DEFAULT_HAIKU_MODEL=%GE_FAST_MODEL%"
set "CLAUDE_CODE_SUBAGENT_MODEL=%GE_MAIN%"
rem Each reply is one slow round trip; allow long ones and skip non-essential calls.
set "API_TIMEOUT_MS=1200000"
set "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1"
set "DISABLE_PROMPT_CACHING=1"
claude %*
exit /b %errorlevel%

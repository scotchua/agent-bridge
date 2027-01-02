@echo off
REM PreToolUse hook for Claude Code, the Codex CLI and Gemini.
REM
REM The gate itself always exits 0 and carries
REM its decision in the JSON on stdout, but that contract only starts once the
REM interpreter is running. On a stock Windows account with no Python, the
REM bare name "python" resolves to the Microsoft Store App Execution Alias
REM stub and this script exited 9009 with nothing on stdout; a host reads a
REM hook that produced no decision as a non-blocking error and runs the tool
REM anyway. So a launch failure is turned into a deny here when the
REM configuration says "gate_mode": "routing". Otherwise the call goes ahead:
REM this script cannot read the call a second time to look for a protected file.
setlocal
set "REPO=%~dp0.."
set "PYTHONPATH=%REPO%\src"
set "PYTHONDONTWRITEBYTECODE=1"
REM Both hosts emit raw UTF-8 and the gate decodes its payload as UTF-8
REM explicitly; this covers everything else in the process.
set "PYTHONUTF8=1"
if not defined AGENT_BRIDGE_PYTHON set "AGENT_BRIDGE_PYTHON=python"
set "GATE_CONFIG="
set "GATE_STATE="
set "GATE_CLIENT="
set "SUB=%~1"
REM These are operator commands, so retain their ordinary stdout and exit
REM status instead of treating them as a hook decision.
if /i "%SUB%"=="install" goto run_subcommand
if /i "%SUB%"=="report" goto run_subcommand
if /i "%SUB%"=="audit" goto run_subcommand
if /i "%SUB%"=="overlaps" goto run_subcommand
if /i "%SUB%"=="-h" goto run_subcommand
if /i "%SUB%"=="--help" goto run_subcommand
REM Existing settings can still call the retired hook. Skip Python and captures.
goto retired_post

:retired_post
if "%~1"=="" goto run_hook
if /i "%~1"=="--event" if /i "%~2"=="PostToolUse" exit /b 0
if /i "%~1"=="--config" set "GATE_CONFIG=%~2"
if /i "%~1"=="--state-root" set "GATE_STATE=%~2"
if /i "%~1"=="--client" set "GATE_CLIENT=%~2"
shift
goto retired_post

:run_hook
set "OUTPUT=%TEMP%\agent-bridge-gate-hook-%RANDOM%%RANDOM%.json"
REM Buffer stdout until the child has exited cleanly.  A child that prints an
REM allow and then dies must not leave that allow beside our fail-closed deny.
"%AGENT_BRIDGE_PYTHON%" -P -m agent_bridge.orchestration.gate %* > "%OUTPUT%" 2>nul
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto validate_decision
goto launcher_failed

:validate_decision
REM json.load requires one complete JSON document.  It accepts the gate's
REM empty allow or a single PreToolUse allow/deny and emits no raw output.
"%AGENT_BRIDGE_PYTHON%" -P -c "import json,sys; value=json.load(sys.stdin); decision=value.get('hookSpecificOutput') if isinstance(value,dict) else None; sys.exit(0 if isinstance(value,dict) and (not value or ('gemini' in sys.argv and value.get('decision') in ('allow','deny')) or (isinstance(decision,dict) and decision.get('hookEventName') == 'PreToolUse' and decision.get('permissionDecision') in ('allow','deny'))) else 1)" %* < "%OUTPUT%" >nul 2>&1
if not errorlevel 1 (
  type "%OUTPUT%"
  del "%OUTPUT%" >nul 2>&1
  exit /b 0
)
del "%OUTPUT%" >nul 2>&1
set "FAILURE=hook returned no valid decision"
goto launcher_failed

:launcher_failed
del "%OUTPUT%" >nul 2>&1
REM A state folder named without a configuration is the older form of the
REM command, which the gate always treats as routing mode.
if defined GATE_CONFIG goto read_gate_mode
if not defined GATE_STATE goto launcher_allow
goto launcher_deny
:read_gate_mode
findstr /r /c:"\"gate_mode\" *: *\"routing\"" "%GATE_CONFIG%" >nul 2>&1
if errorlevel 1 goto launcher_allow
:launcher_deny
if not defined FAILURE set "FAILURE=child exit %RC%"
if /i "%GATE_CLIENT%"=="gemini" (
  echo {"decision": "deny", "reason": "delegation-first gate: the hook failed [gate_launcher_failed]"}
  exit /b 0
)
echo {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "delegation-first gate: the hook failed (%FAILURE%); nothing is implemented until the installation is repaired [gate_launcher_failed]"}}
exit /b 0

:launcher_allow
echo {}
exit /b 0

:run_subcommand
"%AGENT_BRIDGE_PYTHON%" -P -m agent_bridge.orchestration.gate %*
exit /b %ERRORLEVEL%

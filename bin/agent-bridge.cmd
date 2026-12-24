@echo off
setlocal
if not defined AGENT_BRIDGE_PYTHON set "AGENT_BRIDGE_PYTHON=python"
"%AGENT_BRIDGE_PYTHON%" -P "%~dp0agent-bridge.py" %*

@echo off
setlocal DisableDelayedExpansion
"%~dp0runtime\python.exe" -I -B -m agent_calendar %*
exit /b %errorlevel%

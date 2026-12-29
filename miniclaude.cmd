@echo off
setlocal
pushd "%~dp0" || exit /b 1
title MiniClaude
"%~dp0.runtime\python.exe" -B -X utf8 -m mini_claude %*
set "rc=%errorlevel%"
popd
if not "%rc%"=="0" if "%~1"=="" pause
exit /b %rc%

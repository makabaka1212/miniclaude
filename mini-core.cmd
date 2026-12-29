@echo off
setlocal
pushd "%~dp0" || exit /b 1
"%~dp0.runtime\python.exe" -B -X utf8 -m mini_claude.core %*
set "rc=%errorlevel%"
popd
exit /b %rc%

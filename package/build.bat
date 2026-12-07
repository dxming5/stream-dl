@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build.ps1" %*
set "CODE=%ERRORLEVEL%"
echo.
if "%CODE%"=="0" (echo [OK] Build finished.) else (echo [FAIL] Build failed, exit code %CODE%.)
pause
exit /b %CODE%

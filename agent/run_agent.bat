@echo off
title FleetDeck Agent
echo ========================================================
echo       FleetDeck Windows High-Speed Node Agent
echo ========================================================
echo.

:: Configure Server Address & Token (pass as args: run_agent.bat ws://host:3030 fldk_live_xxx)
set HUB_URL=ws://127.0.0.1:3030
if not "%~1"=="" set HUB_URL=%~1
if not "%~2"=="" set FLEETDECK_TOKEN=%~2

if "%FLEETDECK_TOKEN%"=="" (
    set /p FLEETDECK_TOKEN="Enter Enrollment Token (from Admin -> Deployment Tokens): "
)

set FLEETDECK_HUB=%HUB_URL%

echo Target Hub: %FLEETDECK_HUB%
echo Checking Python runtime...

python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python 3 is not found in PATH!
    echo Please install Python 3.10+ and check "Add Python to PATH".
    pause
    exit /b 1
)

echo Launching agent...
python "%~dp0agent.py" --hub "%FLEETDECK_HUB%" --token "%FLEETDECK_TOKEN%"

pause

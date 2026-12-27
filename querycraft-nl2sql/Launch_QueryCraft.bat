@echo off
title QueryCraft NL2SQL
cd /d "%~dp0"
echo Starting QueryCraft NL2SQL...

set "PY_CMD=python"
%PY_CMD% -c "import sys" >nul 2>&1
if errorlevel 1 (
    set "PY_CMD=py -3"
)

%PY_CMD% -c "import fastapi, uvicorn, pandas" >nul 2>&1
if errorlevel 1 (
    echo Installing required packages...
    %PY_CMD% -m pip install -r requirements.txt
)

%PY_CMD% app.py
if errorlevel 1 (
    echo.
    echo QueryCraft exited with an error. Check the output above.
)
pause

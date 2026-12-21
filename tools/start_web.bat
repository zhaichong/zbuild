@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "NO_PAUSE="
set "FORWARD="
set "EXIT_CODE=1"
:args
if "%~1"=="" goto resolve
if /i "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
) else (
    set FORWARD=%FORWARD% "%~1"
)
shift /1
goto args

:resolve
cd /d "%~dp0" || goto failed
if not exist "scripts\start_web.py" cd .. || goto failed
if not exist "scripts\start_web.py" (
    echo [ERROR] Cannot find scripts\start_web.py
    goto failed
)
set "ZBUILD_RESOURCES_DIR=%CD%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PATH=%CD%\runtime\git\cmd;%CD%\runtime\git\bin;%CD%\runtime\svn\bin;%CD%\runtime\node;%PATH%"
where adb >nul 2>&1
if errorlevel 1 (
    if exist "D:\androidSDK\platform-tools\adb.exe" set "PATH=D:\androidSDK\platform-tools;%PATH%"
    if exist "D:\adb\platform-tools\adb.exe" set "PATH=D:\adb\platform-tools;%PATH%"
)

set "PY=%CD%\runtime\python\python.exe"
if exist "%PY%" goto launch
set "PY=py.exe"
where py.exe >nul 2>&1 && goto launch
set "PY=python.exe"
where python.exe >nul 2>&1 && goto launch
echo [ERROR] Python not found. Run tools\setup_runtime.ps1.
goto failed

:launch
"%PY%" scripts\start_web.py --open %FORWARD%
set "EXIT_CODE=%ERRORLEVEL%"
if "%EXIT_CODE%"=="0" exit /b 0
echo [ERROR] Web server stopped with exit code %EXIT_CODE%.
:failed
if not defined NO_PAUSE pause
exit /b %EXIT_CODE%

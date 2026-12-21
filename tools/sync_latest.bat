@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "AUTO="
:args
if "%~1"=="" goto begin
if /i "%~1"=="--yes" goto auto
if /i "%~1"=="/y" goto auto
if /i "%~1"=="--non-interactive" goto auto
echo Usage: sync_latest.bat [--yes ^| /y ^| --non-interactive]
exit /b 2
:auto
set "AUTO=1"
shift /1
goto args

:begin
cd /d "%~dp0.." || exit /b 1
set "PATH=%CD%\runtime\git\cmd;%CD%\runtime\git\bin;%PATH%"
if not exist ".git" (
    echo [ERROR] Expected a Git worktree at the project root.
    exit /b 1
)
set "INFO=%TEMP%\zbuild-sync-%RANDOM%-%RANDOM%.txt"
git symbolic-ref --short HEAD > "%INFO%"
if errorlevel 1 goto branchError
set /p "BRANCH="<"%INFO%"
setlocal EnableDelayedExpansion
set "REMOTE="
set "REF="
git config --get "branch.!BRANCH!.merge" > "!INFO!"
if errorlevel 2 goto branchError
if errorlevel 1 goto fallback
set /p "REF="<"!INFO!"
git config --get "branch.!BRANCH!.remote" > "!INFO!"
if errorlevel 1 goto branchError
set /p "REMOTE="<"!INFO!"
if not defined REMOTE goto branchError
if not defined REF goto branchError
goto fetch

:fallback
set "REMOTE=origin"
set "REF=refs/heads/web2.0"

:fetch
del /q "!INFO!"
echo Fetching !REMOTE! !REF! for !BRANCH!...
git fetch -- "!REMOTE!" "!REF!"
if errorlevel 1 (
    echo [ERROR] Fetch failed. No reset or clean was run.
    goto failed
)
rem Pin the exact fetched commit before waiting for confirmation.
git rev-parse --verify "FETCH_HEAD^{commit}" > "!INFO!"
if errorlevel 1 goto branchError
set "TARGET="
set /p "TARGET="<"!INFO!"
del /q "!INFO!"
if not defined TARGET goto branchError
echo WARNING: git reset --hard will discard local commits and tracked changes on !BRANCH!.
echo WARNING: git clean -fd will delete untracked files and directories.
echo Target: !TARGET!
git clean -nd -e ".env*" -e ".zbuild-data/" -e "runtime/"
if errorlevel 1 goto failed
if not defined AUTO (
    choice /C YN /N /M "Continue? [Y/N] "
    if errorlevel 2 goto cancelled
    if not errorlevel 1 goto cancelled
)
rem Do not reset a different branch if HEAD changed during the prompt.
git symbolic-ref --short HEAD > "!INFO!"
if errorlevel 1 goto branchError
set "CURRENT="
set /p "CURRENT="<"!INFO!"
del /q "!INFO!"
if not "!CURRENT!"=="!BRANCH!" goto branchError
git reset --hard "!TARGET!"
if errorlevel 1 (
    echo [ERROR] Reset failed. Skipping clean.
    goto failed
)
git clean -fd -e ".env*" -e ".zbuild-data/" -e "runtime/"
if errorlevel 1 goto failed
echo Synced !BRANCH! to !TARGET!.
exit /b 0

:cancelled
echo Sync cancelled.
exit /b 2

:branchError
if exist "%INFO%" del /q "%INFO%"
echo [ERROR] Cannot determine current branch, upstream or fetched commit.
:failed
echo [ERROR] Sync stopped.
if not defined AUTO pause
exit /b 1

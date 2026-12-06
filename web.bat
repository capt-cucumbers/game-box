@echo off
setlocal
cd /d "%~dp0"

set "ELEVATED=0"
set "SOURCE_FILTER="
set "GAME_FILTER="

:parse
if "%~1"=="" goto prepare
if /i "%~1"=="-elevated" (
    set "ELEVATED=1"
    shift
    goto parse
)
if /i "%~1"=="-s" (
    set "SOURCE_FILTER=%~2"
    shift & shift
    goto parse
)
if /i "%~1"=="--source-id" (
    set "SOURCE_FILTER=%~2"
    shift & shift
    goto parse
)
if /i "%~1"=="-g" (
    set "GAME_FILTER=%~2"
    shift & shift
    goto parse
)
if /i "%~1"=="--game" (
    set "GAME_FILTER=%~2"
    shift & shift
    goto parse
)
if /i "%~1"=="--game-id" (
    set "GAME_FILTER=%~2"
    shift & shift
    goto parse
)
if /i "%~1"=="-q" (
    set "GAME_FILTER=%~2"
    shift & shift
    goto parse
)
if /i "%~1"=="--q" (
    set "GAME_FILTER=%~2"
    shift & shift
    goto parse
)
shift
goto parse

:prepare
set "DESKTOP_ARGS="
if defined SOURCE_FILTER set "DESKTOP_ARGS=--source-id "%SOURCE_FILTER%""
if defined GAME_FILTER (
    if defined DESKTOP_ARGS (
        set "DESKTOP_ARGS=%DESKTOP_ARGS% --game-id "%GAME_FILTER%""
    ) else (
        set "DESKTOP_ARGS=--game-id "%GAME_FILTER%""
    )
)

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment .venv not found. Run setup.bat first.
    pause
    exit /b 1
)

if "%ELEVATED%"=="1" goto check_admin
".venv\Scripts\python.exe" -m game_box.app.desktop --handoff-only %DESKTOP_ARGS% >nul 2>&1
if %errorlevel%==0 exit /b 0

:check_admin
fltmc >nul 2>&1
if %errorlevel%==0 goto launch

if "%ELEVATED%"=="1" (
    echo Elevation failed. UAC is likely disabled or restricted.
    pause
    exit /b 1
)

echo Requesting administrator privileges...
set "GB_DIR=%~dp0"
if "%GB_DIR:~-1%"=="\" set "GB_DIR=%GB_DIR:~0,-1%"
if exist ".venv\Scripts\pythonw.exe" (
    set "GB_PYW=%GB_DIR%\.venv\Scripts\pythonw.exe"
    set "GB_ARGS=%DESKTOP_ARGS%"
    powershell -NoProfile -Command "$arg = '-m game_box.app.desktop' + $(if ($env:GB_ARGS) { ' ' + $env:GB_ARGS } else { '' }) + ' -elevated'; Start-Process -FilePath $env:GB_PYW -ArgumentList $arg -WorkingDirectory $env:GB_DIR -Verb RunAs"
    if %errorlevel% neq 0 exit /b 1
    exit /b 0
)

set "GB_SELF=%~f0"
set "GB_ARGS=%DESKTOP_ARGS%"
powershell -NoProfile -Command "$arg = '/c \"\"' + $env:GB_SELF + '\"' + $(if ($env:GB_ARGS) { ' ' + $env:GB_ARGS } else { '' }) + ' -elevated\"'; Start-Process cmd.exe -ArgumentList $arg -Verb RunAs"
if %errorlevel% neq 0 exit /b 1
exit /b 0

:launch
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m game_box.app.desktop %DESKTOP_ARGS%
    exit /b 0
)
echo [+] Starting GameBox Desktop App...
".venv\Scripts\python.exe" -m game_box.app.desktop %DESKTOP_ARGS%
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" pause
exit /b %EXIT_CODE%

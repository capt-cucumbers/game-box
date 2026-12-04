@echo off
setlocal
cd /d "%~dp0"

set "CONFIG_ONLY="
set "DEV="
for %%a in (%*) do (
    if /i "%%~a"=="--config" set "CONFIG_ONLY=1"
    if /i "%%~a"=="--dev" set "DEV=1"
)

if defined CONFIG_ONLY goto :copy_configs

echo Checking Python...
if not defined PYTHON if exist .python-path set /p PYTHON=<.python-path
if not defined PYTHON set "PYTHON=python"
"%PYTHON%" --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python not found ^(set PYTHON or add it to PATH^).
    exit /b 1
)
"%PYTHON%" -c "import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] <= (3, 13) else 1)" >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python 3.11-3.13 is required.
    exit /b 1
)

echo Checking Poetry...
"%PYTHON%" -m poetry --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Poetry not found. Install it first ^(pip install poetry^).
    exit /b 1
)

echo Configuring in-project virtualenv...
"%PYTHON%" -m poetry config virtualenvs.in-project true

echo Installing dependencies...
if defined DEV (
    "%PYTHON%" -m poetry install --with dev
) else (
    "%PYTHON%" -m poetry install
)
if %errorlevel% neq 0 (
    echo [ERROR] Failed to install dependencies.
    exit /b 1
)

echo Downloading offline web client libraries...
"%PYTHON%" tools\setup_web_libs.py
if %errorlevel% neq 0 (
    echo [ERROR] Failed to download web client libraries.
    exit /b 1
)

echo Checking dedicated venv for gogrepoc...
if exist "src\game_box\sources\gog\gogrepoc" (
    set "GOGREPOC_ENV_OK="
    if exist "src\game_box\sources\gog\gogrepoc\env\Scripts\python.exe" (
        "src\game_box\sources\gog\gogrepoc\env\Scripts\python.exe" -c "import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] <= (3, 13) else 1)" >nul 2>&1 && set "GOGREPOC_ENV_OK=1"
    )
    if not defined GOGREPOC_ENV_OK (
        echo   Recreating gogrepoc venv - missing, moved, or wrong Python version...
        if exist "src\game_box\sources\gog\gogrepoc\env" rmdir /s /q "src\game_box\sources\gog\gogrepoc\env"
        "%PYTHON%" -m venv "src\game_box\sources\gog\gogrepoc\env" || echo   Warning: Failed to create gogrepoc virtual environment.
    ) else (
        echo   gogrepoc venv is usable. Skipping creation.
    )
    if exist "src\game_box\sources\gog\gogrepoc\env\Scripts\python.exe" (
        echo   Installing gogrepoc dependencies...
        "src\game_box\sources\gog\gogrepoc\env\Scripts\python.exe" -m pip install -r "src\game_box\sources\gog\gogrepoc\requirements.txt" || echo   Warning: Failed to install gogrepoc dependencies.
    ) else (
        echo   Warning: gogrepoc venv Python not found. Skipping dependency install.
    )
) else (
    echo   gogrepoc directory not found. Skipping dedicated venv setup.
)

:copy_configs
echo Copying configuration templates...
if not exist ".env" (
    if exist ".env.dist" (
        copy ".env.dist" ".env" >nul
        echo [+] Created .env from template.
    )
)
if not exist "config.toml" (
    if exist "config.dist.toml" (
        copy "config.dist.toml" "config.toml" >nul
        echo [+] Created config.toml from template.
    )
)
if not exist "registry.toml" (
    if exist "registry.dist.toml" (
        copy "registry.dist.toml" "registry.toml" >nul
        echo [+] Created registry.toml from template.
    )
)
if not exist "modules.toml" (
    if exist "modules.dist.toml" (
        copy "modules.dist.toml" "modules.toml" >nul
        echo [+] Created modules.toml from template.
    )
)
if not exist "schedule.toml" (
    if exist "schedule.dist.toml" (
        copy "schedule.dist.toml" "schedule.toml" >nul
        echo [+] Created schedule.toml from template.
    )
)
for %%m in (amazon depot epic gog local steam xbox) do (
    if not exist "overrides\%%m.json" (
        if exist "overrides\%%m.dist.json" (
            copy "overrides\%%m.dist.json" "overrides\%%m.json" >nul
            echo [+] Created overrides\%%m.json from template.
        )
    )
    if not exist "ignores\%%m.json" (
        if exist "ignores\%%m.dist.json" (
            copy "ignores\%%m.dist.json" "ignores\%%m.json" >nul
            echo [+] Created ignores\%%m.json from template.
        )
    )
    if not exist "modules\backuphandler\profiles\%%m.json" (
        if exist "modules\backuphandler\profiles\%%m.dist.json" (
            copy "modules\backuphandler\profiles\%%m.dist.json" "modules\backuphandler\profiles\%%m.json" >nul
            echo [+] Created modules\backuphandler\profiles\%%m.json from template.
        )
    )
    if not exist "modules\ignoresgenerator\includes\%%m.json" (
        if exist "modules\ignoresgenerator\includes\%%m.dist.json" (
            copy "modules\ignoresgenerator\includes\%%m.dist.json" "modules\ignoresgenerator\includes\%%m.json" >nul
            echo [+] Created modules\ignoresgenerator\includes\%%m.json from template.
        )
    )
)

echo.
echo [OK] Setup complete.
echo Next: review the generated config files, then launch with run.bat (see README).
endlocal

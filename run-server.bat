@echo off
rem One-click local Videx server. Generates a fresh API key on every run, so collectors
rem and browsers must use the newly printed key.
setlocal
cd /d "%~dp0"

set "DATA=%~dp0data"
if not exist "%DATA%" mkdir "%DATA%"

where uv >nul 2>nul
if errorlevel 1 (
    echo uv was not found on PATH. Install it from https://docs.astral.sh/uv/
    goto :end
)

set "VIDEX_API_KEY="
for /f "usebackq delims=" %%K in (`uv run --quiet --extra server python -c "import secrets; print(secrets.token_urlsafe(32))"`) do set "VIDEX_API_KEY=%%K"
if not defined VIDEX_API_KEY (
    echo Could not generate an API key.
    goto :end
)

set "VIDEX_DATABASE=%DATA%\videx.sqlite3"
if not defined VIDEX_PORT set "VIDEX_PORT=8000"

echo.
echo ============================================================
echo  Videx server
echo  URL:      http://127.0.0.1:%VIDEX_PORT%/
echo  API key:  %VIDEX_API_KEY%
echo  Database: %VIDEX_DATABASE%
echo  The key changes on every run. Close this window to stop.
echo ============================================================
echo.

uv run --extra server videx-server

:end
echo.
pause

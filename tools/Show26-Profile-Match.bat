@echo off
setlocal EnableExtensions

title MLB The Show 26 PC - Profiling de Partida

set "PROFILE_PYTHON="
for /f "delims=" %%P in ('powershell.exe -NoProfile -Command "python -c 'import sys; print(sys.executable)'" 2^>nul') do set "PROFILE_PYTHON=%%P"
if not defined PROFILE_PYTHON (
    echo [ERRO] Python nao encontrado no PATH.
    pause
    exit /b 1
)

set "RUNNER=%~dp0profile_match_runner.py"
if not exist "%RUNNER%" (
    echo [ERRO] Script auxiliar nao encontrado:
    echo   "%RUNNER%"
    pause
    exit /b 1
)

if not defined SHOW26_PROFILE_RUN_DIR if exist "C:\Show26Build-909db9\show26\run\app-1080.exe" (
    set "SHOW26_PROFILE_RUN_DIR=C:\Show26Build-909db9\show26\run"
)

"%PROFILE_PYTHON%" -B "%RUNNER%" %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" echo [ERRO] O runner terminou com codigo %RC%.
if "%~1"=="" pause
exit /b %RC%

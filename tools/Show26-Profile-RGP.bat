@echo off
setlocal EnableExtensions

title MLB The Show 26 PC - Profiling GPU (RGP)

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

if not "%SHOW26_SKIP_PRX_SYNC%"=="1" if defined SHOW26_PROFILE_RUN_DIR if exist "C:\Show26\build\core\libs\libs\libSceAgcDriver.prx" if exist "%SHOW26_PROFILE_RUN_DIR%\libs" (
    powershell.exe -NoProfile -Command "$src = 'C:\Show26\build\core\libs\libs\libSceAgcDriver.prx'; $dst = Join-Path $env:SHOW26_PROFILE_RUN_DIR 'libs\libSceAgcDriver.prx'; try { $sh = (Get-FileHash -Algorithm SHA256 -LiteralPath $src).Hash; $dh = if (Test-Path -LiteralPath $dst) { (Get-FileHash -Algorithm SHA256 -LiteralPath $dst).Hash } else { '' }; if ($sh -ne $dh) { Copy-Item -Force -LiteralPath $src -Destination $dst; Write-Host ('[SYNC] libSceAgcDriver.prx atualizado -> ' + $sh.Substring(0,16) + ' (' + $dst + ')') } else { Write-Host ('[OK] libSceAgcDriver.prx: ' + $sh.Substring(0,16)) } } catch { Write-Host ('[ERRO] Falha ao sincronizar libSceAgcDriver.prx (feche o jogo se estiver aberto): ' + $_.Exception.Message); exit 1 }"
    if errorlevel 1 (
        if "%~1"=="" pause
        exit /b 1
    )
)

if defined KYTY_GPU_SPIN_US echo [CFG] KYTY_GPU_SPIN_US=%KYTY_GPU_SPIN_US%

"%PROFILE_PYTHON%" -B "%RUNNER%" --rdp profiling %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" echo [ERRO] O runner terminou com codigo %RC%.
if "%~1"=="" pause
exit /b %RC%

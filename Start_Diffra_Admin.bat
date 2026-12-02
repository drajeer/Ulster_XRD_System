@echo off
REM Diffra Admin. Same program as Keep Setup, with a password before it starts.
REM Install root is the folder this file is in. Saved setup JSON is kept.

powershell.exe -NoLogo -NoProfile -Command "$s = Read-Host 'Diffra Admin password' -AsSecureString; $p = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)); if ($p -ne 'admin') { exit 1 }"
if errorlevel 1 (
  echo Wrong password.
  pause
  exit /b 1
)

setlocal enabledelayedexpansion

set "INSTALL_ROOT=%~dp0"
if "%INSTALL_ROOT:~-1%"=="\" set "INSTALL_ROOT=%INSTALL_ROOT:~0,-1%"
set "DEPLOYMENT_CONFIG=%INSTALL_ROOT%\deployment_config.bat"
set "LIVE_DIR=%LOCALAPPDATA%\Diffra"

set "LOCK=%LIVE_DIR%\diffra_live.lock"
set "MAIN_RAN="
set "EXIT_CODE=1"
if not exist "%LIVE_DIR%" mkdir "%LIVE_DIR%"
9>>"%LOCK%" (
  call :main %*
)
if not defined MAIN_RAN (
  echo.
  echo [STOP] Diffra is already starting or running.
  echo        Close the open Diffra window first.
  echo.
  pause
  exit /b 1
)
endlocal & exit /b %EXIT_CODE%

:main
set "MAIN_RAN=1"
if not exist "%DEPLOYMENT_CONFIG%" (
  echo [ERROR] deployment_config.bat was not found next to this file.
  pause
  goto :eof
)
call "%DEPLOYMENT_CONFIG%"
if not defined DIFFRA_INSTALL_ROOT set "DIFFRA_INSTALL_ROOT=%INSTALL_ROOT%"
if not defined DIFFRA_CONDA_ROOT (
  echo [ERROR] DIFFRA_CONDA_ROOT is missing from deployment_config.bat.
  pause
  goto :eof
)

set "PATH=%DIFFRA_CONDA_ROOT%;%DIFFRA_CONDA_ROOT%\Scripts;%DIFFRA_CONDA_ROOT%\condabin;%PATH%"
set "CONDARC=%DIFFRA_CONDARC%"
set "DIFRA_GUI_ENV=Ulster_Copper_2"
set "DIFRA_GRPC_ENV=Ulster_Copper_2"
set "DIFRA_SIDECAR_ENV=Ulster_Copper_2_py37"
set "DIFRA_AUTO_UPDATE=0"
set "DIFRA_AUTO_UPDATE_RESET_CONFIG=0"
set "DIFRA_SIDECAR_OWNER_WATCHDOG=0"
set "PYTHONNOUSERSITE=1"
set "XDG_CACHE_HOME=%DIFFRA_INSTALL_ROOT%\runtime-cache"
set "PYTHONPATH=%DIFFRA_INSTALL_ROOT%\runtime-packages;%PYTHONPATH%"
set "DIFRA_CONTAINER_PIP_SPEC=%DIFFRA_CONTAINER_WHEEL%"
set "DIFRA_PROTOCOL_PIP_SPEC=%DIFFRA_PROTOCOL_WHEEL%"
set "DIFRA_XRDANALYSIS_PIP_SPEC=%DIFFRA_XRDANALYSIS_WHEEL%"
set "PY=%DIFFRA_CONDA_ROOT%\envs\Ulster_Copper_2\python.exe"

if exist "%DIFFRA_INSTALL_ROOT%\Update_Diffra.ps1" (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%DIFFRA_INSTALL_ROOT%\Update_Diffra.ps1" -InstallRoot "%DIFFRA_INSTALL_ROOT%"
  if errorlevel 1 (
    echo [ERROR] Could not update or configure Diffra.
    pause
    goto :eof
  )
)
if exist "%DIFFRA_INSTALL_ROOT%\local_overrides\Restore_User_Setups.ps1" (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%DIFFRA_INSTALL_ROOT%\local_overrides\Restore_User_Setups.ps1" -InstallRoot "%DIFFRA_INSTALL_ROOT%"
)
if exist "%DIFFRA_INSTALL_ROOT%\local_overrides\Apply_Local_Overrides.ps1" (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%DIFFRA_INSTALL_ROOT%\local_overrides\Apply_Local_Overrides.ps1" -InstallRoot "%DIFFRA_INSTALL_ROOT%"
)

cd /d "%DIFFRA_INSTALL_ROOT%\app"
call "%DIFFRA_INSTALL_ROOT%\app\src\difra\bin\run_difra.bat" %*
set "EXIT_CODE=%ERRORLEVEL%"

if exist "%PY%" if exist "%DIFFRA_INSTALL_ROOT%\local_overrides\scripts\close_isg250_shutter.py" (
  "%PY%" -u "%DIFFRA_INSTALL_ROOT%\local_overrides\scripts\close_isg250_shutter.py"
)
if not "%EXIT_CODE%"=="0" pause
goto :eof

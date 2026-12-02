@echo off
setlocal
set "ROOT=%~dp0"
set "PY=%ROOT%..\Miniforge3\envs\Ulster_Copper_2\python.exe"
if not exist "%PY%" set "PY=C:\ProgramData\Diffra\Miniforge3\envs\Ulster_Copper_2\python.exe"
if not exist "%PY%" (
  echo [ERROR] Ulster_Copper_2 Python was not found.
  pause
  exit /b 1
)
set "PYTHONNOUSERSITE=1"
set "PYTHONPATH=%ROOT%runtime-packages;%ROOT%app\src;%PYTHONPATH%"
set "PATH=%ROOT%..\Miniforge3\envs\Ulster_Copper_2\Library\bin;%PATH%"
"%PY%" -u "%ROOT%data_viewer.py"
if errorlevel 1 pause
endlocal

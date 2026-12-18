@echo off
title Trade helper - My Signals (REAL trading)
cd /d "%~dp0"
set "PY="
if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"
if not defined PY if exist "%ProgramData%\anaconda3\python.exe" set "PY=%ProgramData%\anaconda3\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\anaconda3\python.exe" set "PY=%LOCALAPPDATA%\anaconda3\python.exe"
if not defined PY where py >nul 2>nul && set "PY=py"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto nopython
"%PY%" -c "import hyperliquid, eth_account" >nul 2>nul
if errorlevel 1 (
  echo Installing the Hyperliquid library ^(one time only^)...
  "%PY%" -m pip install --quiet hyperliquid-python-sdk
)
"%PY%" trade_helper.py
pause
goto :eof
:nopython
echo Python was not found on this computer.
echo Install Python from python.org (tick "Add python.exe to PATH"), then double-click this file again.
pause

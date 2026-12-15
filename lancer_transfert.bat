@echo off
chcp 65001 >nul
title Copie iPhone -> PC
set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
"%PYTHON%" "%~dp0server.py"
pause

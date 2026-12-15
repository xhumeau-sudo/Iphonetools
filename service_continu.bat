@echo off
rem Lance le serveur Copie iPhone et le relance automatiquement s'il s'arrete.
chcp 65001 >nul
title Copie iPhone (service continu)
set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
:boucle
"%PYTHON%" "%~dp0server.py" --no-browser >> "%~dp0server.log" 2>&1
timeout /t 10 /nobreak >nul
goto boucle

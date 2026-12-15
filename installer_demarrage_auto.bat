@echo off
rem Cree une tache planifiee Windows qui demarre Copie iPhone a chaque ouverture de session.
chcp 65001 >nul
schtasks /Create /F /TN "Copie iPhone" /SC ONLOGON /RL LIMITED ^
  /TR "cmd /c start \"\" /min \"%~dp0service_continu.bat\""
if errorlevel 1 (
  echo Echec de la creation de la tache.
) else (
  echo Tache "Copie iPhone" creee. Demarrage immediat...
  schtasks /Run /TN "Copie iPhone"
  echo Application disponible sur http://localhost:8765
)
pause

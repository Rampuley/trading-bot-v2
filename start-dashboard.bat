@echo off
cd /d "%~dp0"
echo Menjalankan Dashboard Dinamis Trading Bot v2 di http://localhost:8080 ...
start "" http://localhost:8080
python dashboard.py
pause

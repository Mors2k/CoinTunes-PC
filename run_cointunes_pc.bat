@echo off
rem CoinTunes PC starten (benoetigt Python 3 mit bleak + cryptography; siehe README.txt)
cd /d "%~dp0"
python app.py
if errorlevel 1 pause

@echo off
rem Build CoinTunesPC.exe (Windows, needs Python 3.10+, internet for pip packages)
cd /d "%~dp0"
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name CoinTunesPC --collect-all cryptography --collect-submodules winrt app.py
pause

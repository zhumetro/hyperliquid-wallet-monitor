@echo off
cd /d %~dp0
py -3.12 -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if not exist data mkdir data
if not exist logs mkdir logs
echo Install complete.
pause

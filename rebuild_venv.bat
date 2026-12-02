if exist .venv rmdir /s /q .venv
call python -m venv .venv
call .venv\Scripts\python.exe -m pip install -r requirements.txt
call .venv\Scripts\python.exe -m pip install pyinstaller
echo Done!
pause

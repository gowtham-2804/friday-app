@echo off
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
python -m pip install -q -r requirements-voice.txt
:loop
python main.py app %*
if %errorlevel%==0 goto done
if %errorlevel%==-1073741510 goto done
echo.
echo FRIDAY crashed (code %errorlevel%). Restarting in 30 seconds. Close this window to stop.
timeout /t 30 /nobreak >nul
goto loop
:done
exit

@echo off
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
:loop
python main.py run
if %errorlevel%==0 goto done
if %errorlevel%==-1073741510 goto done
echo.
echo FRIDAY crashed (code %errorlevel%). Restarting in 30 seconds. Close this window to stop.
timeout /t 30 /nobreak >nul
goto loop
:done
echo.
echo FRIDAY has stopped. Press any key to close this window.
pause >nul

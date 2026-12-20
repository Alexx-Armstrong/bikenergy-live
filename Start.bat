@echo off
setlocal
pushd "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
py -3 -c "import sys;sys.exit(sys.version_info[:2]<(3,9))" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys;sys.exit(sys.version_info[:2]<(3,9))" >nul 2>&1
if not errorlevel 1 goto plain
echo Нужен Python 3.9 или новее. Можно открыть проект в PyCharm и запустить bikenergy.py.
echo Для просмотра демо без Python открой Tablo.html.
pause
goto end
:launcher
py -3 -B bikenergy.py
goto check
:plain
python -B bikenergy.py
:check
if errorlevel 1 pause
:end
popd
endlocal

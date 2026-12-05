@echo off
setlocal
chcp 65001 >nul
where py.exe >nul 2>&1
if errorlevel 1 goto use_python
py -3 "%~dp0receiver.py" %*
goto done
:use_python
python "%~dp0receiver.py" %*
:done
if errorlevel 1 pause

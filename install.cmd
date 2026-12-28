@echo off
setlocal
python -X utf8 "%~dp0install.py" %*
exit /b %errorlevel%

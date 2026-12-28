@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYW=pythonw"
where pythonw >nul 2>nul
if errorlevel 1 set "PYW=D:\Anaconda3\Installer\pythonw.exe"
start "" "%PYW%" "%~dp0app.py"

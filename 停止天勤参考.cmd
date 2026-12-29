@echo off
chcp 65001 >nul
rem 只停止天勤参考页，青序及交易任务保持运行。
cd /d "%~dp0"
".venv\Scripts\python.exe" scripts\native_gui.py stop
if errorlevel 1 pause

@echo off
chcp 65001 >nul
rem 手动打开独立原生参考页，不启动青序策略或实盘连接。
cd /d "%~dp0"
".venv\Scripts\python.exe" scripts\native_gui.py start
if errorlevel 1 pause

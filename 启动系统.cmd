@echo off
chcp 65001 >nul
rem 仅调用本项目环境和对应脚本；关闭网页不等于停止后台任务。
cd /d "%~dp0"
".venv\Scripts\python.exe" scripts\system.py start
if errorlevel 1 pause

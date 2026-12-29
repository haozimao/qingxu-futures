@echo off
chcp 65001 >nul
rem 仅调用本项目环境和对应脚本；关闭网页不等于停止后台任务。
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\request-lan.ps1"
if errorlevel 1 (echo 未完成配置。本机访问不受影响。) else (echo 局域网规则已配置，仅放行本地子网的8765端口。)
pause

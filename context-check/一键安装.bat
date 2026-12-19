@echo off
chcp 65001 >nul
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 install.py
) else (
    python install.py
)

if not %errorlevel%==0 (
    echo.
    echo 启动失败：请确认已安装 Python 3（推荐从 python.org 安装并勾选 Add Python to PATH）。
    pause
)

@echo off
chcp 936 >nul
title 欧布布漫剧工作台 v4
cd /d "%~dp0"

rem 优先用包内 runtime\python，否则用系统 Python 3.12（modules 下字节码为 3.12）
set "PY=%~dp0runtime\python\python.exe"
if not exist "%PY%" set "PY=python"
if exist "%~dp0runtime\ffmpeg\bin" set "PATH=%~dp0runtime\ffmpeg\bin;%PATH%"
set "PYTHONUTF8=1"
set "PYTHONPATH="

echo ============================================
echo   欧布布漫剧工作台 v4
echo   地址: http://127.0.0.1:7879
echo   关闭本窗口即停止服务
echo ============================================
echo.
echo  [提示] 需要 Python 3.12 与 requirements.txt 里的依赖（或用打包好的绿色版）。
echo         若 7879 被占用，服务会自动顺延到下一个端口，以窗口打印为准。
echo.

"%PY%" "%~dp0server.py"
echo.
echo 服务已退出。
pause

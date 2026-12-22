@echo off
chcp 936 >nul
cd /d "%~dp0"
echo 将删除：modules\render_progress.json  config\act_sigs.json  thumb_cache\*
set /p ok=确认？(y/N)
if /i not "%ok%"=="y" exit /b 0
del /q "modules\render_progress.json" 2>nul
del /q "config\act_sigs.json" 2>nul
if exist "thumb_cache" del /q "thumb_cache\*" 2>nul
echo 已清理。
pause

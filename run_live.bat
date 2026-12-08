@echo off
title Media Compositing Pipeline - Live Monitor
cd /d "%~dp0"
echo ========================================================
echo Starting Media Compositing Pipeline - Live Monitor
echo ========================================================
echo Running in standalone terminal. You can minimize this window.
echo.
python main.py live
pause

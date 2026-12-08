@echo off
title Media Compositing Pipeline - Scheduled Harvester
cd /d "%~dp0"
echo ========================================================
echo Starting Media Ingestion Harvester (Hourly Polling)
echo ========================================================
python main.py harvest --interval 3600
pause

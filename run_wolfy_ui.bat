@echo off
title Wolfy UI (8888)
echo Wolfy UI + capture server on http://127.0.0.1:8888/wolfy_ui/
echo (auto-restarts if it exits; close this window to stop it for real)
:loop
.\python_embeded\python.exe wolfy_ui\server.py
if errorlevel 9 (
  echo another instance owns port 8888 - closing this window.
  timeout /t 3 /nobreak >nul
  exit
)
echo server exited (%ERRORLEVEL%) - restarting in 3s...
timeout /t 3 /nobreak >nul
goto loop

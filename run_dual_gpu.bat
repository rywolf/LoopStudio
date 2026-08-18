@echo off
echo Starting ComfyUI on both GPUs + Wolfy Projection Studio UI...
echo   RTX 3090 Ti  - http://127.0.0.1:8188  (video / LTX)
echo   RTX A4000    - http://127.0.0.1:8189  (images / Illustrious)
echo   Wolfy UI     - http://127.0.0.1:8888
start "ComfyUI 3090Ti (8188)" /D "%~dp0" run_nvidia_3090ti.bat
start "ComfyUI A4000 (8189)" /D "%~dp0" run_nvidia_a4000.bat
start "Wolfy UI (8888)" /D "%~dp0" run_wolfy_ui.bat
timeout /t 4 /nobreak >nul
start "" http://127.0.0.1:8888/wolfy_ui/

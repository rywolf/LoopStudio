# Wolfy Projection Loop Studio

A single-page control surface over two local ComfyUI engines for generating,
extending, restyling, upscaling and *performing* projector loop content in a live venue.

- **Video engine** (RTX 3090 Ti, `:8188`) — LTX-2.3 (full + Q6 GGUF), Wan 2.2 hybrid
- **Stills/upscale engine** (RTX A4000, `:8189`) — Illustrious, RealESRGAN
- **Studio + capture server** (`:8888`) — `wolfy_ui/server.py`

## Run

```
run_dual_gpu.bat
```

Starts both engines and the studio, opens `http://127.0.0.1:8888/wolfy_ui/`.
The studio server also auto-starts at login (Startup-folder entry) and self-restarts.

## Layout

```
wolfy_ui/
  index.html        the studio (Create · Animate · Extend · Restyle · Upscale · Show)
  show.html         projector output window (crossfade player, remote-controlled)
  server.py         static server + capture API (NDI / RTSP / RTMP / SRT, push listeners)
  ndi_capture.py    NDI → mp4 capture (cyndilib)
  ndi_preview.py    NDI monitor daemon → live thumbnails
  ndi_send.py       show output engine: the Show playlist out to NDI ("WOLFY SHOW", with audio), a display output, a DeckLink
  bin/ffmpeg.exe    (not tracked — download the gyan.dev essentials build)
ComfyUI/user/default/workflows/   graph-UI versions of the pipelines
```

## DeckLink output

Needs Blackmagic Desktop Video (the driver) and the `comtypes` package in the embedded Python:
`python_embeded\python.exe -m pip install comtypes`, or the Install button in the Show tab's Output block.

## Not in this repo

Models (`ComfyUI/models/**`), rendered clips (`ComfyUI/output/**`), the ComfyUI
install itself, the embedded Python, and `wolfy_ui/bin/ffmpeg.exe`.

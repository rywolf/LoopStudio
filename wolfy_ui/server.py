"""Wolfy UI server: static files + live-stream capture API.

Serves the install root on 127.0.0.1:8888 (UI at /wolfy_ui/, gallery at /ComfyUI/output/wolfy/)
and adds:
  GET  /api/ndi_sources           -> {"sources": [names]}
  POST /api/capture               -> {"url": "...", "seconds": N} => {"ok": true, "filename": "cap_*.mp4"} | {"error": "..."}

URL forms for /api/capture:
  ndi:<source name>     NDI receive (via cyndilib + NDI runtime)
  rtsp://...            RTSP pull (ffmpeg, TCP transport)
  rtmp://...            RTMP pull (ffmpeg)
  srt://...             SRT pull/listen (ffmpeg; append ?mode=listener to receive a push)
  listen                RTMP listener on rtmp://<this-pc>:1935/live/wolfy (push from OBS/console)
  srt-listen            SRT listener on srt://<this-pc>:9000 (push from encoder)
"""
import json
import os
import socket
import struct as _struct
import subprocess
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # install root
UI_DIR = os.path.join(ROOT, "wolfy_ui")
FFMPEG = os.path.join(UI_DIR, "bin", "ffmpeg.exe")
PYTHON = os.path.join(ROOT, "python_embeded", "python.exe")
OUT_DIR = os.path.join(ROOT, "ComfyUI", "output", "wolfy")
PORT = 8888


def capture(url, seconds):
    os.makedirs(OUT_DIR, exist_ok=True)
    fname = "cap_" + time.strftime("%m%d_%H%M%S") + ".mp4"
    out = os.path.join(OUT_DIR, fname)
    seconds = max(2, min(float(seconds), 60))
    timeout = seconds + 60

    if url.lower().startswith("ndi:") or not any(url.lower().startswith(p) for p in ("rtsp://", "rtmp://", "srt://", "listen", "srt-listen")):
        name = url[4:] if url.lower().startswith("ndi:") else url
        cmd = [PYTHON, os.path.join(UI_DIR, "ndi_capture.py"), name, str(seconds), out]
    else:
        common = ["-t", str(seconds), "-vf", "scale='min(1920,iw)':-2",
                  "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                  "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", out]
        if url.lower().startswith("rtsp://"):
            cmd = [FFMPEG, "-y", "-rtsp_transport", "tcp", "-i", url] + common
        elif url.lower().startswith(("rtmp://", "srt://")):
            if "mode=listener" in url.lower():
                timeout = seconds + 120
            cmd = [FFMPEG, "-y", "-i", url] + common
        elif url.lower().startswith("srt-listen"):
            timeout = seconds + 120
            cmd = [FFMPEG, "-y", "-i", "srt://0.0.0.0:9000?mode=listener"] + common
        else:  # rtmp listen
            timeout = seconds + 120
            cmd = [FFMPEG, "-y", "-listen", "1", "-i", "rtmp://0.0.0.0:1935/live/wolfy"] + common

    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": "capture timed out — is the stream reachable?"}
    if p.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 10000:
        tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()[-3:]
        try:
            if os.path.exists(out):
                os.remove(out)
        except OSError:
            pass
        return {"error": " | ".join(tail) or "capture produced no output"}
    return {"ok": True, "filename": fname}


NDI_CONFIG = r"C:\ProgramData\NDI\ndi-config.v1.json"


def get_ndi_ips():
    try:
        cfg = json.load(open(NDI_CONFIG))
        return cfg.get("ndi", {}).get("networks", {}).get("ips", "")
    except Exception:
        return ""


def set_ndi_ips(ips):
    try:
        cfg = json.load(open(NDI_CONFIG))
    except Exception:
        cfg = {"ndi": {}}
    cfg.setdefault("ndi", {}).setdefault("networks", {})["ips"] = ips
    json.dump(cfg, open(NDI_CONFIG, "w"), indent=2)
    return ips


RESOLUME_HOST = "127.0.0.1"
RESOLUME_PORT = 7000   # Resolume OSC input (Preferences > OSC > Incoming port)


def _osc_pad(b):
    """OSC strings are null-terminated and padded to a 4-byte boundary."""
    return b + b"\x00" * (4 - (len(b) % 4))


def _osc_msg(addr, args):
    out = _osc_pad(addr.encode())
    tags = "," + "".join("i" if isinstance(a, int) else "f" if isinstance(a, float) else "s" for a in args)
    out += _osc_pad(tags.encode())
    for a in args:
        if isinstance(a, int):
            out += _struct.pack(">i", a)
        elif isinstance(a, float):
            out += _struct.pack(">f", a)
        else:
            out += _osc_pad(str(a).encode())
    return out


def resolume_osc(addr, args):
    """Fire one OSC message at Resolume. Fire-and-forget UDP."""
    if not addr.startswith("/"):
        raise ValueError("OSC address must start with /")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(_osc_msg(addr, args), (RESOLUME_HOST, RESOLUME_PORT))
    finally:
        s.close()
    return {"ok": True, "addr": addr, "args": args}


PREVIEW_LIST = os.path.join(UI_DIR, "preview_sources.txt")
_preview_proc = None


def ensure_preview_daemon():
    global _preview_proc
    if _preview_proc is not None and _preview_proc.poll() is None:
        return
    _preview_proc = subprocess.Popen([PYTHON, os.path.join(UI_DIR, "ndi_preview.py")],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def get_preview_list():
    try:
        return [l.strip() for l in open(PREVIEW_LIST, encoding="utf-8") if l.strip()]
    except OSError:
        return []


def set_preview_list(names):
    with open(PREVIEW_LIST, "w", encoding="utf-8") as f:
        f.write("\n".join(n.strip() for n in names if n.strip()))
    if names:
        ensure_preview_daemon()
    return get_preview_list()


def scan_video():
    """Broad video-source discovery: NDI + RTSP + ONVIF + RTMP + HTTP cameras.
    Merges the NDI finder's real source names with the multi-protocol IP scan."""
    known = [i.strip() for i in get_ndi_ips().split(",") if i.strip()]
    try:
        p = subprocess.run([PYTHON, os.path.join(UI_DIR, "scan_video.py")] + known,
                           capture_output=True, text=True, timeout=120)
        res = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:
        return {"error": "video scan failed: %s" % e, "sources": [], "ndi": []}
    # feed any NDI hosts found back into the direct-IP list so the finder keeps them
    ndi_hosts = [s["ip"] for s in res.get("sources", []) if "NDI" in s.get("kinds", [])]
    if ndi_hosts and set(ndi_hosts) - set(known):
        set_ndi_ips(",".join(dict.fromkeys(known + ndi_hosts)))
    res["ndi"] = res.pop("ndi_names", [])
    return res


def ndi_sweep():
    """Active subnet sweep for NDI hosts; merges hits into the NDI direct-IP list so the
    finder can see sources that mDNS never announces here. Returns hosts + sources found."""
    known = [i.strip() for i in get_ndi_ips().split(",") if i.strip()]
    try:
        p = subprocess.run([PYTHON, os.path.join(UI_DIR, "ndi_scan.py")] + known,
                           capture_output=True, text=True, timeout=90)
        res = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:
        return {"error": "sweep failed: %s" % e, "hosts": [], "sources": []}
    hits = res.get("hosts", [])
    # Replace, don't accumulate: keep this run's live hosts (auto-prunes DHCP-stale IPs).
    if set(hits) != set(known):
        set_ndi_ips(",".join(hits))
    # re-run discovery now that the finder knows every live host
    res["sources"] = ndi_sources()
    res["ips"] = ",".join(hits)
    return res


def ndi_sources():
    code = (
        "import time,json\n"
        "from cyndilib.finder import Finder\n"
        "f=Finder();f.open()\n"
        "seen=set()\n"
        "t0=time.time()\n"
        "while time.time()-t0<6:\n"
        "    time.sleep(0.5)\n"
        "    seen.update(f.get_source_names())\n"
        "print(json.dumps(sorted(seen)))\n"
        "f.close()\n"
    )
    try:
        p = subprocess.run([PYTHON, "-c", code], capture_output=True, text=True, timeout=20)
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        return []


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        if "/wolfy_ui/preview/" in self.path:
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        if self.path.startswith("/api/scan_video"):
            return self._json(scan_video())
        if self.path.startswith("/api/ndi_sweep"):
            return self._json(ndi_sweep())
        if self.path.startswith("/api/ndi_sources"):
            return self._json({"sources": ndi_sources()})
        if self.path.startswith("/api/ndi_ips"):
            return self._json({"ips": get_ndi_ips()})
        if self.path.startswith("/api/ndi_previews"):
            return self._json({"sources": get_preview_list()})
        return super().do_GET()

    def do_POST(self):
        if self.path.startswith("/api/ndi_previews"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or "{}")
                return self._json({"ok": True, "sources": set_preview_list(list(req.get("sources", [])))})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if self.path.startswith("/api/ndi_ips"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or "{}")
                return self._json({"ok": True, "ips": set_ndi_ips(str(req.get("ips", "")).strip())})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if self.path.startswith("/api/resolume"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or "{}")
                return self._json(resolume_osc(str(req.get("addr", "")), list(req.get("args", []))))
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if self.path.startswith("/api/capture"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or "{}")
                res = capture(str(req.get("url", "")).strip(), req.get("seconds", 5))
            except Exception as e:
                res = {"error": str(e)}
            return self._json(res, 200 if res.get("ok") else 400)
        self.send_error(404)


if __name__ == "__main__":
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print("port %d already in use — another Wolfy UI server is running, exiting." % PORT, flush=True)
        sys.exit(9)
    print("Wolfy UI server on http://127.0.0.1:%d/wolfy_ui/ (root %s)" % (PORT, ROOT), flush=True)
    if get_preview_list():
        ensure_preview_daemon()
    srv.serve_forever()

"""Wolfy UI server: static files + live-stream capture API.

Serves the install root on 127.0.0.1:8888 (UI at /wolfy_ui/, gallery at /ComfyUI/output/wolfy/)
and adds:
  GET  /api/ndi_sources           -> {"sources": [names]}
  POST /api/capture               -> {"url": "...", "seconds": N} => {"ok": true, "filename": "cap_*.mp4"} | {"error": "..."}
  GET  /api/ndi_out               -> show output status ({"running": false} when off)
  POST /api/ndi_out               -> {"cmd": "start", "items": [{name, url, hold}], "fade": s, "size": "1080p", "fps": 30,
                                      "ndi": true, "display": "<display id>" | null, "decklink": "<device name>" | null,
                                      "audio": false, "audio_ref": "smpte"}
                                     {"cmd": "load", ...} | next | prev | hold | goto/sync {"idx": N} | fade | stop
  GET  /api/outputs               -> {"displays": [{id, name, x, y, w, h, primary}],     this PC's display outputs
                                      "decklink": {"devices": [{name, modes}], "error": ""}}  and DeckLink outputs
  POST /api/decklink_install      -> pip-installs comtypes (the one package DeckLink control needs) into python_embeded
  POST /api/restart               -> exits; run_wolfy_ui.bat starts the server again 3 s later (picks up new code)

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
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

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


# ---- Show output (ndi_send.py): the Show playlist out to NDI and/or a display output ----
NDI_OUT_PORT = 8889                       # ndi_send.py control port (localhost only)
NDI_OUT_NAME = "WOLFY SHOW"               # shows up on the network as "<THIS-PC> (WOLFY SHOW)"
NDI_OUT_SIZES = {"720p": (1280, 720), "1080p": (1920, 1080), "4k": (3840, 2160)}
NDI_OUT_FPS = (24, 25, 30, 50, 60)
NDI_OUT_LOG = os.path.join(UI_DIR, "preview", "ndi_send.log")   # preview/ is git-ignored
_ndi_out_proc = None
_displays = (0.0, [])
_decklink = (0.0, {"devices": [], "error": ""})


def _ndi_out_call(obj, timeout=5):
    """One JSON line to the output engine, one JSON line back. Raises OSError when it is not running."""
    with socket.create_connection(("127.0.0.1", NDI_OUT_PORT), timeout=timeout) as s:
        s.sendall((json.dumps(obj) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf or b"{}")


def _ndi_out_status():
    try:
        return _ndi_out_call({"cmd": "status"}, timeout=2)
    except (OSError, ValueError):
        return None


def list_displays(fresh=False):
    """This PC's display outputs (asked from ndi_send.py, which sees them in real pixels). Cached briefly."""
    global _displays
    if not fresh and time.time() - _displays[0] < 5:
        return _displays[1]
    try:
        p = subprocess.run([PYTHON, os.path.join(UI_DIR, "ndi_send.py"), "--list-displays"],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        found = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        found = []
    _displays = (time.time(), found)
    return found


def list_decklink(fresh=False):
    """DeckLink outputs on this PC: {"devices": [{name, modes}], "error": ""}. Cached briefly."""
    global _decklink
    if not fresh and time.time() - _decklink[0] < 5:
        return _decklink[1]
    try:
        p = subprocess.run([PYTHON, os.path.join(UI_DIR, "ndi_send.py"), "--list-decklink"],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        found = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:
        found = {"devices": [], "error": "could not ask for DeckLink devices: %s" % e}
    _decklink = (time.time(), found)
    return found


def decklink_install():
    """Install comtypes, the one package DeckLink control needs, into the embedded Python."""
    try:
        p = subprocess.run([PYTHON, "-m", "pip", "install", "--disable-pip-version-check",
                            "--no-warn-script-location", "comtypes"],
                           capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    except Exception as e:
        return {"error": "pip did not run: %s" % e}
    tail = " | ".join(l.strip() for l in ((p.stdout or "") + (p.stderr or "")).splitlines()[-3:] if l.strip())
    if p.returncode != 0:
        return {"error": "pip failed: " + tail}
    return {"ok": True, "log": tail, "decklink": list_decklink(fresh=True)}


def _clip_path(url):
    """Map a studio clip URL (/ComfyUI/output/wolfy/x.mp4) to a file inside the install root."""
    rel = unquote(urlsplit(str(url)).path).lstrip("/\\")
    full = os.path.realpath(os.path.join(ROOT, rel))
    root = os.path.realpath(ROOT)
    if os.path.commonpath([full, root]) != root or not os.path.isfile(full):
        return None
    return full


def _ndi_out_items(req):
    items = []
    for it in req.get("items") or []:
        if not isinstance(it, dict):
            continue
        path = _clip_path(it.get("url") or "")
        if path:
            items.append({"name": str(it.get("name") or os.path.basename(path)),
                          "path": path, "hold": it.get("hold") or 20})
    return items


def _ndi_out_log_tail():
    try:
        with open(NDI_OUT_LOG, encoding="utf-8", errors="replace") as f:
            return " | ".join(l.strip() for l in f.read().splitlines()[-3:] if l.strip())
    except OSError:
        return ""


def _ndi_out_args(req):
    """The engine's command line for a start request, or an error string."""
    ndi = req.get("ndi", True) is not False
    rect = None
    if req.get("display"):
        disp = next((d for d in list_displays(fresh=True) if d.get("id") == req["display"]), None)
        if disp is None:
            return "that display is not connected any more - pick another one"
        rect = (disp["x"], disp["y"], disp["w"], disp["h"])
    deck = str(req.get("decklink") or "").strip()
    if not ndi and rect is None and not deck:
        return "nothing to send to - turn on NDI, a display or a DeckLink"
    size = str(req.get("size") or "1080p").lower()
    if size == "display" and rect is not None:
        w, h = rect[2] - rect[2] % 2, rect[3] - rect[3] % 2
    else:
        w, h = NDI_OUT_SIZES.get(size, NDI_OUT_SIZES["1080p"])
    try:
        fps = int(req.get("fps") or 30)
    except (TypeError, ValueError):
        fps = 30
    if fps not in NDI_OUT_FPS:
        fps = 30
    args = ["--name", NDI_OUT_NAME, "--w", str(w), "--h", str(h), "--fps", str(fps), "--port", str(NDI_OUT_PORT)]
    if not ndi:
        args.append("--no-ndi")
    elif req.get("audio"):
        args += ["--audio", "--audio-ref", "raw" if req.get("audio_ref") == "raw" else "smpte"]
    if rect is not None:
        args.append("--display-rect=" + ",".join(str(v) for v in rect))   # one token: x or y can be negative
    if deck:
        args.append("--decklink=" + deck)
    return args


def _ndi_out_spawn(args):
    global _ndi_out_proc
    os.makedirs(os.path.dirname(NDI_OUT_LOG), exist_ok=True)
    for attempt in range(2):
        with open(NDI_OUT_LOG, "w", encoding="utf-8") as logf:
            _ndi_out_proc = subprocess.Popen([PYTHON, "-u", os.path.join(UI_DIR, "ndi_send.py")] + args,
                                             stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        deadline = time.time() + 20
        while time.time() < deadline:
            if _ndi_out_status():
                return None
            if _ndi_out_proc.poll() is not None:
                break
            time.sleep(0.25)
        if _ndi_out_proc.poll() is None:
            _ndi_out_proc.kill()
            return "the output engine did not come up: " + (_ndi_out_log_tail() or "no output")
        if _ndi_out_proc.returncode != 9:
            break
        time.sleep(1.5)                   # port still held by the one we just stopped; once more
    return "the output engine exited: " + (_ndi_out_log_tail() or "code %s" % _ndi_out_proc.returncode)


def ndi_out(req):
    cmd = str(req.get("cmd") or "status")
    st = _ndi_out_status()
    if cmd == "status":
        return st or {"ok": True, "running": False}
    if cmd == "stop":
        if st:
            try:
                _ndi_out_call({"cmd": "stop"})
            except (OSError, ValueError):
                pass
        return {"ok": True, "running": False}
    if cmd == "start":
        items = _ndi_out_items(req)
        if not items:
            return {"error": "playlist is empty (or its clips are gone) - add loops first"}
        args = _ndi_out_args(req)
        if isinstance(args, str):
            return {"error": args}
        fresh = st is None
        if st and st.get("args") != args:
            try:                          # different outputs, size or rate: the engine has to be rebuilt
                _ndi_out_call({"cmd": "stop"})
            except (OSError, ValueError):
                pass
            deadline = time.time() + 6
            while time.time() < deadline and _ndi_out_status():
                time.sleep(0.2)
            fresh = True
        if fresh:
            err = _ndi_out_spawn(args)
            if err:
                return {"error": err}
        load = {"cmd": "load", "items": items, "fade": req.get("fade", 1.5)}
        if fresh:
            load["play"] = 0
        return _ndi_out_call(load)
    if st is None:
        return {"ok": True, "running": False}
    if cmd == "load":
        return _ndi_out_call({"cmd": "load", "items": _ndi_out_items(req), "fade": req.get("fade", 1.5)})
    fwd = {"cmd": cmd}
    for k in ("idx", "held", "fade"):
        if req.get(k) is not None:
            fwd[k] = req[k]
    return _ndi_out_call(fwd)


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
        if self.path.startswith("/api/ndi_out"):
            return self._json(ndi_out({"cmd": "status"}))
        if self.path.startswith("/api/outputs"):
            fresh = "fresh=1" in self.path
            return self._json({"displays": list_displays(fresh), "decklink": list_decklink(fresh)})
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
        if self.path.startswith("/api/restart"):
            # JSON only: a plain form post from some other web page cannot trigger this
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._json({"error": "send application/json"}, 400)
            self._json({"ok": True, "restarting": True})
            threading.Timer(0.3, lambda: os._exit(3)).start()   # the .bat loop brings it back up
            return
        if self.path.startswith("/api/decklink_install"):
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._json({"error": "send application/json"}, 400)
            res = decklink_install()
            return self._json(res, 400 if res.get("error") else 200)
        if self.path.startswith("/api/ndi_out"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                res = ndi_out(json.loads(self.rfile.read(n) or "{}"))
            except Exception as e:
                res = {"error": str(e)}
            return self._json(res, 400 if res.get("error") else 200)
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


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second copy bind the same port, so two servers ran side by side
    # and the "already in use" exit below never fired. Without it the port is a real single-instance lock.
    allow_reuse_address = os.name != "nt"


if __name__ == "__main__":
    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print("port %d already in use — another Wolfy UI server is running, exiting." % PORT, flush=True)
        sys.exit(9)
    print("Wolfy UI server on http://127.0.0.1:%d/wolfy_ui/ (root %s)" % (PORT, ROOT), flush=True)
    if get_preview_list():
        ensure_preview_daemon()
    srv.serve_forever()

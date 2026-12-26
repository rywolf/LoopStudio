"""Show output engine: plays the Show playlist out of this PC.

Server-side twin of show.html. Each clip is decoded by ffmpeg (looped forever, letterboxed onto a
fixed canvas), crossfaded into the next one, and sent to any mix of outputs:

  * NDI      - the source "WOLFY SHOW" on the network (cyndilib), with the clips' audio if asked
  * Display  - a borderless full-screen window on one graphics-card output (Windows, plain GDI)
  * DeckLink - a Blackmagic DeckLink / UltraStudio output (Windows, Desktop Video driver + comtypes)

No browser window is needed; the studio's Show tab drives it through server.py (/api/ndi_out).

  python ndi_send.py [--name "WOLFY SHOW"] [--w 1920 --h 1080 --fps 30] [--port 8889]
                     [--no-ndi] [--audio] [--audio-ref smpte|raw] [--display-rect=X,Y,W,H]
                     [--decklink="DeckLink Mini Monitor 4K"]
  python ndi_send.py --list-displays        -> JSON list of this PC's display outputs
  python ndi_send.py --list-decklink        -> JSON {"devices": [{name, modes}], "error": ""}

Control: one JSON object per line over TCP on 127.0.0.1:<port>, one JSON line back
(always the current status):
  {"cmd": "load", "items": [{"name": "...", "path": "C:/.../x.mp4", "hold": 20}], "fade": 1.5, "play": 0}
  {"cmd": "next"} {"cmd": "prev"} {"cmd": "goto", "idx": 2}
  {"cmd": "hold"} {"cmd": "hold", "held": true} {"cmd": "fade", "fade": 3}
  {"cmd": "sync", "idx": 2, "held": false}   follow a player window (suspends our own auto-advance for 6 s)
  {"cmd": "status"} {"cmd": "stop"}
Only one instance can run: the control port doubles as the lock (exit code 9 if taken).
"""
import argparse
import collections
import json
import os
import queue
import re
import socketserver
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
FFMPEG = os.path.join(HERE, "bin", "ffmpeg.exe")
if not os.path.exists(FFMPEG):
    FFMPEG = "ffmpeg"
READY_TIMEOUT = 8.0      # seconds a clip gets to deliver its first frame
RATE = 48000             # audio sample rate on the wire
IS_WIN = os.name == "nt"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- display outputs (Windows)
def _dpi_aware():
    """Work in real pixels, so a window can cover a monitor exactly whatever its scaling is."""
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))   # per-monitor v2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def list_displays():
    """Every display output of this PC: [{id, name, x, y, w, h, primary}] in real pixels."""
    if not IS_WIN:
        return []
    import ctypes
    from ctypes import wintypes
    _dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

    class DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32),
                    ("DeviceString", wintypes.WCHAR * 128), ("StateFlags", wintypes.DWORD),
                    ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]

    ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE,
                                  ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    user32.EnumDisplayMonitors.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ENUMPROC, wintypes.LPARAM]
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFOEXW)]
    user32.EnumDisplayDevicesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                           ctypes.POINTER(DISPLAY_DEVICEW), wintypes.DWORD]
    out = []

    def cb(hmon, _hdc, _rect, _lp):
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            model = ""
            dd = DISPLAY_DEVICEW()
            dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
            if user32.EnumDisplayDevicesW(mi.szDevice, 0, ctypes.byref(dd), 0):
                model = dd.DeviceString
            out.append({"id": mi.szDevice, "model": model, "x": r.left, "y": r.top,
                        "w": r.right - r.left, "h": r.bottom - r.top, "primary": bool(mi.dwFlags & 1)})
        return True

    user32.EnumDisplayMonitors(None, None, ENUMPROC(cb), 0)
    out.sort(key=lambda d: (not d["primary"], d["x"], d["y"]))
    for d in out:
        tag = re.sub(r"^\W+", "", d["id"]).replace("DISPLAY", "Display ")
        model = "" if not d["model"] or "generic" in d["model"].lower() else " " + d["model"]
        d["name"] = "%s%s · %dx%d%s" % (tag, model, d["w"], d["h"], " (main)" if d["primary"] else "")
    return out


class DisplayWindow:
    """A borderless, always-on-top window covering one monitor. Frames (bgr0) are blitted with GDI.
    Double-click it to close it; the other outputs keep running."""

    def __init__(self, rect, w, h):
        self.rect, self.w, self.h = rect, w, h
        self.hwnd = None
        self.error = ""
        self.blits = 0
        self.probe_ok = None
        self.closed = False
        self._bars_at = 0.0
        self._ready = threading.Event()
        threading.Thread(target=self._pump, daemon=True).start()
        self._ready.wait(5)
        if self.hwnd is None and not self.error:
            self.error = "display window did not open"

    def _pump(self):
        try:
            import ctypes
            from ctypes import wintypes
            LRESULT = ctypes.c_ssize_t
            self.ct = ctypes
            u = self.u = ctypes.WinDLL("user32", use_last_error=True)
            g = self.g = ctypes.WinDLL("gdi32", use_last_error=True)
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                            ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HANDLE),
                            ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE),
                            ("hbrBackground", wintypes.HANDLE), ("lpszMenuName", wintypes.LPCWSTR),
                            ("lpszClassName", wintypes.LPCWSTR)]

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                            ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                            ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                            ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                            ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

            u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u.DefWindowProcW.restype = LRESULT
            u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                          ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                          wintypes.HWND, wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p]
            u.CreateWindowExW.restype = wintypes.HWND
            u.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
            u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            u.DestroyWindow.argtypes = [wintypes.HWND]
            u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            u.DispatchMessageW.restype = LRESULT
            u.ValidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
            u.SetCursor.argtypes = [wintypes.HANDLE]
            u.SetCursor.restype = wintypes.HANDLE
            u.GetDC.argtypes = [wintypes.HWND]
            u.GetDC.restype = wintypes.HANDLE
            u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HANDLE]
            u.PostQuitMessage.argtypes = [ctypes.c_int]
            k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            k.GetModuleHandleW.restype = wintypes.HANDLE
            g.StretchDIBits.argtypes = [wintypes.HANDLE] + [ctypes.c_int] * 8 + [
                ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.DWORD]
            g.SetStretchBltMode.argtypes = [wintypes.HANDLE, ctypes.c_int]
            g.PatBlt.argtypes = [wintypes.HANDLE] + [ctypes.c_int] * 4 + [wintypes.DWORD]
            g.GetPixel.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_int]
            g.GetPixel.restype = wintypes.DWORD
            g.SetBrushOrgEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]

            def wndproc(hwnd, msg, wp, lp):
                if msg == 0x0020:                       # WM_SETCURSOR: no pointer over the output
                    u.SetCursor(None)
                    return 1
                if msg == 0x0014:                       # WM_ERASEBKGND: we paint every pixel ourselves
                    return 1
                if msg == 0x000F:                       # WM_PAINT
                    u.ValidateRect(hwnd, None)
                    return 0
                if msg == 0x0203:                       # WM_LBUTTONDBLCLK: operator escape hatch
                    self.closed = True
                    u.DestroyWindow(hwnd)
                    return 0
                if msg == 0x0002:                       # WM_DESTROY
                    self.closed = True
                    u.PostQuitMessage(0)
                    return 0
                return u.DefWindowProcW(hwnd, msg, wp, lp)

            self._proc = WNDPROC(wndproc)               # keep the callback alive
            hinst = k.GetModuleHandleW(None)
            cls = WNDCLASSW()
            cls.style = 0x0008                          # CS_DBLCLKS
            cls.lpfnWndProc = self._proc
            cls.hInstance = hinst
            cls.lpszClassName = "WolfyShowOutput"
            u.RegisterClassW(ctypes.byref(cls))
            x, y, mw, mh = self.rect
            # topmost + tool window (no taskbar button) + never takes focus from the operator
            hwnd = u.CreateWindowExW(0x00000008 | 0x00000080 | 0x08000000, "WolfyShowOutput", "WOLFY SHOW",
                                     0x80000000, x, y, mw, mh, None, None, hinst, None)
            if not hwnd:
                self.error = "CreateWindowEx failed (error %d)" % ctypes.get_last_error()
                self._ready.set()
                return
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth, bmi.biHeight = self.w, -self.h          # top-down rows
            bmi.biPlanes, bmi.biBitCount = 1, 32
            self._bmi = bmi
            # fit the canvas inside the monitor, keeping its shape
            s = min(mw / self.w, mh / self.h)
            dw, dh = int(round(self.w * s)), int(round(self.h * s))
            self._dst = ((mw - dw) // 2, (mh - dh) // 2, dw, dh)
            u.ShowWindow(hwnd, 4)                       # SW_SHOWNOACTIVATE
            self.hwnd = hwnd
            self._ready.set()
            msg = wintypes.MSG()
            while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        except Exception as e:
            self.error = "display output: %s" % e
        self.closed = True
        self.hwnd = None
        self._ready.set()

    def show(self, frame, now):
        """Blit one bgr0 frame. Called from the player thread."""
        hwnd = self.hwnd
        if self.closed or not hwnd:
            return
        try:
            u, g = self.u, self.g
            hdc = u.GetDC(hwnd)
            if not hdc:
                return
            x, y, mw, mh = self.rect
            dx, dy, dw, dh = self._dst
            if now - self._bars_at > 1.0 and (dw, dh) != (mw, mh):
                self._bars_at = now
                if dx:
                    g.PatBlt(hdc, 0, 0, dx, mh, 0x00000042)                      # BLACKNESS
                    g.PatBlt(hdc, dx + dw, 0, mw - dx - dw, mh, 0x00000042)
                if dy:
                    g.PatBlt(hdc, 0, 0, mw, dy, 0x00000042)
                    g.PatBlt(hdc, 0, dy + dh, mw, mh - dy - dh, 0x00000042)
            if (dw, dh) != (self.w, self.h):
                if dw % self.w == 0 and dh % self.h == 0:
                    g.SetStretchBltMode(hdc, 3)                                  # COLORONCOLOR: exact 2x, 3x, fast
                else:
                    g.SetStretchBltMode(hdc, 4)                                  # HALFTONE: smooth, slower
                    g.SetBrushOrgEx(hdc, 0, 0, None)
            g.StretchDIBits(hdc, dx, dy, dw, dh, 0, 0, self.w, self.h,
                            frame.ctypes.data, self.ct.byref(self._bmi), 0, 0x00CC0020)   # SRCCOPY
            self.blits += 1
            if self.blits % 60 == 30 and (dw, dh) == (self.w, self.h):
                # read one pixel back off the window to prove the picture really landed
                px, py = self.w // 2, self.h // 2
                c = g.GetPixel(hdc, dx + px, dy + py)
                o = (py * self.w + px) * 4
                want = (int(frame[o + 2]), int(frame[o + 1]), int(frame[o]))
                got = (c & 255, (c >> 8) & 255, (c >> 16) & 255)
                self.probe_ok = c != 0xFFFFFFFF and all(abs(a - b) <= 3 for a, b in zip(want, got))
            u.ReleaseDC(hwnd, hdc)
        except Exception as e:
            self.error = "display output: %s" % e
            self.closed = True

    def close(self):
        hwnd = self.hwnd
        if hwnd and not self.closed:
            try:
                self.u.PostMessageW(hwnd, 0x0010, 0, 0)        # WM_CLOSE
            except Exception:
                pass

    def status(self):
        return {"rect": list(self.rect), "open": bool(self.hwnd) and not self.closed, "frames": self.blits,
                "picture_ok": self.probe_ok, "error": self.error}


# ---------------------------------------------------------------- DeckLink outputs (Windows)
NEEDS_COMTYPES = "needs-comtypes"        # list_decklink() error code the studio turns into an Install button


def _decklink_api():
    """Blackmagic's DeckLink API as a comtypes module. Raises RuntimeError with a plain reason."""
    if not IS_WIN:
        raise RuntimeError("DeckLink output needs Windows")
    sys.coinit_flags = 0                 # multi-threaded COM, before comtypes initialises it
    try:
        import comtypes.client
    except ImportError:
        raise RuntimeError(NEEDS_COMTYPES)
    # the type library ships inside the Desktop Video driver's DLL
    tried = []
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), r"C:\Program Files"):
        if not base:
            continue
        dll = os.path.join(base, "Blackmagic Design", "Blackmagic Desktop Video", "DeckLinkAPI64.dll")
        if dll in tried:
            continue
        tried.append(dll)
        if os.path.exists(dll):
            try:
                return comtypes.client.GetModule(dll)
            except Exception as e:
                raise RuntimeError("could not read the DeckLink API (%s)" % e)
    # not in the usual place: look the type library up in the registry
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "TypeLib") as root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                libid = winreg.EnumKey(root, i)
                try:
                    with winreg.OpenKey(root, libid) as lib:
                        for j in range(winreg.QueryInfoKey(lib)[0]):
                            ver = winreg.EnumKey(lib, j)
                            if "decklink" in str(winreg.QueryValue(lib, ver)).lower():
                                major, _, minor = ver.partition(".")
                                return comtypes.client.GetModule((libid, int(major, 16), int(minor or "0", 16)))
                except OSError:
                    continue
    except Exception:
        pass
    raise RuntimeError("Blackmagic Desktop Video is not installed on this PC")


def _decklink_outputs(api):
    """[(name, IDeckLinkOutput)] for every attached device that can play out."""
    import comtypes.client
    found, seen = [], {}
    it = comtypes.client.CreateObject(api.CDeckLinkIterator, interface=api.IDeckLinkIterator)
    while True:
        try:
            dev = it.Next()
        except Exception:
            break
        if not dev:
            break
        try:
            name = str(dev.GetDisplayName())
            out = dev.QueryInterface(api.IDeckLinkOutput)
        except Exception:
            continue                         # capture-only device
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            name = "%s (%d)" % (name, seen[name])
        found.append((name, out))
    return found


def _decklink_modes(api, out):
    """Progressive modes of an output: [(mode id, w, h, frames per second, name)]."""
    prog = getattr(api, "bmdProgressiveFrame", 0x70726F67)
    modes = []
    it = out.GetDisplayModeIterator()
    while True:
        try:
            m = it.Next()
        except Exception:
            break
        if not m:
            break
        try:
            if m.GetFieldDominance() != prog:
                continue
            dur, scale = m.GetFrameRate()
            modes.append((m.GetDisplayMode(), int(m.GetWidth()), int(m.GetHeight()), scale / float(dur),
                          str(m.GetName())))
        except Exception:
            continue
    return modes


def list_decklink():
    """{"devices": [{"name", "modes": ["1920x1080@30", ...]}], "error": ""} for this PC."""
    try:
        api = _decklink_api()
        devices = []
        for name, out in _decklink_outputs(api):
            modes = sorted({"%dx%d@%s" % (w, h, ("%.2f" % fps).rstrip("0").rstrip("."))
                            for _id, w, h, fps, _n in _decklink_modes(api, out)})
            devices.append({"name": name, "modes": modes})
        return {"devices": devices, "error": ""}
    except Exception as e:
        return {"devices": [], "error": str(e)}


class DeckLinkOut:
    """Plays the picture out of one DeckLink output. All the COM work stays on its own thread; the
    player only hands over the newest frame, so a slow or missing card can never stall the other outputs."""

    def __init__(self, name, w, h, fps, pix):
        self.name, self.w, self.h, self.fps, self.pix = name, w, h, fps, pix
        self.error = ""
        self.mode = ""
        self.frames = 0
        self.closed = False
        self._stop = False
        self._seq = 0
        self._buf = np.zeros(w * h * (4 if pix == "bgr0" else 2), dtype=np.uint8)
        self._cv = threading.Condition()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(20)
        if not self._ready.is_set():
            self.error = "DeckLink did not answer"

    def show(self, frame):
        if self.closed:
            return
        with self._cv:
            np.copyto(self._buf, frame)          # the player reuses its buffers; keep our own copy
            self._seq += 1
            self._cv.notify()

    def _run(self):
        out = None
        try:
            import ctypes
            api = _decklink_api()
            import comtypes
            try:
                comtypes.CoInitializeEx(0)       # this thread, multi-threaded
            except Exception:
                pass
            outs = _decklink_outputs(api)
            out = next((o for n, o in outs if n == self.name), None)
            if out is None:
                raise RuntimeError("DeckLink %r is not attached (found: %s)"
                                   % (self.name, ", ".join(n for n, _ in outs) or "none"))
            modes = [m for m in _decklink_modes(api, out) if (m[1], m[2]) == (self.w, self.h)]
            best = min(modes, key=lambda m: abs(m[3] - self.fps), default=None)
            if best is None or abs(best[3] - self.fps) > 0.1:
                raise RuntimeError("this DeckLink has no %dx%d @ %d mode - pick another size or frame rate"
                                   % (self.w, self.h, self.fps))
            self.mode = best[4]
            if self.pix == "bgr0":
                fmt, row = getattr(api, "bmdFormat8BitBGRA", 0x42475241), self.w * 4
            else:
                fmt, row = getattr(api, "bmdFormat8BitYUV", 0x32767579), self.w * 2
            out.EnableVideoOutput(best[0], getattr(api, "bmdVideoOutputFlagDefault", 0))
            frame = out.CreateVideoFrame(self.w, self.h, row, fmt, getattr(api, "bmdFrameFlagDefault", 0))
            # newer drivers moved the pixel pointer onto a separate buffer interface
            vbuf, write = None, getattr(api, "bmdBufferAccessWrite", 2)
            if not hasattr(frame, "GetBytes"):
                vbuf = frame.QueryInterface(api.IDeckLinkVideoBuffer)
            n = self._buf.size
            self._ready.set()
            last = 0
            while not self._stop:
                with self._cv:
                    if self._seq == last:
                        self._cv.wait(0.5)
                    if self._seq == last:
                        continue
                    last = self._seq
                    if vbuf is not None:
                        vbuf.StartAccess(write)
                        ptr = vbuf.GetBytes()
                    else:
                        ptr = frame.GetBytes()
                    ctypes.memmove(getattr(ptr, "value", ptr), self._buf.ctypes.data, n)
                    if vbuf is not None:
                        vbuf.EndAccess(write)
                out.DisplayVideoFrameSync(frame)
                self.frames += 1
        except Exception as e:
            msg = str(e)
            self.error = ("DeckLink output: " + msg) if "DeckLink" not in msg else msg
            log(self.error)
        try:
            if out is not None:
                out.DisableVideoOutput()
        except Exception:
            pass
        self.closed = True
        self._ready.set()

    def close(self):
        self._stop = True
        with self._cv:
            self._cv.notify()
        self._thread.join(3)

    def status(self):
        return {"name": self.name, "mode": self.mode, "open": not self.closed, "frames": self.frames,
                "error": self.error}


# ---------------------------------------------------------------- clips
_probe_cache = {}


def probe(path):
    """(video seconds, has audio) for a clip, from one fast packet-copy pass. (None, False) if unknown.
    The length is exact (packet timestamps), because the looped sound is cut to it."""
    try:
        key = (path, os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        return None, False
    if key in _probe_cache:
        return _probe_cache[key]
    dur, has_audio = None, False
    try:
        p = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-i", path, "-map", "0:v:0", "-c", "copy",
                            "-f", "framecrc", "-"], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        has_audio = bool(re.search(r"Stream #0:\d+.*: Audio:", p.stderr.decode("utf-8", "replace")))
        tb, lo, hi = None, None, None
        for line in p.stdout.decode("ascii", "replace").splitlines():
            if line.startswith("#tb 0:"):
                num, den = line.split(":", 1)[1].strip().split("/")
                tb = int(num) / int(den)
            elif line and line[0] != "#":
                f = [v.strip() for v in line.split(",")]       # stream, dts, pts, duration, size, crc
                pts, d = int(f[2]), int(f[3])
                lo = pts if lo is None else min(lo, pts)
                hi = pts + d if hi is None else max(hi, pts + d)
        if tb and lo is not None and hi > lo:
            dur = (hi - lo) * tb
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    if len(_probe_cache) > 500:
        _probe_cache.clear()
    _probe_cache[key] = (dur, has_audio)
    return dur, has_audio


class Pipe:
    """One ffmpeg process writing fixed-size raw chunks to stdout, read on a thread into a small queue."""

    def __init__(self, cmd, nbytes, depth, convert):
        self.nbytes, self.convert = nbytes, convert
        self.q = queue.Queue(maxsize=depth)          # the full queue paces ffmpeg to our clock
        self.dead = False
        self.eof = False
        self.err = collections.deque(maxlen=4)
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         stdin=subprocess.DEVNULL, bufsize=0)
        except OSError as e:
            self.proc = None
            self.eof = True
            self.err.append(str(e))
            return
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain_err, daemon=True).start()

    def _read(self):
        f, n = self.proc.stdout, self.nbytes
        try:
            while not self.dead:
                buf = bytearray(n)                 # writable: cyndilib wants a non-const buffer
                view = memoryview(buf)
                got = 0
                while got < n:
                    r = f.readinto(view[got:])
                    if not r:
                        break
                    got += r
                if got < n:
                    break
                item = self.convert(buf)
                while not self.dead:
                    try:
                        self.q.put(item, timeout=0.25)
                        break
                    except queue.Full:
                        pass
        except (OSError, ValueError):
            pass
        self.eof = True

    def _drain_err(self):
        try:
            for line in self.proc.stderr:
                line = line.decode("utf-8", "replace").strip()
                if line:
                    self.err.append(line)
        except (OSError, ValueError):
            pass

    def close(self):
        self.dead = True
        if self.proc is not None:
            try:
                self.proc.kill()
            except OSError:
                pass
            for p in (self.proc.stdout, self.proc.stderr):
                try:
                    p.close()
                except (OSError, ValueError):
                    pass
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass


class Clip:
    """One looping clip: raw video frames at the output size/rate, plus its audio when asked."""

    def __init__(self, path, w, h, fps, pix, audio):
        self.path = path
        self.last = None
        self.spf = RATE // fps                       # audio samples per video frame
        self.silence = np.zeros((2, self.spf), dtype=np.float32)
        self.last_audio = self.silence
        bpp = 4 if pix == "bgr0" else 2
        if pix == "bgr0":
            fmt = ":in_color_matrix=bt709"            # clips are Rec.709; say so for the RGB conversion
        elif w > 1920 or h > 1080:
            fmt = ":in_color_matrix=bt709:out_color_matrix=bt2020"   # NDI reads UYVY above HD as Rec.2020
        else:
            fmt = ""
        vf = ("fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bicubic%s,"
              "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=%s" % (fps, w, h, fmt, w, h, pix))
        head = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        self.v = Pipe(head + ["-stream_loop", "-1", "-i", path, "-an", "-sn", "-vf", vf,
                              "-f", "rawvideo", "-pix_fmt", pix, "pipe:1"],
                      w * h * bpp, 2, lambda b: np.frombuffer(b, dtype=np.uint8))
        self.a = None
        self.a_pending = bool(audio)                 # the probe runs off the player thread
        self.has_audio = None                        # True / False once the clip has been probed
        self.closed = False
        if audio:
            threading.Thread(target=self._open_audio, args=(head,), daemon=True).start()

    def _open_audio(self, head):
        dur, has_audio = probe(self.path)
        self.has_audio = bool(has_audio and dur and dur > 0.05)
        if self.has_audio and not self.closed:
            # the sound is cut or padded to exactly the picture's length, then looped from memory,
            # so the two stay locked however many times the clip goes round
            n = int(round(dur * RATE))
            af = ("aresample=%d,aformat=sample_fmts=flt:channel_layouts=stereo,apad=whole_len=%d,"
                  "atrim=end_sample=%d,aloop=loop=-1:size=%d,asetpts=N/SR/TB" % (RATE, n, n, n))
            spf = self.spf
            a = Pipe(head + ["-i", self.path, "-vn", "-sn", "-af", af, "-ac", "2", "-f", "f32le", "pipe:1"],
                     spf * 2 * 4, 8,
                     lambda b: np.ascontiguousarray(np.frombuffer(b, dtype=np.float32).reshape(spf, 2).T))
            self.a = a
            if self.closed:                          # closed while we were probing
                a.close()
        self.a_pending = False

    @property
    def err(self):
        return list(self.v.err) + (list(self.a.err) if self.a is not None else [])

    def _audio_ok(self):
        if self.a_pending:
            return False
        return self.a is None or self.a.eof or not self.a.q.empty()

    @property
    def ready(self):
        return self.last is not None or (not self.v.q.empty() and self._audio_ok())

    @property
    def failed(self):
        return self.v.eof and self.last is None and self.v.q.empty()

    def frame(self):
        """(video, audio) for this tick. Never blocks: with nothing new decoded it repeats the last
        picture over silence. Picture and sound are only ever taken together, so they cannot slip."""
        if not self.v.q.empty() and self._audio_ok():
            try:
                self.last = self.v.q.get_nowait()
            except queue.Empty:
                return self.last, self.silence
            if self.a is not None:
                try:
                    self.last_audio = self.a.q.get_nowait()
                except queue.Empty:
                    self.last_audio = self.silence
            return self.last, self.last_audio
        return self.last, self.silence

    def close(self):
        self.closed = True
        self.v.close()
        if self.a is not None:
            self.a.close()


# ---------------------------------------------------------------- the player
class Player:
    def __init__(self, sender, w, h, fps, name, pix, audio, display, decklink, argv):
        self.sender, self.display, self.decklink = sender, display, decklink
        self.w, self.h, self.fps, self.name, self.pix, self.audio = w, h, fps, name, pix, audio
        self.argv = argv
        n = w * h * (4 if pix == "bgr0" else 2)
        self.black = np.zeros(n, dtype=np.uint8)
        if pix != "bgr0":
            self.black[0::2] = 128            # U / V
            self.black[1::2] = 16             # Y
        self.spf = RATE // fps
        self.silence = np.zeros((2, self.spf), dtype=np.float32)
        self._amix = np.empty((2, self.spf), dtype=np.float32)
        self._mix = np.empty(n, dtype=np.uint8)
        # crossfades are blended in cache-sized slices on a few threads (numpy drops the GIL)
        step = 1 << 19
        self._slices = [slice(i, min(i + step, n)) for i in range(0, n, step)]
        self._tmp = threading.local()
        self._pool = ThreadPoolExecutor(max_workers=max(1, min(8, (os.cpu_count() or 2) - 1)))
        self.items, self.fade = [], 1.5
        self.idx = -1
        self.cur = None                   # Clip on air
        self.inc = None                   # Clip coming in
        self.inc_since = 0.0
        self.fade_t0 = None
        self.held = False
        self.advance_at = None
        self.follow_until = 0.0           # while a player window leads, we follow it (no own auto-advance)
        self.fails = 0
        self.error = ""
        self.conns = 0
        self.frames = 0
        self.rate = 0.0                   # frames really sent in the last second
        self._rate_mark = (time.monotonic(), 0)
        self.running = True
        self.cmds = queue.Queue()

    # ---- thread-safe entry point for the control server ----
    def request(self, req):
        if not isinstance(req, dict):
            return {"error": "expected a JSON object"}
        if req.get("cmd", "status") == "status":
            return self.status()
        ev, box = threading.Event(), {}
        self.cmds.put((req, ev, box))
        ev.wait(3)
        return box.get("resp") or self.status()

    def status(self):
        it = self.items[self.idx] if 0 <= self.idx < len(self.items) else {}
        return {"ok": True, "running": self.running, "source": self.name, "args": self.argv,
                "ndi": self.sender is not None, "audio": self.audio,
                "clip_audio": self.cur.has_audio if (self.audio and self.cur is not None) else None,
                "display": self.display.status() if self.display is not None else None,
                "decklink": self.decklink.status() if self.decklink is not None else None,
                "w": self.w, "h": self.h, "fps": self.fps, "fade": self.fade,
                "idx": self.idx, "total": len(self.items), "name": it.get("name", ""),
                "held": self.held, "connections": self.conns, "error": self.error,
                "frames": self.frames, "rate": round(self.rate, 1), "t": int(time.time() * 1000)}

    # ---- playback (main thread only) ----
    def hold_secs(self):
        it = self.items[self.idx] if 0 <= self.idx < len(self.items) else {}
        try:
            return max(3.0, float(it.get("hold") or 20))
        except (TypeError, ValueError):
            return 20.0

    def play(self, i):
        if not self.items:
            return
        if self.inc is not None:
            if self.fade_t0 is not None:          # mid-fade: land it, then leave from there
                if self.cur is not None:
                    self.cur.close()
                self.cur = self.inc
            else:
                self.inc.close()
        self.idx = i % len(self.items)
        self.inc = Clip(self.items[self.idx]["path"], self.w, self.h, self.fps, self.pix, self.audio)
        self.inc_since = time.monotonic()
        self.fade_t0 = None
        self.advance_at = None
        log("play", self.idx + 1, "/", len(self.items), self.items[self.idx].get("name", ""))

    def blackout(self):
        for c in (self.cur, self.inc):
            if c is not None:
                c.close()
        self.cur = self.inc = None
        self.idx, self.fade_t0, self.advance_at = -1, None, None

    def apply(self, req):
        cmd = str(req.get("cmd", ""))
        if cmd == "load":
            items = [it for it in (req.get("items") or []) if isinstance(it, dict) and it.get("path")]
            on_air = self.items[self.idx]["path"] if 0 <= self.idx < len(self.items) else None
            self.items = items
            if "fade" in req:
                self.set_fade(req.get("fade"))
            if not items:
                self.blackout()
            elif req.get("play") is not None:
                self.play(int(req["play"]))
            else:
                paths = [it["path"] for it in items]
                if 0 <= self.idx < len(paths) and paths[self.idx] == on_air:
                    pass                                # same clip, same slot: nothing to do
                elif on_air in paths:
                    self.idx = paths.index(on_air)      # same clip keeps playing, new position
                else:
                    self.play(min(max(self.idx, 0), len(items) - 1))
        elif cmd == "next":
            self.play(self.idx + 1)
        elif cmd == "prev":
            self.play(self.idx - 1)
        elif cmd == "goto":
            self.play(int(req.get("idx", 0)))
        elif cmd == "sync":
            # heartbeat from the studio while a player window is running: mirror its clip and hold state
            self.follow_until = time.monotonic() + 6
            if req.get("held") is not None:
                self.held = bool(req.get("held"))
            i = int(req.get("idx", -1))
            if self.items and i >= 0 and i % len(self.items) != self.idx:
                self.play(i)
        elif cmd == "hold":
            self.held = (not self.held) if req.get("held") is None else bool(req.get("held"))
            self.advance_at = None if (self.held or self.idx < 0) else time.monotonic() + self.hold_secs()
        elif cmd == "fade":
            self.set_fade(req.get("fade"))
        elif cmd == "stop":
            self.running = False
        else:
            return {"error": "unknown cmd %r" % cmd}
        return self.status()

    def set_fade(self, v):
        try:
            self.fade = max(0.0, min(float(v), 30.0))
        except (TypeError, ValueError):
            pass

    def blend(self, a, b, k):
        """a*(1-k) + b*k on raw picture bytes, k in 0..1."""
        wb = int(round(k * 256))
        wa = 256 - wb
        mix, tmp = self._mix, self._tmp

        def part(sl):
            n = sl.stop - sl.start
            if getattr(tmp, "a", None) is None:
                tmp.a = np.empty(1 << 19, dtype=np.uint16)
                tmp.b = np.empty(1 << 19, dtype=np.uint16)
            ta, tb = tmp.a[:n], tmp.b[:n]
            np.multiply(a[sl], wa, out=ta, dtype=np.uint16, casting="unsafe")
            np.multiply(b[sl], wb, out=tb, dtype=np.uint16, casting="unsafe")
            np.add(ta, tb, out=ta)
            np.right_shift(ta, 8, out=ta)
            np.copyto(mix[sl], ta, casting="unsafe")

        list(self._pool.map(part, self._slices))
        return mix

    def compose(self, now):
        """(picture, sound) for this tick."""
        if self.inc is not None and self.fade_t0 is None:
            if self.inc.ready:
                self.fade_t0 = now
                self.fails, self.error = 0, ""
                if not self.held:
                    self.advance_at = now + self.hold_secs()
            elif self.inc.failed or now - self.inc_since > READY_TIMEOUT:
                why = " | ".join(self.inc.err) or "no frames from ffmpeg"
                self.error = "cannot play %s: %s" % (self.items[self.idx].get("name", "?"), why)
                log(self.error)
                self.inc.close()
                self.inc = None
                self.fails += 1
                if self.fails < len(self.items):
                    self.play(self.idx + 1)                 # skip the bad clip
                else:
                    self.advance_at = now + 10              # everything failed; try again later
        if self.inc is not None and self.fade_t0 is not None:
            b, ba = self.inc.frame()
            k = 1.0 if self.fade <= 0 else (now - self.fade_t0) / self.fade
            if k >= 1.0:
                if self.cur is not None:
                    self.cur.close()
                self.cur, self.inc, self.fade_t0 = self.inc, None, None
                return b, ba
            a, aa = self.cur.frame() if self.cur is not None else (None, self.silence)
            if a is None:
                a = self.black
            k = k * k * (3 - 2 * k)                         # smoothstep ease
            np.multiply(aa, 1.0 - k, out=self._amix)
            self._amix += ba * np.float32(k)
            return self.blend(a, b, k), self._amix
        f, fa = self.cur.frame() if self.cur is not None else (None, self.silence)
        return (self.black if f is None else f), fa

    def run(self):
        dt = 1.0 / self.fps
        nxt = time.perf_counter()
        last_conn = time.monotonic()
        self._rate_mark = (last_conn, 0)
        while self.running:
            try:
                while True:
                    req, ev, box = self.cmds.get_nowait()
                    try:
                        box["resp"] = self.apply(req)
                    except Exception as e:               # a bad command must not take the output down
                        box["resp"] = {"error": str(e)}
                    ev.set()
            except queue.Empty:
                pass
            now = time.monotonic()
            if now < self.follow_until:
                self.advance_at = None if self.held else now + self.hold_secs()   # leader decides; re-arm for after
            elif (self.advance_at is not None and now >= self.advance_at
                    and not self.held and self.inc is None):
                if len(self.items) > 1 or self.cur is None:
                    self.play(self.idx + 1)
                else:
                    self.advance_at = now + self.hold_secs()
            pic, snd = self.compose(now)
            if self.display is not None:
                self.display.show(pic, now)
            if self.decklink is not None:
                self.decklink.show(pic)
            if self.sender is not None:
                if self.audio:
                    self.sender.write_audio(snd)
                self.sender.write_video(pic)             # NDI clocks this call to the frame rate
            self.frames += 1
            if now - last_conn > 1.0:
                last_conn = now
                t0, f0 = self._rate_mark
                self.rate = (self.frames - f0) / max(now - t0, 1e-6)
                self._rate_mark = (now, self.frames)
                if self.sender is not None:
                    try:
                        self.conns = int(self.sender.get_num_connections(0))
                    except Exception:
                        pass
                live = [self.sender is not None,
                        self.display is not None and not self.display.closed,
                        self.decklink is not None and not self.decklink.closed]
                if not any(live):
                    log("no output is left open: stopping")
                    self.running = False
            # without NDI's own clock (display only), this is what keeps time
            nxt += dt
            lag = nxt - time.perf_counter()
            if lag > 0.002:
                time.sleep(lag)
            elif lag < -0.5:
                nxt = time.perf_counter()
        self.blackout()
        if self.display is not None:
            self.display.close()
        if self.decklink is not None:
            self.decklink.close()


class Ctl(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(4 << 20)
            try:
                resp = self.server.player.request(json.loads(line or b"{}"))
            except ValueError:
                resp = {"error": "bad json"}
            self.wfile.write((json.dumps(resp) + "\n").encode())
        except OSError:
            pass


class CtlServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = os.name != "nt"   # the port is the single-instance lock (on Windows reuse would allow two)
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="WOLFY SHOW")
    ap.add_argument("--w", type=int, default=1920)
    ap.add_argument("--h", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--port", type=int, default=8889)
    ap.add_argument("--no-ndi", action="store_true", help="do not send NDI")
    ap.add_argument("--audio", action="store_true", help="send the clips' sound with the NDI picture")
    ap.add_argument("--audio-ref", default="smpte", choices=["smpte", "raw"],
                    help="smpte: full scale goes out 20 dB up, as the NDI spec has it; raw: samples as they are")
    ap.add_argument("--display-rect", default="", help="X,Y,W,H of the monitor to fill (real pixels)")
    ap.add_argument("--decklink", default="", help="name of the DeckLink output to play out of")
    ap.add_argument("--list-displays", action="store_true")
    ap.add_argument("--list-decklink", action="store_true")
    ap.add_argument("--pix", default="auto", choices=["auto", "uyvy422", "bgr0"], help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.list_displays:
        print(json.dumps(list_displays()))
        return
    if a.list_decklink:
        print(json.dumps(list_decklink()))
        return
    w, h = a.w - a.w % 2, a.h - a.h % 2
    fps = a.fps if a.fps > 0 and RATE % a.fps == 0 else 30
    rect = None
    if a.display_rect:
        try:
            rect = tuple(int(v) for v in a.display_rect.split(","))
            assert len(rect) == 4 and rect[2] > 0 and rect[3] > 0
        except (ValueError, AssertionError):
            log("bad --display-rect %r" % a.display_rect)
            sys.exit(2)
    if a.no_ndi and rect is None and not a.decklink:
        log("nothing to send to: NDI is off and no display or DeckLink was given")
        sys.exit(2)
    if rect is not None and not IS_WIN:
        log("display output needs Windows")
        sys.exit(2)

    try:
        ctl = CtlServer(("127.0.0.1", a.port), Ctl)
    except OSError:
        log("control port %d is taken: an output is already running, exiting." % a.port)
        sys.exit(9)

    pix = "bgr0" if rect is not None else "uyvy422"     # GDI wants RGB; NDI alone is cheapest in UYVY
    if a.pix != "auto" and rect is None:
        pix = a.pix
    display = None
    if rect is not None:
        _dpi_aware()
        display = DisplayWindow(rect, w, h)
        if display.error:
            log(display.error)
            if a.no_ndi and not a.decklink:
                sys.exit(3)
    decklink = None
    if a.decklink:
        decklink = DeckLinkOut(a.decklink, w, h, fps, pix)
        if decklink.error and a.no_ndi and (display is None or display.error):
            sys.exit(3)                              # the reason is already in the log

    sender = None
    if not a.no_ndi:
        from cyndilib import FourCC
        from cyndilib.audio_frame import AudioSendFrame
        from cyndilib.audio_reference import AudioReference
        from cyndilib.sender import Sender
        from cyndilib.video_frame import VideoSendFrame
        sender = Sender(a.name, clock_video=True, clock_audio=False)
        vf = VideoSendFrame()
        vf.set_resolution(w, h)
        vf.set_frame_rate(Fraction(fps, 1))
        vf.set_fourcc(FourCC.BGRX if pix == "bgr0" else FourCC.UYVY)
        sender.set_video_frame(vf)
        if a.audio:
            af = AudioSendFrame()
            af.sample_rate = RATE
            af.num_channels = 2
            if a.audio_ref == "smpte":
                # Clip audio is plain +/-1.0 full scale. NDI puts full scale at 10.0 (1.0 is +4 dBu), which is
                # what NDI's own tools and hardware converters expect. Some software treats 1.0 as full scale
                # instead and will hear this 20 dB hot; "raw" is for those.
                af.reference_level = AudioReference.dBFS_smpte
            af.set_max_num_samples(RATE // fps)
            sender.set_audio_frame(af)

    player = Player(sender, w, h, fps, a.name, pix, bool(a.audio and sender is not None), display, decklink,
                    sys.argv[1:])
    ctl.player = player
    threading.Thread(target=ctl.serve_forever, daemon=True).start()
    outs = (["NDI %r%s" % (a.name, " + audio" if player.audio else "")] if sender is not None else []) + \
           (["display %s" % (rect,)] if display is not None else []) + \
           (["DeckLink %r %s" % (a.decklink, decklink.mode or "(not open)")] if decklink is not None else [])
    log("output up: %s, %dx%d @ %d fps, control on 127.0.0.1:%d" % (" + ".join(outs), w, h, fps, a.port))
    try:
        if sender is not None:
            with sender:
                player.run()
        else:
            player.run()
    except KeyboardInterrupt:
        player.blackout()
    ctl.shutdown()                       # let the control thread finish before its socket goes away
    ctl.server_close()
    log("output stopped")


if __name__ == "__main__":
    main()

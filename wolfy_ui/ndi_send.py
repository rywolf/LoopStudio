"""NDI show output: plays the Show playlist out as an NDI source on the network.

Server-side twin of show.html. Each clip is decoded by ffmpeg (looped forever, letterboxed
onto a fixed canvas), crossfaded into the next one, and sent with cyndilib. No browser
window is needed; the studio's Show tab drives it through server.py (/api/ndi_out).

  python ndi_send.py [--name "WOLFY SHOW"] [--w 1920 --h 1080 --fps 30] [--port 8889]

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
import socketserver
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import numpy as np
from cyndilib import FourCC
from cyndilib.sender import Sender
from cyndilib.video_frame import VideoSendFrame

HERE = os.path.dirname(os.path.abspath(__file__))
FFMPEG = os.path.join(HERE, "bin", "ffmpeg.exe")
if not os.path.exists(FFMPEG):
    FFMPEG = "ffmpeg"
READY_TIMEOUT = 8.0      # seconds a clip gets to deliver its first frame


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Clip:
    """One looping clip: an ffmpeg process writing raw UYVY frames at the output size/rate."""

    def __init__(self, path, w, h, fps):
        self.path = path
        self.nbytes = w * h * 2
        self.q = queue.Queue(maxsize=2)       # tiny buffer; the full queue paces ffmpeg to our clock
        self.last = None
        self.dead = False
        self.eof = False
        self.err = collections.deque(maxlen=4)
        # NDI reads UYVY as Rec.709 at HD sizes and Rec.2020 above 1920x1080; clips are 709.
        matrix = ":in_color_matrix=bt709:out_color_matrix=bt2020" if (w > 1920 or h > 1080) else ""
        vf = ("fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bicubic%s,"
              "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=uyvy422" % (fps, w, h, matrix, w, h))
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-stream_loop", "-1",
               "-i", path, "-an", "-sn", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "uyvy422", "pipe:1"]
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
        f = self.proc.stdout
        n = self.nbytes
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
                frame = np.frombuffer(buf, dtype=np.uint8)
                while not self.dead:
                    try:
                        self.q.put(frame, timeout=0.25)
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

    @property
    def ready(self):
        return self.last is not None or not self.q.empty()

    @property
    def failed(self):
        return self.eof and not self.ready

    def frame(self):
        """Next frame if one is decoded, otherwise the previous one again (never blocks)."""
        try:
            self.last = self.q.get_nowait()
        except queue.Empty:
            pass
        return self.last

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


class Player:
    def __init__(self, sender, vframe, w, h, fps, name):
        self.sender, self.vframe = sender, vframe
        self.w, self.h, self.fps, self.name = w, h, fps, name
        n = w * h * 2
        self.black = np.empty(n, dtype=np.uint8)
        self.black[0::2] = 128            # U / V
        self.black[1::2] = 16             # Y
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
        return {"ok": True, "running": self.running, "source": self.name,
                "w": self.w, "h": self.h, "fps": self.fps, "fade": self.fade,
                "idx": self.idx, "total": len(self.items), "name": it.get("name", ""),
                "held": self.held, "connections": self.conns, "error": self.error,
                "frames": self.frames, "t": int(time.time() * 1000)}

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
        self.inc = Clip(self.items[self.idx]["path"], self.w, self.h, self.fps)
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
        """a*(1-k) + b*k on raw UYVY bytes, k in 0..1."""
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
            b = self.inc.frame()
            k = 1.0 if self.fade <= 0 else (now - self.fade_t0) / self.fade
            if k >= 1.0:
                if self.cur is not None:
                    self.cur.close()
                self.cur, self.inc, self.fade_t0 = self.inc, None, None
                return b
            a = self.cur.frame() if self.cur is not None else None
            if a is None:
                a = self.black
            return self.blend(a, b, k * k * (3 - 2 * k))    # smoothstep ease
        f = self.cur.frame() if self.cur is not None else None
        return self.black if f is None else f

    def run(self):
        dt = 1.0 / self.fps
        nxt = time.perf_counter()
        last_conn = 0.0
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
            self.sender.write_video(self.compose(now))
            self.frames += 1
            if now - last_conn > 1.0:
                last_conn = now
                try:
                    self.conns = int(self.sender.get_num_connections(0))
                except Exception:
                    pass
            # NDI clocks the send itself; this only guards against a free-running loop
            nxt += dt
            lag = nxt - time.perf_counter()
            if lag > 0.002:
                time.sleep(lag)
            elif lag < -0.5:
                nxt = time.perf_counter()
        self.blackout()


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
    a = ap.parse_args()
    w, h = a.w - a.w % 2, a.h - a.h % 2

    try:
        ctl = CtlServer(("127.0.0.1", a.port), Ctl)
    except OSError:
        log("control port %d is taken: an NDI output is already running, exiting." % a.port)
        sys.exit(9)

    sender = Sender(a.name)
    vf = VideoSendFrame()
    vf.set_resolution(w, h)
    vf.set_frame_rate(Fraction(a.fps, 1))
    vf.set_fourcc(FourCC.UYVY)
    sender.set_video_frame(vf)

    player = Player(sender, vf, w, h, a.fps, a.name)
    ctl.player = player
    threading.Thread(target=ctl.serve_forever, daemon=True).start()
    with sender:
        log("NDI output up: %r %dx%d @ %d fps, control on 127.0.0.1:%d" % (a.name, w, h, a.fps, a.port))
        try:
            player.run()
        except KeyboardInterrupt:
            player.blackout()
    ctl.server_close()
    log("NDI output stopped")


if __name__ == "__main__":
    main()

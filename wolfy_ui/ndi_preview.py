"""Long-running NDI preview daemon.

Reads a JSON list of source-name substrings from ndi_preview_sources.txt (one per line),
keeps a low-bandwidth receiver on each, and continuously writes small JPEG thumbnails to
wolfy_ui/preview/<slug>.jpg for the studio header to poll.
"""
import io
import os
import re
import sys
import time

import numpy as np
from PIL import Image
from cyndilib.finder import Finder
from cyndilib.receiver import Receiver
from cyndilib.video_frame import VideoFrameSync
from cyndilib.wrapper.ndi_recv import RecvColorFormat, RecvBandwidth

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "preview")
LIST = os.path.join(HERE, "preview_sources.txt")
os.makedirs(OUT, exist_ok=True)
THUMB_W = 320
INTERVAL = 0.5


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:60]


def wanted():
    try:
        return [l.strip() for l in open(LIST, encoding="utf-8") if l.strip()]
    except OSError:
        return []


class Mon:
    def __init__(self, source, key):
        self.name = source.name
        self.key = key                      # the name the UI asked for; thumbnail is filed under it
        self.recv = Receiver(color_format=RecvColorFormat.RGBX_RGBA, bandwidth=RecvBandwidth.lowest)
        self.vf = VideoFrameSync()
        self.recv.frame_sync.set_video_frame(self.vf)
        self.recv.set_source(source)
        self.path = os.path.join(OUT, slug(key) + ".jpg")
        self.last_ok = 0

    def tick(self):
        self.recv.frame_sync.capture_video()
        w, h = self.vf.xres, self.vf.yres
        if not w or not h:
            return
        data = bytes(self.vf)
        need = w * h * 4
        if len(data) < need:
            return
        arr = np.frombuffer(data, dtype=np.uint8)[:need].reshape(h, w, 4)[:, :, :3]
        im = Image.fromarray(np.ascontiguousarray(arr))
        im.thumbnail((THUMB_W, THUMB_W * 9 // 16 + 40))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=70)
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(buf.getvalue())
        os.replace(tmp, self.path)
        self.last_ok = time.time()


def main():
    finder = Finder()
    finder.open()
    mons = {}
    last_scan = 0
    print("ndi preview daemon up", flush=True)
    while True:
        now = time.time()
        if now - last_scan > 5:
            last_scan = now
            want = wanted()
            names = finder.get_source_names()
            # start monitors for wanted sources that are visible and not yet monitored
            for w in want:
                if w in mons:
                    continue
                for n in names:
                    if w.lower() in n.lower():
                        try:
                            mons[w] = Mon(finder.get_source(n), w)
                            print("monitoring", n, "as", w, flush=True)
                        except Exception as e:
                            print("failed", n, e, flush=True)
                        break
            # drop monitors no longer wanted
            for w in list(mons):
                if w not in want:
                    try:
                        os.remove(mons[w].path)
                    except OSError:
                        pass
                    del mons[w]
                    print("dropped", w, flush=True)
        for m in list(mons.values()):
            try:
                m.tick()
            except Exception:
                pass
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()

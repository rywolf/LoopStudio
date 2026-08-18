"""Broadcast a moving test pattern as an NDI source named WOLFY-TEST (for pipeline testing)."""
import sys
import time
from fractions import Fraction

import numpy as np
from cyndilib import FourCC
from cyndilib.sender import Sender
from cyndilib.video_frame import VideoSendFrame

W, H, FPS = 640, 360, 30
DURATION = float(sys.argv[1]) if len(sys.argv) > 1 else 30

sender = Sender("WOLFY-TEST")
vf = VideoSendFrame()
vf.set_resolution(W, H)
vf.set_frame_rate(Fraction(FPS, 1))
vf.set_fourcc(FourCC.RGBA)
sender.set_video_frame(vf)

x = np.arange(W, dtype=np.float32)[None, :]
y = np.arange(H, dtype=np.float32)[:, None]

with sender:
    t0 = time.time()
    i = 0
    while time.time() - t0 < DURATION:
        phase = i / FPS
        rgba = np.empty((H, W, 4), dtype=np.uint8)
        rgba[..., 0] = (127 + 127 * np.sin(x / 40 + phase * 2)).astype(np.uint8)
        rgba[..., 1] = (127 + 127 * np.sin(y / 30 + phase * 3)).astype(np.uint8)
        rgba[..., 2] = (127 + 127 * np.sin((x + y) / 50 - phase)).astype(np.uint8)
        rgba[..., 3] = 255
        sender.write_video(rgba.ravel())
        i += 1
        time.sleep(max(0, (t0 + i / FPS) - time.time()))
print("sender done", flush=True)

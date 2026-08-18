"""Capture N seconds from an NDI source to an mp4.

Usage: python ndi_capture.py "<source name substring>" <seconds> <out.mp4>
Requires: cyndilib (installed in the embedded python) + the NDI runtime.
Encodes via PyAV (bundled with ComfyUI portable).
"""
import sys
import time

import av
from cyndilib.finder import Finder
from cyndilib.receiver import Receiver
from cyndilib.video_frame import VideoFrameSync
from cyndilib.wrapper.ndi_recv import RecvColorFormat, RecvBandwidth

FPS = 30


def fail(msg):
    print("ERROR: " + msg, flush=True)
    sys.exit(1)


def main():
    want, seconds, out_path = sys.argv[1], float(sys.argv[2]), sys.argv[3]

    finder = Finder()
    finder.open()
    deadline = time.time() + 6
    source = None
    while time.time() < deadline and source is None:
        time.sleep(0.5)
        for name in finder.get_source_names():
            if want.lower() in name.lower():
                source = finder.get_source(name)
                break
    if source is None:
        names = finder.get_source_names()
        finder.close()
        fail("NDI source not found: %r (visible: %s)" % (want, names or "none"))

    receiver = Receiver(color_format=RecvColorFormat.RGBX_RGBA,
                        bandwidth=RecvBandwidth.highest)
    vf = VideoFrameSync()
    receiver.frame_sync.set_video_frame(vf)
    receiver.set_source(source)

    # wait for the first real frame
    deadline = time.time() + 8
    while time.time() < deadline:
        receiver.frame_sync.capture_video()
        xres, yres = vf.xres, vf.yres
        if xres > 0 and yres > 0:
            break
        time.sleep(0.1)
    else:
        fail("no video frames arriving from %r" % source.name)

    w = xres - (xres % 2)
    h = yres - (yres % 2)

    container = av.open(out_path, "w")
    stream = container.add_stream("h264", rate=FPS)
    stream.width, stream.height = w, h
    stream.pix_fmt = "yuv420p"
    stream.options = {"crf": "18", "preset": "veryfast"}

    import numpy as np
    n_frames = int(seconds * FPS)
    t0 = time.time()
    for i in range(n_frames):
        target = t0 + i / FPS
        delay = target - time.time()
        if delay > 0:
            time.sleep(delay)
        receiver.frame_sync.capture_video()
        data = bytes(vf)                       # copy out and release the buffer view
        arr = np.frombuffer(data, dtype=np.uint8)
        need = vf.yres * vf.xres * 4
        if arr.size < need:
            continue
        arr = arr[:need].reshape(vf.yres, vf.xres, 4)[:h, :w, :3]
        frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(arr), format="rgb24")
        for packet in stream.encode(frame):
            container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)
    container.close()
    finder.close()
    print("OK %s %dx%d %d frames" % (out_path, w, h, n_frames), flush=True)


if __name__ == "__main__":
    main()

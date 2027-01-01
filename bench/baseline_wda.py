"""Measure the WDA path (MJPEG video + viewer /api gestures) on a real iPhone.

python bench/baseline_wda.py [--taps 12] [--swipes 8] [--out results.json]

WDA_PORT and MJPEG_PORT are read from the environment, as SideTap itself does.

Everything is timed on this PC's clock: a gesture is POSTed to the running
viewer, and "visible" is the arrival of the first MJPEG frame that differs from
the last frame before the gesture. That covers input dispatch, XCTest, iOS
rendering, screen capture, encoding and USB. It does not cover browser decode
and paint.

The phone opens Settings, scrolls it, taps the Battery row and goes back.
Nothing else is touched and nothing is changed.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import socket
import statistics
import threading
import time
from pathlib import Path

import requests
from PIL import Image, ImageChops

WDA = f"http://127.0.0.1:{os.environ.get('WDA_PORT', '8100')}"
VIEWER = "http://127.0.0.1:8770"


def pct(values, q):
    values = sorted(values)
    i = (len(values) - 1) * q
    lo = int(i)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (i - lo)


def summary(values_ms):
    if not values_ms:
        return {"n": 0}
    return {
        "n": len(values_ms),
        "median": round(statistics.median(values_ms), 1),
        "p95": round(pct(values_ms, 0.95), 1),
        "p99": round(pct(values_ms, 0.99), 1),
        "min": round(min(values_ms), 1),
        "max": round(max(values_ms), 1),
    }


class Mjpeg(threading.Thread):
    """Keeps every JPEG with its arrival time."""

    def __init__(self, port=int(os.environ.get("MJPEG_PORT", "9100"))):
        super().__init__(daemon=True)
        self.port, self.frames, self.stop = port, [], False

    def run(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        buf = b""
        while not self.stop:
            data = s.recv(262144)
            if not data:
                break
            buf += data
            while True:
                h = buf.lower().find(b"content-length:")
                e = buf.find(b"\r\n\r\n", h) if h >= 0 else -1
                if e < 0:
                    break
                n = int(buf[h + 15 : buf.find(b"\r\n", h)])
                if len(buf) < e + 4 + n:
                    break
                self.frames.append((time.perf_counter(), buf[e + 4 : e + 4 + n]))
                buf = buf[e + 4 + n :]
        s.close()


def small(jpeg):
    im = Image.open(io.BytesIO(jpeg))
    im.draft("L", (im.width // 4, im.height // 4))
    im = im.convert("L")
    w, h = im.size
    return im.crop((0, int(h * 0.09), w, int(h * 0.96)))  # no clock, no home bar


def changed(a, b):
    """Share of pixels that moved by more than 16 levels."""
    hist = ImageChops.difference(a, b).histogram()
    return sum(hist[17:]) / sum(hist)


def first_change(frames, t0, threshold=0.002, window=3.0):
    before = [f for f in frames if f[0] <= t0]
    if not before:
        return None
    ref = small(before[-1][1])
    for t, jpeg in frames:
        if t0 < t <= t0 + window and changed(ref, small(jpeg)) > threshold:
            return (t - t0) * 1000
    return None


def wait_still(cam, quiet=0.4, limit=6.0):
    """Block until nothing on screen has moved for `quiet` seconds. Without it
    the tail of the last scroll is measured as the start of the next one."""
    end = time.perf_counter() + limit
    while time.perf_counter() < end:
        recent = [f for f in cam.frames if f[0] > time.perf_counter() - quiet]
        if len(recent) > 3:
            pics = [small(f[1]) for f in recent]
            if all(changed(pics[0], p) < 0.0005 for p in pics[1:]):
                return True
        time.sleep(0.1)
    return False


def distinct_fps(frames):
    """Frames per second that show something new, over the given frames."""
    if len(frames) < 3:
        return 0.0
    n, prev = 0, small(frames[0][1])
    for _, jpeg in frames[1:]:
        cur = small(jpeg)
        n += changed(prev, cur) > 0.0005
        prev = cur
    return n / (frames[-1][0] - frames[0][0])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--taps", type=int, default=12)
    ap.add_argument("--swipes", type=int, default=8)
    ap.add_argument("--out")
    args = ap.parse_args()

    http = requests.Session()

    def wda(method, path, body=None):
        # Adopt the live session every time: the viewer replaces it after 30
        # idle seconds, and minting one here would evict the viewer.
        sid = http.get(WDA + "/status", timeout=5).json()["sessionId"]
        url = f"{WDA}/session/{sid}{path}"
        return http.request(method, url, json=body, timeout=30).json().get("value")

    def view(path, body):
        t = time.perf_counter()
        r = http.post(VIEWER + path, json=body, timeout=30)
        return t, (time.perf_counter() - t) * 1000, r.status_code

    size = wda("GET", "/window/size")
    w, h = size["width"], size["height"]
    wda("POST", "/wda/apps/launch", {"bundleId": "com.apple.Preferences"})
    time.sleep(1.5)

    cam = Mjpeg()
    cam.start()
    time.sleep(2)
    t0 = time.perf_counter()
    time.sleep(3)
    still = [f for f in cam.frames if f[0] >= t0]
    result = {
        "path": "wda-mjpeg",
        "window_pt": [w, h],
        "frame_px": Image.open(io.BytesIO(still[-1][1])).size,
        "stream_fps": round(len(still) / 3, 1),
        "stream_mbit_s": round(sum(len(f[1]) for f in still) * 8 / 3e6, 1),
        "frame_gap_ms": summary(
            [(b[0] - a[0]) * 1000 for a, b in zip(still, still[1:])]
        ),
    }

    # Swipes, alternating so the list never hits an end.
    reply, visible, fps, failed = [], [], [], 0
    for i in range(args.swipes):
        a, b = (0.7, 0.35) if i % 2 == 0 else (0.35, 0.7)
        body = {"x1": w / 2, "y1": h * a, "x2": w / 2, "y2": h * b, "seconds": 0.25}
        wait_still(cam)
        t, ms, code = view("/api/swipe", body)
        reply.append(ms)
        time.sleep(0.6)
        seen = first_change(cam.frames, t)
        if seen is None or code != 200:
            failed += 1
            continue
        visible.append(seen)
        t1 = t + seen / 1000
        fps.append(distinct_fps([f for f in cam.frames if t1 <= f[0] <= t1 + 0.6]))
    result["swipe"] = {
        "reply_ms": summary(reply),
        "visible_ms": summary(visible),
        "failed": failed,
        "distinct_fps_moving": round(statistics.median(fps), 1) if fps else None,
    }

    # Taps on one row, then the back gesture.
    chain = '**/XCUIElementTypeButton[`label == "Battery"`]'
    row = wda("POST", "/elements", {"using": "class chain", "value": chain})
    if row:
        r = wda("GET", f"/element/{row[0]['ELEMENT']}/rect")
        x, y = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
        result["tap_target_pt"] = [x, y]
        reply, visible, missed = [], [], 0
        back = {"x1": 2, "y1": h / 2, "x2": w * 0.9, "y2": h / 2, "seconds": 0.3}
        for _ in range(args.taps):
            wait_still(cam)
            t, ms, code = view("/api/tap", {"x": x, "y": y})
            reply.append(ms)
            time.sleep(1.0)
            seen = first_change(cam.frames, t)
            if seen is None or code != 200:
                missed += 1
            else:
                visible.append(seen)
            view("/api/swipe", back)
            time.sleep(0.8)
        result["tap"] = {
            "reply_ms": summary(reply),
            "visible_ms": summary(visible),
            "missed": missed,
        }
    cam.stop = True
    http.post(WDA + "/wda/homescreen", json={}, timeout=10)
    print(json.dumps(result, indent=1))
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()

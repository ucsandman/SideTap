"""End-to-end benchmark of the real-time path, on a real phone, through real Chrome.

Measures what a person gets: a mouse event in the page to the first painted
video frame that differs, frames painted per second while scrolling, how old a
frame is when painted, decode time, and the server's CPU, memory and bandwidth.
The monitor's own refresh (up to one frame) is the only part not included.

Needs a running viewer with the phone unlocked, plus `pip install playwright`
and Google Chrome. Opens Settings and only taps, scrolls and goes back there.

    python bench/live_browser.py --label after --out live.json
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request

from playwright.sync_api import sync_playwright


def summary(values: list[float]) -> dict:
    s = sorted(values)
    if not s:
        return {"n": 0}
    at = lambda p: round(s[min(len(s) - 1, round(p * (len(s) - 1)))], 1)  # noqa: E731
    return {
        "n": len(s),
        "median": at(0.5),
        "p95": at(0.95),
        "p99": at(0.99),
        "min": at(0),
        "max": at(1),
    }


def post(url: str, path: str, body: dict) -> None:
    req = urllib.request.Request(
        url + path,
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=30).read()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://localhost:8770")
    ap.add_argument("--taps", type=int, default=12)
    ap.add_argument("--drags", type=int, default=8)
    ap.add_argument("--row", type=float, default=0.835, help="height of a row to tap")
    ap.add_argument("--label", default="")
    ap.add_argument("--out")
    args = ap.parse_args()
    result: dict = {"label": args.label, "when": time.strftime("%Y-%m-%d %H:%M")}

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=False)
        page = browser.new_page(viewport={"width": 1500, "height": 1000})
        page.goto(args.url)
        page.wait_for_function("Live.on", timeout=25000)
        page.evaluate("showSpeed(true)")
        box = page.locator("#live").bounding_box()
        spot = lambda u, v: (  # noqa: E731
            box["x"] + u * box["width"],
            box["y"] + v * box["height"],
        )
        reset = "Live.stat.touch.length = Live.stat.age.length = Live.stat.decode.length = 0"
        grab = lambda name: page.evaluate(f"[...Live.stat.{name}]")  # noqa: E731

        post(args.url, "/api/close-app", {"name": "settings"})  # start at its root
        post(args.url, "/api/open-app", {"name": "settings"})
        time.sleep(1.5)
        page.evaluate("Live.swipe(0.5, 0.35, 0.5, 0.8, 0.25)")
        time.sleep(1.5)

        # taps: each opens a page, the edge swipe brings the list back
        taps = []
        for _ in range(args.taps):
            page.evaluate(reset)
            page.mouse.click(*spot(0.4, args.row))
            time.sleep(1.1)
            taps += grab("touch")[:1]
            page.evaluate("Live.swipe(0.003, 0.5, 0.8, 0.5, 0.18)")
            time.sleep(0.9)
        result["tap_to_picture_ms"] = {
            **summary(taps),
            "missed": args.taps - len(taps),
        }

        # drags: the finger moves, the list must follow
        drags = []
        for i in range(args.drags):
            page.evaluate(reset)
            # The list coasts after a drag, and then its scroll bar fades.
            page.wait_for_function("Live.resting", timeout=8000)
            a, b = (0.7, 0.45) if i % 2 == 0 else (0.45, 0.7)
            page.mouse.move(*spot(0.5, a))
            page.mouse.down()
            for k in range(1, 16):  # a quarter of a second, like a hand
                page.mouse.move(*spot(0.5, a + (b - a) * k / 15))
                time.sleep(0.015)
            page.mouse.up()
            time.sleep(0.4)
            drags += grab("touch")[:1]
        result["drag_to_motion_ms"] = {
            **summary(drags),
            "missed": args.drags - len(drags),
        }

        # sustained wheel scrolling, both directions
        page.evaluate(reset)
        page.mouse.move(*spot(0.5, 0.5))
        before = page.evaluate("({...Live.stat, server: 0})")
        fps, mbps, cpu, mem, began = [], [], [], [], time.time()
        sample = began + 1
        while time.time() - began < 12:
            down = int(time.time() - began) % 4 < 2
            page.mouse.wheel(0, 60 if down else -60)
            time.sleep(0.03)
            if time.time() >= sample:
                sample += 1
                s = page.evaluate("Live.stat.server")
                fps.append(s["fps"])
                mbps.append(s["mbps"])
                cpu.append(s["cpu"])
                mem.append(s["mem"])
        span = time.time() - began
        after = page.evaluate("({...Live.stat, server: 0})")
        result["scrolling"] = {
            "seconds": round(span, 1),
            "received_fps": summary(fps),
            "painted_fps": round((after["painted"] - before["painted"]) / span, 1),
            "distinct_refreshes_fps": round(
                (after["shown"] - before["shown"]) / span, 1
            ),
            "superseded": after["superseded"] - before["superseded"],
            "frame_age_ms": summary(grab("age")),
            "decode_ms": summary(grab("decode")),
            "usb_mbit_s": summary(mbps),
            "server_cpu_percent_of_core": summary(cpu),
            "server_memory_mb": summary([m for m in mem if m]),
            "decoder_errors": after["errors"],
        }
        page.evaluate("Live.button('home')")
        time.sleep(0.3)
        browser.close()

    print(json.dumps(result, indent=1))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

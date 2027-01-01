"""Run the actual SideTap viewer, doctor and helpers against the test WDA."""

import base64
import io
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont

from fake_wda import FakeWDA, serving

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from phone_harness import admin, approval, capture, config, helpers, signing, viewer
from phone_harness.wda_client import WDAClient, WDAError, stop_engaged


def frame(fmt):
    image = Image.new("RGB", (390, 844), "#10243a")
    draw = ImageDraw.Draw(image)

    def label(y, text, size, color="white"):
        draw.text((195, y), text, fill=color, font=ImageFont.load_default(size=size),
                  anchor="mm")

    label(108, "SIMULATED", 24, "#ffcc77")
    label(170, "SideTap", 54)
    label(246, "No device attached", 22)
    draw.rounded_rectangle((45, 340, 345, 460), 28, fill="#2265bb")
    label(400, "Test tap", 34)
    label(545, f"Session {FakeWDA.session_counter}", 24)
    label(600, time.strftime("%H:%M:%S"), 28, "#94d7ff")
    output = io.BytesIO()
    image.save(output, fmt)
    return output.getvalue()


class ScreenWDA(FakeWDA):
    """Add a moving screen and controllable link to the existing fake."""

    state = "down"

    def unavailable(self):
        if self.state == "stale":
            time.sleep(1)  # outlast the probe, leaving its outcome ambiguous
            return True
        if self.state != "up":
            self._reply({"error": "offline"}, 503)
            return True
        return False

    def do_POST(self):
        if not self.unavailable():
            super().do_POST()

    def do_GET(self):
        if self.unavailable():
            return
        if self.path == "/":
            self.stream()
        elif self.path == "/screenshot":
            self._reply(base64.b64encode(frame("PNG")).decode())
        elif self.path.endswith("/orientation"):
            if not self._session_dead():
                self._reply("PORTRAIT")
        elif self.path.endswith("/source?format=json"):
            if not self._session_dead():
                self._reply({"type": "App", "children": [{
                    "type": "Button", "label": "Test tap",
                    "rect": {"x": 45, "y": 340, "width": 300, "height": 120},
                }]})
        else:
            super().do_GET()

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()
        try:
            while self.state != "down":
                if self.state == "up":
                    data = frame("JPEG")
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                     + f"Content-Length: {len(data)}\r\n\r\n".encode()
                                     + data + b"\r\n")
                time.sleep(0.25)
        except ConnectionError:
            pass  # browser closed the stream


class OfflineHandler(viewer.Handler):
    # Do not leave keep-alive connections behind when the fixture restores
    # the real clients at teardown.
    protocol_version = "HTTP/1.0"

    # Only routes backed by the fixture. In particular, no signing, console,
    # camera roll, firewall, clipboard, unlock or messaging entry points.
    reads = {"/", "/api/screenshot", "/api/status", "/api/doctor", "/api/phone",
             "/api/config", "/api/actions", "/api/activity", "/api/stop",
             "/api/send_approval", "/api/pending_send", "/api/apps", "/api/screen-text"}
    writes = {"/api/tap", "/api/swipe", "/api/type", "/api/stop",
              "/api/up", "/api/send_decision"}

    def _allowed(self):
        routes = self.reads if self.command == "GET" else self.writes
        return super()._allowed() and self.path.split("?")[0] in routes

    def _send(self, code, body, ctype="application/json"):
        if ctype.startswith("text/html"):
            body = body.replace(b"<title>SideTap", b"<title>SIMULATED | SideTap")
            body = body.replace(b"<body>", b'''<body>
              <div id="simulation" style="position:fixed;top:0;left:0;right:0;
                z-index:70;background:#ffcc77;color:#10243a;text-align:center;
                font-size:13px;font-weight:700">SIMULATED &middot; No device attached</div>''')
        super()._send(code, body, ctype)

    def _json(self, obj, code=200):
        if isinstance(obj, dict) and "link" in obj:
            obj = dict(obj, simulated=True)
        if self.path == "/api/doctor" and isinstance(obj, list):
            obj = [dict(row, detail="Simulated: " + row["detail"]) for row in obj]
        super()._json(obj, code)


class Scenario:
    attached = False

    def disconnect(self):
        self.attached = False
        ScreenWDA.state = "down"
        FakeWDA.valid_sessions.clear()
        viewer._HEAL["down_since"] = time.monotonic()

    def connect(self):
        self.attached = True
        return admin.up(wait_seconds=2)

    def stale(self):
        if ScreenWDA.state != "up":
            raise ValueError("Connect first")
        ScreenWDA.state = "stale"
        viewer._HEAL["down_since"] = time.monotonic() - 90

    def start(self):
        ScreenWDA.state = "up"
        viewer._HEAL["down_since"] = 0
        return True

    def device(self):
        return SimpleNamespace(
            memoized_run=nullcontext, ios_path=lambda: "synthetic",
            list_devices=lambda: ["SIMULATED"] if self.attached else [],
            tunnel_running=lambda: self.attached, ddi_mounted=lambda: self.attached,
            detect_wda_bundle=lambda: "test.synthetic.runner",
            start_wda=lambda bundle: self.start(), start_forwards=lambda: None,
            foreground_springboard=lambda: not stop_engaged() and self.start(),
            port_exposed_to_lan=lambda port: False,
            # Also cover the probes proposed by #13 without starting a relay.
            proc_status=lambda name: "running", wda_idle_since=lambda: None,
            link=SimpleNamespace(tunneld_up=lambda: True,
                                 tunnel_for=lambda *args: ("", 0, "synthetic")),
        )


@contextmanager
def offline():
    """Isolate all clients and state. No launch.py, monitor threads or device tools."""
    scenario = Scenario()
    with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "STATE_DIR", Path(directory))
        patch.setattr(config, "PHONE_PASSCODE", None)
        patch.setattr(config, "SEND_APPROVAL", "always")
        patch.setattr(signing, "PROFILE_PATH", Path(directory) / "unused")
        patch.setattr(admin, "device", scenario.device())
        patch.setattr(admin, "_reminder_installed", lambda: False)
        patch.setattr(admin, "syslog", SimpleNamespace(mark=lambda reason: None))
        patch.setattr(viewer, "_HEAL", {"down_since": 0})
        for key in ("_LAST_PHONE", "_LAST_STATUS", "_LAST_DOCTOR", "_WINDOW_SIZE",
                    "_TUNED_SESSION"):
            patch.setattr(viewer, key, None)
        with serving(ScreenWDA) as port:
            FakeWDA.front = "test.synthetic"
            scenario.disconnect()
            url = f"http://127.0.0.1:{port}"
            patch.setattr(config, "WDA_URL", url)
            patch.setattr(config, "WDA_PORT", port)
            patch.setattr(config, "MJPEG_PORT", port)

            def client(timeout=0.5):
                c = WDAClient(base_url=url, timeout=min(timeout, 0.5))
                c._http.trust_env = False
                return c

            patch.setattr(admin, "WDAClient", client)
            patch.setattr(OfflineHandler, "client", client())
            patch.setattr(helpers, "_client", client())
            patch.setattr(helpers, "_tree_cache", dict(helpers._tree_cache, tree=None))
            camera = client()
            patch.setattr(capture, "screenshot_png", lambda **kwargs: camera.screenshot())
            with serving(OfflineHandler) as viewer_port:
                scenario.url = f"http://127.0.0.1:{viewer_port}"
                try:
                    yield scenario
                finally:
                    scenario.disconnect()
                    for c in (camera, helpers.client(), OfflineHandler.client):
                        c._http.close()


if __name__ == "__main__":
    with offline() as simulation:
        commands = {
            "connect": simulation.connect, "disconnect": simulation.disconnect,
            "stale": simulation.stale, "evict": FakeWDA.valid_sessions.clear,
            "read": helpers.ocr, "tap": lambda: helpers.tap(195, 400),
            "doctor": lambda: [(row["name"], row["ok"]) for row in admin.doctor_results()],
            "card": lambda: approval.request("Fixture", "Synthetic only", [], "screen", 30),
        }
        print("SIMULATED viewer", simulation.url, flush=True)
        print("Commands:", *commands, "quit")
        for line in sys.stdin:
            name = line.strip()
            if name == "quit":
                break
            try:
                print("SIMULATED", name, commands[name](), flush=True)
            except (KeyError, ValueError, WDAError) as error:
                print("SIMULATED", error, flush=True)

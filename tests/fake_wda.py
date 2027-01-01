"""Shared loopback WebDriverAgent fixture for client tests and the offline viewer."""

import base64
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAKE_PNG = b"\x89PNG\r\n\x1a\nfakedata"


class FakeWDA(BaseHTTPRequestHandler):
    """Minimal WDA imitation. Counts requests; can kill sessions."""

    @classmethod
    def reset(cls):
        # No previous session, payload or fault should survive a fixture.
        cls.requests_seen = []
        cls.kill_next_session = False
        cls.session_counter = 0
        cls.last_settings = None
        cls.last_actions = None  # the /actions payload, for gesture-shape assertions
        cls.fail_settings = False  # make the settings POST answer 500
        cls.valid_sessions = set()
        cls.infinity_sessions = set()  # sessions whose /actions fail with INFINITY
        cls.hanging_sessions = set()  # sessions whose /actions hang past the timeout
        cls.hang_seconds = 1.0
        cls.os_version = None  # what /status reports as the phone's iOS; None omits "os"
        cls.locked = False  # what /wda/locked answers
        cls.last_hid = None  # the /wda/performIoHidEvent payload
        cls.hid_locks = True  # whether that press actually locks the screen
        cls.front = "com.apple.springboard"
        cls.pasteboard = ""

    def log_message(self, *args):  # noqa: vulture
        pass

    def _reply(self, value, code=200):
        body = json.dumps({"value": value}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            # A timed-out action intentionally outlives its caller.
            if not self.path.endswith("/actions"):
                raise

    def do_GET(self):  # noqa: vulture
        FakeWDA.requests_seen.append(("GET", self.path))
        if self.path == "/status":
            value = {"ready": True}
            if FakeWDA.os_version:
                value["os"] = {"name": "iOS", "version": FakeWDA.os_version}
            self._reply(value)
        elif self.path == "/wda/locked":
            self._reply(FakeWDA.locked)
        elif self.path == "/screenshot":
            self._reply(base64.b64encode(FAKE_PNG).decode())
        elif self.path.endswith("/window/size"):
            if self._session_dead():
                return
            self._reply({"width": 390, "height": 844})
        elif self.path.endswith("/source?format=json"):
            self._reply({"type": "App", "children": []})
        elif self.path.endswith("/wda/activeAppInfo"):
            self._reply(
                {"bundleId": getattr(FakeWDA, "front", "com.apple.springboard")}
            )
        else:
            self._reply({"error": "unknown command", "message": self.path}, 404)

    def do_POST(self):  # noqa: vulture
        FakeWDA.requests_seen.append(("POST", self.path))
        length = int(self.headers.get("Content-Length") or 0)
        self.payload = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/session":
            FakeWDA.session_counter += 1
            sid = f"sess-{FakeWDA.session_counter}"
            FakeWDA.valid_sessions = {sid}  # real WDA: a new session evicts the old
            self._reply({"sessionId": sid})
        elif self.path.endswith("/actions") or self.path.endswith("/wda/keys"):
            if self._session_dead():
                return
            FakeWDA.last_actions = self.payload
            sid = self.path.split("/")[2]
            if sid in FakeWDA.hanging_sessions:
                # XCTest's snapshot timeout: the real one blocks ~16s before
                # it answers at all (measured on device 2026-08-14).
                time.sleep(FakeWDA.hang_seconds)
            if sid in FakeWDA.infinity_sessions:
                self._reply(
                    {
                        "error": "unknown error",
                        "message": "Invalid parameter not satisfying: "
                        "point.x != INFINITY && point.y != INFINITY",
                    },
                    500,
                )
                return
            self._reply(None)
        elif self.path.endswith("/wda/apps/launch"):
            self._reply(None)
        elif self.path.endswith("/wda/performIoHidEvent"):
            if self._session_dead():
                return
            FakeWDA.last_hid = self.payload
            if FakeWDA.hid_locks:
                FakeWDA.locked = True
            self._reply(None)
        elif self.path.endswith("/wda/setPasteboard"):
            if self._session_dead():
                return
            FakeWDA.pasteboard = self.payload.get("content", "")
            self._reply(None)
        elif self.path.endswith("/wda/getPasteboard"):
            if self._session_dead():
                return
            self._reply(getattr(FakeWDA, "pasteboard", ""))
        elif self.path.endswith("/appium/settings"):
            if FakeWDA.fail_settings:
                self._reply({"error": "unknown error", "message": "no settings"}, 500)
                return
            FakeWDA.last_settings = self.payload.get("settings")
            self._reply(None)
        elif self.path in ("/wda/homescreen", "/wda/lock"):
            FakeWDA.front = "com.apple.springboard"
            self._reply(None)
        elif self.path.endswith("/wda/apps/activate"):
            FakeWDA.front = self.payload.get("bundleId")
            self._reply(None)
        else:
            self._reply({"error": "unknown command", "message": self.path}, 404)

    def _session_dead(self):
        if FakeWDA.kill_next_session:
            FakeWDA.kill_next_session = False
            self._reply({"error": "invalid session id", "message": "session gone"}, 404)
            return True
        sid = self.path.split("/")[2] if self.path.startswith("/session/") else None
        if sid and sid not in FakeWDA.valid_sessions:
            self._reply({"error": "invalid session id", "message": "session gone"}, 404)
            return True
        return False


@contextmanager
def serving(handler):
    if issubclass(handler, FakeWDA):
        FakeWDA.reset()
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()

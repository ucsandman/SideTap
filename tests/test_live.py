"""The viewer's real-time socket: protocol, safety rules and fallback. No phone."""

import base64
import json
import os
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from phone_harness import helpers, live, realtime, viewer  # noqa: E402

JS = Path(live.__file__).with_name("live.js")
HTML = Path(live.__file__).with_name("viewer.html")


class FakeEngine:
    """Everything live.py asks of realtime.Engine."""

    def __init__(self):
        self.sent, self.subs = [], []
        self.info = {
            "size": (1000, 2000),
            "keymap": {"a": (4, False), "s": (22, False)},
        }
        self.counts = {"frames": 0, "bytes": 0}  # noqa: vulture
        self.live = True
        self.answer = True

    @property  # noqa: vulture
    def viewers(self):  # noqa: vulture
        return len(self.subs)

    def subscribe(self):  # noqa: vulture
        sub = realtime.Subscriber(lambda: None)
        self.subs.append(sub)
        return sub

    def unsubscribe(self, sub):  # noqa: vulture
        sub.close()
        self.subs.remove(sub)

    def request_key(self):  # noqa: vulture
        self.sent.append(("request_key",))

    def touch(self, phase, contacts):
        self.sent.append(("touch", phase, contacts, time.perf_counter()))

    def cancel_touch(self):  # noqa: vulture
        self.sent.append(("lift",))

    def can_type(self, text):  # noqa: vulture
        return all(c in self.info["keymap"] for c in text)

    def _done(self, *what):
        self.sent.append(what)
        future = Future()
        future.set_result(self.answer)
        return future

    def type_text(self, text):
        return self._done("text", text)

    def press_key(self, name, mods=()):
        return self._done("key", name, mods)

    def button(self, name):  # noqa: vulture
        return self._done("button", name)


@pytest.fixture
def world(monkeypatch):
    """A real viewer server in front of a fake engine."""
    eng, log, stop = FakeEngine(), [], {"on": False}
    monkeypatch.setattr(live, "ENGINE", eng)
    monkeypatch.setattr(live, "_append_activity", log.append)
    monkeypatch.setattr(live, "stop_engaged", lambda: stop["on"])
    monkeypatch.setattr(live.config, "LIVE_ENGINE", "auto")
    monkeypatch.setattr(viewer, "_ACTION_LOCK", threading.Lock())
    server = ThreadingHTTPServer(("127.0.0.1", 0), viewer.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    eng.log, eng.stop, eng.port = log, stop, server.server_port
    yield eng
    server.shutdown()
    server.server_close()


class Page:
    """A browser's half of the WebSocket, small."""

    def __init__(self, port, **headers):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        key = base64.b64encode(os.urandom(16)).decode()
        head = {
            "Host": f"127.0.0.1:{port}",
            "Origin": f"http://127.0.0.1:{port}",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": key,
            "Sec-WebSocket-Version": "13",
            **headers,
        }
        lines = "".join(f"{k}: {v}\r\n" for k, v in head.items())
        self.sock.sendall(f"GET /api/live HTTP/1.1\r\n{lines}\r\n".encode())
        self.file = self.sock.makefile("rb")
        self.status = self.file.readline().split()[1].decode()
        self.headers = {}
        while line := self.file.readline().strip():
            name, _, value = line.decode().partition(": ")
            self.headers[name] = value
        self.expected = live.accept_key(key)

    def raw(self, op, body, fin=True):
        mask = os.urandom(4)
        n = len(body)
        head = bytes([(0x80 if fin else 0) | op])
        head += bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack("!H", n)
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(body))
        self.sock.sendall(head + mask + data)

    def say(self, **msg):
        self.raw(1, json.dumps(msg).encode())

    def read(self):
        """-> (opcode, payload) or None once the server closed."""
        head = self.file.read(2)
        if len(head) < 2:
            return None
        n = head[1] & 127
        if n == 126:
            n = struct.unpack("!H", self.file.read(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self.file.read(8))[0]
        return head[0] & 15, self.file.read(n)

    def note(self, kind):
        """The next JSON note of this kind; stats and frames in between pass by."""
        while (got := self.read()) is not None:
            if got[0] == 1 and (msg := json.loads(got[1])).get("t") == kind:
                return msg
        raise AssertionError(f"closed before a {kind} note")

    def close(self):
        self.file.close()
        self.sock.close()


def until(check, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.005)
    return False


def kinds(eng):
    return [s[0] for s in eng.sent]


# ---- protocol ----------------------------------------------------------------
def test_the_handshake_is_the_one_from_the_rfc():
    assert live.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_frames_of_every_size_arrive_whole(world):
    page = Page(world.port)
    assert page.status == "101"
    assert page.headers["Sec-WebSocket-Accept"] == page.expected
    assert until(lambda: world.subs)
    for size in (10, 125, 126, 65535, 65536, 300000):
        world.subs[0].frame(True, bytes([size & 255]) * size)
        while (got := page.read())[0] != 2:
            pass
        assert len(got[1]) == size and got[1][:1] == bytes([size & 255])
    page.close()


def test_ping_gets_its_pong_and_split_messages_are_joined(world):
    page = Page(world.port)
    page.raw(9, b"hi")
    while (got := page.read())[0] != 10:
        pass
    assert got[1] == b"hi"
    page.raw(1, b'{"k":"s",', fin=False)
    page.raw(0, b'"s":"as"}')
    assert page.note("keys")["ok"] is True
    assert ("text", "as") in world.sent
    page.close()


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Host": "evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_another_site_cannot_open_the_socket(world, headers):
    # A WebSocket is exempt from CORS: this check is all that stands between any
    # web page and the phone.
    page = Page(world.port, **headers)
    assert page.status == "403"
    assert not world.subs
    page.close()


def test_off_means_off(world, monkeypatch):
    monkeypatch.setattr(live.config, "LIVE_ENGINE", "off")
    page = Page(world.port)
    assert page.status == "404" and not world.subs
    page.close()
    config = requests.get(f"http://127.0.0.1:{world.port}/api/config", timeout=5).json()
    assert config["live"] is False


@pytest.mark.parametrize(
    "junk",
    [b"not json", b"[]", b'{"k":"t"}', b'{"k":"t","p":0,"c":[["x",1]]}', b'"s"'],
)
def test_junk_lifts_the_finger_and_keeps_the_connection(world, junk):
    page = Page(world.port)
    page.say(k="t", p=0, c=[[0.5, 0.5]])
    page.raw(1, junk)
    assert until(lambda: "lift" in kinds(world))
    page.say(k="s", s="a")
    assert page.note("keys")["ok"] is True
    page.close()


# ---- one gesture at a time, and never a forgotten finger -----------------------
def test_a_tap_holds_the_phone_only_while_it_lasts(world):
    page = Page(world.port)
    page.say(k="t", p=0, c=[[0.25, 0.5]])
    assert until(lambda: world.sent)
    assert viewer._ACTION_LOCK.locked()
    page.say(k="t", p=2, c=[[0.25, 0.5]])
    assert until(lambda: not viewer._ACTION_LOCK.locked())
    assert until(lambda: world.log == ["live tap at 25%, 50%"]), world.log
    page.close()


def test_a_gesture_on_a_busy_phone_is_refused_not_queued(world):
    page = Page(world.port)
    with viewer._ACTION_LOCK:
        page.say(k="t", p=0, c=[[0.5, 0.5]])
        assert page.note("refused")["why"] == "busy"
        page.say(k="s", s="a")
        assert page.note("keys")["ok"] is False
    page.say(k="t", p=1, c=[[0.5, 0.6]])  # the rest of the refused gesture
    page.say(k="t", p=2, c=[[0.5, 0.6]])
    page.say(k="b", n="home")
    assert page.note("button")["ok"] is True
    assert kinds(world) == ["button"]
    page.close()


def test_stop_refuses_touch_typing_and_buttons(world):
    world.stop["on"] = True
    page = Page(world.port)
    page.say(k="t", p=0, c=[[0.5, 0.5]])
    assert page.note("refused")["why"] == "stopped"
    page.say(k="s", s="a")
    assert page.note("keys")["ok"] is False
    page.say(k="b", n="home")
    page.note("refused")
    assert world.sent == [] and not viewer._ACTION_LOCK.locked()
    page.close()


def test_a_page_that_dies_mid_drag_lets_go_of_the_phone(world):
    page = Page(world.port)
    page.say(k="t", p=0, c=[[0.5, 0.5]])
    assert until(lambda: world.sent)
    page.close()
    assert until(lambda: kinds(world)[-1] == "lift")
    assert until(lambda: not viewer._ACTION_LOCK.locked() and not world.subs)


def test_a_page_that_freezes_mid_drag_lets_go_too(world, monkeypatch):
    monkeypatch.setattr(live, "HELD_SILENCE", 0.2)
    page = Page(world.port)
    page.say(k="t", p=0, c=[[0.5, 0.5]])
    assert until(lambda: kinds(world)[-1:] == ["lift"])
    assert not viewer._ACTION_LOCK.locked()
    page.close()


# ---- typing -------------------------------------------------------------------
def test_typed_text_never_reaches_the_activity_log(world):
    page = Page(world.port)
    page.say(k="s", s="assa")
    assert page.note("keys")["ok"] is True
    page.say(k="key", n="a", m=["cmd"])
    page.note("keys")
    page.close()
    assert until(lambda: world.log)
    assert world.log == ["live type (5 chars)"]


def test_text_that_cannot_be_typed_whole_is_refused_whole(world):
    page = Page(world.port)
    page.say(k="s", s="aé")
    assert page.note("keys") == {"t": "keys", "ok": False, "n": 2}
    page.say(k="s", s="a" * (live.MAX_TEXT + 1))  # cutting it would lose text
    assert page.note("keys")["ok"] is False
    assert world.sent == []
    page.close()


def test_keys_the_phone_did_not_take_are_reported(world):
    world.answer = False
    page = Page(world.port)
    page.say(k="s", s="a")
    assert page.note("keys")["ok"] is False
    page.close()
    time.sleep(0.05)
    assert world.log == [], "an undelivered key was logged as typed"


# ---- the page -----------------------------------------------------------------
@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_live_js_parses():
    out = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


def test_the_page_asks_for_live_js_and_falls_back_without_it(world):
    base = f"http://127.0.0.1:{world.port}"
    r = requests.get(base + "/live.js", timeout=5)
    assert r.status_code == 200 and "javascript" in r.headers["Content-Type"]
    html = HTML.read_text(encoding="utf-8")
    assert html.index('src="/live.js"') < html.index("const canTouch")
    assert "if (cfg.live) startLive();" in html
    # When real time stops, the old stream takes the picture back.
    hook = html[html.index("function startLive()") : html.index("function showSpeed")]
    assert "poll();" in hook


def test_long_text_is_split_below_what_the_server_accepts():
    js = JS.read_text(encoding="utf-8")
    assert "s.slice(i, i + 200)" in js and live.MAX_TEXT >= 200


# ---- a wedged WDA under someone who is watching in real time --------------------
@pytest.mark.parametrize(
    ("watching", "link", "stopped"),
    [(True, "wedged", True), (True, "down", False), (False, "wedged", False)],
)
def test_the_watchdog_does_not_press_home_under_a_live_viewer(
    monkeypatch, watching, link, stopped
):
    asked = []

    class Probe:
        def is_up(self):
            return False

        def link_state(self):
            return link

    def decide(_now, **kw):
        asked.append(kw["stopped"])
        raise SystemExit

    monkeypatch.setattr(viewer, "WDAClient", lambda **_k: Probe())
    monkeypatch.setattr(viewer, "activity_file", lambda: Path("no-such-activity.log"))
    monkeypatch.setattr(viewer, "stop_engaged", lambda: False)
    monkeypatch.setattr(viewer.device, "lockdown_ready", lambda: True)
    monkeypatch.setattr(viewer, "_HEAL_POLL", 0)
    monkeypatch.setattr(viewer.live, "watching", lambda: watching)
    monkeypatch.setattr(viewer, "_should_heal", decide)
    with pytest.raises(SystemExit):
        viewer._heal_loop()
    assert asked == [stopped]


# ---- performance regression ----------------------------------------------------
def test_a_touch_crosses_the_server_within_10ms(world):
    page = Page(world.port)
    asked = []
    for i in range(60):
        asked.append(time.perf_counter())
        page.say(k="t", p=0 if i % 2 == 0 else 2, c=[[0.5, 0.5]])
        time.sleep(0.004)
    assert until(lambda: len(world.sent) == 60)
    ms = [(s[3] - t) * 1000 for s, t in zip(world.sent, asked)]
    assert statistics.median(ms) < 10, ms
    page.close()


def test_a_frame_crosses_the_server_within_10ms(world):
    page = Page(world.port)
    assert until(lambda: world.subs)
    ms = []
    for i in range(60):
        began = time.perf_counter()
        world.subs[0].frame(i == 0, b"x" * 12000)
        while page.read()[0] != 2:
            pass
        ms.append((time.perf_counter() - began) * 1000)
    assert statistics.median(ms) < 10, ms
    page.close()


# ---- Enter = Send, through /api/enter -----------------------------------------
class Wda:
    """The WebDriverAgent side of /api/enter."""

    def __init__(self, appears_at_look=1):
        self.looks, self.acts, self.at = 0, [], appears_at_look
        self.app = "com.example.chat"
        self.field = ["hello"]  # what each read of the compose field finds
        self.reads = 0

    def element_value(self, _eid):  # noqa: vulture
        self.reads += 1
        return self.field[min(self.reads, len(self.field)) - 1]

    def active_app(self):
        return {"bundleId": self.app}

    def set_wait_for_idle(self, seconds):
        self.acts.append(("idle", seconds))

    def find_first(self, chain):  # noqa: vulture
        if "messageBodyField" in chain:
            return "field"
        assert "Button" in chain and "send" in chain
        self.looks += 1
        return "id" if self.at and self.looks >= self.at else None

    def element_rect(self, _eid):  # noqa: vulture
        return {"x": 373, "y": 900, "width": 39, "height": 28}

    def tap(self, x, y):
        self.acts.append(("tap", x, y))

    def type_text(self, text):
        self.acts.append(("type", text))

    def source(self):  # noqa: vulture
        raise AssertionError("Enter must not read the whole screen")


def enter(world, monkeypatch, wda, body, watching=True):
    monkeypatch.setattr(viewer.Handler, "client", wda)
    monkeypatch.setattr(helpers, "client", lambda: wda)
    monkeypatch.setattr(helpers, "_window_size", lambda: (440.0, 956.0))
    if watching:
        world.subs.append(realtime.Subscriber(lambda: None))
    r = requests.post(f"http://127.0.0.1:{world.port}/api/enter", json=body, timeout=8)
    return r


def test_enter_finds_send_without_a_screen_read_and_taps_with_the_live_finger(
    world, monkeypatch
):
    wda = Wda()
    assert enter(world, monkeypatch, wda, {}).json() == {"ok": True, "sent": True}
    touches = [s for s in world.sent if s[0] == "touch"]
    assert [t[1] for t in touches] == [realtime.DOWN, realtime.UP]
    x, y = touches[0][2][0]
    assert abs(x - 392.5 / 440) < 1e-6 and abs(y - 914 / 956) < 1e-6
    assert not any(a[0] in ("tap", "type") for a in wda.acts)


def test_enter_right_after_typing_waits_for_the_send_button(world, monkeypatch):
    wda = Wda(appears_at_look=4)
    r = enter(world, monkeypatch, wda, {"typed_ago": 0.01})
    assert r.json()["sent"] is True and wda.looks == 4


def test_enter_long_after_typing_looks_once_and_returns(world, monkeypatch):
    wda = Wda(appears_at_look=0)
    r = enter(world, monkeypatch, wda, {"typed_ago": 5})
    assert r.json() == {"ok": True, "sent": False} and wda.looks == 1
    assert ("key", "Enter", ()) in world.sent
    assert not any(a[0] == "type" for a in wda.acts)


def test_enter_without_the_live_path_uses_wda_once(world, monkeypatch):
    wda = Wda()
    assert enter(world, monkeypatch, wda, {}, watching=False).json()["sent"]
    assert [a for a in wda.acts if a[0] == "tap"] == [("tap", 392.5, 914.0)]
    assert not world.sent


def test_an_unconfirmed_return_is_reported_and_not_typed_again(world, monkeypatch):
    world.answer = False
    wda = Wda()
    wda.app = "com.apple.MobileSMS"
    r = enter(world, monkeypatch, wda, {"typed_ago": 0})
    assert r.status_code >= 400
    assert not [s for s in world.sent if s[0] == "touch"]
    assert not any(a[0] == "type" for a in wda.acts)


def test_fresh_text_in_messages_is_sent_by_return_without_a_button(world, monkeypatch):
    wda = Wda()
    wda.app = "com.apple.MobileSMS"
    assert enter(world, monkeypatch, wda, {"typed_ago": 0.0}).json()["ok"]
    assert world.sent == [("key", "Enter", ())] and wda.looks == 0


def test_return_waits_until_the_phone_has_drawn_every_letter(world, monkeypatch):
    # "SideTap self test" arrived as "SideTap self te" (on device, 2027-01-01).
    wda = Wda()
    wda.app = "com.apple.MobileSMS"
    wda.field = ["see y", "see y", "see yo", "see you", "see you"]
    seen = []
    press = world.press_key
    world.press_key = lambda *a: (seen.append(wda.reads), press(*a))[1]
    enter(world, monkeypatch, wda, {"typed_ago": 0.0, "tail": "U"})
    assert seen == [5]


def test_a_long_text_still_being_drawn_is_waited_for(world, monkeypatch):
    wda = Wda()
    wda.app = "com.apple.MobileSMS"
    wda.field = ["word " * n + "a" for n in range(1, 30)]  # 1.5s of growth
    seen = []
    press = world.press_key
    world.press_key = lambda *a: (seen.append(wda.reads), press(*a))[1]
    enter(world, monkeypatch, wda, {"typed_ago": 0.0, "tail": "a"})
    assert seen == [30]


def test_a_rewritten_last_character_does_not_block_the_send(world, monkeypatch):
    wda = Wda()
    wda.app = "com.apple.MobileSMS"
    wda.field = ["say \u201chi\u201d"]  # iOS made the quotes curly
    start = time.monotonic()
    enter(world, monkeypatch, wda, {"typed_ago": 0.0, "tail": '"'})
    assert ("key", "Enter", ()) in world.sent and time.monotonic() - start < 3


def test_an_old_draft_in_messages_still_gets_its_send_button_tapped(world, monkeypatch):
    wda = Wda()  # nothing typed from here lately: the field may not have the caret
    wda.app = "com.apple.MobileSMS"
    assert enter(world, monkeypatch, wda, {}).json()["sent"] is True
    assert [s[0] for s in world.sent] == ["touch", "touch"]


def test_stop_keeps_enter_off_the_live_finger_and_keyboard(world, monkeypatch):
    world.stop["on"] = True
    wda = Wda()
    wda.app = "com.apple.MobileSMS"
    enter(world, monkeypatch, wda, {"typed_ago": 0})
    assert not world.sent  # WDA refuses and says why

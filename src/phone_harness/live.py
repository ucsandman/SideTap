"""The viewer's real-time connection: one WebSocket per open page.

Video goes out as binary messages exactly as realtime.py frames them, state and
stats as JSON text; the page's touches and keys come back in order on the same
socket. Stdlib only, like the rest of the viewer.

Everything that makes a human gesture safe on the WDA path holds here too: STOP
(checked per report inside the engine), one gesture on the phone at a time, a
gesture that cannot start now is dropped and never queued, and one activity
line per gesture that never contains what was typed.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
import select
import socket
import struct
import sys
import threading
import time

from . import config, realtime
from .wda_client import _append_activity, stop_engaged

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455
_MAX_MESSAGE = 64 * 1024  # far above any input message
# The page repeats a held position every 500ms. Silence this long with a finger
# down means the page froze or the connection died: lift it.
HELD_SILENCE = 2.0
_SEND_TIMEOUT = 10.0
_STATS_EVERY = 1.0
_TYPED_LOG_IDLE = 1.0  # a burst of typing is one activity line
MAX_TEXT = 500  # one message; the page splits longer text
_KEY_WAIT = 3.0  # the first key also attaches the keyboard (about 1s)

ENGINE: realtime.Engine | None = None
_ENGINE_LOCK = threading.Lock()


def engine() -> realtime.Engine:
    global ENGINE
    with _ENGINE_LOCK:
        if ENGINE is None:
            ENGINE = realtime.Engine(udid=config.SIDETAP_UDID, blocked=stop_engaged)
        return ENGINE


def enabled() -> bool:
    return config.LIVE_ENGINE != "off"


def watching() -> bool:
    """Is somebody looking at a live real-time picture right now?"""
    return bool(ENGINE and ENGINE.live and ENGINE.viewers)


def tap(x: float, y: float) -> bool:
    """Tap an upright screen fraction with the real-time finger. False when that
    path is off or STOP is on: the caller then uses WDA, which reports why.
    The caller holds the viewer's one-gesture lock."""
    if not watching() or stop_engaged():
        return False
    at = [(_fraction(x), _fraction(y))]
    ENGINE.touch(realtime.DOWN, at)
    time.sleep(config.WDA_TAP_HOLD_MS / 1000)
    ENGINE.touch(realtime.UP, at)
    _append_activity(f"live tap at {at[0][0] * 100:.0f}%, {at[0][1] * 100:.0f}%")
    return True


def type_now(text: str) -> bool:
    """Type on the real-time keyboard. False, with nothing typed, when it is off.
    Same lock rule as tap(). Once handed over it is never typed again by WDA:
    a slow answer may still have landed."""
    if not watching() or stop_engaged() or not ENGINE.can_type(text):
        return False
    if not ENGINE.type_text(text).result(_KEY_WAIT):
        raise RuntimeError("the phone did not confirm the key")
    _append_activity(f"live type ({len(text)} char{'' if len(text) == 1 else 's'})")
    return True


# ---- RFC 6455, the small part a browser needs --------------------------------
class Closed(Exception):
    pass


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()


def frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    return head + payload


class Reader:
    """Unmasks client frames. Reads the socket itself and not the handler's
    buffered rfile, which select() cannot see into."""

    def __init__(self, sock: socket.socket):
        self._sock, self._buf = sock, bytearray()
        self._parts, self._op = bytearray(), 0

    def _parse(self):
        buf = self._buf
        if len(buf) < 2:
            return None
        fin, op, n, at = buf[0] & 0x80, buf[0] & 15, buf[1] & 127, 2
        if not buf[1] & 0x80:
            raise Closed("unmasked client frame")
        if n == 126:
            if len(buf) < 4:
                return None
            n, at = struct.unpack_from("!H", buf, 2)[0], 4
        elif n == 127:
            raise Closed("message too large")
        if n + len(self._parts) > _MAX_MESSAGE:
            raise Closed("message too large")
        if len(buf) < at + 4 + n:
            return None
        mask, body = buf[at : at + 4], buf[at + 4 : at + 4 + n]
        del buf[: at + 4 + n]
        return fin, op, bytes(b ^ mask[i & 3] for i, b in enumerate(body))

    def next(self, timeout: float):
        """-> (opcode, payload), or None when nothing came within `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            got = self._parse()
            if got:
                fin, op, data = got
                if op >= 8:
                    return op, data
                if op:
                    self._op, self._parts = op, bytearray()
                self._parts += data
                if fin:
                    whole, self._parts = bytes(self._parts), bytearray()
                    return self._op, whole
                continue
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self._sock], [], [], left)[0]:
                return None
            try:
                more = self._sock.recv(65536)
            except OSError as exc:
                raise Closed(str(exc)) from exc
            if not more:
                raise Closed("gone")
            self._buf += more


# ---- what one page may do to the phone ---------------------------------------
def _fraction(value) -> float:
    v = float(value)
    if not math.isfinite(v):
        raise ValueError("not a position")
    return min(max(v, 0.0), 1.0)


class Hands:
    """One page's finger and keyboard, behind the viewer's one-gesture lock."""

    def __init__(self, eng: realtime.Engine, lock: threading.Lock, reply):
        self._eng, self._lock, self._reply = eng, lock, reply
        self.pressed = False
        self._from = self._to = (0.0, 0.0)
        self._fingers = 1
        self._began = 0.0
        self._typed, self._typed_at = 0, 0.0

    def _take(self) -> bool:
        """The phone, now or not at all: a live gesture is never queued."""
        if stop_engaged():
            self._reply({"t": "refused", "why": "stopped"})
            return False
        if self._lock.acquire(blocking=False):
            return True
        self._reply({"t": "refused", "why": "busy"})
        return False

    def touch(self, phase: int, contacts: list) -> None:
        points = [(_fraction(x), _fraction(y)) for x, y in contacts[:2]]
        if not points or phase not in (0, 1, 2):
            return
        if phase == realtime.DOWN:
            self.release()
            if not self._take():
                return
            self.pressed, self._began = True, time.monotonic()
            self._from, self._fingers = points[0], len(points)
        elif not self.pressed:
            return  # the gesture was refused or already lifted
        self._to = points[0]
        self._eng.touch(phase, points)
        if phase == realtime.UP:
            self._end()

    def release(self) -> None:
        """Lift a finger whose page stopped talking. Safe to call any time."""
        if self.pressed:
            self._eng.cancel_touch()
            self._end()

    def _end(self) -> None:
        self.pressed = False
        self._lock.release()
        _append_activity(self._summary())

    def _summary(self) -> str:
        (x1, y1), (x2, y2) = self._from, self._to
        w, h = self._eng.info.get("size", (0, 0))
        at = f"{x1 * 100:.0f}%, {y1 * 100:.0f}%"
        if self._fingers > 1:
            return f"live pinch at {at}"
        if math.hypot((x2 - x1) * w, (y2 - y1) * h) > 30:  # 10 points
            return f"live swipe {at} to {x2 * 100:.0f}%, {y2 * 100:.0f}%"
        held = time.monotonic() - self._began
        return f"live {'long press' if held > 0.5 else 'tap'} at {at}"

    def _keys(self, send, count: int) -> None:
        ok = False
        if not self.pressed and self._take():
            try:
                # Held until the phone has the keys, so a WDA action that reads
                # or replaces the field cannot start in the middle of a word.
                with contextlib.suppress(Exception):
                    ok = bool(send().result(_KEY_WAIT))
            finally:
                self._lock.release()
        if ok:
            self._typed += count
            self._typed_at = time.monotonic()
        self._reply({"t": "keys", "ok": ok, "n": count})

    def text(self, text: str) -> None:
        # Too long is refused whole: typing part of it and saying "ok" loses text.
        if len(text) > MAX_TEXT or not self._eng.can_type(text):
            self._reply({"t": "keys", "ok": False, "n": len(text)})
            return
        self._keys(lambda: self._eng.type_text(text), len(text))

    def key(self, name: str, mods: list) -> None:
        mods = tuple(m for m in mods if m in realtime.MODIFIERS)
        if name in realtime.KEYS or name in (self._eng.info.get("keymap") or {}):
            self._keys(lambda: self._eng.press_key(name, mods), 1)

    def button(self, name: str) -> None:
        if name not in realtime.BUTTONS or self.pressed or not self._take():
            return
        ok = False
        try:
            with contextlib.suppress(Exception):
                ok = bool(self._eng.button(name).result(_KEY_WAIT))
        finally:
            self._lock.release()
        if ok:
            _append_activity(f"live {name}")
        self._reply({"t": "button", "name": name, "ok": ok})

    def tick(self, final: bool = False) -> None:
        """Log a finished burst of typing. The count only: it can be a passcode."""
        idle = time.monotonic() - self._typed_at > _TYPED_LOG_IDLE
        if self._typed and (final or idle):
            n, self._typed = self._typed, 0
            _append_activity(f"live type ({n} char{'' if n == 1 else 's'})")


def handle(hands: Hands, msg: dict) -> None:
    kind = msg.get("k")
    if kind == "t":
        hands.touch(int(msg["p"]), list(msg["c"]))
    elif kind == "s":
        hands.text(str(msg["s"]))
    elif kind == "key":
        hands.key(str(msg["n"]), list(msg.get("m") or []))
    elif kind == "b":
        hands.button(str(msg["n"]))


# ---- the connection ----------------------------------------------------------
def serve(handler, lock: threading.Lock) -> None:
    """Take over a viewer request and run it until the page goes away.

    The caller has already passed the request through the origin guard.
    """
    handler.close_connection = True
    key = handler.headers.get("Sec-WebSocket-Key")
    if (handler.headers.get("Upgrade") or "").lower() != "websocket" or not key:
        handler._json({"error": "websocket only"}, 400)
        return
    handler.send_response(101)
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_key(key))
    handler.end_headers()
    sock = handler.connection
    sock.settimeout(_SEND_TIMEOUT)

    eng = engine()
    sub = eng.subscribe()
    sender = threading.Thread(target=_send_loop, args=(sock, sub, eng), daemon=True)
    sender.start()
    hands = Hands(eng, lock, sub.note)
    reader = Reader(sock)
    try:
        while not sub.closed:
            got = reader.next(HELD_SILENCE if hands.pressed else 1.0)
            hands.tick()
            if got is None:
                hands.release()  # silent for HELD_SILENCE with a finger down
                continue
            op, data = got
            if op == 8:
                break
            if op == 9:
                sub.note({"pong": data.hex()})
            elif op == 1:
                try:
                    msg = json.loads(data)
                    if msg.get("k") == "sync":  # its decoder starts over
                        sub.resync()
                        eng.request_key()
                    else:
                        handle(hands, msg)
                except (ValueError, KeyError, TypeError, AttributeError):
                    hands.release()  # unreadable: never leave a finger down
    except (Closed, OSError):
        pass
    finally:
        hands.release()
        hands.tick(final=True)
        eng.unsubscribe(sub)
        sender.join(1)


def _send_loop(sock, sub, eng) -> None:
    stats = Stats(eng, sub)
    try:
        while not sub.closed:
            item = sub.get(0.5)
            if isinstance(item, dict):
                if "pong" in item:
                    sock.sendall(frame(10, bytes.fromhex(item["pong"])))
                else:
                    sock.sendall(frame(1, json.dumps(item).encode()))
            elif item:
                sock.sendall(frame(2, item))
            note = stats.due()
            if note:
                sock.sendall(frame(1, json.dumps(note).encode()))
    except OSError:
        sub.close()


class Stats:
    """Once a second, what the overlay cannot measure from inside the page."""

    def __init__(self, eng, sub):
        self._eng, self._sub = eng, sub
        self._at = time.monotonic()
        self._last = self._now()

    def _now(self) -> tuple:
        c = self._eng.counts
        return c["frames"], c["bytes"], time.process_time()

    def due(self) -> dict | None:
        now = time.monotonic()
        span = now - self._at
        if span < _STATS_EVERY:
            return None
        new = self._now()
        frames, size, cpu = (b - a for a, b in zip(self._last, new))
        self._at, self._last = now, new
        return {
            "t": "stats",
            "fps": round(frames / span, 1),
            "mbps": round(size * 8 / span / 1e6, 2),
            "cpu": round(cpu / span * 100, 1),  # percent of one core
            "mem": memory_mb(),
            "dropped": self._sub.dropped,
        }


def memory_mb() -> float | None:
    """This process's working set. None where it cannot be read cheaply."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS
        _fields_ = [  # noqa: vulture
            ("cb", wintypes.DWORD),
            ("faults", wintypes.DWORD),
            ("peak", ctypes.c_size_t),
            ("now", ctypes.c_size_t),
            ("rest", ctypes.c_size_t * 6),
        ]

    counters = Counters()
    get = ctypes.windll.kernel32.K32GetProcessMemoryInfo
    get.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    if not get(wintypes.HANDLE(-1), ctypes.byref(counters), ctypes.sizeof(counters)):
        return None
    return round(counters.now / 1e6, 1)

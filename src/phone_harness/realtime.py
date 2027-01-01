"""Real-time screen and input over Apple's CoreDevice services (iOS 27+).

The phone's own hardware encoder streams HEVC and its HID service takes touches
and keys directly, through an in-process USB tunnel (pymobiledevice3). Neither
WebDriverAgent nor its 7-day signature is involved, so this path is both faster
and independent of the WDA link. WDA stays the path for agents (it reads the UI
tree) and the fallback for phones that do not offer these services.

This module knows nothing about HTTP or browsers (live.py does) and nothing
about WDA. One Engine owns one asyncio loop on one thread; every public method
is safe to call from any other thread.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import struct
import threading
import time
from concurrent.futures import Future
from typing import Callable

OFF, STARTING, LIVE, FAILED, UNAVAILABLE = (
    "off",
    "starting",
    "live",
    "failed",
    "unavailable",
)

MIN_IOS = 27
LINGER_SECONDS = 10.0  # keep the stream up this long after the last viewer left
# iOS sends an RTCP sender report every second even on a still screen, so
# silence this long means the stream is gone, not that nothing moved.
SILENCE_SECONDS = 5.0
START_TIMEOUT = 20.0
RETRY_SECONDS = (2.0, 5.0, 15.0, 30.0)
# A touch sent before the phone re-matches its input surfaces against the new
# stream is dropped by iOS without a word.
HID_SETTLE = 0.5
# A modifier sent sooner than this after the keyboard attaches stays latched: the
# whole first phrase came out in capitals (+0 s failed on every cold attach, +0.3
# and up did not, measured 2027-01-01). Plain keys do not wait.
KEYBOARD_SETTLE = 0.6
# Shortest contact the phone is given. 12ms landed 6 of 6 on device and the WDA
# path holds 80; a mouse click can be shorter than either.
MIN_CONTACT = 0.03
# An input older than this when its turn comes is no longer aimed at the screen
# the human saw: its whole gesture is dropped, never replayed.
STALE_SECONDS = 0.25
# The on-screen keyboard is hidden while a hardware keyboard is attached, so
# ours is attached by the first key and detached once typing stops.
KEYBOARD_IDLE = 45.0
# iOS gives at most about one key frame a second (1.1s apart, measured), so a
# resync can freeze the picture that long. A viewer that stalled briefly does
# better decoding its way back to now (the decoder runs far above 60fps and only
# the newest picture is painted); past a full second the resync is cheaper.
QUEUE_FRAMES = 60

DOWN, MOVE, UP = 0, 1, 2
EDGE_TOP, EDGE_LEFT, EDGE_BOTTOM, EDGE_RIGHT = 1, 2, 3, 4
# Touches that START inside these strips (fraction of the upright screen) are
# system gestures: the ordinary touch surface cannot open Home, the app
# switcher, Notifications or Control Center, the edge digitizer can.
EDGE_STRIP_BOTTOM = 0.012
EDGE_STRIP_TOP = 0.006

KEYS = {
    "Enter": 0x28,
    "Escape": 0x29,
    "Backspace": 0x2A,
    "Tab": 0x2B,
    "Delete": 0x4C,
    "Home": 0x4A,
    "End": 0x4D,
    "PageUp": 0x4B,
    "PageDown": 0x4E,
    "ArrowRight": 0x4F,
    "ArrowLeft": 0x50,
    "ArrowDown": 0x51,
    "ArrowUp": 0x52,
}
MODIFIERS = {"ctrl": 0xE0, "shift": 0xE1, "alt": 0xE2, "cmd": 0xE3}
# A "\n" inside text is a line break, so it goes out as Shift+Return: a bare
# Return SENDS in Messages (docs/ERRORS.md, 2027-01-01). Enter itself is
# press_key("Enter").
CONTROL_KEYS = {"\b": (KEYS["Backspace"], False), "\n": (KEYS["Enter"], True)}
BUTTONS = {"home": (0x0C, 0x40), "lock": (0x0C, 0x30)}


class Unavailable(Exception):
    """This phone or this install cannot do it; retrying will not change that."""


def edge_for(u: float, v: float) -> int:
    """The system edge a touch starting at upright (u, v) belongs to, or 0."""
    if v >= 1 - EDGE_STRIP_BOTTOM:
        return EDGE_BOTTOM
    if v <= EDGE_STRIP_TOP:
        return EDGE_TOP
    return 0


def to_native(u: float, v: float, rotation: int) -> tuple[float, float]:
    """Upright screen fraction -> the panel's own portrait fraction.

    `rotation` is how far clockwise a captured frame is turned to be upright.
    """
    u, v = min(max(u, 0.0), 1.0), min(max(v, 0.0), 1.0)
    return {90: (v, 1 - u), 180: (1 - u, 1 - v), 270: (1 - v, u)}.get(
        rotation % 360, (u, v)
    )


def rotate_edge(edge: int, rotation: int) -> int:
    """Upright edge -> the panel's own edge, same convention as to_native."""
    ring = [EDGE_TOP, EDGE_RIGHT, EDGE_BOTTOM, EDGE_LEFT]
    if edge not in ring:
        return 0
    return ring[(ring.index(edge) - rotation // 90) % 4]


def key_reports(text: str, table: dict) -> list[tuple[int, ...]]:
    """The whole-set key reports that type `text`. KeyError on an unmapped char.

    Shift goes out in a report of its own first: iOS ignores a modifier that
    arrives together with the key it modifies (every capital came out lower
    case, measured 2027-01-01).
    """
    shift = MODIFIERS["shift"]
    out: list[tuple[int, ...]] = []
    for ch in text:
        usage, shifted = table[ch]
        if shifted:
            out += [(shift,), (shift, usage), (shift,), ()]
        else:
            out += [(usage,), ()]
    return out


class AccessUnits:
    """RTP packets in, whole frames out.

    A lost packet ruins its own frame and every later one that refers to it, so
    a gap drops everything up to the next key frame; the caller asks for one.
    """

    def __init__(self, depacketize: Callable, is_key: Callable):
        self._depacketize, self._is_key = depacketize, is_key
        self._fu, self._nals = bytearray(), []
        self._last: int | None = None
        self.need_key = True
        self.params: dict[int, bytes] = {}  # VPS 32, SPS 33, PPS 34
        self.params_changed = False
        self.gaps = 0

    def push(self, packet: bytes, payload: bytes):
        """-> (key, rtp_timestamp, [nal, ...]) when `packet` completes a frame."""
        seq = struct.unpack_from("!H", packet, 2)[0]
        if self._last is not None and seq != (self._last + 1) & 0xFFFF:
            self.gaps += 1
            self._fu.clear()
            self._nals.clear()
            self.need_key = True
        self._last = seq
        found: list[bytes] = []
        self._depacketize(payload, self._fu, found)
        self._nals += [n for n in found if n]
        if not packet[1] >> 7:
            return None
        nals, self._nals = self._nals, []
        key = False
        for nal in nals:
            kind = (nal[0] >> 1) & 63
            if kind in (32, 33, 34) and self.params.get(kind) != nal:
                self.params[kind] = nal
                self.params_changed = True
            key = key or self._is_key(kind)
        if not nals or (self.need_key and not key):
            return None
        self.need_key = False
        return key, struct.unpack_from("!I", packet, 4)[0], nals


class Subscriber:
    """One viewer's outbox: notes in order, video latest-wins.

    A viewer that falls behind loses the queued frames and restarts from a
    fresh key frame. Old frames are never worth showing, and a delta frame
    without its predecessors is not decodable at all.
    """

    def __init__(self, want_key: Callable[[], None]):
        self._cond = threading.Condition()
        self._notes: collections.deque = collections.deque(maxlen=64)
        self._frames: collections.deque = collections.deque()
        self._want_key = want_key
        self._need_key = True
        self._closed = False
        self._begun = False
        self.dropped = 0

    def note(self, obj: dict) -> None:
        with self._cond:
            self._notes.append(obj)
            self._cond.notify()

    def frame(self, key: bool, data: bytes) -> None:
        ask = False
        with self._cond:
            if len(self._frames) >= QUEUE_FRAMES:
                self.dropped += len(self._frames)
                self._frames.clear()
                self._need_key = ask = not key
            if self._need_key and not key:
                self.dropped += self._begun  # before its first picture: not a loss
            else:
                self._need_key, self._begun = False, True
                self._frames.append(data)
                self._cond.notify()
        if ask:
            self._want_key()

    def resync(self) -> None:
        """The stream restarted: what is queued belongs to the old one."""
        with self._cond:
            self._frames.clear()
            self._need_key, self._begun = True, False

    def get(self, timeout: float):
        """Next dict (note) or bytes (frame); None on timeout or close."""
        with self._cond:
            if not (self._notes or self._frames or self._closed):
                self._cond.wait(timeout)
            if self._notes:
                return self._notes.popleft()
            return self._frames.popleft() if self._frames else None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()

    @property
    def closed(self) -> bool:
        return self._closed


class Engine:
    """Starts with the first viewer, stops a little after the last one.

    `blocked` is the kill switch: read before every single report, and polled
    while a finger is down, so STOP lifts the finger instead of waiting for it.
    """

    def __init__(
        self,
        udid: str | None = None,
        blocked: Callable[[], bool] = lambda: False,
        link_factory: Callable | None = None,
    ):
        self._udid, self._blocked = udid, blocked
        self._link_factory = link_factory or CoreDeviceLink
        self._lock = threading.Lock()
        self._subs: list[Subscriber] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._inbox: asyncio.Queue | None = None
        self._link = None
        self._last_left = 0.0
        self.state, self.reason = OFF, ""
        self.info: dict = {}
        self._config: dict | None = None
        # input state, loop thread only
        self._down_at = 0.0
        self._contacts: list[tuple[float, float]] = []
        self._edge = 0
        self._dead_gesture = False
        self._held_keys = False
        self._key_at = 0.0
        self.counts: collections.Counter = collections.Counter()

    # ---- any thread ---------------------------------------------------------
    def subscribe(self) -> Subscriber:
        sub = Subscriber(self.request_key)
        with self._lock:
            self._subs.append(sub)
            sub.note(self._state_note())
            if self._config:
                sub.note(self._config)
            if self._loop is None:
                ready = threading.Event()
                threading.Thread(
                    target=self._thread, args=(ready,), name="realtime", daemon=True
                ).start()
                ready.wait(5)
        self._call(self._wake_up)
        self.request_key()
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub.close()
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
            self._last_left = time.monotonic()
        self._call(self._wake_up)

    @property
    def viewers(self) -> int:
        return len(self._subs)

    @property
    def live(self) -> bool:
        return self.state == LIVE

    def request_key(self) -> None:
        self._call(self._ask_key)

    def touch(self, phase: int, contacts: list[tuple[float, float]]) -> None:
        """Contacts are upright screen fractions. Moves may be coalesced; a
        down and an up never are."""
        self._put(("touch", time.monotonic(), phase, contacts, None))

    def cancel_touch(self) -> None:
        """Lift whatever is down. For a viewer that vanished mid-gesture."""
        self._put(("lift", time.monotonic(), None, None, None))

    def button(self, name: str) -> Future:
        return self._put(("button", time.monotonic(), name, None, Future()))

    def type_text(self, text: str) -> Future:
        """Resolves to True once every key was handed to the phone."""
        return self._put(("text", time.monotonic(), text, None, Future()))

    def press_key(self, name: str, mods: tuple[str, ...] = ()) -> Future:
        return self._put(("key", time.monotonic(), name, mods, Future()))

    def can_type(self, text: str) -> bool:
        table = self.info.get("keymap") or {}
        return self.live and bool(text) and all(ch in table for ch in text)

    def _put(self, item):
        future = item[4]
        if not self.live or not self._call(self._inbox.put_nowait, item):
            if future:
                future.set_result(False)
        return future

    def _call(self, fn, *args) -> bool:
        loop = self._loop
        if loop is None:
            return False
        try:
            loop.call_soon_threadsafe(fn, *args)
            return True
        except RuntimeError:  # loop closed
            return False

    # ---- loop thread --------------------------------------------------------
    def _thread(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._wake, self._inbox = asyncio.Event(), asyncio.Queue()
        self._loop = loop
        ready.set()
        loop.run_until_complete(self._supervise())

    def _wake_up(self) -> None:
        self._wake.set()

    def _ask_key(self) -> None:
        if self._link:
            self._link.want_key = True

    def _state_note(self) -> dict:
        return {"t": "state", "state": self.state, "reason": self.reason}

    def _set_state(self, state: str, reason: str = "") -> None:
        with self._lock:
            self.state, self.reason = state, reason
            subs = list(self._subs)
        for sub in subs:
            sub.note(self._state_note())

    async def _supervise(self) -> None:
        tries = 0
        while True:
            while not self._subs:
                self._wake.clear()
                await self._wake.wait()
            began = time.monotonic()
            try:
                self._set_state(STARTING)
                await self._session()
                self._set_state(OFF)
                tries = 0
                continue
            except Unavailable as exc:
                self._set_state(UNAVAILABLE, str(exc))
                # Only a new viewer asks again; the phone may be another one.
                known = list(self._subs)
                while all(s in known for s in self._subs) and self._subs:
                    self._wake.clear()
                    await self._wake.wait()
                continue
            except Exception as exc:
                if time.monotonic() - began > 60:
                    tries = 0
                self._set_state(FAILED, f"{type(exc).__name__}: {exc}"[:300])
            delay = RETRY_SECONDS[min(tries, len(RETRY_SECONDS) - 1)]
            tries += 1
            await asyncio.sleep(delay)

    async def _session(self) -> None:
        link = self._link_factory(self._udid)
        tasks: list[asyncio.Task] = []
        try:
            self.info = await asyncio.wait_for(link.open(), START_TIMEOUT)
            self._link = link
            while not self._inbox.empty():  # aimed at the stream that died
                self._settle(self._inbox.get_nowait(), False)
            self._reset_input()
            for sub in list(self._subs):
                sub.resync()
            self._config = None
            self._set_state(LIVE)
            tasks = [
                asyncio.ensure_future(c)
                for c in (
                    link.receive(self._on_frame),
                    link.reports(),
                    link.watch_rotation(self._on_rotation),
                    self._input_loop(),
                    self._watch(link),
                )
            ]
            # _watch returns normally once nobody is looking; anything else
            # that ends, ends the session with its error.
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self._link = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await self._lift(link)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(link.close(), 8)

    async def _watch(self, link) -> None:
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            if (self._contacts or self._held_keys) and self._blocked():
                await self._lift(link)
                self._dead_gesture = True
            if now - link.heard > SILENCE_SECONDS:
                raise ConnectionError("the phone stopped sending its screen")
            if self._key_at and now - self._key_at > KEYBOARD_IDLE:
                self._key_at = 0.0
                await link.close_keyboard()
            if not self._subs and now - self._last_left > LINGER_SECONDS:
                return

    # ---- video --------------------------------------------------------------
    def _on_frame(self, key: bool, stamp: int, nals: list[bytes], config) -> None:
        if config:
            self._config = {"t": "config", **config, **self._geometry()}
            for sub in list(self._subs):
                sub.note(self._config)
        self.counts["frames"] += 1
        # kind, key, rtp time, arrival on the PC clock in ms, then hvcC-style NALs
        head = struct.pack("!BBId", 1, int(key), stamp, time.time() * 1000)
        data = head + b"".join(len(n).to_bytes(4, "big") + n for n in nals)
        self.counts["bytes"] += len(data)
        for sub in list(self._subs):
            sub.frame(key, data)

    def _geometry(self) -> dict:
        w, h = self.info.get("size", (0, 0))
        return {
            "width": w,
            "height": h,
            "rotation": self.info.get("rotation", 0),
            "keys": bool(self.info.get("keymap")),
        }

    def _on_rotation(self, rotation: int) -> None:
        if rotation == self.info.get("rotation"):
            return
        self.info["rotation"] = rotation
        if self._config:
            self._config = {**self._config, "rotation": rotation}
        for sub in list(self._subs):
            sub.note({"t": "rotation", "rotation": rotation})

    # ---- input --------------------------------------------------------------
    def _reset_input(self) -> None:
        self._contacts, self._edge, self._dead_gesture = [], 0, True
        self._held_keys, self._key_at, self._down_at = False, 0.0, 0.0

    @staticmethod
    def _settle(item, ok: bool) -> None:
        if item[4] and not item[4].done():
            item[4].set_result(ok)

    async def _input_loop(self) -> None:
        held = None
        while True:
            item = held or await self._inbox.get()
            held = None
            # Newest position wins, but only across adjacent moves: never past
            # a down, an up or a key.
            while item[0] == "touch" and item[2] == MOVE and not self._inbox.empty():
                nxt = self._inbox.get_nowait()
                if nxt[0] == "touch" and nxt[2] == MOVE:
                    item = nxt
                    self.counts["coalesced"] += 1
                else:
                    held = nxt
                    break
            ok = False
            try:
                ok = await self._apply(item)
            finally:
                self._settle(item, ok)

    async def _apply(self, item) -> bool:
        kind, at, a, b, _ = item
        link = self._link
        if link is None:
            return False
        if kind == "lift":
            await self._lift(link)
            self._dead_gesture = True
            return True
        if self._blocked():
            await self._lift(link)
            self._dead_gesture = True
            return False
        stale = time.monotonic() - at > STALE_SECONDS
        if kind == "touch":
            return await self._touch(link, a, b, stale)
        if stale and kind == "button":
            return False
        if kind == "button":
            await link.button(*BUTTONS[a])
            return True
        if kind == "text":
            reports = key_reports(a, self.info["keymap"])
        else:
            mods = tuple(MODIFIERS[m] for m in b)
            usage = KEYS[a] if a in KEYS else self.info["keymap"][a][0]
            reports = ([mods] if mods else []) + [(*mods, usage)]
            reports += ([mods] if mods else []) + [()]
        self._key_at = time.monotonic()
        for report in reports:
            # Halfway through a long text STOP still means stop.
            if self._blocked():
                await self._lift(link)
                return False
            self._held_keys = bool(report)
            await link.keys(report)
        self._key_at = time.monotonic()
        return True

    async def _touch(self, link, phase: int, contacts, stale: bool) -> bool:
        if phase == DOWN:
            if self._contacts:  # a lost up; never leave two gestures entangled
                await self._lift(link)
            self._dead_gesture = stale
            if stale:
                self.counts["stale"] += 1
                return False
            self._edge = edge_for(*contacts[0]) if len(contacts) == 1 else 0
            self._down_at = time.monotonic()
        elif self._dead_gesture or not self._contacts:
            return False
        rotation = self.info.get("rotation", 0)
        native = [to_native(u, v, rotation) for u, v in contacts]
        if phase == UP:
            wait = self._down_at + MIN_CONTACT - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        before = self._contacts
        self._contacts = [] if phase == UP else native
        if self._edge:
            await link.edge_touch(phase, *native[0], rotate_edge(self._edge, rotation))
        else:
            await link.touch(phase, native, len(before))
        self.counts["touches"] += 1
        return True

    async def _lift(self, link) -> None:
        """Release every finger and key that is down."""
        if self._contacts:
            last, self._contacts = self._contacts, []
            if self._edge:
                edge = rotate_edge(self._edge, self.info.get("rotation", 0))
                await link.edge_touch(UP, *last[0], edge)
            else:
                await link.touch(UP, last, len(last))
        if self._held_keys:
            self._held_keys = False
            await link.keys(())


class CoreDeviceLink:
    """The one class that talks to the phone. Loop thread only."""

    def __init__(self, udid: str | None):
        self._udid = udid
        self._tunnel = self._rsd = self._display = None
        self._transport = self._hid = self._indigo = None
        self._kbd = self._kbd_id = None
        self.heard = 0.0
        self.want_key = False
        self._high = 0
        self._fir = 0

    async def open(self) -> dict:
        # Imported here: an older pymobiledevice3, or none, must cost the
        # viewer nothing but this feature.
        try:
            from pymobiledevice3.remote.core_device import device_info as di
            from pymobiledevice3.remote.core_device import hid_service as hs
            from pymobiledevice3.remote.core_device import rtp
            from pymobiledevice3.remote.core_device import screen_stream as ss
            from pymobiledevice3.remote.core_device.display_service import (
                DisplayService,
            )
            from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

            need = (
                ss.hevc_decoder_configuration_record,
                ss.open_media_receiver,
                hs.build_multitouch_report,
                hs.ASCII_TO_HID,
                rtp.rtcp_receiver_report,
                di.display_rotation,
            )
        except (ImportError, AttributeError) as exc:
            raise Unavailable(
                "needs a newer pymobiledevice3: pip install -r requirements.txt"
            ) from exc
        del need
        self._di, self._hs, self._rtp, self._ss = di, hs, rtp, ss
        self._tunnel = UserspaceRsdTunnel(serial=self._udid)
        self._rsd = rsd = await self._tunnel.aopen()
        version = str(rsd.product_version)
        if int(version.split(".")[0]) < MIN_IOS:
            raise Unavailable(
                f"this phone runs iOS {version}; real-time mode needs iOS {MIN_IOS}"
            )
        offered = (rsd.peer_info or {}).get("Services", {})
        for name in (
            DisplayService.SERVICE_NAME,
            hs.UniversalHIDServiceService.SERVICE_NAME,
            hs.IndigoHIDService.SERVICE_NAME,
        ):
            if name not in offered:
                # Not Unavailable: mounting the image (up() does) fixes it.
                raise ConnectionError(
                    "the iOS 27 developer image is not mounted on the phone"
                )
        async with di.DeviceInfoService(rsd) as info:
            display = di.select_display(await info.get_display_info())
        size = display.get("nativeSize") or (0, 0)
        language = ""
        with contextlib.suppress(Exception):
            values = await rsd.get_value("com.apple.international")
            language = str(values.get("Language") or "")

        self._display = DisplayService(rsd)
        await self._display.connect()
        self._transport, ip = ss.open_media_receiver(self._display, (8 << 20,))
        self._device = rsd.service.address[0]
        answer = await self._display.start_video_stream(
            ip, self._transport.port, self._device, allow_rtcp_fb=True
        )
        cfg = answer["connection"]["streamConfig"]
        self._ours, self._theirs = int(cfg["RemoteSSRC"]), int(cfg["LocalSSRC"])
        self._rtcp_port = int(cfg["SourcePort"])
        self.heard = time.monotonic()
        # Nobody can see these frames yet; receive() asks for a fresh key frame.
        drain = asyncio.ensure_future(self._drain())
        try:
            await asyncio.sleep(HID_SETTLE)
            self._hid = hs.UniversalHIDServiceService(rsd)
            await self._hid.connect()
            self._indigo = hs.IndigoHIDService(rsd)
            await self._indigo.connect()
        finally:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        return {
            "ios": version,
            "size": (int(size[0]), int(size[1])),
            "rotation": di.display_rotation(display) % 360,
            # Key codes name positions on a US layout. Any other layout would
            # type the wrong characters, so those phones keep the WDA path.
            "keymap": (
                {**hs.ASCII_TO_HID, **CONTROL_KEYS} if us_layout(language) else {}
            ),
        }

    async def _drain(self) -> None:
        while True:
            await self._transport.recv(65535)

    async def receive(self, on_frame: Callable) -> None:
        units = AccessUnits(self._ss.depacketize_hevc, self._ss.is_key_nal)
        asked = 0.0
        while True:
            data = await self._transport.recv(65535)
            self.heard = now = time.monotonic()
            payload = self._rtp.rtp_payload(data)
            if payload is None:
                continue
            seq = struct.unpack_from("!H", data, 2)[0]
            self._high = self._rtp.extend_sequence(self._high, seq)
            unit = units.push(data, payload)
            # Repeat until a key frame really lands: iOS answers in 17-31ms, but
            # ignores a request that closely follows the previous one.
            if (units.need_key or self.want_key) and now - asked > 0.15:
                asked = now
                await self._send_rtcp(self._key_request())
            if unit is None:
                continue
            if unit[0]:
                self.want_key = False
            config = None
            if units.params_changed and len(units.params) == 3:
                units.params_changed = False
                config = decoder_config(self._ss, units.params)
            on_frame(*unit, config)

    def _key_request(self) -> bytes:
        """RTCP Full Intra Request (RFC 5104): a key frame, please."""
        self._fir = (self._fir + 1) & 255
        return struct.pack(
            "!BBHIIIB3x", 0x84, 206, 4, self._ours, 0, self._theirs, self._fir
        )

    async def _send_rtcp(self, packet: bytes) -> None:
        await self._transport.sendto(packet, self._device, self._rtcp_port)

    async def reports(self) -> None:
        """iOS stops a stream whose receiver is silent for 20s."""
        while True:
            await asyncio.sleep(1)
            await self._send_rtcp(
                self._rtp.rtcp_receiver_report(self._ours, self._theirs, self._high)
                + self._rtp.rtcp_sdes(self._ours)
            )

    async def watch_rotation(self, on_rotation: Callable[[int], None]) -> None:
        with contextlib.suppress(Exception):
            async with self._di.DeviceInfoService(self._rsd) as info:
                async for update in info.display_info_updates():
                    display = self._di.select_display(update)
                    on_rotation(self._di.display_rotation(display) % 360)
        # Losing this costs upright rotation, never the stream.
        await asyncio.Event().wait()

    async def touch(self, phase: int, points, before: int) -> None:
        if len(points) == 1 and before <= 1:
            state = (
                self._hs.TOUCHSCREEN_STATE_RELEASE
                if phase == UP
                else self._hs.TOUCHSCREEN_STATE_CONTACT
            )
            x, y = points[0]
            await self._hid.send_touchscreen(state, _u16(x), _u16(y))
            return
        await self._hid.send_multitouch(
            [
                self._hs.TouchscreenContact(i, _u16(x), _u16(y), phase != UP)
                for i, (x, y) in enumerate(points)
            ]
        )

    async def edge_touch(self, phase: int, x: float, y: float, edge: int) -> None:
        await self._indigo.send_digitizer(x, y, phase, edge=edge)

    async def button(self, page: int, code: int) -> None:
        await self._indigo.send_button(page, code, 1)
        await asyncio.sleep(0.05)
        await self._indigo.send_button(page, code, 2)

    async def keys(self, usages: tuple[int, ...]) -> None:
        if self._kbd is None:
            if not usages:
                return
            kbd = self._hs.UniversalHIDServiceService(self._rsd)
            await kbd.connect()
            self._kbd_id = await kbd.create_keyboard_service(
                product="SideTap keyboard", manufacturer="SideTap"
            )
            self._kbd = kbd
            self._kbd_ready = time.monotonic() + KEYBOARD_SETTLE
        if any(u in MODIFIERS.values() for u in usages):
            wait = self._kbd_ready - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        await self._kbd.send_keyboard(self._kbd_id, usages)

    async def close_keyboard(self) -> None:
        kbd, self._kbd = self._kbd, None
        if kbd:
            await kbd.close()

    async def close(self) -> None:
        async def quiet(step):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(step, 3)

        if self._display:
            await quiet(self._display.stop_media_stream(stop_all=True))
        if self._transport:
            with contextlib.suppress(Exception):
                self._transport.close()
        for part in (self._kbd, self._hid, self._indigo, self._display):
            if part:
                await quiet(part.close())
        if self._tunnel:
            await quiet(self._tunnel.aclose())


def us_layout(language: str) -> bool:
    return language.startswith("en") and language not in ("en-GB", "en-IE")


def _u16(fraction: float) -> int:
    return int(min(max(fraction, 0.0), 1.0) * 65535)


def decoder_config(ss, params: dict[int, bytes]) -> dict:
    """What a WebCodecs VideoDecoder needs to start (description is hvcC)."""
    import base64

    record = ss.hevc_decoder_configuration_record(params[32], params[33], params[34])
    return {
        "codec": ss.hevc_codec_string_from_sps(params[33]),
        "description": base64.b64encode(record).decode(),
    }


if __name__ == "__main__":  # quick look without the viewer
    engine = Engine()
    sub = engine.subscribe()
    end, n = time.time() + 8, 0
    while time.time() < end:
        got = sub.get(1)
        if isinstance(got, dict):
            print(json.dumps(got)[:200])
        n += isinstance(got, bytes)
    print(f"{n} frames", dict(engine.counts))
    engine.unsubscribe(sub)
    time.sleep(LINGER_SECONDS + 2)
    print("after linger:", engine.state)

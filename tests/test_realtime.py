"""The real-time engine against a scripted phone. No hardware, no network.

The timing tests are regression guards on OUR share of the delay (queueing and
thread hand-offs). What a real iPhone does is measured by bench/, never here.
"""

import asyncio
import statistics
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from phone_harness import realtime  # noqa: E402
from phone_harness.realtime import (  # noqa: E402
    DOWN,
    MOVE,
    UP,
    AccessUnits,
    Engine,
    Subscriber,
)

KEYMAP = {"a": (4, False), "A": (4, True), "b": (5, False), "\b": (42, False)}
SHIFT = realtime.MODIFIERS["shift"]


class FakeLink:
    """Records what reaches the phone, with the time it got there."""

    delay = 0.0
    fail_open = None

    def __init__(self, _udid):
        self.heard = time.monotonic()
        self.want_key = False
        self.sent, self.closed = [], False
        self.on_frame = None

    async def open(self):
        self.broken = asyncio.Event()
        if self.fail_open:
            raise self.fail_open
        return {"size": (1000, 2000), "rotation": 0, "keymap": KEYMAP}

    async def receive(self, on_frame):
        self.on_frame = on_frame
        await self.broken.wait()
        raise ConnectionError("cable pulled")

    async def reports(self):
        while True:
            await asyncio.sleep(0.05)
            self.heard = time.monotonic()

    async def watch_rotation(self, _on_rotation):
        await asyncio.Event().wait()

    async def _log(self, *what):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.sent.append((*what, time.monotonic()))

    async def touch(self, phase, points, before):
        await self._log("touch", phase, points, before)

    async def edge_touch(self, phase, x, y, edge):
        await self._log("edge", phase, (x, y), edge)

    async def button(self, page, code):
        await self._log("button", page, code)

    async def keys(self, usages):
        await self._log("keys", tuple(usages))

    async def close_keyboard(self):
        await self._log("close_keyboard")

    async def close(self):
        self.closed = True


def until(check, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture
def phone(monkeypatch):
    """start(**FakeLink attributes) -> (engine, every link made, stop switch)."""
    monkeypatch.setattr(realtime, "LINGER_SECONDS", 0.1)
    monkeypatch.setattr(realtime, "MIN_CONTACT", 0.0)
    monkeypatch.setattr(realtime, "RETRY_SECONDS", (0.05,))
    started = []

    def start(wait=True, **attrs):
        links, stop = [], {"on": False}
        kind = type("Link", (FakeLink,), attrs)

        def make(udid):
            links.append(kind(udid))
            return links[-1]

        engine = Engine(blocked=lambda: stop["on"], link_factory=make)
        started.append((engine, engine.subscribe()))
        if wait:
            assert until(lambda: engine.live and links[-1].on_frame), engine.reason
        return engine, links, stop

    yield start
    for engine, sub in started:
        engine.unsubscribe(sub)
        until(lambda engine=engine: not engine.live, 1)


def last_is_up(link):
    return bool(link.sent) and link.sent[-1][1] == UP


# ---- pure helpers ------------------------------------------------------------
def test_shift_travels_in_its_own_report():
    # iOS ignores a modifier that arrives together with its key.
    assert realtime.key_reports("aA", KEYMAP) == [
        (4,),
        (),
        (SHIFT,),
        (SHIFT, 4),
        (SHIFT,),
        (),
    ]
    with pytest.raises(KeyError):
        realtime.key_reports("é", KEYMAP)


def test_a_line_break_in_text_is_never_a_bare_return():
    # A bare Return sends the message in Messages (on device, 2027-01-01).
    shift, enter = realtime.MODIFIERS["shift"], realtime.KEYS["Enter"]
    reports = realtime.key_reports("\n", realtime.CONTROL_KEYS)
    assert (shift, enter) in reports and (enter,) not in reports


def test_a_modifier_waits_for_a_fresh_keyboard_and_plain_keys_do_not(monkeypatch):
    # Shift sent right after the keyboard attached stayed latched on the phone:
    # "Hello World" arrived as "HELLO WORLD" (2027-01-01).
    monkeypatch.setattr(realtime, "KEYBOARD_SETTLE", 0.2)
    at = []

    class Keyboard:
        def __init__(self, _rsd):
            pass

        async def connect(self):
            pass

        async def create_keyboard_service(self, **_names):
            return 1

        async def send_keyboard(self, _id, usages):
            at.append((usages, time.monotonic() - began))

    link = realtime.CoreDeviceLink(None)
    link._hs = type("hs", (), {"UniversalHIDServiceService": Keyboard})

    async def run():
        for usages in ((4,), (), (SHIFT,), (SHIFT, 4), ()):
            await link.keys(usages)

    began = time.monotonic()
    asyncio.run(run())
    assert at[0][1] < 0.1, "a plain first key must not wait"
    assert at[2][1] >= 0.18, "Shift went out before the keyboard had settled"
    assert at[-1][1] < 0.4, "the wait is paid once"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_touch_lands_where_it_was_aimed(rotation):
    corners = {realtime.to_native(u, v, rotation) for u in (0, 1) for v in (0, 1)}
    assert corners == {(0, 0), (0, 1), (1, 0), (1, 1)}
    assert realtime.to_native(0.5, 0.5, rotation) == (0.5, 0.5)
    # The upright bottom edge and the panel edge it is called by must agree.
    u, v = realtime.to_native(0.5, 1.0, rotation)
    edge = {(0.5, 0): 1, (0, 0.5): 2, (0.5, 1): 3, (1, 0.5): 4}[(u, v)]
    assert realtime.rotate_edge(realtime.EDGE_BOTTOM, rotation) == edge


def test_only_us_layouts_type_by_key_code():
    assert realtime.us_layout("en-US") and realtime.us_layout("en")
    for other in ("en-GB", "en-IE", "de-DE", "fr-FR", ""):
        assert not realtime.us_layout(other)


# ---- video -------------------------------------------------------------------
def rtp(seq, marker=True, stamp=7):
    return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, seq, stamp, 1)


def units():
    def one_nal(payload, _fu, out):
        out.append(payload)

    return AccessUnits(one_nal, lambda kind: kind in (19, 20))


KEY, DELTA = bytes([19 << 1, 1, 9]), bytes([1 << 1, 1, 9])


def test_nothing_is_shown_before_a_key_frame_or_after_a_gap():
    u = units()
    assert u.push(rtp(1), DELTA) is None
    assert u.push(rtp(2), KEY) == (True, 7, [KEY])
    assert u.push(rtp(3), DELTA) == (False, 7, [DELTA])
    assert u.push(rtp(5), DELTA) is None  # 4 was lost: undecodable from here on
    assert u.need_key and u.gaps == 1
    assert u.push(rtp(6), DELTA) is None
    assert u.push(rtp(7), KEY)[0] is True


def test_the_sequence_number_wraps_without_looking_like_a_loss():
    u = units()
    u.push(rtp(65535), KEY)
    assert u.push(rtp(0), DELTA) and u.gaps == 0


def test_a_slow_viewer_loses_old_frames_and_never_sees_a_broken_one():
    asked = []
    sub = Subscriber(lambda: asked.append(1))
    sub.frame(True, b"K0")
    for i in range(realtime.QUEUE_FRAMES + 5):
        sub.frame(False, b"d%d" % i)
    assert asked, "a fresh key frame must be requested"
    assert sub.get(0) is None, "deltas without their key frame were queued"
    sub.frame(True, b"K1")
    sub.frame(False, b"d")
    assert [sub.get(0), sub.get(0), sub.get(0)] == [b"K1", b"d", None]
    assert sub.dropped >= realtime.QUEUE_FRAMES


def test_one_slow_viewer_does_not_slow_another(phone):
    engine, links, _ = phone()
    slow, fast = engine.subscribe(), engine.subscribe()
    got = 0
    for i in range(200):
        links[0].on_frame(i == 0, i, [b"x"], None)
        while (item := fast.get(0)) is not None:
            got += isinstance(item, bytes)
    assert got == 200 and fast.dropped == 0
    assert slow.dropped > 0
    engine.unsubscribe(slow)
    engine.unsubscribe(fast)


# ---- input -------------------------------------------------------------------
def test_a_tap_reaches_the_phone_in_order_with_its_position(phone):
    engine, links, _ = phone()
    engine.touch(DOWN, [(0.25, 0.5)])
    engine.touch(UP, [(0.25, 0.5)])
    assert until(lambda: len(links[0].sent) == 2)
    assert [s[1:3] for s in links[0].sent] == [
        (DOWN, [(0.25, 0.5)]),
        (UP, [(0.25, 0.5)]),
    ]


def test_moves_never_pile_up_behind_a_slow_phone(phone):
    # Latest position wins. A queue here is the lag that grows while you drag.
    engine, links, _ = phone(delay=0.02)
    engine.touch(DOWN, [(0.5, 0.05)])
    for i in range(1, 200):
        engine.touch(MOVE, [(0.5, 0.1 + i / 400)])
    engine.touch(UP, [(0.5, 0.6)])
    assert until(lambda: last_is_up(links[0]))
    sent = links[0].sent
    assert sent[0][1] == DOWN and sent[-1][2] == [(0.5, 0.6)]
    assert len(sent) < 20 and engine.counts["coalesced"] > 150


def test_rapid_taps_are_all_delivered(phone):
    engine, links, _ = phone()
    for i in range(50):
        engine.touch(DOWN, [(i / 50, 0.5)])
        engine.touch(UP, [(i / 50, 0.5)])
    assert until(lambda: len(links[0].sent) == 100)
    downs = [s[2][0][0] for s in links[0].sent if s[1] == DOWN]
    assert downs == [i / 50 for i in range(50)]


def test_a_gesture_that_waited_too_long_is_dropped_whole(phone):
    engine, links, _ = phone()
    at = time.monotonic() - realtime.STALE_SECONDS - 0.1
    engine._put(("touch", at, DOWN, [(0.5, 0.5)], None))
    engine.touch(MOVE, [(0.5, 0.6)])
    engine.touch(UP, [(0.5, 0.6)])
    engine.touch(DOWN, [(0.1, 0.5)])
    assert until(lambda: links[0].sent)
    assert [s[1:3] for s in links[0].sent] == [(DOWN, [(0.1, 0.5)])]
    assert engine.counts["stale"] == 1


def test_stop_lifts_the_finger_and_refuses_the_rest(phone):
    engine, links, stop = phone()
    engine.touch(DOWN, [(0.5, 0.5)])
    assert until(lambda: links[0].sent)
    stop["on"] = True  # nothing else is sent: STOP must act on its own
    assert until(lambda: last_is_up(links[0]), 1)
    n = len(links[0].sent)
    engine.touch(MOVE, [(0.5, 0.9)])
    engine.touch(DOWN, [(0.5, 0.9)])
    assert engine.type_text("ab").result(2) is False
    assert engine.button("home").result(2) is False
    assert len(links[0].sent) == n
    stop["on"] = False
    engine.touch(MOVE, [(0.5, 0.9)])  # the old gesture does not come back to life
    engine.touch(DOWN, [(0.2, 0.2)])
    assert until(lambda: len(links[0].sent) == n + 1)
    assert links[0].sent[-1][1:3] == (DOWN, [(0.2, 0.2)])


def test_stop_cuts_a_long_text_short_and_releases_the_key(phone):
    engine, links, stop = phone(delay=0.005)
    done = engine.type_text("a" * 200)
    assert until(lambda: len(links[0].sent) > 5)
    stop["on"] = True
    assert done.result(2) is False
    assert links[0].sent[-1][1] == (), "a key was left held down"
    assert len(links[0].sent) < 200


def test_bottom_edge_touch_is_a_system_gesture(phone):
    engine, links, _ = phone()
    for phase, v in ((DOWN, 0.995), (MOVE, 0.5), (UP, 0.5)):
        engine.touch(phase, [(0.5, v)])
    assert until(lambda: last_is_up(links[0]))
    assert {(s[0], s[3]) for s in links[0].sent} == {("edge", realtime.EDGE_BOTTOM)}


# ---- life cycle --------------------------------------------------------------
def test_a_lost_phone_comes_back_and_old_input_does_not(phone):
    engine, links, _ = phone()
    engine.touch(DOWN, [(0.5, 0.5)])
    assert until(lambda: links[0].sent)
    engine._loop.call_soon_threadsafe(links[0].broken.set)
    assert until(lambda: len(links) == 2 and engine.live)
    assert links[0].closed
    assert last_is_up(links[0]), "the finger was left on the glass"
    engine.touch(MOVE, [(0.5, 0.6)])
    engine.touch(UP, [(0.5, 0.6)])
    time.sleep(0.1)
    assert links[1].sent == []


def test_input_without_a_phone_is_refused_not_kept(phone):
    engine, _, _ = phone(wait=False, fail_open=ConnectionError("no phone"))
    assert until(lambda: engine.state == realtime.FAILED)
    assert engine.type_text("a").result(1) is False
    assert not engine.can_type("a")


def test_an_unsupported_phone_is_asked_once(phone):
    engine, links, _ = phone(wait=False, fail_open=realtime.Unavailable("iOS 26"))
    assert until(lambda: engine.state == realtime.UNAVAILABLE)
    time.sleep(0.3)
    assert len(links) == 1 and engine.reason == "iOS 26"


def test_the_stream_stops_when_nobody_watches(phone):
    engine, links, _ = phone()
    for sub in list(engine._subs):
        engine.unsubscribe(sub)
    assert until(lambda: links[0].closed and engine.state == realtime.OFF)


# ---- performance regression --------------------------------------------------
def test_input_is_handed_over_within_10ms(phone):
    engine, links, _ = phone()
    asked = []
    for i in range(100):
        asked.append(time.monotonic())
        engine.touch(DOWN if i % 2 == 0 else UP, [(0.5, 0.5)])
        time.sleep(0.003)
    assert until(lambda: len(links[0].sent) == 100)
    ms = [(s[-1] - t) * 1000 for s, t in zip(links[0].sent, asked)]
    assert statistics.median(ms) < 10, ms


def test_four_seconds_of_video_clear_the_engine_in_one(phone):
    engine, links, _ = phone()
    sub, seen = engine.subscribe(), []

    def read():
        while len(seen) < 240 and (item := sub.get(2)) is not None:
            if isinstance(item, bytes):
                seen.append(time.perf_counter())

    reader = threading.Thread(target=read)
    reader.start()
    began = time.perf_counter()
    for i in range(240):
        links[0].on_frame(i % 30 == 0, i, [b"x" * 12000], None)
        while len(sub._frames) > 30:
            time.sleep(0.0005)
    reader.join(5)
    engine.unsubscribe(sub)
    assert len(seen) == 240 and sub.dropped == 0
    assert seen[-1] - began < 1.0

# Real-time mode: how it works and how fast it is

The viewer has two ways to show and touch the phone. It picks one by itself.

| | Real-time mode | Standard mode |
|---|---|---|
| Picture | the iPhone's own HEVC screen stream, full resolution | WebDriverAgent MJPEG, half size |
| Touch and keys | virtual touchscreen and keyboard, sent as you move | one WebDriverAgent request per finished gesture |
| Needs | iOS 27 or later, Developer Mode, the iOS 27 developer image | WebDriverAgent, signed every 7 days |
| Used by | a person in the viewer | agents, MCP, the command line, and the viewer when real time is not available |

Neither needs a Mac, a jailbreak or a paid Apple account. Everything stays on
the USB cable and this PC.

Press **Speed** under the picture to see frame rate, frame age, touch-to-picture
time, bandwidth, CPU and memory while you use it. `LIVE_ENGINE=off` in `.env`
always uses standard mode.

## Measured

iPhone 17 Pro Max, iOS 27.2.1, USB, Windows 11, RTX 3070 Ti, Chrome, 2027-01-01.
Real phone, real browser. Times are in milliseconds.

| | Standard (before) | Real time (after) |
|---|---|---|
| Picture size | 660 x 1434 | 1320 x 2868 |
| Frames received, per second | 44 | 59 |
| New frames while scrolling, per second | 37 | 58 |
| Bandwidth | 42 Mbit/s | 2 to 4 Mbit/s |
| Drag to first movement, median / p95 / p99 | 377 / 424 / 457 (n=12) | 130 / 148 / 160 (n=12) |
| Tap to next page visible, median / p95 / p99 | 273 / 376 / 389 (n=15) | 181 / 200 / 237 (n=15) |
| Age of a frame when painted, median / p95 / p99 | not measured | 1.1 / 2.0 / 2.7 |
| Decode, median / p95 | not measured | 0.7 / 0.9 |
| Frames dropped or skipped in 12 s of scrolling | not measured | 0 |
| Viewer process, still / scrolling | 1% / 3% of a core | 4% / 28% of a core |
| Chrome, still / scrolling | 39% / 51% of a core | 36% / 44% of a core |
| Viewer memory | 123 MB | 111 to 125 MB |

How to read it:

- "Before" stops the clock when the frame reaches the PC. "After" stops it when
  the frame is painted, so the comparison favours the old path.
- Standard-mode taps varied between runs (medians of 273, 412 and 539). The
  table uses the last complete run, which was the fastest.
- A frame's age counts from its arrival on the PC. The time the phone spends
  drawing, encoding and sending is not in it, because the phone's clock cannot be
  read. It is inside the drag and tap numbers.

Input checks on the same phone:

- 90 of 90 taps landed in the right order, nine at a time, down to all nine in 20 ms.
- Text of 300 and 600 characters arrived complete at 30 to 4,400 characters a second.
  iOS capitalized the first letter in some runs, as it does for any keyboard.
- Handing one touch to the phone takes 0.13 to 0.27 ms.
- Enter to send in Messages took 631 to 820 ms for 2 to 41 characters (n=5), 1,458 ms
  for a message ending in a quote mark, and 2,125 ms for 198 characters typed very fast.
  All seven arrived whole, read back from the sent bubble.
- Enter in the Settings search field, right after typing, took about 1.1 s (n=3).

### Targets

| Target | Result |
|---|---|
| 60 fps | 58 to 59. Met within what iOS sends |
| Input sent within 10 ms | met |
| No lost characters or taps | met in every check above |
| Click to visible under 100 ms | an on-screen key: 99 median. Opening a page: 181, not met |
| Video delay under 50 ms | not measured end to end. The PC's share is about 2 ms |

Opening a page is mostly iOS: shortening the contact from 30 to 12 ms left it at
about 170 ms, and our share of the path is a few milliseconds.

Repeat it with a phone on the desk (`pip install playwright pillow`):

```bat
python bench\live_browser.py --out after.json
python bench\baseline_wda.py --out before.json
```

`tests/test_realtime.py` and `tests/test_live.py` keep our own share of the delay
from growing. They use a scripted phone, so their numbers say nothing about a
real one.

## How it works

```
iPhone  screen stream (HEVC over RTP)          virtual touchscreen and keyboard
           |                                              ^
           |            USB, one encrypted tunnel         |
           v                                              |
realtime.py   packets to frames            one report per touch, newest position wins
           |                                              ^
           |            one WebSocket (live.py)           |
           v                                              |
live.js       hardware decoder, canvas     mouse, wheel, trackpad, keyboard
```

- **Old things are dropped, not queued.** A viewer that falls a second behind
  restarts from a fresh key frame. Finger positions waiting to be sent collapse
  into the newest one. A press older than 250 ms is dropped with its whole
  gesture. Presses, releases and keys are never merged.
- **Nothing is replayed.** If the cable drops in the middle of a drag, the finger
  is lifted and that gesture is over.
- **The safety rules are the same.** STOP is checked before every single report,
  and it lifts a finger that is already down. One gesture is on the phone at a
  time, shared with every WebDriverAgent action. Each gesture is one line in the
  activity feed, and typed text appears only as a count. Other websites cannot open the
  socket. Agents cannot reach it: they keep the same tools and the same approval gate.
- **It starts with the first open page and stops 10 seconds after the last one.**
  A hidden tab lets go of the stream.
- **It falls back by itself** to the standard picture while it is starting, when
  the phone does not offer it, or when the browser cannot decode HEVC.

## Limits

- **iOS 27 or later.** Older phones do not offer these services and keep standard mode.
- **60 frames a second is iOS's ceiling** for this stream, also on a 120 Hz phone.
- **About one key frame a second.** After lost data the picture can hold still for up
  to about 1.1 seconds.
- **Typing by key needs an English (US) style layout.** With another phone language,
  typing goes through WebDriverAgent as before. So do emoji and accented letters.
- **The on-screen keyboard hides** while the virtual one is connected. It returns
  45 seconds after the last key.
- **Enter as Send, the paste box, Read thread, the page chips and everything agents
  use still need WebDriverAgent** and its 7-day signature.
- **iOS shows a notice** that the iPhone is being accessed remotely. SideTap does not
  hide it.
- **The iOS 27 developer image must be mounted.** SideTap does that. If the image of an
  earlier iOS is still loaded after an update, restart the phone once.
- **Protected video is black**, as in every screen capture. Sound is not carried over.
- **After a cable replug** the live picture comes back by itself. That was checked by
  hand once, without a stopwatch. The WebDriverAgent link agents use came back by itself
  too, a little over a minute after it dropped.
- Not tested: iPad, other iPhones, Wi-Fi, browsers other than Chrome, and Enter to send
  in chat apps other than Messages or in green-bubble (SMS) threads.

A native Windows window was considered and not built. Decode and paint take about
2 ms in the browser, so there is almost nothing left for it to win.

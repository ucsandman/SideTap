# Offline development

Start in a clean SideTap checkout with no `.env`, phone processes or device
credentials. On Linux or Codex Cloud, check that Python 3.12, Node.js and
OpenSSL are available. Run from the repository root.

```sh
python --version
node --version
openssl version
python -m venv .offlocal/venv
. .offlocal/venv/bin/activate
python -m pip install -r requirements-offline.txt
python -m pytest tests -q -ra
```

Only installation needs network access. The suite exercises the MCP SDK
locally, without a model. It uses synthetic keys and profiles for signing
tests. No go-ios, pymobiledevice3, Apple login or phone is required.

| Check | What it exercises |
| --- | --- |
| `python -m pytest tests -q` | All tests on Linux and Windows. Includes the approval handshake, HTTP client, simulated device and signing operations, viewer and agent helpers. |
| Platform-specific coverage | The markup test uses Node and the signing round trip uses OpenSSL. Missing binaries produce explicit skips. Windows command tests stub subprocesses on Linux. Windows CI runs the full suite with the device dependencies and Windows file locking. |
| Physical verification | USB trust, drivers, image mounting, signing, actual WDA behavior, firewall rules and device sleep require the Windows checklist below. No pytest case requires a phone. |

## Run the real viewer with the test fixture

```sh
python tests/offline.py
```

Open the printed `http://127.0.0.1:…` address on the same machine. Both
servers use temporary loopback ports. The yellow **SIMULATED** strip stays
visible even in setup and approval dialogs. Use only synthetic data. The
fixture runs the normal viewer handlers and doctor checks against a fake
device interface and the HTTP server from `tests/fake_wda.py`. It replaces
the watchdog's silence clock so a stale stream is quick to reproduce.

Type these commands one at a time in that terminal. Allow one status poll
(up to five seconds) after a transition. Close the checks dialog to use
the screen controls.

| Command or viewer action | Expected result |
| --- | --- |
| `doctor`, then **Setup guide** | The initial checks report a missing phone. Review the wizard without performing any Apple steps. |
| `connect`, then `doctor` | Bring-up starts the fake WDA. The checks turn green and a clock moves on the synthetic frame. |
| `read`, then `tap` | The agent reads the Test tap button and taps its center. Check Activity. |
| **STOP**, then `tap` | The action is refused. The screen stays readable. **RESUME** allows a new tap. |
| `evict`, then `tap` | The previous session is invalidated. The client recovers and the session number changes. |
| `stale` with the stream visible | The clock freezes, the viewer dims the image and offers **Restart link**. Click it to recover. |
| `disconnect`, then `connect` | No screen is available until the link returns. Check that the clock moves again. |
| `card` | Review a synthetic approval request. The terminal prints the decision, or times out after 30 seconds. Neither answer sends anything. |
| `quit` | Both servers stop and the temporary state directory is removed. |

Only the listed scenarios and basic gestures are supported. The fixture
blocks messaging, signing, unlock, photo import, the console and host
changes. Its STOP and approvals belong to this run only. Keep the normal
launcher and CLI closed. They target the configured phone.

## Headless browser check

Use this path on a cloud machine without opening or forwarding any ports.
With the virtual environment active, install Playwright and use the
machine's Chromium if available.

```sh
python -m pip install playwright
python tests/check_viewer.py --chromium "$(command -v chromium)" --screenshots screenshots
```

If Chromium is absent, use Playwright's bundled browser instead.

```sh
python -m playwright install chromium
python tests/check_viewer.py --screenshots screenshots
```

The script starts its own fixture and checks setup, taps, STOP/RESUME,
a stalled stream, restart, disconnect, reconnect, session recovery and a
long approval card at 1440×900 and 390×844. Screenshots are optional and
gitignored. Run `python -m pytest tests/test_offline.py tests/test_approval.py tests/test_wda_client.py -q`
for a focused check without a browser.

## Before release on Windows with an owned test iPhone

Record Windows, Python, go-ios, WDA and iOS versions and the tested commit.
Use a test phone with synthetic content. Keep logs, identifiers and
screenshots private. No real message or stored passcode is needed.

1. Follow [Windows setup](setup-windows.md) for drivers, trust, Developer Mode and signed WDA. Apply the inbound firewall block with `scripts\lock_ports.ps1` before starting forwards. Keep the test PC isolated until verified.
2. In PowerShell run `.\phone-harness.cmd up`, then `.\phone-harness.cmd doctor`. Confirm the intended phone, tunnel, mounted image, signed runner, capture and LAN protection. Confirm the viewer binds only to loopback and the firewall blocks inbound WDA and MJPEG on all profiles.
3. Run `python launch.py`. Open Calculator by hand, clear it and tap one digit in the viewer. Confirm one digit and one activity entry. Click **STOP** and try another digit. Confirm no change, a failing STOP check and a readable screen. **RESUME** must allow only a new tap.
4. Unplug USB, check the failure state and replug. Wake and unlock by hand. Use **Restart link** if needed. Confirm a moving screen, passing checks and a single new Calculator tap. Repeat after locking and waking for over 30 seconds. If a gesture times out, inspect the screen before acting again. Confirm there is no automatic replay.
5. With an isolated test conversation containing only synthetic data, inspect the WDA tree for one centered contact header, the compose field value and the Send button. Verify a synthetic draft including whitespace by hand and discard it. Never press Send. Run the offline approval tests on Windows for the competing decisions and refusal paths.
6. Close the viewer process, run `.\phone-harness.cmd down`, and verify SideTap's forwards and runner processes stop and its ports are released. Keep the firewall block in place.

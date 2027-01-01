"""Human approval for a send the agent asked for after reading the phone.

The agent runs in the MCP or CLI process, the human clicks in the viewer
process. They meet through .state/, the same handshake STOP and wda_session
already use. Fail closed: anything other than an explicit approve means the
message does not go out.

No HTTP and no WDA knowledge here — request() returns a decision string and
the caller decides what to raise.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config

POLL = 0.25

# always  - every send after a read waits for a click (the safe default)
# flagged - only ask when the scanner actually found something. Trades real
#           safety for quiet: a payload written to dodge the heuristics gets
#           through, because this promotes the flags from a hint to a verdict.
# off     - never ask. STOP and the activity feed are all that is left.
MODES = ("always", "flagged", "off")


def mode_file() -> Path:
    return config.STATE_DIR / "send_approval"


def mode() -> str:
    """The gate setting in force right now.

    The viewer's toggle (.state/send_approval) beats the .env default, and is
    read at send time, because the agent process is long-lived and the human
    can flip it mid-session. Anything unrecognized, from a typo or a truncated
    file, falls back to "always": a setting that cannot be read must never be
    the one that disables the gate.

    Deliberately not writable by any agent tool. See set_mode.
    """
    try:
        value = mode_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        value = config.SEND_APPROVAL or ""
    except (OSError, UnicodeError):
        return "always"
    value = value.strip().lower()
    return value if value in MODES else "always"


def set_mode(value: str) -> str:
    """Change the gate setting. Called by the viewer toggle and nothing else.

    Never registered as an MCP tool and never added to helpers.__all__: an
    injected instruction that can switch the gate off has defeated it, so the
    only way to reach this is a human clicking in the viewer or editing .env.
    """
    value = (value or "").strip().lower()
    if value not in MODES:
        raise ValueError(f"send approval mode must be one of {MODES}, got {value!r}")
    config.STATE_DIR.mkdir(exist_ok=True)
    mode_file().write_text(value, encoding="utf-8")
    return value


@contextmanager
def _handshake():
    """Serialize short file transactions across viewer threads and agent processes.

    Always lock the same file (never unlink it). Closing releases the OS lock
    even on process exit. Never hold it while waiting for a person.
    """
    config.STATE_DIR.mkdir(exist_ok=True)
    with (config.STATE_DIR / "send.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def pending_file() -> Path:
    """Read dynamically so tests can relocate STATE_DIR."""
    return config.STATE_DIR / "pending_send.json"


def decision_file() -> Path:
    return config.STATE_DIR / "send_decision.json"


def _read(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def pending() -> dict | None:
    """The send waiting on a human, or None. Read by the viewer."""
    if not pending_file().exists():
        return None
    with _handshake():
        return None if decision_file().exists() else _read(pending_file())


def decide(request_id: str, decision: str) -> bool:
    """Accept one answer for the current card, even across multiple viewer tabs."""
    with _handshake():
        rec = _read(pending_file())
        if not request_id or not rec or rec.get("id") != request_id:
            return False
        if decision_file().exists() or time.monotonic() >= rec.get("deadline", float("inf")):
            return False
        verdict = "approve" if decision == "approve" else "deny"
        decision_file().write_text(
            json.dumps({"id": request_id, "decision": verdict}), encoding="utf-8"
        )
        return True


def request(
    contact: str,
    text: str,
    flags: list[str],
    taint_source: str,
    timeout: float | None = None,
) -> str:
    """Block until the human answers in the viewer.

    Returns "approve", "deny", "timeout", or "busy" (another send already
    waiting — one card at a time, so it is always clear which text was just
    approved). Only "approve" may send.
    """
    timeout = config.SEND_APPROVAL_TIMEOUT if timeout is None else timeout
    with _handshake():
        if pending_file().exists():
            return "busy"
        deadline = time.monotonic() + timeout
        card = {
            "id": uuid.uuid4().hex,
            "contact": contact,
            "text": text,
            "flags": list(flags),
            "taint_source": taint_source,
            "created": time.time(),
            "deadline": deadline,
        }
        decision_file().unlink(missing_ok=True)
        try:
            pending_file().write_text(json.dumps(card), encoding="utf-8")
        except OSError:
            pending_file().unlink(missing_ok=True)
            raise
    try:
        while True:
            with _handshake():
                if _read(pending_file()) != card:
                    return "deny"
                answer = _read(decision_file())
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout"
                if answer is not None:
                    if answer == {"id": card["id"], "decision": "approve"}:
                        return "approve"
                    return "deny"
            time.sleep(min(POLL, remaining))
    finally:
        with _handshake():
            current = _read(pending_file())
            if not current or current.get("id") == card["id"]:
                decision_file().unlink(missing_ok=True)
                pending_file().unlink(missing_ok=True)

"""Restricted device access for registered tools, console and stdin bindings."""

from __future__ import annotations

import math
import os
import re
import threading
from contextvars import ContextVar
from functools import lru_cache, wraps

from . import config, trust
from .wda_client import WDAClient, WDAError, redact_actions, stop_engaged

BLOCKED = "SideTap privacy: blocked or unable to verify screen. Check the local viewer."
_READ = {"ocr", "ui_tree", "find_text", "current_app"}
_CONTROL = {"tap", "tap_text", "long_press", "swipe"}
_LABELS = {"Next", "Back", "Cancel", "Done", "Close", "Previous", "OK", "Continue"}
_SENSITIVE = re.compile(
    r"secure|password|passcode|secret|otp|one.?time|verification|authenticat|"
    r"security.?code|recovery|pin\b|keyboard|alert|textfield|(?:\d[ -]?){4,}", re.I
)
active: ContextVar[_AgentClient | None] = ContextVar("agent_client", default=None)


def _require_ordinary(bundle):
    # Independent local classification. Only one exact ordinary record is
    # valid. Missing, protected, conflicting and malformed records all deny.
    try:
        record = (config.STATE_DIR / "agent-app.policy").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise RuntimeError(BLOCKED) from None
    if record.removesuffix("\n") != "ordinary " + bundle:
        raise RuntimeError(BLOCKED)


def _project(node, bundle, root=True):
    """Build a new tree. No free text, arbitrary attributes or nested rect data."""
    kind = node["type"].removeprefix("XCUIElementType")
    if not kind or (kind == "Application") != root or node.get("bundleId", bundle) != bundle:
        raise ValueError
    for key, value in node.items():
        if key not in ("children", "rect") and _SENSITIVE.search(f"{key} {value}"):
            raise ValueError
    children = node.get("children", [])
    if not isinstance(children, list) or (root and not children):
        raise ValueError
    out = {"type": "Application" if root else "Other",
           "children": [_project(child, bundle, False) for child in children]}
    if (kind in {"Button", "StaticText"} and node.get("label") in _LABELS
            and str(node.get("isVisible", "1")) in ("1", "true", "True")):
        rect = {k: node["rect"][k] for k in ("x", "y", "width", "height")}
        if not all(type(v) in (int, float) and math.isfinite(v) for v in rect.values()):
            raise ValueError
        out.update(type=kind, label=node["label"], rect=rect)
    return out


class _AgentClient(WDAClient):
    def __init__(self, bundle):
        super().__init__()
        self.bundle = bundle

    def check(self):
        _require_ordinary(self.bundle)
        if super().active_app()["bundleId"] != self.bundle:
            raise ValueError

    def active_app(self):
        self.check()
        return {"bundleId": self.bundle}

    def source(self):
        self.check()
        tree = _project(super().source(), self.bundle)
        self.check()
        trust.mark("screen")
        return tree

    def _request(self, method, path, payload=None):
        # Check each actual attempt, including a retry after session recovery.
        # Use the same session as the impending gesture. No recursive healing
        # of these probes, which could silently replace that session.
        if method == "POST" and path.endswith("/actions"):
            prefix = path.removesuffix("/actions")
            request = super()._request
            for suffix in ("/wda/activeAppInfo", "/source?format=json", "/wda/activeAppInfo"):
                value = request("GET", prefix + suffix)
                if suffix.startswith("/source"):
                    _project(value, self.bundle)
                elif value["bundleId"] != self.bundle:
                    raise ValueError
            _require_ordinary(self.bundle)
        try:
            return super()._request(method, path, payload)
        except WDAError:
            # Session settings failures are printed by the parent client.
            if path.endswith("/appium/settings"):
                raise WDAError(BLOCKED) from None
            raise


_lock = threading.Lock()


@lru_cache(maxsize=1)
def _client(bundle):
    # Keep the connection and gesture recovery state across tool calls.
    return _AgentClient(bundle)


def guarded(fn):
    """Default-deny new tools. Consent comes only from the launching process."""
    name = fn.__name__

    @wraps(fn)
    def invoke(*args, **kwargs):
        bundle = os.environ.get("SIDETAP_AGENT_APP", "")
        mode = os.environ.get("SIDETAP_AGENT_MODE", "")
        if (not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", bundle)
                or mode not in {"read", "control"}
                or not (name in _READ or (mode == "control" and name in _CONTROL))):
            raise RuntimeError(BLOCKED)
        with _lock:
            _require_ordinary(bundle)
            return dispatch(bundle, args, kwargs)

    def dispatch(bundle, args, kwargs):
        client = _client(bundle)
        token = active.set(client)
        try:
            if name in _CONTROL:
                if stop_engaged():
                    raise ValueError
                client.check()
            with redact_actions("agent gesture"):
                result = fn(*args, **kwargs)
                if name in _CONTROL:
                    client.check()
                return result
        except Exception:
            pass
        finally:
            active.reset(token)
        # Raise outside the handler. WDA exceptions may contain device data.
        raise RuntimeError(BLOCKED)

    if name not in _READ | _CONTROL:
        invoke.__doc__ = "Blocked by agent privacy policy. " + (fn.__doc__ or "")
    return invoke

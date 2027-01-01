"""Synthetic WDA transport, including real FastMCP dispatch. No device."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
pytest.importorskip("mcp.server.fastmcp")
from phone_harness import config, helpers, mcp_server, run, trust

APP = "org.example.canvas"
PRIVATE = "org.example.private"
SECRET = "fixture-confidential"


def call(tool, **args):
    try:
        return str(asyncio.run(mcp_server.server.call_tool(tool, args)))
    except Exception as exc:
        return str(exc)


@pytest.fixture()
def phone(monkeypatch, tmp_path):
    privacy = getattr(helpers, "agent_privacy", None)
    if privacy:
        privacy._client.cache_clear()
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    (tmp_path / "agent-app.policy").write_text("ordinary " + APP, encoding="utf-8")
    monkeypatch.setattr(helpers, "_client", None)
    monkeypatch.setenv("SIDETAP_AGENT_APP", APP)
    monkeypatch.setenv("SIDETAP_AGENT_MODE", "control")
    monkeypatch.setattr(helpers.capture, "screenshot_png", lambda: SECRET.encode())
    rect = dict(x=4, y=8, width=20, height=10, extra=SECRET)
    state = SimpleNamespace(app=APP, calls=[], after=None, error=False, tree={
        "type": "Application", "name": SECRET, "children": [
            {"type": "Button", "label": "Next", "rect": rect},
            {"type": "StaticText", "label": SECRET, "rect": rect},
        ],
    })

    def request(self, method, url, **kwargs):
        path = url.split("/")[-1]
        state.calls.append(path)
        value = None
        if path == "session":
            value = {"sessionId": "fixture"}
        elif path == "activeAppInfo":
            value = {"bundleId": state.app, "name": SECRET}
        elif path == "source?format=json":
            if state.error:
                value = {"error": "invalid", "message": SECRET}
            else:
                value = state.tree
        elif path not in {"actions", "settings", "launch"}:
            raise AssertionError(path)
        if path == "actions" and hasattr(state, "gesture"):
            state.gesture(kwargs["json"]["actions"][0]["actions"])
        if state.after == path:
            state.app = getattr(state, "destination", PRIVATE)
        return SimpleNamespace(status_code=200, json=lambda: {"value": value})

    monkeypatch.setattr(requests.Session, "request", request)
    helpers._invalidate_tree()
    trust.clear()
    yield state
    if privacy:
        privacy._client.cache_clear()
    helpers._invalidate_tree()
    trust.clear()


@pytest.mark.parametrize("app", [None, "", PRIVATE, APP + ".other"])
def test_unapproved(phone, app):
    phone.app = app
    assert "privacy" in call("ocr").lower()
    call("tap", x=1, y=2)
    call("open_app", name=PRIVATE)
    assert not {"actions", "launch", "source?format=json"}.intersection(phone.calls)


def test_projection_and_pixels(phone):
    for result in (call("ocr", full=True), call("find_text", text="Next"),
                   str(run._agent_namespace()["ui_tree"]())):
        assert "Next" in result and SECRET not in result
    assert trust.tainted()
    assert "privacy" in call("screenshot").lower()
    assert helpers._cached_screen() is None
    assert "client" not in run._agent_namespace()


def test_no_consent_or_read_only(phone, monkeypatch):
    monkeypatch.delenv("SIDETAP_AGENT_APP")
    assert "privacy" in call("ocr").lower()
    assert not phone.calls
    monkeypatch.setenv("SIDETAP_AGENT_APP", APP)
    monkeypatch.setenv("SIDETAP_AGENT_MODE", "read")
    assert "Next" in call("ocr")
    assert "privacy" in call("tap", x=1, y=2).lower()
    assert "actions" not in phone.calls


@pytest.mark.parametrize("marker", ["SecureTextField", "One-time code", "OTP", "Password", "482731"])
def test_sensitive_screen(phone, marker):
    phone.tree["children"].append({"type": "Other", "name": marker, "value": SECRET})
    assert "privacy" in call("ocr").lower()
    call("tap", x=1, y=2)
    assert "actions" not in phone.calls


@pytest.mark.parametrize("destination", [PRIVATE, None])
def test_transition_during_read(phone, destination):
    phone.destination = destination
    phone.after = "source?format=json"
    assert "Next" not in call("ocr")


@pytest.mark.parametrize("destination", [PRIVATE, None])
def test_batch_stops_and_never_attaches_cache(phone, destination):
    phone.destination = destination
    helpers.ocr()  # warm the human cache
    phone.after = "actions"
    tap = {"tool": "tap", "args": {"x": 1, "y": 2}}
    result = call("act", steps=[tap, tap])
    assert phone.calls.count("actions") == 1
    assert "privacy" in result.lower() and SECRET not in result
    assert SECRET not in (config.STATE_DIR / "agent_activity.log").read_text()


def test_failure(phone, capsys):
    helpers.ocr()
    phone.error = True
    result = call("act", steps=[{"tool": "ocr"}])
    assert "privacy" in result.lower()
    assert SECRET not in result + capsys.readouterr().err


def test_act_reads_enveloped_projection(phone):
    result = mcp_server.act([{"tool": "ocr"}])
    assert result[0]["ok"] and result[0]["result"]["warning"]
    assert "Next" in str(result) and SECRET not in str(result)


def test_stop_and_disabled_tools(phone):
    (config.STATE_DIR / "STOP").touch()
    assert "privacy" in call("tap", x=4, y=8)
    assert "actions" not in phone.calls
    phone.calls.clear()
    for name, args in (("open_app", {"name": PRIVATE}), ("unlock", {}),
                       ("get_clipboard", {}), ("type_text", {"text": "example"})):
        assert "privacy" in call(name, **args)
    assert not phone.calls


def test_ordinary_gestures_recheck_without_reminting(phone):
    tap = {"tool": "tap", "args": {"x": 1, "y": 2}}
    result = mcp_server.act([tap, tap])
    assert all(step["ok"] for step in result)
    assert phone.calls.count("actions") == 2
    assert phone.calls.count("session") <= 2  # first check plus cold gesture recovery
    assert phone.calls.count("source?format=json") == 2


def test_console_uses_same_policy(phone):
    import threading
    from http.server import ThreadingHTTPServer
    from phone_harness import viewer

    with ThreadingHTTPServer(("127.0.0.1", 0), viewer.Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            import http.client
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)

            def console(line):
                conn.request("POST", "/api/console", json.dumps({"line": line}),
                             {"Content-Type": "application/json"})
                return json.loads(conn.getresponse().read())

            assert "Next" in str(console("ocr()"))
            phone.app = PRIVATE
            assert "privacy" in console("tap(1, 2)")["error"]
            assert "actions" not in phone.calls
            conn.close()
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("tree", [None, {}, {"type": "Application", "children": []},
                                  {"type": "Application", "children": [{"type": "Application"}]}])
def test_inconclusive_source_denies_action(phone, tree):
    phone.tree = tree
    assert "privacy" in call("tap", x=1, y=2)
    assert "actions" not in phone.calls


@pytest.mark.parametrize("destination", [PRIVATE, None])
def test_transition_before_dispatch(phone, destination):
    phone.destination = destination
    phone.after = "source?format=json"
    assert "privacy" in call("tap", x=1, y=2)
    assert "actions" not in phone.calls


@pytest.mark.parametrize("select_tool", [False, True])
def test_canvas_workflow(phone, select_tool):
    """A known 200-point canvas, either ready to draw or needing a tool."""
    strokes = [((40, 120), (80, 40)), ((80, 40), (120, 120)), ((120, 120), (40, 120))]
    pending = list(strokes)
    saved = []
    button = phone.tree["children"][0]
    button["label"] = "Pencil" if select_tool else "Done"
    button["rect"].update(x=150, y=5)

    def gesture(actions):
        moves = [(a["x"], a["y"]) for a in actions if a["type"] == "pointerMove"]
        if moves == [(160, 10)] and button["label"] == "Pencil":
            button["label"] = "Done"
        elif pending and button["label"] == "Done" and tuple(moves) == pending[0]:
            saved.append(pending.pop(0))
        elif not pending and moves == [(160, 10)] and button["label"] == "Done":
            button["label"] = "Close"
        else:
            pytest.fail("unexpected device gesture")

    phone.gesture = gesture
    steps = [{"tool": "swipe", "args": dict(x1=x, y1=y, x2=a, y2=b)}
             for (x, y), (a, b) in strokes]
    if select_tool:
        steps.insert(0, {"tool": "tap_text", "args": {"text": "Pencil", "exact": True}})
    steps.extend([{"tool": "tap_text", "args": {"text": "Done", "exact": True}},
                  {"tool": "ocr"}])
    result = call("act", steps=steps)
    if select_tool:
        assert "privacy" in result and not saved and "actions" not in phone.calls
        return
    assert saved == strokes and button["label"] == "Close" and "Close" in result
    assert SECRET not in result


@pytest.mark.parametrize("target", [PRIVATE, "org.example.unclassified"])
def test_grant_alone_does_not_reclassify_app(phone, monkeypatch, target):
    if target == PRIVATE:
        (config.STATE_DIR / "agent-app.policy").write_text("protected " + target, encoding="utf-8")
    phone.app = target
    monkeypatch.setenv("SIDETAP_AGENT_APP", target)
    assert "privacy" in call("ocr")
    assert "privacy" in call("tap", x=10, y=20)
    assert not phone.calls


@pytest.mark.parametrize("record", [None, b"ordinary *", b"ordinary org.example.canvas.extra",
                                    b"ordinary org.example.canvas\nprotected org.example.canvas",
                                    b"\xff"])
def test_policy_change_revokes_warm_client(phone, record):
    assert "Next" in call("ocr")
    policy = config.STATE_DIR / "agent-app.policy"
    if record is None:
        policy.unlink()
    else:
        policy.write_bytes(record)
    phone.calls.clear()
    assert "privacy" in call("current_app")
    assert "privacy" in call("tap", x=1, y=2)
    assert not phone.calls

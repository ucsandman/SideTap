"""The send-approval handshake between the agent process and the viewer.
Filesystem only, no phone and no HTTP server needed."""

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from phone_harness import approval, config  # noqa: E402


# Autouse: every test in this file needs .state relocated off the real repo.
# vulture flags autouse fixtures as dead code; it cannot see pytest calling them.
@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)


def _answer_with(decision, seen=None):
    """Play the viewer: wait for the card, then click it."""

    def watcher():
        for _ in range(500):
            rec = approval.pending()
            if rec:
                if seen is not None:
                    seen.update(rec)
                approval.decide(rec["id"], decision)
                return
            time.sleep(0.01)

    thread = threading.Thread(target=watcher)
    thread.start()
    return thread


def test_request_times_out_and_denies_by_default():
    assert approval.request("Mom", "hi", [], "screen", timeout=0) == "timeout"


def test_request_leaves_no_state_behind():
    approval.request("Mom", "hi", [], "screen", timeout=0)
    assert not approval.pending_file().exists()
    assert not approval.decision_file().exists()


def test_pending_shows_what_the_human_must_judge():
    seen = {}
    thread = _answer_with("approve", seen)
    result = approval.request(
        "Mom", "on my way", ["instruction override"], "read_messages", timeout=5
    )
    thread.join()
    assert result == "approve"
    assert seen["contact"] == "Mom"
    assert seen["text"] == "on my way"
    assert seen["flags"] == ["instruction override"]
    assert seen["taint_source"] == "read_messages"


def test_deny_is_reported():
    thread = _answer_with("deny")
    assert approval.request("Mom", "hi", [], "screen", timeout=5) == "deny"
    thread.join()


def test_anything_that_is_not_approve_denies():
    """A malformed decision must never be read as consent."""
    thread = _answer_with("maybe")
    assert approval.request("Mom", "hi", [], "screen", timeout=5) == "deny"
    thread.join()


def test_a_second_request_while_one_is_pending_is_busy():
    approval.pending_file().parent.mkdir(exist_ok=True)
    approval.pending_file().write_text('{"id": "other"}', encoding="utf-8")
    assert approval.request("Mom", "hi", [], "screen", timeout=0) == "busy"
    # the other request's record must survive
    assert approval.pending_file().exists()


def test_decide_ignores_a_stale_id():
    approval.pending_file().parent.mkdir(exist_ok=True)
    approval.pending_file().write_text('{"id": "current"}', encoding="utf-8")
    assert approval.decide("stale", "approve") is False
    assert not approval.decision_file().exists()


def test_a_decision_for_another_request_is_not_accepted():
    """A leftover decision file from an earlier send must not auto-approve."""
    config.STATE_DIR.mkdir(exist_ok=True)
    approval.decision_file().write_text(
        '{"id": "old", "decision": "approve"}', encoding="utf-8"
    )
    assert approval.request("Mom", "hi", [], "screen", timeout=0) == "timeout"


# ---- the three-way setting -------------------------------------------------
# always | flagged | off. Reachable from the viewer and .env only, never from
# an agent tool: a gate an injected instruction can switch off is not a gate.


def test_mode_defaults_to_always(monkeypatch):
    monkeypatch.setattr(config, "SEND_APPROVAL", None)
    assert approval.mode() == "always"


def test_mode_reads_the_env_default(monkeypatch):
    monkeypatch.setattr(config, "SEND_APPROVAL", "flagged")
    assert approval.mode() == "flagged"


def test_the_viewer_toggle_beats_the_env_default(monkeypatch):
    monkeypatch.setattr(config, "SEND_APPROVAL", "off")
    approval.set_mode("always")
    assert approval.mode() == "always"


def test_set_mode_round_trips_every_value():
    for value in ("off", "flagged", "always"):
        assert approval.set_mode(value) == value
        assert approval.mode() == value


def test_set_mode_rejects_junk():
    with pytest.raises(ValueError):
        approval.set_mode("yes-please")


@pytest.mark.parametrize("junk", ["", "  ", "ON", "maybe", "0"])
def test_an_unreadable_setting_fails_safe_to_always(monkeypatch, junk):
    """A corrupt file or a typo in .env must not silently disable the gate."""
    monkeypatch.setattr(config, "SEND_APPROVAL", junk)
    approval.mode_file().write_text(junk, encoding="utf-8")
    assert approval.mode() == "always"


def test_case_and_whitespace_are_tolerated(monkeypatch):
    monkeypatch.setattr(config, "SEND_APPROVAL", "  FLAGGED \n")
    assert approval.mode() == "flagged"


def test_denial_cannot_be_replaced_before_agent_polls(monkeypatch):
    # Two tabs answer the same card between successive agent polls.
    clicks = []

    def two_tabs(_delay):
        request_id = approval.pending()["id"]
        clicks.append(approval.decide(request_id, "deny"))
        clicks.append(approval.decide(request_id, "approve"))

    monkeypatch.setattr(approval.time, "sleep", two_tabs)
    assert approval.request("Fixture", "one", [], "screen", timeout=5) == "deny"
    assert clicks == [True, False]


@pytest.mark.parametrize("field", ["contact", "text"])
def test_changed_card_cannot_authorize_original_send(monkeypatch, field):
    import json

    def answer(_delay):
        card = approval.pending()
        card[field] = "different"
        approval.pending_file().write_text(json.dumps(card), encoding="utf-8")
        approval.decide(card["id"], "approve")

    monkeypatch.setattr(approval.time, "sleep", answer)
    assert approval.request("Fixture", "one", [], "screen", timeout=5) == "deny"


def test_approval_after_deadline_is_too_late(monkeypatch):
    now = [1.0]
    monkeypatch.setattr(approval.time, "monotonic", lambda: now[0])

    def late_click(_delay):
        now[0] += 2
        approval.decide(approval.pending()["id"], "approve")

    monkeypatch.setattr(approval.time, "sleep", late_click)
    assert approval.request("Fixture", "one", [], "screen", timeout=1) == "timeout"


def test_broken_viewer_setting_cannot_reenable_env_bypass(monkeypatch):
    monkeypatch.setattr(config, "SEND_APPROVAL", "off")
    approval.mode_file().write_text("alw", encoding="utf-8")
    assert approval.mode() == "always"


def _competing_agent(directory, contact, start, results):
    config.STATE_DIR = directory
    start.wait(timeout=10)
    results.put((contact, approval.request(contact, "one", [], "screen", timeout=10)))


def test_two_processes_cannot_share_one_approval(tmp_path):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    start = ctx.Barrier(2)
    results = ctx.Queue()
    agents = [
        ctx.Process(target=_competing_agent, args=(tmp_path, name, start, results))
        for name in ("One", "Two")
    ]
    for agent in agents:
        agent.start()
    try:
        other, result = results.get(timeout=15)
        assert result == "busy"
        card = approval.pending()
        assert card["contact"] != other
        assert approval.decide(card["id"], "approve")
        assert results.get(timeout=10) == (card["contact"], "approve")
    finally:
        for agent in agents:
            agent.join(timeout=12)
        results.close()
    assert all(agent.exitcode == 0 for agent in agents)
    assert not approval.pending_file().exists()
    assert not approval.decision_file().exists()

"""Exercise the viewer, agent and doctor together on one synthetic link."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests

from offline import FakeWDA, offline
from phone_harness import approval, config, helpers, trust
from phone_harness.wda_client import WDAError


@pytest.fixture
def simulation(monkeypatch):
    monkeypatch.setattr(trust, "_state", dict(trust._state))
    with offline() as scenario:
        state = config.STATE_DIR
        yield scenario.url, scenario
    assert not state.exists()


def test_link_lifecycle_and_agent(simulation):
    url, scenario = simulation

    def get(route):
        response = requests.get(url + "/api/" + route, timeout=4)
        response.raise_for_status()
        return response.json()

    status = get("status")
    assert status["simulated"] and not status["setup_done"]
    assert status["link"] == "down" and status["window"] is None
    assert any(not check["ok"] for check in get("doctor"))
    assert scenario.connect() == 0
    assert get("status")["input"] and get("status")["setup_done"]
    assert all(check["ok"] for check in get("doctor"))
    helpers.tap_text("Test tap", exact=True)
    assert any("tap" in row["action"] for row in get("activity"))
    FakeWDA.valid_sessions.clear()
    before = FakeWDA.session_counter
    assert get("status")["input"]
    assert FakeWDA.session_counter == before + 1

    def stop(value):
        response = requests.post(url + "/api/stop", json={"stop": value}, timeout=3)
        assert response.json()["stopped"] is value

    stop(True)
    before = list(FakeWDA.requests_seen)
    with pytest.raises(WDAError, match="STOP"):
        helpers.tap(1, 2)
    assert not any(path.endswith("/actions") for _, path in FakeWDA.requests_seen[len(before):])
    assert not get("doctor")[0]["ok"]
    assert get("status")["input"]  # perception remains available
    scenario.disconnect()
    assert get("status")["link"] == "down"
    assert scenario.connect() == 0
    assert get("stop")["stopped"]
    stop(False)
    helpers.swipe(10, 20, 10, 50)
    scenario.stale()
    stale = get("status")
    assert stale["link"] == "wedged" and stale["silent_for"] >= 60
    assert requests.post(url + "/api/up", json={}, timeout=4).json()["ok"]
    restored = get("status")
    assert restored["link"] == "up" and restored["silent_for"] == 0


def test_denial_stands_across_viewer_tabs_before_any_phone_work(simulation, monkeypatch):
    url, _ = simulation
    trust.mark("screen")
    monkeypatch.setattr(config, "SEND_APPROVAL_TIMEOUT", 4)
    with ThreadPoolExecutor() as pool:
        send = pool.submit(helpers.send_message, "Fixture", "synthetic")
        deadline = time.monotonic() + 3
        while not (card := requests.get(url + "/api/pending_send", timeout=2).json()["pending"]):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert approval.request("Other", "two", [], "screen", timeout=0) == "busy"
        for choice, accepted in (("deny", True), ("approve", False)):
            response = requests.post(url + "/api/send_decision", timeout=2,
                                     json={"id": card["id"], "decision": choice})
            assert response.json() == {"ok": accepted}
        with pytest.raises(WDAError, match="denied"):
            send.result(timeout=5)
    assert not FakeWDA.requests_seen
    assert not approval.pending_file().exists()
    assert not approval.decision_file().exists()


def test_simulation_cannot_run_host_tools_or_accept_foreign_origin(simulation):
    url, _ = simulation
    for route in ("fix-input", "lock-ports", "pull-photos", "console", "text", "unlock"):
        assert requests.post(url + "/api/" + route, json={}, timeout=2).status_code == 403
    response = requests.post(url + "/api/stop", json={"stop": False},
                             headers={"Origin": "https://example.invalid"}, timeout=2)
    assert response.status_code == 403

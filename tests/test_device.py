"""ios_path fallback for truncated-PATH launches (shortcut/Startup). No phone needed."""

import contextlib
import json
import subprocess
import sys
import threading
from types import SimpleNamespace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from phone_harness import device  # noqa: E402


def test_tunnel_running_rejects_stale_userspace_listener(monkeypatch):
    record = '[{"address":"fd00::1","rsdPort":64313,"userspaceTunPort":60106}]'
    monkeypatch.setattr(device, "_run", lambda *_args, **_kwargs: SimpleNamespace(stdout=record, stderr=""))

    def refused(*_args, **_kwargs):
        raise ConnectionRefusedError()

    monkeypatch.setattr(device.socket, "create_connection", refused)
    assert device.tunnel_running() is False


_RSD_SERVICES = '{"com.apple.mobile.lockdown.remote.trusted":{"Port":49360}}'


def test_tunnel_running_accepts_live_userspace_listener(monkeypatch):
    record = '[{"address":"fd00::1","rsdPort":64313,"userspaceTunPort":60106}]'
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        out = record if args == ["tunnel", "ls"] else _RSD_SERVICES
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    monkeypatch.setattr(device, "_run", run)
    closed = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            closed.append(True)

    monkeypatch.setattr(device.socket, "create_connection", lambda *_args, **_kwargs: Connection())
    assert device.tunnel_running() is True
    assert closed == [True]
    # `rsd ls` and not `image list`: go-ios runs the latter over plain usbmux,
    # so it says nothing about the tunnel.
    assert calls == [["tunnel", "ls"], ["rsd", "ls"]]


@pytest.mark.parametrize("answer", ["error", "timeout", "no services"])
def test_tunnel_running_rejects_live_listener_with_dead_phone_route(
    monkeypatch, answer
):
    record = '[{"address":"fd00::1","rsdPort":64313,"userspaceTunPort":60106}]'

    def run(args, **_kwargs):
        if args == ["tunnel", "ls"]:
            return SimpleNamespace(stdout=record, stderr="", returncode=0)
        if answer == "timeout":
            raise subprocess.TimeoutExpired("ios rsd ls", 3)
        if answer == "no services":  # go-ios 1.2.1 after a failed handshake
            return SimpleNamespace(stdout="{}", stderr="", returncode=0)
        return SimpleNamespace(stdout="", stderr="", returncode=1)

    monkeypatch.setattr(device, "_run", run)
    monkeypatch.setattr(device.socket, "create_connection", lambda *_args, **_kwargs: contextlib.nullcontext())
    assert device.tunnel_running(timeout=3) is False


def test_tunnel_running_ignores_another_phones_tunnel(monkeypatch):
    records = (
        '[{"udid":"other","address":"fd00::1","rsdPort":1,"userspaceTunPort":11},'
        '{"udid":"mine","address":"fd00::2","rsdPort":2,"userspaceTunPort":22}]'
    )
    monkeypatch.setattr(device.config, "SIDETAP_UDID", "mine")
    monkeypatch.setattr(
        device,
        "_run",
        lambda *_a, **_k: SimpleNamespace(stdout=records, stderr="", returncode=0),
    )
    ports = []

    def connect(address, **_kwargs):
        ports.append(address[1])
        return contextlib.nullcontext()

    monkeypatch.setattr(device.socket, "create_connection", connect)
    assert device.tunnel_running() is True
    assert ports == [22]


def test_ios_path_prefers_path_lookup(monkeypatch):
    monkeypatch.setattr(device.shutil, "which", lambda _: r"C:\somewhere\ios.exe")
    assert device.ios_path() == r"C:\somewhere\ios.exe"


def test_ios_path_falls_back_to_npm_global_dir(monkeypatch, tmp_path):
    # Windows truncates a registry PATH past ~4095 chars when it builds the
    # logon environment, so shortcut/Startup launches can miss the npm dir
    # even though terminals see it (bit the Startup shortcut live 2026-08-10).
    monkeypatch.setattr(device.shutil, "which", lambda _: None)
    exe = tmp_path / "npm" / "ios.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert device.ios_path() == str(exe)


def test_ios_path_falls_back_to_installer_bin_dir(monkeypatch, tmp_path):
    # The sidetap.io one-line installer puts ios.exe in %LOCALAPPDATA%\SideTap\bin
    # (no Node/npm on the machine at all), so PATH lookup and the npm dir both miss.
    monkeypatch.setattr(device.shutil, "which", lambda _: None)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    exe = tmp_path / "SideTap" / "bin" / "ios.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert device.ios_path() == str(exe)


def test_ios_path_none_when_missing_everywhere(monkeypatch, tmp_path):
    monkeypatch.setattr(device.shutil, "which", lambda _: None)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert device.ios_path() is None


# ---- WDA bundle cache: deep sleep empties `ios apps --list` (seen live
# 2026-08-10) while the app is still installed. The cache keeps up() working
# so the link can heal the moment the phone wakes.


def test_wda_bundle_cached_on_live_detection(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(device.config, "WDA_BUNDLE_ID", "")
    monkeypatch.setattr(
        device,
        "list_apps",
        lambda: [{"bundle_id": "com.x.WebDriverAgentRunner.xctrunner", "name": "WDA"}],
    )
    assert device.detect_wda_bundle() == "com.x.WebDriverAgentRunner.xctrunner"
    cached = (tmp_path / "wda_bundle").read_text(encoding="utf-8").strip()
    assert cached == "com.x.WebDriverAgentRunner.xctrunner"


def test_wda_bundle_falls_back_to_cache_when_list_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(device.config, "WDA_BUNDLE_ID", "")
    (tmp_path / "wda_bundle").write_text("com.x.cached.xctrunner", encoding="utf-8")
    monkeypatch.setattr(device, "list_apps", lambda: [])
    assert device.detect_wda_bundle() == "com.x.cached.xctrunner"


def test_wda_bundle_none_when_empty_list_and_no_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(device.config, "WDA_BUNDLE_ID", "")
    monkeypatch.setattr(device, "list_apps", lambda: [])
    assert device.detect_wda_bundle() is None


# ---- Developer Disk Image: an iOS update silently unmounts it (bit live
# 2026-08-10, the 26.6 update) — runwda then dies in dtx channel timeouts.
# `image list` prints a "signature" line when mounted, msg "none" when not.


class _Proc:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def test_ddi_mounted_sees_signature_line(monkeypatch):
    out = (
        '{"level":"INFO","msg":"no udid specified using first device in list"}\n'
        '{"level":"INFO","msg":"image signature","signature":"28080689ce6e"}\n'
    )
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc(out))
    assert device.ddi_mounted()


def test_ddi_mounted_false_on_none(monkeypatch):
    out = '{"level":"INFO","msg":"none"}\n'
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc(out))
    monkeypatch.setattr(device, "_pmd3", lambda args, timeout: _Proc("[]"))
    assert not device.ddi_mounted()


# iOS 27 mounts the image as a cryptex at /System/Developer; go-ios answers
# "none" for it (seen 2026-10-03, iOS 27.0.1), pymobiledevice3 lists it.
_CRYPTEX_LIST = json.dumps(
    [{"DiskImageType": "Personalized", "IsMounted": True, "MountPath": "/System/Developer"}]
)


def test_ddi_mounted_sees_cryptex_when_go_ios_says_none(monkeypatch):
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc('{"msg":"none"}\n'))
    monkeypatch.setattr(device, "_pmd3", lambda args, timeout: _Proc(_CRYPTEX_LIST))
    assert device.ddi_mounted()


def test_ddi_mounted_skips_pmd3_when_go_ios_sees_it(monkeypatch):
    out = '{"msg":"image signature","signature":"28080689ce6e"}\n'
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc(out))

    def no_pmd3(args, timeout):
        raise AssertionError("pymobiledevice3 must not run when go-ios already answered")

    monkeypatch.setattr(device, "_pmd3", no_pmd3)
    assert device.ddi_mounted()


def test_cryptex_check_ignores_other_mounts_and_bad_output(monkeypatch):
    other = json.dumps([{"IsMounted": True, "MountPath": "/Developer/Other"}])
    for stdout, code in ((other, 0), ("not json", 0), (_CRYPTEX_LIST, 1)):
        monkeypatch.setattr(device, "_pmd3", lambda args, timeout, s=stdout, c=code: _Proc(s, c))
        assert not device._cryptex_ddi_mounted()


def test_mount_ddi_falls_back_to_pmd3_after_go_ios_tls_failure(monkeypatch):
    out = '{"level":"ERROR","err":"x509: certificate signed by unknown authority"}\n'
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc(out))
    calls = []
    monkeypatch.setattr(device, "_pmd3", lambda args, timeout: calls.append(args) or _Proc(""))
    mounted = iter([False, True])
    monkeypatch.setattr(device, "ddi_mounted", lambda: next(mounted))
    ok, msg = device.mount_ddi()
    assert ok
    assert "pymobiledevice3" in msg
    assert calls == [["mounter", "auto-mount"]]


def test_mount_ddi_names_both_failures(monkeypatch):
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc('{"err":"x509"}\n'))
    monkeypatch.setattr(device, "_pmd3", lambda args, timeout: _Proc("", 1))
    monkeypatch.setattr(device, "ddi_mounted", lambda: False)
    ok, msg = device.mount_ddi()
    assert not ok
    assert "ios image auto" in msg and "pymobiledevice3" in msg


def test_mount_ddi_names_locked_phone(monkeypatch):
    # The one mount failure a human can fix on the spot must be named, not
    # buried in a log tail: DeviceLocked -> "unlock it".
    out = '{"level":"ERROR","msg":"error mounting image","err":"map[Error:DeviceLocked]"}\n'
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc(out))
    monkeypatch.setattr(device, "ddi_mounted", lambda: False)
    ok, msg = device.mount_ddi()
    assert not ok
    assert "unlock" in msg.lower()


def test_mount_ddi_verifies_by_reprobe(monkeypatch):
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _Proc(""))
    monkeypatch.setattr(device, "ddi_mounted", lambda: True)
    ok, msg = device.mount_ddi()
    assert ok
    assert "mounted" in msg


def test_wda_bundle_no_cache_fallback_when_app_really_absent(monkeypatch, tmp_path):
    # A non-empty list without WDA means genuinely uninstalled: the stale
    # cache must NOT resurrect it.
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(device.config, "WDA_BUNDLE_ID", "")
    (tmp_path / "wda_bundle").write_text("com.x.cached.xctrunner", encoding="utf-8")
    monkeypatch.setattr(
        device,
        "list_apps",
        lambda: [{"bundle_id": "com.apple.mobilesafari", "name": ""}],
    )
    assert device.detect_wda_bundle() is None


# ---- list_apps() persistent cache: same deep-sleep-empties-the-list failure
# mode as detect_wda_bundle's own cache, but now lives INSIDE list_apps()
# itself so every caller (helpers.open_app, admin._check_wda_installed,
# detect_wda_bundle) benefits without touching helpers.py.


def _ios_apps_proc(bundle_ids):
    lines = "\n".join(
        f'{{"CFBundleIdentifier":"{bid}","CFBundleName":"{bid}"}}' for bid in bundle_ids
    )
    return _Proc(lines)


def test_list_apps_caches_nonempty_result_to_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(
        device, "_run", lambda args, timeout=30.0: _ios_apps_proc(["com.a.App"])
    )
    apps = device.list_apps()
    assert apps == [{"bundle_id": "com.a.App", "name": "com.a.App"}]
    cached = json.loads((tmp_path / "apps_cache.json").read_text(encoding="utf-8"))
    assert cached == apps


def test_list_apps_falls_back_to_cache_when_live_list_empty(monkeypatch, tmp_path):
    # Deep sleep empties `ios apps --list` while apps stay installed
    # (docs/ERRORS.md) — an empty live result must never overwrite, or shadow,
    # a previously cached good list.
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    (tmp_path / "apps_cache.json").write_text(
        json.dumps([{"bundle_id": "com.a.App", "name": "com.a.App"}]), encoding="utf-8"
    )
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _ios_apps_proc([]))
    assert device.list_apps() == [{"bundle_id": "com.a.App", "name": "com.a.App"}]


def test_list_apps_empty_with_no_cache_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(device, "_run", lambda args, timeout=30.0: _ios_apps_proc([]))
    assert device.list_apps() == []


def test_list_apps_fresh_nonempty_overwrites_stale_cache(monkeypatch, tmp_path):
    # A newly installed app must still be findable — staleness must not stick.
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    (tmp_path / "apps_cache.json").write_text(
        json.dumps([{"bundle_id": "com.old.App", "name": "com.old.App"}]),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        device, "_run", lambda args, timeout=30.0: _ios_apps_proc(["com.new.App"])
    )
    assert device.list_apps() == [{"bundle_id": "com.new.App", "name": "com.new.App"}]
    cached = json.loads((tmp_path / "apps_cache.json").read_text(encoding="utf-8"))
    assert cached == [{"bundle_id": "com.new.App", "name": "com.new.App"}]


# ---- memoized_run(): scopes ios/netstat subprocess results to ONE caller-
# defined run (e.g. one doctor pass). Must never leak across two separate
# runs — "a stale check is a lying check" (project rule).


def test_list_devices_memoized_within_one_run(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    calls = []

    def fake_run(args, timeout=30.0):
        calls.append(args)
        return _Proc('{"deviceList":["00008150-X"]}')

    monkeypatch.setattr(device, "_run", fake_run)
    with device.memoized_run():
        assert device.list_devices() == ["00008150-X"]
        assert device.list_devices() == ["00008150-X"]
    assert len(calls) == 1  # spawned once, not twice, inside the block
    device.list_devices()
    assert len(calls) == 2  # outside the block, a fresh call always re-spawns


def test_list_apps_memoized_within_one_run(monkeypatch, tmp_path):
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    calls = []

    def fake_run(args, timeout=30.0):
        calls.append(args)
        return _ios_apps_proc(["com.a.App"])

    monkeypatch.setattr(device, "_run", fake_run)
    with device.memoized_run():
        device.list_apps()
        device.list_apps()
    assert len(calls) == 1
    with device.memoized_run():  # a separate, later run always re-spawns
        device.list_apps()
    assert len(calls) == 2


def test_netstat_memoized_within_one_run(monkeypatch):
    calls = []

    def fake_subprocess_run(cmd, **kw):
        calls.append(cmd)
        return _Proc("")

    monkeypatch.setattr(device.sys, "platform", "win32")
    if not hasattr(device.subprocess, "CREATE_NO_WINDOW"):
        monkeypatch.setattr(device.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(device.subprocess, "run", fake_subprocess_run)
    with device.memoized_run():
        device.port_exposed_to_lan(8100)
        device.port_exposed_to_lan(9100)  # different port, same netstat output
    assert len(calls) == 1
    device.port_exposed_to_lan(8100)
    assert len(calls) == 2  # outside the block: fresh spawn again


def test_memoized_run_thread_isolated(monkeypatch, tmp_path):
    """A module-global cache lets two overlapping memoized_run() blocks on
    different threads stomp each other's restore: A enters (previous=None),
    B enters while A is still open (previous=A's dict), A exits (global=None),
    B exits (global=A's now-orphaned, populated dict) — every block has
    exited, but the global is a non-None dict nothing ever clears, so a later
    call outside any block returns that frozen data instead of spawning.
    threading.local() gives each thread an independent cache, so neither
    thread's exit can touch the other's, and nothing survives past either
    block. Reproduces the exact interleaving via real threads + events, not a
    simulation, and checks purely through spawn counts (portable against the
    pre-fix module-global implementation too)."""
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    calls = []
    lock = threading.Lock()

    def fake_run(args, timeout=30.0):
        with lock:
            calls.append(args)
        return _Proc('{"deviceList":["00008150-X"]}')

    monkeypatch.setattr(device, "_run", fake_run)

    a_cached = threading.Event()
    b_cached = threading.Event()
    a_exited = threading.Event()
    errors = []

    def thread_a():
        try:
            with device.memoized_run():
                device.list_devices()  # call #1, cached inside A's own block
                a_cached.set()
                assert b_cached.wait(timeout=5), "B never entered its block"
        except Exception as exc:  # don't let a thread swallow its own failure
            errors.append(exc)
        finally:
            a_exited.set()

    def thread_b():
        try:
            assert a_cached.wait(timeout=5), "A never entered its block"
            with device.memoized_run():  # nested-in-time while A is still open
                device.list_devices()  # call #2, B's own block, not A's cache
                b_cached.set()
                assert a_exited.wait(timeout=5), "A never exited its block"
        except Exception as exc:
            errors.append(exc)

    ta = threading.Thread(target=thread_a)
    tb = threading.Thread(target=thread_b)
    ta.start()
    tb.start()
    ta.join(timeout=5)
    tb.join(timeout=5)

    assert not errors
    assert not ta.is_alive() and not tb.is_alive()
    assert len(calls) == 2  # each thread's own block spawned once

    device.list_devices()  # both blocks are closed now: must re-spawn, never
    assert len(calls) == 3  # return whichever thread's cache leaked through


def test_safe_kill_can_spare_the_process_tree(monkeypatch):
    # The tunnel and the forwards are CHILDREN of whatever launched them, so a
    # tree kill aimed at a stale viewer takes the phone link down with it.
    # Measured 2026-08-12: 11 green checks, then a second SideTap launch left
    # the tunnel and WDA dead.
    cmds = []
    monkeypatch.setattr(device.sys, "platform", "win32")
    if not hasattr(device.subprocess, "CREATE_NO_WINDOW"):
        monkeypatch.setattr(device.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(device, "_pid_image", lambda pid: "python.exe")
    monkeypatch.setattr(
        device.subprocess, "run", lambda cmd, **kw: cmds.append((cmd, kw))
    )
    assert device._safe_kill(4242, "python", tree=False) is True
    assert cmds[0][0] == ["taskkill", "/PID", "4242", "/F"]
    assert device._safe_kill(4242, "python") is True  # default still kills the tree
    assert "/T" in cmds[1][0]


# ---- start_tunnel readiness poll -------------------------------------------
# Pins that start_tunnel returns as soon as `tunnel ls` confirms the tunnel,
# that the probe timeout stays inside the 12s cap (tunnel_running's own 15s
# would otherwise leak through it), and that the wintun.dll fix still prints.


def _tunnel_env(monkeypatch, listed_on_call, status="running"):
    clock = [0.0]
    sleeps = []
    probes = []
    monkeypatch.setattr(device.time, "monotonic", lambda: clock[0])

    def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s

    monkeypatch.setattr(device.time, "sleep", fake_sleep)
    monkeypatch.setattr(device, "_spawn", lambda n, a: 1234)

    def fake_running(timeout=10.0):
        probes.append((timeout, clock[0]))
        clock[0] += 0.21  # the measured go-ios process spawn floor
        return len(probes) >= listed_on_call

    monkeypatch.setattr(device, "tunnel_running", fake_running)
    monkeypatch.setattr(device, "proc_status", lambda n: status)
    return clock, sleeps, probes


def test_start_tunnel_returns_as_soon_as_the_tunnel_is_listed(monkeypatch):
    # The 3s this replaced sits in front of DDI mount, WDA launch and the WDA
    # poll on every cold bring-up, every Restart-link click and every
    # deep-sleep self-heal — the moments the header reads "Starting link…".
    clock, sleeps, probes = _tunnel_env(monkeypatch, listed_on_call=2)
    assert device.start_tunnel() is None
    assert clock[0] < device._TUNNEL_READY_TIMEOUT
    assert len(probes) == 2
    assert sleeps == [0.5]  # slept once per FAILED probe, not a flat 3s


def test_start_tunnel_still_raises_when_the_process_died(monkeypatch):
    clock, _sleeps, _probes = _tunnel_env(
        monkeypatch, listed_on_call=10_000, status="dead"
    )
    with pytest.raises(device.DeviceError) as exc:
        device.start_tunnel()
    assert "wintun" in str(exc.value)  # the fix line this function exists for
    assert clock[0] >= device._TUNNEL_READY_TIMEOUT  # used the whole budget


def test_start_tunnel_reports_unreachable_phone_route(monkeypatch):
    _clock, _sleeps, _probes = _tunnel_env(monkeypatch, listed_on_call=10_000)
    with pytest.raises(device.DeviceError, match="phone never answered"):
        device.start_tunnel()


def test_start_tunnel_never_probes_past_its_cap(monkeypatch):
    # tunnel_running() has a 15s budget of its own, longer than the cap, so each
    # probe gets only what is left of the cap.
    clock, _sleeps, probes = _tunnel_env(monkeypatch, listed_on_call=10_000)
    with pytest.raises(device.DeviceError):
        device.start_tunnel()
    for timeout, started in probes:
        assert timeout <= device._TUNNEL_READY_TIMEOUT
        assert timeout <= device._TUNNEL_READY_TIMEOUT - started + 1e-9
    assert clock[0] <= device._TUNNEL_READY_TIMEOUT + 0.25


def test_tunnel_ready_cap_allows_live_rsd_handshake():
    assert device._TUNNEL_READY_TIMEOUT == 12.0


def _decoding_run(raw: bytes):
    """A subprocess.run stand-in that decodes the way the real one does: with
    the encoding/errors the caller passed, else Windows' ANSI default (cp1252,
    strict). That default is what crashed `phone-harness up` on a Vietnamese
    Windows: the reader thread died on a UTF-8 byte and left stdout None."""

    def fake(cmd, **kw):
        return _Proc(raw.decode(kw.get("encoding") or "cp1252", kw.get("errors") or "strict"))

    return fake


def test_list_apps_decodes_go_ios_utf8_app_names(monkeypatch, tmp_path):
    # "\u0110" (D-stroke) is C4 90 in UTF-8, and 0x90 is unmapped in cp1252:
    # exactly the byte in the reported traceback.
    raw = '{"CFBundleIdentifier":"com.vn.App","CFBundleName":"\u0110i\u1ec7n tho\u1ea1i"}\n'
    monkeypatch.setattr(device.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(device, "ios_path", lambda: "ios")
    monkeypatch.setattr(device.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(device.subprocess, "run", _decoding_run(raw.encode("utf-8")))
    assert device.list_apps() == [
        {"bundle_id": "com.vn.App", "name": "\u0110i\u1ec7n tho\u1ea1i"}
    ]


def test_pid_probes_survive_localized_tasklist_output(monkeypatch):
    """tasklist prints in the OEM code page (cp850 on a German Windows), which
    is neither UTF-8 nor ANSI. Only ASCII fields are parsed, so a replaced
    byte changes no result; it just must not raise."""
    raw = "INFORMATION: Es werden keine Aufgaben mit den angegebenen Kriterien ausgef\u00fchrt.\r\n"
    monkeypatch.setattr(device.sys, "platform", "win32")
    monkeypatch.setattr(device.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(device.subprocess, "run", _decoding_run(raw.encode("cp850")))
    assert device._pid_alive(4711) is False
    assert device._pid_image(4711) == ""

"""Signing helpers: profile parsing/validation and temp-folder capture.

No phone or Sideloadly needed - a synthetic .mobileprovision exercises the
same slice-the-plist-out-of-the-CMS-blob path a real one hits.
"""

import plistlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from phone_harness import signing  # noqa: E402

UDID = "00008120-0123456789ABCDEF"
WDA_APP_ID = "ABCDE12345.com.facebook.WebDriverAgentRunner.xctrunner"


def make_profile(
    app_id=WDA_APP_ID,
    expires=None,
    devices=(UDID,),
    name="WDA dev profile",
    certs=(),
):
    """A CMS-ish blob wrapping a real plist, like a .mobileprovision."""
    expires = expires or (datetime.now(timezone.utc) + timedelta(days=6))
    body = {
        "Name": name,
        "TeamIdentifier": ["ABCDE12345"],
        "ExpirationDate": expires,
        "ProvisionedDevices": list(devices),
        "Entitlements": {"application-identifier": app_id},
    }
    if certs:
        body["DeveloperCertificates"] = list(certs)
    plist = plistlib.dumps(body)
    return b"0\x82\x0agarbage-pkcs7-header" + plist + b"\x00\x00signature-trailer"


def test_parse_profile_extracts_fields():
    info = signing.parse_profile(make_profile())
    assert info["app_id"] == WDA_APP_ID
    assert info["team_id"] == "ABCDE12345"
    assert UDID in info["udids"]
    assert isinstance(info["expires"], datetime)


def test_parse_profile_derives_bundle_id_dropping_team_prefix():
    # Sideloadly makes the free-account id unique by appending the team id.
    app_id = "ABCDE12345.com.facebook.WebDriverAgentRunner.xctrunner.ABCDE12345"
    info = signing.parse_profile(make_profile(app_id=app_id))
    assert info["bundle_id"] == "com.facebook.WebDriverAgentRunner.xctrunner.ABCDE12345"


@pytest.mark.parametrize(
    "data",
    [
        b"<?xml version='1.0'?><plist><dict><key>Name</plist>",  # broken XML
        b"<?xml version='1.0'?><plist><array/></plist>",  # not a dict
    ],
)
def test_a_damaged_profile_is_a_signing_error(data):
    # Every caller handles SigningError and nothing else: expat's own error
    # and AttributeError went straight through the doctor and the reminder.
    with pytest.raises(signing.SigningError, match="damaged"):
        signing.parse_profile(data)
    with pytest.raises(signing.SigningError, match="damaged"):
        signing.profile_certs(data)


def test_parse_profile_rejects_non_profile():
    with pytest.raises(signing.SigningError):
        signing.parse_profile(b"not a provisioning profile at all")


def test_valid_wda_profile_passes():
    info = signing.parse_profile(make_profile())
    ok, why = signing.profile_is_valid(info, UDID)
    assert ok, why


def test_non_wda_app_id_rejected():
    info = signing.parse_profile(make_profile(app_id="ABCDE12345.com.some.other.app"))
    ok, why = signing.profile_is_valid(info, UDID)
    assert not ok and "WebDriverAgent" in why


def test_expired_profile_rejected():
    past = datetime.now(timezone.utc) - timedelta(days=1)
    info = signing.parse_profile(make_profile(expires=past))
    ok, why = signing.profile_is_valid(info, UDID)
    assert not ok and "expired" in why


def test_wrong_device_rejected():
    info = signing.parse_profile(make_profile(devices=("00000000-DIFFERENT",)))
    ok, why = signing.profile_is_valid(info, UDID)
    assert not ok and "different device" in why


def test_capture_profile_finds_dropped_file(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "embedded.mobileprovision").write_bytes(make_profile())
    info = signing.capture_profile(
        UDID, timeout=5, dest=tmp_path / "out.mobileprovision", temp_roots=[tmp_path]
    )
    assert info["team_id"] == "ABCDE12345"
    assert (tmp_path / "out.mobileprovision").exists()


def test_capture_profile_extracts_from_ipa(tmp_path):
    import zipfile

    ipa = tmp_path / "WebDriverAgent-signed.ipa"
    with zipfile.ZipFile(ipa, "w") as z:
        z.writestr("Payload/WDA.app/embedded.mobileprovision", make_profile())
    info = signing.capture_profile(
        UDID, timeout=5, dest=tmp_path / "out.mobileprovision", temp_roots=[tmp_path]
    )
    assert info["team_id"] == "ABCDE12345"


def test_capture_profile_times_out_when_absent(tmp_path):
    with pytest.raises(signing.SigningError):
        signing.capture_profile(
            UDID,
            timeout=1,
            dest=tmp_path / "out.mobileprovision",
            temp_roots=[tmp_path],
        )


def _wire_fix_input(monkeypatch, tmp_path, sign=None, up=lambda: 0):
    """Stub everything fix_input touches except the profile bookkeeping."""
    from phone_harness import admin, device

    ipa = tmp_path / "WebDriverAgent.ipa"
    ipa.write_bytes(b"ipa")
    monkeypatch.setattr(signing, "WDA_IPA", ipa)
    monkeypatch.setattr(signing, "PROFILE_PATH", tmp_path / "profile.mobileprovision")
    monkeypatch.setattr(signing, "build_p12", lambda *_a, **_k: None)
    monkeypatch.setattr(signing, "_find_openssl", lambda: "openssl")
    monkeypatch.setattr(device, "current_udid", lambda: UDID)
    signed = []

    def record_sign(_ipa, _p12, profile, **_kwargs):
        signed.append(Path(profile).read_bytes())

    monkeypatch.setattr(device, "sign_app", sign or record_sign)
    monkeypatch.setattr(admin, "up", up)
    return signed


def test_fix_input_keeps_old_profile_when_signing_fails(monkeypatch, tmp_path):
    """The countdown must describe what is ON THE PHONE. Writing the new
    profile to PROFILE_PATH before `ios sign app` succeeds made a failed
    re-sign flip the doctor to a fresh 7-day PASS while the phone kept the
    old, dying signature (adversarial review 2026-08-13)."""
    from phone_harness import device

    def explode(*_a, **_k):
        raise device.DeviceError("phone locked mid-install")

    _wire_fix_input(monkeypatch, tmp_path, sign=explode)
    old = make_profile(name="old, on the phone")
    signing.PROFILE_PATH.write_bytes(old)
    new_file = tmp_path / "fresh.mobileprovision"
    new_file.write_bytes(make_profile(name="fresh, never installed"))

    result = signing.fix_input(profile=new_file)
    assert result["ok"] is False
    assert signing.PROFILE_PATH.read_bytes() == old


def test_fix_input_commits_profile_only_after_signing(monkeypatch, tmp_path):
    """Happy path: sign_app sees the new profile, and PROFILE_PATH still holds
    the old one at that moment — the commit happens after signing succeeds."""
    old = make_profile(name="old")
    new = make_profile(name="new")
    seen_at_sign_time = []

    def sign(_ipa, _p12, profile, **_kwargs):
        seen_at_sign_time.append(signing.PROFILE_PATH.read_bytes())
        assert Path(profile).read_bytes() == new

    _wire_fix_input(monkeypatch, tmp_path, sign=sign)
    signing.PROFILE_PATH.write_bytes(old)
    new_file = tmp_path / "fresh.mobileprovision"
    new_file.write_bytes(new)

    result = signing.fix_input(profile=new_file)
    assert result["ok"] is True
    assert seen_at_sign_time == [old]
    assert signing.PROFILE_PATH.read_bytes() == new


def test_fix_input_reports_a_hung_sign_instead_of_raising(monkeypatch, tmp_path):
    """`ios sign app` hanging past its subprocess timeout raised TimeoutExpired
    straight through fix_input, which killed the viewer's worker thread and
    left the Fix input wizard at 'running' forever (adversarial review
    2026-08-13). It must come back as a normal ok:False result."""
    import subprocess

    def hang(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="ios sign app", timeout=300)

    _wire_fix_input(monkeypatch, tmp_path, sign=hang)
    new_file = tmp_path / "fresh.mobileprovision"
    new_file.write_bytes(make_profile())

    result = signing.fix_input(profile=new_file)
    assert result["ok"] is False
    assert "300" in result["message"] or "timed out" in result["message"]


def test_capture_profile_ignores_wrong_profile(tmp_path):
    (tmp_path / "other.mobileprovision").write_bytes(
        make_profile(app_id="ABCDE12345.com.other.app")
    )
    with pytest.raises(signing.SigningError):
        signing.capture_profile(
            UDID,
            timeout=1,
            dest=tmp_path / "out.mobileprovision",
            temp_roots=[tmp_path],
        )


def _no_sleep(_seconds):
    """Keep the poll loop's real 3s pacing out of the test suite."""


def _fake_device(monkeypatch, *reads):
    """Stand in for the phone: each call to _device_profiles returns one read."""
    calls = iter(reads)
    monkeypatch.setattr(signing, "_device_profiles", lambda _udid: next(calls, []))
    # Whether this PC can sign for a profile has its own tests below.
    monkeypatch.setattr(signing, "_has_key_for", lambda *_a: True)


def test_device_capture_picks_the_freshest_wda_profile(monkeypatch, tmp_path):
    """The phone holds every profile it was ever given - 13 of them on the real
    device, six of them valid WDA ones with different expiries. Expired and
    other apps' must be filtered out, and among the survivors the newest expiry
    has to win: signing with an older-but-still-valid mint would hand back input
    that dies days early.
    """
    expired = make_profile(
        expires=datetime.now(timezone.utc) - timedelta(days=1), name="last week"
    )
    other = make_profile(app_id="ABCDE12345.com.other.app", name="not WDA")
    stale = make_profile(  # valid, so only the expiry comparison rejects it
        expires=datetime.now(timezone.utc) + timedelta(days=2), name="older mint"
    )
    fresh = make_profile(
        expires=datetime.now(timezone.utc) + timedelta(days=7), name="this week"
    )
    _fake_device(monkeypatch, [expired, other, stale, fresh])
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)  # must not wait at all
    dest = tmp_path / "dest.mobileprovision"
    info = signing.capture_profile(UDID, timeout=5, dest=dest)
    assert info["name"] == "this week"
    assert dest.read_bytes() == fresh


def test_device_capture_waits_for_sideloadly_then_reads(monkeypatch, tmp_path):
    """Nothing usable yet means Apple has not minted one, so the human is told
    to click Start - and the next read has to be picked up."""
    fresh = make_profile()
    _fake_device(monkeypatch, [], [fresh])
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    seen = []
    info = signing.capture_profile(
        UDID,
        timeout=30,
        dest=tmp_path / "dest.mobileprovision",
        progress=lambda s, m: seen.append((s, m)),
    )
    assert info["team_id"] == "ABCDE12345"
    assert ("waiting", "armed - click Start in Sideloadly now") in seen
    assert seen[-1][0] == "captured"


def test_device_capture_times_out_naming_the_next_move(monkeypatch, tmp_path):
    """The 2026-08-16 failure: no profile ever arrives. That must name what to
    do, not sit silent - and the old watcher wording is gone with the watcher."""
    _fake_device(monkeypatch)  # every read comes back empty
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    with pytest.raises(signing.SigningError, match="Click Start in Sideloadly"):
        signing.capture_profile(
            UDID, timeout=0.01, dest=tmp_path / "dest.mobileprovision"
        )


def test_device_capture_refuses_another_devices_profile(monkeypatch, tmp_path):
    """A profile for someone else's phone parses fine and would sign fine - and
    then iOS refuses to launch it. It must never be picked."""
    _fake_device(monkeypatch, [make_profile(devices=("00008120-OTHERDEVICE",))])
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    with pytest.raises(signing.SigningError):
        signing.capture_profile(
            UDID, timeout=0.01, dest=tmp_path / "dest.mobileprovision"
        )


# ---- Sideloadly's signing identity: 0.7x files, or 0.80's key + profile -----
# Sideloadly 0.80 moved the key to %LOCALAPPDATA%\Sideloadly\acct-<id>\key.pem
# and writes no certificate file at all (upstream #16, #18), so fix-input died
# on "developer cert not found" on every 0.80 machine. The certificate is in
# the profile's DeveloperCertificates; these pin how a key is matched to it.


def _identity(common_name):
    """A real RSA key (Sideloadly's PEM shape) and a self-signed cert for it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=7))
        .sign(key, hashes.SHA256())
    )
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    return pem, cert.public_bytes(serialization.Encoding.DER)


@pytest.fixture(scope="module")
def identities():
    return {n: _identity(f"Apple Development: {n}") for n in ("a", "b", "stranger")}


@pytest.fixture
def sideloadly(tmp_path, monkeypatch):
    """Point both Sideloadly locations at empty temp folders."""
    roaming, local = tmp_path / "Roaming", tmp_path / "Local"
    roaming.mkdir()
    local.mkdir()
    monkeypatch.setattr(signing, "SIDELOADLY_DIR", roaming)
    monkeypatch.setattr(signing, "SIDELOADLY_ACCOUNTS", local)
    return roaming, local


def _account(local, acct, pem):
    folder = local / f"acct-{acct}"
    folder.mkdir()
    (folder / "key.pem").write_bytes(pem)
    return folder / "key.pem"


def test_sideloadly_07x_files_are_used_as_before(sideloadly, tmp_path):
    roaming, _ = sideloadly
    (roaming / "key.pem").write_bytes(b"key")
    (roaming / "cert-ABCDE12345.pem").write_bytes(b"cert")
    cert, key = signing.sideloadly_identity()
    assert (cert, key) == (roaming / "cert-ABCDE12345.pem", roaming / "key.pem")


def test_sideloadly_080_takes_the_certificate_from_the_profile(
    sideloadly, identities, tmp_path
):
    from cryptography import x509

    _, local = sideloadly
    pem, der = identities["a"]
    key_path = _account(local, "0123456789abcdef", pem)
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[der]))

    cert, key = signing.sideloadly_identity(profile, tmp_path / "out" / "cert.pem")
    assert key == key_path
    assert cert == tmp_path / "out" / "cert.pem"
    assert x509.load_pem_x509_certificate(cert.read_bytes()) == (
        x509.load_der_x509_certificate(der)
    )


def test_several_accounts_pick_the_key_the_profile_was_signed_with(
    sideloadly, identities, tmp_path
):
    _, local = sideloadly
    _account(local, "1111", identities["a"][0])
    wanted = _account(local, "2222", identities["b"][0])
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["b"][1]]))
    _, key = signing.sideloadly_identity(profile, tmp_path / "cert.pem")
    assert key == wanted


def test_a_key_that_matches_no_certificate_says_so(sideloadly, identities, tmp_path):
    _, local = sideloadly
    _account(local, "1111", identities["a"][0])
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["stranger"][1]]))
    with pytest.raises(signing.SigningError, match="matches"):
        signing.sideloadly_identity(profile, tmp_path / "cert.pem")
    assert not (tmp_path / "cert.pem").exists()


def test_no_key_anywhere_names_both_places(sideloadly):
    roaming, local = sideloadly
    with pytest.raises(signing.SigningError) as err:
        signing.sideloadly_identity()
    assert str(roaming) in str(err.value) and str(local) in str(err.value)


def test_a_080_key_without_a_profile_explains_where_the_cert_is(
    sideloadly, identities
):
    _, local = sideloadly
    _account(local, "1111", identities["a"][0])
    with pytest.raises(signing.SigningError, match="inside the provisioning"):
        signing.sideloadly_identity()


def _pem_cert(der):
    import ssl

    return ssl.DER_cert_to_PEM_cert(der).encode("ascii")


def test_leftover_07x_files_never_beat_the_profile(sideloadly, identities, tmp_path):
    """A PC upgraded to 0.80 can keep 0.7x's key and certificate. They are not
    in the profile 0.80 minted, so signing with them is refused on install, and
    returning them first meant every retry did."""
    roaming, local = sideloadly
    (roaming / "key.pem").write_bytes(identities["a"][0])
    (roaming / "cert-ABCDE12345.pem").write_bytes(_pem_cert(identities["a"][1]))
    new_key = _account(local, "1111", identities["b"][0])
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["b"][1]]))
    cert, key = signing.sideloadly_identity(profile, tmp_path / "cert.pem")
    assert (cert, key) == (tmp_path / "cert.pem", new_key)


def test_07x_files_the_profile_names_are_used_as_they_are(
    sideloadly, identities, tmp_path
):
    roaming, _ = sideloadly
    (roaming / "key.pem").write_bytes(identities["b"][0])
    (roaming / "cert-AAAAAAAAAA.pem").write_bytes(_pem_cert(identities["a"][1]))
    (roaming / "cert-ZZZZZZZZZZ.pem").write_bytes(_pem_cert(identities["b"][1]))
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["b"][1]]))
    cert, key = signing.sideloadly_identity(profile, tmp_path / "cert.pem")
    assert (cert, key) == (roaming / "cert-ZZZZZZZZZZ.pem", roaming / "key.pem")
    assert not (tmp_path / "cert.pem").exists()


def test_what_cannot_be_read_never_hides_what_can(sideloadly, identities, tmp_path):
    _, local = sideloadly
    _account(local, "1111", b"")  # sorts first
    wanted = _account(local, "2222", identities["a"][0])
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[b"not a certificate", identities["a"][1]]))
    _, key = signing.sideloadly_identity(profile, tmp_path / "cert.pem")
    assert key == wanted


def test_an_unreadable_key_is_named_in_the_mismatch(sideloadly, identities, tmp_path):
    # Without it the advice ("sign here with the Apple ID that installed it")
    # sends the human round a loop that can never fix a damaged key file.
    _, local = sideloadly
    broken = _account(local, "1111", b"-----BEGIN NOTHING-----")
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["a"][1]]))
    with pytest.raises(signing.SigningError) as err:
        signing.sideloadly_identity(profile, tmp_path / "cert.pem")
    assert "could not read 1" in str(err.value) and str(broken) in str(err.value)


def test_missing_cryptography_is_an_answer_not_a_traceback(
    sideloadly, identities, tmp_path, monkeypatch
):
    _, local = sideloadly
    _account(local, "1111", identities["a"][0])
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["a"][1]]))
    monkeypatch.setitem(sys.modules, "cryptography", None)  # import raises
    with pytest.raises(signing.SigningError, match="requirements.txt"):
        signing.sideloadly_identity(profile, tmp_path / "cert.pem")


def test_capture_takes_the_profile_this_pc_can_sign_for(
    sideloadly, identities, monkeypatch, tmp_path
):
    """Same expiry, or even a later one, on a profile from another PC: picking
    it failed at the .p12 on every retry, though the right one was there."""
    _, local = sideloadly
    _account(local, "1111", identities["a"][0])
    soon = datetime.now(timezone.utc) + timedelta(days=3)
    later = soon + timedelta(days=2)
    stranger = [identities["stranger"][1]]
    reads = [
        make_profile(expires=soon, name="tie", certs=stranger),
        make_profile(expires=later, name="later", certs=stranger),
        make_profile(expires=soon, name="mine", certs=[identities["a"][1]]),
    ]
    monkeypatch.setattr(signing, "_device_profiles", lambda _udid: reads)
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    dest = tmp_path / "dest.mobileprovision"
    assert signing.capture_profile(UDID, timeout=5, dest=dest)["name"] == "mine"


def test_capture_names_a_key_file_it_could_not_read(
    sideloadly, identities, monkeypatch, tmp_path
):
    """The phone's profile is ours, its key file is damaged. Ten minutes of
    waiting and then "signed with another Apple ID" named the wrong culprit."""
    _, local = sideloadly
    broken = _account(local, "1111", identities["a"][0][:200])
    ours = make_profile(certs=[identities["a"][1]])
    monkeypatch.setattr(signing, "_device_profiles", lambda _udid: [ours, ours])
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    clock = iter([0.0, 1.0, 99.0, 99.0])  # one wait, then out of time
    monkeypatch.setattr(signing.time, "time", lambda: next(clock))
    seen = []
    with pytest.raises(signing.SigningError) as err:
        signing.capture_profile(
            UDID,
            timeout=10,
            dest=tmp_path / "dest.mobileprovision",
            progress=lambda s, m: seen.append(m),
        )
    assert str(err.value).count(str(broken)) == 1  # once, however many profiles
    assert "another Apple ID" not in str(err.value)
    assert str(broken) in seen[0]


def test_capture_asks_for_a_sign_when_no_key_here_matches(
    sideloadly, identities, monkeypatch, tmp_path
):
    """Only another PC's profile on the phone: a new sign is the only way out,
    so ask for it, and say why if it never comes."""
    _, local = sideloadly
    theirs = make_profile(certs=[identities["stranger"][1]])
    mine = make_profile(name="mine", certs=[identities["a"][1]])
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    monkeypatch.setattr(signing, "_device_profiles", lambda _udid: [theirs])
    dest = tmp_path / "dest.mobileprovision"
    with pytest.raises(signing.SigningError, match="another PC"):
        signing.capture_profile(UDID, timeout=0.01, dest=dest)
    assert not dest.exists()

    reads = iter([[theirs], [theirs, mine]])

    def read(_udid):
        now = next(reads)
        if len(now) == 2:  # the Sideloadly sign writes the key too
            _account(local, "1111", identities["a"][0])
        return now

    monkeypatch.setattr(signing, "_device_profiles", read)
    seen = []
    info = signing.capture_profile(
        UDID, timeout=30, dest=dest, progress=lambda s, m: seen.append((s, m))
    )
    assert info["name"] == "mine"
    assert seen[0][0] == "waiting" and "no key" in seen[0][1]


@pytest.mark.skipif(signing._find_openssl() is None, reason="needs openssl")
def test_build_p12_from_a_080_layout_holds_the_matching_pair(
    sideloadly, identities, tmp_path
):
    """End to end through the real openssl: the .p12 go-ios signs with carries
    the profile's certificate and the key that belongs to it."""
    from cryptography.hazmat.primitives.serialization import Encoding, pkcs12

    _, local = sideloadly
    _account(local, "2222", identities["b"][0])
    profile = tmp_path / "p.mobileprovision"
    profile.write_bytes(make_profile(certs=[identities["a"][1], identities["b"][1]]))
    p12 = signing.build_p12(tmp_path / "wda.p12", "pw", profile=profile)
    key, cert, _ = pkcs12.load_key_and_certificates(p12.read_bytes(), b"pw")
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()
    assert cert.public_bytes(Encoding.DER) == identities["b"][1]


def test_fix_input_builds_the_p12_from_the_captured_profile(monkeypatch, tmp_path):
    """The p12 is built AFTER the profile is known, and from it: on 0.80 the
    certificate exists nowhere else, and on a fresh PC the key is created by
    the Sideloadly sign that the capture prompts for."""
    _wire_fix_input(monkeypatch, tmp_path)
    order = []
    captured = make_profile(name="captured")

    def capture(udid, timeout, dest, progress):
        order.append("capture")
        dest.write_bytes(captured)
        return signing.parse_profile(captured)

    def build(*_a, profile=None, **_k):
        order.append(("build_p12", profile.read_bytes() == captured))

    monkeypatch.setattr(signing, "capture_profile", capture)
    monkeypatch.setattr(signing, "build_p12", build)
    assert signing.fix_input()["ok"]
    assert order == ["capture", ("build_p12", True)]


def test_missing_openssl_is_said_before_anyone_signs(monkeypatch, tmp_path):
    """Building the .p12 after the capture must not move this error behind a
    Sideloadly sign the human waited for, which also leaves the phone on a bare
    install that does not run."""
    _wire_fix_input(monkeypatch, tmp_path)
    monkeypatch.setattr(signing, "_find_openssl", lambda: None)

    def never(*_a, **_k):
        raise AssertionError("asked for a Sideloadly sign without openssl")

    monkeypatch.setattr(signing, "capture_profile", never)
    out = signing.fix_input()
    assert not out["ok"] and "openssl not found" in out["message"]


def test_a_failed_p12_leaves_nothing_pending(monkeypatch, tmp_path):
    # `.pending` means a sign started and never committed. Here none started.
    _wire_fix_input(monkeypatch, tmp_path)
    supplied = tmp_path / "supplied.mobileprovision"
    supplied.write_bytes(make_profile())

    def broken(**_k):
        raise signing.SigningError("no key matches")

    monkeypatch.setattr(signing, "build_p12", broken)
    out = signing.fix_input(profile=supplied)
    assert not out["ok"] and "no key matches" in out["message"]
    assert not list(tmp_path.glob("*.pending"))


def test_the_wizard_lists_the_steps_in_the_order_they_happen(monkeypatch, tmp_path):
    """viewer.html ticks every step above the current one. Listed out of order,
    "Build signing identity" showed done during the whole Sideloadly wait, and
    then the list ran backwards."""
    import re

    from phone_harness import viewer

    _wire_fix_input(monkeypatch, tmp_path)
    fresh = make_profile()
    _fake_device(monkeypatch, [], [fresh])  # waits once, then captures
    monkeypatch.setattr(signing.time, "sleep", _no_sleep)
    steps = []
    out = signing.fix_input(progress=lambda step, _m: steps.append(step))
    steps.append(out["step"])
    html = (Path(viewer.__file__).parent / "viewer.html").read_text(encoding="utf-8")
    block = re.search(r"const FIX_STEPS = \[(.*?)\n\];", html, re.S).group(1)
    listed = re.findall(r"^  \['(\w+)',", block, re.M)
    assert steps == listed
    source = Path(viewer.__file__).read_text(encoding="utf-8")
    assert f'running=True, step="{listed[0]}"' in source  # where the job starts

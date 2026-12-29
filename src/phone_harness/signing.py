"""Fix touch input on a free Apple ID: capture Sideloadly's provisioning
profile locally, then re-sign WDA (nested .xctest included) with go-ios.

Why this module exists (kept out of device.py, which only manages go-ios
processes): the input driver fails because Sideloadly signs the WebDriverAgent
host app but leaves the nested WebDriverAgentRunner.xctest unsigned, so iOS
Library Validation rejects it. The fix is:

  1. Let the human run Sideloadly once (a real Apple login - we never script
     Apple auth or reuse session tokens) so Apple mints a fresh 7-day profile.
  2. Read that profile back off the PHONE, not off this PC (see below).
  3. Build a .p12 from Sideloadly's own developer key (same Team ID it uses to
     mint the profile) with openssl. Sideloadly 0.7x left the certificate
     beside the key; 0.80 writes none, so it is taken from the profile, whose
     DeveloperCertificates carry it.
  4. Re-sign the whole IPA with `ios sign app` - this signs the nested .xctest
     with the Team ID, which is what was missing.

Step 2 used to watch %TEMP% for the `embedded.mobileprovision` Sideloadly was
believed to stage there. It does not: an mtime scan of every temp root across a
sign that SUCCEEDED found Sideloadly 0.60 wrote exactly three files
(account-appids.json, sessions.json, installations.db) and no profile anywhere -
it signs in memory and streams the IPA to the device (docs/ERRORS.md,
2026-08-16). No watcher can catch a file that is never written. iOS, though,
keeps every installed profile at /var/MobileDevice/ProvisioningProfiles/, and
misagent still hands them over on iOS 26.6, so that is where we read it from.
go-ios cannot do this (no misagent: `ios profile list` is MCInstall, AFC returns
error 8, and both `sign app` and `ui install` make --profile mandatory), which
is why pymobiledevice3 is a dependency.

Reading from the phone also means a profile that is still valid needs no
Sideloadly click at all - mid-week re-signs just work.

Everything here is local: openssl on the user's own key, a USB read from the
phone, and go-ios signing. No network calls, no Apple authentication.
"""

from __future__ import annotations

import asyncio
import base64
import os
import plistlib
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import config, device

WDA_IPA = config.REPO_ROOT / "wda" / "WebDriverAgent.ipa"
P12_PATH = config.STATE_DIR / "wda.p12"
PROFILE_PATH = config.STATE_DIR / "profile.mobileprovision"
P12_PASSWORD = "wda"

# Where Sideloadly keeps the free-account developer identity. Up to 0.7x:
# key.pem beside one cert-*.pem in %APPDATA%. From 0.80: one acct-<id> folder
# per Apple ID under %LOCALAPPDATA%, holding key.pem and NO certificate file at
# all (confirmed on a 0.80 install 2026-12-21; issues #16 and #18). The
# certificate is still in every profile Sideloadly mints, under
# DeveloperCertificates, so 0.80 is served by matching a key to that.
SIDELOADLY_DIR = Path(os.environ.get("APPDATA", "")) / "Sideloadly"
SIDELOADLY_ACCOUNTS = Path(os.environ.get("LOCALAPPDATA", "")) / "Sideloadly"

# What a WDA provisioning profile's app id looks like (case-insensitive match).
_WDA_MARKER = "webdriveragent"

Progress = Callable[[str, str], None]


class SigningError(RuntimeError):
    pass


def _noop(*_args) -> None:  # default progress sink
    pass


def _pro_provider():
    """The optional sidetap-pro package, or None (open-source flow, untouched).

    Discovery is one .env key: SIDETAP_PRO_PATH points at the private repo's
    src/. An import failure PRINTS to stderr and falls back - a pro user whose
    install broke should see why they are suddenly on 7-day signing - but never
    raises: the open core must work with no pro package anywhere near it.
    """
    pro_path = config.get("SIDETAP_PRO_PATH")
    if not pro_path:
        return None
    if pro_path not in sys.path:
        sys.path.insert(0, pro_path)
    try:
        import sidetap_pro
    except Exception as exc:  # any import-time breakage, not just ImportError
        print(f"sidetap-pro at {pro_path} failed to import: {exc}", file=sys.stderr)
        return None
    return sidetap_pro


# ---- Sideloadly developer identity -> .p12 ---------------------------------


def _profile_plist(data: bytes) -> dict:
    """The plist inside a CMS-signed .mobileprovision: it sits verbatim between
    the <?xml ...> and </plist> markers. Anything unreadable is a SigningError,
    the one failure every caller handles."""
    start = data.find(b"<?xml")
    end = data.find(b"</plist>")
    if start == -1 or end == -1:
        raise SigningError("not a provisioning profile (no embedded plist)")
    try:
        plist = plistlib.loads(data[start : end + len(b"</plist>")])
    except Exception as exc:  # expat, plistlib and ValueError all come out of it
        raise SigningError(f"damaged provisioning profile: {exc}") from exc
    if not isinstance(plist, dict):
        raise SigningError("damaged provisioning profile (its plist is not a dict)")
    return plist


def profile_certs(data: bytes) -> list[bytes]:
    """The DER certificates a provisioning profile embeds (DeveloperCertificates):
    the identities allowed to sign for it. A free account's profile has one."""
    certs = _profile_plist(data).get("DeveloperCertificates", [])
    return [c for c in certs if isinstance(c, bytes)]


def _sideloadly_keys() -> list[Path]:
    """Every Sideloadly private key on this machine, legacy location first."""
    keys = [SIDELOADLY_DIR / "key.pem"] if (SIDELOADLY_DIR / "key.pem").exists() else []
    return keys + sorted(SIDELOADLY_ACCOUNTS.glob("acct-*/key.pem"))


def _legacy_certs() -> list[Path]:
    """0.7x's certificate files, only while the key they belong to is there."""
    if not (SIDELOADLY_DIR / "key.pem").exists():
        return []
    return sorted(SIDELOADLY_DIR.glob("cert-*.pem"))


def _is_one_of(cert_pem: Path, certs: list[bytes]) -> bool:
    try:
        return ssl.PEM_cert_to_DER_cert(cert_pem.read_text("ascii")) in certs
    except (OSError, ValueError):
        return False


def _matching_cert(
    keys: list[Path], certs: list[bytes], unreadable: list[str] | None = None
) -> tuple[bytes, Path] | None:
    """The (certificate, key) pair whose public keys are the same, or None.

    A certificate or key that cannot be read is skipped, so it never hides one
    that can; keys skipped that way are named in `unreadable`. `cryptography`
    is imported lazily. pymobiledevice3 brings it along, but fix-input with a
    profile argument never needs pymobiledevice3, so it can be missing."""
    try:
        from cryptography import x509
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives import serialization
    except ImportError as exc:
        raise SigningError(
            "the cryptography package is required to match Sideloadly's key to "
            "the profile. Install it with: pip install -r requirements.txt"
        ) from exc

    def spki(public_key) -> bytes:
        return public_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    wanted = {}
    for cert in certs:
        try:
            wanted[spki(x509.load_der_x509_certificate(cert).public_key())] = cert
        except (ValueError, UnsupportedAlgorithm):
            continue
    for key in keys:
        try:
            private = serialization.load_pem_private_key(key.read_bytes(), password=None)
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm) as exc:
            if unreadable is not None:
                unreadable.append(f"{key}: {exc}")
            continue
        cert = wanted.get(spki(private.public_key()))
        if cert is not None:
            return cert, key
    return None


def _has_key_for(profile_data: bytes, unreadable: list[str] | None = None) -> bool:
    """Can this PC sign for this profile? False for one minted with another
    Apple ID, on another PC, or with a certificate that was since replaced.
    Also for one whose key file is damaged: `unreadable` names those."""
    certs = profile_certs(profile_data)
    if any(_is_one_of(pem, certs) for pem in _legacy_certs()):
        return True
    return _matching_cert(_sideloadly_keys(), certs, unreadable) is not None


def sideloadly_identity(
    profile: Path | None = None, cert_dest: Path | None = None
) -> tuple[Path, Path]:
    """Return (cert.pem, key.pem) for Sideloadly's signing identity, or raise
    with a fix hint.

    `profile` decides which identity: only a certificate in its
    DeveloperCertificates may sign for it. Sideloadly 0.7x left both files in
    %APPDATA%\\Sideloadly, and those are used when the profile names them. A PC
    upgraded to 0.80 can still hold them, and they are the WRONG pair for
    whatever 0.80 minted since. 0.80+ leaves only a key per Apple ID, so the
    certificate comes out of the profile: the one sharing a public key with a
    key here, which also picks the right account when there are several. It is
    written to `cert_dest` (default: beside the .p12) for openssl to read.
    """
    legacy_key = SIDELOADLY_DIR / "key.pem"
    legacy_certs = _legacy_certs()
    keys = _sideloadly_keys()
    if not keys:
        raise SigningError(
            "no Sideloadly signing key found: looked for key.pem in "
            f"{SIDELOADLY_DIR} (Sideloadly 0.7x) and in "
            f"{SIDELOADLY_ACCOUNTS}\\acct-*\\ (0.80 and later). Sign WDA in "
            "Sideloadly once so it creates the key, then retry."
        )
    if profile is None or not profile.exists():
        if legacy_certs:
            return legacy_certs[0], legacy_key
        raise SigningError(
            f"found a Sideloadly key ({keys[0]}) but no certificate file: "
            "Sideloadly 0.80 and later keep it only inside the provisioning "
            "profile, and none was given."
        )
    certs = profile_certs(profile.read_bytes())
    for pem in legacy_certs:
        if _is_one_of(pem, certs):
            return pem, legacy_key
    unreadable: list[str] = []
    hit = _matching_cert(keys, certs, unreadable)
    if hit is None:
        skipped = (
            f" (could not read {len(unreadable)}: {'; '.join(unreadable)})"
            if unreadable
            else ""
        )
        raise SigningError(
            f"none of the {len(keys)} Sideloadly key(s) on this PC matches the "
            f"{len(certs)} certificate(s) in the WebDriverAgent profile"
            f"{skipped}, so it was signed with another Apple ID or on another "
            "PC. Sign WDA in Sideloadly here, with the Apple ID that installed "
            "it, then retry."
        )
    cert, key = hit
    dest = cert_dest or P12_PATH.with_name("sideloadly_cert.pem")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(_pem("CERTIFICATE", cert))
    return dest, key


def _pem(label: str, der: bytes) -> bytes:
    body = base64.b64encode(der).decode("ascii")
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    return "\n".join([f"-----BEGIN {label}-----", *lines, f"-----END {label}-----", ""]).encode()


def _find_openssl() -> str | None:
    """openssl from PATH, else Git for Windows' copies (PowerShell-launched
    processes often lack Git's bin dirs on PATH; bash-launched ones have them)."""
    found = shutil.which("openssl")
    if found:
        return found
    for cand in (
        Path("C:/Program Files/Git/mingw64/bin/openssl.exe"),
        Path("C:/Program Files/Git/usr/bin/openssl.exe"),
    ):
        if cand.exists():
            return str(cand)
    return None


def _require_openssl() -> str:
    openssl = _find_openssl()
    if not openssl:
        raise SigningError(
            "openssl not found on PATH (Git for Windows ships it in "
            "C:\\Program Files\\Git\\mingw64\\bin)."
        )
    return openssl


def build_p12(
    dest: Path = P12_PATH, password: str = P12_PASSWORD, profile: Path | None = None
) -> Path:
    """Build a .p12 from Sideloadly's cert/key so the signing identity matches
    the profile Sideloadly mints (same Team ID). `profile` supplies the
    certificate on Sideloadly 0.80+, which writes no certificate file."""
    openssl = _require_openssl()
    cert, key = sideloadly_identity(profile, dest.with_name("sideloadly_cert.pem"))
    dest.parent.mkdir(exist_ok=True)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        [
            openssl,
            "pkcs12",
            "-export",
            "-out",
            str(dest),
            "-inkey",
            str(key),
            "-in",
            str(cert),
            "-passout",
            f"pass:{password}",
            "-name",
            "WDA",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=flags,
    )
    if proc.returncode != 0 or not dest.exists():
        raise SigningError(f"openssl failed to build the .p12:\n{proc.stderr.strip()}")
    return dest


# ---- provisioning profile parsing / validation -----------------------------


def parse_profile(data: bytes) -> dict:
    """Pull the plist out of a CMS-signed .mobileprovision and summarize it."""
    plist = _profile_plist(data)
    ent = plist.get("Entitlements", {})
    app_id = ent.get("application-identifier", "")
    team_id = (plist.get("TeamIdentifier") or [""])[0]
    # application-identifier is "<TeamID>.<bundleid>"; the bundle id is what the
    # re-signed app must carry so the profile accepts it. On a free account
    # Sideloadly makes the bundle id unique by appending the team id.
    bundle_id = (
        app_id[len(team_id) + 1 :] if app_id.startswith(team_id + ".") else app_id
    )
    return {
        "name": plist.get("Name", ""),
        "app_id": app_id,
        "bundle_id": bundle_id,
        "team_id": team_id,
        "expires": plist.get("ExpirationDate"),
        "udids": list(plist.get("ProvisionedDevices", []) or []),
    }


def profile_is_valid(info: dict, udid: str | None) -> tuple[bool, str]:
    """Is this the profile we want: WDA app id, our device, not expired."""
    if _WDA_MARKER not in info["app_id"].lower():
        return False, f"app id {info['app_id']!r} is not WebDriverAgent"
    exp = info.get("expires")
    if isinstance(exp, datetime):
        exp_utc = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
        if exp_utc <= datetime.now(timezone.utc):
            return False, f"profile expired {exp_utc:%Y-%m-%d}"
    if udid and info["udids"] and udid not in info["udids"]:
        return False, "profile is for a different device"
    return True, "ok"


def _recent_subdirs(root: Path, newer_than: float) -> list[Path]:
    """Immediate subdirectories of root touched since `newer_than`.

    Sideloadly signs inside a fresh `%TEMP%/tmpXXXXXXXX` folder (Python
    tempfile). Walking only those - not all of %TEMP%, which can hold tens of
    thousands of files - keeps each scan fast enough to catch the profile before
    Sideloadly deletes it on cleanup.
    """
    out = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir() and entry.stat().st_mtime >= newer_than:
                        out.append(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def _read_profile_file(fp: Path, newer_than: float):
    """Yield (source, bytes) if fp is a recent profile or a resigned ipa that
    holds one; silent on anything else."""
    low = fp.name.lower()
    try:
        if fp.stat().st_mtime < newer_than:
            return
    except OSError:
        return
    if low.endswith(".mobileprovision"):
        try:
            yield fp, fp.read_bytes()
        except OSError:
            return
    elif low.endswith(".ipa"):
        try:
            with zipfile.ZipFile(fp) as z:
                for n in z.namelist():
                    if n.lower().endswith("embedded.mobileprovision"):
                        yield fp, z.read(n)
        except (OSError, zipfile.BadZipFile):
            return


def _profiles_in(path: Path, newer_than: float):
    """Yield (source, bytes) for profiles anywhere under directory `path`."""
    try:
        walker = os.walk(path)
    except OSError:
        return
    for dirpath, _dirs, files in walker:
        for fname in files:
            yield from _read_profile_file(Path(dirpath) / fname, newer_than)


def _iter_profile_bytes(root: Path, newer_than: float):
    """Yield (source, bytes) for freshly written profiles: loose files sitting
    directly in root, plus everything inside recently touched subdirs."""
    try:
        entries = list(os.scandir(root))
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_file():
            yield from _read_profile_file(Path(entry.path), newer_than)
    for sub in _recent_subdirs(root, newer_than):
        yield from _profiles_in(sub, newer_than)


def _expires_at(info: dict) -> datetime:
    """Profile expiry as an aware datetime; missing/odd values sort oldest."""
    exp = info.get("expires")
    if not isinstance(exp, datetime):
        return datetime.min.replace(tzinfo=timezone.utc)
    return exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)


def _device_profiles(udid: str | None) -> list[bytes]:
    """Every provisioning profile iOS is holding, as raw .mobileprovision bytes.

    This is the only copy that exists after a Sideloadly sign (module docstring),
    so it is the whole capture path - not a fallback.
    """
    try:
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.misagent import MisagentService
    except ImportError as exc:
        raise SigningError(
            "pymobiledevice3 is required to read the profile off the phone. "
            "Install it with: pip install -r requirements.txt"
        ) from exc

    async def pull():
        lockdown = await create_using_usbmux(serial=udid)
        return await MisagentService(lockdown=lockdown).copy_all()

    try:
        return [bytes(p.buf) for p in asyncio.run(pull())]
    except Exception as exc:  # any transport/pairing failure, named not swallowed
        raise SigningError(
            f"could not read provisioning profiles from the phone: {exc}"
        ) from exc


def capture_profile(
    udid: str | None,
    timeout: float = 600.0,
    dest: Path = PROFILE_PATH,
    progress: Progress = _noop,
    temp_roots: list[Path] | None = None,
) -> dict:
    """Get the WDA profile Apple minted, reading it back off the phone.

    Polls the device rather than this PC, because Sideloadly never writes the
    profile to disk (module docstring). The first read happens immediately, so
    a still-valid profile returns without the human touching Sideloadly at all.
    `temp_roots` forces the legacy filesystem scan (used by tests). Returns the
    parsed, validated profile info and copies bytes to dest.
    """
    if temp_roots is not None:
        return _capture_via_poll(udid, timeout, dest, progress, temp_roots)
    return _capture_from_device(udid, timeout, dest, progress)


def _capture_from_device(
    udid: str | None, timeout: float, dest: Path, progress: Progress
) -> dict:
    """Poll /var/MobileDevice/ProvisioningProfiles until a usable one shows up.

    Usable includes "this PC holds a key for it". The phone keeps every profile
    it was ever given, and one minted with another Apple ID, on another PC or
    with a replaced certificate can expire last (or tie: Apple pins re-signs to
    the original window). Taking it failed at the .p12 on every retry, and
    signing again, as that error says to, could lose to it again.
    """
    deadline = time.time() + timeout
    prompted = False
    while True:
        best: tuple[dict, bytes] | None = None
        foreign = False
        unreadable: list[str] = []
        for data in _device_profiles(udid):
            try:
                info = parse_profile(data)
            except SigningError:
                continue  # some other app's profile, or one we can't read
            if not profile_is_valid(info, udid)[0]:
                continue
            if not _has_key_for(data, unreadable):
                foreign = True
                continue
            # Several WDA profiles can coexist; the newest expiry is this mint.
            if best is None or _expires_at(info) > _expires_at(best[0]):
                best = (info, data)
        if best is not None:
            info, data = best
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(data)
            info["source"] = "phone: /var/MobileDevice/ProvisioningProfiles"
            progress("captured", f"read profile '{info['name']}' off the phone")
            return info
        # A damaged key file and a stranger's profile look the same from here,
        # and "signed with another Apple ID" is the wrong hunt for the first.
        bad_keys = "; ".join(dict.fromkeys(unreadable))
        left = int(deadline - time.time())
        if left <= 0:
            break
        if prompted:
            progress(
                "waiting",
                f"click Start in Sideloadly - {left // 60}m {left % 60:02d}s left",
            )
        else:
            why = ""
            if bad_keys:
                why = f" (could not read a Sideloadly key: {bad_keys})"
            elif foreign:
                why = (
                    " (this PC has no key for the profile on the phone, so it "
                    "needs a new one)"
                )
            progress("waiting", f"armed - click Start in Sideloadly now{why}")
            prompted = True
        time.sleep(3)
    if bad_keys:
        raise SigningError(
            "the phone has a WebDriverAgent profile, but no Sideloadly key on "
            f"this PC could be matched to it. Could not read: {bad_keys}. Signing "
            "WDA in Sideloadly again should write a new key; then retry."
        )
    if foreign:
        raise SigningError(
            "the phone has a WebDriverAgent profile, but no Sideloadly key on "
            "this PC matches it: it was signed with another Apple ID or on "
            "another PC, and no new one arrived during the wait. Run fix-input "
            "again and click Start in Sideloadly here while it waits."
        )
    raise SigningError(
        "no usable WebDriverAgent profile on the phone. Click Start in Sideloadly "
        "during the wait so Apple mints one, or pass a profile directly: "
        "phone-harness fix-input <path-to.mobileprovision>"
    )


def _capture_via_poll(
    udid: str | None,
    timeout: float,
    dest: Path,
    progress: Progress,
    temp_roots: list[Path] | None,
) -> dict:
    """Polling fallback: scan fresh temp subdirs for the profile."""
    roots = temp_roots or [Path(tempfile.gettempdir())]
    override = os.environ.get("SIDELOADLY_TEMP")
    if override:
        roots.insert(0, Path(override))
    start = time.time()
    # allow a small backdate so a file written just as we start still counts
    newer_than = start - 3
    deadline = start + timeout
    ticks = 0
    while time.time() < deadline:
        for root in roots:
            for src, data in _iter_profile_bytes(root, newer_than):
                try:
                    info = parse_profile(data)
                except SigningError:
                    continue  # partial write; try again next poll
                ok, _why = profile_is_valid(info, udid)
                if ok:
                    dest.parent.mkdir(exist_ok=True)
                    dest.write_bytes(data)
                    info["source"] = str(src)
                    progress("captured", f"got profile '{info['name']}'")
                    return info
        ticks += 1
        progress("waiting", f"watching for Sideloadly to sign... ({ticks})")
        time.sleep(0.7)
    raise SigningError(
        "timed out waiting for the profile. Make sure you clicked Start in "
        "Sideloadly and it finished signing. You can also pass the profile path "
        "directly: phone-harness fix-input <path-to.mobileprovision>"
    )


# ---- orchestration ---------------------------------------------------------


def fix_input(  # noqa: vulture  (viewer worker + dispatched by name from run.py)
    profile: Path | None = None,
    timeout: float = 600.0,
    progress: Progress = _noop,
) -> dict:
    """End to end: capture (or accept) the profile, build p12, re-sign, bring up.

    Returns {"ok": bool, "step": str, "message": str}. `progress(step, message)`
    is called at each stage so a CLI or the viewer can show live status.
    """
    if not WDA_IPA.exists():
        return {
            "ok": False,
            "step": "error",
            "message": f"WDA IPA not found at {WDA_IPA}. Run docs/setup step 3 first.",
        }

    pro = _pro_provider()
    if pro is not None and profile is not None:
        # A supplied profile is a Sideloadly-era tool; signing it with the pro
        # cert would mix teams. Refuse rather than guess which identity wins.
        return {
            "ok": False,
            "step": "error",
            "message": "sidetap-pro manages its own profile; run fix-input "
            "without a profile argument (or remove SIDETAP_PRO_PATH from .env).",
        }

    try:
        udid = device.current_udid()
        # The new profile goes to a staging path first. PROFILE_PATH is what
        # the doctor's countdown reads, so it must describe what is ON THE
        # PHONE: committing before `ios sign app` succeeds turned a failed
        # re-sign into a fresh 7-day PASS over the old, dying signature.
        pending = PROFILE_PATH.with_name(PROFILE_PATH.name + ".pending")

        ident = None
        if pro is not None:
            try:
                # None while setup is incomplete (fall through to Sideloadly);
                # raises when configured-but-broken (expired identity), which
                # must NOT silently downgrade a pro user to 7-day signing.
                ident = pro.identity_for(udid, progress)
            except Exception as exc:
                return {"ok": False, "step": "error", "message": f"sidetap-pro: {exc}"}

        if ident is not None:
            p12_path, p12_password, data = ident
            info = parse_profile(data)
            ok, why = profile_is_valid(info, udid)
            if not ok:
                return {"ok": False, "step": "error", "message": f"bad profile: {why}"}
            pending.parent.mkdir(exist_ok=True)
            pending.write_bytes(data)
        else:
            # Before the capture, not inside build_p12 after it: the capture can
            # ask for a Sideloadly sign and wait ten minutes, and a bare
            # Sideloadly install does not run until the re-sign that needs this.
            _require_openssl()
            if profile is not None:
                data = profile.read_bytes()
                info = parse_profile(data)
                ok, why = profile_is_valid(info, udid)
                if not ok:
                    return {
                        "ok": False,
                        "step": "error",
                        "message": f"bad profile: {why}",
                    }
                pending.parent.mkdir(exist_ok=True)
                pending.write_bytes(data)
                progress("captured", f"using profile '{info['name']}'")
            else:
                # No "click Start in Sideloadly" prompt here: the capture reads
                # the phone first, and a still-valid profile means the human is
                # never needed. capture_profile raises that prompt itself, when
                # it is true.
                info = capture_profile(
                    udid, timeout=timeout, dest=pending, progress=progress
                )
            # AFTER the profile, not before: Sideloadly 0.80+ keeps the
            # certificate only inside it, and on a fresh PC the key itself is
            # created by the very Sideloadly sign the capture can prompt for.
            progress("p12", "building signing identity from Sideloadly's key")
            try:
                build_p12(profile=pending)
            except Exception:
                # Nothing was signed, so nothing is pending. A leftover here
                # means "a sign started and never committed" to its readers.
                pending.unlink(missing_ok=True)
                raise
            p12_path, p12_password = P12_PATH, P12_PASSWORD

        bundleid = info.get("bundle_id")
        if bundleid == "*":  # wildcard profile: keep the app's own id
            bundleid = None
        progress(
            "signing",
            f"re-signing WDA as {bundleid or 'its own id'} (nested .xctest incl.)",
        )
        device.sign_app(
            WDA_IPA, p12_path, pending, p12password=p12_password, bundleid=bundleid
        )
        os.replace(pending, PROFILE_PATH)  # signed and installed: commit

        progress("up", "starting tunnel + WDA")
        from . import admin

        rc = admin.up()
        if rc != 0:
            return {
                "ok": False,
                "step": "up",
                "message": "signed and installed, but WDA did not answer. "
                "Check `phone-harness doctor`.",
            }
        exp = info.get("expires")
        when = f" (good until {exp:%Y-%m-%d})" if isinstance(exp, datetime) else ""
        return {
            "ok": True,
            "step": "done",
            "message": f"Input is live{when}. Taps work now.",
        }
    except (SigningError, device.DeviceError) as exc:
        return {"ok": False, "step": "error", "message": str(exc)}
    except subprocess.TimeoutExpired as exc:
        # openssl (30s) and `ios sign app` (300s) both run under a subprocess
        # timeout. Letting TimeoutExpired escape killed the viewer's fix-input
        # worker thread, which froze the wizard at "running" forever.
        return {"ok": False, "step": "error", "message": str(exc)}

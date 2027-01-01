"""Pull the iPhone camera roll to a Windows folder over USB.

Uses AFC (the file service every paired iPhone exposes) via pymobiledevice3 —
the dependency signing.py already requires. Nothing here touches WDA: no
session, no gestures, so a pull runs beside the agent and must never take the
viewer's _ACTION_LOCK. The phone must be paired (trusted) and, first time
after a reboot, unlocked once.

A full sync is incremental with no state file: DCIM's subfolders are mirrored
under the destination, and a file whose name already exists there is skipped.
Photos are immutable once shot, and mirroring the subfolders means iOS's
IMG_XXXX rollover can never collide two different photos onto one name.
Each file lands via a .part temp and a rename, so a pull killed mid-file never
leaves a truncated photo that "exists" and is skipped forever.

The viewer's picker sits on the same functions: list_photos() is the roll,
thumbnails() the previews iOS already keeps as JPEGs on the phone, and
pull_photos(files=...) copies only what was ticked. The destination is chosen
in a native Windows folder dialog (pick_folder) and remembered in
.state/photos_dest; no HTTP request ever carries a destination path.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable

from . import config

DEFAULT_DIR = Path.home() / "Pictures" / "iPhone"

Progress = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


# Where iOS keeps the JPEG previews its own Photos app draws. Every file in a
# real 2,086-file roll had one except the video halves of Live Photos, at
# ~60KB and ~13ms each over USB (probed 2027-01-01), so no HEIC or video
# decoder is needed to show the roll.
_THUMBS = "PhotoData/Thumbnails/V2/DCIM"
_VIDEO = {".mov", ".mp4", ".m4v"}
_LIVE_STILL = {".heic", ".jpg", ".jpeg"}

# Set by the viewer's Stop button; checked between files.
CANCEL = threading.Event()


def _dest_file() -> Path:
    return config.STATE_DIR / "photos_dest"


def _chosen_dir() -> str:
    try:
        return _dest_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def photos_dir() -> Path:
    """Destination folder: the one picked in the viewer, else PHOTOS_DIR from
    .env, else ~/Pictures/iPhone."""
    return Path(_chosen_dir() or config.get("PHOTOS_DIR") or DEFAULT_DIR)


def set_photos_dir(folder: Path | str) -> None:
    """Remember `folder`, after proving it can be written to.

    A bare drive becomes a folder on it, which the "Save to" line then names.
    Renames in the top level of a real USB drive took 0.3-1.7s each against
    ~0s one folder down, and one of them froze a 2,086-file copy on its first
    file with Stop unable to reach it (2027-01-01, docs/ERRORS.md).
    """
    where = Path(folder)
    if where == Path(where.anchor):
        where = where / "iPhone photos"
    where.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=where):
        pass
    config.STATE_DIR.mkdir(exist_ok=True)
    _dest_file().write_text(str(where), encoding="utf-8")


def _dest_problem(where: Path) -> str:
    """Why `where` cannot take files right now, or "".

    A PICKED folder existed when it was picked, so its absence means the drive
    is unplugged (or its letter now belongs to another drive) and creating it
    would put the photos somewhere nobody chose. Only the default is created.
    """
    gone = str(where) == _chosen_dir() and not where.is_dir()
    if gone or not Path(where.anchor).exists():
        return f"{where} is not there. Plug the drive in, or choose another folder."
    return ""


def _free(where: Path) -> int:
    while not where.exists() and where != where.parent:
        where = where.parent
    return shutil.disk_usage(where).free


def dest_info() -> dict:
    """{dest, free, problem} for the picker's "Save to" line."""
    where = photos_dir()
    problem = _dest_problem(where)
    return {
        "dest": str(where),
        "free": None if problem else _free(where),
        "problem": problem,
    }


# Runs in its own process: tkinter wants the main thread, and the viewer's
# handlers are not it. Topmost because Windows will not give the foreground to
# a process the human did not click, and a dialog behind the browser reads as a
# button that does nothing.
_PICKER = """
import ctypes, sys, tkinter
from tkinter import filedialog
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)
root.update()
picked = filedialog.askdirectory(
    parent=root, initialdir=sys.argv[1], title="Save iPhone photos to"
)
sys.stdout.buffer.write(str(picked or "").encode("utf-8"))
"""
# Under the ~300s after which Chrome abandons the request waiting on this.
_PICKER_TIMEOUT = 280


def pick_folder() -> Path | None:
    """Ask with the Windows folder dialog (every drive, New folder included).
    None when the human cancels or walks away."""
    start = photos_dir()
    while not start.exists() and start != start.parent:
        start = start.parent
    try:
        done = subprocess.run(
            [sys.executable, "-c", _PICKER, str(start)],
            capture_output=True,
            timeout=_PICKER_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return None
    if done.returncode:
        tail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = tail[-1] if tail else "no reason given"
        raise RuntimeError(f"The folder window could not open: {reason}")
    picked = done.stdout.decode("utf-8").strip()
    return Path(picked) if picked else None


async def _aw(value):
    # pymobiledevice3 10.x mixes sync and coroutine methods on AfcService
    # (listdir answered plain, pull is a coroutine — probed live 2026-09-01),
    # so every service call goes through this instead of guessing per method.
    return await value if inspect.isawaitable(value) else value


async def _connect():
    """AFC service for the pinned phone. Import here like signing.py does,
    so the module loads (and tests run) without pymobiledevice3."""
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.afc import AfcService

    lockdown = await _aw(create_using_usbmux(serial=config.SIDETAP_UDID))
    return AfcService(lockdown=lockdown)


async def _close(afc) -> None:
    try:
        await _aw(afc.close())
    except Exception:
        pass


def _why(exc: Exception) -> str:
    # Several pymobiledevice3 errors stringify to "", which would reach the
    # human as a failure with no reason at all.
    return str(exc) or type(exc).__name__


async def _roll(afc) -> list[str]:
    """Every camera-roll file as "100APPLE/IMG_0001.HEIC", in folder order."""
    out: list[str] = []
    for sub in sorted(await _aw(afc.listdir("DCIM"))):
        if sub.startswith("."):
            continue
        try:
            names = await _aw(afc.listdir(f"DCIM/{sub}"))
        except Exception:
            continue  # a stray file or unreadable entry at DCIM top level
        out += [f"{sub}/{n}" for n in sorted(names) if not n.startswith(".")]
    return out


async def _list() -> list[dict]:
    afc = await _connect()
    try:
        stats = {}
        for path in await _roll(afc):
            try:
                stats[path] = await _aw(afc.stat(f"DCIM/{path}"))
            except Exception:
                continue  # deleted on the phone while we were listing
    finally:
        await _close(afc)
    # A Live Photo is a still and a .MOV sharing one name. The phone shows it
    # as one picture, so it is one item here and both halves travel together.
    movs = {p[:-4]: p for p in stats if p.lower().endswith(".mov")}
    live = {}
    for path in stats:
        stem = path.rsplit(".", 1)[0]
        if Path(path).suffix.lower() in _LIVE_STILL and stem in movs:
            live[path] = movs[stem]
    halves = set(live.values())
    items = []
    for path, st in stats.items():
        if path in halves:
            continue
        files = [path, live[path]] if path in live else [path]
        items.append(
            {
                "files": files,
                "size": sum(stats[f]["st_size"] for f in files),
                "taken": st["st_mtime"].timestamp(),
                "video": Path(path).suffix.lower() in _VIDEO,
            }
        )
    return sorted(items, key=lambda i: i["taken"], reverse=True)


def list_photos() -> dict:
    """The camera roll, newest first: {ok, items, error}. Each item is one
    picture as the phone shows it; `files` is what copying it copies."""
    try:
        return {"ok": True, "items": asyncio.run(_list()), "error": ""}
    except Exception as exc:
        return {"ok": False, "items": [], "error": _why(exc)}


async def _thumbs(paths: list[str]) -> dict[str, str]:
    afc = await _connect()
    out = {}
    try:
        for path in paths:
            sub, _, name = path.partition("/")
            if not name or "/" in name or sub.startswith(".") or name.startswith("."):
                continue
            folder = f"{_THUMBS}/{path}"
            try:
                first = sorted(await _aw(afc.listdir(folder)))[0]
                jpg = await _aw(afc.get_file_contents(f"{folder}/{first}"))
            except Exception:
                continue  # no preview: the page shows the file name instead
            out[path] = base64.b64encode(jpg).decode()
    finally:
        await _close(afc)
    return out


def thumbnails(paths: list[str]) -> dict[str, str]:
    """{path: base64 JPEG} for the paths that have a preview. Batched because
    a connection costs ~80ms and a preview ~13ms."""
    return asyncio.run(_thumbs(paths))


def _gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def _flat_target(dest: Path, path: str, size: int, taken: set[str]) -> Path:
    """Where a PICKED file goes: straight into the folder the human chose.

    Mirroring DCIM here put a picked video in Downloads/103APPLE, which looked
    exactly like a copy that had not happened (reported 2027-01-01). iOS reuses
    IMG_XXXX across its folders, so a name held by a different file gets the
    phone's folder appended instead of being skipped or overwritten.
    """
    sub, name = path.split("/")
    stem, dot, ext = name.rpartition(".")
    n = 0
    while True:
        tag = "" if n == 0 else f" ({sub})" if n == 1 else f" ({sub} {n})"
        target = dest / (f"{stem}{tag}.{ext}" if dot else f"{name}{tag}")
        n += 1
        if target.name.lower() in taken:
            continue
        if not target.exists() or target.stat().st_size == size:
            taken.add(target.name.lower())
            return target


async def _pull(dest: Path, progress: Progress, files: list[str] | None) -> dict:
    problem = _dest_problem(dest)
    if problem:
        raise RuntimeError(problem)
    afc = await _connect()
    pulled = 0
    cancelled = False
    errors: list[str] = []
    try:
        wanted = await _roll(afc)
        if files is not None:
            # Matched against the phone's own listing, so a name that is not a
            # camera-roll file can never become a path on this PC.
            on_phone = set(wanted)
            errors += [f"{f}: not on the phone" for f in files if f not in on_phone]
            asked = set(files)
            wanted = [f for f in wanted if f in asked]
        todo: list[tuple[str, Path]] = []
        taken: set[str] = set()
        need = 0
        for path in wanted:
            target = dest / path
            if files is None and target.exists():
                continue
            try:
                size = (await _aw(afc.stat(f"DCIM/{path}")))["st_size"]
            except Exception:
                size = 0  # the pull below names the file if it is unreadable
            if files is not None:
                target = _flat_target(dest, path, size, taken)
                if target.exists():
                    continue
            need += size
            todo.append((path, target))
        free = _free(dest)
        if need > free:
            raise RuntimeError(
                f"Not enough room: these need {_gb(need)} and {dest.anchor or dest} "
                f"has {_gb(free)} free. Nothing was copied."
            )
        for i, (path, target) in enumerate(todo, 1):
            if CANCEL.is_set():
                cancelled = True
                break
            progress(f"{i} of {len(todo)}: {path}")
            part = target.with_name(target.name + ".part")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                await _aw(afc.pull(f"DCIM/{path}", str(part), progress_bar=False))
                part.replace(target)
                pulled += 1
            except Exception as exc:
                if not dest.exists():
                    raise RuntimeError(
                        f"{dest} went away after {pulled} files. Plug the drive "
                        "back in and copy again; finished files are skipped."
                    ) from exc
                part.unlink(missing_ok=True)
                errors.append(f"{path}: {_why(exc)}")
    finally:
        await _close(afc)
    return {
        "ok": True,
        "pulled": pulled,
        "skipped": len(wanted) - len(todo),
        "dest": str(dest),
        "errors": errors,
        "cancelled": cancelled,
    }


def pull_photos(
    dest: Path | str | None = None,
    progress: Progress = _noop,
    files: list[str] | None = None,
) -> dict:
    """Copy camera-roll files into `dest` (default photos_dir()): all of them,
    in the phone's own subfolders, or only `files` ("100APPLE/IMG_0001.HEIC",
    as list_photos names them), straight into `dest`.

    Returns {ok, pulled, skipped, dest, errors, cancelled}. ok is False only
    when the pull as a whole could not run (no pairing, cable out, drive
    missing or too full); a single unreadable file lands in errors and the
    rest still sync.
    """
    where = Path(dest) if dest else photos_dir()
    try:
        return asyncio.run(_pull(where, progress, files))
    except Exception as exc:  # transport/pairing failure, named not swallowed
        return {
            "ok": False,
            "pulled": 0,
            "skipped": 0,
            "dest": str(where),
            "errors": [_why(exc)],
            "cancelled": False,
        }

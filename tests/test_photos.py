"""photos.pull_photos against a fake AFC — no phone, no pymobiledevice3."""

import asyncio
import base64
import sys
from collections import namedtuple
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from phone_harness import photos  # noqa: E402


class FakeAfc:
    """Mimics pymobiledevice3's mixed API: listdir sync, pull a coroutine."""

    def __init__(self, tree, fail=()):
        self.tree = tree  # {"DCIM": {"100APPLE": {"IMG_1.JPG": b"..."}}}
        self.fail = set(fail)
        self.closed = False

    def _node(self, path):
        node = self.tree
        for part in path.split("/"):
            node = node[part]
        return node

    def listdir(self, path):
        return list(self._node(path))

    async def pull(self, src, dst, progress_bar=True):  # noqa: vulture  (duck-typed: photos passes it)
        if src in self.fail:
            raise OSError(f"unreadable: {src}")
        with open(dst, "wb") as f:
            f.write(self._node(src))

    async def stat(self, path):
        sub, name = path.split("/")[-2:]
        return {
            "st_size": len(self._node(path)),
            "st_mtime": datetime(2026, 1, int(sub[:3]) - 99, 0, 0, int(name[7])),
        }

    async def get_file_contents(self, path):
        return self._node(path)

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _own_state(tmp_path_factory, monkeypatch):
    """The real .state holds whatever folder the human last picked."""
    monkeypatch.setattr(photos.config, "STATE_DIR", tmp_path_factory.mktemp("state"))
    photos.CANCEL.clear()


def _wire(monkeypatch, afc):
    async def connect():
        return afc

    monkeypatch.setattr(photos, "_connect", connect)
    return afc


TREE = {
    "DCIM": {
        "100APPLE": {"IMG_0001.JPG": b"one", "IMG_0002.HEIC": b"two"},
        "101APPLE": {"IMG_0001.JPG": b"rollover-twin"},
        ".MISC": {"junk": b"x"},
    }
}


def test_pulls_new_files_mirroring_subfolders(tmp_path, monkeypatch):
    afc = _wire(monkeypatch, FakeAfc(TREE))
    result = photos.pull_photos(tmp_path)
    assert result["ok"] and result["pulled"] == 3 and result["skipped"] == 0
    # Rollover twins (same name, different folder) both survive.
    assert (tmp_path / "100APPLE" / "IMG_0001.JPG").read_bytes() == b"one"
    assert (tmp_path / "101APPLE" / "IMG_0001.JPG").read_bytes() == b"rollover-twin"
    # Hidden folders never sync, and the service is closed.
    assert not (tmp_path / ".MISC").exists()
    assert afc.closed


def test_second_run_skips_everything(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE))
    photos.pull_photos(tmp_path)
    _wire(monkeypatch, FakeAfc(TREE))
    again = photos.pull_photos(tmp_path)
    assert again["pulled"] == 0 and again["skipped"] == 3


def test_one_bad_file_does_not_stop_the_rest(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE, fail={"DCIM/100APPLE/IMG_0001.JPG"}))
    result = photos.pull_photos(tmp_path)
    assert result["ok"] and result["pulled"] == 2
    assert result["errors"] and "IMG_0001" in result["errors"][0]
    # The failed file left no .part behind and stays pullable next run.
    assert not list((tmp_path / "100APPLE").glob("*.part"))
    _wire(monkeypatch, FakeAfc(TREE))
    assert photos.pull_photos(tmp_path)["pulled"] == 1


def test_connection_failure_is_ok_false(tmp_path, monkeypatch):
    async def connect():
        raise OSError("no usbmux")

    monkeypatch.setattr(photos, "_connect", connect)
    result = photos.pull_photos(tmp_path)
    assert result["ok"] is False and "no usbmux" in result["errors"][0]


def test_partial_file_is_not_mistaken_for_synced(tmp_path, monkeypatch):
    # A truncated .part from a killed pull must not shadow the real file.
    (tmp_path / "100APPLE").mkdir(parents=True)
    (tmp_path / "100APPLE" / "IMG_0001.JPG.part").write_bytes(b"trunc")
    _wire(monkeypatch, FakeAfc(TREE))
    result = photos.pull_photos(tmp_path)
    assert result["pulled"] == 3
    assert (tmp_path / "100APPLE" / "IMG_0001.JPG").read_bytes() == b"one"


def test_photos_dir_env_override(monkeypatch):
    monkeypatch.setattr(photos.config, "get", lambda *a, **k: r"C:\pix")
    assert str(photos.photos_dir()) == r"C:\pix"
    monkeypatch.setattr(photos.config, "get", lambda *a, **k: None)
    assert photos.photos_dir() == photos.DEFAULT_DIR


def test_aw_handles_both_shapes():
    async def coro():
        return 1

    assert asyncio.run(photos._aw(coro())) == 1
    assert asyncio.run(photos._aw(2)) == 2


# ---- the picker: listing, previews, chosen files, chosen folder --------------


LIVE = {
    "DCIM": {
        "100APPLE": {
            "IMG_0001.HEIC": b"still",
            "IMG_0001.MOV": b"motion!",
            "IMG_0002.MOV": b"clip",
        },
        "101APPLE": {"IMG_0001.JPG": b"newest"},
    },
    "PhotoData": {
        "Thumbnails": {
            "V2": {"DCIM": {"100APPLE": {"IMG_0001.HEIC": {"5005.JPG": b"jpeg"}}}}
        }
    },
}


def test_list_is_newest_first_and_a_live_photo_is_one_item(monkeypatch):
    afc = _wire(monkeypatch, FakeAfc(LIVE))
    got = photos.list_photos()
    assert got["ok"] and afc.closed
    assert [i["files"] for i in got["items"]] == [
        ["101APPLE/IMG_0001.JPG"],
        ["100APPLE/IMG_0002.MOV"],
        ["100APPLE/IMG_0001.HEIC", "100APPLE/IMG_0001.MOV"],
    ]
    assert [i["video"] for i in got["items"]] == [False, True, False]
    assert got["items"][2]["size"] == len(b"still") + len(b"motion!")


def test_list_failure_always_carries_a_reason(monkeypatch):
    async def connect():
        raise ConnectionError()  # str() is ""

    monkeypatch.setattr(photos, "_connect", connect)
    got = photos.list_photos()
    assert got["ok"] is False and got["error"] == "ConnectionError"


def test_thumbnails_skip_what_has_none_and_what_is_not_a_roll_path(monkeypatch):
    _wire(monkeypatch, FakeAfc(LIVE))
    got = photos.thumbnails(
        ["100APPLE/IMG_0001.HEIC", "100APPLE/IMG_0002.MOV", "../x", "a/../b", "nope"]
    )
    assert got == {"100APPLE/IMG_0001.HEIC": base64.b64encode(b"jpeg").decode()}


def test_only_the_picked_files_are_copied(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE))
    seen = []
    result = photos.pull_photos(
        tmp_path, progress=seen.append, files=["101APPLE/IMG_0001.JPG"]
    )
    assert result["ok"] and result["pulled"] == 1 and not result["errors"]
    # Straight into the chosen folder: inside tmp_path/101APPLE it reads as a
    # copy that never happened.
    assert [p.name for p in tmp_path.iterdir()] == ["IMG_0001.JPG"]
    assert seen == ["1 of 1: 101APPLE/IMG_0001.JPG"]


def test_a_picked_name_the_phone_does_not_list_never_becomes_a_path(
    tmp_path, monkeypatch
):
    _wire(monkeypatch, FakeAfc(TREE))
    dest = tmp_path / "dest"
    result = photos.pull_photos(dest, files=["../evil.txt", "100APPLE/GONE.JPG"])
    assert result["pulled"] == 0 and len(result["errors"]) == 2
    assert not list(tmp_path.rglob("*.*"))


def test_refuses_up_front_when_the_drive_is_too_full(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE))
    usage = namedtuple("usage", "free")
    monkeypatch.setattr(photos.shutil, "disk_usage", lambda _p: usage(5))
    result = photos.pull_photos(tmp_path)
    assert result["ok"] is False and "Not enough room" in result["errors"][0]
    assert not list(tmp_path.rglob("*.*"))


def test_cancel_stops_between_files(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE))
    result = photos.pull_photos(tmp_path, progress=lambda _m: photos.CANCEL.set())
    assert result["cancelled"] is True and result["pulled"] == 1


def test_an_unplugged_drive_is_named_and_never_recreated(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE))
    drive = tmp_path / "usb" / "iPhone"
    photos.set_photos_dir(drive)
    assert photos.photos_dir() == drive and photos.dest_info()["free"] > 0
    drive.rmdir()
    assert "Plug the drive in" in photos.dest_info()["problem"]
    result = photos.pull_photos()
    assert result["ok"] is False and "Plug the drive in" in result["errors"][0]
    assert not drive.exists()


def test_a_drive_lost_mid_copy_stops_with_one_reason(tmp_path, monkeypatch):
    dest = tmp_path / "usb"

    class Unplugged(FakeAfc):
        async def pull(self, src, dst, progress_bar=True):  # noqa: vulture
            Path(dst).parent.rmdir()
            dest.rmdir()
            raise OSError("device gone")

    _wire(monkeypatch, Unplugged(TREE))
    dest.mkdir()
    result = photos.pull_photos(dest)
    assert result["ok"] is False and len(result["errors"]) == 1
    assert "went away" in result["errors"][0]


def test_the_picked_folder_beats_env(tmp_path, monkeypatch):
    monkeypatch.setattr(photos.config, "get", lambda *a, **k: r"C:\pix")
    photos.set_photos_dir(tmp_path)
    assert photos.photos_dir() == tmp_path


def test_pick_folder_reads_the_dialog_process(monkeypatch):
    monkeypatch.setattr(
        photos,
        "_PICKER",
        "import sys; sys.stdout.buffer.write('D:/Фото é'.encode('utf-8'))",
    )
    assert photos.pick_folder() == Path("D:/Фото é")
    monkeypatch.setattr(photos, "_PICKER", "")
    assert photos.pick_folder() is None  # cancelled
    monkeypatch.setattr(photos, "_PICKER", "raise RuntimeError('no display')")
    with pytest.raises(RuntimeError, match="no display"):
        photos.pick_folder()


def test_picked_files_sharing_a_name_both_land_and_a_repeat_skips(
    tmp_path, monkeypatch
):
    _wire(monkeypatch, FakeAfc(TREE))
    twins = ["100APPLE/IMG_0001.JPG", "101APPLE/IMG_0001.JPG"]
    assert photos.pull_photos(tmp_path, files=twins)["pulled"] == 2
    assert (tmp_path / "IMG_0001.JPG").read_bytes() == b"one"
    assert (tmp_path / "IMG_0001 (101APPLE).JPG").read_bytes() == b"rollover-twin"
    again = photos.pull_photos(tmp_path, files=twins)
    assert again["pulled"] == 0 and again["skipped"] == 2


def test_a_picked_file_never_overwrites_someone_elses(tmp_path, monkeypatch):
    _wire(monkeypatch, FakeAfc(TREE))
    (tmp_path / "IMG_0001.JPG").write_bytes(b"from another camera")
    result = photos.pull_photos(tmp_path, files=["100APPLE/IMG_0001.JPG"])
    assert result["pulled"] == 1
    assert (tmp_path / "IMG_0001.JPG").read_bytes() == b"from another camera"
    assert (tmp_path / "IMG_0001 (100APPLE).JPG").read_bytes() == b"one"


def test_picking_a_bare_drive_saves_into_a_named_folder_on_it(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(Path, "mkdir", lambda self, **k: made.append(self))
    monkeypatch.setattr(photos.tempfile, "TemporaryFile", lambda **k: open(__file__))
    photos.set_photos_dir(tmp_path.anchor)
    want = Path(tmp_path.anchor) / "iPhone photos"
    assert made[0] == want and photos.photos_dir() == want

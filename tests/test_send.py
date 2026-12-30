import io
import json
import pathlib
import shutil
import subprocess
import sys
from typing import Any

import pytest
from aiobale.enums import ChatType
from conftest import FakeClient, Run
from PIL import Image

from bale_user_cli import main

pytestmark = pytest.mark.usefixtures("logged_in")


def sent(client: FakeClient) -> dict[str, Any]:
    _name, (cid, ctype, options) = client.calls[-1]
    assert (cid, ctype) == (7, ChatType.GROUP)
    return options


def test_text(client: FakeClient, run: Run) -> None:
    assert run("send", "text", "--to", "b:7", "hello").output == (
        "sent message_id=55 chat=7\n"
    )
    assert client.calls == [("send_message", ("hello", 7, ChatType.BOT))]
    data = json.loads(run("send", "text", "--to", "me", "--json", "x").output)
    assert data == {"ok": True, "message_id": 55, "chat_id": 7}


def test_photo_and_file(client: FakeClient, run: Run, tmp_path: pathlib.Path) -> None:
    path = tmp_path / "p.png"
    Image.new("RGB", (80, 40), "red").save(path)
    args = ("--to", "g:7", "--caption", "c", str(path))
    assert run("send", "photo", *args).output == "sent message_id=56 chat=7\n"
    assert client.calls[-1][0] == "send_photo"
    options = sent(client)
    assert options.pop("cover_thumb") is not None
    assert options == {"caption": "c", "cover_width": 80, "cover_height": 40}

    assert run("send", "file", *args).exit_code == 0
    assert client.calls[-1][0] == "send_document"
    assert sent(client) == {"caption": "c"}


def test_gif_duration_adds_up_frames(
    client: FakeClient, run: Run, tmp_path: pathlib.Path
) -> None:
    path = tmp_path / "a.gif"
    frames = [Image.new("RGB", (30, 20), c) for c in ("red", "green", "blue")]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=[50, 0, 70])
    assert run("send", "gif", "--to", "g:7", str(path)).exit_code == 0
    assert client.calls[-1][0] == "send_gif"
    # A frame without a duration counts as 100 ms.
    assert sent(client)["duration"] == 220


def test_unreadable_image_uses_defaults(
    client: FakeClient, run: Run, tmp_path: pathlib.Path
) -> None:
    path = tmp_path / "bad.jpg"
    path.write_text("not an image")
    result = run("send", "photo", "--to", "g:7", str(path))
    assert result.output == "sent message_id=56 chat=7\n"
    assert sent(client) == {
        "caption": None,
        "cover_width": 1000,
        "cover_height": 1000,
        "cover_thumb": None,
    }


def test_thumbnail_shrinks_to_fit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "noise.png"
    Image.new("RGB", (60, 60), "red").save(path)
    save = Image.Image.save

    def heavy_at_full_size(
        img: Image.Image, fp: io.BytesIO, format: str, quality: int
    ) -> None:
        save(img, fp, format=format, quality=quality)
        if img.width == 60:
            fp.write(b"x" * 2048)

    monkeypatch.setattr(Image.Image, "save", heavy_at_full_size)
    thumb, *_ = main._thumb_and_size(path)
    assert thumb is not None
    assert len(thumb) <= 2048
    with Image.open(io.BytesIO(thumb)) as img:
        assert img.width == 40

    def oversized(_img: Image.Image, fp: io.BytesIO, **_kw: object) -> None:
        fp.write(b"x" * 2049)

    monkeypatch.setattr(Image.Image, "save", oversized)
    assert main._thumb_and_size(path) == (None, 60, 60, None)


def test_missing_pillow_uses_defaults(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert main._thumb_and_size(tmp_path) == (None, 1000, 1000, None)


class Tools:
    """Fake ffprobe and ffmpeg."""

    def __init__(self, probe: object, frame: bool = True) -> None:
        self.probe = probe
        self.frame = frame

    def run(self, cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ffprobe":
            if isinstance(self.probe, Exception):
                raise self.probe
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.probe))
        assert cmd[0] == "ffmpeg"
        if self.frame:
            Image.new("RGB", (16, 9)).save(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0 if self.frame else 1, "")


SIZE = {"width": 1920, "height": 1080}


@pytest.mark.parametrize(
    ("tools", "want", "has_thumb"),
    [
        (
            Tools({"streams": [SIZE], "format": {"duration": "2.5"}}),
            (1920, 1080, 2500),
            1,
        ),
        (
            Tools({"streams": [{**SIZE, "side_data_list": [{}, {"rotation": -90}]}]}),
            (1080, 1920, None),
            1,
        ),
        (Tools({}, frame=False), (1000, 1000, None), 0),
        (Tools(subprocess.CalledProcessError(1, "ffprobe")), (1000, 1000, None), 1),
        (None, (1000, 1000, None), 0),
    ],
)
def test_video(
    client: FakeClient,
    run: Run,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    tools: Tools | None,
    want: tuple[int, int, int | None],
    has_thumb: int,
) -> None:
    def which(name: str) -> str | None:
        return f"/bin/{name}" if tools else None

    monkeypatch.setattr(shutil, "which", which)
    if tools:
        monkeypatch.setattr(subprocess, "run", tools.run)
    path = tmp_path / "v.mp4"
    path.write_bytes(b"video")
    assert run("send", "video", "--to", "g:7", str(path)).exit_code == 0
    assert client.calls[-1][0] == "send_video"
    options = sent(client)
    assert (
        options["cover_width"],
        options["cover_height"],
        options["duration"],
    ) == want
    assert (options["cover_thumb"] is not None) == bool(has_thumb)


@pytest.mark.parametrize("kind", ["photo", "gif", "file", "video"])
def test_missing_file_is_rejected(client: FakeClient, run: Run, kind: str) -> None:
    assert run("send", kind, "--to", "me", "nope").exit_code == 2
    assert client.calls == []

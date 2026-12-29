import json
import pathlib
from typing import Any

import pytest
from aiobale.enums import ChatType
from conftest import DATE, FakeClient, Run, document, message, text, validation_error

from bale_user_cli import main

pytestmark = pytest.mark.usefixtures("logged_in")


def test_list_sorts_by_date(client: FakeClient, run: Run) -> None:
    client.history = [
        message(2, document(**{"8": {"1": "cap"}}), date=DATE + 60_000),
        message(1, text("hi"), date=DATE),
        message(3, {}, date=0),
    ]
    result = run("messages", "list", "--chat", "g:7", "--limit", "3")
    assert result.output.splitlines() == [
        "\t5\t#3\t[empty]",
        "2023-11-14 22:13\t5\t#1\thi",
        "2023-11-14 22:14\t5\t#2\t[a.jpg] cap",
    ]
    assert client.calls == [("load_history", (7, ChatType.GROUP, 3))]
    rows = json.loads(run("messages", "list", "--chat", "g:7", "--json").output)
    assert [r["file"] for r in rows] == [None, None, "a.jpg"]


@pytest.mark.parametrize(
    ("content", "want"),
    [
        (text(""), "[empty, text]"),
        ({"13": {"1": text("bot")}}, "bot"),
        ({"13": {"1": document()}}, "[a.jpg]"),
        (document({"1": "report.pdf"}), "[report.pdf]"),
        (document({"1": 5}), "[file]"),
        (document(None), "[file]"),
    ],
)
def test_content_summary(
    client: FakeClient, run: Run, content: dict[str, Any], want: str
) -> None:
    client.history = [message(1, content)]
    output = run("messages", "list", "--chat", "me").output
    assert output.rstrip("\n").split("\t")[-1] == want


def keyboard(rows: object) -> dict[str, Any]:
    return {"13": {"1": text("pick"), "5": {"1": rows}, "6": "junk"}}


@pytest.mark.parametrize(
    ("body", "want"),
    [
        (text("hi"), "hi"),
        ({"15": {}}, ""),
        (keyboard([{"1": [{"1": "A"}, {"1": ""}, "junk"]}, "junk"]), "A"),
        (keyboard({"1": {"1": "B"}}), "B"),
        ({"13": {"1": {"9": 1}}}, ""),
        ({"13": {"1": "junk"}}, ""),
        (document({"1": "n.pdf"}, **{"8": {"1": "cap"}}), "[n.pdf] cap"),
        (document(None, **{"8": "junk"}), "[file]"),
        ({"4": "junk"}, "[non-text]"),
        ({}, "[non-text]"),
    ],
)
def test_raw_history_fallback(
    client: FakeClient, run: Run, body: dict[str, Any], want: str
) -> None:
    if want in ("A", "B"):
        want = f"pick [buttons: {want}]"
    client.history = validation_error()
    client.raw["LoadHistory"] = {"1": {"1": 5, "2": 9, "3": DATE, "4": body}}
    rows = json.loads(run("messages", "list", "--chat", "b:7", "--json").output)
    assert rows == [{"id": 9, "date": "2023-11-14 22:13", "sender_id": 5, "text": want}]


def test_raw_history_skips_malformed_rows(client: FakeClient, run: Run) -> None:
    client.history = validation_error()
    client.raw["LoadHistory"] = {"1": ["junk", {"2": 1, "3": DATE}]}
    result = run("messages", "list", "--chat", "b:7")
    assert result.output == "2023-11-14 22:13\tNone\t#1\t[non-text]\n"
    client.raw["LoadHistory"] = {}
    assert run("messages", "list", "--chat", "b:7").output == ""


def test_download_destinations(
    client: FakeClient, run: Run, tmp_path: pathlib.Path
) -> None:
    client.history = [message(1, document("../../evil.jpg"))]
    args = ("messages", "download", "--chat", "g:7", "--message", "1")
    assert run(*args).output == f"saved {tmp_path / 'evil.jpg'} (4 bytes)\n"
    assert client.calls[0] == ("load_history", (7, ChatType.GROUP, 200))
    assert client.calls[1] == ("download_file", (11, 22))

    folder = tmp_path / "folder"
    folder.mkdir()
    data = json.loads(run(*args, "--out", str(folder), "--json").output)
    assert data == {
        "ok": True,
        "path": str(folder / "evil.jpg"),
        "bytes": 4,
        "mime_type": "image/jpeg",
        "message_id": 1,
    }
    nested = tmp_path / "new" / "x.bin"
    assert run(*args, "--out", str(nested)).exit_code == 0
    assert nested.read_bytes() == b"data"


def test_download_overwrites_only_with_force(
    client: FakeClient, run: Run, tmp_path: pathlib.Path
) -> None:
    existing = tmp_path / "bale-11"  # unnamed files fall back to the file id
    existing.write_text("mine")
    client.history = [message(1, document(None))]
    args = ("messages", "download", "--chat", "me", "--message", "1")
    result = run(*args)
    assert result.exit_code == 1
    assert "Pass --force to overwrite" in result.output
    assert existing.read_text() == "mine"
    assert run(*args, "--force").exit_code == 0
    assert existing.read_text() == "data"


def test_download_name_without_a_file_part(client: FakeClient) -> None:
    doc = message(1, document("/")).document
    assert doc is not None
    assert main._download_path(None, doc, 1).name == "bale-1"


def test_download_errors(client: FakeClient, run: Run) -> None:
    client.history = [message(1, text("hi"))]
    args = ("messages", "download", "--chat", "me", "--message")
    assert "Message 1 has no file (hi)" in run(*args, "1").output
    missing = run(*args, "2", "--search", "5")
    assert missing.exit_code == 1
    assert "Message 2 is not in the last 5 messages" in missing.output
    client.history = validation_error()
    assert "history fails aiobale's models" in run(*args, "1").output
    assert client.session.closed == 3

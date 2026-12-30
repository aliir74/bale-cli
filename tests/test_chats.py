import json
import logging
from typing import Any

import pytest
from aiobale.enums import ChatType
from conftest import DATE, FakeClient, Run, text

from bale_user_cli import main

pytestmark = pytest.mark.usefixtures("logged_in")


def dialog(kind: int, cid: int, **extra: object) -> dict[str, Any]:
    return {"1": {"1": kind, "2": cid}, "3": DATE, **extra}


@pytest.fixture
def dialogs(client: FakeClient) -> None:
    full = {"2": 3, "4": 5, "5": 6, "6": DATE + 60_000, "9": 0, "13": 0}
    client.raw["LoadDialogs"] = {
        "3": [
            dialog(1, 100),
            dialog(1, 200, **full, **{"7": text("hello\n  there")}),
            dialog(1, 201),
            dialog(2, 300),
        ]
    }
    users = [{"1": 200, "3": "Sara", "4": {"1": "Sara J"}}, {"1": 201, "3": "Bob"}]
    client.raw["LoadUsers"] = {"1": users}


@pytest.mark.usefixtures("dialogs")
def test_list_and_cache(client: FakeClient, run: Run) -> None:
    assert run("chats", "list").output.splitlines() == [
        "u:100\tSaved Messages (me)\tunread=0\t2023-11-14 22:13\t",
        "u:200\tSara J\tunread=3\t2023-11-14 22:14\thello there",
        "u:201\tBob\tunread=0\t2023-11-14 22:13\t",
        "g:300\tFamily (4 members)\tunread=0\t2023-11-14 22:13\t",
    ]
    cache = json.loads(main.CACHE.read_text())
    assert cache["200"] == {"type": 1, "title": "Sara J"}
    assert client.calls[0][1].limit == 40
    assert client.session.closed == 1
    with pytest.raises(AssertionError):  # strict decoding is restored
        client.session.decode_result({}, None)


@pytest.mark.usefixtures("dialogs")
def test_groups_and_search(run: Run) -> None:
    groups = json.loads(run("chats", "list", "--groups", "--json").output)
    assert [(g["id"], g["type_name"], g["members"]) for g in groups] == [
        (300, "group", 4)
    ]
    assert run("chats", "search", "SARA").output.startswith("u:200\t")
    assert run("chats", "search", "nobody").output == ""


@pytest.mark.usefixtures("dialogs")
def test_titles_are_best_effort(client: FakeClient, run: Run) -> None:
    client.me = None
    client.raw["LoadUsers"] = RuntimeError("users down")
    client.group = RuntimeError("denied")
    result = run("chats", "list")
    assert result.exit_code == 0
    assert "warn: load_users failed: users down" in result.stderr
    assert "Traceback" not in result.output
    titles = [line.split("\t")[1] for line in result.stdout.splitlines()]
    assert titles == ["100", "200", "201", "<group 300: denied>"]


def test_broken_dialog_is_skipped(client: FakeClient, run: Run) -> None:
    client.raw["LoadDialogs"] = {"3": [{"3": DATE}, dialog(2, 300)]}
    result = run("chats", "list")
    assert "warn: skipped dialog: '1'" in result.stderr
    assert result.stdout.startswith("g:300\t")


def test_single_dialog_is_not_a_list(client: FakeClient, run: Run) -> None:
    client.raw["LoadDialogs"] = {"3": dialog(0, 9)}
    assert run("chats", "list").output.startswith("?:9\t9\tunread=0")


def test_swallowed_errors_are_logged(
    client: FakeClient, run: Run, caplog: pytest.LogCaptureFixture
) -> None:
    client.raw["LoadDialogs"] = {"3": dialog(2, 300)}
    with caplog.at_level(logging.DEBUG, logger="bale_user_cli"):
        run("chats", "list")
    assert "dialog content does not match aiobale's model" in caplog.text


def test_user_names_page_and_skip_malformed(client: FakeClient, run: Run) -> None:
    client.raw["LoadDialogs"] = {"3": [dialog(1, 1000 + i) for i in range(60)]}
    client.raw["LoadUsers"] = {"1": {"1": 1007, "3": "Solo"}}
    rows = json.loads(run("chats", "list", "--json").output)
    assert [r["title"] for r in rows if r["title"] != str(r["id"])] == ["Solo"]
    pages = [call.peers for name, call in client.calls if name == "LoadUsers"]
    assert [len(page) for page in pages] == [50, 10]
    client.raw["LoadUsers"] = {"1": ["junk", {"3": "no id"}]}
    rows = json.loads(run("chats", "list", "--json").output)
    assert all(r["title"] == str(r["id"]) for r in rows)


@pytest.mark.parametrize(
    ("target", "want"),
    [
        (" me ", (100, ChatType.PRIVATE)),
        ("g:-5", (-5, ChatType.GROUP)),
        ("user:6", (6, ChatType.PRIVATE)),
        ("c:7", (7, ChatType.CHANNEL)),
        ("bot:8", (8, ChatType.BOT)),
        ("300", (300, ChatType.SUPER_GROUP)),
    ],
)
def test_read_resolves_target(
    client: FakeClient, run: Run, target: str, want: tuple[int, ChatType]
) -> None:
    main.CACHE.write_text('{"300": {"type": 5}}')
    assert (
        run("chats", "read", "--chat", target).output == f"Marked {target} as read.\n"
    )
    assert client.calls == [("seen_chat", want)]


@pytest.mark.parametrize("cache", [None, "not json"])
@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("x:1", "Unknown target kind 'x'"),
        ("42", "Id 42 not in dialog cache"),
        ("family", "Bad target 'family'"),
    ],
)
def test_bad_targets(
    client: FakeClient, run: Run, target: str, error: str, cache: str | None
) -> None:
    if cache:
        main.CACHE.write_text(cache)
    result = run("chats", "read", "--chat", target)
    assert result.exit_code == 1
    assert error in result.output
    assert client.calls == []
    assert client.session.closed == 1


def test_me_needs_a_user(client: FakeClient, run: Run) -> None:
    client.me = None
    result = run("chats", "read", "--chat", "me")
    assert result.exit_code == 1
    assert "No user in session" in result.output

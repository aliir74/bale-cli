"""Offline fixtures: a temporary BALE_HOME, a fake client and a blocked network."""

import pathlib
import socket
import time
from collections.abc import Callable, Iterator
from typing import Any

import aiobale
import pytest
from aiobale.client.session.aiohttp import AiohttpSession
from aiobale.enums import AuthErrors, ChatType
from aiobale.types import FileInput, FullUser, Message
from click.testing import CliRunner, Result
from pydantic import ValidationError

from bale_user_cli import main

ME = 100
DATE = 1_700_000_000_000  # 2023-11-14 22:13 UTC


def message(
    message_id: int, content: dict[str, Any], date: int = DATE, **extra: object
) -> Message:
    raw = {"1": {"1": 1, "2": 7}, "2": 5, "3": date, "4": message_id, "5": content}
    return Message.model_validate({**raw, **extra})


def text(value: str) -> dict[str, Any]:
    return {"15": {"1": value}}


def document(name: object = "a.jpg", **extra: object) -> dict[str, Any]:
    return {"4": {"1": 11, "2": 22, "3": 3, "4": name, "5": "image/jpeg", **extra}}


def validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as err:
        Message.model_validate({})
    return err.value


class Me:
    id = ME


class Auth:
    transaction_hash = "hash"


class Group:
    title = "Family"
    members_count = 4


class FakeSession:
    def __init__(self) -> None:
        self.closed = 0

    def decode_result(self, result: object, method: object) -> object:
        raise AssertionError("raw calls must bypass aiobale's strict decoding")

    async def close(self) -> None:
        self.closed += 1


class FakeClient:
    """Records calls and returns canned data in place of aiobale.Client."""

    def __init__(self) -> None:
        self.session = FakeSession()
        self.session_file: str | None = None
        self.me: Me | None = Me()
        self.id = ME
        self.calls: list[tuple[str, Any]] = []
        self.raw: dict[str, Any] = {}
        self.history: list[Message] | Exception = []
        self.group: Group | Exception = Group()
        self.auth: Auth | AuthErrors = Auth()
        self.code: Auth | AuthErrors = Auth()
        self.password: Auth | AuthErrors = Auth()

    async def __call__(self, method: object) -> object:
        name = type(method).__name__
        self.calls.append((name, method))
        reply = self.raw[name]
        if isinstance(reply, Exception):
            raise reply
        return self.session.decode_result(reply, method)

    async def start_phone_auth(self, number: int) -> Auth | AuthErrors:
        self.calls.append(("start_phone_auth", number))
        return self.auth

    async def validate_code(self, code: str, tx: str) -> Auth | AuthErrors:
        self.calls.append(("validate_code", (code, tx)))
        main.SESSION.write_text("session")
        return self.code

    async def validate_password(self, password: str, tx: str) -> Auth | AuthErrors:
        self.calls.append(("validate_password", (password, tx)))
        return self.password

    async def get_me(self) -> FullUser:
        return FullUser.model_validate(
            {"1": ME, "9": {"1": 1}, "15": 1, "16": 1, "3": "bio"}
        )

    async def sign_out(self, delete_session: bool) -> None:
        self.calls.append(("sign_out", delete_session))

    async def seen_chat(self, cid: int, ctype: ChatType) -> None:
        self.calls.append(("seen_chat", (cid, ctype)))

    async def get_full_group(self, cid: int) -> Group:
        self.calls.append(("get_full_group", cid))
        if isinstance(self.group, Exception):
            raise self.group
        return self.group

    async def load_history(
        self, cid: int, ctype: ChatType, limit: int
    ) -> list[Message]:
        self.calls.append(("load_history", (cid, ctype, limit)))
        if isinstance(self.history, Exception):
            raise self.history
        return self.history

    async def download_file(
        self, file_id: int, access_hash: int, destination: pathlib.Path
    ) -> None:
        self.calls.append(("download_file", (file_id, access_hash)))
        destination.write_bytes(b"data")

    async def send_message(self, body: str, cid: int, ctype: ChatType) -> Message:
        self.calls.append(("send_message", (body, cid, ctype)))
        return message(55, text(body))

    async def _media(
        self, name: str, file: FileInput, cid: int, ctype: ChatType, kw: dict[str, Any]
    ) -> Message:
        assert isinstance(file, FileInput)
        self.calls.append((name, (cid, ctype, kw)))
        return message(56, document())

    async def send_document(
        self, file: FileInput, cid: int, ctype: ChatType, **kw: object
    ) -> Message:
        return await self._media("send_document", file, cid, ctype, kw)

    async def send_photo(
        self, file: FileInput, cid: int, ctype: ChatType, **kw: object
    ) -> Message:
        return await self._media("send_photo", file, cid, ctype, kw)

    async def send_gif(
        self, file: FileInput, cid: int, ctype: ChatType, **kw: object
    ) -> Message:
        return await self._media("send_gif", file, cid, ctype, kw)

    async def send_video(
        self, file: FileInput, cid: int, ctype: ChatType, **kw: object
    ) -> Message:
        return await self._media("send_video", file, cid, ctype, kw)

    _resolve_peer = aiobale.Client._resolve_peer
    _resolve_peer_type = aiobale.Client._resolve_peer_type


@pytest.fixture(autouse=True)
def home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder = tmp_path / "bale"
    monkeypatch.setattr(main, "HOME", folder)
    monkeypatch.setattr(main, "SESSION", folder / "session.bale")
    monkeypatch.setattr(main, "PENDING", folder / "pending.json")
    monkeypatch.setattr(main, "CACHE", folder / "dialogs.json")
    monkeypatch.delenv("BALE_2FA_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)

    def refuse(_self: socket.socket, address: object) -> None:
        raise AssertionError(f"network access to {address}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    # Restores aiobale's method after the CLI replaces it.
    monkeypatch.setattr(
        AiohttpSession,
        "_create_client_session",
        AiohttpSession._create_client_session,
    )
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(autouse=True)
def client(home: None, monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    fake = FakeClient()

    def create(session_file: str) -> FakeClient:
        fake.session_file = session_file
        return fake

    monkeypatch.setattr(aiobale, "Client", create)
    return fake


@pytest.fixture
def logged_in() -> None:
    main.HOME.mkdir()
    main.SESSION.write_text("session")


Run = Callable[..., Result]


@pytest.fixture
def run() -> Run:
    """Invoke the CLI. Unexpected exceptions propagate instead of becoming exit 1."""

    def invoke(*args: str) -> Result:
        return CliRunner().invoke(main.cli, args, catch_exceptions=False)

    return invoke

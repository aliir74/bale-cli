import asyncio
import json
import pathlib
import runpy
import stat
import sys

import aiohttp
import pytest
from aiobale.client.session.aiohttp import AiohttpSession
from aiobale.enums import AuthErrors
from conftest import FakeClient, Run

from bale_user_cli import main


def mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_send_code_stores_private_pending_login(client: FakeClient, run: Run) -> None:
    result = run("auth", "send-code", "--phone", "09120000000")
    assert result.exit_code == 0
    assert "Code sent to 989120000000" in result.output
    assert client.calls == [("start_phone_auth", 989120000000)]
    pending = json.loads(main.PENDING.read_text())
    assert (pending["phone"], pending["hash"]) == (989120000000, "hash")
    assert mode(main.PENDING) == 0o600
    assert mode(main.HOME) == 0o700
    assert client.session_file == str(main.SESSION)
    assert client.session.closed == 1


def test_send_code_refused(client: FakeClient, run: Run) -> None:
    client.auth = AuthErrors.NUMBER_BANNED
    result = run("auth", "send-code", "--phone", "09120000000")
    assert result.exit_code == 1
    assert "Bale refused: NUMBER_BANNED" in result.output
    assert not main.PENDING.exists()


def test_verify_without_pending_login(run: Run) -> None:
    result = run("auth", "verify", "--code", "1")
    assert result.exit_code == 1
    assert "No pending login" in result.output


@pytest.fixture
def pending() -> None:
    main.HOME.mkdir()
    main.PENDING.write_text('{"hash": "tx"}')


@pytest.mark.usefixtures("pending")
def test_verify_logs_in(client: FakeClient, run: Run) -> None:
    result = run("auth", "verify", "--code", " 123 ")
    assert result.output == f"Logged in. Session: {main.SESSION}\n"
    assert client.calls == [("validate_code", ("123", "tx"))]
    assert mode(main.SESSION) == 0o600
    assert not main.PENDING.exists()


@pytest.mark.usefixtures("pending")
def test_verify_two_step_password(
    client: FakeClient, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.code = AuthErrors.PASSWORD_NEEDED
    result = run("auth", "verify", "--code", "123")
    assert result.exit_code == 1
    assert "Set BALE_2FA_PASSWORD" in result.output
    assert main.PENDING.exists()

    monkeypatch.setenv("BALE_2FA_PASSWORD", "pw")
    assert run("auth", "verify", "--code", "123").exit_code == 0
    assert client.calls[-1] == ("validate_password", ("pw", "tx"))
    assert client.session.closed == 2


@pytest.mark.usefixtures("pending")
def test_verify_wrong_code_keeps_pending_login(client: FakeClient, run: Run) -> None:
    client.code = AuthErrors.WRONG_CODE
    result = run("auth", "verify", "--code", "0")
    assert result.exit_code == 1
    assert "Login failed: WRONG_CODE" in result.output
    assert main.PENDING.exists()


@pytest.mark.usefixtures("logged_in")
def test_status_whoami_and_logout(client: FakeClient, run: Run) -> None:
    assert run("auth", "status").output == "Logged in as id=100\n"
    assert run("whoami").output == "Logged in as id=100\n"
    data = json.loads(run("auth", "status", "--json").output)
    assert (data["id"], data["user"]["about"]) == (100, "bio")
    assert run("auth", "logout").output == "Signed out.\n"
    assert client.calls == [("sign_out", True)]


def test_commands_need_login(run: Run) -> None:
    result = run("auth", "status")
    assert result.exit_code == 1
    assert "Not logged in" in result.output


@pytest.mark.usefixtures("logged_in")
def test_uploads_have_no_total_timeout(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[aiohttp.ClientTimeout | None] = []

    def create(
        _self: AiohttpSession, timeout: aiohttp.ClientTimeout | None = None
    ) -> None:
        seen.append(timeout)

    monkeypatch.setattr(AiohttpSession, "_create_client_session", create)
    main._patch_http_timeout.cache_clear()
    run("auth", "status")
    run("auth", "status")

    async def sessions() -> None:
        session = AiohttpSession()
        session._create_client_session()
        session._create_client_session(aiohttp.ClientTimeout(total=1))

    asyncio.run(sessions())
    default, explicit = seen
    assert default is not None
    assert explicit is not None
    assert (default.total, default.sock_connect, default.sock_read) == (None, 60, 900)
    assert explicit.total == 1


def test_module_entry_point(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bale", "--version"])
    monkeypatch.delitem(sys.modules, "bale_user_cli.main")
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("bale_user_cli.main", run_name="__main__")
    assert stop.value.code == 0
    assert capsys.readouterr().out == "bale, version 0.4.0\n"

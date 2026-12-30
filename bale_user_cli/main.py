"""bale: a thin CLI over aiobale for Ali's own Bale user account.

Session lives in ~/.bale/session.bale (chmod 600). Targets are given as
`me` (Saved Messages), `g:<id>` (group), `u:<id>` (user), or a bare id that
is resolved from the dialog cache written by `bale chats list`.
"""

from __future__ import annotations

import asyncio
import functools
import io
import json
import logging
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

import click
from pydantic import ValidationError

if TYPE_CHECKING:
    import aiohttp
    from aiobale import Client
    from aiobale.client.session.aiohttp import AiohttpSession
    from aiobale.enums import ChatType
    from aiobale.methods import BaleMethod
    from aiobale.types import DocumentMessage, Message, MessageContent

# Best-effort paths log what they swallow. Silent unless the caller configures logging.
logger = logging.getLogger("bale_user_cli")
logger.addHandler(logging.NullHandler())

Row = dict[str, Any]

HOME = pathlib.Path(os.environ.get("BALE_HOME", pathlib.Path.home() / ".bale"))
SESSION = HOME / "session.bale"
PENDING = HOME / "pending.json"
CACHE = HOME / "dialogs.json"


def _ensure_home() -> None:
    HOME.mkdir(mode=0o700, exist_ok=True)


@functools.cache
def _patch_http_timeout() -> None:
    """aiobale's shared HTTP session gets aiohttp's default 5-minute total timeout,
    which kills uploads of large files (videos over ~40 MB). Drop the total cap."""
    import aiohttp
    from aiobale.client.session.aiohttp import AiohttpSession

    orig = AiohttpSession._create_client_session

    def patched(
        self: AiohttpSession, timeout: aiohttp.ClientTimeout | None = None
    ) -> aiohttp.ClientSession:
        return orig(
            self,
            timeout
            or aiohttp.ClientTimeout(total=None, sock_connect=60, sock_read=900),
        )

    AiohttpSession._create_client_session = patched


def _client(require_auth: bool = True) -> Client:
    from aiobale import Client

    _patch_http_timeout()

    _ensure_home()
    if require_auth and not SESSION.exists():
        raise click.ClickException(
            "Not logged in. Run: bale auth send-code --phone <number>"
        )
    return Client(session_file=str(SESSION))


def _run(coro: Coroutine[Any, Any, None]) -> None:
    asyncio.run(coro)


def _out(data: Row | list[Row], as_json: bool, fmt: Callable[[Row], str]) -> None:
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        for row in data if isinstance(data, list) else [data]:
            click.echo(fmt(row))


def _ts(ms: int | None) -> str:
    if not ms:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


def _document_name(doc: DocumentMessage) -> str | None:
    if isinstance(doc.name, dict):  # localized name
        return next((v for v in doc.name.values() if isinstance(v, str)), None)
    return doc.name


def _content_summary(content: MessageContent | None) -> str:
    if content is None:
        return ""
    if content.text is not None and content.text.value:
        return content.text.value
    if content.bot_message is not None:  # template: text or file one level down
        return _content_summary(content.bot_message.message)
    doc = content.document
    if doc is not None:
        cap = doc.caption.content if doc.caption else None
        return f"[{_document_name(doc) or 'file'}]" + (f" {cap}" if cap else "")
    return f"[{', '.join(content.model_dump(exclude_none=True))}]"


def _message_text(m: Message) -> str:
    """Body of a message. A forward has an empty body and carries the original in
    the same field a reply uses for its quote, so only an empty body means forward."""
    text = _content_summary(m.content)
    quote = m.quoted_replied_to
    if quote is not None and set(m.content.model_dump(exclude_none=True)) <= {"empty"}:
        return f"[forwarded] {_content_summary(quote.content)}"
    return text


# ---------- target resolution ----------


def _load_cache() -> dict[str, Any]:
    try:
        return json.loads(CACHE.read_text())
    except (OSError, ValueError):
        return {}


async def _resolve(client: Client, target: str) -> tuple[int, ChatType]:
    from aiobale.enums import ChatType

    t = target.strip()
    if t == "me":
        me = client.me
        if me is None:
            raise click.ClickException("No user in session.")
        return me.id, ChatType.PRIVATE
    if ":" in t:
        kind, _, raw = t.partition(":")
        # Bots need ChatType.BOT: sending to one as u: fails with InvalidArgument.
        kinds = {
            "g": ChatType.GROUP,
            "group": ChatType.GROUP,
            "u": ChatType.PRIVATE,
            "user": ChatType.PRIVATE,
            "c": ChatType.CHANNEL,
            "channel": ChatType.CHANNEL,
            "b": ChatType.BOT,
            "bot": ChatType.BOT,
        }
        if kind not in kinds:
            raise click.ClickException(
                f"Unknown target kind '{kind}'. Use g:, u:, c:, b: or me."
            )
        return int(raw), kinds[kind]
    if t.lstrip("-").isdigit():
        entry = _load_cache().get(t)
        if not entry:
            raise click.ClickException(
                f"Id {t} not in dialog cache. Run `bale chats list` or use g:{t} / u:{t}."
            )
        return int(t), ChatType(entry["type"])
    raise click.ClickException(f"Bad target '{target}'.")


# ---------- dialogs ----------


class _D:  # minimal dialog record; aiobale's PeerData rejects some live dialogs
    def __init__(self, raw: Row) -> None:
        from aiobale.types import Peer, PeerData

        self.peer = Peer.model_validate(raw["1"])
        self.unread_count = raw.get("2", 0) if isinstance(raw.get("2"), int) else 0
        self.date = raw.get("6") if isinstance(raw.get("6"), int) else raw.get("3")
        self.content: MessageContent | None = None
        try:
            self.content = PeerData.model_validate(raw).content
        except Exception:
            logger.exception("dialog content does not match aiobale's model")


async def _raw_call(client: Client, call: BaleMethod[Any]) -> Row:
    """Run an aiobale method but return the decoded protobuf dict, skipping pydantic models."""
    sess = client.session
    orig = sess.decode_result
    sess.decode_result = lambda result, method: result
    try:
        return await client(call)
    finally:
        sess.decode_result = orig


def _raw_text(content: Row) -> str:
    """Text of a raw message content dict: plain text (15) or bot template (13)."""
    if "15" in content:
        return str(content["15"].get("1", ""))
    if "13" in content:
        inner = content["13"].get("1", {})
        text = (
            _raw_text(inner)
            if isinstance(inner, dict) and ("15" in inner or "4" in inner)
            else ""
        )
        labels: list[str] = []
        for key in ("5", "6"):
            kb = content["13"].get(key, {})
            rows = kb.get("1", []) if isinstance(kb, dict) else []
            for row in rows if isinstance(rows, list) else [rows]:
                btns = row.get("1", []) if isinstance(row, dict) else []
                for b in btns if isinstance(btns, list) else [btns]:
                    if isinstance(b, dict) and b.get("1"):
                        labels.append(str(b["1"]))
        return text + (f" [buttons: {' | '.join(labels)}]" if labels else "")
    if "4" in content and isinstance(content["4"], dict):  # photo, video or file
        cap = content["4"].get("8", {})
        cap = cap.get("1") if isinstance(cap, dict) else None
        name = content["4"].get("4")
        name = name.get("1") if isinstance(name, dict) else name  # localized name
        return f"[{name or 'file'}]" + (f" {cap}" if isinstance(cap, str) else "")
    return "[non-text]"


def _raw_message_text(m: Row) -> str:
    """Raw-history twin of _message_text: body in field 4 (key 5 marks it empty),
    quote or forwarded original in field 8."""
    body, quote = m.get("4", {}), m.get("8")
    if (
        not set(body) - {"5"}
        and isinstance(quote, dict)
        and isinstance(quote.get("5"), dict)
    ):
        return f"[forwarded] {_raw_text(quote['5'])}"
    return _raw_text(body)


async def _raw_history(
    client: Client, cid: int, ctype: ChatType, limit: int
) -> list[Row]:
    from aiobale.enums import ListLoadMode
    from aiobale.methods import LoadHistory
    from aiobale.types import Chat

    peer = client._resolve_peer(Chat(type=ctype, id=cid))
    raw = await _raw_call(
        client,
        LoadHistory(
            peer=peer, offset_date=-1, load_mode=ListLoadMode.BACKWARD, limit=limit
        ),
    )
    items = raw.get("1", [])
    return [
        {
            "id": m.get("2"),
            "date": _ts(m.get("3", 0)),
            "sender_id": m.get("1"),
            "text": _raw_message_text(m),
        }
        for m in (items if isinstance(items, list) else [items])
        if isinstance(m, dict)
    ]


async def _raw_user_names(client: Client, ids: list[int]) -> dict[int, str]:
    from aiobale.enums import ChatType
    from aiobale.methods import LoadUsers
    from aiobale.types import InfoPeer

    names: dict[int, str] = {}
    for i in range(0, len(ids), 50):
        peers = [InfoPeer(id=x, type=ChatType.PRIVATE) for x in ids[i : i + 50]]
        raw = await _raw_call(client, LoadUsers(peers=peers))
        items = raw.get("1", [])
        for u in items if isinstance(items, list) else [items]:
            if isinstance(u, dict) and "1" in u:
                local, name = u.get("4"), u.get("3")
                local = local.get("1") if isinstance(local, dict) else local
                names[u["1"]] = local or name
    return names


async def _raw_dialogs(client: Client, limit: int) -> list[_D]:
    """LoadDialogs without strict model validation: skips only the bad field, not the call."""
    from aiobale.methods import LoadDialogs

    sess = client.session
    orig = sess.decode_result
    sess.decode_result = lambda result, method: result
    try:
        raw = await client(
            LoadDialogs(offset_date=-1, limit=limit, exclude_pinned=False)
        )
    finally:
        sess.decode_result = orig
    items = raw.get("3", [])
    if not isinstance(items, list):
        items = [items]
    out = []
    for it in items:
        try:
            out.append(_D(it))
        except Exception as e:
            logger.exception("skipped dialog")
            click.echo(f"warn: skipped dialog: {e}", err=True)
    return out


async def _dialogs(client: Client, limit: int) -> list[Row]:
    from aiobale.enums import ChatType

    dialogs = await _raw_dialogs(client, limit)
    me_id = client.me.id if client.me else None
    user_peers = [d.peer for d in dialogs if int(d.peer.type) == int(ChatType.PRIVATE)]
    names: dict[int, str] = {}
    if user_peers:
        try:
            names = await _raw_user_names(client, [p.id for p in user_peers])
        except Exception as e:  # titles are best effort
            logger.exception("load_users failed")
            click.echo(f"warn: load_users failed: {e}", err=True)
    rows = []
    for d in dialogs:
        pid, ptype = d.peer.id, int(d.peer.type)
        title, members = names.get(pid), None
        if ptype in (
            int(ChatType.GROUP),
            int(ChatType.CHANNEL),
            int(ChatType.SUPER_GROUP),
        ):
            try:
                g = await client.get_full_group(pid)
                title, members = g.title, g.members_count
            except Exception as e:
                logger.exception("get_full_group failed")
                title = f"<group {pid}: {e}>"
        if pid == me_id and ptype == int(ChatType.PRIVATE):
            title = "Saved Messages (me)"
        rows.append(
            {
                "id": pid,
                "type": ptype,
                "type_name": ChatType(ptype).name.lower()
                if ptype in [x.value for x in ChatType]
                else str(ptype),
                "title": title or str(pid),
                "members": members,
                "unread": d.unread_count,
                "last_date": _ts(d.date),
                "last": " ".join(_content_summary(d.content).split())[:80],
            }
        )
    _ensure_home()
    cache = _load_cache()
    for r in rows:
        cache[str(r["id"])] = {"type": r["type"], "title": r["title"]}
    CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
    return rows


def _fmt_dialog(r: Row) -> str:
    prefix = {1: "u", 2: "g", 3: "c", 5: "g"}.get(r["type"], "?")
    m = f" ({r['members']} members)" if r["members"] else ""
    return f"{prefix}:{r['id']}\t{r['title']}{m}\tunread={r['unread']}\t{r['last_date']}\t{r['last']}"


# ---------- CLI ----------


@click.group()
@click.version_option("0.4.0", prog_name="bale")
def cli() -> None:
    """Bale messenger CLI acting as your own user account (via aiobale)."""


@cli.group()
def auth() -> None:
    """Login, status, logout."""


@auth.command("send-code")
@click.option(
    "--phone", required=True, help="Phone number, e.g. 98912xxxxxxx or 0912xxxxxxx."
)
def auth_send_code(phone: str) -> None:
    """Step 1: ask Bale to send a login code."""
    from aiobale.client.auth_cli import PhoneLoginCLI
    from aiobale.enums import AuthErrors

    num = PhoneLoginCLI.normalize_phone_number(phone)

    async def go() -> None:
        c = _client(require_auth=False)
        try:
            resp = await c.start_phone_auth(num)
        finally:
            await c.session.close()
        if isinstance(resp, AuthErrors):
            raise click.ClickException(f"Bale refused: {resp.name}")
        PENDING.write_text(
            json.dumps({"phone": num, "hash": resp.transaction_hash, "at": time.time()})
        )
        os.chmod(PENDING, 0o600)
        click.echo(f"Code sent to {num}. Next: bale auth verify --code <code>")

    _run(go())


@auth.command("verify")
@click.option("--code", required=True)
@click.option(
    "--password-env",
    default="BALE_2FA_PASSWORD",
    show_default=True,
    help="Env var holding the two-step password, if the account has one.",
)
def auth_verify(code: str, password_env: str) -> None:
    """Step 2: submit the code (and 2FA password from env if needed)."""
    from aiobale.enums import AuthErrors

    if not PENDING.exists():
        raise click.ClickException("No pending login. Run `bale auth send-code` first.")
    pending = json.loads(PENDING.read_text())

    async def go() -> None:
        from aiobale import Client

        c = Client(session_file=str(SESSION))
        try:
            res = await c.validate_code(code.strip(), pending["hash"])
            if res == AuthErrors.PASSWORD_NEEDED:
                pw = os.environ.get(password_env)
                if not pw:
                    raise click.ClickException(
                        f"Two-step password needed. Set {password_env} and rerun verify with the same code."
                    )
                res = await c.validate_password(pw, pending["hash"])
            if isinstance(res, AuthErrors):
                raise click.ClickException(f"Login failed: {res.name}")
        finally:
            await c.session.close()
        os.chmod(SESSION, 0o600)
        PENDING.unlink(missing_ok=True)
        click.echo(f"Logged in. Session: {SESSION}")

    _run(go())


@auth.command("status")
@click.option("--json", "as_json", is_flag=True)
def auth_status(as_json: bool) -> None:
    """Show the logged-in account (live call)."""

    async def go() -> None:
        c = _client()
        try:
            me = await c.get_me()
        finally:
            await c.session.close()
        u = me.model_dump(exclude_none=True, mode="json")
        data = {"id": c.id, "user": u}
        _out(data, as_json, lambda d: f"Logged in as id={d['id']}")

    _run(go())


@auth.command("logout")
def auth_logout() -> None:
    """Sign out this device and delete the local session."""

    async def go() -> None:
        c = _client()
        await c.sign_out(delete_session=True)
        click.echo("Signed out.")

    _run(go())


@cli.command("whoami")
@click.pass_context
def whoami(ctx: click.Context) -> None:
    """Alias of `auth status`."""
    ctx.invoke(auth_status, as_json=False)


@cli.group()
def chats() -> None:
    """List or search dialogs (also refreshes the id cache)."""


@chats.command("list")
@click.option("--limit", default=40, show_default=True)
@click.option("--groups", is_flag=True, help="Only groups/channels.")
@click.option("--json", "as_json", is_flag=True)
def chats_list(limit: int, groups: bool, as_json: bool) -> None:
    async def go() -> None:
        c = _client()
        try:
            rows = await _dialogs(c, limit)
        finally:
            await c.session.close()
        if groups:
            rows = [r for r in rows if r["type"] != 1]
        _out(rows, as_json, _fmt_dialog)

    _run(go())


@chats.command("search")
@click.argument("query")
@click.option("--limit", default=100, show_default=True)
@click.option("--json", "as_json", is_flag=True)
def chats_search(query: str, limit: int, as_json: bool) -> None:
    """Find dialogs whose title contains QUERY."""

    async def go() -> None:
        c = _client()
        try:
            rows = await _dialogs(c, limit)
        finally:
            await c.session.close()
        q = query.casefold()
        _out(
            [r for r in rows if q in (r["title"] or "").casefold()],
            as_json,
            _fmt_dialog,
        )

    _run(go())


@chats.command("read")
@click.option("--chat", "target", required=True, help="me | g:<id> | u:<id> | <id>")
def chats_read(target: str) -> None:
    """Mark a chat as read (seen)."""

    async def go() -> None:
        c = _client()
        try:
            cid, ctype = await _resolve(c, target)
            await c.seen_chat(cid, ctype)
        finally:
            await c.session.close()
        click.echo(f"Marked {target} as read.")

    _run(go())


@cli.group()
def messages() -> None:
    """Read message history and download attached files."""


@messages.command("list")
@click.option("--chat", "target", required=True, help="me | g:<id> | u:<id> | <id>")
@click.option("--limit", default=20, show_default=True)
@click.option("--json", "as_json", is_flag=True)
def messages_list(target: str, limit: int, as_json: bool) -> None:
    async def go() -> None:
        c = _client()
        try:
            cid, ctype = await _resolve(c, target)
            try:
                msgs = await c.load_history(cid, ctype, limit=limit)
                rows = [
                    {
                        "id": m.message_id,
                        "date": _ts(m.date),
                        "sender_id": m.sender_id,
                        "text": _message_text(m),
                        "file": _file_name(m.document) if m.document else None,
                    }
                    for m in msgs
                ]
            except ValidationError:
                # Bot messages with inline keyboards fail aiobale's models; decode raw.
                rows = await _raw_history(c, cid, ctype, limit)
        finally:
            await c.session.close()
        rows.sort(key=lambda r: r["date"])
        _out(
            rows,
            as_json,
            lambda r: f"{r['date']}\t{r['sender_id']}\t#{r['id']}\t{r['text']}",
        )

    _run(go())


def _file_name(doc: DocumentMessage) -> str:
    return _document_name(doc) or f"bale-{doc.file_id}"


def _download_path(
    out: pathlib.Path | None, doc: DocumentMessage, message_id: int
) -> pathlib.Path:
    """Where to save: OUT as a file path, OUT/<name> if OUT is a directory, else ./<name>."""
    name = pathlib.Path(_file_name(doc)).name or f"bale-{message_id}"
    if out is None:
        return pathlib.Path.cwd() / name
    if out.is_dir():
        return out / name
    return out


@messages.command("download")
@click.option(
    "--chat", "target", required=True, help="me | g:<id> | u:<id> | b:<id> | <id>"
)
@click.option(
    "--message",
    "message_id",
    required=True,
    type=int,
    help="Message id, the #<id> column of `messages list`.",
)
@click.option(
    "--out",
    type=click.Path(path_type=pathlib.Path),
    default=None,
    help="File path or existing directory. Default: ./<file name>.",
)
@click.option(
    "--search",
    default=200,
    show_default=True,
    help="How many recent messages to search for the id.",
)
@click.option("--force", is_flag=True, help="Overwrite an existing file.")
@click.option("--json", "as_json", is_flag=True)
def messages_download(
    target: str,
    message_id: int,
    out: pathlib.Path | None,
    search: int,
    force: bool,
    as_json: bool,
) -> None:
    """Download the photo, video or file attached to a message."""

    async def go() -> None:
        c = _client()
        try:
            cid, ctype = await _resolve(c, target)
            try:
                msgs = await c.load_history(cid, ctype, limit=search)
            except ValidationError:
                raise click.ClickException(
                    "This chat's history fails aiobale's models, so its files cannot be fetched."
                )
            msg = next((m for m in msgs if m.message_id == message_id), None)
            if msg is None:
                raise click.ClickException(
                    f"Message {message_id} is not in the last {search} messages. Raise --search."
                )
            doc = msg.document
            if doc is None:
                raise click.ClickException(
                    f"Message {message_id} has no file ({_content_summary(msg.content)})."
                )
            dest = _download_path(out, doc, message_id)
            if dest.exists() and not force:
                raise click.ClickException(f"{dest} exists. Pass --force to overwrite.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            await c.download_file(doc.file_id, doc.access_hash, destination=dest)
        finally:
            await c.session.close()
        mime = doc.mime_type if isinstance(doc.mime_type, str) else None
        data = {
            "ok": True,
            "path": str(dest),
            "bytes": dest.stat().st_size,
            "mime_type": mime,
            "message_id": message_id,
        }
        _out(data, as_json, lambda d: f"saved {d['path']} ({d['bytes']} bytes)")

    _run(go())


@cli.group()
def send() -> None:
    """Send text or media. Gated by the bale permission hook."""


def _sent(msg: object, as_json: bool) -> None:
    data = {
        "ok": True,
        "message_id": getattr(msg, "message_id", None),
        "chat_id": getattr(getattr(msg, "chat", None), "id", None),
    }
    _out(
        data,
        as_json,
        lambda d: f"sent message_id={d['message_id']} chat={d['chat_id']}",
    )


@send.command("text")
@click.option("--to", "target", required=True, help="me | g:<id> | u:<id> | <id>")
@click.option("--json", "as_json", is_flag=True)
@click.argument("text")
def send_text(target: str, as_json: bool, text: str) -> None:
    async def go() -> None:
        c = _client()
        try:
            cid, ctype = await _resolve(c, target)
            msg = await c.send_message(text, cid, ctype)
        finally:
            await c.session.close()
        _sent(msg, as_json)

    _run(go())


Media = tuple[bytes | None, int, int, int | None]


def _thumb_and_size(path: pathlib.Path) -> Media:
    """Return (thumb_bytes|None, w, h, duration_ms|None) for images/GIFs via Pillow."""
    try:
        from PIL import Image
    except ImportError:
        return None, 1000, 1000, None
    try:
        with Image.open(path) as img:
            w, h = img.size
            dur = None
            if getattr(img, "is_animated", False):
                total = 0
                for i in range(img.n_frames):
                    img.seek(i)
                    total += img.info.get("duration", 100) or 100
                dur = total
                img.seek(0)
            frame = img.convert("RGB")
            for side in (60, 40, 24):
                t = frame.copy()
                t.thumbnail((side, side))
                buf = io.BytesIO()
                t.save(buf, format="JPEG", quality=40)
                if buf.tell() <= 2048:
                    return buf.getvalue(), w, h, dur
            return None, w, h, dur
    except Exception:
        logger.exception("cannot read image %s", path)
        return None, 1000, 1000, None


def _video_meta(path: pathlib.Path) -> Media:
    """Return (thumb_bytes|None, w, h, duration_ms|None) for a video via ffprobe/ffmpeg."""
    w, h, dur = 1000, 1000, None
    if shutil.which("ffprobe"):
        try:
            r = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height:stream_side_data=rotation:format=duration",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            d = json.loads(r.stdout)
            st = (d.get("streams") or [{}])[0]
            w, h = st.get("width", w), st.get("height", h)
            rot = next(
                (
                    abs(int(sd.get("rotation", 0)))
                    for sd in st.get("side_data_list", [])
                    if "rotation" in sd
                ),
                0,
            )
            if rot in (90, 270):
                w, h = h, w
            if d.get("format", {}).get("duration"):
                dur = int(float(d["format"]["duration"]) * 1000)
        except Exception:
            logger.exception("ffprobe failed for %s", path)
    thumb = None
    if shutil.which("ffmpeg"):
        with tempfile.TemporaryDirectory() as td:
            frame = pathlib.Path(td) / "f.jpg"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-ss",
                    "1",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    str(frame),
                ],
                check=False,  # no frame means no thumbnail
                capture_output=True,
            )
            if frame.exists():
                thumb = _thumb_and_size(frame)[0]
    return thumb, w, h, dur


def _media_cmd(kind: str) -> Callable[..., None]:
    @click.option("--to", "target", required=True, help="me | g:<id> | u:<id> | <id>")
    @click.option("--caption", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.argument(
        "path", type=click.Path(exists=True, dir_okay=False, path_type=pathlib.Path)
    )
    def cmd(
        target: str, caption: str | None, as_json: bool, path: pathlib.Path
    ) -> None:
        from aiobale.types import FileInput

        async def go() -> None:
            c = _client()
            try:
                cid, ctype = await _resolve(c, target)
                f = FileInput(str(path))
                if kind == "file":
                    msg = await c.send_document(f, cid, ctype, caption=caption)
                elif kind == "video":
                    thumb, w, h, dur = _video_meta(path)
                    msg = await c.send_video(
                        f,
                        cid,
                        ctype,
                        caption=caption,
                        cover_width=w,
                        cover_height=h,
                        duration=dur,
                        cover_thumb=FileInput(thumb) if thumb else None,
                    )
                else:
                    thumb, w, h, dur = _thumb_and_size(path)
                    cover = FileInput(thumb) if thumb else None
                    if kind == "photo":
                        msg = await c.send_photo(
                            f,
                            cid,
                            ctype,
                            caption=caption,
                            cover_width=w,
                            cover_height=h,
                            cover_thumb=cover,
                        )
                    else:
                        msg = await c.send_gif(
                            f,
                            cid,
                            ctype,
                            duration=dur,
                            caption=caption,
                            cover_width=w,
                            cover_height=h,
                            cover_thumb=cover,
                        )
            finally:
                await c.session.close()
            _sent(msg, as_json)

        _run(go())

    cmd.__doc__ = {
        "photo": "Send an image.",
        "gif": "Send a GIF/animation (plays inline).",
        "file": "Send any file as a document.",
        "video": "Send a video (plays inline, with thumbnail and duration).",
    }[kind]
    return cmd


send.command("photo")(_media_cmd("photo"))
send.command("gif")(_media_cmd("gif"))
send.command("file")(_media_cmd("file"))
send.command("video")(_media_cmd("video"))


if __name__ == "__main__":
    cli()

"""The per-chat seat key: the session value an adapter stores for the chat it serves, chosen without the owner.

Where the chat's identity comes from, by host, first match wins:
- codex: `_meta.threadId` on each request, so one adapter process serving two threads holds two seats
  (identity_source "thread_meta"); the adapter writes nothing for a Codex call without it;
- claude-code: the CLAUDE_CODE_SESSION_ID environment variable of the adapter process ("claude_session_env");
- otherwise, and for every other host: a random key made with the process and kept for its life ("random").
A signal is read only from the host that sends it, so a variable inherited from another tool's shell is ignored.

A host's chat ID becomes "m1-" + the first 26 base32 characters of HMAC-SHA256(machine key, "seat-key-v1|<host>|<id>"),
never a bare hash: the Claude session ID is also the name of its transcript file. The machine key is 32 random bytes
in <config dir>/agent-huddle/machine.key, created 0600 on first use; `agent-huddle setup` may have made it already.
The machine's fingerprint, which the adapter records beside each seat it holds, is the first 32 hex characters of
HMAC-SHA256(machine key, "machine-fingerprint-v1"): it tells this machine's seats apart without revealing the key.
Neither the machine key, a host's chat ID nor a derived key appears in any repr or error of this module.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

from .channels import ProtocolError
from .discovery import _owned, _plain

PREFIX = "m1-"
CLAUDE_SESSION = "CLAUDE_CODE_SESSION_ID"
_HOST = re.compile(r"[a-z][a-z0-9-]{0,39}\Z")  # never "|", which separates the HMAC input's fields
_MAX_ID = 1024  # characters in a host's chat ID
_KEY_BYTES = 32
_STAGED = ".machine.key-"  # the name of a key being created, before it is linked into place


@dataclass(frozen=True)
class ChatKey:
    """A resolved seat key and where it came from. The key is the seat's session: never show it."""
    key: str = field(repr=False)
    source: str


def _chat_id(value: object, where: str) -> str | None:
    """A host's chat ID, None when it sent none; never echoed in an error."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > _MAX_ID:
        raise ProtocolError(f"the host's {where} is not a usable chat ID (a string of at most {_MAX_ID} characters)")
    return value


def _encode(digest: bytes) -> str:
    return PREFIX + base64.b32encode(digest).decode("ascii")[:26]  # 130 bits


class ChatSeat:
    """The seat keys of one adapter process for one host. resolve(meta) is called per request."""

    __slots__ = ("host", "fingerprint", "_machine_key", "_claude", "_random")

    def __init__(self, *, host: str, machine_key: bytes, environ: Mapping[str, str] | None = None):
        if not isinstance(host, str) or not _HOST.fullmatch(host):
            raise ProtocolError("invalid host name: lowercase letters, digits and hyphens")
        if not isinstance(machine_key, bytes) or len(machine_key) != _KEY_BYTES:
            raise ProtocolError(f"the machine key must be {_KEY_BYTES} bytes")
        environ = os.environ if environ is None else environ
        self.host = host
        self.fingerprint = hmac.digest(machine_key, b"machine-fingerprint-v1", hashlib.sha256).hex()[:32]
        self._machine_key = machine_key
        self._claude = _chat_id(environ.get(CLAUDE_SESSION), CLAUDE_SESSION) if host == "claude-code" else None
        self._random = _encode(secrets.token_bytes(17))  # made now: the first calls may come on two threads

    def __repr__(self) -> str:
        return f"ChatSeat(host={self.host!r})"

    def _derive(self, chat_id: str) -> str:
        material = f"seat-key-v1|{self.host}|{chat_id}".encode("utf-8", "surrogatepass")
        return _encode(hmac.digest(self._machine_key, material, hashlib.sha256))

    def resolve(self, meta: Mapping | None = None) -> ChatKey:
        """The key for one request, given the request's `_meta` object (None when it has none)."""
        if meta is None:
            meta = {}
        if not isinstance(meta, Mapping):
            raise ProtocolError("the request's _meta is not an object")
        if self.host == "codex":
            thread = _chat_id(meta.get("threadId"), "_meta.threadId")
            if thread is not None:
                return ChatKey(self._derive(thread), "thread_meta")
        if self._claude is not None:
            return ChatKey(self._derive(self._claude), "claude_session_env")
        return ChatKey(self._random, "random")


def machine_key_path(environ: Mapping[str, str] | None = None, *, home: Path | None = None) -> Path:
    """<config dir>/agent-huddle/machine.key: LOCALAPPDATA on Windows, else XDG_CONFIG_HOME or ~/.config.

    The same place `agent-huddle setup` uses."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    if os.name == "nt":
        base = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
    else:
        base = environ.get("XDG_CONFIG_HOME") or str(home / ".config")
    if not Path(base).is_absolute():
        raise ProtocolError("the agent-huddle config directory must be absolute (XDG_CONFIG_HOME or LOCALAPPDATA)")
    return Path(base, "agent-huddle", "machine.key")


def _drop_staged(path: Path, key: os.stat_result) -> None:
    """Remove the staged name of a key published by load_machine_key: a start still running, or one that died."""
    _owned(path.parent, "the agent-huddle config directory")
    for staged in path.parent.glob(_STAGED + "*.tmp"):
        try:
            info = staged.lstat()
        except FileNotFoundError:
            continue  # its start removed it meanwhile
        if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (key.st_dev, key.st_ino):
            staged.unlink(missing_ok=True)


def _read_key(path: Path) -> bytes:
    """The key's bytes; FileNotFoundError when there is none. Anything but 32 bytes in a private file is refused.

    So is a key with a second name, unless that name is the staged file it was published from, beside it; that
    name is removed first."""
    if stat.S_ISLNK(path.lstat().st_mode):
        raise ProtocolError(f"refusing a symlink at the machine key: {path}")
    refused = ProtocolError(f"inspect the machine key at {path}: expected 32 bytes in a private regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size != _KEY_BYTES
                or os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
            raise refused
        if info.st_nlink == 2:
            _drop_staged(path, info)
            info = os.fstat(stream.fileno())
        if info.st_nlink != 1:
            raise refused
        data = stream.read(_KEY_BYTES + 1)
    if len(data) != _KEY_BYTES:
        raise refused
    return data


def load_machine_key(path: Path) -> bytes:
    """The machine's secret at path, made on first use: 32 random bytes, 0600, in a 0700 directory.

    Two adapters starting at once agree: each stages a complete file and links it into place, which never replaces
    an existing key, then both read the one that is there. Until the start that linked it removes its staged name,
    the key has two; a reader removes that name itself, which also recovers from a start that died in between."""
    path = _plain(Path(path))  # no symlink anywhere along the path
    try:
        return _read_key(path)
    except FileNotFoundError:
        pass
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _owned(path.parent, "the agent-huddle config directory")
    fd, staged = tempfile.mkstemp(dir=path.parent, prefix=_STAGED, suffix=".tmp")  # created 0600
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(_KEY_BYTES))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            (os.rename if os.name == "nt" else os.link)(staged, path)  # neither replaces an existing file
        except FileExistsError:
            pass  # another adapter made it first; use that one
    finally:
        Path(staged).unlink(missing_ok=True)
    return _read_key(path)

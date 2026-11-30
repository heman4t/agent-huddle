"""Caller-side memory for `notices --text --cooldown`: what one user last announced for one seat.

It lives in the user's state directory, never in or under a mailbox root, and nothing here writes a
store: a mailbox may later be shared or served to other machines. It is a convenience, not a security
boundary: any process of the same account can edit or delete it, which at worst repeats a line or
holds one back until new mail arrives or the cooldown passes.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile

from .channels import ProtocolError
from .discovery import _owned

_LIMIT = 256  # bytes: one marker and one time, nothing else


def state_file(root: Path, project: str, agent: str) -> Path:
    """One file per (store, seat). Its name is a hash, so no path or name appears in it."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise ProtocolError("LOCALAPPDATA is not set; notices --cooldown keeps its state there")
    else:
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    if not Path(base).is_absolute():
        raise ProtocolError("the notices --cooldown state directory must be absolute (XDG_STATE_HOME or LOCALAPPDATA)")
    directory = Path(base, "agent-huddle", "notices")
    # A symlink loop is found here, not left to Path.resolve(): that raises RuntimeError for one up to Python 3.12
    # and, from 3.13, nothing in non-strict mode. os.stat follows every link and fails with ELOOP on each version.
    try:
        os.stat(directory)
    except FileNotFoundError:
        pass  # record() creates it
    except OSError as error:
        if error.errno != errno.ELOOP and getattr(error, "winerror", None) != 1921:  # ERROR_CANT_RESOLVE_FILENAME
            raise
        raise ProtocolError(f"the notices --cooldown state directory is in a symlink loop: {directory}") from None
    root = Path(os.path.realpath(root))  # not Path.resolve(): a loop in the root raised RuntimeError before 3.13
    if _inside(directory.resolve(), root):
        raise ProtocolError("the notices --cooldown state directory must be outside the mailbox root")
    key = json.dumps([str(root), project, agent]).encode("utf-8")
    path = directory / (hashlib.sha256(key).hexdigest() + ".json")
    _refuse_unsafe(path)  # on every run, before the store opens: an unsafe location is reported even with no mail
    return path


def _status(path: Path, follow: bool = True) -> os.stat_result | None:
    """The entry's status, or None when nothing is there; any other failure raises.

    Not Path.exists() or is_symlink(): from Python 3.14 they answer False to every OSError, so an entry that
    cannot be examined would pass for an absent one.
    """
    try:
        return os.stat(path) if follow else os.lstat(path)
    except FileNotFoundError:
        return None


def _inside(directory: Path, root: Path) -> bool:
    """Compared by file identity, so a case variant or another alias of the root is the root.

    The spelling check covers a root that does not exist yet, which no existing directory can be.
    """
    if directory.is_relative_to(root):
        return True
    mark = _status(root)
    if mark is None:
        return False
    return any((found := _status(part)) is not None and os.path.samestat(found, mark)
               for part in (directory, *directory.parents))


def _refuse_unsafe(path: Path) -> None:
    """No symlink anywhere in the state, no directory another account owns or may write (the team-file rule), and
    nothing record() could not replace or write into: a directory at the file's place, a non-directory at a directory's.
    """
    for part in (path.parent.parent, path.parent, path):
        status = _status(part, follow=False)
        if status is None:
            continue
        if stat.S_ISLNK(status.st_mode):
            raise ProtocolError(f"refusing a symlink in the notices --cooldown state: {part}")
        if stat.S_ISDIR(status.st_mode) != (part != path):
            kind = "directory" if part == path else "non-directory"
            raise ProtocolError(f"refusing a {kind} in the notices --cooldown state: {part}")
        if part != path:
            _owned(part, "the notices --cooldown state directory")


def due(path: Path, marker: list[int], cooldown: float, now: float) -> bool:
    """Print unless the last printed line had this same marker and is younger than the cooldown.

    The marker is [st_dev, st_ino, rowid]: the database file's identity and the seat's newest message.

    A missing file means never printed. An unreadable, malformed or oversized one is due too, and so is
    anything else record() can replace (a FIFO is never waited on): when in doubt the hook speaks, and
    record() then replaces it. A directory, which it cannot replace, is refused before anything prints.
    """
    _refuse_unsafe(path)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return True
            data = handle.read(_LIMIT + 1)
        value = json.loads(data) if len(data) <= _LIMIT else None
    except (OSError, ValueError):
        return True
    if not isinstance(value, dict) or set(value) != {"marker", "printed_at"}:
        return True
    last, printed_at = value["marker"], value["printed_at"]
    if type(last) is not list or any(type(n) is not int for n in last):
        return True
    if type(printed_at) not in (int, float) or not math.isfinite(printed_at):
        return True
    # Any difference is new: a later arrival, or another store (restored or re-created) at the same path.
    return marker != last or not 0 <= now - printed_at < cooldown


def record(path: Path, marker: list[int], printed_at: float) -> None:
    """Remember a printed line: a temporary file in the same private directory, then os.replace."""
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _refuse_unsafe(path)
    fd, temporary = tempfile.mkstemp(prefix=".notice-", dir=path.parent)  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(json.dumps({"marker": marker, "printed_at": printed_at}))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise

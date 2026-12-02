"""Seat leases: an exclusive OS lock that a live adapter holds on one file per seat.

Taking one never waits: try_acquire returns a Lease or None at once. The operating system frees the lock when the
holding process ends, however it ends (SIGKILL included), so a crashed holder leaves nothing to expire and no sweeper
is needed. The lock files live in <mailbox root>/leases/, a private directory, and hold no data; their names are
hashes, so no project or seat name appears in them. A lease is a liveness signal for chats of one OS account, not a
security boundary: any process of the same account can take a free one.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from .channels import ProtocolError
from .discovery import _owned

LEASES = "leases"

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # the first byte, which may lie past the end of the empty file
        except PermissionError:  # EACCES: another handle holds it
            return False
        return True

    def _unlock(fd: int) -> None:
        # Windows frees the locks of a closed handle only when it gets round to it, so unlock first.
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        pass  # closing the only descriptor of the open file frees the flock


def lease_path(root: Path, project: str, identity: str) -> Path:
    """The lock file of one seat: <root>/leases/<sha256 of the project and seat>.lock."""
    name = hashlib.sha256(json.dumps([project, identity]).encode("utf-8")).hexdigest()
    return Path(root, LEASES, name + ".lock")


def _refuse(path: Path, directory: bool) -> None:
    """Nothing but a missing entry or the expected type, never a symlink."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode):
        raise ProtocolError(f"refusing a symlink at a seat lease: {path}")
    if stat.S_ISDIR(mode) != directory:
        raise ProtocolError(f"seat lease {'directory' if directory else 'file'} is not a "
                            f"{'directory' if directory else 'regular file'}: {path}")


class Lease:
    """One held lock. close() releases it; a second close does nothing."""

    __slots__ = ("_fd",)

    def __init__(self, fd: int):
        self._fd: int | None = fd

    @classmethod
    def try_acquire(cls, path: Path) -> Lease | None:
        """Lock path at once, creating it 0600 (and its directory 0700) if missing; None when another holds it."""
        path = Path(path)
        _refuse(path.parent, directory=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        _refuse(path.parent, directory=True)  # also when another process made it in between
        _owned(path.parent, "the seat lease directory")
        _refuse(path, directory=False)
        # O_NOFOLLOW refuses a symlink swapped in after the check; O_NONBLOCK never waits on a FIFO; the descriptor
        # is not inherited (PEP 446), so a program started by exec or spawn never keeps the lease alive. A child
        # made by fork alone, with no exec, shares the open file description, and so holds the lock until it exits.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ProtocolError(f"seat lease file is not a regular file: {path}")
            if _try_lock(fd):
                return cls(fd)
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        return None

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                _unlock(fd)
            finally:
                os.close(fd)

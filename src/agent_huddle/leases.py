"""Seat leases: an exclusive OS lock that a live adapter holds on one file per seat.

Taking one never waits: try_acquire returns a Lease or None at once. The operating system frees the lock when the
holding process ends, however it ends (SIGKILL included), so a crashed holder leaves nothing to expire and no sweeper
is needed. The lock files live in <mailbox root>/leases/, a private directory, and hold no data; their names are
hashes, so no project or seat name appears in them. A lease is a liveness signal for chats of one OS account, not a
security boundary: any process of the same account can take a free one.

A ListenerLease is the shared counterpart that request listeners hold, so a probe can tell whether one is armed.
Its file sits beside the seat's wake cursor, outside the mailbox root.
"""
from __future__ import annotations

from contextlib import closing
import functools
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time

from .channels import ProtocolError, parse_seat, roster
from .cli import load_configuration
from .diagnostics import _schema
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

    @functools.lru_cache(maxsize=None)
    def _win32():
        """ctypes, kernel32 with LockFileEx and UnlockFileEx typed, and OVERLAPPED. msvcrt has no shared lock."""
        import ctypes
        from ctypes import wintypes

        class Overlapped(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        dword = wintypes.DWORD
        kernel.LockFileEx.argtypes = [wintypes.HANDLE, dword, dword, dword, dword, ctypes.POINTER(Overlapped)]
        kernel.LockFileEx.restype = wintypes.BOOL
        kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, dword, dword, dword, ctypes.POINTER(Overlapped)]
        kernel.UnlockFileEx.restype = wintypes.BOOL
        return ctypes, kernel, Overlapped

    def _lock_first_byte(fd: int, flags: int) -> bool:
        ctypes, kernel, overlapped = _win32()
        if kernel.LockFileEx(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(overlapped())):
            return True
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION: another handle holds a conflicting lock
            return False
        raise ctypes.WinError(error)

    def _try_shared(fd: int) -> bool:
        return _lock_first_byte(fd, 0x1)  # LOCKFILE_FAIL_IMMEDIATELY, shared

    def _try_exclusive(fd: int) -> bool:
        return _lock_first_byte(fd, 0x1 | 0x2)  # LOCKFILE_FAIL_IMMEDIATELY | LOCKFILE_EXCLUSIVE_LOCK

    def _release_range(fd: int) -> None:
        ctypes, kernel, overlapped = _win32()  # unlock before close, for the same reason as _unlock
        if not kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(overlapped())):
            raise ctypes.WinError(ctypes.get_last_error())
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

    def _try_shared(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _try_exclusive(fd: int) -> bool:
        return _try_lock(fd)

    def _release_range(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)  # now, not at close: a probe must let go before it opens the gate


def lease_path(root: Path, project: str, identity: str) -> Path:
    """The lock file of one seat: <root>/leases/<sha256 of the project and seat>.lock."""
    name = hashlib.sha256(json.dumps([project, identity]).encode("utf-8")).hexdigest()
    return Path(root, LEASES, name + ".lock")


def release_seat(root: Path, project: str, identity: str, *, yes: bool) -> dict:
    """Inspect one local seat, or relinquish its registration on the operator's confirmation.

    A live process keeps its own OS lock until it observes the release or exits. Never unlink the
    lock file: every contender must continue to use the same inode.
    """
    agents = roster(load_configuration(root), project)
    uri = (root / "mailbox.sqlite3").as_uri() + ("?mode=rw" if yes else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if yes else "BEGIN")
        previous = _schema(db, previous=True)
        seat = (project, identity)
        held = db.execute("SELECT 1 FROM seats WHERE project=? AND identity=?", seat).fetchone() is not None
        metadata = None if previous or not held else db.execute(
            """SELECT a.host,a.role,a.last_seen FROM adapter_seats a JOIN seats s
               ON s.project=a.project AND s.identity=a.identity AND s.session=a.session
               WHERE a.project=? AND a.identity=?""", seat).fetchone()
        if metadata is None:
            # An exact held row can still be released after an operator edits the roster.
            try:
                role, channel = parse_seat(agents, identity)
            except ProtocolError:
                if not held:
                    raise
                role, channel = None, None
            if not held and channel is None:
                raise ProtocolError("release requires a channel seat")
            metadata = (None, role, None)
        if yes and held:
            db.execute("DELETE FROM seats WHERE project=? AND identity=?", seat)
        return {"project": project, "seat": identity, "held": held, "released": yes and held, "dry_run": not yes,
                "host": metadata[0], "role": metadata[1], "last_write": metadata[2]}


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


def _open_lock(path: Path, *, create: bool = True) -> int:
    """A descriptor on a private lock file. With create=False a missing file or directory is FileNotFoundError."""
    _refuse(path.parent, directory=True)
    if create:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        _refuse(path.parent, directory=True)  # also when another process made it in between
    _owned(path.parent, "the seat lease directory")
    _refuse(path, directory=False)
    # O_NOFOLLOW refuses a symlink swapped in after the check; O_NONBLOCK never waits on a FIFO; the descriptor
    # is not inherited (PEP 446), so a program started by exec or spawn never keeps the lease alive. A child
    # made by fork alone, with no exec, shares the open file description, and so holds the lock until it exits.
    fd = os.open(path, os.O_RDWR | (os.O_CREAT if create else 0) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ProtocolError(f"seat lease file is not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


class Lease:
    """One held lock. close() releases it; a second close does nothing."""

    __slots__ = ("_fd",)

    def __init__(self, fd: int):
        self._fd: int | None = fd

    @classmethod
    def try_acquire(cls, path: Path) -> Lease | None:
        """Lock path at once, creating it 0600 (and its directory 0700) if missing; None when another holds it."""
        fd = _open_lock(Path(path))
        try:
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


class ListenerLeaseCancelled(ProtocolError):
    """A listener was stopped while it still waited for its listener lease."""


class ListenerLease:
    """A request listener's shared hold on its seat's listener file, kept while it waits.

    Any number of listeners share it, so a listener never refuses because another (an orphan, say) holds it. Only
    held() takes the exclusive lock, for an instant and one probe at a time (a gate file beside it serializes
    probes), so whoever holds the lock while a probe holds the gate is a listener. A listener never blocks on a
    probe: it retries for PATIENCE seconds and then refuses, so a stopped probe cannot hang a listener's start. The
    operating system drops every hold however its process ends.
    """

    __slots__ = ("_fd",)
    PATIENCE = 2.0  # seconds a starting listener retries while a probe holds the exclusive lock

    def __init__(self, fd: int):
        self._fd: int | None = fd

    @classmethod
    def hold(cls, path: Path, cancel: threading.Event | None = None) -> ListenerLease:
        """Take the shared lock, creating the file 0600 (and its directory 0700) if missing.

        Raises ProtocolError once a probe has held it for PATIENCE seconds, and ListenerLeaseCancelled as soon as
        cancel is set, so a listener stopped while it waits never delays its owner's shutdown."""
        fd = _open_lock(Path(path))
        try:
            deadline = time.monotonic() + cls.PATIENCE
            while not _try_shared(fd):  # a probe's instant; retried only while one holds the exclusive lock
                if cancel is not None and cancel.is_set():
                    raise ListenerLeaseCancelled("the listener stopped before it held its lease")
                if time.monotonic() >= deadline:
                    raise ProtocolError("the seat's listener lease stayed locked; a status check may be stuck")
                if cancel is None:
                    time.sleep(0.005)
                else:
                    cancel.wait(0.005)
        except BaseException:
            os.close(fd)
            raise
        return cls(fd)

    @staticmethod
    def held(path: Path) -> bool | None:
        """True while a listener holds path, False when none does, None while another probe of it is checking.

        Never waits. Creates nothing until a listener has made the file; then a gate file beside it."""
        path = Path(path)
        try:
            fd = _open_lock(path, create=False)
        except FileNotFoundError:
            return False
        try:
            gate = Lease.try_acquire(path.with_suffix(".probe"))
            if gate is None:
                return None
            with closing(gate):
                if _try_exclusive(fd):
                    _release_range(fd)
                    return False
                return True
        finally:
            os.close(fd)

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                _release_range(fd)
            finally:
                os.close(fd)

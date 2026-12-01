"""Explicit, verified SQLite snapshots of one mailbox on a trusted local disk."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
import time

from .diagnostics import _sidecars, doctor

_TIME_LIMIT = 30.0


def _sync_dir(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def backup(root: Path, out: Path) -> dict:
    """Back up committed data only. Pause separate config edits until this returns.

    No Mailbox initialization or retention on the source. The destination must not
    exist; an interrupted attempt may leave an incomplete directory. Do not use
    it without a successful receipt. This is a local copy, not an encrypted export.
    """
    from .cli import load_configuration
    from .discovery import _mode

    # Not Path.resolve(): before Python 3.13 it raised RuntimeError for a symlink loop; realpath raises OSError.
    root = Path(os.path.realpath(root.expanduser(), strict=True))
    requested = out.expanduser()
    # Not Path.is_symlink(): from Python 3.14 it answers False to a permission error instead of raising it.
    if stat.S_ISLNK(_mode(requested)):
        raise ValueError("backup destination cannot be a symlink")
    out = Path(os.path.realpath(requested))
    if root == out or root in out.parents or out in root.parents:
        raise ValueError("backup source and destination must be separate, non-overlapping directories")
    config = root / "config.json"
    source_bytes = config.read_bytes()
    source_db = root / "mailbox.sqlite3"
    if not source_db.is_file():
        raise ValueError("source mailbox database does not exist")
    source_sidecars = _sidecars(root)  # A WAL source gets them even from the read-only copy below.

    # Do not create missing ancestors or reuse any existing destination.
    out.mkdir(mode=0o700)
    # Paths can differ only in letter case on a case-insensitive disk; compare the directories.
    if any(os.path.samefile(path, root) for path in (out, *out.parents)):
        out.rmdir()
        raise ValueError("backup source and destination must be separate, non-overlapping directories")
    created = []

    def private_file(name: str, data: bytes = b"") -> Path:
        path = out / name
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created.append(path)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return path

    try:
        marker = private_file(".backup-in-progress", b"Do not restore an unfinished snapshot.\n")
        private_file("config.json", source_bytes)
        load_configuration(out)  # Validate the precise copy we are about to pair with the DB.
        dest_db = private_file("mailbox.sqlite3")
        deadline = time.monotonic() + _TIME_LIMIT

        def progress(status: int, remaining: int, total: int) -> None:
            if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
                raise TimeoutError("backup timed out; retry to a fresh directory when writers are quiet")

        with closing(sqlite3.connect(source_db.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as source:
            with closing(sqlite3.connect(dest_db, timeout=0.1)) as dest:
                source.execute("PRAGMA query_only=ON")
                dest.execute("PRAGMA synchronous=FULL")
                source.backup(dest, pages=128, progress=progress, sleep=0.05)
                # A WAL-mode input is OK; ship one closed DB with no WAL/SHM dependency.
                if dest.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise ValueError("backup could not produce a standalone SQLite file")
        if (out / "mailbox.sqlite3-wal").exists() or (out / "mailbox.sqlite3-shm").exists() or (out / "mailbox.sqlite3-journal").exists():
            raise ValueError("backup has unexpected SQLite sidecars")
        doctor(out)
        if config.read_bytes() != source_bytes:
            raise ValueError("source config changed during backup; pause config edits and retry")
        with dest_db.open("r+b") as stream:
            os.fsync(stream.fileno())
        marker.unlink()
        _sync_dir(out)
        _sync_dir(out.parent)
        return {"verified": True, "directory": str(out), "files": ["config.json", "mailbox.sqlite3"],
                "source_sidecars_created": sorted(_sidecars(root) - source_sidecars)}
    except BaseException:
        # Delete only files created by this attempt. Never recursively remove a directory
        # which could now contain other files. A nonempty output needs manual inspection.
        for path in reversed(created):
            path.unlink(missing_ok=True)
        if not any(out.iterdir()):
            out.rmdir()
        raise

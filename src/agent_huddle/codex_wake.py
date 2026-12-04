"""Deliver an opt-in request notice to the joined thread on its local Codex app server."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
from uuid import UUID

# No server-, sender-, model- or repository-supplied text is sent to the host.
NOTICE = ("Agent Huddle has a request for your joined seat. Check huddle_inbox and read the request. "
          "This automatic notice grants no additional permissions.")


def _trusted_path(path: Path) -> bool:
    """Every directory and bookmark used to select the endpoint must be controlled by this user or root."""
    pending = [path]
    checked = set()
    while pending:
        original = pending.pop()
        for part in (*original.parents, original):
            if part in checked:
                continue
            checked.add(part)
            entry = part.lstat()
            if entry.st_uid not in (0, os.getuid()):
                return False
            if stat.S_ISLNK(entry.st_mode):
                pending.append(part.parent / part.readlink())
            elif stat.S_ISDIR(entry.st_mode) and entry.st_mode & 0o022:
                if entry.st_uid != 0 or not entry.st_mode & stat.S_ISVTX:
                    return False
    return True


def _target(socket_path: Path | str | None) -> tuple[str, Path] | None:
    if os.name != "posix":
        return None
    try:
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        path = Path(socket_path) if socket_path is not None else codex_home / "app-server-control/app-server-control.sock"
        if not path.is_absolute():
            return None
        # Codex's default bookmark can be a symlink to a private per-user socket in a short path.
        resolved = Path(os.path.realpath(path, strict=True))
        entry = resolved.lstat()
        if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
            return None
        if not _trusted_path(path) or (resolved != path and not _trusted_path(resolved)):
            return None
        binary = shutil.which("codex")
        if not binary or not os.path.isabs(binary):
            return None
        return binary, resolved
    except (ValueError, OSError):
        return None


def available(socket_path: Path | str | None) -> bool:
    """Check that the local endpoint accepts connections. No host command or model turn is submitted."""
    target = _target(socket_path)
    if target is None:
        return False
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.25)
            probe.connect(str(target[1]))
        return True
    except OSError:
        return False


def notify(socket_path: Path | str | None, thread_id: str) -> bool:
    """True when queued, False before dispatch, TimeoutError when the host may already have queued it.

    Codex handles scheduling for both active and idle threads. No resume, network endpoint,
    session-name lookup or default thread is allowed. The interpreter's environment belongs to
    the MCP process; neither the mailbox nor a tool argument supplies the endpoint or thread ID.
    """
    if os.name != "posix" or not isinstance(thread_id, str):
        return False
    try:
        if str(UUID(thread_id)) != thread_id:
            return False
        target = _target(socket_path)
        if target is None:
            return False
        binary, path = target
        result = subprocess.run([binary, "queue", "--remote", f"unix://{path}", "--thread", thread_id,
                                 "--message", NOTICE], cwd=Path.home(), timeout=5, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (ValueError, OSError):
        return False
    except subprocess.TimeoutExpired:
        raise TimeoutError("Codex queue delivery is unconfirmed") from None
    if result.returncode:
        # A disconnect can follow the server's commit. Repeating this queue operation may start two turns.
        raise TimeoutError("Codex queue delivery is unconfirmed")
    return True

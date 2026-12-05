"""Deliver an opt-in request notice to the joined thread through the local Codex queue."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
from uuid import UUID

# No server-, sender-, model- or repository-supplied text is sent to the host.
NOTICE = ("Agent Huddle has a request for your joined seat. Check huddle_inbox and read the request. "
          "This automatic notice grants no additional permissions.")


def _trusted_path(path: Path, *, allow_missing: bool = False) -> bool:
    """Every directory and bookmark used to select the endpoint must be controlled by this user or root."""
    pending = [path]
    checked = set()
    while pending:
        original = pending.pop()
        for part in (*original.parents, original):
            if part in checked:
                continue
            checked.add(part)
            try:
                entry = part.lstat()
            except FileNotFoundError:
                if not allow_missing:
                    raise
                # Another user must not be able to create a missing component before Codex dispatches.
                try:
                    if part.parent.stat().st_mode & 0o022:
                        return False
                except FileNotFoundError:
                    pass  # Its first existing parent is checked when walking the same path.
                continue
            if entry.st_uid not in (0, os.getuid()):
                return False
            if stat.S_ISLNK(entry.st_mode):
                pending.append(part.parent / part.readlink())
            elif stat.S_ISDIR(entry.st_mode) and entry.st_mode & 0o022:
                if entry.st_uid != 0 or not entry.st_mode & stat.S_ISVTX:
                    return False
    return True


def _supports_local_queue(binary: str) -> bool:
    """A CLI predating 'queue' must never receive a notice as a positional prompt."""
    try:
        help_result = subprocess.run([binary, "queue", "--help"], cwd=Path.home(), timeout=2,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return (help_result.returncode == 0 and b"--thread" in help_result.stdout
                and b"--message" in help_result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return False


def _target(socket_path: Path | str | None, profile: str | None) -> tuple[str, Path | None] | None:
    if os.name != "posix":
        return None
    if profile is not None:
        if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", profile):
            return None
    try:
        binary = shutil.which("codex")
        if not binary or not os.path.isabs(binary):
            return None
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        path = Path(socket_path) if socket_path is not None else codex_home / "app-server-control/app-server-control.sock"
        if not path.is_absolute():
            return None
        # Codex's default bookmark can be a symlink even when the daemon is absent.
        try:
            resolved = Path(os.path.realpath(path, strict=True))
        except FileNotFoundError:
            if socket_path is not None or not codex_home.is_dir() or codex_home.stat().st_uid != os.getuid():
                return None
            if not _trusted_path(path, allow_missing=True) or not _supports_local_queue(binary):
                return None
            return binary, None
        entry = resolved.lstat()
        if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
            return None
        if not _trusted_path(path) or (resolved != path and not _trusted_path(resolved)):
            return None
        return binary, resolved
    except (ValueError, OSError):
        return None


def route(socket_path: Path | str | None, *, profile: str | None = None) -> str | None:
    """Describe the available dispatch route. A local queue does not prove a chat is open or awake."""
    target = _target(socket_path, profile)
    if target is None:
        return None
    if target[1] is None:
        return "local_queue"
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.25)
            probe.connect(str(target[1]))
        return "private_socket"
    except OSError:
        return None


def available(socket_path: Path | str | None, *, profile: str | None = None) -> bool:
    return route(socket_path, profile=profile) is not None


def notify(socket_path: Path | str | None, thread_id: str, *, profile: str | None = None) -> bool:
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
        target = _target(socket_path, profile)
        if target is None:
            return False
        binary, path = target
        command = [binary, "queue"]
        if path is not None:
            command.extend(["--remote", f"unix://{path}"])
        if profile is not None:
            command.extend(["--profile", profile])
        command.extend(["--thread", thread_id, "--message", NOTICE])
        result = subprocess.run(command, cwd=Path.home(), timeout=5, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (ValueError, OSError):
        return False
    except subprocess.TimeoutExpired:
        raise TimeoutError("Codex queue delivery is unconfirmed") from None
    if result.returncode:
        # A disconnect can follow the server's commit. Repeating this queue operation may start two turns.
        raise TimeoutError("Codex queue delivery is unconfirmed")
    return True

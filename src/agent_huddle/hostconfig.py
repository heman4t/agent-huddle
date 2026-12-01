"""Preview, verify and reverse the owner's user-scope MCP registrations."""
from __future__ import annotations
from contextlib import contextmanager, nullcontext
import hashlib
import re
import stat
from .discovery import _owned, _plain
from .hosts import _place
from .notice_state import _try_lock
from .snapshot import _sync_dir

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import tempfile


@dataclass(frozen=True)
class Edit:
    path: Path
    before: bytes | None
    after: bytes
    host: str
    command: tuple[str, ...] = ()


def _parse_toml(text):
    try:
        import tomllib
    except ImportError:  # The offline 3.10 bootstrap includes pip with its TOML reader.
        try:
            import tomli as tomllib
        except ImportError:
            try:
                from pip._vendor import tomli as tomllib
            except ImportError:
                raise ValueError("reading Codex TOML needs Python 3.11+ or tomli on Python 3.10") from None
    return tomllib.loads(text)


def _verify_native(edit):
    """Run the host's registrar in an empty home. Publish only the configuration shown in the plan."""
    native_config = {"claude-code": ".claude.json", "gemini-cli": ".gemini/settings.json"}
    expected = json.loads(edit.after)["mcpServers"]["agent-huddle"]
    with tempfile.TemporaryDirectory(prefix="huddle-registrar-") as tmp:
        home = Path(tmp)
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if k in os.environ}
        for key in ("HOME", "USERPROFILE", "GEMINI_CLI_HOME", "TMPDIR", "TMP", "TEMP"):
            env[key] = tmp
        env.update(XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local" / "share"),
                   XDG_CACHE_HOME=str(home / ".cache"), XDG_STATE_HOME=str(home / ".local" / "state"),
                   DISABLE_TELEMETRY="1")
        try:
            result = subprocess.run(edit.command, cwd=home, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"{edit.host} registration command failed: {error}") from error
        if result.returncode:
            raise ValueError(f"{edit.host} registration command exited {result.returncode}")
        try:
            path = home / native_config[edit.host]
            generated = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["agent-huddle"]
        except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"{edit.host} registration did not produce a readable server entry") from error
        if generated != expected:
            raise ValueError(f"{edit.host} registration differs from the preview for {edit.path}")


def _file_hash(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def _setup_path(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"setup needs an absolute path without parent traversal: {path}")
    _plain(path)
    if os.name == "nt":
        for part in (*reversed(path.parents), path):
            try:
                attrs = part.lstat().st_file_attributes
            except FileNotFoundError:
                break
            if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f"setup refuses a redirected path: {part}")


def _private_state_entry(path):
    """Existing state belongs to this user and holds config bytes privately."""
    _setup_path(path)
    if os.name != "nt":
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"setup state must be private to the current user: {path}")


def _config_bytes(path, *, private=False):
    """Read one ordinary file and its mode, or return (None, None) at an unused name."""
    (_private_state_entry if private else _setup_path)(path)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None, None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"setup needs a regular file: {path}")
        return stream.read(), stat.S_IMODE(info.st_mode)


def _setup_dir(directory):
    _setup_path(directory)
    if not directory.is_dir():
        if directory.parent == directory:
            raise ValueError(f"setup directory has no existing root: {directory}")
        _setup_dir(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)


@contextmanager
def _setup_lock(state):
    _setup_dir(state)
    _owned(state.parent, "setup state parent")
    _private_state_entry(state)
    path = state / "setup.lock"
    _private_state_entry(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"setup lock must be a regular file: {path}")
        if not _try_lock(fd):
            raise ValueError("another setup operation is running; retry when it finishes")
        yield
    finally:
        os.close(fd)


def _setup_target(path, home, allowed_paths):
    # Only the caller knows the trusted CODEX_HOME and config home: never derive this set from the receipt.
    relocated = path.name == "config.toml" or path.parts[-2:] == ("agent-huddle", "machine.key")
    if path not in allowed_paths or (home not in path.parents and not relocated):
        raise ValueError(f"receipt or edit names a host config outside the allowed paths: {path}")
    _setup_path(path)


def _backup_name(path):
    return _file_hash(os.fsencode(path)) + ".before"


def read_receipt(state: Path) -> dict:
    """Read only. The receipt describes intended writes; a previous hash marks an interrupted apply."""
    _private_state_entry(state)
    data, _ = _config_bytes(state / "receipt.json", private=True)
    if data is None:
        return {"schema": 1, "files": {}, "policy": {}}
    try:
        receipt = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise ValueError(f"invalid setup receipt: {state / 'receipt.json'}") from error
    if (not isinstance(receipt, dict) or type(receipt.get("schema")) is not int or receipt["schema"] != 1
            or not isinstance(receipt.get("files"), dict) or not isinstance(receipt.get("policy"), dict)):
        raise ValueError("invalid setup receipt structure")
    for name, row in receipt["files"].items():
        path = Path(name)
        if (not path.is_absolute() or ".." in path.parts or str(path) != name or not isinstance(row, dict)
                or not {"before", "after", "backup", "backup_sha256", "mode", "host"} <= row.keys()
                or not isinstance(row["host"], str) or type(row["mode"]) is not int or not 0 <= row["mode"] <= 0o777
                or not isinstance(row["after"], str) or not re.fullmatch(r"[0-9a-f]{64}", row["after"])):
            raise ValueError("invalid file entry in setup receipt")
        for digest in (row["before"], row.get("previous")):
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise ValueError("invalid file digest in setup receipt")
        backup = row["backup"]
        if row["backup_sha256"] != row["before"] or (
            row["before"] is None and backup is not None or row["before"] is not None and (
                not isinstance(backup, str)
                or not re.fullmatch(r"backups-[a-zA-Z0-9_]+/" + re.escape(_backup_name(path)), backup)
            )
        ):
            raise ValueError("invalid backup reference in setup receipt")
    return receipt


def _setup_write(path, data, mode=0o600, *, missing=False, expected=None):
    """Publish a fully written, synced file. An initially unused config name must still be free."""
    _setup_dir(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".huddle-setup-")
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.chmod(staged, mode)
            os.fsync(stream.fileno())
        _setup_path(path)
        if missing:
            _place(staged, path)
        else:
            if expected is not None and _file_hash(_config_bytes(path)[0]) != expected:
                raise ValueError(f"config changed before setup could write it: {path}")
            os.replace(staged, path)
        _sync_dir(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def _save_setup_receipt(state, receipt):
    _setup_write(state / "receipt.json", (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode("utf-8"))


def _original_bytes(state, row):
    if row["backup"] is None:
        return None
    path = state / row["backup"]
    _private_state_entry(path.parent)
    data, _ = _config_bytes(path, private=True)
    if _file_hash(data) != row["backup_sha256"]:
        raise ValueError(f"setup backup is missing or changed: {path}")
    return data


def apply_edits(state: Path, edits: list, *, home: Path, allowed_paths: set[Path], policy: dict | None = None) -> dict:
    report = {"receipt": str(state / "receipt.json"), "applied": [], "unchanged": []}
    if not edits and not policy:
        return report
    with _setup_lock(state):
        receipt = read_receipt(state)
        rows = receipt["files"]
        for name, row in rows.items():
            _setup_target(Path(name), home, allowed_paths)
            _original_bytes(state, row)
        todo = []
        seen = set()
        for edit in edits:
            path = edit.path
            _setup_target(path, home, allowed_paths)
            if path in seen:
                raise ValueError(f"setup plan contains two edits for {path}")
            seen.add(path)
            current, mode = _config_bytes(path)
            old, new = _file_hash(current), _file_hash(edit.after)
            row = rows.get(str(path))
            if current == edit.after and (row["after"] == new if row else current == edit.before):
                report["unchanged"].append(str(path))
                continue
            # A newly generated key is intentionally never stored in the journal. A new process can
            # generate fresh bytes only while both the original and pending key names are still unused.
            fresh_key = (row and edit.host == row["host"] == "machine" and path.name == "machine.key"
                         and current is None and row["before"] is None and "previous" in row and row["previous"] is None)
            if current != edit.before or row and not (
                old == row["after"] or fresh_key or "previous" in row and old == row["previous"] and new == row["after"]
            ):
                raise ValueError(f"config changed since setup was planned or applied: {path}")
            if mode is not None and mode & ~0o777:
                raise ValueError(f"setup refuses special permission bits on {path}")
            todo.append((edit, old, mode))
        backups = None
        for edit, old, mode in todo:
            key = str(edit.path)
            if key not in rows:
                backup = None
                if edit.before is not None:
                    if backups is None:
                        backups = Path(tempfile.mkdtemp(dir=state, prefix="backups-"))
                    backup = backups / _backup_name(edit.path)
                    _setup_write(backup, edit.before)
                rows[key] = {"host": edit.host, "before": old, "mode": 0o600 if mode is None else mode,
                             "backup": backup.relative_to(state).as_posix() if backup else None, "backup_sha256": old}
            rows[key].update(previous=old, after=_file_hash(edit.after))
        # Publish the journal only after all backups are synced, and before touching any host config.
        if todo:
            _save_setup_receipt(state, receipt)
        for edit, old, mode in todo:
            _setup_write(edit.path, edit.after, 0o600 if mode is None else mode, missing=old is None, expected=old)
            report["applied"].append(str(edit.path))
        dirty = False
        for name in report["applied"] + report["unchanged"]:
            if name in rows and "previous" in rows[name]:
                del rows[name]["previous"]
                dirty = True
        if policy and any(receipt["policy"].get(key) != value for key, value in policy.items()):
            receipt["policy"].update(policy)
            dirty = True
        if dirty:
            _save_setup_receipt(state, receipt)
    return report


def undo_edits(state: Path, *, yes: bool, home: Path, allowed_paths: set[Path]) -> dict:
    report = {"receipt": str(state / "receipt.json"), "dry_run": not yes, "restored": [], "removed": [], "kept": []}
    if not read_receipt(state)["files"]:
        return report
    with _setup_lock(state) if yes else nullcontext():
        receipt = read_receipt(state)
        todo = []
        for name, row in receipt["files"].items():
            path = Path(name)
            _setup_target(path, home, allowed_paths)
            original = _original_bytes(state, row)
            current, _ = _config_bytes(path)
            digest = _file_hash(current)
            if digest == row["before"]:
                operation = None  # Already undone, or interrupted before the apply.
            elif digest != row["after"] and not ("previous" in row and digest == row["previous"]):
                report["kept"].append(name)
                continue
            else:
                operation = "removed" if original is None else "restored"
                report[operation].append(name)
            todo.append((path, operation, original, row["mode"], digest))
        if yes:
            for path, operation, original, mode, digest in todo:
                if _file_hash(_config_bytes(path)[0]) != digest:
                    raise ValueError(f"config changed before setup could undo it: {path}")
                if operation == "removed":
                    path.unlink()
                    _sync_dir(path.parent)
                elif operation == "restored":
                    _setup_write(path, original, mode, expected=digest)
                del receipt["files"][str(path)]
            if todo:
                _save_setup_receipt(state, receipt)
    return report

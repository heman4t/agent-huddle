"""Preview, verify and reverse the owner's user-scope MCP registrations.

Setup writes no automatic approval for Claude Code, Codex, Cursor or Antigravity. A server's name is visible to the
host but does not prove who registered the server, so no approval is keyed by it. Gemini CLI keeps its trust bound to
the registered server object, and --no-allow leaves it out. Codex can prompt under
approval_policy = "on-request". A call requiring interactive approval cannot proceed under approval_policy = "never".
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

from .discovery import _owned, _plain
from .hosts import _place
from .notice_state import _try_lock
from .snapshot import _sync_dir

_STAGED = ".huddle-setup-"


@dataclass(frozen=True)
class Edit:
    path: Path
    before: bytes | None
    after: bytes
    host: str
    command: tuple[str, ...] = ()


def _parse_toml(text, *, parse_float=float):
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
    return tomllib.loads(text, parse_float=parse_float)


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


class _LeaveAlone(ValueError):
    """A file setup must not replace. Undo keeps its row and undoes the others."""


def _one_link(path, links):
    """Replacing a hard-linked file would detach it from its other name, such as a dotfiles copy."""
    if links > 1:
        raise _LeaveAlone(f"setup refuses a hard-linked file: {path}. Replacing it would detach the other link; "
                          "make it a plain file, or edit it by hand.")


def _writable(path, mode):
    """Its owner made a read-only config so on purpose, and Windows cannot replace one."""
    if mode is not None and not mode & stat.S_IWUSR:
        raise _LeaveAlone(f"setup refuses a read-only file: {path}. Make it writable first, or edit it by hand.")


def _staged_twin(path, info, data, row):
    """The staged name a killed first install left as the file's second name, or None.

    A first install links its staged copy to the config's name and removes the staged name afterwards, so a kill in
    between leaves both. Only that case counts: the receipt row is a pending first install of exactly these bytes,
    and the one other name is a staged name beside the file."""
    if (info.st_nlink != 2 or not row or row["before"] is not None or "previous" not in row
            or row["previous"] is not None or _file_hash(data) != row["after"]):
        return None
    twins = [Path(entry.path) for entry in os.scandir(path.parent)
             if entry.name.startswith(_STAGED) and os.path.samestat(os.lstat(entry.path), info)]
    return twins[0] if len(twins) == 1 else None


def _read_config(path, *, private=False, row=None, recover=False):
    """Read one ordinary file: its bytes, mode and number of names, or (None, None, 0) at an unused name. The
    staged name a killed first install of `row` left does not count; `recover`, under the lock, removes that name."""
    (_private_state_entry if private else _setup_path)(path)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None, None, 0
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"setup needs a regular file: {path}")
        data = stream.read()
        twin = _staged_twin(path, info, data, row)
        if twin is not None and recover:
            twin.unlink()
            _sync_dir(path.parent)
        return data, stat.S_IMODE(info.st_mode), info.st_nlink - (twin is not None)


def _config_bytes(path, **options):
    """Read one ordinary file and its mode, or return (None, None) at an unused name. A second name is refused
    unless it is the staged name a killed first install of `row` left."""
    data, mode, links = _read_config(path, **options)
    _one_link(path, links)
    return data, mode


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
    candidates = [p for p in allowed_paths if p.name == path.name and
                  (home in p.parents or p.name == "config.toml" or p.parts[-2:] == ("agent-huddle", "machine.key"))]
    if candidates:
        _setup_path(path)
        for candidate in candidates:
            if str(path) == str(candidate):
                return candidate
        # Accept another spelling of this directory, even when the target file is missing. Comparing the
        # files themselves would also accept a hard link installed elsewhere. Check both paths for redirection.
        for candidate in candidates:
            try:
                _setup_path(candidate)
                if path.parent.samefile(candidate.parent):
                    return candidate
            except (FileNotFoundError, NotADirectoryError, ValueError):
                continue
    raise ValueError(f"receipt or edit names a host config outside the allowed paths: {path}")


def _receipt_names(files, home, allowed_paths):
    """Map today's trusted paths to the original receipt names, which also identify their backups.

    Also return the names that match no allowed path today, such as a row recorded under another CODEX_HOME.
    Those rows are left alone."""
    names, elsewhere = {}, []
    for name in files:
        try:
            target = _setup_target(Path(name), home, allowed_paths)
        except ValueError:
            elsewhere.append(name)
            continue
        if target in names:
            raise ValueError(f"multiple setup receipt entries identify the same config: {target}")
        names[target] = name
    return names, elsewhere


def _elsewhere_note(name):
    return (f"{name}: left unchanged; it is outside today's host config paths. If setup ran with another "
            "CODEX_HOME or config home, rerun with it set.")


def owned_setup_files(files, *, home, allowed_paths):
    """Look up existing receipt rows by the paths the current host plan will use."""
    return {target: files[name] for target, name in _receipt_names(files, home, allowed_paths)[0].items()}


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
        for digest in (row["before"], row.get("previous"), row.get("entry_sha256"), row.get("previous_entry_sha256")):
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise ValueError("invalid file digest in setup receipt")
        if "entry_only" in row and row["entry_only"] is not True:
            raise ValueError("invalid file entry in setup receipt")
        backup = row["backup"]
        if row["backup_sha256"] != row["before"] or (
            row["before"] is None and backup is not None or row["before"] is not None and (
                not isinstance(backup, str)
                or not re.fullmatch(r"backups-[a-zA-Z0-9_]+/" + re.escape(_backup_name(path)), backup)
            )
        ):
            raise ValueError("invalid backup reference in setup receipt")
        if "entry_sha256" in row and "previous" in row and row["previous"] == row["before"]:
            # Early schema-1 receipts left the previous entry implicit before the first publication.
            # Materialize its absence in memory so a retry can journal it even if unrelated host bytes change.
            row.setdefault("previous_entry_sha256", None)
    return receipt


def _setup_write(path, data, mode=0o600, *, missing=False, expected=None):
    """Publish a fully written, synced file. An initially unused config name must still be free."""
    _setup_dir(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=_STAGED)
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
        names = _receipt_names(rows, home, allowed_paths)[0]
        for row in rows.values():
            _original_bytes(state, row)
        todo = []
        planned_names = {}
        for edit in edits:
            path = edit.path
            target = _setup_target(path, home, allowed_paths)
            if target in planned_names:
                raise ValueError(f"setup plan contains two edits for {path}")
            key = names.get(target, str(target))
            planned_names[target] = key
            row = rows.get(key)
            current, mode, links = _read_config(path, row=row, recover=True)
            old, new = _file_hash(current), _file_hash(edit.after)
            if current == edit.after:
                published = row["after"] == new if row else current == edit.before
                if not published and row and "previous" in row and current == edit.before:
                    # The host may have saved other settings after publication but before we cleared the journal.
                    published = _entry_matches(row, edit.host, current, allow_previous=False)
                if published:
                    if edit.host not in _HOST_CLIENTS:
                        _one_link(path, links)
                    report["unchanged"].append(str(path))
                    continue
            _one_link(path, links)
            # A newly generated key is intentionally never stored in the journal. A new process can
            # generate fresh bytes only while both the original and pending key names are still unused.
            fresh_key = (row and edit.host == row["host"] == "machine" and path.name == "machine.key"
                         and current is None and row["before"] is None and "previous" in row and row["previous"] is None)
            exact = not row or (old == row["after"] or fresh_key
                                or "previous" in row and old == row["previous"] and new == row["after"])
            if current != edit.before or not exact and not _entry_matches(row, edit.host, current):
                raise ValueError(f"config changed since setup was planned or applied: {path}")
            if mode is not None and mode & ~0o777:
                raise ValueError(f"setup refuses special permission bits on {path}")
            _writable(path, mode)
            todo.append((edit, key, old, mode, exact))
        backups = None
        for edit, key, old, mode, exact in todo:
            if key not in rows:
                backup = None
                if edit.before is not None:
                    if backups is None:
                        backups = Path(tempfile.mkdtemp(dir=state, prefix="backups-"))
                    backup = backups / _backup_name(Path(key))
                    _setup_write(backup, edit.before)
                rows[key] = {"host": edit.host, "before": old, "mode": 0o600 if mode is None else mode,
                             "backup": backup.relative_to(state).as_posix() if backup else None, "backup_sha256": old}
            row = rows[key]
            if not exact:
                # The new bytes keep edits made by the host or the owner, so the backup no longer restores them.
                row["entry_only"] = True
            if edit.host in _HOST_CLIENTS:
                if "previous" not in row:
                    # The entry an unfinished write leaves in place, null before a first install. A retry keeps it:
                    # the file hash in `previous` moves when the host edits the file, the entry does not.
                    row["previous_entry_sha256"] = row.get("entry_sha256")
                if edit.host == "codex":
                    row["entry_sha256"] = _codex_fingerprint(_codex_block(edit.after.decode("utf-8")))
                else:
                    row["entry_sha256"] = _json_entry_hash(_formats_json(edit.after)["mcpServers"]["agent-huddle"])
            row.update(previous=old, after=_file_hash(edit.after))
        # Publish the journal only after all backups are synced, and before touching any host config.
        if todo:
            _save_setup_receipt(state, receipt)
        for edit, _, old, mode, _ in todo:
            _setup_write(edit.path, edit.after, 0o600 if mode is None else mode, missing=old is None, expected=old)
            report["applied"].append(str(edit.path))
        dirty = False
        for name in planned_names.values():
            if name in rows and "previous" in rows[name]:
                del rows[name]["previous"]
                rows[name].pop("previous_entry_sha256", None)
                dirty = True
        if policy and any(receipt["policy"].get(key) != value for key, value in policy.items()):
            receipt["policy"].update(policy)
            dirty = True
        if dirty:
            _save_setup_receipt(state, receipt)
    return report


def undo_edits(state: Path, *, yes: bool, home: Path, allowed_paths: set[Path]) -> dict:
    report = {"receipt": str(state / "receipt.json"), "dry_run": not yes,
              "restored": [], "removed": [], "unregistered": [], "already_absent": [], "kept": [], "notes": [],
              "receipt_found": True}
    if not read_receipt(state)["files"]:
        if not os.path.lexists(state / "receipt.json"):
            # A completed undo leaves an empty receipt. No receipt at all usually means another state directory.
            report["receipt_found"] = False
            report["notes"].append(f"no setup receipt at {state / 'receipt.json'}. If setup ran with another "
                                   "XDG_STATE_HOME (LOCALAPPDATA on Windows), rerun with it set.")
        return report
    with _setup_lock(state) if yes else nullcontext():
        receipt = read_receipt(state)
        todo = []
        rows = receipt["files"]
        names, elsewhere = _receipt_names(rows, home, allowed_paths)
        for name in elsewhere:
            report["kept"].append(name)
            report["notes"].append(_elsewhere_note(name))
        # The machine key comes last: a registration that stays still needs it.
        for name in sorted(names.values(), key=lambda name: rows[name]["host"] == "machine"):
            row = rows[name]
            path = Path(name)
            if row["host"] == "machine" and any(rows[kept]["host"] in _HOST_CLIENTS for kept in report["kept"]):
                report["kept"].append(name)
                report["notes"].append(f"{name}: kept while a registration remains.")
                continue
            original = _original_bytes(state, row)
            try:
                current, mode, links = _read_config(path, row=row, recover=yes)
                digest = _file_hash(current)
                if digest == row["before"]:
                    operation = "already_absent"  # Already undone, or interrupted before the apply.
                elif row.get("entry_only") or digest != row["after"] and not ("previous" in row and digest == row["previous"]):
                    operation, original = _undo_changed_entry(row, current, original)
                else:
                    operation = "removed" if original is None else "restored"
                if operation in ("removed", "restored", "unregistered"):
                    # Only a change needs a plain, writable file. A file undo leaves as it is may have other names.
                    _one_link(path, links)
                    _writable(path, mode)
            except _LeaveAlone as error:  # A read-only or hard-linked file: keep this row, undo the others.
                report["kept"].append(name)
                report["notes"].append(str(error))
                continue
            report[operation].append(name)
            if operation == "kept":
                continue
            todo.append((path, operation, original, mode if operation == "unregistered" else row["mode"], digest))
        if yes:
            for path, operation, original, mode, digest in todo:
                current = (_read_config(path) if operation == "already_absent" else _config_bytes(path))[0]
                if _file_hash(current) != digest:
                    raise ValueError(f"config changed before setup could undo it: {path}")
                if operation == "removed":
                    path.unlink()
                    _sync_dir(path.parent)
                elif operation in ("restored", "unregistered"):
                    _setup_write(path, original, mode, expected=digest)
                del receipt["files"][str(path)]
            if todo:
                _save_setup_receipt(state, receipt)
    return report


_HOST_CLIENTS = {"claude-code": ("claude",), "codex": ("codex",), "gemini-cli": ("gemini",),
                 "antigravity": ("agy", "antigravity"), "cursor": ("cursor", "cursor-agent")}
_ACTIVATION = {
    "claude-code": "Start a new Claude Code session in the project.",
    "codex": "Open a new Codex chat in the project.",
    "gemini-cli": "Start a new Gemini CLI session in the project and review any folder trust prompt.",
    "cursor": "Restart Cursor and open the project.",
    "antigravity": "Open a new Antigravity chat in the project.",
}
_CODEX_MARK = "# >>> agent-huddle setup"
_CODEX_END = "# <<< agent-huddle setup"


def _user_config_paths(home, codex_home):
    """Only these user-scope files may carry a managed registration."""
    return {"claude-code": (home / ".claude.json",),
            "gemini-cli": (home / ".gemini/settings.json",),
            "codex": (codex_home / "config.toml",),
            "cursor": (home / ".cursor/mcp.json",),
            "antigravity": (home / ".gemini/config/mcp_config.json", home / ".gemini/antigravity/mcp_config.json")}


def detected_hosts(home, codex_home):
    """Hosts with a user configuration, an identifiable data directory, or an installed application command."""
    markers = {"claude-code": (home / ".claude", home / ".claude.json"), "codex": (codex_home,),
               "gemini-cli": (home / ".gemini/settings.json", home / ".gemini/tmp"),
               "antigravity": (home / ".gemini/config/mcp_config.json", home / ".gemini/antigravity",
                               home / ".gemini/antigravity-cli"), "cursor": (home / ".cursor",)}
    return tuple(name for name, clients in _HOST_CLIENTS.items()
                 if any(p.exists() for p in markers[name]) or any(shutil.which(client) for client in clients))


def approval_policy(name, allow=True):
    """Describe the policy of a planned or verified registration, independent of the host's own consent UI."""
    if name == "gemini-cli":
        if allow:
            return ("gemini-cli: trust is bound to the registered server object; --no-allow leaves it out. A workspace "
                    "server of the same name replaces that object in Gemini CLI's settings merge.")
        return "gemini-cli: setup writes no automatic approval; Gemini CLI asks for tool consent itself."
    if name == "codex":
        return ('codex: setup writes no automatic approval. Codex can prompt under approval_policy = "on-request". '
                'A call requiring interactive approval cannot proceed under approval_policy = "never". Project settings can '
                "inherit a server's approval for another executable.")
    if name in ("claude-code", "cursor", "antigravity"):
        return (f"{name}: setup writes no automatic approval; approve the tools in the host. Persistent rules keyed "
                "only by server name can also authorize a project server with the same name.")
    raise ValueError(f"unknown setup host: {name}")


def _formats_read(path, root):
    """Read a plain config file below the chosen user root; a missing file is a normal first install."""
    relative = path.relative_to(root)
    current = root
    for part in ("", *relative.parts):
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(mode) or (not stat.S_ISREG(mode) if current == path else not stat.S_ISDIR(mode)):
            raise ValueError(f"inspect the nonstandard host configuration path: {current}")
    return path.read_bytes()


def _formats_json(data):
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError("duplicate JSON key")
            obj[key] = value
        return obj

    def constant(_):
        raise ValueError("non-finite JSON number")

    obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def _json_member(text, opening, name):
    """Value start and removal span of one member in an already validated, duplicate-free JSON object."""
    decoder = json.JSONDecoder()
    space = re.compile(r"[ \t\r\n]*").match
    pos = opening + 1
    while True:
        key, after_key = decoder.raw_decode(text, space(text, pos).end())
        colon = space(text, after_key).end()
        start = space(text, colon + 1).end()
        _, end = decoder.raw_decode(text, start)
        separator = space(text, end).end()
        if key == name:
            if text[separator] == ",":
                return start, pos, separator + 1
            return start, pos if pos == opening + 1 else pos - 1, end
        pos = separator + 1


def _json_entry_hash(entry):
    return _file_hash(json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _codex_block(text):
    # An editor may turn the file into CRLF or drop its final newline. Removal still checks the remaining TOML.
    if text.count(_CODEX_MARK) == 1 and text.count(_CODEX_END) == 1:
        block = re.search(r"^" + _CODEX_MARK + r"\r?\n.*?^" + _CODEX_END + r"(?:\r?\n|\Z)", text, re.M | re.S)
        if block is not None:
            return block
    raise ValueError("missing or conflicting Codex setup markers")


def _codex_fingerprint(block):
    """The block's digest as setup wrote it, with LF line ends and a final newline."""
    text = block[0].replace("\r\n", "\n")
    return _file_hash((text if text.endswith("\n") else text + "\n").encode())


def _entry_matches(row, host, data, *, allow_previous=True):
    """Other bytes changed, but our own entry is exactly as setup recorded it."""
    if row is None or host not in _HOST_CLIENTS or "entry_sha256" not in row:
        return False
    accepted = {row["entry_sha256"]}
    if allow_previous and "previous" in row and "previous_entry_sha256" in row:
        # An interrupted apply leaves the entry recorded before it: none (null) when it was the first install.
        accepted.add(row["previous_entry_sha256"])
    try:
        return _entry_removal(host, data, None)[0] in accepted
    except (ValueError, RecursionError):
        return False


def _undo_changed_entry(row, data, original):
    if row.get("entry_sha256") and row["host"] in _HOST_CLIENTS:
        try:
            entry, remainder = _entry_removal(row["host"], data, original)
        except (ValueError, RecursionError):
            pass  # A malformed, ambiguous or owner-edited registration stays untouched.
        else:
            if entry is None:
                return "already_absent", None
            if entry == row["entry_sha256"] or ("previous" in row and entry == row.get("previous_entry_sha256")):
                return "unregistered", remainder
    return "kept", None


def _entry_removal(host, data, original):
    """Return the installed entry's digest and the config bytes without it. None means it is already absent."""
    if data is None:
        return None, None
    if host == "codex":
        text = data.decode("utf-8")
        # A TOML NaN compares unequal to itself as a float. Keep numeric spelling and type during this comparison.
        def float_token(token):
            return (float, token)
        config = _parse_toml(text, parse_float=float_token)
        servers = config.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("invalid mcp_servers table")
        if "agent-huddle" not in servers and _CODEX_MARK not in text and _CODEX_END not in text:
            return None, None
        block = _codex_block(text)
        marked = _parse_toml(block[0]).get("mcp_servers", {})
        if (not isinstance(marked, dict) or "agent-huddle" not in servers
                or marked.get("agent-huddle") != servers["agent-huddle"]):
            raise ValueError("the Codex registration differs from the marked block")
        trimmed = text[:block.start()] + text[block.end():]
        after = _parse_toml(trimmed, parse_float=float_token)
        del servers["agent-huddle"]
        if not servers and "mcp_servers" not in after:
            config.pop("mcp_servers")
        if config != after:
            raise ValueError("removing the Codex block would change other settings")
        return _codex_fingerprint(block), trimmed.encode()

    config = _formats_json(data)
    servers = config.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("invalid mcpServers object")
    if "agent-huddle" not in servers:
        return None, None
    entry = servers["agent-huddle"]
    if not isinstance(entry, dict):
        raise ValueError("invalid server registration")
    # Ignore key ordering inside the owned entry. Splice its member out of the original text so unrelated
    # spacing, UTF-8 BOM, number spellings and other servers survive byte for byte.
    fingerprint = _json_entry_hash(entry)
    text = data.decode("utf-8")
    opening = text.index("{")
    container, start, end = _json_member(text, opening, "mcpServers")
    if len(servers) > 1 or original is not None and "mcpServers" in _formats_json(original):
        _, start, end = _json_member(text, container, "agent-huddle")
    return fingerprint, (text[:start] + text[end:]).encode("utf-8")


def _prior_runtime_entry(existing, desired, *, may_change_trust=False):
    """A receipt-owned stdio registration may move to the new interpreter; its other settings must match."""
    if not isinstance(existing, dict) or not isinstance(existing.get("command"), str):
        return False
    old = existing.copy()
    old["command"] = desired["command"]
    # Only an owned entry reaches this check. Permit changing precisely the managed wake switch.
    old_args, new_args = old.get("args"), desired["args"]
    if isinstance(old_args, list) and new_args[5:6] in (["codex"], ["claude-code"]):
        previous = old_args[:-1] if old_args[-1:] in (["--wake-on-request"], ["--wake"]) else old_args
        base = new_args[:-1] if new_args[-1:] == ["--wake-on-request"] else new_args
        if previous == base:
            old["args"] = new_args
    if may_change_trust:
        old.pop("trust", None)
        if "trust" in desired:
            old["trust"] = desired["trust"]
    return old == desired


def _json_server(path, before, entry, owned, *, may_change_trust=False):
    snippet = json.dumps({"mcpServers": {"agent-huddle": entry}}, ensure_ascii=False, indent=2)
    try:
        if before is None:
            return (snippet + "\n").encode("utf-8")
        obj = _formats_json(before)
        servers = obj.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("mcpServers must be an object")
        # Splice only our member. Re-serializing unrelated numbers can change their precision.
        bom = b"\xef\xbb\xbf" if before.startswith(b"\xef\xbb\xbf") else b""
        text = before[len(bom):].decode("utf-8")
        root = text.index("{")
        have_table = "mcpServers" in obj
        table = _json_member(text, root, "mcpServers")[0] if have_table else root
        value = json.dumps(entry, ensure_ascii=False)
        if "agent-huddle" in servers:
            if not owned:
                raise ValueError("an unowned agent-huddle registration already exists")
            existing = servers["agent-huddle"]
            if existing == entry:
                return before
            if not _prior_runtime_entry(existing, entry, may_change_trust=may_change_trust):
                raise ValueError("the existing server uses a different registration")
            start = _json_member(text, table, "agent-huddle")[0]
            _, end = json.JSONDecoder().raw_decode(text, start)
            text = text[:start] + value + text[end:]
        else:
            member = '"agent-huddle": ' + value
            if not have_table:
                member = '"mcpServers": {' + member + '}'
            if (servers if have_table else obj):
                member += ", "
            text = text[:table + 1] + member + text[table + 1:]
        return bom + text.encode("utf-8")
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{path}: {error}. For manual registration, merge this entry:\n{snippet}") from None


def _codex_server(path, before, entry, owned):
    # TOML basic strings share JSON's escapes. Literal non-ASCII avoids UTF-16 surrogate escape pairs.
    quoted = lambda value: json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    block = (f'{_CODEX_MARK}\n[mcp_servers.agent-huddle]\ncommand = {quoted(entry["command"])}\n'
             f'args = {quoted(entry["args"])}\n{_CODEX_END}\n')
    try:
        text = "" if before is None else before.decode("utf-8")
        data = _parse_toml(text)
        servers = data.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("mcp_servers must be a table")
        if "agent-huddle" in servers:
            existing = servers["agent-huddle"]
            if not owned or not _prior_runtime_entry(existing, entry):
                raise ValueError("agent-huddle table already exists")
            if existing == entry:
                return before
            # A verified owned block can be replaced in place. Removing it must preserve all other TOML meanings.
            _entry_removal("codex", before, None)
            old = _codex_block(text)
            after = text[:old.start()] + block + text[old.end():]
        else:
            if _CODEX_MARK in text or _CODEX_END in text:
                raise ValueError("an incomplete agent-huddle setup block exists")
            after = text + ("\n" if text and not text.endswith("\n") else "") + block
        if _parse_toml(after)["mcp_servers"]["agent-huddle"] != entry:
            raise ValueError("generated TOML registration did not round-trip")
        return after.encode("utf-8")
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{path}: {error}. For manual registration, review this block:\n{block}") from None


def _existing_named_grants(home, host):
    settings = {"claude-code": ((".claude/settings.json", "permissions"),),
                "cursor": ((".cursor/cli-config.json", "permissions"), (".cursor/permissions.json", "mcpAllowlist")),
                "antigravity": ((".gemini/antigravity-cli/settings.json", "permissions"),)}
    notes = []
    for relative, key in settings.get(host, ()):
        path = home / relative
        try:
            before = _formats_read(path, home)
            if before is None:
                continue
            rules = _formats_json(before).get(key, [])
            if key == "permissions" and isinstance(rules, dict):
                rules = rules.get("allow", [])
            if not isinstance(rules, list):
                raise ValueError("unrecognized permissions format")
        except (ValueError, OSError, RecursionError):
            notes.append(f"{host}: inspect existing tool permissions in {path} manually.")
            continue
        if any(isinstance(item, str) and ("agent-huddle" in item or item.lower() in (
                "*", "mcp__*", "mcp(*)", "mcp(*:*)", "mcp(*/*)")) for item in rules):
            notes.append(f"{host}: review the existing name-based permission in {path} before using project servers.")
    return notes


def make_plan(home, python, names, codex_home, owned, *, allow=False):
    """Compute user-scoped registration edits. Neither external programs nor filesystem writes are used here."""
    edits, notes, _ = _plan_registrations(home, python, names, codex_home, owned, allow=allow)
    return edits, notes


def _plan_registrations(home, python, names, codex_home, owned, *, allow, wake_on_request=None):
    if not home.is_absolute() or not codex_home.is_absolute() or not python.is_absolute():
        raise ValueError("home, Codex home and the adapter interpreter must be absolute paths")
    edits, notes, managed = [], [], set()
    selected = tuple(dict.fromkeys(names or detected_hosts(home, codex_home)))
    paths = _user_config_paths(home, codex_home)
    for host in selected:
        if host not in _HOST_CLIENTS:
            raise ValueError(f"unknown setup host: {host}")
        if host == "antigravity":
            candidates = paths[host]
            present = [p for p in candidates if os.path.lexists(p)]
            if len(present) != 1:
                notes.append("antigravity: global MCP path unknown. Inspect the MCP manager to identify "
                             + " or ".join(map(str, candidates)) + ".")
                continue
            path = present[0]
        else:
            path = paths[host][0]
        root = codex_home if host == "codex" else home
        before = _formats_read(path, root)
        recorded = owned.get(path)
        info = twin = None
        if before is not None:
            info = path.lstat()
            twin = _staged_twin(path, info, before, recorded)
            if twin is not None:
                notes.append(f"{host}: an interrupted setup left {twin} as a second name for {path}; --yes removes it.")
        digest = hashlib.sha256(before).hexdigest() if before is not None else None
        pending = recorded is not None and "previous" in recorded
        exact = recorded is None or digest == recorded["after"] or pending and digest == recorded["previous"]
        # Hosts rewrite their own config (Claude Code saves its state in ~/.claude.json). That is fine while
        # our entry is exactly as recorded.
        if not exact and not _entry_matches(recorded, host, before):
            raise ValueError(f"receipt-owned configuration changed: {path}. Inspect it before setup.")
        args = ["-I", "-m", "agent_huddle", "mcp", "--host", host]
        if host in ("codex", "claude-code"):
            enable = wake_on_request
            if enable is None and recorded and before:
                previous = _parsed_entry(path, before) or {}
                enable = previous.get("args") in (args + ["--wake-on-request"], args + ["--wake"])
            if enable:
                args.append("--wake-on-request")
        if host == "cursor":
            args.extend(["--workspace", "${workspaceFolder}"])
        entry = {"command": str(python), "args": args}
        command = ()
        if host in ("claude-code", "gemini-cli"):
            client = _HOST_CLIENTS[host][0]
            binary = shutil.which(client)
            if binary and not os.path.isabs(binary):
                raise ValueError(f"{host}: resolve {client} from an absolute PATH entry before setup")
            head = (binary or client, "mcp", "add", "-s", "user")
            if host == "claude-code":
                entry.update(type="stdio", env={})
                command = (*head, "agent-huddle", "--", str(python), *args)
            else:
                if allow:
                    head += ("--trust",)
                    entry["trust"] = True
                command = (*head, "agent-huddle", str(python), "--", *args)
            # A .cmd or .bat client runs through cmd.exe, which does not follow the quoting subprocess uses.
            if (Path(command[0]).suffix.lower() in (".bat", ".cmd")
                    and any(re.search(r'["%!^&|<>\r\n]', part) for part in command)):
                raise ValueError(f"{host}: {command[0]} is a batch file, and cmd.exe would misread a character in "
                                 f"{python}. Install under a path without \" % ! ^ & | < >, or register by hand.")
        if host == "codex":
            after = _codex_server(path, before, entry, recorded is not None)
        else:
            after = _json_server(path, before, entry, recorded is not None, may_change_trust=host == "gemini-cli")
        if pending and (hashlib.sha256(after).hexdigest() != recorded["after"] if exact
                        else _entry_removal(host, after, None)[0] != recorded["entry_sha256"]):
            raise ValueError(f"setup was interrupted for {path}. Repeat with the same settings to finish it.")
        if info is not None and after != before:
            # Only a write needs a plain, writable file. An entry already in place is reported as set up.
            if twin is None:
                _one_link(path, info.st_nlink)
            _writable(path, stat.S_IMODE(info.st_mode))
        if command and after != before and not binary:
            notes.append(f"{host}: {client} CLI unavailable. After installing it, review and run {shlex.join(command)}.")
            continue
        if after != before or pending:
            # The no-op completes a journal whose new bytes reached disk before the pending flag was cleared.
            edits.append(Edit(path, before, after, host, command if after != before else ()))
        managed.add(host)
        notes.append(approval_policy(host, allow))
        notes.extend(_existing_named_grants(home, host))
    return edits, notes, managed


_CHECK_PROJECT_FILES = {"claude-code": ".mcp.json", "codex": ".codex/config.toml", "cursor": ".cursor/mcp.json",
                        "gemini-cli": ".gemini/settings.json", "antigravity": ".agents/mcp_config.json"}
_CHECK_LIMIT = 1 << 20


def _check_entry(path, *, project=False):
    """Read only the registration's own scope. An unparseable file cannot prove the name is absent."""
    _setup_path(path)
    try:
        kind = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(kind):
        raise ValueError("configuration is not a regular file")
    with path.open("rb") as stream:
        data = stream.read(_CHECK_LIMIT + 1) if project else stream.read()
    if project and len(data) > _CHECK_LIMIT:
        raise ValueError("configuration exceeds 1 MiB")
    return _parsed_entry(path, data)


def _parsed_entry(path, data):
    parsed = _parse_toml(data.decode("utf-8")) if path.suffix == ".toml" else _formats_json(data)
    key = "mcp_servers" if path.suffix == ".toml" else "mcpServers"
    if not isinstance(parsed, dict) or not isinstance(parsed.get(key, {}), dict):
        raise ValueError("invalid server registration table")
    servers = parsed.get(key, {})
    if "agent-huddle" in servers and not isinstance(servers["agent-huddle"], dict):
        raise ValueError("invalid agent-huddle entry")
    return servers.get("agent-huddle")


def _claude_local_scope(home, directories):
    """Claude Code keeps local-scope servers in ~/.claude.json under projects[<directory>]. They win over user
    and project scope. An unreadable file cannot prove the name is absent."""
    path = home / ".claude.json"
    try:
        _setup_path(path)
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("configuration is not a regular file")
        except FileNotFoundError:
            return [], []
        projects = _formats_json(path.read_bytes()).get("projects", {})
        if not isinstance(projects, dict):
            raise ValueError("invalid projects object")
        found = []
        for directory in directories:
            # Claude Code on Windows may spell the key with forward slashes.
            for key in dict.fromkeys((str(directory), directory.as_posix())):
                scope = projects.get(key, {})
                servers = scope.get("mcpServers", {}) if isinstance(scope, dict) else None
                if not isinstance(servers, dict) or not isinstance(servers.get("agent-huddle", {}), dict):
                    raise ValueError("invalid local-scope server table")
                if "agent-huddle" in servers:
                    found.append(f"{path} (Claude Code local scope for {key})")
        return found, []
    except (OSError, ValueError, RecursionError):
        return [], [f"{path} (Claude Code local scope)"]


def _shadow_files(workspace, names, home, codex_home):
    workspace, cwd = workspace.resolve(strict=True), Path.cwd().resolve()
    start = cwd if cwd.is_relative_to(workspace) else workspace
    directories = [start, *start.parents]
    # A linked worktree has a .git file, an ordinary checkout a .git directory. A plain bound workspace can
    # supply its own boundary. With no marker, use only directories between start and the supplied workspace.
    root = next((part for part in directories if (part / ".git").exists()), None)
    if root is None:
        root = next((part for part in directories if (part / ".agent-huddle" / "team.json").is_file()), workspace)
    directories = directories[:directories.index(root) + 1]
    user = {os.path.normcase(os.path.realpath(p)) for paths in _user_config_paths(home, codex_home).values()
            for p in paths}
    shadowed, unexamined = [], []
    for directory in directories:
        for name in dict.fromkeys(names):
            relative = _CHECK_PROJECT_FILES.get(name)
            if not relative:
                continue
            path = directory / relative
            if os.path.normcase(os.path.realpath(path)) in user:
                continue  # The walk reached the home directory, where this is the user's own config.
            try:
                if path.parent != directory and path.parent.is_symlink():
                    raise ValueError("project config directory is a symlink")
                if _check_entry(path, project=True) is not None:
                    shadowed.append(path)
            except (OSError, ValueError, RecursionError):
                unexamined.append(path)
    if "claude-code" in names:
        local, uncertain = _claude_local_scope(home, directories)
        shadowed.extend(local)
        unexamined.extend(uncertain)
    return shadowed, unexamined


def find_shadows(workspace: Path, names: tuple, *, home: Path | None = None, codex_home: Path | None = None) -> list:
    """Project files and Claude Code local-scope entries with an agent-huddle registration. Fail closed when a
    file could not be inspected."""
    home = Path.home() if home is None else Path(home)
    codex_home = Path(codex_home or os.environ.get("CODEX_HOME") or home / ".codex")
    found, uncertain = _shadow_files(workspace, names, home, codex_home)
    if uncertain:
        raise ValueError("cannot check project MCP configuration: " + ", ".join(map(str, uncertain)))
    return found


class _CheckFailure(ValueError):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


async def _check_stdio(command, args, home, workspace, codex_home):
    """Speak MCP directly to the registered adapter, without a model, provider, or write tool."""
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
                                             "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME")
           if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(codex_home))
    proc = await asyncio.create_subprocess_exec(str(command), *args, cwd=workspace, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=_CHECK_LIMIT)
    initial_error = asyncio.create_task(proc.stderr.read(4096))

    async def write(message):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await proc.stdin.drain()

    async def request(idx, method, params):
        await write({"id": idx, "method": method, "params": params})
        for _ in range(64):
            raw = await proc.stdout.readline()
            if not raw:
                error = await initial_error
                if b"invalid choice: 'mcp'" in error:
                    raise _CheckFailure("unsupported_adapter", "installed runtime lacks the mcp subcommand")
                raise _CheckFailure("adapter_error", "adapter exited before replying")
            msg = json.loads(raw)
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise ValueError("invalid MCP response")
            if "method" in msg:
                if "id" in msg:
                    if msg["method"] == "roots/list":
                        await write({"id": msg["id"], "result": {"roots": [{"uri": workspace.as_uri()}]}})
                    elif msg["method"] == "ping":
                        await write({"id": msg["id"], "result": {}})
                    else:
                        await write({"id": msg["id"], "error": {"code": -32601, "message": "method unavailable"}})
                continue
            if type(msg.get("id")) is not int or msg["id"] != idx or not isinstance(msg.get("result"), dict):
                raise _CheckFailure("adapter_error", f"adapter did not return a valid response to {method}")
            return msg["result"]
        raise ValueError("too many MCP messages")

    async def probe():
        init = await request(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {"roots": {}},
                            "clientInfo": {"name": "agent-huddle-setup-check", "version": "1"}})
        if init.get("protocolVersion") not in ("2025-06-18", "2025-11-25"):
            raise _CheckFailure("unsupported_adapter", "adapter did not negotiate a supported MCP version")
        await write({"method": "notifications/initialized"})
        listing = await request(2, "tools/list", {})
        tool = next((t for t in listing.get("tools", []) if isinstance(t, dict) and t.get("name") == "huddle_info"), {})
        if tool.get("annotations", {}).get("readOnlyHint") is not True:
            raise _CheckFailure("unsupported_adapter", "adapter does not advertise read-only huddle_info")
        reply = await request(3, "tools/call", {"name": "huddle_info", "arguments": {}})
        if reply.get("isError", False) is not False:
            raise _CheckFailure("adapter_error", "huddle_info reported an error")
        info = reply.get("structuredContent")
        if info is None:
            contents = reply.get("content", [])
            payload = next((c["text"] for c in contents if isinstance(c, dict) and c.get("type") == "text"
                            and isinstance(c.get("text"), str)), "")
            info = json.loads(payload)
        if not isinstance(info, dict) or not isinstance(info.get("version"), str):
            raise _CheckFailure("adapter_error", "huddle_info returned an unrecognized result")
        return info["version"]

    try:
        return await asyncio.wait_for(probe(), timeout=6)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        proc.stdin.close()
        initial_error.cancel()
        await asyncio.gather(initial_error, return_exceptions=True)
        # Drain the pipes after termination: asyncio's wait can otherwise block on a full pipe.
        await asyncio.wait_for(proc.communicate(), timeout=2)


def _check_user_path(home, codex_home, name):
    candidates = _user_config_paths(home, codex_home).get(name)
    if not candidates:
        raise _CheckFailure("unsupported_host", "this host has no supported user registration")
    present = [path for path in candidates if os.path.lexists(path)]
    if len(present) > 1:
        raise _CheckFailure("ambiguous_config", "multiple user registration files exist for this host")
    return present[0] if present else candidates[0]


def check_setup(home: Path, workspace: Path, python: Path, names: tuple, codex_home: Path) -> dict:
    """Read registrations and verify the actual huddle_info call through an exact owner-configured stdio command."""
    found, uncertain = _shadow_files(workspace, names, home, codex_home)
    rows = []
    for name in names:
        row = {"host": name, "verification_level": "none"}
        try:
            path = _check_user_path(home, codex_home, name)
            row["config"] = str(path)
            entry = _check_entry(path)
            if entry is None:
                raise _CheckFailure("unconfigured", "no user-scope agent-huddle registration")
            args = ["-I", "-m", "agent_huddle", "mcp", "--host", name]
            if name in ("codex", "claude-code") and entry.get("args") == args + ["--wake-on-request"]:
                args.append("--wake-on-request")
                row["wake_on_request"] = True
            if name == "cursor":
                args += ["--workspace", "${workspaceFolder}"]
            if entry.get("command") == str(python) and isinstance(entry.get("args"), list) and \
                    "agent_huddle.mcp_server" in entry["args"]:
                raise _CheckFailure("legacy_registration", "legacy env-bound adapter registration")
            allowed = {"type", "command", "args", "env", "trust", "default_tools_approval_mode", "enabled"}
            if (not python.is_absolute() or entry.get("command") != str(python) or entry.get("args") != args
                    or entry.get("type", "stdio") != "stdio" or entry.get("env", {}) != {}
                    or entry.get("enabled", True) is not True or entry.keys() - allowed):
                raise _CheckFailure("foreign_registration", "registration differs from this installation's command")
            if name == "cursor":
                args[-1] = str(workspace.resolve(strict=True))
            try:
                version = asyncio.run(_check_stdio(python, args, home, workspace.resolve(strict=True), codex_home))
            except _CheckFailure:
                raise
            except (OSError, ValueError, TypeError, AttributeError, RecursionError, asyncio.TimeoutError):
                raise _CheckFailure("adapter_error", "registered stdio adapter unavailable or returned invalid MCP") from None
            row.update(status="verified", verification_level="registered_stdio", adapter_version=version,
                       detail="huddle_info replied over the registered adapter; host tool loading and approval unverified")
            if name == "gemini-cli":
                row["automatic_approval"] = entry.get("trust") is True
        except _CheckFailure as error:
            row.update(status=error.status, detail=str(error))
        except (ValueError, OSError, RecursionError):
            row.update(status="unreadable_config", detail="user configuration could not be read or parsed")
        rows.append(row)
    return {"ok": bool(rows) and all(row["status"] == "verified" for row in rows) and not (found or uncertain),
            "hosts": rows, "shadows": list(map(str, found)), "unexamined": list(map(str, uncertain)),
            "advisory": "Project registrations may override user registrations. Direct checks use only user registrations."}


def _machine_key(path, row, yes):
    """Keep an existing private identity. Generate a secret only when the owner applies the plan."""
    _setup_path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if row and ("previous" not in row or row["previous"] is not None):
            raise ValueError(f"recorded machine key is missing: {path}")
        return "create", Edit(path, None, os.urandom(32), "machine") if yes else None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 and not row or info.st_size != 32
            or os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError(f"inspect the machine key at {path}: expected 32 bytes in a private regular file")
    if row:
        # A second name is refused here too, unless it is the staged name a killed first install left.
        data, _ = _config_bytes(path, private=True, row=row)
        if _file_hash(data) != row["after"]:
            raise ValueError(f"recorded machine key changed: {path}")
        if "previous" in row:
            return "keep", Edit(path, data, data, "machine")
    return "keep", None


def _registration_preview(edit):
    """Show only the entry being added, including any server-local consent. Other config values stay private."""
    if edit.host == "codex":
        entry = _parse_toml(edit.after.decode("utf-8"))["mcp_servers"]["agent-huddle"]
    else:
        entry = _formats_json(edit.after)["mcpServers"]["agent-huddle"]
    return {"host": edit.host, "path": str(edit.path), "entry": entry, "command": list(edit.command),
            "before_sha256": _file_hash(edit.before), "after_sha256": _file_hash(edit.after)}


def preflight_setup(home: Path, workspace: Path, names=None, *, python=None, codex_home=None, state=None):
    """Check the setup paths and selected hosts without planning registrations or changing any state."""
    python = Path(python or sys.executable)  # Preserve the venv path even when its interpreter is a symlink.
    codex_home = Path(codex_home or os.environ.get("CODEX_HOME") or home / ".codex")
    if not all(p.is_absolute() for p in (home, workspace, python, codex_home)):
        raise ValueError("setup requires absolute home, workspace, interpreter and Codex home paths")
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    config = local if os.name == "nt" else Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_base = local if os.name == "nt" else Path(os.environ.get("XDG_STATE_HOME") or home / ".local" / "state")
    state = Path(state) if state is not None else state_base / "agent-huddle" / "setup"
    key = config / "agent-huddle" / "machine.key"
    _setup_path(state)
    _setup_path(key)
    names = tuple(dict.fromkeys(names)) if names is not None else detected_hosts(home, codex_home)
    for name in names:
        if name not in _HOST_CLIENTS:
            raise ValueError(f"unknown setup host: {name}")
    # The native clients allow alternate user directories. Never write a default file those clients ignore.
    if "claude-code" in names and os.environ.get("CLAUDE_CONFIG_DIR"):
        raise ValueError("setup does not manage a redirected CLAUDE_CONFIG_DIR")
    if "gemini-cli" in names and Path(os.environ.get("GEMINI_CLI_HOME") or home) != home:
        raise ValueError("setup does not manage a redirected GEMINI_CLI_HOME")
    return python, codex_home, state, key, names


def setup(home, workspace, names=None, *, yes=False, undo=False, check=False, allow=True,
          python=None, codex_home=None, state=None, wake_on_request=None):
    """One setup invocation. The caller prints this report and maps a false `ok` or a refused plan to exit 2."""
    if check and (yes or undo):
        raise ValueError("setup --check is a separate read-only operation")
    if undo and names:
        raise ValueError("setup --undo restores the recorded setup; omit host selection")
    if wake_on_request is not None and (undo or check or not names or set(names) - {"claude-code", "codex"}):
        raise ValueError("changing request wake requires --host claude-code or --host codex in a setup plan or apply")
    home, workspace = Path(home), Path(workspace)
    python, codex_home, state, key, names = preflight_setup(
        home, workspace, () if undo else names, python=python, codex_home=codex_home, state=state)
    paths = {p for candidates in _user_config_paths(home, codex_home).values() for p in candidates}
    paths.add(key)
    if undo:
        result = undo_edits(state, yes=yes, home=home, allowed_paths=paths)
        return {"operation": "undo", "applied": yes, "ok": result["receipt_found"] and not result["kept"], "result": result}
    if check:
        report = check_setup(home, workspace, python, names, codex_home)
        for row in report["hosts"]:
            row["approval_policy"] = (approval_policy(row["host"], row.get("automatic_approval", False))
                                      if row["status"] == "verified" else "Registration and approval unverified.")
        return {"operation": "check", "applied": False, **report}

    files = read_receipt(state)["files"]
    found, elsewhere = _receipt_names(files, home, paths)
    owned = {target: files[name] for target, name in found.items()}
    shadows, uncertain = _shadow_files(workspace, names, home, codex_home)
    edits, notes, refused, managed = [], [], set(), set()
    for name in names:
        # One host's refusal (a commented settings file, a foreign entry) leaves the other hosts to set up.
        try:
            host_edits, host_notes, host_managed = _plan_registrations(
                home, python, (name,), codex_home, owned, allow=allow, wake_on_request=wake_on_request)
        except (ValueError, OSError) as error:
            refused.add(name)
            notes.append(f"{name}: not set up. {error}")
            continue
        edits.extend(host_edits)
        notes.extend(host_notes)
        managed.update(host_managed)
    notes.extend(map(_elsewhere_note, elsewhere))
    key_action, key_edit = _machine_key(key, owned.get(key), yes)
    missing = [name for name in names if name not in managed]
    # A refused host keeps the policy recorded for its earlier registration, if any.
    policy = {name: approval_policy(name, allow) if name in managed else "No managed registration; no approval written."
              for name in names if name not in refused}
    report = {"operation": "apply" if yes else "plan", "applied": yes, "ok": not missing, "unconfigured": missing,
              "edits": [_registration_preview(edit) for edit in edits], "notes": notes, "policy": policy,
              "shadows": list(map(str, shadows)), "unexamined": list(map(str, uncertain)),
              "machine_key": {"path": str(key), "action": key_action}, "receipt": str(state / "receipt.json")}
    if yes:
        for edit in edits:
            if edit.command:
                _verify_native(edit)
        if key_edit:
            edits.append(key_edit)
        report["result"] = apply_edits(state, edits, home=home, allowed_paths=paths, policy=policy)
        report["activation"] = {name: _ACTIVATION[name] for name in names if name in managed}
    return report

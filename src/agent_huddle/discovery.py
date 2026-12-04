"""Local, read-only discovery of an explicitly bound workspace; no global registry."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys
import tempfile

from .channels import CHANNEL, MAX_NESTING, ProtocolError, SESSION, channel_seats, nesting, roster
from .cli import load_configuration, unique_object
from .diagnostics import doctor


_TEAM = Path(".agent-huddle", "team.json")
_KEYS = {"version", "root", "project", "default_channel", "aliases"}
_MAX_DESCRIPTOR = 64 * 1024
_MAX_ANCESTORS = 64
_MAX_POINTER = 4096
_MAX_CONFIG = 64 * 1024
_HEADER = re.compile(r'\[([A-Za-z0-9.-]+)(\s+"(?:[^"\\]|\\.)*")?\][ \t]*(?:[#;].*)?')
_BARE = re.compile(r"bare(?:[ \t]*=[ \t]*(true|yes|on|1|false|no|off|0))?[ \t]*(?:[#;].*)?", re.I | re.A)
# What os.link raises where the file system has no hard links. The same set as NO_HARD_LINKS in bootstrap.py, which
# explains each errno; keep the two copies identical (bootstrap cannot import this package).
_NO_HARD_LINKS = frozenset(getattr(errno, name) for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EMLINK", "ENOSYS")
                           if hasattr(errno, name))
# team.json is staged as .team.json.agent-huddle-XXXXXXXX.tmp, the name bootstrap's leftovers() lists after a killed
# run. The same string as STAGED in bootstrap.py; keep the two copies identical.
_STAGED = ".agent-huddle-"


class Unbound(ProtocolError):
    """discover() found no team descriptor at all, as opposed to one it refused."""


class RemoteBinding(ProtocolError):
    """The nearest workspace marker selects remote pairing; local discovery must stop here."""

    def __init__(self, path: Path):
        super().__init__(f"workspace has a remote binding at {path}")
        self.path = path


def _mode(path: Path, follow: bool = False) -> int:
    """lstat's (stat's when follow) st_mode, 0 when path is missing; every other OSError is raised.

    Never Path.exists/is_dir/is_file/is_symlink here: since Python 3.14 they answer False for any OSError, so an
    entry that cannot be examined would pass for a missing one and the walk would climb past it.
    """
    try:
        return (path.stat() if follow else path.lstat()).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return 0


def _plain(path: Path) -> Path:
    """Reject redirected path components. Allow only Darwin's stock temp/var aliases."""
    if str(path).startswith(("//", chr(92) * 2)):
        raise ProtocolError("network/UNC locations are not local workspace paths")
    path = path.expanduser().absolute()
    if ".." in path.parts:
        raise ProtocolError("parent traversal is not allowed in workspace or mailbox paths")
    # From the root down, so a symlink is refused before anything beneath it (a loop's ELOOP) is looked at.
    for part in (*reversed(path.parents), path):
        if stat.S_ISLNK(_mode(part)):
            native = {"/tmp": "/private/tmp", "/var": "/private/var"}.get(str(part))
            if sys.platform != "darwin" or native is None or os.path.realpath(part) != native:
                raise ProtocolError(f"symlink is not allowed in the team path: {part}")
    # Path.resolve() from Python 3.13; before it, resolve() raised RuntimeError for a symlink loop.
    return Path(os.path.realpath(path))


# Another local account can plant entries in a directory it owns or may write, such as /tmp.
# POSIX only: Windows keeps its earlier behaviour and skips these ownership and mode checks.
def _private_group() -> int | None:
    """The caller's user-private group: named for the caller, with no other members; None when shared."""
    import grp
    import pwd
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
        group = grp.getgrgid(os.getgid())
    except KeyError:
        return None
    if group.gr_name != user or any(member != user for member in group.gr_mem):
        return None
    return group.gr_gid


def _exclusive(status: os.stat_result) -> bool:
    """No other account may write: never others, and the group only when it is the caller's private group."""
    # Linux user-private groups (umask 002) leave every directory writable by a group holding only the caller.
    # A shared primary group such as macOS "staff" holds every local account, so its write bit never qualifies.
    if status.st_mode & stat.S_IWOTH:
        return False
    return not status.st_mode & stat.S_IWGRP or status.st_gid == _private_group()


def _owned(path: Path, name: str) -> Path:
    if os.name != "nt":
        status = path.stat()
        if status.st_uid != os.getuid():
            raise ProtocolError(f"{name} is not owned by the current user: {path}")
        if not _exclusive(status):
            raise ProtocolError(f"{name} is writable by another account: {path}")
    return path


def _private(directory: Path) -> bool:
    if os.name == "nt":
        return True
    status = directory.stat()
    return status.st_uid == os.getuid() and _exclusive(status)


def _scope(start: Path):
    here = _plain(start)
    if not stat.S_ISDIR(_mode(here)):
        raise ProtocolError("workspace must be an existing directory")
    try:  # by identity, as home may be spelled in another letter case on a case-insensitive disk
        home = os.stat(Path.home())
    except OSError:  # no home folder, so none to stop at
        home = None
    for index, directory in enumerate((here, *here.parents)):
        if directory == directory.parent or index == _MAX_ANCESTORS or (
                home is not None and os.path.samestat(os.stat(directory), home)):
            break
        # Never climb into a shared ancestor such as /tmp, where anyone may plant a descriptor.
        if index and not _private(directory):
            break
        # Never descend recursively. Any .git ends the walk; only discover() reads a gitfile, via linked_worktree().
        boundary = stat.S_IFMT(_mode(directory / ".git")) in (stat.S_IFLNK, stat.S_IFREG, stat.S_IFDIR)
        yield directory, boundary
        if boundary:
            break


def _line(path: Path, name: str, prefix: str = "") -> str:
    """The path in one of git's small pointer files, in its exact format: prefix, path, one optional newline."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ProtocolError(f"{name} is not a regular file: {path}")
    _owned(path, name)
    with path.open("rb") as inp:
        data = inp.read(_MAX_POINTER + 1)
    match = re.fullmatch(re.escape(prefix) + "([^\x00\r\n]+)\n?", os.fsdecode(data))
    if len(data) > _MAX_POINTER or match is None:
        raise ProtocolError(f"{name} is not one '{prefix}<path>' line of at most 4 KiB: {path}")
    return match.group(1)


def _follow(base: Path, raw: str) -> Path:
    """A git pointer, absolute or relative to base, that no symlink anywhere along the way redirects."""
    joined = base / raw
    target = _plain(Path(os.path.normpath(joined)))
    if Path(os.path.realpath(joined)) != target:
        raise ProtocolError(f"a symlink redirects {raw!r} from {base}")
    return target


def _names(base: Path, raw: str, expected: Path) -> bool:
    """Whether git's pointer raw, followed from base, names expected: its last name exactly, in the same folder by
    identity.

    A case-insensitive disk opens one folder under many spellings, so the folder's text cannot say it; the last name
    is what git writes (.git), and another spelling of it is no record git made. That name is read from the pointer,
    as realpath() on Windows spells it as the disk does."""
    path = _follow(base, raw)
    try:
        return (Path(os.path.normpath(base / raw)).name == expected.name
                and os.path.samestat(os.stat(path.parent), os.stat(expected.parent)))
    except (FileNotFoundError, NotADirectoryError):  # a folder that is not there is not expected's
        return False


def _not_bare(common: Path) -> None:
    """Refuse unless the repository's own config files set core.bare, and only ever to false; git is never run."""
    values = []
    for name in ("config", "config.worktree"):  # git reads config.worktree when extensions.worktreeConfig is set
        path = common / name
        if name == "config.worktree" and not _mode(path):
            continue
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ProtocolError(f"repository config is not a regular file: {path}")
        _owned(path, "repository config")
        with path.open("rb") as inp:
            data = inp.read(_MAX_CONFIG + 1)
        if len(data) > _MAX_CONFIG:
            raise ProtocolError(f"repository config exceeds 64 KiB: {path}")
        if data[:1] == b"\xef" and data[:3] != b"\xef\xbb\xbf":  # git skips a whole UTF-8 BOM and refuses part of one
            raise ProtocolError(f"repository config starts with part of a UTF-8 byte order mark: {path}")
        core = False
        # Git config is bytes, in any encoding: an undecodable byte (a Latin-1 user.name, say) stays one unmatched
        # character, and only ASCII can spell core.bare.
        for line in data.decode("utf-8-sig", "surrogateescape").split("\n"):
            line = line.strip(" \t\r")  # git's spaces; str.strip() would also drop \v, \f and Unicode spaces
            header = _HEADER.fullmatch(line) if line.startswith("[") else None
            # Continued lines, includes and anything else this reader cannot place could hide core.bare.
            if line.endswith("\\") or line.startswith("[") and (
                    header is None or header.group(1).lower() in ("include", "includeif")):
                raise ProtocolError(f"cannot read core.bare past {line!r} in {path}")
            if header is not None:
                core = header.group(1).lower() == "core" and header.group(2) is None
            elif core and re.match(r"bare(?![\w-])", line, re.I | re.A):
                match = _BARE.fullmatch(line)
                if match is None:
                    raise ProtocolError(f"core.bare is neither plainly true nor false in {path}: {line!r}")
                values.append((match.group(1) or "true").lower())
    if not values:
        raise ProtocolError(f"core.bare is not set in {common / 'config'}")
    if any(value in ("true", "yes", "on", "1") for value in values):
        raise ProtocolError(f"{common} belongs to a bare repository (core.bare)")


def linked_worktree(root: Path) -> tuple[Path, Path, Path] | None:
    """Read a linked git worktree's pointer to its main checkout without running git.

    Returns (worktree root, main checkout root, main checkout's .git directory) when root/.git is a
    gitfile, "gitdir: <path>" with the path absolute or relative to root, naming <main>/.git/worktrees/<name>
    whose commondir resolves to <main>/.git and whose gitdir backlink names root/.git again. Returns None
    when root/.git is missing or a directory. Raises ProtocolError for everything else: a submodule or any
    other layout, a bare repository (also one stored at <dir>/.git) or a repository config that does not
    plainly set core.bare to false, a commondir or backlink mismatch, a symlink anywhere in the chain, a
    file, the entry or the main checkout failing the ownership rule, or a missing, unreadable or malformed
    file. It reads only those three small files and the common directory's config (and config.worktree
    when present), and needs no team descriptor.
    """
    try:
        worktree = _plain(root)
        git = worktree / ".git"
        try:  # lstat: an .git that cannot be examined is refused below, never taken for a missing one
            if stat.S_ISDIR(git.lstat().st_mode):
                return None
        except (FileNotFoundError, NotADirectoryError):
            # Windows reports the .git below a symlink loop as missing, where POSIX raises ELOOP: a root that became a
            # symlink after _plain() looked is refused, never taken for a folder without a .git.
            try:
                redirected = stat.S_ISLNK(worktree.lstat().st_mode)
            except (FileNotFoundError, NotADirectoryError):  # no folder, so no .git either
                redirected = False
            if redirected:
                raise ProtocolError(f"symlink is not allowed in the team path: {worktree}") from None
            return None
        entry = _follow(worktree, _line(git, "gitfile", "gitdir: "))
        common = entry.parent.parent
        if entry.parent.name != "worktrees" or common.name != ".git":
            raise ProtocolError(f"{entry} is not <main>/.git/worktrees/<name>, such as a submodule's")
        main = _owned(common.parent, "main checkout")
        _owned(entry, "worktree entry")
        if not _names(entry, _line(entry / "commondir", "commondir"), common):
            raise ProtocolError(f"commondir does not name {common}")
        _not_bare(common)  # a bare repository stored at <dir>/.git has no main checkout at <dir>
        if not _names(entry, _line(entry / "gitdir", "gitdir backlink"), git):
            raise ProtocolError(f"gitdir backlink does not name {git}")
    except (OSError, ValueError) as error:
        raise ProtocolError(f"invalid linked worktree binding at {root}: {error}") from error
    return worktree, main, common


def worktree_holding(directory: Path, location: Path) -> Path | None:
    """The linked worktree of directory's own checkout that location lies in; None when it lies in no such worktree.

    Only a .git file naming <dir>/worktrees/<name>, where <dir> is this checkout's .git by identity, counts; that
    worktree must then pass every check of linked_worktree(), or this raises: also when its entry, or .git/worktrees/
    itself, is gone (pruned or moved). A place in another repository, or in none, is in no worktree of this one.
    A place that cannot be examined (a symlink loop, a folder that cannot be searched, an unreadable .git file or
    pointer) proves no worktree either: this only routes, and routing never refuses a join.
    """
    checkout = next((part for part in (directory, *directory.parents) if _mode(part / ".git")), None)
    where = Path(os.path.realpath(location.expanduser()))
    try:
        holder = next((part for part in (where, *where.parents) if _mode(part / ".git")), None)
        if checkout is None or holder is None or not stat.S_ISDIR(_mode(checkout / ".git")) \
                or not stat.S_ISREG(_mode(holder / ".git")):
            return None
        with (holder / ".git").open("rb") as inp:
            pointer = re.fullmatch("gitdir: ([^\x00\r\n]+)\n?", os.fsdecode(inp.read(_MAX_POINTER + 1)))
        if pointer is None:
            return None
        entry = Path(os.path.normpath(holder / pointer.group(1)))  # read as linked_worktree() reads it
        # By identity, as a case-insensitive disk opens one folder under many spellings, git's and the caller's among
        # them; and by the .git, which a stale registration keeps when its worktrees/ is gone.
        if entry.parent.name != "worktrees" or not os.path.samestat(os.stat(entry.parent.parent),
                                                                    os.stat(checkout / ".git")):
            return None
    except OSError:
        return None
    return linked_worktree(holder)[0]


def _file(path: Path, name: str, missing_ok: bool = False) -> Path:
    canonical = _plain(path)
    mode = _mode(canonical)
    if not stat.S_ISREG(mode) and not (missing_ok and not mode):
        raise ProtocolError(f"missing {name}: {path}; confirm the shared mailbox path")
    return canonical


def _read(team_file: Path) -> dict:
    _owned(_file(team_file, "team descriptor"), "team descriptor")
    with team_file.open("rb") as inp:
        data = inp.read(_MAX_DESCRIPTOR + 1)
    if len(data) > _MAX_DESCRIPTOR:
        raise ProtocolError("workspace descriptor exceeds 64 KiB")
    if nesting(data) > MAX_NESTING:
        raise ProtocolError("workspace descriptor is nested too deeply")
    try:  # Named, as a bind killed while it created team.json in place (no hard links) leaves part of one.
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    except ValueError as error:
        raise ProtocolError(f"invalid workspace team descriptor {team_file}: {error}") from error
    if not isinstance(obj, dict) or set(obj) != _KEYS or type(obj["version"]) != int or obj["version"] != 1:
        raise ProtocolError(f"invalid workspace team descriptor {team_file}: expected version 1 and its exact fields")
    return obj


def _portable(raw: str) -> bool:
    """Whether a relative mailbox root means the same location on every host."""
    # Never interpret ~ as a local user's home in a portable relative binding.
    # Windows drive-relative, rooted, and backslash traversal are not portable.
    windows = PureWindowsPath(raw)
    return not (raw.startswith("~") or "\\" in raw or windows.drive or windows.root or ".." in Path(raw).parts)


def _resolve(team_file: Path, obj: dict, store: bool = True) -> dict:
    workspace = team_file.parent.parent
    raw = obj["root"]
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ProtocolError("team descriptor needs a nonempty mailbox root")
    path = Path(raw)
    if not path.is_absolute():
        if not _portable(raw):
            raise ProtocolError("team descriptor has an unsafe relative mailbox root")
        root = _plain(workspace / path)
        if not root.is_relative_to(workspace):
            raise ProtocolError("relative team mailbox root escapes the workspace")
    else:
        root = _plain(path)
    _file(root / "config.json", "mailbox configuration")
    _file(root / "mailbox.sqlite3", "mailbox database", missing_ok=not store)
    _owned(root, "mailbox root")
    project = obj["project"]
    if not isinstance(project, str) or not SESSION.fullmatch(project):
        raise ProtocolError("invalid bound project name")
    agents = roster(load_configuration(root), project)
    raw_channel = obj["default_channel"]
    if raw_channel is not None:
        if not isinstance(raw_channel, str):
            raise ProtocolError("invalid default channel: expected a name or null")
        channel_seats(agents, raw_channel)
    aliases = obj["aliases"]
    if not isinstance(aliases, dict):
        raise ProtocolError("aliases must map exact host names to configured base agents")
    seen = set()
    for name, role in aliases.items():
        if (not isinstance(name, str) or not SESSION.fullmatch(name)
                or not isinstance(role, str) or role not in agents or role in seen):
            raise ProtocolError("invalid or duplicate alias target; use one distinct configured base role per alias")
        if name in agents and name != role:
            raise ProtocolError("alias shadows a configured base role")
        if name not in agents and any(name.startswith(a + "-") and CHANNEL.fullmatch(name[len(a) + 1:]) for a in agents):
            raise ProtocolError("alias shadows a channel seat")
        seen.add(role)
    return {"root": str(root), "project": project, "aliases": aliases,
            "default_channel": raw_channel, "team_file": str(team_file)}


def _check_remote(team_file: Path) -> None:
    remote = team_file.with_name("remote.json")
    if _mode(remote):
        if _mode(team_file):
            raise ProtocolError(f"workspace has both team.json and remote.json: {team_file.parent}")
        _file(remote, "remote workspace descriptor")
        raise RemoteBinding(remote)


def _marker(directory: Path) -> Path:
    team_file = directory / _TEAM
    marker = _mode(team_file.parent)
    if stat.S_ISLNK(marker) or stat.S_ISLNK(_mode(team_file)):
        raise ProtocolError(f"symlink team descriptor: {team_file}")
    if marker and not stat.S_ISDIR(marker):
        raise ProtocolError(f"workspace marker directory is not a directory: {team_file.parent}")
    if marker:
        _owned(team_file.parent, "workspace marker directory")
        _check_remote(team_file)
    return team_file


def discover(workspace: Path, *, store: bool = True, exact: bool = False) -> dict:
    """Stop at the closest descriptor even if broken; never silently pick a parent.

    store=False accepts a binding whose mailbox database does not exist yet, for a caller that only looks.
    exact=True reads only workspace's own descriptor, as a launcher must: it never climbs to an enclosing binding
    or uses a linked worktree's main checkout, so a launcher whose team.json is gone joins nothing."""
    start = None
    for directory, boundary in _scope(workspace):
        start = start or directory
        team_file = _marker(directory)
        if _mode(team_file):
            return _resolve(team_file, _read(team_file), store)
        if exact:  # the launcher beside it makes workspace_root() land that rebind here, not on an enclosing folder
            raise ProtocolError(f"missing team descriptor: {team_file}; only this workspace's own binding is used: "
                                "restore it if it was moved or deleted, or ask the owner to bind this folder again")
        # A fresh linked worktree lacks the untracked .agent-huddle/; without its own, use its main checkout's.
        linked = linked_worktree(directory) if boundary else None
        if linked is not None:
            # Walk the same subdirectory of the main checkout (its closest existing part) as discover() walks it there.
            # That walk ends at the main checkout's .git at the latest and follows no gitfile.
            mirror = linked[1] / start.relative_to(directory)
            while not stat.S_ISDIR(_mode(mirror, follow=True)):  # a symlink here is refused by _scope, as in main
                mirror = mirror.parent
            for candidate, _ in _scope(mirror):
                team_file = _marker(candidate)
                if _mode(team_file):
                    return {**_resolve(team_file, _read(team_file), store), "via_worktree": str(linked[0])}
    raise Unbound("no workspace team binding; ask the owner to run bind with the existing mailbox root and project")


def workspace_root(workspace: Path) -> Path:
    """Find the precise workspace directory where bind would register a team."""
    scope = list(_scope(workspace))
    if not scope:
        raise ProtocolError("bind must target a project directory, not a home or filesystem root")
    # Existing nested workspace registration takes precedence over an enclosing repository.
    directory = scope[0][0]
    for candidate, git_boundary in scope:
        marker = candidate / _TEAM
        folder = _mode(marker.parent)
        if stat.S_ISLNK(folder) or stat.S_ISLNK(_mode(marker)):
            raise ProtocolError(f"symlink team descriptor: {marker}")
        # The launcher an earlier bind left marks its folder even with team.json gone, so the rebind its stop asks
        # for lands here rather than on an enclosing binding or repository.
        launcher = stat.S_ISDIR(folder) and stat.S_ISREG(_mode(marker.parent / "join.py"))
        if launcher:
            _owned(marker.parent, "workspace marker directory")
        if _mode(marker) or _mode(marker.with_name("remote.json")) or launcher or git_boundary:
            directory = candidate
            break
    return directory


@contextmanager
def binding_lock(directory: Path):
    """Serialize publication of team.json and remote.json without leaving a file in an idle workspace."""
    directory.mkdir(mode=0o700, exist_ok=True)
    _owned(_plain(directory), "workspace marker directory")
    if os.name == "nt":
        # Exclusive creation grants one publisher entry. Windows removes this name when its sole handle closes,
        # including on process exit. Never open or remove an existing file under this name.
        import time
        lock = directory / ".agent-huddle-binding.lock"
        deadline = time.monotonic() + 5
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY, 0o600)
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise ProtocolError(f"workspace binding is busy at {lock}; retry when the binder finishes") from None
                time.sleep(0.02)
    else:
        import fcntl
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if os.name != "nt":
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def bind(workspace: Path, root: Path, project: str, default_channel: str | None, aliases: dict[str, str]) -> dict:
    """Publish a complete descriptor once (without hard links, one a killed run or a failed write may leave partial);
    concurrent binders cannot overwrite it."""
    directory = workspace_root(workspace)
    team_file = directory / _TEAM
    _check_remote(team_file)
    if not _mode(team_file) and stat.S_ISREG(_mode(directory / ".git")):
        # With no marker of its own a linked checkout may already use its main checkout's remote binding.
        try:
            discover(workspace, store=False)
        except Unbound:
            pass
    actual = _plain(root)
    stored = actual.relative_to(directory).as_posix() if actual.is_relative_to(directory) else str(actual)
    if not Path(stored).is_absolute() and not _portable(stored):
        stored = str(actual)  # A name such as ~mail is valid here but not as a portable relative root.
    obj = {"version": 1, "root": stored, "project": project,
           "default_channel": default_channel, "aliases": aliases}
    resolved = _resolve(team_file, obj)
    doctor(actual)
    payload = (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode()
    if len(payload) > _MAX_DESCRIPTOR:
        raise ProtocolError("workspace descriptor exceeds 64 KiB")
    with binding_lock(team_file.parent):
        _check_remote(team_file)  # A remote bind may have completed since our preflight.
        return _publish_binding(team_file, resolved, payload)


def _publish_binding(team_file, resolved, payload):
    def existing():
        if _resolve(team_file, _read(team_file)) != resolved:
            raise ProtocolError("a different team binding already exists here; refusing to overwrite it")
        return resolved
    if _mode(team_file):
        return existing()
    # mkstemp: 0600, O_BINARY on Windows. Only this run's own staged name is removed below.
    fd, name = tempfile.mkstemp(dir=team_file.parent, prefix=f".{team_file.name}{_STAGED}", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        try:  # os.link, or os.rename on Windows, as bootstrap's publish_new(): neither ever replaces a file.
            (os.rename if os.name == "nt" else os.link)(name, team_file)
            return resolved
        except FileExistsError:
            return existing()
        except OSError as error:
            if os.name == "nt" or error.errno not in _NO_HARD_LINKS:
                raise
    finally:
        Path(name).unlink(missing_ok=True)
    # No hard links (some network shares, FAT, exFAT): create it exclusively, never over a file. A run killed while it
    # writes, or a write that fails (a full disk, EIO), leaves part of one, which the next discover() or bind() reports
    # as an invalid descriptor by its path.
    try:
        fd = os.open(team_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        return existing()
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
    except OSError as error:
        # Closed and left there, never removed: an editor may replace the name, or write into the file, after any
        # check this run could make. So it is named, worded as bootstrap's publish_new() words its own files.
        raise ProtocolError(f"{team_file} was created but not completely written ({error}); inspect it, delete it "
                            "if it is only the partial generated file, then bind again") from error
    return resolved

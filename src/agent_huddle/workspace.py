"""Where an adapter's chat works, and which project that is.

The host's own signals come first, in this order, and the first usable one decides:
1. "roots": the MCP roots the client lists (file: URIs; the first usable one);
2. "claude_project_dir": CLAUDE_PROJECT_DIR;
3. "cursor_workspace": the adapter's --workspace argument, only when the host expanded it (no "${" left);
4. "cwd": the adapter's working directory.
A signal is usable when it is an absolute path to an existing directory that is neither the home folder nor a
filesystem root. Only when no host signal is usable does a path the model supplies count ("model"), and only when it
is absolute and inside a bound checkout. A local or remote marker takes precedence, including one inherited
from a linked worktree's main checkout. For an unbound host-supplied checkout, a single saved pairing that
grants its git origin can select the project. A WorkspacePin keeps the first local mailbox or hub and project.

The origin is read from the repository's common config, through a linked worktree's commondir, without running git.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .channels import ProtocolError
from .discovery import _HEADER, _MAX_CONFIG, RemoteBinding, Unbound, _owned, _scope, discover, linked_worktree
from .foundation import brief_directory

_SCP = re.compile(r"(?:[^@/:]+@)?([^/:]+):(.*)\Z")  # git@host:team/repo.git
_KEY = re.compile(r"([A-Za-z][A-Za-z0-9-]*)[ \t]*(?:=[ \t]*(.*))?\Z")
_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}
_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}  # each scheme's default port


def normal_origin(url: str) -> str | None:
    """host/path of a remote URL, so every spelling of one repository matches: the scheme, user, password, the
    scheme's default port, the host's letter case, surrounding slashes and a trailing .git are dropped. Another port
    stays (host:port/path), as it names another server. None for a local path or a port that is not a number."""
    url = url.strip()
    port = None
    if "://" in url:
        parts = urlsplit(url)
        host, path = parts.hostname, parts.path
        try:
            port = parts.port
        except ValueError:
            return None
        if port == _PORTS.get(parts.scheme.lower()):
            port = None
    else:
        match = _SCP.fullmatch(url)
        if match is None:
            return None
        host, path = match.group(1), match.group(2)
    if not host or len(host) == 1:  # a one-letter "host" is a Windows drive: C:/path
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    if port is not None:
        host = f"{host}:{port}"
    return f"{host.lower()}/{path}" if path else None


def _value(raw: str, path: Path) -> str:
    """A git config value: quotes removed, escapes applied, ended by an unquoted # or ;."""
    out, quoted, escaped = [], False, False
    for char in raw:
        if escaped:
            if char not in _ESCAPES:
                raise ProtocolError(f"cannot read the origin: unknown escape in {path}")
            out.append(_ESCAPES[char])
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char in "#;" and not quoted:
            break
        else:
            out.append(char)
    if quoted or escaped:
        raise ProtocolError(f"cannot read the origin: unterminated value in {path}")
    return "".join(out).strip(" \t")


def _origin_url(config: Path) -> str | None:
    """The first url of [remote "origin"] in one repository config file; None when it sets none."""
    if not stat.S_ISREG(config.lstat().st_mode):
        raise ProtocolError(f"repository config is not a regular file: {config}")
    _owned(config, "repository config")
    with config.open("rb") as inp:
        data = inp.read(_MAX_CONFIG + 1)
    if len(data) > _MAX_CONFIG:
        raise ProtocolError(f"repository config exceeds 64 KiB: {config}")
    section = None
    # As discovery reads core.bare: bytes in any encoding, and git's own spaces only.
    for line in data.decode("utf-8-sig", "surrogateescape").split("\n"):
        line = line.strip(" \t\r")
        if not line or line[0] in "#;":
            continue
        if line.endswith("\\"):
            raise ProtocolError(f"cannot read the origin past a continued line in {config}")
        if line.startswith("["):
            header = _HEADER.fullmatch(line)
            if header is None or header.group(1).lower() in ("include", "includeif"):
                raise ProtocolError(f"cannot read the origin past {line!r} in {config}")
            name, sub = header.group(1), header.group(2)
            if sub is not None:  # [remote "origin"]: the subsection is case-sensitive
                section = (name.lower(), _value(sub.strip(), config))
            elif "." in name:  # the old [remote.origin] form, whose subsection git folds to lower case
                base, _, rest = name.partition(".")
                section = (base.lower(), rest.lower())
            else:
                section = (name.lower(), None)
        elif section == ("remote", "origin"):
            entry = _KEY.fullmatch(line)
            if entry is None:
                raise ProtocolError(f"cannot read the origin past {line!r} in {config}")
            if entry.group(1).lower() == "url" and entry.group(2) is not None:
                return _value(entry.group(2), config)  # git fetches from the first url
    return None


def _checkout(location: Path) -> Path | None:
    return next((directory for directory, boundary in _scope(location) if boundary), None)


def git_origin(location: Path) -> str | None:
    """The normalized origin of the checkout holding location; None outside a checkout or without an origin.

    A linked worktree reads its main repository's config through commondir, so every worktree of one repository
    has the same origin. git is never run."""
    directory = _checkout(Path(location))
    if directory is None:
        return None
    linked = linked_worktree(directory)
    url = _origin_url((linked[2] if linked is not None else directory / ".git") / "config")
    return None if url is None else normal_origin(url)


def _root_path(uri: object) -> Path | None:
    if not isinstance(uri, str):
        return None
    parts = urlsplit(uri)
    if parts.scheme != "file" or parts.netloc not in ("", "localhost") or parts.query or parts.fragment:
        return None
    return Path(url2pathname(parts.path))


def _same_folder(root: str | None, pinned: str | None) -> bool:
    """Whether two mailbox roots are one folder: compared on disk, as a case-insensitive one spells it two ways."""
    if root is None or pinned is None:
        return root == pinned
    try:
        return os.path.samefile(root, pinned)
    except OSError:  # one of them is gone
        return False


class WorkspacePin:
    """One chat's workspace resolution, pinned to the first project it finds.

    paired_lookup, when given, maps a normalized git origin to the name of a paired project, or None."""

    def __init__(self, *, home: Path | None = None, paired_lookup: Callable[[str], str | None] | None = None):
        try:  # compared by identity, as home may be spelled in another letter case on a case-insensitive disk
            self._home = os.stat(Path.home() if home is None else home)
        except OSError:  # no home folder, so none to skip
            self._home = None
        self._pairing_home = home
        self._paired = paired_lookup
        self._pin: tuple | None = None

    def _usable(self, value: object) -> Path | None:
        """A host signal's directory, or None when it gives no usable place."""
        if not isinstance(value, (str, Path)):
            return None
        text = str(value)
        if "${" in text or "\x00" in text or not Path(text).is_absolute():
            return None
        try:
            status = os.stat(text)
        except OSError:
            return None
        real = Path(os.path.realpath(text))
        if (not stat.S_ISDIR(status.st_mode) or real == real.parent
                or self._home is not None and os.path.samestat(status, self._home)):
            return None
        return Path(text)

    def _locate(self, place: Path, *, allow_origin: bool) -> dict:
        try:
            registration = discover(place)
        except RemoteBinding as marker:
            from .clientconf import paired_marker_project
            hub, project = paired_marker_project(marker.path, home=self._pairing_home)
            # Walk only this checkout. If its Git boundary comes first, discovery inherited the main marker.
            for directory, boundary in _scope(place):
                if directory.samefile(marker.path.parent.parent):
                    break
                if boundary:
                    directory = brief_directory({"team_file": marker.path, "via_worktree": directory})
                    break
            else:
                raise ProtocolError("remote workspace binding changed during discovery")
        except Unbound:
            directory = _checkout(place) if allow_origin else None
            if directory is None:
                raise
            if self._paired is not None:
                origin = git_origin(directory)
                project = self._paired(origin) if origin is not None else None
                if project is None:
                    raise
                return {"binding": "paired", "registration": None, "project": project}
            from .clientconf import pairing_for_checkout
            paired = pairing_for_checkout(directory, home=self._pairing_home)
            if paired is None:
                raise
            hub, project = paired
        else:
            return {"binding": "team", "registration": registration, "project": registration["project"]}
        return {"binding": "paired", "registration": None, "project": project, "remote_hub_id": hub,
                "brief_directory": str(directory)}

    def resolve(self, *, roots: Iterable[str] = (), claude_project_dir: str | None = None,
                cursor_workspace: str | None = None, cwd: Path | str | None = None,
                workspace: str | None = None) -> dict:
        """The chat's place and project: workspace, workspace_source, project, binding ("team" or "paired") and
        the team registration (None for a paired project). workspace is the path the model supplied, if any."""
        signals = [*(("roots", _root_path(uri)) for uri in roots), ("claude_project_dir", claude_project_dir),
                   ("cursor_workspace", cursor_workspace), ("cwd", cwd)]
        for source, value in signals:
            place = self._usable(value)
            if place is not None:
                break
        else:
            if not isinstance(workspace, str) or not workspace or "\x00" in workspace:
                raise ProtocolError("no usable workspace: the host names none (or only the home folder or a "
                                    "filesystem root); pass workspace, the absolute path of a bound checkout")
            place, source = Path(workspace), "model"
            if not place.is_absolute() or not os.path.isdir(place):
                raise ProtocolError(f"workspace must be the absolute path of an existing directory: {workspace}")
        try:
            located = self._locate(place, allow_origin=source != "model")
        except Unbound as error:
            raise ProtocolError(f"{place} (from {source}): {error}") from None
        except ProtocolError:
            raise
        except ValueError as error:
            raise ProtocolError(str(error)) from None
        registration = located["registration"]
        pin = (located["project"], located["binding"], located.get("remote_hub_id"),
               None if registration is None else registration["root"])
        if self._pin is None:
            self._pin = pin
        elif pin[:3] != self._pin[:3] or not _same_folder(pin[3], self._pin[3]):
            raise ProtocolError(f"this chat stays with its first project, {self._pin[0]}; {place} (from {source}) "
                                "belongs to another project or mailbox. Start a new chat to work there")
        return {"workspace": os.path.realpath(place), "workspace_source": source, **located}

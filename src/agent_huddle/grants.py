"""The hub's private pairing store. Every use of an invite is a single SQLite transaction."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time

from . import pairing
from .channels import CHANNEL
from .cli import ID_PATTERN
from .netapi import MAX_FRAME, WireError
from .workspace import normal_origin


_APPLICATION_ID = 0x41484E31  # AHN1, distinct from a mailbox or another application's store
_BUSY_SECONDS = 1.0
_MAX_INVITES = 64
_ID_BYTES = 16
_SECRET_BYTES = 32


def _private(path: Path, *, directory=False):
    info = path.lstat()
    right_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if (not right_type or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError("the pairing store requires a private directory and private regular files")


def _strings(values, label):
    if (not isinstance(values, (list, tuple))
            or any(not isinstance(value, str) or not value or not value.isprintable() for value in values)
            or len(set(values)) != len(values)):
        raise ValueError(f"{label} must be a list of distinct non-empty strings")
    return list(values)


def _repo_id(value: str) -> str:
    """A canonical host[:port]/path, preserving the repository path's case and an explicit port."""
    authority, slash, path = value.partition("/")
    if not slash or not path or not authority or len(authority) == 1 or any(c in value for c in "\\?#"):
        raise ValueError("invalid repository id")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("invalid repository id")
    if authority.count(":") > 1:
        # workspace.normal_origin strips URI brackets. Keep that identity verbatim, including any nondefault port.
        try:
            ipaddress.IPv6Address(authority)
        except ValueError:
            host, _, port = authority.rpartition(":")
            ipaddress.IPv6Address(host)
            if not (port.isascii() and port.isdecimal() and len(port) <= 5 and 0 < int(port) <= 65535):
                raise ValueError("invalid repository id") from None
        if authority.lower() != authority:
            raise ValueError("invalid repository id")
    elif ":" not in authority:
        pairing.parse_address(authority + ":1")
    else:
        pairing.parse_address(authority)
    return value


def _owner_repo_id(value: str) -> str:
    """An invite may also take a git remote URL or an scp-style remote."""
    authority, _, path = value.partition("/")
    # A normalized id already includes its explicit port and has no scheme from which to infer a default.
    host, colon, port = authority.partition(":")
    if ("://" not in value and "@" not in authority and (not colon or port.isdecimal() or authority.count(":") > 1)
            and (not colon or len(host) > 1)):
        return _repo_id(authority.lower() + "/" + path)
    if value.startswith(("https://", "http://", "ssh://", "git://")) or ("://" not in value and ":" in value):
        try:
            normalized = normal_origin(value)
        except ValueError:
            normalized = None
        if normalized is not None:
            return _repo_id(normalized)
    raise ValueError("invalid repository id")


def grant_fields(*, project, roles, channels, aliases, default_channel, repo_ids, send_allowed, addresses) -> dict:
    """Validate the public grant shared by the owner's invite and the joiner's pairing reply."""
    if not isinstance(project, str) or not ID_PATTERN.fullmatch(project):
        raise ValueError("invalid project")
    roles = _strings(roles, "roles")
    if not roles or any(not ID_PATTERN.fullmatch(role) for role in roles):
        raise ValueError("invalid granted roles")
    if channels is not None:  # None includes future channels; an empty list grants none.
        channels = _strings(channels, "channels")
        if any(not CHANNEL.fullmatch(channel) for channel in channels):
            raise ValueError("invalid granted channels")
    if default_channel is not None and (not isinstance(default_channel, str) or not CHANNEL.fullmatch(default_channel)
                                        or channels is not None and default_channel not in channels):
        raise ValueError("default channel must be a granted channel")
    if (not isinstance(aliases, dict)
            or any(not isinstance(key, str) or not ID_PATTERN.fullmatch(key)
                   or not isinstance(role, str) or role not in roles for key, role in aliases.items())):
        raise ValueError("invalid grant aliases")
    if type(send_allowed) is not bool:
        raise ValueError("send_allowed must be a boolean")
    repo_ids, addresses = _strings(repo_ids, "repo_ids"), _strings(addresses, "addresses")
    for repo_id in repo_ids:
        _repo_id(repo_id)
    if not 0 < len(addresses) <= pairing.MAX_ADDRESSES:
        raise ValueError("a grant must advertise one to eight addresses")
    for address in addresses:
        pairing.parse_address(address)
    return dict(project=project, roles=roles, channels=channels, aliases=dict(aliases), default_channel=default_channel,
                repo_ids=repo_ids, send_allowed=send_allowed, addresses=addresses)


class PairingStore:
    def __init__(self, path: Path):
        self.path = Path(path).absolute()

    def _files(self):
        _private(self.path.parent, directory=True)
        _private(self.path)
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                _private(Path(str(self.path) + suffix))
            except FileNotFoundError:
                pass

    def initialize(self):
        """Create the private store explicitly, or check an existing store and retain its hub identity."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(self.path.parent, directory=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._connection(initializing=True) as db:
            application_id, = db.execute("PRAGMA application_id").fetchone()
            if application_id == _APPLICATION_ID:
                if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                    raise ValueError("unsupported pairing store version")
                if db.execute("SELECT hub_id FROM hub WHERE singleton=1").fetchone() is None:
                    raise WireError(500, "pairing store failure")
                db.execute("SELECT invite_key, expires, name, grant_json, from_cidr FROM invites LIMIT 0")
                db.execute("SELECT machine_id, name, project, secret_hash, grant_json, from_cidr FROM machines LIMIT 0")
                return
            if (application_id or db.execute("PRAGMA user_version").fetchone()[0]
                    or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()):
                raise ValueError("expected an empty file or an existing pairing store")
            db.execute("CREATE TABLE hub(singleton INTEGER PRIMARY KEY CHECK(singleton=1), hub_id TEXT NOT NULL)")
            db.execute("INSERT INTO hub VALUES(1, ?)", (secrets.token_hex(_ID_BYTES),))
            db.execute("CREATE TABLE invites(invite_key BLOB PRIMARY KEY NOT NULL, expires REAL NOT NULL, "
                       "name TEXT NOT NULL, grant_json TEXT NOT NULL, from_cidr TEXT)")
            db.execute("CREATE TABLE machines(machine_id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, "
                       "project TEXT NOT NULL, secret_hash BLOB NOT NULL, grant_json TEXT NOT NULL, from_cidr TEXT)")
            db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            db.execute("PRAGMA user_version=1")

    @contextmanager
    def _connection(self, *, initializing=False, read_only=False):
        try:
            self._files()
            mode = "ro" if read_only else "rw"
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=_BUSY_SECONDS)) as db:
                if read_only:
                    db.execute("PRAGMA query_only=ON")
                else:
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("PRAGMA synchronous=FULL")
                with db:
                    db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
                    if not initializing and (db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
                                             or db.execute("PRAGMA user_version").fetchone()[0] != 1):
                        raise ValueError("unrecognized pairing store")
                    yield db
        except WireError:
            raise
        except sqlite3.Error as error:
            # Python 3.10 does not expose sqlite_errorcode; SQLite's busy/locked messages are fixed there.
            code = getattr(error, "sqlite_errorcode", 0)
            if (code & 255) in (5, 6) or str(error) in ("database is locked", "database table is locked"):
                raise WireError(503, "pairing store busy") from None
            raise WireError(500, "pairing store failure") from None
        except (OSError, ValueError):
            raise WireError(500, "pairing store failure") from None

    def create_invite(self, *, name, project, roles, channels, aliases, default_channel, repo_ids,
                      send_allowed, addresses, from_cidr=None, ttl=600) -> str:
        """Return a single-use code for the grant. ttl limits redemption of the invite, not the paired machine."""
        if not isinstance(name, str) or not ID_PATTERN.fullmatch(name):
            raise ValueError("invalid machine name")
        repo_ids = [_owner_repo_id(value) for value in _strings(repo_ids, "repo_ids")]
        fields = grant_fields(project=project, roles=roles, channels=channels, aliases=aliases,
                              default_channel=default_channel, repo_ids=repo_ids, send_allowed=send_allowed,
                              addresses=addresses)
        if from_cidr is not None:
            if not isinstance(from_cidr, str):
                raise ValueError("from_cidr must be an IP network")
            try:
                from_cidr = str(ipaddress.ip_network(from_cidr))
            except ValueError:
                raise ValueError("from_cidr must be an IP network") from None
        if type(ttl) not in (int, float) or not 0 < ttl <= 600:
            raise ValueError("an invite lasts more than zero and at most 600 seconds")
        # These four values have fixed ASCII widths; reject an invite whose complete 200 reply a client cannot read.
        mid = "0" * (2 * _ID_BYTES)
        sample = dict(fields, hub_id=mid, machine_id=mid, credential=f"ah1_{mid}_" + "0" * (2 * _SECRET_BYTES),
                      server_proof="0" * (2 * pairing.SIZE))
        if len(json.dumps(sample, separators=(",", ":"))) > MAX_FRAME:
            raise ValueError("pairing reply exceeds 512 KiB")
        grant = json.dumps(fields, separators=(",", ":"))
        with self._connection() as db:
            now = time.time()
            db.execute("DELETE FROM invites WHERE expires <= ?", (now,))
            if db.execute("SELECT count(*) FROM invites").fetchone()[0] < _MAX_INVITES:
                code = pairing.new_code()
                db.execute("INSERT INTO invites VALUES(?, ?, ?, ?, ?)",
                           (pairing.invite_key(code), now + ttl, name, grant, from_cidr))
                return pairing.grouped(code)
        raise ValueError("the hub already has 64 live invites")

    def redeem(self, *, peer_ip: str, fingerprint: bytes, nonce: bytes, proof: bytes) -> dict:
        """Redeem exactly one matching live invite for the peer observed on the pairing connection."""
        if not isinstance(peer_ip, str):
            raise ValueError("the transport peer must be a numeric IP address")
        try:
            peer = ipaddress.ip_address(peer_ip)
        except ValueError:
            raise ValueError("the transport peer must be a numeric IP address") from None
        with self._connection() as db:
            now = time.time()  # expiry is decided after acquiring the write lock
            db.execute("DELETE FROM invites WHERE expires <= ?", (now,))
            matches = []
            for key, name, grant, cidr in db.execute("SELECT invite_key, name, grant_json, from_cidr FROM invites"):
                expected = pairing.client_proof(key, fingerprint, nonce)
                if pairing.proof_matches(expected, proof) and (cidr is None or peer in ipaddress.ip_network(cidr)):
                    matches.append((key, name, grant, cidr))
            if len(matches) == 1:
                key, name, grant, cidr = matches[0]
                if db.execute("DELETE FROM invites WHERE invite_key=?", (key,)).rowcount != 1:
                    raise WireError(500, "pairing store failure")
                machine = secrets.token_hex(_ID_BYTES)
                secret = secrets.token_hex(_SECRET_BYTES)
                credential = f"ah1_{machine}_{secret}"
                fields = json.loads(grant)
                db.execute("INSERT INTO machines VALUES(?,?,?,?,?,?)",
                           (machine, name, fields["project"], hashlib.sha256(secret.encode("ascii")).digest(),
                            grant, cidr))
                hub = db.execute("SELECT hub_id FROM hub WHERE singleton=1").fetchone()
                if hub is None:
                    raise WireError(500, "pairing store failure")
                return {**fields, "hub_id": hub[0], "machine_id": machine, "credential": credential,
                        "server_proof": pairing.server_proof(key, fingerprint, nonce, credential).hex()}
        # Ordinary refusals must commit the purge before they leave the transaction.
        raise WireError(401, "pairing refused")

    def list_machines(self, *, project) -> list[dict]:
        """List this project's paired machines, without creating the store or selecting credential hashes."""
        if not isinstance(project, str) or not ID_PATTERN.fullmatch(project):
            raise ValueError("invalid project")
        try:
            self.path.lstat()
        except FileNotFoundError:
            return []
        with self._connection(read_only=True) as db:
            rows = db.execute("SELECT machine_id, name, project FROM machines WHERE project=? "
                              "ORDER BY name, machine_id", (project,))
            return [{"machine_id": mid, "name": name, "project": owner} for mid, name, owner in rows]

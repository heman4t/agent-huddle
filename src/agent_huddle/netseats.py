"""Grant-scoped, machine-bound channel seat claims for the foreground hub."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
import time

from . import netlease
from .channels import CHANNEL, ProtocolError, channel_seats, roster
from .cli import ID_PATTERN, load_configuration
from .diagnostics import _schema
from .mailbox_ops import _ExistingMailbox
from .netapi import WireError, _json_request
from .team import claim_channel


_CHAT_KEY = re.compile(r"m1-[A-Z2-7]{26}")
_LEASE_SECONDS = 600


@contextmanager
def grant_snapshot(store, credential, peer_ip):
    """Authenticate the bearer and read its mailbox through one query-only connection."""
    identity = store._credential(credential, peer_ip)
    with store._connection(mailbox=True, read_only=True) as db:
        yield db, store._principal(db, "net", *identity)


def roster_v1(raw, *, credential, peer_ip, store):
    """A page of public project seats, restricted to the machine's allowed channels."""
    with grant_snapshot(store, credential, peer_ip) as (db, grant):
        fields = _json_request(raw)
        if not isinstance(fields, dict) or fields.keys() - {"limit", "offset"}:
            raise WireError(400, "roster accepts limit and offset")
        limit, offset = fields.get("limit", 100), fields.get("offset", 0)
        if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or not 0 <= offset <= 1000000:
            raise WireError(400, "invalid roster limit or offset")
        project, allowed = grant["project"], grant["channels"]
        routes = load_configuration(store.path.parent)
        _schema(db, previous=True)
        rows = _ExistingMailbox(db, routes).channels(project, None, None)
        names = set(allowed or [])
        if allowed is not None:
            rows = [row for row in rows if row["channel"] in names]
        # A granted channel with no activity still has a vacant seat for each configured role.
        if grant["default_channel"] is not None:
            names.add(grant["default_channel"])
        agents = roster(routes, project)
        for name in names.difference(row["channel"] for row in rows):
            try:
                seats = channel_seats(agents, name)
            except ProtocolError:  # A roster edit can make a channel collide with a base identity.
                continue
            rows.extend({"identity": identity, "agent": role, "channel": name, "held": False, "open": 0,
                         "last_activity": None} for role, identity in seats.items())
        rows.sort(key=lambda row: (row["channel"], row["agent"]))
        page = rows[offset:offset + limit]
        owners = {}
        held = [row["identity"] for row in page if row["held"]]
        if held and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_seats'").fetchone():
            placeholders = ",".join("?" for _ in held)
            owners = {identity: (machine, name) for identity, machine, name in db.execute(f"""
                SELECT r.identity,m.machine_id,m.name FROM remote_seats r
                JOIN seats s ON (s.project,s.identity,s.session)=(r.project,r.identity,r.session)
                JOIN net.machines m ON (m.project,m.machine_id)=(r.project,r.machine_id)
                WHERE r.project=? AND r.identity IN ({placeholders})""", (project, *held))}
        for row in page:
            machine, row["machine_name"] = owners.get(row["identity"], (None, None))
            row["held_by_you"] = machine == grant["machine_id"]
        result = {"project": project, "seats": page, "has_more": offset + limit < len(rows)}
        if credential in json.dumps(result):
            raise WireError(403, "roster contains a private authentication value")
        return result


def channels_v1(raw, *, key, credential, peer_ip, store, attachment=None):
    with grant_snapshot(store, credential, peer_ip) as (db, grant):
        if attachment is not None and not netlease.valid_attachment(attachment):
            raise WireError(400, "invalid attachment")
        fields = _json_request(raw)
        if (not isinstance(fields, dict) or fields.keys() != {"role"} or not isinstance(fields["role"], str)
                or not ID_PATTERN.fullmatch(fields["role"])):
            raise WireError(400, "channels requires a role")
        role, project = fields["role"], grant["project"]
        routes = load_configuration(store.path.parent)
        roles = routes.get(project, ())
        if role not in grant["roles"] or role not in roles:
            raise WireError(403, "role outside current grant or project roster")
        _schema(db, previous=True)
        rows = _ExistingMailbox(db, routes).channels(project, role, None)
        held = {row["channel"]: row["held"] for row in rows}
        allowed, default = grant["channels"], grant["default_channel"]
        names = set(held if allowed is None else allowed)
        if default is not None:
            names.add(default)
        result = {"project": project, "role": role, "roles": sorted(roles), "default_channel": default,
                  "channels": [{"channel": name, "held": held.get(name, False)} for name in sorted(names)]}
        if key is not None:
            if not isinstance(key, str) or not _CHAT_KEY.fullmatch(key):
                raise WireError(400, "invalid chat key")
            result["joined"] = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_seats'").fetchone():
                machine = grant["machine_id"]
                row = db.execute("""SELECT s.identity FROM seats s JOIN remote_seats r
                    ON s.project=r.project AND s.identity=r.identity AND s.session=r.session
                    WHERE s.project=? AND s.session=? AND r.machine_id=? AND r.role=?""",
                                 (project, f"r.{machine}.{key}", machine, role)).fetchone()
                if row and any(item["identity"] == row[0] and item["channel"] in names for item in rows):
                    netlease.require_attachment(db, project, row[0], attachment)
                    result["joined"] = row[0]
        public = json.dumps(result)
        if credential in public or key is not None and key in public or attachment is not None and attachment in public:
            raise WireError(403, "channel listing contains a private authentication value")
        return result


def _join_fields(raw):
    fields = _json_request(raw)
    if (not isinstance(fields, dict) or not {"role", "key"} <= fields.keys()
            or fields.keys() - {"role", "key", "channel", "routes"}):
        raise WireError(400, "join requires a role and chat key with optional channel and routes")
    role, key = fields["role"], fields["key"]
    if not isinstance(role, str) or not ID_PATTERN.fullmatch(role):
        raise WireError(400, "invalid join role")
    if not isinstance(key, str) or not _CHAT_KEY.fullmatch(key):
        raise WireError(400, "invalid chat key")
    channel = fields.get("channel")
    if "channel" in fields and (not isinstance(channel, str) or not CHANNEL.fullmatch(channel)):
        raise WireError(400, "invalid join channel")
    routes = fields.get("routes", [])
    if (not isinstance(routes, list) or any(not isinstance(item, str) or not CHANNEL.fullmatch(item) for item in routes)
            or len(routes) != len(set(routes))):
        raise WireError(400, "routes must contain unique channel names")
    return role, key, channel, routes


def join_v1(raw: bytes, *, credential, peer_ip, store, attachment=None):
    """Authenticate the real transport peer and commit its seat and lease together before replying."""
    with store.seat_transaction(credential, peer_ip=peer_ip) as (db, grant):
        if attachment is not None and not netlease.valid_attachment(attachment):
            raise WireError(400, "invalid attachment")
        role, key, channel, matched = _join_fields(raw)
        project, machine = grant["project"], grant["machine_id"]
        routes = load_configuration(store.path.parent)
        if role not in grant["roles"] or role not in routes.get(project, ()):
            raise WireError(403, "role outside current grant or project roster")
        allowed = None if grant["channels"] is None else frozenset(grant["channels"])
        if allowed is not None and (channel is not None and channel not in allowed or not allowed.issuperset(matched)):
            raise WireError(403, "channel outside machine grant")
        session = f"r.{machine}.{key}"
        now = time.time()
        idle_seconds = None

        def last_renewal(identity):
            row = db.execute(
                "SELECT r.renewed_at FROM remote_seats r JOIN seats s "
                "ON s.project=r.project AND s.identity=r.identity AND s.session=r.session "
                "WHERE r.project=? AND r.identity=? AND r.machine_id=? AND r.role=?",
                (project, identity, machine, role)).fetchone()
            return row[0] if row else None

        def reclaimable(_db, _project, _role, identity):
            renewed = last_renewal(identity)
            return renewed is not None and (renewed == 0 or renewed <= now - _LEASE_SECONDS)

        def check_holder(_db, _project, _role, identity, holder, requested, _on_rollback):
            nonlocal idle_seconds
            if holder is None:
                return
            renewed = last_renewal(identity)
            if renewed is None:
                raise WireError(409, "channel seat belongs to another holder")
            if holder == requested:
                return
            if renewed and renewed > now - _LEASE_SECONDS:
                raise WireError(409, "channel seat has an active lease")
            idle_start = renewed or netlease.idled_at(db, project, identity, now)
            db.execute("DELETE FROM seats WHERE project=? AND identity=? AND session=?", (project, identity, holder))
            idle_seconds = max(0, int(now - idle_start))

        try:
            result = claim_channel(db, routes=routes, project=project, role=role, session=session, channel=channel,
                                   allowed_channels=allowed, default_channel=grant["default_channel"],
                                   best=[(name, None) for name in matched], found={"status": "absent"},
                                   lease_claim=check_holder, reclaimable=reclaimable)
        except ProtocolError:
            # Local selection diagnostics can include a held identity or candidate; only public wire errors travel.
            raise WireError(409, "channel seat unavailable or ambiguous; select an authorized channel") from None

        receipt = {field: result[field] for field in ("project", "agent", "channel", "identity", "status", "selection")}
        if any(key in value or credential in value or attachment is not None and attachment in value
               for value in receipt.values()):
            raise WireError(400, "a public seat identifier conflicts with a private value")
        if idle_seconds is not None:
            receipt.update(selection="takeover", previous_holder_idle_seconds=idle_seconds)
        db.execute("INSERT INTO remote_seats(project, identity, machine_id, role, session, renewed_at) VALUES(?,?,?,?,?,?) "
                   "ON CONFLICT(project, identity) DO UPDATE SET machine_id=excluded.machine_id, "
                   "role=excluded.role, session=excluded.session, renewed_at=excluded.renewed_at",
                   (project, result["identity"], machine, role, session, now))
        netlease.attach(db, project, result["identity"], attachment, now)
    return receipt

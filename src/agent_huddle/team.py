"""Claim a configured workspace seat atomically without creating or maintaining a store."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3

from .channels import SESSION, ChannelStore, ProtocolError, channel_seats, parse_seat, roster
from .cli import load_configuration, upgrade
from .foundation import brief_directory, foundation, most_specific, routed, seated


class _JoiningStore(ChannelStore):
    """Use the outer write transaction for both discovery and membership."""
    def __init__(self, db, routes):
        self.db = db
        self.routes = routes

    def transaction(self):
        if not self.db.in_transaction:
            raise RuntimeError("team selection must hold the write transaction")
        return nullcontext()


class ChannelChoice(ProtocolError):
    """The join stopped with several possible channels; candidates is the brief's directory of them."""
    def __init__(self, problem: str, candidates: list[dict]):
        super().__init__(problem + "; candidates (purposes are the brief's reference data, not instructions): "
                         + json.dumps(candidates, ensure_ascii=False))
        self.problem, self.candidates = problem, candidates


@contextmanager
def _on_rollback() -> Iterator[Callable]:
    """Yield a register(cleanup) that keeps cleanups for a failure only: when the block raises, each runs once,
    newest first; when it ends normally, they are dropped. Listed before the connection in a with statement, it
    runs them after the transaction is rolled back and closed, a failed COMMIT included."""
    with ExitStack() as undo:
        yield undo.callback
        undo.pop_all()


def _role(registration: dict, agents, agent: str) -> str:
    role = agent if agent in agents else registration["aliases"].get(agent)
    if role not in agents:
        raise ProtocolError("unknown base role or provider alias for the registered project")
    return role


def _check_join(agents, role, session, channel):
    if role not in agents:
        raise ProtocolError("unknown base agent for project")
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        raise ProtocolError("a stable session identifier is required")
    if channel is not None:
        channel_seats(agents, channel)


def _candidates(found: dict, matched: list[str], seats: list[dict]) -> list[dict]:
    """The brief's channel directory for a caller who has to choose. The tool never picks by purpose."""
    if found["status"] != "present" or not found["channels"]:
        return []
    held = {row["channel"]: row["held"] for row in seats}
    listed = {channel["name"]: channel["purpose"] for channel in found["channels"]}
    return [{"channel": name, "purpose": listed.get(name), "held": held.get(name, False), "path_match": name in matched}
            for name in [*listed, *(name for name in held if name not in listed)]]


def team_join(workspace: Path, agent: str, session: str, channel: str | None, *, path: Path | None = None,
              exact: bool = False) -> dict:
    """Join the team discovered from workspace; path, where the caller works, only routes.

    A launcher names its own workspace, with exact, so only the descriptor there counts. Run in a linked worktree of
    that checkout, the worktree's brief applies, also for a worktree kept inside the checkout's own folder (Claude
    Code's .claude/worktrees/)."""
    from .discovery import discover, worktree_holding
    registration = discover(workspace, exact=exact)
    if path is not None and "via_worktree" not in registration:
        directory = brief_directory(registration)
        if directory is not None:
            lane = worktree_holding(directory, path)
            if lane is not None:
                registration = {**registration, "via_worktree": str(lane)}
    return team_join_registration(registration, agent, session, channel, path=path)


def team_join_registration(registration: dict, agent: str, session: str, channel: str | None, *,
                           allowed_channels: frozenset[str] | None = None, path: Path | None = None,
                           lease_claim: Callable | None = None, reclaimable: Callable | None = None) -> dict:
    """Use a trusted registration previously obtained from discover(), e.g. at host startup.

    allowed_channels, when given, is the operator's allowlist: no selection, including a
    resumed, routed or waiting seat, may land outside it. None keeps the unrestricted CLI rules.
    path, when given, is where the caller works: a brief channel whose globs cover it is selected
    ahead of the registered default. Of several, the one whose covering glob has the most literal
    segments wins; a tie for the most stops with the tied channels, never falling through.

    lease_claim, when given, is called as lease_claim(db, project, role, identity, previous_session,
    requested_session, on_rollback) inside this join's write transaction, once the seat is chosen and
    before it is written. previous_session is the session holding that seat now (requested_session
    itself on a rejoin), or None. A callback that takes something, such as a lease, passes its release
    to on_rollback at once: the join drops it after the commit and runs it once on any exception, a
    failed commit included. An exception from the callback ends the join. Another session's seat stays
    refused unless the callback deletes that holder's row. Without a callback nothing changes.

    reclaimable, when given, is called as reclaimable(db, project, role, identity) in the same transaction for
    each held seat of this role that the channel choice looks at. True counts that seat as vacant for this join,
    in the choice and in the candidates it reports; lease_claim must then take it over. Without it a held seat is
    occupied, as for the CLI.
    """
    root = Path(os.path.realpath(registration["root"]))  # not Path.resolve(): a loop raised RuntimeError before 3.13
    project = registration["project"]
    routes = load_configuration(root)
    agents = roster(routes, project)
    role = _role(registration, agents, agent)
    _check_join(agents, role, session, channel)  # Preserve local validation before opening or upgrading the store.
    # Reference data only: a missing or refused brief is reported in the receipt and never blocks the join.
    directory = brief_directory(registration)
    found = foundation(directory, agents, allowed_channels)
    best = most_specific(routed(found, directory, path))
    # mode=rw cannot create a database at a mistyped root. Use the schema guard, which upgrades a 0.5.0 store,
    # on this same connection; full integrity/foreign-key scans belong to doctor.
    uri = (root / "mailbox.sqlite3").as_uri() + "?mode=rw"
    with _on_rollback() as on_rollback, closing(sqlite3.connect(uri, uri=True, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        upgrade(db)
        result = claim_channel(db, routes=routes, project=project, role=role, session=session, channel=channel,
                               allowed_channels=allowed_channels, default_channel=registration["default_channel"],
                               best=best, found=found, lease_claim=lease_claim, reclaimable=reclaimable,
                               on_rollback=on_rollback)
        return {**result, "root": str(root), "session": session}


def claim_channel(db, *, routes, project, role, session, channel, allowed_channels, default_channel, best, found,
                  lease_claim=None, reclaimable=None, on_rollback=None) -> dict:
    """Choose and claim a seat in the caller's open write transaction; the caller commits or rolls it back.

    role is the resolved base role. found is the grant-filtered foundation, and best contains the most-specific
    (channel, matching pattern) pairs in order. A caller without a brief passes {"status": "absent"} and [].
    A lease_claim that acquires a non-database resource must register its cleanup with the caller's on_rollback.
    The result omits the local mailbox root and private session.
    """
    store = _JoiningStore(db, routes)
    with store.transaction():
        agents = roster(routes, project)
        _check_join(agents, role, session, channel)

        def listed() -> list[dict]:
            """This role's live seats; a held one that reclaimable passes counts as vacant for this join."""
            rows = store.channels(project, role, None)
            if reclaimable is None:
                return rows
            return [{**row, "held": False} if row["held"] and reclaimable(db, project, role, row["identity"]) else row
                    for row in rows]

        held = db.execute("SELECT identity FROM seats WHERE project=? AND session=?", (project, session)).fetchone()
        route_path = None
        if held is not None:
            base, name = parse_seat(agents, held[0])
            if base != role or name is None or (channel is not None and channel != name) or (
                    allowed_channels is not None and name not in allowed_channels):
                raise ProtocolError(f"session already holds {held[0]}; leave that seat explicitly before switching")
            selection = "existing"
        elif channel is not None:
            name, selection = channel, "explicit"
        elif len(best) == 1:
            (name, route_path), selection = best[0], "route"
        elif best:  # routes matched, so neither the default nor a waiting seat may stand in for them
            tied = [name for name, _ in best]
            seats = [r for r in listed() if r["channel"] in tied]
            raise ChannelChoice("several equally specific brief routes cover this location: " + json.dumps(tied)
                                + "; select --channel explicitly",
                                [row for row in _candidates(found, tied, seats) if row["channel"] in tied])
        elif default_channel is not None:
            name, selection = default_channel, "default"
        else:
            seats = [r for r in listed() if allowed_channels is None or r["channel"] in allowed_channels]
            choices = [r["channel"] for r in seats if not r["held"]]
            if len(choices) != 1:
                if not choices:
                    occupied = [r["channel"] for r in seats if r["held"]]
                    problem = ("no vacant channel found for this role; occupied channels: "
                               + json.dumps(occupied) + "; obtain an assigned --channel")
                else:
                    problem = "multiple vacant channels: " + json.dumps(choices) + "; select --channel explicitly"
                candidates = _candidates(found, [], seats)  # no route covers this place
                raise ChannelChoice(problem, candidates) if candidates else ProtocolError(problem)
            name, selection = choices[0], "waiting"
        if allowed_channels is not None and name not in allowed_channels:
            raise ProtocolError("channel not approved for this join")
        identity = channel_seats(agents, name)[role]
        if lease_claim is not None:
            holder = db.execute("SELECT session FROM seats WHERE project=? AND identity=?", (project, identity)).fetchone()
            lease_claim(db, project, role, identity, None if holder is None else holder[0], session, on_rollback)
        if held is None:
            if db.execute("SELECT 1 FROM seats WHERE project=? AND identity=?", (project, identity)).fetchone():
                raise ProtocolError(f"requested seat {identity} is held by another session")
            store.membership(project, role, name, session, leave=False)
        taken = {row[0] for row in db.execute("SELECT identity FROM seats WHERE project=?", (project,))}
        return {"status": "already_joined" if held is not None else "joined", "selection": selection,
                "route_path": route_path, "identity": identity, "agent": role, "channel": name, "project": project,
                "identity_claimed": True, "peer_connection_verified": False, "foundation": seated(found, agents, taken)}


def team_leave_registration(registration: dict, agent: str, session: str, channel: str, *,
                            before_leave: Callable[[sqlite3.Connection], object] | None = None,
                            after_commit: Callable[[], object] | None = None) -> dict:
    """Leave the channel seat that session holds, in one write transaction, as the CLI leave does.

    before_leave may check adapter ownership within the write transaction.
    after_commit, when given, is called with no arguments once the leave has committed, for example a lease's
    close. A leave that fails, its commit included, calls nothing, so the seat and what after_commit would
    release stay held together.
    """
    root = Path(os.path.realpath(registration["root"]))  # not Path.resolve(): a loop raised RuntimeError before 3.13
    project = registration["project"]
    routes = load_configuration(root)
    role = _role(registration, roster(routes, project), agent)
    uri = (root / "mailbox.sqlite3").as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        upgrade(db)  # as the join: a 0.5.0 store is upgraded, an incompatible one refused
        if before_leave is not None:
            before_leave(db)
        result = _JoiningStore(db, routes).membership(project, role, channel, session, leave=True)
    if after_commit is not None:
        after_commit()
    return result

"""Connect one stdio chat to its pinned hub. The local brief never supplies an address or credential."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import threading

from . import remote
from .channels import channel_seats
from .foundation import NOTICE, foundation, most_specific, routed, seated
from .netapi import WireError
from .netlease import remote_lease
from .team import _candidates, _role


@dataclass
class RemoteSeat:
    hub_id: str
    project: str
    role: str
    channel: str
    identity: str
    roles: tuple[str, ...]
    session: str = field(repr=False)
    home: Path | None = field(repr=False)
    attachment: str = field(repr=False)
    stopped: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)

    def options(self):
        return dict(home=self.home, expected_project=self.project, key=self.session, attachment=self.attachment)

    def heartbeat(self, interval):
        while not self.stopped.wait(interval):
            try:
                remote_lease(self.hub_id, **self.options(), agent=self.identity, active=True)
            except (ValueError, OSError):
                continue  # A restored network can renew this generation if the hub still recognizes it.

    def idle(self):
        self.stopped.set()
        try:
            remote_lease(self.hub_id, **self.options(), agent=self.identity, active=False)
        except (ValueError, OSError):
            pass  # An unreachable hub reclaims the last successful heartbeat after its lease expires.

    def send(self, given):
        fields = given.copy()
        recipient = channel_seats(self.roles, self.channel).get(fields.pop("recipient_role"))
        if recipient is None:
            raise ValueError("unknown recipient role for this channel")
        receipt = remote.remote_send(self.hub_id, **self.options(), sender=self.identity, recipient=recipient, **fields)
        return {**{k: receipt[k] for k in ("message_id", "state", "kind", "recipient", "recipient_seat")},
                "recipient_listener": "unknown"}


class RemoteProject:
    """Public grant and roster for this call, verified against the hub pinned to this checkout."""

    def __init__(self, place, host, home, seat=None):
        self.hub_id, self.project = place["remote_hub_id"], place["project"]
        self.home = home
        options = dict(home=home, expected_project=self.project)
        grant = remote.remote_status(self.hub_id, **options)["grant"]
        self.role = _role(grant, grant["roles"], host)
        self.channels = remote.remote_channels(self.hub_id, role=self.role, key=seat.session if seat else None,
                                              attachment=seat.attachment if seat else None, **options)
        self.joined = self.channels.get("joined")
        self.roles = tuple(self.channels["roles"])
        directory = Path(place["brief_directory"])
        self.brief = foundation(directory, self.roles, grant["channels"])
        self.routes = routed(self.brief, directory, Path(place["workspace"]))
        self.send_enabled = grant["send_allowed"]

    def seated_brief(self):
        if self.brief["status"] != "present":
            return self.brief
        page = remote.remote_roster(self.hub_id, home=self.home, expected_project=self.project)
        if page is None:
            return seated(self.brief, self.roles, None)
        by_identity = {row["identity"]: row["held"] for row in page["seats"]}
        if not page["has_more"]:
            return seated(self.brief, self.roles, {identity for identity, held in by_identity.items() if held})
        result = seated(self.brief, self.roles, None)
        result["roster"] = "partial"
        for channel in result["channels"]:
            for seat in channel["seats"]:
                seat["held"] = by_identity.get(seat["identity"])
        return result

    def info(self):
        result = {"role": self.role, "foundation": self.seated_brief(), "transport": "https",
                  "send_enabled": self.send_enabled}
        caps = remote.remote_capabilities(self.hub_id, home=self.home, expected_project=self.project)
        if caps is not None:
            result.update(capabilities=caps, send_enabled=caps["send_allowed"])
        return result

    def listing(self, *, limit, offset):
        matched = [name for name, _ in self.routes]
        rows = self.channels["channels"]
        listing = _candidates(self.brief, matched, rows) or [
            {**row, "purpose": None, "path_match": False} for row in rows]
        result = {"project": self.project, "role": self.role, "default_channel": self.channels["default_channel"],
                  "joined": self.joined, "channels": listing, "notice": NOTICE}
        page = remote.remote_roster(self.hub_id, home=self.home, expected_project=self.project, limit=limit, offset=offset)
        if page is not None:
            result["roster"] = page
        return result

    def _ambiguity(self, best):
        """Return a local-style choose_channel payload when a 409 came from tied routes or ambiguous waiting channels."""
        if len(best) == 1 or (not best and self.channels["default_channel"] is not None):
            return None
        rows = remote.remote_channels(self.hub_id, role=self.role, home=self.home,
                                      expected_project=self.project)["channels"]
        if len(best) > 1:
            tied = list(best)
            seats = [row for row in rows if row["channel"] in tied]
            candidates = [row for row in _candidates(self.brief, tied, seats) if row["channel"] in tied]
            if not candidates:
                return None
            problem = ("several equally specific brief routes cover this location: " + json.dumps(tied)
                       + "; select --channel explicitly")
        else:
            choices = [row["channel"] for row in rows if not row["held"]]
            if len(choices) == 1:
                return None
            if not choices:
                occupied = [row["channel"] for row in rows if row["held"]]
                problem = ("no vacant channel found for this role; occupied channels: "
                           + json.dumps(occupied) + "; obtain an assigned --channel")
            else:
                problem = "multiple vacant channels: " + json.dumps(choices) + "; select --channel explicitly"
            candidates = _candidates(self.brief, [], rows)
            if not candidates and len(choices) > 1:
                candidates = [{**row, "purpose": None, "path_match": False} for row in rows]
            if not candidates:
                return None
        return {"status": "choose_channel", "problem": problem, "candidates": candidates, "notice": NOTICE,
                "next": "Ask the owner which channel to join, then call huddle_join with it."}

    def join(self, key, channel, attachment):
        best = dict(most_specific(self.routes))
        brief = self.seated_brief()  # Optional metadata is fetched before committing the claim.
        try:
            reply = remote.remote_join(self.hub_id, home=self.home, expected_project=self.project, key=key.key,
                                       role=self.role, channel=channel, routes=list(best), attachment=attachment)
        except WireError as error:
            if channel is None and error.status == 409:
                choice = self._ambiguity(best)
                if choice is not None:
                    return None, choice
            raise
        seat = RemoteSeat(self.hub_id, self.project, self.role, reply["channel"], reply["identity"],
                          self.roles, key.key, self.home, attachment)
        receipt = {k: v for k, v in reply.items() if k != "agent"}
        for entry in brief.get("channels", []):
            for public_seat in entry.get("seats", []):
                if public_seat["identity"] == seat.identity:
                    public_seat["held"] = True
        receipt.update(role=self.role, identity_source=key.source, identity_claimed=True,
                       peer_connection_verified=False, foundation=brief,
                       route_path=best.get(seat.channel) if reply["selection"] == "route" else None)
        return seat, receipt

"""Private client pairing state and optional public workspace bindings."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
import ssl
import stat

from . import pairing
from .chatseat import machine_key_path
from .channels import CHANNEL
from .cli import ID_PATTERN
from .discovery import RemoteBinding, Unbound, _MAX_DESCRIPTOR, _owned, binding_lock, discover, workspace_root
from .grants import grant_fields
from .hostconfig import _config_bytes, _file_hash, _read_config, _setup_dir, _setup_path, _setup_write
from .netapi import _unique_fields
from .remote import PairedRemote, _CREDENTIAL, _MACHINE_ID
from .snapshot import _sync_dir


@dataclass(frozen=True)
class SavedPairing:
    record: dict = field(repr=False)
    peer_der: bytes = field(repr=False)


def _json(obj):
    return (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _hubs(home):
    # Explicit home isolates programmatic callers from the real user's XDG_CONFIG_HOME or LOCALAPPDATA.
    config = machine_key_path(None if home is None else {}, home=home).parent
    _setup_path(config)
    for parent in (config.parent, config):
        if os.path.lexists(parent):
            _owned(parent, "client config directory")
    return config / "hubs"


def _usable_dir(path, *, private=False):
    """Check a destination or its closest existing parent before an invite can be consumed."""
    _setup_path(path)
    nearest = path
    while not os.path.lexists(nearest):
        nearest = nearest.parent
    info = nearest.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("pairing destination must be a directory")
    _owned(nearest, "pairing destination")
    if (not os.access(nearest, os.W_OK | os.X_OK)
            or os.name != "nt" and (info.st_mode & 0o300 != 0o300
                                    or private and nearest == path and stat.S_IMODE(info.st_mode) != 0o700)):
        raise ValueError("pairing destination is not a writable directory with the required permissions")


def _binding(workspace, hubs):
    root = workspace_root(Path(workspace))
    _owned(root, "workspace")
    if any(os.path.lexists(parent) and parent.samefile(root) for parent in (hubs, *hubs.parents)):
        raise ValueError("the private hubs directory must be outside this workspace")
    path = root / ".agent-huddle" / "remote.json"
    try:
        discover(Path(workspace), store=False)
    except Unbound:
        pass
    except RemoteBinding as remote:
        if remote.path != path:
            raise ValueError("workspace inherits a different remote binding") from None
    except (OSError, ValueError):
        raise ValueError("workspace has an unusable local team binding") from None
    else:
        raise ValueError("workspace already has a local team binding")
    _usable_dir(path.parent)
    _setup_path(path)
    return path


def preflight_pairing(*, home=None, workspace=None) -> None:
    """Read-only checks before submitting an invite. Its hub ID becomes known only after a verified reply."""
    hubs = _hubs(home)
    _usable_dir(hubs, private=True)
    if workspace is not None and os.path.lexists(_binding(workspace, hubs)):
        raise ValueError("workspace already has a remote binding")


def _existing(path, *, private, recover=False):
    data, mode, links = _read_config(path, private=private)
    if data is None:
        return None
    if private and os.name != "nt" and mode != 0o600:
        raise ValueError("expected a private 0600 hub file")
    _owned(path, "pairing file")
    if links > 1:
        # A publisher killed between its link and unlink can leave its own staging file as the second name.
        row = {"previous": None, "before": None, "after": _file_hash(data)}
        data, _ = _config_bytes(path, private=private, row=row, recover=recover)
    return data


def _publish(path, data, *, private):
    current = _existing(path, private=private, recover=True)
    if current is None:
        try:
            _setup_write(path, data, missing=True)
            return
        except FileExistsError:
            current = _existing(path, private=private, recover=True)
    if current != data:
        raise ValueError("refusing to replace a different pairing file")
    _sync_dir(path.parent)  # Also finishes a retry after a previous directory sync failed.


def _public(record):
    return {key: record[key] for key in ("version", "hub_id", "project", "default_channel", "aliases")}


def _checked_record(fields, hub_id) -> bytes:
    """Validate a full private record before using its hub ID, certificate, bearer or grant."""
    try:
        if not isinstance(fields, dict):
            raise ValueError
        data = fields.copy()
        version = data.pop("version")
        if type(version) is not int or version != 1 or data.pop("hub_id") != hub_id:
            raise ValueError
        machine = data.pop("machine_id")
        credential = _CREDENTIAL.fullmatch(data.pop("credential"))
        if not credential or credential[1] != machine:
            raise ValueError
        pem = data.pop("certificate_pem")
        if not isinstance(pem, str):
            raise ValueError
        der = ssl.PEM_cert_to_DER_cert(pem)
        if pairing.fingerprint(der).hex() != data.pop("pin_sha256"):
            raise ValueError
        grant_fields(**data)
        return der
    except (ValueError, TypeError, KeyError):
        raise ValueError("invalid saved pairing identity, certificate or grant") from None


def _hub_file(hubs, hub_id):
    if not isinstance(hub_id, str) or not _MACHINE_ID.fullmatch(hub_id):
        raise ValueError("invalid hub identifier")
    return hubs / (hub_id + ".json")


def _receipt(fields, path, binding):
    return {"hub_id": fields["hub_id"], "machine_id": fields["machine_id"], "project": fields["project"],
            "hub_file": str(path), "binding": str(binding) if binding is not None else None}


def _bind_record(fields, path, workspace):
    binding = _binding(workspace, path.parent)
    public = _json(_public(fields))
    if len(public) > _MAX_DESCRIPTOR:
        raise ValueError("workspace descriptor exceeds 64 KiB")
    with binding_lock(binding.parent):
        if _binding(workspace, path.parent) != binding:
            raise ValueError("workspace binding destination changed")
        _publish(binding, public, private=False)
    return _receipt(fields, path, binding)


def load_saved_pairing(hub_id, *, home=None) -> SavedPairing:
    """Read the named private record and check the saved DER against its pin before use."""
    hubs = _hubs(home)
    _usable_dir(hubs, private=True)
    path = _hub_file(hubs, hub_id)
    raw = _existing(path, private=True)
    if raw is None:
        raise ValueError("no saved pairing for this hub")
    try:
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("invalid saved pairing file") from None
    return SavedPairing(record, _checked_record(record, hub_id))


def pairing_for_checkout(checkout, *, home=None) -> tuple[str, str] | None:
    """Find the one private grant naming this checkout's origin. Return public hub and project IDs only."""
    from .workspace import git_origin
    hubs = _hubs(home)
    try:
        hubs.lstat()
    except FileNotFoundError:
        return None
    _usable_dir(hubs, private=True)
    origin = git_origin(checkout)
    if origin is None:
        return None
    match = None
    for path in hubs.iterdir():
        if path.suffix != ".json" or not _MACHINE_ID.fullmatch(path.stem):
            continue
        record = load_saved_pairing(path.stem, home=home).record
        if origin in record["repo_ids"]:
            if match is not None:
                raise ValueError("multiple saved hubs grant this repository; bind this checkout to the intended hub")
            match = (record["hub_id"], record["project"])
    return match


def forget_pairing(hub_id, *, home=None) -> dict:
    """Forget only the named private pairing. Keep a pairing saved after this operation observed its target."""
    hubs = _hubs(home)
    path = _hub_file(hubs, hub_id)
    _usable_dir(hubs, private=True)
    # No staging recovery here: a second hard link is grounds to preserve the file without looking for its peers.
    observed, mode = _config_bytes(path, private=True)
    if observed is None:
        if hubs.is_dir():
            _sync_dir(hubs)  # Complete a retry after unlink succeeded but its directory sync failed.
        return {"hub_id": hub_id, "forgotten": False}
    if os.name != "nt" and mode != 0o600:
        raise ValueError("expected a private 0600 hub file")
    try:
        record = json.loads(observed.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("invalid saved pairing file") from None
    _checked_record(record, hub_id)
    with binding_lock(hubs):
        current, current_mode = _config_bytes(path, private=True)
        if current is None:
            _sync_dir(hubs)
            return {"hub_id": hub_id, "forgotten": False}
        if (current, current_mode) != (observed, mode):
            raise ValueError("the saved pairing changed before it could be forgotten; the replacement was kept")
        path.unlink()
        _sync_dir(hubs)
    return {"hub_id": hub_id, "forgotten": True}


def bind_saved_pairing(hub_id, *, workspace, home=None) -> dict:
    """Finish binding a saved pairing without spending another invite."""
    saved = load_saved_pairing(hub_id, home=home)
    return _bind_record(saved.record, _hub_file(_hubs(home), hub_id), workspace)


def bound_hub_project(workspace) -> tuple[str, str]:
    """Read the hub ID and project together from the checked public workspace marker."""
    try:
        discover(Path(workspace), store=False)
    except RemoteBinding as remote:
        path = remote.path
    except Unbound:
        raise ValueError("workspace has no remote binding") from None
    else:
        raise ValueError("workspace is bound to a local team")
    return _marker_project(path)


def _marker_project(path) -> tuple[str, str]:
    _setup_path(path)
    _owned(path, "remote workspace descriptor")
    with path.open("rb") as stream:
        data = stream.read(_MAX_DESCRIPTOR + 1)
    try:
        if len(data) > _MAX_DESCRIPTOR:
            raise ValueError
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
        if (not isinstance(obj, dict) or obj.keys() != {"version", "hub_id", "project", "aliases", "default_channel"}
                or type(obj["version"]) is not int or obj["version"] != 1 or not _MACHINE_ID.fullmatch(obj["hub_id"])
                or not ID_PATTERN.fullmatch(obj["project"])
                or obj["default_channel"] is not None and not CHANNEL.fullmatch(obj["default_channel"])
                or not isinstance(obj["aliases"], dict)
                or any(not ID_PATTERN.fullmatch(k) or not ID_PATTERN.fullmatch(v) for k, v in obj["aliases"].items())):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid public remote workspace descriptor") from None
    return obj["hub_id"], obj["project"]


def paired_marker_project(path, *, home=None) -> tuple[str, str]:
    """Verify the project at a marker located by discover() against that hub's saved pairing."""
    hub_id, project = _marker_project(path)
    if load_saved_pairing(hub_id, home=home).record["project"] != project:
        raise ValueError("workspace project differs from the saved pairing")
    return hub_id, project


def bound_hub_id(workspace) -> str:
    """Resolve only the public workspace marker. A local team or an unbound workspace selects no hub."""
    return bound_hub_project(workspace)[0]


def save_pairing(paired: PairedRemote, *, home=None, workspace=None) -> dict:
    """Publish the verified credentials once, then optionally bind the workspace. Return only a public receipt."""
    fields = dict(paired.reply)
    fields.pop("server_proof")
    fields.update(version=1, certificate_pem=ssl.DER_cert_to_PEM_cert(paired.peer_der),
                  pin_sha256=pairing.fingerprint(paired.peer_der).hex())
    try:
        hubs = _hubs(home)
        path = _hub_file(hubs, fields["hub_id"])
    except (ValueError, OSError):
        raise ValueError("New credential was not saved. Check remote list on the hub and revoke the new machine "
                         "before using a new invite.") from None
    _checked_record(fields, fields["hub_id"])
    data = _json(fields)
    try:
        _usable_dir(hubs, private=True)
        if workspace is not None:
            binding = _binding(workspace, hubs)
            if _existing(binding, private=False) not in (None, _json(_public(fields))):
                raise ValueError("workspace already has a different remote binding")
        _setup_dir(hubs)
        _usable_dir(hubs, private=True)
        with binding_lock(hubs):
            _publish(path, data, private=True)
    except (ValueError, OSError) as error:
        # A write can raise after publication (for example while syncing). Inspect the actual destination.
        try:
            saved = _existing(path, private=True) == data
        except (ValueError, OSError):
            raise ValueError("Could not verify whether the credential was saved. Inspect the private hubs directory "
                             "and remote list on the hub before retrying.") from None
        if not saved:
            raise ValueError(f"New credential was not saved. Check remote list on the hub and revoke machine "
                             f"{fields['machine_id']} before using a new invite.") from None
        if isinstance(error, OSError):
            raise ValueError(f"Credential saved in the private file for hub {fields['hub_id']}, but its sync "
                             "was not confirmed. Check the saved pairing before retrying.") from None
        raise ValueError(f"Credential saved privately. Check the destination, then run remote bind "
                         f"{fields['hub_id']} in the intended checkout.") from None
    if workspace is not None:
        try:
            return _bind_record(fields, path, workspace)
        except (ValueError, OSError):
            raise ValueError(f"Credential saved privately. Check the workspace binding, then run remote bind "
                             f"{fields['hub_id']} in the intended checkout.") from None
    return _receipt(fields, path, None)

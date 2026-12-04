"""Local owner commands for the foreground pairing hub."""
import argparse
from contextlib import ExitStack, contextmanager
import getpass
import json
import os
from pathlib import Path
import re
import selectors
import sys
import tempfile
import time
import warnings

from . import pairing
from .channels import channel_seats, roster
from .discovery import _plain, binding_lock, discover
from .grants import PairingStore, _private
from .leases import Lease
from .workspace import git_origin

_DEFAULT = ("127.0.0.1", 8770)


def grant_lifetime(text):
    if not re.fullmatch(r"[1-9][0-9]{0,8}[smhd]", text):
        raise ValueError("grant expiry needs a positive duration such as 30m, 12h or 30d")
    return int(text[:-1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[text[-1]]


def add_commands(commands):
    serve = commands.add_parser("serve", help="run the foreground TLS pairing endpoint")
    serve.add_argument("--bind", metavar="ADDRESS", help="numeric loopback, LAN or private overlay address")
    serve.add_argument("--port", type=int, help="listen port (initial default: 8770)")
    serve.add_argument("--cert", type=Path, metavar="PEM", help="use this TLS certificate with --key on foreground serve")
    serve.add_argument("--key", type=Path, metavar="PEM", help="unencrypted private key matching --cert")
    serve_action = serve.add_mutually_exclusive_group()
    serve_action.add_argument("--install", action="store_true",
                              help="plan or install a user login service for this hub")
    serve_action.add_argument("--uninstall", action="store_true",
                              help="plan or remove the installed user login service")
    serve_action.add_argument("--rotate-cert", action="store_true",
                              help="plan or rotate the hub TLS certificate")
    serve.add_argument("--yes", action="store_true", help="apply serve --install, --uninstall or --rotate-cert")
    remote = commands.add_parser("remote", help="manage machine pairing on the local hub",
                                 epilog="To watch a remote chat seat, call huddle_wait in its joined host chat.")
    actions = remote.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="list paired machines")
    revoke = actions.add_parser("revoke", help="revoke a paired machine on this hub")
    revoke.add_argument("machine", help="machine name or ID from remote list")
    status = actions.add_parser("status", help="reconnect to a paired hub and verify the current grant")
    status.add_argument("hub_id", nargs="?", help="saved hub ID (default: this checkout's remote binding)")
    forget = actions.add_parser("forget", help="remove this machine's saved pairing for one hub")
    forget.add_argument("hub_id", help="saved hub ID printed by remote join")
    invite = actions.add_parser("invite", help="issue a single-use pairing invite")
    join = actions.add_parser("join", help="pair this machine with the hub in a join line")
    join.add_argument("--workspace", type=Path, help="also bind this checkout to the paired project")
    join.add_argument("--setup", action="store_true", help="preview user-level host registration, or apply after pairing with --yes")
    join.add_argument("--host", action="append", metavar="NAME",
                      help="with --setup, only this host; repeat for several (default: every detected host)")
    join.add_argument("--no-allow", action="store_true",
                      help="with --setup, register without Gemini CLI's automatic approval (trust)")
    join.add_argument("--yes", action="store_true", help="pair and apply the requested --setup")
    source = join.add_mutually_exclusive_group()
    source.add_argument("--code-stdin", action="store_true", help="read one join line from standard input")
    source.add_argument("--code-arg", metavar="LINE", help="explicitly allow the join line on the command line")
    join.add_argument("unapproved_line", nargs="?", help=argparse.SUPPRESS)
    bind = actions.add_parser("bind", help="bind a checkout to a saved pairing")
    bind.add_argument("hub_id", help="hub ID printed by remote join")
    bind.add_argument("--workspace", type=Path, default=Path.cwd(), help="checkout directory (default: current directory)")
    for sub in (listing, invite, revoke):
        sub.add_argument("--project", help="project name (required with --root, otherwise the bound project)")
    invite.add_argument("--name", required=True, help="name of the machine being invited")
    invite.add_argument("--roles", help="comma-separated base roles (default: the project's roster)")
    invite.add_argument("--channels", help="comma-separated channel names (default: all channels)")
    invite.add_argument("--no-send", action="store_true", help="issue a grant without send rights")
    invite.add_argument("--from", dest="from_cidr", metavar="CIDR", help="restrict the machine's source address")
    invite.add_argument("--expires", metavar="DURATION", help="grant lifetime such as 12h or 30d (default: unlimited)")
    invite.add_argument("--full-pin", action="store_true", help="include the hub's full certificate pin in the join line")
    invite.add_argument("--line-file", type=Path, metavar="PATH",
                        help="write the join line, with the full pin, to this new private file instead of printing it")


def _saved_endpoint(hub):
    from .cli import unique_object
    from .server import bind_address
    try:
        _private(hub, directory=True)
        _private(hub / "listen.json")
    except FileNotFoundError:
        return _DEFAULT
    data = json.loads((hub / "listen.json").read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(data, dict) or data.keys() != {"address", "port"} or not isinstance(data["address"], str):
        raise ValueError("invalid saved hub endpoint")
    host, port = bind_address(data["address"]), data["port"]
    pairing.format_address(host, port)
    return host, port


def _save_endpoint(hub, endpoint):
    fd, filename = tempfile.mkstemp(dir=hub)
    staged = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"address": endpoint[0], "port": endpoint[1]}, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, hub / "listen.json")
    finally:
        staged.unlink(missing_ok=True)


def _identity(hub, *, create):
    from . import tlspin
    from .netrotate import expected_pin
    cert, key = hub / "cert.pem", hub / "key.pem"
    expected = expected_pin(PairingStore(hub.parent / "network.sqlite3"))
    if create and not any(os.path.lexists(p) for p in (cert, key, hub / "listen.json", hub.parent / "network.sqlite3")):
        tlspin.create(cert, key)
    try:
        _private(cert)
        _private(key)
    except FileNotFoundError:
        raise ValueError("missing hub certificate or key; start a new hub with serve or restore its identity") from None
    tlspin.server_context(cert, key)  # An invite must use the certificate that matches the hub's private key.
    pin = pairing.fingerprint(tlspin.load_certificate(cert))
    if expected is not None and expected != pin:
        raise ValueError("the stored hub fingerprint differs from its certificate")
    return pin


def _serve_requests(servers):
    with selectors.DefaultSelector() as ready:
        for server in servers:
            ready.register(server, selectors.EVENT_READ)
        while True:
            for key, _ in ready.select():
                key.fileobj.handle_request()


def _import_identity(hub, certificate, private_key):
    from . import tlspin
    from .hostconfig import _setup_write

    if not certificate.is_file() or not private_key.is_file():
        raise ValueError("--cert and --key must name regular PEM files")
    cert, key = hub / "cert.pem", hub / "key.pem"
    # Validate the exact bytes to be installed, even if the source paths are updated during startup.
    with tempfile.TemporaryDirectory(dir=hub) as directory:
        staged_cert, staged_key = Path(directory) / cert.name, Path(directory) / key.name
        cert_bytes, key_bytes = certificate.read_bytes(), private_key.read_bytes()
        tlspin._write_new(staged_key, key_bytes.decode("ascii"))
        tlspin._write_new(staged_cert, cert_bytes.decode("ascii"))
        tlspin.server_context(staged_cert, staged_key)
        pin = pairing.fingerprint(tlspin.load_certificate(staged_cert))
    if any(os.path.lexists(p) for p in (cert, hub / "listen.json", hub.parent / "network.sqlite3")):
        if _identity(hub, create=False) != pin:
            raise ValueError("supplied certificate differs from the saved hub identity")
        return
    if os.path.lexists(key):
        # Resume an interrupted first import only when the operator supplied the same key.
        _private(key)
        if key.read_bytes() != key_bytes:
            raise ValueError("supplied key differs from the saved hub key")
    else:
        _setup_write(key, key_bytes, missing=True)
    _setup_write(cert, cert_bytes, missing=True)


def _serve(args, hub, store):
    from . import netaudit, server
    from .netapi import V1_OPERATIONS
    from .cli import emit
    chosen = server.bind_address(args.bind) if args.bind is not None else None
    if args.port is not None:
        pairing.format_address(_DEFAULT[0], args.port)
    hub.mkdir(mode=0o700, exist_ok=True)
    _private(hub, directory=True)
    with ExitStack() as stack:
        lock = Lease.try_acquire(hub / "serve.lock")
        if lock is None:
            raise ValueError("a foreground hub is already serving this mailbox")
        stack.callback(lock.close)
        previous = _saved_endpoint(hub)
        host = previous[0] if chosen is None else chosen
        port = previous[1] if args.port is None else args.port
        address = pairing.format_address(host, port)
        if args.cert is not None:
            _import_identity(hub, args.cert, args.key)
        _identity(hub, create=True)
        store.initialize()
        netaudit.flush_audit(store)
        limits = server.HubLimits()
        servers = []
        for item in dict.fromkeys(((_DEFAULT[0], port), (host, port))):
            listener = server.PairingServer(item, cert_file=hub / "cert.pem", key_file=hub / "key.pem",
                                            store=store, limits=limits)
            servers.append(stack.enter_context(listener))
        if previous != (host, port):
            _save_endpoint(hub, (host, port))
        emit({"status": "serving", "endpoint": address, "operations": V1_OPERATIONS})
        _serve_requests(servers)


def _invite(args, hub, store, project, agents, registration):
    from .cli import emit
    host, port = _saved_endpoint(hub)
    roles = sorted(agents) if args.roles is None else args.roles.split(",")
    if not set(roles) <= agents:
        raise ValueError("invite roles must be in the project's roster")
    channels = None if args.channels is None else args.channels.split(",")
    for channel in channels or ():
        channel_seats(agents, channel)
    aliases = {host: role for host, role in registration.get("aliases", {}).items() if role in roles}
    default = registration.get("default_channel")
    if channels is not None and default not in channels:
        default = None
    origin = git_origin(Path(registration["team_file"]).parent.parent) if "team_file" in registration else None
    grant = dict(project=project, roles=roles, channels=channels, aliases=aliases, default_channel=default,
                 repo_ids=[origin] if origin else [], send_allowed=not args.no_send,
                 addresses=[pairing.format_address(host, port)])
    fp = _identity(hub, create=False)
    expiry = time.time() + grant_lifetime(args.expires) if args.expires is not None else None
    receipt = {**grant, "name": args.name, "from_cidr": args.from_cidr, "grant_expires_at": expiry,
               "short_key": pairing.short_key(fp)}
    if args.line_file is None:
        code = store.create_invite(name=args.name, from_cidr=args.from_cidr, grant_expires_at=expiry, **grant)
        emit({**receipt, "join_line": pairing.join_line(((host, port),), code, fp if args.full_pin else None)})
        return
    code = None
    try:
        with _line_file(args.line_file) as (path, handle):
            code = store.create_invite(name=args.name, from_cidr=args.from_cidr, grant_expires_at=expiry, **grant)
            handle.write(pairing.join_line(((host, port),), code, fp).encode("ascii") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if code is not None:
            store.discard_invite(code)
        raise
    emit({**receipt, "line_file": str(path)})


@contextmanager
def _line_file(requested):
    """Keep the verified owner directory open for both file creation and error cleanup."""
    if os.name == "nt":
        raise ValueError("--line-file cannot verify a private file on Windows, where folders pass on inherited "
                         "access; print the line and enter it at remote join's private prompt instead")
    path = requested.absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = None
    try:
        try:
            if ".." in path.parts:
                raise ValueError
            directory = os.open(path.anchor, flags)
            for part in path.parent.parts[1:]:
                previous = directory
                directory = os.open(part, flags, dir_fd=directory)
                os.close(previous)
            parent = os.fstat(directory)
            if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
                raise ValueError
        except (ValueError, OSError):
            raise ValueError("--line-file needs an existing folder that only you can use (mode 0700), "
                             "reached through no link") from None
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        created = None
        try:
            with ExitStack() as opened:
                opened.callback(os.close, fd)
                created = os.fstat(fd)
                handle = opened.enter_context(os.fdopen(fd, "wb", closefd=False))
                yield path, handle
        except BaseException:
            try:
                current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if created is not None and os.path.samestat(created, current):
                    os.unlink(path.name, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
    finally:
        if directory is not None:
            os.close(directory)


def _client_action(args):
    from . import clientconf, remote
    from .cli import emit, setup_unfinished
    if args.root is not None:
        raise ValueError("client pairing uses the private user configuration; omit --root")
    if args.action == "forget":
        emit(clientconf.forget_pairing(args.hub_id))
        return
    if args.action == "status":
        hub_id, expected_project = args.hub_id, None
        if hub_id is None:
            hub_id, expected_project = clientconf.bound_hub_project(Path.cwd())
        emit(remote.remote_status(hub_id, expected_project=expected_project))
        return
    if args.action == "bind":
        emit(clientconf.bind_saved_pairing(args.hub_id, workspace=args.workspace))
        return
    if args.unapproved_line is not None:
        raise ValueError("use the private prompt or --code-stdin; --code-arg explicitly allows a line in argv")
    if args.yes and not args.setup:
        raise ValueError("--yes applies --setup; use remote join alone for pairing")
    if (args.host or args.no_allow) and not args.setup:
        raise ValueError("--host and --no-allow choose what --setup registers; add --setup")
    workspace = (args.workspace or Path.cwd()).absolute()
    if args.setup:
        from .hostconfig import preflight_setup, setup
        if not args.yes:
            preview = setup(Path.home(), workspace, args.host, yes=False, allow=not args.no_allow)
            emit({"paired": False, "setup": preview})
            if not preview["ok"]:
                raise ValueError(setup_unfinished(preview))
            return
        preflight_setup(Path.home(), workspace, args.host)
    clientconf.preflight_pairing(workspace=args.workspace)
    if args.code_arg is not None:
        line = args.code_arg
    elif not args.code_stdin and sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                line = getpass.getpass("Hub join line: ")
            except getpass.GetPassWarning:
                raise ValueError("the terminal cannot hide input; use --code-stdin from a private source") from None
            except EOFError:
                raise ValueError("no join line supplied") from None
    else:
        line = sys.stdin.readline()
        if line.endswith("\n"):
            line = line[:-1].removesuffix("\r")
    paired = remote.pair_remote(line)
    receipt = {**clientconf.save_pairing(paired, workspace=args.workspace), "short_key": paired.short_key}
    if args.setup:
        try:
            result = setup(Path.home(), workspace, args.host, yes=True, allow=not args.no_allow)
        except (ValueError, OSError) as error:
            result = {"ok": False, "operation": "apply", "error": str(error)}
        receipt.update(paired=True, setup=result)
        if not result["ok"]:
            retry = ["agent-huddle", "setup", *(flag for name in args.host or () for flag in ("--host", name)),
                     *(["--no-allow"] if args.no_allow else []), "--yes"]
            receipt["retry"] = retry
            emit(receipt)
            problem = result.get("error") or setup_unfinished(result)
            raise ValueError(f"Pairing saved. Host registration incomplete ({problem}). Retry {' '.join(retry)}.")
    emit(receipt)


def run(args):
    from .cli import emit, load_configuration
    if args.command == "remote" and args.action in ("join", "bind", "status", "forget"):
        _client_action(args)
        return 0
    registration = {}
    project = getattr(args, "project", None)
    if args.root is None:
        registration = discover(Path.cwd(), store=False)
        if project is not None and project != registration["project"]:
            raise ValueError("--project differs from the bound project; select the hub with --root")
        project = registration["project"]
        root = Path(registration["root"])
    else:
        if args.command == "remote" and project is None:
            raise ValueError(f"remote {args.action} with --root requires --project")
        root = _plain(args.root)
    _private(root, directory=True)
    routes = load_configuration(root)
    store = PairingStore(root / "network.sqlite3")
    hub = root / "hub"
    if args.command == "serve":
        if (args.cert is None) != (args.key is None):
            raise ValueError("supply --cert and --key together")
        if args.cert is not None and (args.install or args.uninstall or args.rotate_cert):
            raise ValueError("--cert and --key apply only to foreground serve")
        if args.rotate_cert:
            from .netrotate import rotate_certificate
            if args.bind is not None or args.port is not None:
                raise ValueError("certificate rotation uses the existing hub identity; omit --bind and --port")
            emit(rotate_certificate(root, yes=args.yes))
            return 0
        if args.install or args.uninstall:
            from . import service
            action = "install" if args.install else "uninstall"
            emit(service.manage_service(root, hub, action=action, bind=args.bind, port=args.port, yes=args.yes))
            return 0
        if args.yes:
            raise ValueError("--yes applies only to serve --install, --uninstall or --rotate-cert")
        _serve(args, hub, store)
    else:
        agents = roster(routes, project)
        if args.action == "list":
            emit({"project": project, "machines": store.list_machines(project=project)})
        elif args.action == "revoke":
            emit(store.revoke(args.machine, project=project))
        else:
            _private(hub, directory=True)
            with binding_lock(hub):
                _invite(args, hub, store, project, agents, registration)
    return 0

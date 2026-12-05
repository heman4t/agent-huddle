"""Exercise the foreground hub and owner invite CLI using disposable local state."""
from contextlib import closing, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import warnings

from agent_huddle import cli, pairing
from agent_huddle.discovery import bind


class HubCommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name).resolve()
        self.root = self.top / "mail"
        self.workspace = self.top / "work"
        self.workspace.mkdir()
        cli.create_configuration(self.root, "demo", ["builder", "reviewer"])
        cli.Mailbox(self.root, cli.load_configuration(self.root)).close()
        bind(self.workspace, self.root, "demo", "work", {"codex": "builder"})
        previous = Path.cwd()
        os.chdir(self.workspace)
        self.addCleanup(os.chdir, previous)

    def run_cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-huddle", *args]), redirect_stdout(out), redirect_stderr(err):
            code = cli.entrypoint()
        self.assertEqual(code, 0 if ok else 2, err.getvalue())
        return json.loads(out.getvalue() if ok else err.getvalue())

    def test_offline_capabilities_distinguish_transports_and_match_the_serving_hub(self):
        from agent_huddle import netcli, server
        missing = self.top / "no-mailbox"
        caps = self.run_cli("--root", str(missing), "capabilities")
        self.assertFalse(missing.exists())
        self.assertEqual((caps["transport"], caps["seat_ownership"]), ("local-sqlite", "cooperative"))
        self.assertEqual(caps["transports"], ["local-sqlite", "mcp-stdio", "huddle-https"])
        self.assertEqual(caps["seat_ownership_by_transport"],
                         {"local-sqlite": "cooperative", "mcp-stdio": "adapter-held key, leased",
                          "huddle-https": "machine-bound"})
        self.assertEqual(caps["network_operations"], [
            "pair", "hello", "join", "send", "inbox", "show", "ack", "withdraw", "leave", "channels", "wait", "lease",
            "roster", "capabilities", "wake-request"])
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            serving = self.run_cli("serve")
        self.assertEqual(serving["operations"], caps["network_operations"])

    def test_serve_imports_matching_pem_once_and_preserves_hub_identity(self):
        from agent_huddle import netcli, server, tlspin
        cert, key = self.top / "owner.crt", self.top / "owner.key"
        other_cert, other_key = self.top / "other.crt", self.top / "other.key"
        der = tlspin.create(cert, key)
        tlspin.create(other_cert, other_key)
        hub = self.root / "hub"
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            for args in (("--cert", str(cert)), ("--key", str(key)), ("--install", "--cert", str(cert), "--key", str(key)),
                         ("--cert", str(cert), "--key", str(other_key))):
                self.run_cli("serve", *args, ok=False)
                self.assertFalse((hub / "cert.pem").exists())
                self.assertFalse((hub / "key.pem").exists())
            # An interruption after the private key was published is recoverable with the original pair.
            tlspin._write_new(hub / "key.pem", key.read_text("ascii"))
            self.run_cli("serve", "--cert", str(other_cert), "--key", str(other_key), ok=False)
            self.assertFalse((hub / "cert.pem").exists())
            for _ in range(2):
                self.run_cli("serve", "--cert", str(cert), "--key", str(key))
                self.assertEqual(tlspin.load_certificate(hub / "cert.pem"), der)
                tlspin.server_context(hub / "cert.pem", hub / "key.pem")
            self.run_cli("serve", "--cert", str(other_cert), "--key", str(other_key), ok=False)
            cert.unlink()
            key.unlink()
            self.run_cli("serve")
            self.assertEqual(tlspin.load_certificate(hub / "cert.pem"), der)

    def test_forget_is_client_local_and_requires_the_exact_hub_id(self):
        from agent_huddle import clientconf
        hub_id = "a" * 32
        receipt = {"hub_id": hub_id, "forgotten": False}
        with mock.patch.object(clientconf, "forget_pairing", return_value=receipt) as forget:
            self.assertEqual(self.run_cli("remote", "forget", hub_id), receipt)
            forget.assert_called_once_with(hub_id)
            self.run_cli("--root", str(self.root), "remote", "forget", hub_id, ok=False)
            forget.assert_called_once()

    def test_join_refuses_an_unapproved_positional_invite_without_echoing_it(self):
        secret = "ah1:hub.example:8770:1234-5678-9ABC-DEFG"
        error = self.run_cli("remote", "join", secret, ok=False)
        self.assertNotIn(secret, str(error))
        self.assertIn("--code-stdin", str(error))

    def test_remote_join_setup_preview_does_not_read_or_consume_an_invite(self):
        from agent_huddle import hostconfig, remote
        plan = {"operation": "plan", "ok": True, "edits": []}
        with mock.patch.object(hostconfig, "setup", return_value=plan) as setup, \
                mock.patch.object(sys, "stdin", mock.Mock(spec=io.StringIO)) as stream, \
                mock.patch.object(remote, "pair_remote") as pair:
            report = self.run_cli("remote", "join", "--setup", "--code-stdin", "--workspace", str(self.workspace))
            self.assertEqual(report, {"paired": False, "setup": plan})
            setup.assert_called_once_with(Path.home(), self.workspace, None, yes=False, allow=True)
            stream.readline.assert_not_called()
            pair.assert_not_called()
            self.assertIn("--setup", self.run_cli("remote", "join", "--yes", ok=False)["error"])

    def test_remote_join_setup_registers_only_the_named_hosts(self):
        # A delegated pairing must not register every detected host, nor write Gemini's trust unasked.
        from agent_huddle import hostconfig, remote
        plan = {"operation": "plan", "ok": True, "edits": []}
        with mock.patch.object(hostconfig, "setup", return_value=plan) as setup, \
                mock.patch.object(remote, "pair_remote") as pair:
            self.run_cli("remote", "join", "--setup", "--host", "codex", "--host", "cursor", "--no-allow",
                         "--code-stdin", "--workspace", str(self.workspace))
            setup.assert_called_once_with(Path.home(), self.workspace, ["codex", "cursor"], yes=False, allow=False)
            pair.assert_not_called()
            for flags in (("--host", "codex"), ("--no-allow",)):
                with self.subTest(flags=flags):
                    error = self.run_cli("remote", "join", *flags, "--code-stdin", ok=False)["error"]
                    self.assertIn("--setup", error)
            # A misspelt host is refused before the one-use invite is read, so the invite stays unspent.
            with mock.patch.object(sys, "stdin", mock.Mock(spec=io.StringIO)) as stream:
                error = self.run_cli("remote", "join", "--setup", "--host", "codx", "--yes", "--code-stdin", ok=False)
            self.assertIn("unknown setup host: codx", error["error"])
            stream.readline.assert_not_called()
            pair.assert_not_called()

    def test_setup_rejects_invalid_paths_and_host_overrides_before_reading_invite(self):
        from agent_huddle import remote
        home = self.top / "client"
        (home / ".gemini" / "tmp").mkdir(parents=True)
        env = {"HOME": str(home), "USERPROFILE": str(home), "PATH": str(home / "empty-bin")}
        cases = [
            (("--host", "claude-code"), {"CLAUDE_CONFIG_DIR": str(home / "other")}, "CLAUDE_CONFIG_DIR"),
            ((), {"GEMINI_CLI_HOME": str(home / "other")}, "GEMINI_CLI_HOME"),
            (("--host", "cursor"), {"CODEX_HOME": "relative"}, "absolute"),
            (("--host", "cursor"), {"LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME": "relative"}, "absolute"),
        ]
        for flags, override, reason in cases:
            with self.subTest(override=override), mock.patch.dict(os.environ, {**env, **override}, clear=True), \
                    mock.patch.object(sys, "stdin", io.StringIO("unused-invite\n")) as stream, \
                    mock.patch.object(remote, "pair_remote", side_effect=ValueError("invite submitted")) as pair:
                refusal = self.run_cli("remote", "join", "--setup", "--yes", *flags, "--code-stdin", ok=False)
                self.assertIn(reason, refusal["error"])
                self.assertEqual(stream.tell(), 0)
                pair.assert_not_called()

    def test_saved_remote_pairing_reports_setup_and_can_retry_failed_registration_without_a_new_invite(self):
        from agent_huddle import clientconf, hostconfig, remote
        credential = "secret-of-paired-machine"
        paired = mock.Mock(short_key="public-pin", reply={"credential": credential})
        public = {"project": "demo", "hub_id": "a" * 32, "machine_id": "b" * 32}
        for failure in (None, ValueError("foreign registration"), "unconfigured"):
            with self.subTest(failure=failure), mock.patch.object(clientconf, "preflight_pairing"), \
                    mock.patch.object(remote, "pair_remote", return_value=paired), \
                    mock.patch.object(clientconf, "save_pairing", return_value=public) as save:
                def apply(*args, **kwargs):
                    save.assert_called_once_with(paired, workspace=self.workspace)
                    if isinstance(failure, ValueError):
                        raise failure
                    return {"operation": "apply", "ok": not failure, "unconfigured": ["cursor"] if failure else []}
                with mock.patch.object(hostconfig, "setup", side_effect=apply) as setup, \
                        mock.patch.object(sys, "stdin", io.StringIO("private-invite\n")), \
                        mock.patch.object(sys, "argv", ["agent-huddle", "remote", "join", "--setup", "--host", "codex",
                                                        "--yes", "--code-stdin", "--workspace", str(self.workspace)]), \
                        redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    code = cli.entrypoint()
                self.assertEqual(code, 2 if failure else 0)
                report = json.loads(out.getvalue())
                self.assertEqual((report["hub_id"], report["short_key"], report["paired"]),
                                 (public["hub_id"], "public-pin", True))
                self.assertEqual(report["setup"]["ok"], not failure)
                self.assertNotIn(credential, out.getvalue() + err.getvalue())
                self.assertNotIn("private-invite", out.getvalue() + err.getvalue())
                if failure:
                    self.assertEqual(report["retry"], ["agent-huddle", "setup", "--host", "codex", "--yes"])
                    self.assertIn("setup --host codex --yes", json.loads(err.getvalue())["error"])
                setup.assert_called_once_with(Path.home(), self.workspace, ["codex"], yes=True, allow=True)

    def test_remote_setup_saves_the_private_record_and_registers_a_real_temporary_host_config(self):
        from agent_huddle import remote, tlspin
        home, checkout = self.top / "joiner", self.top / "remote-checkout"
        config = home / ".cursor" / "mcp.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"theme":"dark"}\n', encoding="utf-8")
        checkout.mkdir()
        machine = "b" * 32
        token = f"ah1_{machine}_" + "c" * 64
        fake = remote.PairedRemote(dict(hub_id="a" * 32, machine_id=machine, credential=token, project="demo",
                                        roles=["builder"], channels=None, aliases={}, default_channel=None,
                                        send_allowed=True, addresses=["127.0.0.1:8770"], repo_ids=[],
                                        server_proof="e" * 64), tlspin.certificate(bytes(range(32))))
        env = {"HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "appdata"),
               "XDG_CONFIG_HOME": str(home / "config"), "XDG_STATE_HOME": str(home / "state"),
               "CODEX_HOME": str(home / "codex"), "PATH": str(home / "empty-bin")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(remote, "pair_remote", return_value=fake), \
                mock.patch.object(sys, "stdin", io.StringIO("private-invite\n")):
            report = self.run_cli("remote", "join", "--workspace", str(checkout), "--setup", "--yes", "--code-stdin")
        self.assertTrue(report["setup"]["ok"])
        self.assertEqual(json.loads(Path(report["hub_file"]).read_bytes())["credential"], token)
        self.assertEqual(json.loads(Path(report["binding"]).read_bytes())["project"], "demo")
        settings = json.loads(config.read_bytes())
        self.assertEqual(settings["theme"], "dark")
        self.assertIn("agent-huddle", settings["mcpServers"])
        self.assertNotIn(token, str(report) + str(settings))

    def test_workspace_project_mismatch_refuses_status_before_connecting(self):
        from agent_huddle import clientconf, remote, tlspin
        workspace = self.top / "remote checkout"
        workspace.mkdir()
        config = self.top / "client config"
        hub, machine = "a" * 32, "b" * 32
        credential = f"ah1_{machine}_" + "c" * 64
        reply = dict(hub_id=hub, machine_id=machine, credential=credential, project="paired-project",
                     roles=["builder"], channels=None, aliases={}, default_channel=None, send_allowed=True,
                     addresses=["hub.example:8770"], repo_ids=[], server_proof="d" * 64)
        paired = remote.PairedRemote(reply, tlspin.certificate(bytes(range(32))))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config), "LOCALAPPDATA": str(config)}):
            receipt = clientconf.save_pairing(paired, workspace=workspace)
            marker = Path(receipt["binding"])
            public = json.loads(marker.read_bytes())
            public["project"] = "workspace-project"
            marker.write_text(json.dumps(public), encoding="utf-8")
            os.chdir(workspace)
            with mock.patch.object(remote, "HTTPSConnection", side_effect=AssertionError("unexpected connection")) as connection:
                error = self.run_cli("remote", "status", ok=False)
            connection.assert_not_called()
            self.assertIn("project", error["error"])
            self.assertNotIn(credential, str(error))

    def test_prompt_stops_when_terminal_cannot_disable_echo(self):
        from agent_huddle import clientconf, netcli, remote
        def echo_fallback(prompt):
            warnings.warn("cannot hide input", netcli.getpass.GetPassWarning)
            return "must never read input with echo"
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(clientconf, "preflight_pairing"), \
                mock.patch.object(netcli.getpass, "getpass", side_effect=echo_fallback), \
                mock.patch.object(remote, "pair_remote", side_effect=AssertionError("input was read with echo")):
            error = self.run_cli("remote", "join", ok=False)
        self.assertIn("--code-stdin", error["error"])

    def test_join_saves_the_proved_receipt_and_only_prints_public_fields(self):
        from agent_huddle import clientconf, remote
        from types import SimpleNamespace
        line = "ah1:hub.example:8770:1234-5678-9ABC-DEFG"
        fake = SimpleNamespace(short_key="abcd-0123-4567-89ef", reply={"credential": "private-test-value"})
        with mock.patch.object(sys, "stdin", io.StringIO(line + "\r\n")), \
                mock.patch.object(clientconf, "preflight_pairing") as preflight, \
                mock.patch.object(remote, "pair_remote", return_value=fake) as pair, \
                mock.patch.object(clientconf, "save_pairing", return_value={"project":"demo"}) as save:
            result = self.run_cli("remote", "join", "--code-stdin", "--workspace", str(self.workspace))
        pair.assert_called_once_with(line)
        preflight.assert_called_once_with(workspace=self.workspace)
        save.assert_called_once_with(fake, workspace=self.workspace)
        self.assertEqual(result, {"project":"demo", "short_key":fake.short_key})

    def test_invalid_endpoint_refused_before_any_hub_files_are_created(self):
        for args in (("--bind", "0.0.0.0"), ("--port", "0"), ("--port", "65536")):
            with self.subTest(args=args):
                self.run_cli("serve", *args, ok=False)
        self.assertFalse((self.root / "hub").exists())
        self.assertFalse((self.root / "network.sqlite3").exists())

    def test_expiring_grant_can_be_listed_and_revoked_by_id(self):
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        invite = self.run_cli("remote", "invite", "--name", "desk", "--expires", "30d", "--full-pin")
        self.assertGreater(invite["grant_expires_at"], 0)
        line = pairing.parse_join_line(invite["join_line"])
        store = PairingStore(self.root / "network.sqlite3")
        nonce = pairing.new_nonce()
        machine = store.redeem(peer_ip="127.0.0.1", fingerprint=line.pin, nonce=nonce,
                               proof=pairing.client_proof(pairing.invite_key(line.code), line.pin, nonce))
        self.assertEqual(self.run_cli("remote", "list")["machines"][0]["machine_id"], machine["machine_id"])
        self.assertTrue(self.run_cli("remote", "revoke", machine["machine_id"])["revoked"])
        self.assertFalse(self.run_cli("remote", "revoke", machine["machine_id"])["revoked"])
        self.assertEqual(self.run_cli("remote", "list")["machines"], [])

    def test_invite_line_file_is_new_and_private_and_keeps_the_line_out_of_the_output(self):
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        folder = self.top / "private"
        folder.mkdir()
        folder.chmod(0o700)
        target = folder / "laptop.line"
        if os.name == "nt":  # Inherited ACLs cannot be verified there, so the option fails closed.
            error = self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target), ok=False)
            self.assertIn("Windows", error["error"])
            self.assertFalse(target.exists())
            return
        previous = os.umask(0o022)  # A permissive umask, so only the explicit 0600 keeps the file private.
        try:
            invite = self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target))
        finally:
            os.umask(previous)
        self.assertNotIn("join_line", invite)
        self.assertEqual(invite["line_file"], str(target))
        text = target.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn(text.strip(), json.dumps(invite))
        if os.name != "nt":
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        line = pairing.parse_join_line(text.strip())
        store = PairingStore(self.root / "network.sqlite3")
        nonce = pairing.new_nonce()
        # The file carries the full pin, so the second machine can redeem it without a separate key.
        store.redeem(peer_ip="127.0.0.1", fingerprint=line.pin, nonce=nonce,
                     proof=pairing.client_proof(pairing.invite_key(line.code), line.pin, nonce))

        def invites():
            with closing(sqlite3.connect((self.root / "network.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute("SELECT count(*) FROM invites").fetchone()[0]

        # An existing file, or a link, is never written through, and the refusal issues no invite.
        target.write_text("keep\n", encoding="utf-8")
        link = folder / "link.line"
        link.symlink_to(folder / "elsewhere")
        shared = self.top / "shared"
        shared.mkdir()
        shared.chmod(0o755)
        redirected = self.top / "redirected"  # A link above the private folder, not the folder itself.
        redirected.symlink_to(self.top, target_is_directory=True)
        for path in (target, link, shared / "laptop.line", redirected / "private" / "other.line",
                     self.top / "none" / "x.line"):
            with self.subTest(path=str(path.relative_to(self.top))):
                self.run_cli("remote", "invite", "--name", "desk2", "--line-file", str(path), ok=False)
                self.assertEqual(invites(), 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep\n")
        self.assertFalse((folder / "elsewhere").exists())
        self.assertFalse((shared / "laptop.line").exists())
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["laptop.line", "link.line"])

    def test_a_failed_invite_removes_only_the_line_file_it_created(self):
        if os.name == "nt":
            self.skipTest("--line-file fails closed on Windows")
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        folder = self.top / "private"
        folder.mkdir()
        folder.chmod(0o700)
        target = folder / "laptop.line"

        def replace_then_fail(*args, **kwargs):
            if replace:
                swap = folder / "swap"
                swap.write_text("someone else's\n", encoding="utf-8")
                os.replace(swap, target)
            raise OSError("disk full")

        for replace in (False, True):
            with self.subTest(replaced=replace), \
                    mock.patch.object(PairingStore, "create_invite", side_effect=replace_then_fail):
                self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target), ok=False)
            self.assertEqual(target.exists(), replace)
        self.assertEqual(target.read_text(encoding="utf-8"), "someone else's\n")

    @unittest.skipIf(os.name == "nt", "--line-file fails closed on Windows")
    def test_invite_cleanup_uses_the_open_folder_when_it_has_been_moved(self):
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        folder, moved = self.top / "outgoing", self.top / "renamed"
        folder.mkdir(mode=0o700)
        target = folder / "desk.line"

        def fail_after_move(**_):
            folder.rename(moved)
            raise OSError("issuance interrupted")

        with mock.patch.object(PairingStore, "create_invite", side_effect=fail_after_move):
            error = self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target), ok=False)
        self.assertEqual(error["error"], "issuance interrupted")
        self.assertEqual(list(moved.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "--line-file fails closed on Windows")
    def test_invite_write_failure_removes_its_file_and_only_its_undelivered_code(self):
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        self.run_cli("remote", "invite", "--name", "prior")
        target = self.top / "failed.line"
        with mock.patch.object(os, "fsync", side_effect=OSError("file sync failed")):
            error = self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target), ok=False)
        self.assertEqual(error["error"], "file sync failed")
        self.assertFalse(target.exists())
        store = PairingStore(self.root / "network.sqlite3")
        with store._connection(read_only=True, operator=True) as db:
            self.assertEqual(db.execute("SELECT name FROM invites").fetchall(), [("prior",)])

    @unittest.skipIf(os.name == "nt", "--line-file fails closed on Windows")
    def test_invite_directory_open_errors_are_reported_before_issuing_a_code(self):
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        folder = self.top / "delivery"
        folder.mkdir(mode=0o700)
        target = folder / "desk.line"
        real_open = os.open

        def failed_open(path, flags, *args, **kwargs):
            if Path(path).name == folder.name and flags & os.O_DIRECTORY:
                raise OSError(errno.ELOOP, "too many levels of symbolic links")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=failed_open), \
                mock.patch.object(PairingStore, "create_invite") as mint:
            result = self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target), ok=False)
        self.assertIn("no link", result["error"])
        mint.assert_not_called()
        self.assertFalse(target.exists())

    @unittest.skipIf(os.name == "nt", "--line-file fails closed on Windows")
    def test_invite_open_closes_the_descriptor_if_stream_initialization_fails(self):
        from agent_huddle import netcli, server
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
        target = self.top / "stream.line"
        with mock.patch.object(os, "fdopen", side_effect=OSError("stream unavailable")) as stream:
            self.run_cli("remote", "invite", "--name", "desk", "--line-file", str(target), ok=False)
        fd = stream.call_args.args[0]
        try:
            os.fstat(fd)
        except OSError as error:
            self.assertEqual(error.errno, errno.EBADF)
        else:
            os.close(fd)
            self.fail("the failed stream left its file descriptor open")
        self.assertFalse(target.exists())

    def test_expiry_units(self):
        from agent_huddle import netcli
        for duration, seconds in (("15m", 900), ("7h", 25200), ("30d", 2592000), ("1s", 1)):
            self.assertEqual(netcli.grant_lifetime(duration), seconds)
        for bad in ("30", "30 days", "0d", "-3d", "1.5h", "1w"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                netcli.grant_lifetime(bad)

    def test_serve_persists_only_a_bound_endpoint_and_invite_uses_its_identity(self):
        from agent_huddle import netcli, server
        from agent_huddle.grants import PairingStore

        with mock.patch.object(server, "PairingServer") as listen, mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve", "--bind", "192.168.5.7", "--port", "8870")
            self.assertEqual([c.args[0] for c in listen.call_args_list],
                             [("127.0.0.1", 8870), ("192.168.5.7", 8870)])
            self.assertIs(listen.call_args_list[0].kwargs["limits"], listen.call_args_list[1].kwargs["limits"])
            settings = self.root / "hub" / "listen.json"
            original = settings.read_bytes()
            listen.reset_mock()
            self.run_cli("--root", str(self.root), "serve")
            self.assertEqual([c.args[0] for c in listen.call_args_list],
                             [("127.0.0.1", 8870), ("192.168.5.7", 8870)])
            listen.side_effect = [mock.MagicMock(), OSError("address unavailable")]
            self.run_cli("serve", "--bind", "10.1.2.3", "--port", "8871", ok=False)
            self.assertEqual(settings.read_bytes(), original)
        invite = self.run_cli("remote", "invite", "--name", "desk", "--roles", "builder", "--channels",
                              "work", "--no-send", "--from", "127.0.0.0/8", "--full-pin")
        line = pairing.parse_join_line(invite["join_line"])
        self.assertEqual(line.addresses, (("192.168.5.7", 8870),))
        self.assertEqual(invite["short_key"], pairing.short_key(line.pin))
        nonce = pairing.new_nonce()
        store = PairingStore(self.root / "network.sqlite3")
        reply = store.redeem(peer_ip="127.0.0.1", fingerprint=line.pin, nonce=nonce,
                             proof=pairing.client_proof(pairing.invite_key(line.code), line.pin, nonce))
        self.assertEqual((reply["roles"], reply["channels"], reply["aliases"], reply["default_channel"],
                          reply["send_allowed"]), (["builder"], ["work"], {"codex": "builder"}, "work", False))
        self.assertEqual(reply["addresses"], ["192.168.5.7:8870"])

    def test_default_loopback_and_grant_and_incomplete_identity(self):
        from agent_huddle import netcli, server
        with mock.patch.object(server, "PairingServer") as listen, mock.patch.object(netcli, "_serve_requests"):
            self.run_cli("serve")
            self.assertEqual([c.args[0] for c in listen.call_args_list], [("127.0.0.1", 8770)])
        short = self.run_cli("remote", "invite", "--name", "laptop")
        self.assertIsNone(pairing.parse_join_line(short["join_line"]).pin)
        self.assertEqual(short["roles"], ["builder", "reviewer"])
        self.assertIsNone(short["channels"])
        self.assertTrue(short["send_allowed"])
        self.run_cli("remote", "invite", "--name", "desk", "--roles", "unassigned", ok=False)
        hub = self.root / "hub"
        saved = (hub / "cert.pem").read_bytes()
        (hub / "key.pem").unlink()
        self.run_cli("remote", "invite", "--name", "desk", ok=False)
        self.run_cli("serve", ok=False)
        self.assertEqual((hub / "cert.pem").read_bytes(), saved)
        self.assertFalse((hub / "key.pem").exists())

    def test_an_explicit_root_uses_its_own_roster_without_the_current_checkouts_aliases(self):
        from agent_huddle import netcli, server
        other = self.top / "second"
        cli.create_configuration(other, "second", ["reader", "writer"])
        root = ("--root", str(other))
        with mock.patch.object(server, "PairingServer"), mock.patch.object(netcli, "_serve_requests"):
            self.run_cli(*root, "serve")
        invite = self.run_cli(*root, "remote", "invite", "--project", "second", "--name", "desk")
        self.assertEqual((invite["project"], invite["roles"], invite["aliases"], invite["default_channel"],
                          invite["repo_ids"]), ("second", ["reader", "writer"], {}, None, []))
        self.run_cli(*root, "remote", "invite", "--project", "demo", "--name", "wrong", ok=False)
        self.assertFalse((self.root / "hub").exists())

    @unittest.skipIf(os.name == "nt", "POSIX mailbox permissions")
    def test_serve_refuses_an_existing_shared_directory_without_creating_hub_files(self):
        self.root.chmod(0o755)
        self.addCleanup(self.root.chmod, 0o700)
        self.run_cli("--root", str(self.root), "serve", ok=False)
        self.assertFalse((self.root / "hub").exists())
        self.assertFalse((self.root / "network.sqlite3").exists())

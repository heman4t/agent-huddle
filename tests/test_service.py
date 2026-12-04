"""Tests for N5 user login service unit planning, installation, rollback, and removal."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_huddle import cli, server, service, tlspin
from agent_huddle.grants import PairingStore


def _ok(argv, *, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=stderr)


def _fail(argv, code=1, *, stdout="", stderr="manager error"):
    return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=stderr)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.home = self.top / "home"
        self.home.mkdir(mode=0o700)
        self.xdg = self.top / "xdg"
        self.xdg.mkdir(mode=0o700)
        self.root = self.top / "mailbox"
        self.root.mkdir(mode=0o700)
        self.hub = self.root / "hub"
        self.python = self.top / "venv" / "bin" / "python3"
        self.python.parent.mkdir(parents=True)
        self.python.write_text("#!/bin/sh\n", encoding="utf-8")
        self.calls = []
        patch_readiness = mock.patch.object(service, "_READINESS_SECONDS", 0.0, create=True)
        patch_readiness.start()
        self.addCleanup(patch_readiness.stop)

    def runner(self, responses=None):
        queue = list(responses or [])

        def run(argv):
            self.calls.append(list(argv))
            if queue:
                item = queue.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item(argv) if callable(item) else item
            return _ok(argv)

        return run

    def test_launchd_preview_install_unchanged_update_and_uninstall(self):
        # 1. Dry-run preview writes nothing and creates no directories or manager calls
        plan = service.manage_service(
            self.root, self.hub, action="install", bind="192.168.1.20", port=8771,
            yes=False, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["platform"], "launchd")
        self.assertEqual(plan["status"], "would_install")
        self.assertEqual(plan["endpoint"], "192.168.1.20:8771")
        unit_path = Path(plan["unit_path"])
        receipt_path = Path(plan["receipt_path"])
        self.assertEqual(unit_path.parent, self.home / "Library" / "LaunchAgents")
        self.assertEqual(receipt_path, self.hub / "service.json")
        self.assertFalse(unit_path.exists())
        self.assertFalse(receipt_path.exists())
        self.assertFalse(self.hub.exists())
        self.assertFalse((self.home / "Library").exists())
        self.assertEqual(self.calls, [])

        # Parse generated XML plist
        parsed = plistlib.loads(plan["content"].encode("utf-8"))
        self.assertEqual(parsed["Label"], plan["label"])
        self.assertEqual(parsed["ProgramArguments"], [
            str(self.python), "-I", "-m", "agent_huddle", "--root", str(self.root),
            "serve", "--bind", "192.168.1.20", "--port", "8771",
        ])
        self.assertTrue(parsed["RunAtLoad"])
        self.assertEqual(parsed["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(parsed["WorkingDirectory"], str(self.root))

        # 2. Apply install (--yes) writes 0600 unit + 0600 receipt and bootstraps launchd
        applied = service.manage_service(
            self.root, self.hub, action="install", bind="192.168.1.20", port=8771,
            yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["status"], "installed")
        self.assertTrue(unit_path.is_file())
        self.assertTrue(receipt_path.is_file())
        self.assertEqual(unit_path.read_text(encoding="utf-8"), plan["content"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(unit_path.lstat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(receipt_path.lstat().st_mode), 0o600)
        self.assertEqual(self.calls, [["launchctl", "bootstrap", "gui/501", str(unit_path)]])

        # 3. Repeating identical install is idempotent ("unchanged") with no extra launchctl call
        self.calls.clear()
        again = service.manage_service(
            self.root, self.hub, action="install", bind="192.168.1.20", port=8771,
            yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(self.calls, [])

        # 4. Updating endpoint (--port 8772) boots out old unit and bootstraps updated unit
        self.calls.clear()
        updated = service.manage_service(
            self.root, self.hub, action="install", bind="192.168.1.20", port=8772,
            yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(updated["endpoint"], "192.168.1.20:8772")
        self.assertEqual(self.calls, [
            ["launchctl", "bootout", f"gui/501/{plan['label']}"],
            ["launchctl", "bootstrap", "gui/501", str(unit_path)],
        ])

        # 5. Dry-run uninstall touches nothing
        self.calls.clear()
        u_plan = service.manage_service(
            self.root, self.hub, action="uninstall", yes=False, home=self.home,
            platform="darwin", uid=501, runner=self.runner(),
        )
        self.assertTrue(u_plan["dry_run"])
        self.assertEqual(u_plan["status"], "would_remove")
        self.assertTrue(unit_path.exists())
        self.assertTrue(receipt_path.exists())
        self.assertEqual(self.calls, [])

        # 6. Apply uninstall (--yes) boots out and removes unit + receipt
        removed = service.manage_service(
            self.root, self.hub, action="uninstall", yes=True, home=self.home,
            platform="darwin", uid=501, runner=self.runner(),
        )
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(unit_path.exists())
        self.assertFalse(receipt_path.exists())
        self.assertEqual(self.calls, [["launchctl", "bootout", f"gui/501/{plan['label']}"]])

        # 7. Second uninstall is already_absent and invokes nothing
        self.calls.clear()
        absent = service.manage_service(
            self.root, self.hub, action="uninstall", yes=True, home=self.home,
            platform="darwin", uid=501, runner=self.runner(),
        )
        self.assertEqual(absent["status"], "already_absent")
        self.assertEqual(self.calls, [])

    def test_systemd_unit_generation_quoting_install_and_uninstall(self):
        spaced = self.top / "my mailbox %1"
        spaced.mkdir(mode=0o700)
        hub = spaced / "hub"
        plan = service.manage_service(
            spaced, hub, action="install", bind="10.0.0.5", port=8770,
            yes=False, home=self.home, xdg_config_home=self.xdg,
            platform="linux", python=self.python, runner=self.runner(),
        )
        self.assertEqual(plan["platform"], "systemd")
        unit_path = Path(plan["unit_path"])
        self.assertEqual(unit_path.parent, self.xdg / "systemd" / "user")
        self.assertTrue(unit_path.name.startswith("agent-huddle-hub-"))
        self.assertTrue(unit_path.name.endswith(".service"))
        self.assertIn("UMask=0077", plan["content"])
        self.assertIn("my mailbox %%1", plan["content"])
        self.assertIn('"--bind" "10.0.0.5" "--port" "8770"', plan["content"])
        self.assertFalse(unit_path.exists())

        installed = service.manage_service(
            spaced, hub, action="install", bind="10.0.0.5", port=8770,
            yes=True, home=self.home, xdg_config_home=self.xdg,
            platform="linux", python=self.python, runner=self.runner(),
        )
        self.assertEqual(installed["status"], "installed")
        self.assertEqual(self.calls, [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", plan["unit_name"]],
        ])

        self.calls.clear()
        removed = service.manage_service(
            spaced, hub, action="uninstall", yes=True, home=self.home, xdg_config_home=self.xdg,
            platform="linux", runner=self.runner(),
        )
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(unit_path.exists())
        self.assertEqual(self.calls, [
            ["systemctl", "--user", "disable", "--now", plan["unit_name"]],
            ["systemctl", "--user", "daemon-reload"],
        ])

    def test_default_loopback_and_saved_endpoint_and_bind_validation(self):
        # Default when no listen.json exists: 127.0.0.1:8770
        plan = service.manage_service(
            self.root, self.hub, action="install", yes=False, home=self.home,
            platform="darwin", python=self.python, uid=501, runner=self.runner(),
        )
        self.assertEqual(plan["endpoint"], "127.0.0.1:8770")

        # Saved endpoint in hub/listen.json is reused when --bind/--port are omitted
        self.hub.mkdir(mode=0o700)
        listen = self.hub / "listen.json"
        listen.write_text(json.dumps({"address": "100.64.0.9", "port": 9001}) + "\n", encoding="utf-8")
        os.chmod(listen, 0o600)
        reused = service.manage_service(
            self.root, self.hub, action="install", yes=False, home=self.home,
            platform="darwin", python=self.python, uid=501, runner=self.runner(),
        )
        self.assertEqual(reused["endpoint"], "100.64.0.9:9001")

        # Wildcard, public IP, DNS host, and invalid port are refused before touching anything
        for bad in ({"bind": "0.0.0.0"}, {"bind": "8.8.8.8"}, {"bind": "example.com"}, {"port": 70000}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                service.manage_service(
                    self.root, self.hub, action="install", yes=True, home=self.home,
                    platform="darwin", python=self.python, uid=501, runner=self.runner(), **bad,
                )
        self.assertEqual(self.calls, [])

    def test_refuses_foreign_modified_hardlinked_symlinked_and_tampered_receipt_units(self):
        plan = service.manage_service(
            self.root, self.hub, action="install", yes=False, home=self.home,
            platform="darwin", python=self.python, uid=501, runner=self.runner(),
        )
        unit_path = Path(plan["unit_path"])
        unit_path.parent.mkdir(parents=True, mode=0o700)

        # 1. Foreign file at unit_path with no receipt is refused on both install and uninstall
        unit_path.write_text("custom owner plist", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unmanaged|foreign"):
            service.manage_service(
                self.root, self.hub, action="install", yes=True, home=self.home,
                platform="darwin", python=self.python, uid=501, runner=self.runner(),
            )
        with self.assertRaisesRegex(ValueError, "unmanaged|foreign"):
            service.manage_service(
                self.root, self.hub, action="uninstall", yes=True, home=self.home,
                platform="darwin", uid=501, runner=self.runner(),
            )
        self.assertEqual(unit_path.read_text(encoding="utf-8"), "custom owner plist")
        unit_path.unlink()

        # 2. Install cleanly, then modify unit bytes -> refused on update AND refused on uninstall
        service.manage_service(
            self.root, self.hub, action="install", yes=True, home=self.home,
            platform="darwin", python=self.python, uid=501, runner=self.runner(),
        )
        self.calls.clear()
        unit_path.write_text("owner edited this plist", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            service.manage_service(
                self.root, self.hub, action="install", port=8775, yes=True, home=self.home,
                platform="darwin", python=self.python, uid=501, runner=self.runner(),
            )
        with self.assertRaisesRegex(ValueError, "changed"):
            service.manage_service(
                self.root, self.hub, action="uninstall", yes=True, home=self.home,
                platform="darwin", uid=501, runner=self.runner(),
            )
        self.assertEqual(unit_path.read_text(encoding="utf-8"), "owner edited this plist")
        self.assertEqual(self.calls, [])

        # 3. Restore exact bytes, add hard link -> refused without deleting
        unit_path.write_text(plan["content"], encoding="utf-8")
        twin = unit_path.with_name("twin.plist")
        try:
            os.link(unit_path, twin)
        except OSError:
            pass
        else:
            with self.assertRaises(ValueError):
                service.manage_service(
                    self.root, self.hub, action="uninstall", yes=True, home=self.home,
                    platform="darwin", uid=501, runner=self.runner(),
                )
            self.assertTrue(unit_path.exists())
            twin.unlink()

        # 4. Tamper receipt unit_path to point outside user unit dir -> refused
        outside = self.top / "outside.plist"
        outside.write_text(plan["content"], encoding="utf-8")
        receipt_path = self.hub / "service.json"
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        rec["unit_path"] = str(outside)
        receipt_path.write_text(json.dumps(rec), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "receipt"):
            service.manage_service(
                self.root, self.hub, action="uninstall", yes=True, home=self.home,
                platform="darwin", uid=501, runner=self.runner(),
            )
        self.assertTrue(outside.exists())

    def test_symlink_in_unit_directory_is_refused(self):
        real_dir = self.top / "real-agents"
        real_dir.mkdir(mode=0o700)
        (self.home / "Library").mkdir(mode=0o700)
        os.symlink(real_dir, self.home / "Library" / "LaunchAgents")
        with self.assertRaises(ValueError):
            service.manage_service(
                self.root, self.hub, action="install", yes=False, home=self.home,
                platform="darwin", python=self.python, uid=501, runner=self.runner(),
            )

    def test_manager_failure_rolls_back_fresh_install_and_restores_on_update(self):
        # 1. Fresh install fails bootstrap -> unit & receipt rolled back cleanly
        with self.assertRaisesRegex(ValueError, "rolled back"):
            service.manage_service(
                self.root, self.hub, action="install", yes=True, home=self.home,
                platform="darwin", python=self.python, uid=501,
                runner=self.runner([lambda argv: _fail(argv, 5, stderr="bootstrap failed")]),
            )
        agents_dir = self.home / "Library" / "LaunchAgents"
        self.assertEqual(list(agents_dir.iterdir()), [])
        self.assertFalse((self.hub / "service.json").exists())

        # 2. Install cleanly on 8770, then update to 8771 fails bootstrap -> previous 8770 unit & receipt restored
        self.calls.clear()
        installed = service.manage_service(
            self.root, self.hub, action="install", port=8770, yes=True, home=self.home,
            platform="darwin", python=self.python, uid=501, runner=self.runner(),
        )
        unit_path = Path(installed["unit_path"])
        receipt_path = Path(installed["receipt_path"])
        before_unit = unit_path.read_bytes()
        before_receipt = receipt_path.read_bytes()

        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "restored"):
            service.manage_service(
                self.root, self.hub, action="install", port=8771, yes=True, home=self.home,
                platform="darwin", python=self.python, uid=501,
                runner=self.runner([
                    lambda argv: _ok(argv),  # bootout old
                    lambda argv: _fail(argv, 5, stderr="bootstrap new failed"),  # bootstrap new
                    lambda argv: _ok(argv),  # re-bootstrap restored old
                ]),
            )
        self.assertEqual(unit_path.read_bytes(), before_unit)
        self.assertEqual(receipt_path.read_bytes(), before_receipt)

        # 3. Uninstall manager failure (unexpected error) keeps unit & receipt intact
        with self.assertRaisesRegex(ValueError, "launchctl"):
            service.manage_service(
                self.root, self.hub, action="uninstall", yes=True, home=self.home,
                platform="darwin", uid=501,
                runner=self.runner([lambda argv: _fail(argv, 1, stderr="permission denied")]),
            )
        self.assertTrue(unit_path.exists())
        self.assertTrue(receipt_path.exists())

        # 4. Uninstall treats already-unloaded bootout (exit 3 / could not find service) cleanly and removes unit
        removed = service.manage_service(
            self.root, self.hub, action="uninstall", yes=True, home=self.home,
            platform="darwin", uid=501,
            runner=self.runner([lambda argv: _fail(argv, 3, stderr="Boot-out failed: 3: No such process")]),
        )
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(unit_path.exists())
        self.assertFalse(receipt_path.exists())

    def test_windows_returns_foreground_guidance_without_writing(self):
        with self.assertRaisesRegex(ValueError, "foreground") as caught:
            service.manage_service(
                self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
                yes=True, home=self.home, platform="win32", python=self.python,
                runner=self.runner(),
            )
        self.assertIn("serve --bind 127.0.0.1 --port 8770", str(caught.exception))
        self.assertFalse(self.hub.exists())
        self.assertEqual(self.calls, [])

    def run_cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-huddle", *args]), redirect_stdout(out), redirect_stderr(err):
            code = cli.entrypoint()
        self.assertEqual(code, 0 if ok else 2, err.getvalue())
        return json.loads(out.getvalue() if ok else err.getvalue())

    def test_cli_serve_install_uninstall_wiring(self):
        # Initialize mailbox cleanly via CLI
        self.run_cli("--root", str(self.root), "init", "--project", "demo", "--agents", "builder", "reviewer")

        # --yes without --install/--uninstall/--rotate-cert is refused
        err = self.run_cli("--root", str(self.root), "serve", "--yes", ok=False)
        self.assertIn("--yes", err["error"])

        # --uninstall with --bind or --port is refused
        err = self.run_cli("--root", str(self.root), "serve", "--uninstall", "--port", "8771", ok=False)
        self.assertIn("--uninstall", err["error"])

        # --rotate-cert is reserved cleanly in the mutually exclusive group
        err = self.run_cli("--root", str(self.root), "serve", "--rotate-cert", ok=False)
        self.assertIn("rotate", err["error"])

        # Preview via CLI uses fake home and writes nothing
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg)}, clear=False):
            with mock.patch.object(service, "_default_platform", return_value="linux"):
                plan = self.run_cli("--root", str(self.root), "serve", "--install", "--bind", "127.0.0.1", "--port", "8770")
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["status"], "would_install")
        self.assertFalse(Path(plan["unit_path"]).exists())

    def test_systemd_update_restarts_and_rollback_restores_running_unit_and_linger_note(self):
        # 1. Preview notes missing loginctl enable-linger when linger file is absent
        linger_dir = self.top / "linger"
        linger_dir.mkdir(mode=0o700)
        plan_no_linger = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=False, home=self.home, xdg_config_home=self.xdg,
            platform="linux", python=self.python, runner=self.runner(),
            linger_dir=linger_dir, user="alice",
        )
        self.assertTrue(any("loginctl enable-linger" in n for n in plan_no_linger["notes"]))

        # When linger file exists for the user, the note is omitted
        (linger_dir / "alice").write_text("", encoding="utf-8")
        plan_with_linger = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=False, home=self.home, xdg_config_home=self.xdg,
            platform="linux", python=self.python, runner=self.runner(),
            linger_dir=linger_dir, user="alice",
        )
        self.assertEqual(plan_with_linger["notes"], [])

        # 2. Fresh install uses daemon-reload + enable --now
        installed = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=True, home=self.home, xdg_config_home=self.xdg,
            platform="linux", python=self.python, runner=self.runner(),
            linger_dir=linger_dir, user="alice",
        )
        unit_path = Path(installed["unit_path"])
        receipt_path = Path(installed["receipt_path"])
        before_unit = unit_path.read_bytes()
        before_receipt = receipt_path.read_bytes()
        self.assertEqual(self.calls, [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", installed["unit_name"]],
        ])

        # 3. Updating bind/port runs daemon-reload, enable, and explicit restart
        self.calls.clear()
        updated = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8771,
            yes=True, home=self.home, xdg_config_home=self.xdg,
            platform="linux", python=self.python, runner=self.runner(),
            linger_dir=linger_dir, user="alice",
        )
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(self.calls, [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", installed["unit_name"]],
            ["systemctl", "--user", "restart", installed["unit_name"]],
        ])
        updated_unit = unit_path.read_bytes()
        updated_receipt = receipt_path.read_bytes()

        # 4. Update failure restores prior unit + receipt AND restarts prior running service
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "restored"):
            service.manage_service(
                self.root, self.hub, action="install", bind="127.0.0.1", port=8772,
                yes=True, home=self.home, xdg_config_home=self.xdg,
                platform="linux", python=self.python, linger_dir=linger_dir, user="alice",
                runner=self.runner([
                    lambda argv: _ok(argv),  # daemon-reload new
                    lambda argv: _ok(argv),  # enable new
                    lambda argv: _fail(argv, 1, stderr="restart failed"),  # restart new
                    lambda argv: _ok(argv),  # daemon-reload restored
                    lambda argv: _ok(argv),  # restart restored
                ]),
            )
        self.assertEqual(unit_path.read_bytes(), updated_unit)
        self.assertEqual(receipt_path.read_bytes(), updated_receipt)
        self.assertEqual(self.calls[-2:], [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "restart", installed["unit_name"]],
        ])
        self.assertNotEqual(updated_unit, before_unit)
        self.assertNotEqual(updated_receipt, before_receipt)

    def test_interrupted_install_recovers_activation_and_receipt_write_failure_never_strands_unit(self):
        # 1. If writing the intent receipt fails before publishing the unit, no unit file is stranded as foreign
        plan = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=False, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        unit_path = Path(plan["unit_path"])
        receipt_path = Path(plan["receipt_path"])
        real_write = service._setup_write

        def fail_receipt(path, *args, **kwargs):
            if path == receipt_path:
                raise OSError("disk full")
            return real_write(path, *args, **kwargs)

        with mock.patch.object(service, "_setup_write", side_effect=fail_receipt):
            with self.assertRaisesRegex(OSError, "disk full"):
                service.manage_service(
                    self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
                    yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
                    runner=self.runner(),
                )
        self.assertFalse(unit_path.exists())
        self.assertFalse(receipt_path.exists())

        # Subsequent retry succeeds cleanly (not treated as foreign!)
        ok = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertEqual(ok["status"], "installed")

        # 2. Simulate crash after unit + intent receipt written (activated=False) before manager activation
        rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        rec["activated"] = False
        rec["previous_sha256"] = None
        receipt_path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        self.calls.clear()
        preview = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=False, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertEqual(preview["status"], "would_activate")
        self.assertEqual(self.calls, [])

        # Apply retries activation instead of falsely claiming unchanged, then marks activated=True
        recovered = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertEqual(recovered["status"], "installed")
        self.assertEqual(self.calls, [
            ["launchctl", "bootout", f"gui/501/{plan['label']}"],
            ["launchctl", "bootstrap", "gui/501", str(unit_path)],
        ])
        self.assertTrue(json.loads(receipt_path.read_text(encoding="utf-8"))["activated"])

        # After recovery, identical install is truly unchanged
        self.calls.clear()
        unchanged = service.manage_service(
            self.root, self.hub, action="install", bind="127.0.0.1", port=8770,
            yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
            runner=self.runner(),
        )
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(self.calls, [])

    def test_tls_readiness_checks_the_local_listener_again_on_unchanged_install(self):
        self.hub.mkdir(mode=0o700)
        cert, key = self.hub / "cert.pem", self.hub / "key.pem"
        tlspin.create(cert, key)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            address, port = listener.getsockname()
            args = dict(action="install", bind=address, port=port, home=self.home, platform="darwin",
                        python=self.python, uid=501, runner=self.runner())
            preview = service.manage_service(self.root, self.hub, **args)
            self.assertNotIn("readiness", preview)
            with mock.patch.object(service, "_READINESS_SECONDS", 0.12, create=True):
                offline = service.manage_service(self.root, self.hub, yes=True, **args)
            self.assertEqual(offline["status"], "installed")
            self.assertEqual(offline["readiness"], {"ready": False, "status": "unreachable"})
            original = Path(offline["receipt_path"]).read_bytes()
            calls = self.calls.copy()
            listener.listen(1)
            listener.settimeout(2)
            application_bytes = []

            def accept(context):
                try:
                    with listener.accept()[0] as conn, context.wrap_socket(conn, server_side=True) as tls:
                        tls.settimeout(2)
                        application_bytes.append(tls.recv(1))
                except ssl.SSLError:
                    pass  # A client rejecting another certificate closes during its handshake.

            def probe(context):
                # This handshake-only client closes immediately. TLS 1.3 session tickets can make the
                # server's first read try to write to a closed socket before it observes the EOF.
                context.num_tickets = 0
                worker = threading.Thread(target=accept, args=(context,))
                worker.start()
                try:
                    with mock.patch.object(service, "_READINESS_SECONDS", 1.0, create=True):
                        return service.manage_service(self.root, self.hub, yes=True, **args)
                finally:
                    worker.join(3)
                    self.assertFalse(worker.is_alive())

            verified = probe(tlspin.server_context(cert, key))
            self.assertEqual(verified["status"], "unchanged")
            self.assertEqual(verified["readiness"], {"ready": True, "status": "verified"})
            self.assertEqual(application_bytes, [b""])
            other_cert, other_key = self.top / "other.pem", self.top / "other.key"
            tlspin.create(other_cert, other_key)
            mismatched = probe(tlspin.server_context(other_cert, other_key))
            self.assertEqual(mismatched["readiness"], {"ready": False, "status": "certificate_rejected"})
            self.assertEqual(self.calls, calls)
            self.assertEqual(Path(offline["receipt_path"]).read_bytes(), original)

    def test_missing_service_certificate_does_not_connect_or_roll_back_activation(self):
        with mock.patch.object(service, "_READINESS_SECONDS", 0.1, create=True), \
                mock.patch.object(socket, "create_connection", side_effect=AssertionError("unexpected connection")):
            applied = service.manage_service(self.root, self.hub, action="install", yes=True, home=self.home,
                                             platform="linux", xdg_config_home=self.xdg, runner=self.runner())
        self.assertEqual(applied["readiness"], {"ready": False, "status": "certificate_unavailable"})
        self.assertTrue(json.loads(Path(applied["receipt_path"]).read_bytes())["activated"])

    def test_readiness_retries_until_delayed_hub_starts_and_respects_attempt_limit(self):
        self.hub.mkdir(mode=0o700)
        cert, key = self.hub / "cert.pem", self.hub / "key.pem"
        tlspin.create(cert, key)
        store = PairingStore(self.root / "network.sqlite3")
        store.initialize()

        # 1. Closed port stops after _READINESS_ATTEMPTS even with a generous timeout
        with socket.socket() as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            port = probe_sock.getsockname()[1]
        attempts = 0
        real_connect = socket.create_connection

        def counting_connect(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            self.assertEqual(kwargs.get("source_address"), ("127.0.0.1", 0))
            return real_connect(*args, **kwargs)

        with mock.patch.object(service, "_READINESS_SECONDS", 5.0, create=True), \
                mock.patch.object(service, "_READINESS_ATTEMPTS", 3, create=True), \
                mock.patch.object(service, "_READINESS_INTERVAL", 0.01, create=True), \
                mock.patch.object(socket, "create_connection", side_effect=counting_connect):
            res = service.manage_service(
                self.root, self.hub, action="install", bind="127.0.0.1", port=port,
                yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
                runner=self.runner(),
            )
        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["readiness"], {"ready": False, "status": "unreachable"})
        self.assertEqual(attempts, 3)

        # 2. Delayed listener startup (starts refusing, then binds & serves) converges within retry budget
        with socket.socket() as delayed:
            delayed.bind(("127.0.0.1", 0))
            srv_port = delayed.getsockname()[1]
            delayed.settimeout(2)
            srv_ctx = tlspin.server_context(cert, key)
            first_refused = threading.Event()
            listening = threading.Event()
            delayed_attempts = 0

            def counting_delayed(*args, **kwargs):
                nonlocal delayed_attempts
                delayed_attempts += 1
                try:
                    return real_connect(*args, **kwargs)
                except OSError:
                    if delayed_attempts == 1:
                        first_refused.set()
                        listening.wait(2)
                    raise

            def serve_later():
                if not first_refused.wait(2):
                    return
                delayed.listen(1)
                listening.set()
                try:
                    with delayed.accept()[0] as conn, srv_ctx.wrap_socket(conn, server_side=True) as tls:
                        tls.settimeout(2)
                        tls.recv(1)
                except (ssl.SSLError, OSError):
                    pass

            worker = threading.Thread(target=serve_later)
            worker.start()
            try:
                with mock.patch.object(service, "_READINESS_SECONDS", 2.0, create=True), \
                        mock.patch.object(service, "_READINESS_ATTEMPTS", 20, create=True), \
                        mock.patch.object(service, "_READINESS_INTERVAL", 0.01, create=True), \
                        mock.patch.object(socket, "create_connection", side_effect=counting_delayed):
                    updated = service.manage_service(
                        self.root, self.hub, action="install", bind="127.0.0.1", port=srv_port,
                        yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
                        runner=self.runner(),
                    )
            finally:
                first_refused.set()
                worker.join(3)
                self.assertFalse(worker.is_alive())
            self.assertTrue(listening.is_set())
            self.assertGreaterEqual(delayed_attempts, 2)
            self.assertEqual(updated["status"], "updated")
            self.assertEqual(updated["readiness"], {"ready": True, "status": "verified"})

    def test_readiness_reports_tls_error_on_non_tls_listener_and_invalid_rotated_pin(self):
        self.hub.mkdir(mode=0o700)
        cert, key = self.hub / "cert.pem", self.hub / "key.pem"
        tlspin.create(cert, key)
        with socket.socket() as plain:
            plain.bind(("127.0.0.1", 0))
            plain.listen(1)
            plain.settimeout(2)
            port = plain.getsockname()[1]

            def respond_plain():
                try:
                    with plain.accept()[0] as conn:
                        conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                except OSError:
                    pass

            worker = threading.Thread(target=respond_plain)
            worker.start()
            try:
                with mock.patch.object(service, "_READINESS_SECONDS", 1.0, create=True):
                    res = service.manage_service(
                        self.root, self.hub, action="install", bind="127.0.0.1", port=port,
                        yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
                        runner=self.runner(),
                    )
            finally:
                worker.join(3)
                self.assertFalse(worker.is_alive())
        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["readiness"], {"ready": False, "status": "tls_error"})
        self.assertTrue(Path(res["unit_path"]).is_file())
        self.assertTrue(json.loads(Path(res["receipt_path"]).read_bytes())["activated"])

        # Tampered/unrotated pin mismatch in network.sqlite3 -> certificate_unavailable, never connects
        store = PairingStore(self.root / "network.sqlite3")
        store.initialize()
        with store._connection(operator=True) as db:
            db.execute("CREATE TABLE identity_rotation(singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                       "token TEXT, pin TEXT NOT NULL, machines INTEGER NOT NULL, invites INTEGER NOT NULL)")
            db.execute("INSERT INTO identity_rotation VALUES(1, NULL, ?, 0, 0)", ("0" * 64,))
        with mock.patch.object(service, "_READINESS_SECONDS", 0.05, create=True), \
                mock.patch.object(socket, "create_connection", side_effect=AssertionError("unexpected connection")):
            mismatch_pin = service.manage_service(
                self.root, self.hub, action="install", bind="127.0.0.1", port=port,
                yes=True, home=self.home, platform="darwin", python=self.python, uid=501,
                runner=self.runner(),
            )
        self.assertEqual(mismatch_pin["status"], "unchanged")
        self.assertEqual(mismatch_pin["readiness"], {"ready": False, "status": "certificate_unavailable"})

    def test_cli_serve_install_yes_reports_verified_readiness_with_mocked_manager(self):
        self.run_cli("--root", str(self.root), "init", "--project", "demo", "--agents", "builder", "reviewer")
        self.hub.mkdir(mode=0o700)
        cert, key = self.hub / "cert.pem", self.hub / "key.pem"
        tlspin.create(cert, key)
        store = PairingStore(self.root / "network.sqlite3")
        store.initialize()
        with server.PairingServer(("127.0.0.1", 0), cert_file=cert, key_file=key, store=store) as hub_srv:
            hub_srv.timeout = 2
            port = hub_srv.server_port
            worker = threading.Thread(target=hub_srv.handle_request)
            worker.start()
            try:
                with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg)}, clear=False), \
                        mock.patch.object(service, "_default_platform", return_value="linux"), \
                        mock.patch.object(service, "_default_runner", side_effect=self.runner()), \
                        mock.patch.object(service, "_READINESS_SECONDS", 1.0, create=True):
                    applied = self.run_cli(
                        "--root", str(self.root), "serve", "--install", "--bind", "127.0.0.1",
                        "--port", str(port), "--yes",
                    )
            finally:
                worker.join(3)
                self.assertFalse(worker.is_alive())
        self.assertEqual(applied["status"], "installed")
        self.assertEqual(applied["readiness"], {"ready": True, "status": "verified"})
        self.assertEqual(self.calls, [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", applied["unit_name"]],
        ])

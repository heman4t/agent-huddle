"""Tests for N5 user login service unit planning, installation, rollback, and removal."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agent_huddle import cli, service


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

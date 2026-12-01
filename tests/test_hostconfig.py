"""Reversible user-level host setup, exercised only in disposable directories."""
import json
import hashlib
import stat
import threading
from types import SimpleNamespace
from agent_huddle import hostconfig
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


class NativeRegistrationTests(unittest.TestCase):
    def test_native_registration_runs_only_in_a_scratch_home_and_checks_the_result(self):
        from agent_huddle import hostconfig

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            config = base / "owner" / ".claude.json"
            program = Path(sys.executable)
            server = {"type": "stdio", "command": str(program),
                      "args": ["-I", "-m", "agent_huddle", "mcp", "--host", "claude-code"], "env": {}}
            argv = (str(program), "stub host", "mcp", "add")
            change = hostconfig.Edit(config, None, json.dumps({"mcpServers": {"agent-huddle": server}}).encode(),
                                     "claude-code", argv)
            for same in (True, False):
                with self.subTest(same=same):
                    def write_registration(command, *, cwd, env, **kwargs):
                        self.assertEqual(tuple(command), argv)
                        self.assertEqual(Path(env["USERPROFILE"]), Path(env["HOME"]))
                        self.assertEqual(Path(env["HOME"]), Path(cwd))
                        self.assertNotEqual(Path(cwd), config.parent)
                        self.assertNotIn("TEST_OWNER_TOKEN", env)
                        actual = server if same else dict(server, command="different-program")
                        (Path(cwd) / ".claude.json").write_text(json.dumps({"mcpServers": {"agent-huddle": actual}}))
                        return mock.Mock(returncode=0, stdout="", stderr="")

                    with mock.patch.dict(os.environ, TEST_OWNER_TOKEN="test-only"), \
                            mock.patch.object(hostconfig.subprocess, "run", side_effect=write_registration):
                        if same:
                            hostconfig._verify_native(change)
                        else:
                            with self.assertRaisesRegex(ValueError, "registration"):
                                hostconfig._verify_native(change)
                    self.assertFalse(config.exists())

    def test_toml_parser_reads_quoted_tables_and_rejects_redefinitions(self):
        from agent_huddle import hostconfig

        self.assertEqual(hostconfig._parse_toml('["mcp_servers"."agent-huddle"]\nn=1'),
                         {"mcp_servers": {"agent-huddle": {"n": 1}}})
        with self.assertRaises(ValueError):
            hostconfig._parse_toml("n=1\nn=2")


class SetupReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.state = self.home / "state" / "agent-huddle" / "setup"
        self.existing = self.home / ".claude" / "settings.json"
        self.existing.parent.mkdir()
        self.original = b'{\r\n  "title": "caf\xc3\xa9"\r\n}\r\n'
        self.existing.write_bytes(self.original)
        self.new = self.home / ".gemini" / "settings.json"
        self.edits = [self.edit(self.existing, self.original, b'{"first":true}\n'),
                      self.edit(self.new, None, b'{"second":true}\n')]
        self.args = {"home": self.home, "allowed_paths": {e.path for e in self.edits}}

    @staticmethod
    def edit(path, before, after):
        return SimpleNamespace(path=path, before=before, after=after, host="example", command="ignored")

    def apply(self, edits=None):
        return hostconfig.apply_edits(self.state, self.edits if edits is None else edits, **self.args)

    def undo(self, yes=True):
        return hostconfig.undo_edits(self.state, yes=yes, **self.args)

    def test_backup_restores_original_bytes_and_permissions_and_removes_new_file(self):
        if os.name != "nt":
            self.existing.chmod(0o640)
        self.assertEqual(hostconfig.read_receipt(self.state)["files"], {})
        self.assertTrue(self.undo(False)["dry_run"])
        self.assertFalse(self.state.exists())
        applied = self.apply()
        self.assertCountEqual(applied["applied"], map(str, (self.existing, self.new)))
        self.assertCountEqual(self.apply()["unchanged"], applied["applied"])
        row = hostconfig.read_receipt(self.state)["files"][str(self.existing)]
        backup = self.state / row["backup"]
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(row["before"], hashlib.sha256(self.original).hexdigest())
        self.assertEqual(row["backup_sha256"], row["before"])
        self.assertEqual(row["after"], hashlib.sha256(self.edits[0].after).hexdigest())
        self.assertEqual(row["host"], "example")
        if os.name != "nt":
            for file in (Path(applied["receipt"]), backup, self.new):
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            for directory in (self.state, backup.parent):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.existing.stat().st_mode), 0o640)
        preview = self.undo(False)
        self.assertEqual(preview["restored"], [str(self.existing)])
        self.assertEqual(preview["removed"], [str(self.new)])
        self.assertEqual(self.existing.read_bytes(), self.edits[0].after)
        self.assertEqual(self.undo()["removed"], [str(self.new)])
        self.assertEqual(self.existing.read_bytes(), self.original)
        self.assertFalse(self.new.exists())
        self.assertEqual(hostconfig.read_receipt(self.state)["files"], {})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.existing.stat().st_mode), 0o640)

    def test_undo_keeps_user_changes_and_a_later_undo_can_finish(self):
        self.apply()
        edited = self.edits[0].after + b"\n"
        self.existing.write_bytes(edited)
        self.assertEqual(self.undo()["kept"], [str(self.existing)])
        self.assertEqual(self.existing.read_bytes(), edited)
        self.assertEqual(set(hostconfig.read_receipt(self.state)["files"]), {str(self.existing)})
        self.existing.write_bytes(self.edits[0].after)
        self.assertEqual(self.undo()["restored"], [str(self.existing)])
        self.assertEqual(self.existing.read_bytes(), self.original)

    def test_receipt_is_saved_before_settings_and_interruption_can_resume(self):
        original_replace = os.replace
        def pause(src, dst):
            if Path(dst) == self.existing:
                self.assertIn(str(self.existing), hostconfig.read_receipt(self.state)["files"])
                raise OSError("interrupted")
            original_replace(src, dst)
        with mock.patch.object(os, "replace", side_effect=pause), self.assertRaisesRegex(OSError, "interrupted"):
            self.apply()
        self.assertEqual(self.existing.read_bytes(), self.original)
        self.assertCountEqual(self.apply()["applied"], map(str, (self.existing, self.new)))
        self.undo()
        self.assertEqual(self.existing.read_bytes(), self.original)

    def test_stale_plan_does_not_apply_any_file(self):
        self.new.parent.mkdir()
        self.new.write_bytes(b"already here")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.apply()
        self.assertEqual(self.existing.read_bytes(), self.original)
        self.assertEqual(self.new.read_bytes(), b"already here")
        self.assertEqual(hostconfig.read_receipt(self.state)["files"], {})

    def test_second_setup_does_not_replace_first_setups_receipt(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []
        original_replace = os.replace
        def pause(src, dst):
            if Path(dst) == self.existing:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test timed out")
            original_replace(src, dst)
        def first():
            try:
                self.apply(self.edits[:1])
            except BaseException as error:
                errors.append(error)
        with mock.patch.object(os, "replace", side_effect=pause):
            thread = threading.Thread(target=first)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(ValueError, "another setup"):
                    self.apply(self.edits[1:])
            finally:
                release.set()
                thread.join(5)
        self.assertEqual(errors, [])
        self.apply(self.edits[1:])
        self.assertEqual(set(hostconfig.read_receipt(self.state)["files"]), set(map(str, self.args["allowed_paths"])))

    def test_updating_an_installed_config_still_undoes_to_the_first_backup(self):
        self.apply(self.edits[:1])
        update = self.edit(self.existing, self.edits[0].after, b'{"updated": true}\n')
        self.apply([update])
        self.assertEqual(self.existing.read_bytes(), update.after)
        self.undo()
        self.assertEqual(self.existing.read_bytes(), self.original)

    def test_altered_backup_or_invalid_path_is_refused_before_restoring(self):
        applied = self.apply()
        receipt = Path(applied["receipt"])
        value = json.loads(receipt.read_bytes())
        row = value["files"][str(self.existing)]
        backup = self.state / row["backup"]
        foreign = self.home / "keep.txt"
        foreign.write_bytes(self.original)
        row["backup"] = str(foreign)
        receipt.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "backup"):
            self.undo()
        self.assertEqual(foreign.read_bytes(), self.original)
        self.assertTrue(self.new.exists())
        row["backup"] = str(backup.relative_to(self.state))
        receipt.write_text(json.dumps(value), encoding="utf-8")
        backup.write_bytes(b"edited backup")
        with self.assertRaisesRegex(ValueError, "backup"):
            self.undo()
        self.assertEqual(self.existing.read_bytes(), self.edits[0].after)
        self.assertTrue(self.new.exists())
        backup.write_bytes(self.original)
        value["files"][str(foreign)] = value["files"].pop(str(self.new))
        receipt.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.undo()
        self.assertEqual(foreign.read_bytes(), self.original)

    @unittest.skipIf(os.name == "nt", "creating symlinks may need a developer account")
    def test_refuses_symlinks_in_config_or_backup_paths(self):
        self.new.parent.symlink_to(self.existing.parent)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.apply()
        self.new.parent.unlink()
        applied = self.apply()
        row = hostconfig.read_receipt(self.state)["files"][str(self.existing)]
        backup = self.state / row["backup"]
        elsewhere = self.home / "other"
        backup.rename(elsewhere)
        backup.symlink_to(elsewhere)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.undo()
        self.assertTrue(Path(applied["receipt"]).is_file())
        self.assertEqual(self.existing.read_bytes(), self.edits[0].after)

    def test_only_supplied_host_policy_changes_on_repeat_apply(self):
        hostconfig.apply_edits(self.state, self.edits, policy={"first": "written"}, **self.args)
        hostconfig.apply_edits(self.state, [], policy={"second": "omitted: shared"}, **self.args)
        self.apply()
        self.assertEqual(hostconfig.read_receipt(self.state)["policy"],
                         {"first": "written", "second": "omitted: shared"})

    def test_external_codex_home_and_private_machine_key_require_exact_allowlist_paths(self):
        with tempfile.TemporaryDirectory() as external:
            root = Path(external).resolve()
            codex = root / "custom-codex" / "config.toml"
            key = root / "private-state" / "agent-huddle" / "machine.key"
            self.args["allowed_paths"].update((codex, key))
            edits = [self.edit(codex, None, b"[mcp_servers]\n"),
                     SimpleNamespace(path=key, before=None, after=b"first generated key", host="machine")]
            self.apply(edits)
            self.assertEqual(codex.read_bytes(), edits[0].after)
            self.assertEqual(key.read_bytes(), edits[1].after)
            foreign = root / "different" / "config.toml"
            with self.assertRaisesRegex(ValueError, "allowed paths"):
                self.apply([self.edit(foreign, None, b"never")])
            self.assertFalse(foreign.exists())
            self.undo()
            self.assertFalse(codex.exists())
            self.assertFalse(key.exists())

    def test_interrupted_machine_key_creation_can_resume_with_a_fresh_secret(self):
        key = self.home / ".config" / "agent-huddle" / "machine.key"
        self.args["allowed_paths"].add(key)
        def machine(value):
            return SimpleNamespace(path=key, before=None, after=value, host="machine")
        with mock.patch.object(hostconfig, "_place", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.apply([machine(b"first")])
        self.assertIn(str(key), hostconfig.read_receipt(self.state)["files"])
        self.assertFalse(key.exists())
        self.assertEqual(self.apply([machine(b"second")])["applied"], [str(key)])
        self.assertEqual(key.read_bytes(), b"second")
        self.assertEqual(self.apply([machine(b"second")])["unchanged"], [str(key)])
        self.assertEqual(self.undo()["removed"], [str(key)])

    def test_undo_after_interrupted_upgrade_restores_first_backup(self):
        self.apply(self.edits[:1])
        update = self.edit(self.existing, self.edits[0].after, b"updated")
        replace = os.replace
        def stop(src, dst):
            if Path(dst) == self.existing:
                raise OSError("stopped")
            replace(src, dst)
        with mock.patch.object(os, "replace", side_effect=stop), self.assertRaises(OSError):
            self.apply([update])
        self.assertEqual(self.existing.read_bytes(), self.edits[0].after)
        self.assertEqual(self.undo()["restored"], [str(self.existing)])
        self.assertEqual(self.existing.read_bytes(), self.original)

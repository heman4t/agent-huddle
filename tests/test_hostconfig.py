"""Reversible user-level host setup, exercised only in disposable directories."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import venv

from agent_huddle import hostconfig


class NativeRegistrationTests(unittest.TestCase):
    def test_native_registration_runs_only_in_a_scratch_home_and_checks_the_result(self):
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
        row["backup"] = backup.relative_to(self.state).as_posix()
        receipt.write_text(json.dumps(value), encoding="utf-8")
        backup.write_bytes(b"edited backup")
        with self.assertRaisesRegex(ValueError, "backup is missing or changed"):
            self.undo()
        self.assertEqual(self.existing.read_bytes(), self.edits[0].after)
        self.assertTrue(self.new.exists())
        backup.write_bytes(self.original)
        value["files"][str(foreign)] = value["files"].pop(str(self.new))
        receipt.write_text(json.dumps(value), encoding="utf-8")
        result = self.undo()
        self.assertEqual(result["kept"], [str(foreign)])
        self.assertEqual(result["restored"], [str(self.existing)])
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

    def test_a_hard_linked_config_is_never_replaced_or_restored(self):
        other = self.home / "dotfiles-settings.json"
        os.link(self.existing, other)
        with self.assertRaisesRegex(ValueError, "hard-linked"):
            self.apply()
        self.assertEqual(hostconfig.read_receipt(self.state)["files"], {})
        self.assertEqual(other.read_bytes(), self.original)
        other.unlink()
        self.apply()
        os.link(self.existing, other)
        # Undo keeps that file, says why, and undoes the rest.
        for yes in (False, True):
            with self.subTest(yes=yes):
                result = self.undo(yes)
                self.assertEqual((result["kept"], result["removed"]), ([str(self.existing)], [str(self.new)]))
                self.assertTrue(any(str(self.existing) in note and "hard-linked" in note for note in result["notes"]))
        self.assertFalse(self.new.exists())
        self.assertEqual(other.read_bytes(), self.edits[0].after)
        self.assertEqual(self.existing.stat().st_nlink, 2)
        other.unlink()
        self.assertEqual(self.undo()["restored"], [str(self.existing)])
        self.assertEqual(self.existing.read_bytes(), self.original)

    @unittest.skipIf(os.name == "nt", "Windows publishes a new file by renaming it, which leaves no second name")
    def test_only_the_staged_name_a_killed_first_install_left_counts_as_a_second_link(self):
        data = b'{"second":true}\n'
        self.new.parent.mkdir()
        self.new.write_bytes(data)
        staged = self.new.with_name(".huddle-setup-killed")
        os.link(self.new, staged)
        pending = {"before": None, "previous": None, "after": hashlib.sha256(data).hexdigest()}
        self.assertEqual(hostconfig._config_bytes(self.new, row=pending)[0], data)
        finished = {key: value for key, value in pending.items() if key != "previous"}
        for row in (None, finished, dict(pending, before=pending["after"]), dict(pending, previous=pending["after"]),
                    dict(pending, after=hashlib.sha256(b"other bytes").hexdigest())):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "hard-linked"):
                hostconfig._config_bytes(self.new, row=row, recover=True)
        # The other name must be a staged name, beside the file, and the only other one.
        for other in (self.new.with_name("dotfiles.json"), self.home / ".huddle-setup-elsewhere"):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "hard-linked"):
                staged.rename(other)
                try:
                    hostconfig._config_bytes(self.new, row=pending, recover=True)
                finally:
                    other.rename(staged)
        third = self.new.with_name(".huddle-setup-third")
        os.link(self.new, third)
        with self.assertRaisesRegex(ValueError, "hard-linked"):
            hostconfig._config_bytes(self.new, row=pending, recover=True)
        third.unlink()
        self.assertEqual(self.new.stat().st_nlink, 2)
        self.assertEqual(hostconfig._config_bytes(self.new, row=pending, recover=True)[0], data)
        self.assertFalse(staged.exists())
        self.assertEqual((self.new.stat().st_nlink, self.new.read_bytes()), (1, data))

    def test_a_read_only_config_is_refused_before_anything_is_written(self):
        # Windows cannot replace a read-only file, and its owner made it read-only on purpose.
        self.existing.chmod(0o444)
        self.addCleanup(self.existing.chmod, 0o644)
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.apply()
        self.assertEqual(hostconfig.read_receipt(self.state)["files"], {})
        self.assertEqual(self.existing.read_bytes(), self.original)
        self.assertFalse(self.new.exists())
        self.existing.chmod(0o644)
        self.apply()
        self.existing.chmod(0o444)
        # Undo keeps that file, says why, and undoes the rest.
        for yes in (False, True):
            with self.subTest(yes=yes):
                result = self.undo(yes)
                self.assertEqual((result["kept"], result["removed"]), ([str(self.existing)], [str(self.new)]))
                self.assertTrue(any(str(self.existing) in note and "read-only" in note for note in result["notes"]))
        self.assertEqual(self.existing.read_bytes(), self.edits[0].after)
        self.assertFalse(self.new.exists())
        self.existing.chmod(0o644)
        self.undo()
        self.assertEqual(self.existing.read_bytes(), self.original)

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

    def test_receipt_reuses_the_original_backup_with_another_spelling_of_codex_home(self):
        with tempfile.TemporaryDirectory() as external:
            folder = Path(external).resolve() / "Custom-Codex"
            folder.mkdir()
            other = folder.with_name("CUSTOM-CODEX")
            if not other.is_dir() or not folder.samefile(other):
                self.skipTest("alternate case denotes another folder on this filesystem")
            path = folder / "config.toml"
            alternate = other / path.name
            original = b"# local settings\n"
            path.write_bytes(original)
            self.args["allowed_paths"] = {path}
            python = self.home / "python"
            plan, _ = hostconfig.make_plan(self.home, python, ("codex",), folder, {})
            self.apply(plan)
            installed = path.read_bytes()
            self.args["allowed_paths"] = {alternate}
            self.assertEqual(self.undo(False)["restored"], [str(path)])
            files = hostconfig.read_receipt(self.state)["files"]
            owned = hostconfig.owned_setup_files(files, **self.args)
            self.assertIs(owned[alternate], files[str(path)])
            repeat, _ = hostconfig.make_plan(self.home, python, ("codex",), other, owned)
            self.assertEqual(repeat, [])
            self.apply([self.edit(alternate, installed, installed + b"\n")])
            updated = hostconfig.read_receipt(self.state)["files"]
            self.assertEqual(list(updated), [str(path)])
            self.assertEqual(updated[str(path)]["backup"], files[str(path)]["backup"])
            self.assertNotIn("previous", updated[str(path)])
            self.assertEqual(self.undo()["restored"], [str(path)])
            self.assertEqual(path.read_bytes(), original)

    @unittest.skipIf(os.name == "nt", "creating symlinks may require Windows developer mode")
    def test_receipt_rejects_a_symlink_spelling_and_an_unrelated_parent(self):
        codex = self.home / "codex" / "config.toml"
        self.args["allowed_paths"] = {codex}
        self.apply([self.edit(codex, None, b"registered")])
        alias = self.home / "alias"
        alias.symlink_to(codex.parent, target_is_directory=True)
        self.args["allowed_paths"] = {alias / codex.name}
        self.assertEqual(self.undo()["kept"], [str(codex)])
        self.assertEqual(codex.read_bytes(), b"registered")
        alias.unlink()
        alias.mkdir()
        alias_config = alias / codex.name
        os.link(codex, alias_config)
        self.assertEqual(self.undo()["kept"], [str(codex)])
        self.assertEqual(codex.read_bytes(), b"registered")
        self.assertEqual(alias_config.read_bytes(), b"registered")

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


class HostFormatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.codex = self.home / 'other-codex-home'
        self.python = self.home / 'Python "space" ü' / 'python' if os.name != 'nt' else self.home / 'Python ü' / 'python.exe'
        self.native = self.home / 'bin'
        self.which = mock.patch('shutil.which', side_effect=lambda name: str(self.native / name))
        self.which.start()
        self.addCleanup(self.which.stop)

    def plan(self, names, owned=None, **kwargs):
        return hostconfig.make_plan(self.home, self.python, tuple(names), self.codex, owned or {}, **kwargs)

    def config(self, relative, data):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_one_stdio_entry_per_host_no_global_policy_and_no_writes(self):
        self.config('.gemini/config/mcp_config.json', b'{"theme":"keep"}')
        self.config('.claude/settings.json', b'{"permissions":{"allow":["Read"]}}')
        self.config('.cursor/cli-config.json', b'{"permissions":{"allow":[]}}')
        self.config('.cursor/permissions.json', b'{"mcpAllowlist":["another"]}')
        self.config('.gemini/antigravity-cli/settings.json', b'{"permissions":{"allow":[]}}')
        snapshot = lambda: {p: p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        before = snapshot()
        names = ('claude-code','codex','gemini-cli','antigravity','cursor')
        edits, notes = self.plan(names)
        self.assertEqual(snapshot(), before)
        self.assertEqual({e.host for e in edits}, set(names))
        self.assertEqual(len(edits), len(names))
        for edit in edits:
            self.assertIn(hostconfig.approval_policy(edit.host, False), notes)
            if edit.host == 'codex':
                table = hostconfig._parse_toml(edit.after.decode())['mcp_servers']['agent-huddle']
                self.assertEqual(edit.path, self.codex/'config.toml')
            else:
                obj = json.loads(edit.after)
                table = obj['mcpServers']['agent-huddle']
                if edit.host == 'antigravity':
                    self.assertEqual(obj['theme'],'keep')
            self.assertEqual(table['command'],str(self.python))
            args = ['-I','-m','agent_huddle','mcp','--host',edit.host]
            self.assertEqual(table['args'],args + (['--workspace', '${workspaceFolder}'] if edit.host=='cursor' else []))
            self.assertNotIn('trust',table)
            self.assertNotIn('default_tools_approval_mode',table)
            if edit.host == 'claude-code':
                self.assertEqual(edit.command,(str(self.native/'claude'),'mcp','add','-s','user','agent-huddle','--',
                                                str(self.python),*args))
                self.assertEqual((table['type'],table['env']),('stdio',{}))
            elif edit.host == 'gemini-cli':
                self.assertEqual(edit.command,(str(self.native/'gemini'),'mcp','add','-s','user','agent-huddle',
                                                str(self.python),'--',*args))
            else:
                self.assertEqual(edit.command,())

    def test_explicit_permission_is_limited_to_gemini_server_object(self):
        self.config('.gemini/antigravity/mcp_config.json',b'{}')
        names = ('claude-code','codex','gemini-cli','antigravity','cursor')
        edits, notes = self.plan(names,allow=True)
        for edit in edits:
            self.assertIn(hostconfig.approval_policy(edit.host, True),notes)
            if edit.host=='gemini-cli':
                self.assertIs(json.loads(edit.after)['mcpServers']['agent-huddle']['trust'],True)
                self.assertIn('--trust', edit.command)
            else:
                self.assertNotIn(b'default_tools_approval_mode',edit.after)
                self.assertNotIn(b'permissions',edit.after)

    def test_the_policy_texts_say_setup_writes_no_automatic_approval_but_gemini_trust(self):
        # A server name is visible to the host and does not prove who registered it, so no approval is keyed by it.
        for host in ('claude-code', 'codex', 'cursor', 'antigravity'):
            for allow in (True, False):
                self.assertIn('setup writes no automatic approval', hostconfig.approval_policy(host, allow))
        codex = hostconfig.approval_policy('codex')
        self.assertIn('approval_policy = "on-request"', codex)
        self.assertIn('approval_policy = "never"', codex)
        trusted = hostconfig.approval_policy('gemini-cli', True)
        self.assertIn('registered server object', trusted)
        self.assertIn('--no-allow', trusted)
        self.assertIn('setup writes no automatic approval', hostconfig.approval_policy('gemini-cli', False))
        for text in ('setup writes no automatic approval for claude code, codex, cursor or antigravity',
                     'approval_policy = "on-request"', 'approval_policy = "never"', '--no-allow'):
            self.assertIn(text, ' '.join(hostconfig.__doc__.lower().split()))

    def test_json_and_toml_collisions_and_invalid_json_return_manual_snippet(self):
        cursor = self.config('.cursor/mcp.json', b'{// a comment\n"mcpServers":{}}')
        before = cursor.read_bytes()
        with self.assertRaises(ValueError) as raised:
            self.plan(['cursor'])
        for value in (str(cursor),'agent-huddle','--workspace'):
            self.assertIn(value,str(raised.exception))
        self.assertEqual(cursor.read_bytes(),before)
        for content in (b'{"mcpServers":{"agent-huddle":{"command":"other"}}}',b'{"mcpServers":0}',b'[]',
                        b'{"mcpServers":{},"mcpServers":{}}'):
            with self.subTest(content=content):
                cursor.write_bytes(content)
                with self.assertRaises(ValueError):
                    self.plan(['cursor'])
                self.assertEqual(cursor.read_bytes(),content)
        codex = self.config('other-codex-home/config.toml', b'[mcp_servers."agent-huddle"]\ncommand = "other"\n')
        with self.assertRaises(ValueError):
            self.plan(['codex'])
        self.assertIn(b'other',codex.read_bytes())

    def test_codex_appends_without_touching_original_bytes_and_requires_receipt_for_existing_registration(self):
        original = b'# keep me\r\nmodel = "my-model"\r\n'
        path = self.config('other-codex-home/config.toml',original)
        (edit,), _ = self.plan(['codex'])
        self.assertEqual(edit.before,original)
        self.assertTrue(edit.after.startswith(original))
        path.write_bytes(edit.after)
        with self.assertRaises(ValueError):
            self.plan(['codex'])
        owned = {path:{'after':hashlib.sha256(edit.after).hexdigest()}}
        edits,_ = self.plan(['codex'], owned)
        self.assertEqual(edits,[])
        path.write_bytes(edit.after+b'# independently edited\n')
        with self.assertRaises(ValueError):
            self.plan(['codex'], owned)

    def test_antigravity_ambiguous_or_missing_config_is_reported_and_native_binary_absence_is_actionable(self):
        for existing in (False,True):
            if existing:
                for suffix in ('config','antigravity'):
                    self.config(f'.gemini/{suffix}/mcp_config.json',b'{}')
            edits, notes = self.plan(['antigravity'])
            self.assertFalse(edits)
            self.assertIn('mcp_config.json',' '.join(notes))
        with mock.patch('shutil.which',return_value=None):
            edits,notes = self.plan(['claude-code','gemini-cli'])
            self.assertFalse(edits)
            for name in ('claude','gemini'):
                self.assertIn(name+' mcp add', ' '.join(notes))

    def test_owner_can_enable_and_disable_gemini_entry_trust_while_other_servers_stay_unchanged(self):
        path = self.config('.gemini/settings.json',b'{"mcpServers":{"other":{"trust":false}},"theme":"keep"}')
        (first,), _ = self.plan(['gemini-cli'])
        path.write_bytes(first.after)
        for allow in (True, False):
            previous = path.read_bytes()
            owned = {path: {'after':hashlib.sha256(previous).hexdigest()}}
            with self.assertRaises(ValueError):
                self.plan(['gemini-cli'],allow=allow)
            (edit,), _ = self.plan(['gemini-cli'],owned,allow=allow)
            self.assertEqual(edit.before,previous)
            obj = json.loads(edit.after)
            self.assertEqual(obj['theme'],'keep')
            self.assertEqual(obj['mcpServers']['other'],{'trust':False})
            self.assertEqual(obj['mcpServers']['agent-huddle'].get('trust'),True if allow else None)
            self.assertEqual('--trust' in edit.command,allow)
            path.write_bytes(edit.after)
            same = {path: {'after':hashlib.sha256(edit.after).hexdigest()}}
            self.assertEqual(self.plan(['gemini-cli'],same,allow=allow)[0],[])

    def test_a_batch_file_registrar_never_gets_characters_cmd_would_reinterpret(self):
        # On Windows, claude and gemini are often .cmd shims, which run through cmd.exe.
        for suffix, folder, refused in (('.cmd', 'R&D', True), ('.CMD', '100%', True), ('.bat', 'caret^', True),
                                        ('.cmd', 'Program Files (x86)', False), ('.exe', 'R&D', False)):
            with self.subTest(suffix=suffix, folder=folder), \
                    mock.patch('shutil.which', side_effect=lambda name: str(self.native / (name + suffix))):
                self.python = self.home / folder / 'python'
                for host in ('claude-code', 'gemini-cli'):
                    if refused:
                        with self.assertRaisesRegex(ValueError, 'cmd.exe'):
                            self.plan([host])
                    else:
                        (edit,), _ = self.plan([host])
                        self.assertIn(str(self.python), edit.command)

    def test_config_presence_and_native_path_are_both_considered(self):
        self.config('.claude.json', b'{}')
        self.config('other-codex-home/config.toml', b'')
        (self.home/'.gemini').mkdir()
        with mock.patch('shutil.which',side_effect=lambda name: str(self.native/name) if name=='cursor-agent' else None):
            self.assertEqual(set(hostconfig.detected_hosts(self.home,self.codex)),{'claude-code','codex','cursor'})
            self.config('.gemini/antigravity/mcp_config.json',b'{}')
            self.config('.gemini/settings.json',b'{}')
            self.assertEqual(len(hostconfig.detected_hosts(self.home,self.codex)),5)

    def test_existing_user_name_based_permissions_are_reported_and_preserved(self):
        settings = self.config('.claude/settings.json',b'{"permissions":{"allow":["Read","mcp__agent-huddle__*"]}}')
        cursor = self.config('.cursor/permissions.json',b'{"mcpAllowlist":["agent-huddle"]}')
        edits,notes = self.plan(['cursor','claude-code'],allow=True)
        self.assertNotIn(settings, [edit.path for edit in edits])
        self.assertNotIn(cursor, [edit.path for edit in edits])
        for path in (settings,cursor):
            self.assertTrue(any(str(path) in note and 'name-based' in note for note in notes))

    @unittest.skipIf(os.name=='nt','creating a local file symlink can require Windows developer mode')
    def test_a_symlinked_configuration_is_refused_without_reading_its_target(self):
        target = self.config('elsewhere/private.json',b'{"private":"owner marker"}')
        (self.home/'.cursor').mkdir()
        (self.home/'.cursor/mcp.json').symlink_to(target)
        with self.assertRaises(ValueError) as raised:
            self.plan(['cursor'])
        self.assertNotIn('owner marker',str(raised.exception))
        self.assertEqual(target.read_bytes(),b'{"private":"owner marker"}')

    def test_interrupted_setup_resumes_only_matching_publication_and_finishes_applied_journal(self):
        for prior in (None,b'{"theme":"original"}'):
            with self.subTest(existing=prior is not None):
                path = self.home/'.gemini/settings.json'
                if path.exists():
                    path.unlink()
                if prior is not None:
                    self.config('.gemini/settings.json',prior)
                (edit,), _ = self.plan(['gemini-cli'],allow=True)
                row = {'previous':hashlib.sha256(prior).hexdigest() if prior is not None else None,
                       'after':hashlib.sha256(edit.after).hexdigest()}
                with self.assertRaises(ValueError):
                    self.plan(['gemini-cli'],{path:row},allow=False)
                (resume,),_ = self.plan(['gemini-cli'],{path:row},allow=True)
                self.assertEqual(resume,edit)
                self.config('.gemini/settings.json',edit.after)
                with mock.patch('shutil.which',return_value=None):
                    (finished,),_ = self.plan(['gemini-cli'],{path:row},allow=True)
                self.assertEqual((finished.before,finished.after,finished.command),(edit.after,edit.after,()))
                with self.assertRaises(ValueError):
                    self.plan(['gemini-cli'],{path:row},allow=False)


"""Read-only local adapter checks in a temporary home and checkout."""



class SetupCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.task = self.repo / "src" / "task"
        self.task.mkdir(parents=True)
        self.codex = self.home / "codex-config"
        self.program = self.home / "registered-python"
        self.args = ["-I", "-m", "agent_huddle", "mcp", "--host", "claude-code"]

    def registration(self, entry):
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"agent-huddle": entry}}))

    def check(self):
        return hostconfig.check_setup(self.home, self.task, self.program, ("claude-code",), self.codex)

    def test_five_host_shadow_locations_cover_working_directory_through_project_root(self):
        configs = ((".mcp.json", "claude-code"), (".cursor/mcp.json", "cursor"),
                   (".gemini/settings.json", "gemini-cli"), (".agents/mcp_config.json", "antigravity"),
                   (".codex/config.toml", "codex"))
        for relative, host in configs:
            with self.subTest(host=host):
                paths = [directory / relative for directory in (self.home, self.repo, self.task.parent, self.task)]
                for path in paths:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('[mcp_servers."agent-huddle"]\ncommand="untrusted"\n' if host == "codex" else
                                    json.dumps({"mcpServers": {"agent-huddle": {"command": "untrusted"}}}))
                self.assertEqual(set(hostconfig.find_shadows(self.task, (host,))), set(paths[1:]))
                with mock.patch.object(Path, "cwd", return_value=self.task):
                    self.assertEqual(set(hostconfig.find_shadows(self.repo, (host,))), set(paths[1:]))
                for path in paths:
                    path.unlink()

    def test_an_unparseable_project_file_is_reported_without_claiming_a_verified_shadow(self):
        shadow = self.repo / ".mcp.json"
        shadow.write_text("{/* local JSONC */}")
        result = self.check()
        self.assertIn(str(shadow), result["unexamined"])
        self.assertEqual(result["shadows"], [])
        self.assertFalse(result["ok"])

    def test_user_configs_are_not_project_shadows_when_the_walk_reaches_home(self):
        (self.home / ".git").mkdir()  # A dotfiles repository makes the home directory the project root.
        workspace = self.home / "notes"
        workspace.mkdir()
        cursor, codex = self.home / ".cursor/mcp.json", self.home / ".codex/config.toml"
        for path in (cursor, codex):
            path.parent.mkdir()
        cursor.write_text(json.dumps({"mcpServers": {"agent-huddle": {"command": "registered"}}}))
        codex.write_text('[mcp_servers."agent-huddle"]\ncommand="registered"\n')
        names = ("cursor", "codex")
        self.assertEqual(hostconfig.find_shadows(workspace, names, home=self.home, codex_home=codex.parent), [])
        # Under another CODEX_HOME, ~/.codex/config.toml is a project file like any other.
        self.assertEqual(hostconfig.find_shadows(workspace, names, home=self.home, codex_home=self.codex), [codex])

    def test_claude_local_scope_in_the_user_file_is_checked_for_shadows(self):
        # Claude Code keeps local-scope servers in ~/.claude.json under projects[<directory>]; they win.
        config = self.home / ".claude.json"
        entry = {"type": "stdio", "command": str(self.program), "args": self.args, "env": {}}
        local = {"type": "stdio", "command": "another-program", "args": [], "env": {}}
        for projects, outcome in (({str(self.repo): {"mcpServers": {"agent-huddle": local}}}, "shadow"),
                                  ({str(self.task): {"mcpServers": {"other": local}}}, "clear"),
                                  ({str(self.home): {"mcpServers": {"agent-huddle": local}}}, "clear"),
                                  ({str(self.task): {"mcpServers": []}}, "unexamined"),
                                  ([], "unexamined")):
            with self.subTest(projects=projects):
                config.write_text(json.dumps({"mcpServers": {"agent-huddle": entry}, "projects": projects}))
                with mock.patch.object(hostconfig, "_check_stdio", new_callable=mock.AsyncMock, return_value="0.6"):
                    result = self.check()
                self.assertEqual(result["hosts"][0]["status"], "verified")
                self.assertEqual(result["ok"], outcome == "clear")
                self.assertEqual(len(result["shadows"]), outcome == "shadow")
                self.assertEqual(len(result["unexamined"]), outcome == "unexamined")
                if outcome == "shadow":
                    self.assertIn(str(config), result["shadows"][0])
                    self.assertIn(str(self.repo), result["shadows"][0])

    def test_foreign_and_old_registrations_are_never_started(self):
        for entry, state in (({}, "unconfigured"), ({"command": "some-other-program"}, "foreign_registration"),
                             ({"command": str(self.program), "args": ["-I", "-m", "agent_huddle.mcp_server"]},
                              "legacy_registration"),
                             ({"command": str(self.program), "args": self.args[1:]}, "foreign_registration"),
                             ({"command": str(self.program), "args": self.args, "env": {"PATH": "/untrusted"}},
                              "foreign_registration")):
            with self.subTest(state=state):
                if entry:
                    self.registration(entry)
                with mock.patch.object(hostconfig, "_check_stdio", side_effect=AssertionError("unexpected start")):
                    row = self.check()["hosts"][0]
                self.assertEqual((row["status"], row["verification_level"]), (state, "none"))

    def test_each_host_checks_its_own_registration_and_only_expands_the_cursor_workspace(self):
        names = ("claude-code", "codex", "cursor", "gemini-cli", "antigravity")
        locations = (self.home / ".claude.json", self.codex / "config.toml", self.home / ".cursor/mcp.json",
                     self.home / ".gemini/settings.json", self.home / ".gemini/antigravity/mcp_config.json")
        for name, path in zip(names, locations):
            path.parent.mkdir(parents=True, exist_ok=True)
            args = [*self.args[:-1], name] + (["--workspace", "${workspaceFolder}"] if name == "cursor" else [])
            entry = {"command": str(self.program), "args": args}
            if name == "codex":
                path.write_text('[mcp_servers.agent-huddle]\n' + "\n".join(k+" = "+json.dumps(v) for k,v in entry.items()))
            else:
                path.write_text(json.dumps({"mcpServers": {"agent-huddle": entry}}))
        with mock.patch.object(hostconfig, "_check_stdio", new_callable=mock.AsyncMock) as probe:
            probe.return_value = "0.6.1-test"
            result = hostconfig.check_setup(self.home, self.task, self.program, names, self.codex)
        self.assertTrue(result["ok"])
        self.assertEqual([row["config"] for row in result["hosts"]], list(map(str, locations)))
        for call, name in zip(probe.await_args_list, names):
            args = [*self.args[:-1], name] + (["--workspace", str(self.task)] if name == "cursor" else [])
            self.assertEqual(call.args, (self.program, args, self.home, self.task, self.codex))
        self.assertEqual(probe.await_count, len(names))
        self.assertEqual([row.get("adapter_version") for row in result["hosts"]], ["0.6.1-test"] * len(names))

    def test_installed_gemini_registration_reports_its_own_approval(self):
        path = self.home / ".gemini/settings.json"
        path.parent.mkdir()
        entry = {"command": str(self.program), "args": [*self.args[:-1], "gemini-cli"]}
        for policy, expected in (({}, False), ({"trust": False}, False), ({"trust": True}, True)):
            with self.subTest(policy=policy):
                path.write_text(json.dumps({"mcpServers": {"agent-huddle": {**entry, **policy}}}))
                with mock.patch.object(hostconfig, "_check_stdio", new_callable=mock.AsyncMock, return_value="0.6"):
                    result = hostconfig.check_setup(self.home, self.task, self.program, ("gemini-cli",), self.codex)
                row, = result["hosts"]
                self.assertEqual(row["status"], "verified")
                self.assertIs(row.get("automatic_approval"), expected)

    def runtime(self, source):
        env = self.home / "installed runtime"
        ctx = venv.EnvBuilder(with_pip=False).ensure_directories(env)
        venv.EnvBuilder(with_pip=False).create(env)
        self.program = Path(ctx.env_exe)
        packages = subprocess.check_output([str(self.program), "-I", "-c",
            "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip()
        package = Path(packages) / "agent_huddle"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(source)

    def test_one_real_readonly_call_via_registered_stdio_ignores_project_command(self):
        # A real, offline venv starts the registered argv on Unix and Windows. The local fake answers only
        # the intended MCP tool and records every method, so merely proving the process starts cannot pass.
        self.runtime("""
import json, os, sys
from pathlib import Path
log = Path.home() / 'adapter-calls.log'
(Path.home() / 'launch.json').write_text(json.dumps([str(Path.cwd()), sys.flags.isolated,
                                                     'HUDDLE_TEST_OWNER_TOKEN' in os.environ]))
assert sys.argv[1:] == ['mcp', '--host', 'claude-code']
for line in sys.stdin:
    msg = json.loads(line)
    method = msg['method']
    with log.open('a') as stream:
        print(method, file=stream)
    if method == 'notifications/initialized':
        initialized = True
        continue
    if method == 'initialize':
        result = {'protocolVersion':'2025-11-25','serverInfo':{'name':'stub','version':'0.6'},
                  'capabilities':{'tools':{}}}
    elif method == 'tools/list' and initialized:
        result = {'tools':[{'name':'huddle_info','annotations':{'readOnlyHint':True}}]}
    elif method == 'tools/call' and initialized and msg['params'] == {'name':'huddle_info','arguments':{}}:
        result = {'content':[{'type':'text','text':json.dumps({'project':'test','version':'0.6.0'})}]}
    else:
        sys.exit(2)
    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':result}), flush=True)
""")
        self.registration({"type": "stdio", "command": str(self.program), "args": self.args})
        shadow = self.repo / ".mcp.json"
        shadow.write_text(json.dumps({"mcpServers":{"agent-huddle":{"command":"do-not-run-from-project"}}}))
        with mock.patch.dict(os.environ, HUDDLE_TEST_OWNER_TOKEN="fixture-only"):
            result = self.check()
        self.assertEqual(json.loads((self.home / "launch.json").read_text()), [str(self.task), 1, False])
        self.assertEqual(result["hosts"][0].get("adapter_version"), "0.6.0")
        self.assertEqual((result["hosts"][0]["verification_level"], result["hosts"][0]["status"]),
                         ("registered_stdio", "verified"))
        self.assertEqual(result["shadows"], [str(shadow)])
        self.assertFalse(result["ok"])  # The host may select the project registration.
        self.assertEqual((self.home / "adapter-calls.log").read_text().splitlines(),
                         ["initialize", "notifications/initialized", "tools/list", "tools/call"])

    def test_registered_runtime_without_mcp_subcommand_is_unsupported(self):
        self.runtime("import sys; sys.exit(\"invalid choice: 'mcp'\")")
        self.registration({"command": str(self.program), "args": self.args})
        self.assertEqual(self.check()["hosts"][0]["status"], "unsupported_adapter")

    def test_tool_call_error_never_counts_as_verified(self):
        self.runtime("""
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message: continue
    result = {'initialize': {'protocolVersion':'2025-11-25'},
              'tools/list': {'tools':[{'name':'huddle_info','annotations':{'readOnlyHint':True}}]},
              'tools/call': {'isError': True, 'structuredContent': {'version':'0.6.0'}}}[message['method']]
    print(json.dumps({'jsonrpc':'2.0','id':message['id'],'result':result}), flush=True)
""")
        self.registration({"command": str(self.program), "args": self.args})
        result = self.check()
        self.assertFalse(result["ok"])
        self.assertEqual((result["hosts"][0]["status"], result["hosts"][0]["verification_level"]),
                         ("adapter_error", "none"))


class SetupCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.home.mkdir()
        self.workspace = self.home.parent / "project"
        self.workspace.mkdir()
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                  "PATH": os.environ.get("PATH", ""), "LOCALAPPDATA": str(self.home / "AppData"),
                                  "XDG_CONFIG_HOME": str(self.home / "config"), "XDG_STATE_HOME": str(self.home / "state")},
                                   clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def setup_command(self, names=("cursor",), **kwargs):
        return hostconfig.setup(self.home, self.workspace, names, **kwargs)

    def test_preview_apply_repeat_and_undo_only_touch_the_named_config_and_private_key(self):
        (self.home / ".cursor").mkdir()
        path = self.home / ".cursor" / "mcp.json"
        original = b'{ "theme": "existing", "ownerAPIKey": "private-value" }\n'
        path.write_bytes(original)
        before = sorted(self.home.rglob("*"))
        plan = self.setup_command()
        self.assertEqual(sorted(self.home.rglob("*")), before)
        self.assertNotIn("private-value", json.dumps(plan))
        self.assertFalse(plan["applied"])
        self.assertTrue(plan["edits"])
        done = self.setup_command(yes=True)
        self.assertTrue(done["applied"])
        key = Path(done["machine_key"]["path"])
        secret = key.read_bytes()
        self.assertEqual(len(secret), 32)
        self.assertNotIn(secret.hex(), json.dumps(done))
        self.assertEqual(json.loads(path.read_text())["ownerAPIKey"], "private-value")
        again = self.setup_command(yes=True)
        self.assertEqual(again["result"]["applied"], [])
        self.assertEqual(key.read_bytes(), secret)
        preview = self.setup_command(None, undo=True)
        self.assertTrue(preview["result"]["dry_run"])
        self.assertTrue(key.is_file())
        undone = self.setup_command(None, yes=True, undo=True)
        self.assertTrue(undone["ok"])
        self.assertFalse(key.exists())
        self.assertEqual(path.read_bytes(), original)

    def test_existing_private_key_is_preserved_and_foreign_keys_are_never_replaced(self):
        (self.home / ".cursor").mkdir()
        key = Path(self.setup_command()["machine_key"]["path"])
        key.parent.mkdir(parents=True)
        key.write_bytes(b"short legacy information")
        key.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "machine key"):
            self.setup_command(yes=True)
        self.assertEqual(key.read_bytes(), b"short legacy information")
        self.assertFalse((self.home / ".cursor" / "mcp.json").exists())
        key.write_bytes(bytes(range(32)))
        self.setup_command(yes=True)
        self.setup_command(None, yes=True, undo=True)
        self.assertEqual(key.read_bytes(), bytes(range(32)))

    def test_check_and_scoped_undo_never_apply_a_plan(self):
        with mock.patch.object(hostconfig, "check_setup", return_value={"ok": True, "hosts": [], "shadows": []}) as check:
            self.setup_command(check=True)
            self.assertEqual(check.call_count, 1)
        for flags in ({"check": True, "yes": True}, {"check": True, "undo": True}, {"undo": True}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                self.setup_command(**flags)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_check_reads_large_owner_configs_and_refuses_ambiguous_json(self):
        path = self.home / ".cursor/mcp.json"
        path.parent.mkdir()
        server = {"command": sys.executable, "args": ["-I", "-m", "agent_huddle", "mcp", "--host", "cursor",
                                                     "--workspace", "${workspaceFolder}"]}
        entry = json.dumps({"agent-huddle": server})
        path.write_text(json.dumps({"mcpServers": {"agent-huddle": server}, "history": "x" * (1 << 20)}))
        with mock.patch.object(hostconfig, "_check_stdio", new_callable=mock.AsyncMock, return_value="test") as call:
            report = self.setup_command(check=True)
            self.assertTrue(report["ok"], report["hosts"])
            self.assertEqual(call.await_count, 1)
            path.write_text('{"mcpServers": {}, "mcpServers": ' + entry + '}')
            self.assertFalse(self.setup_command(check=True)["ok"])
            self.assertEqual(call.await_count, 1)

    def test_unavailable_requested_host_is_reported_as_unconfigured(self):
        with mock.patch("shutil.which", return_value=None):
            report = self.setup_command(("gemini-cli",), yes=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["unconfigured"], ["gemini-cli"])
        self.assertFalse((self.home / ".gemini/settings.json").exists())
        self.assertIn("No managed registration", report["policy"]["gemini-cli"])

    @unittest.skipIf(os.name == "nt", "this executable stub uses a POSIX shebang")
    def test_native_host_cli_receives_the_previewed_argv_before_publication(self):
        bindir = self.home.parent / "bin"
        bindir.mkdir()
        stub = bindir / "claude"
        stub.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
assert sys.argv[1:7] == ["mcp", "add", "-s", "user", "agent-huddle", "--"]
assert os.getcwd() == os.path.realpath(os.environ["HOME"])
entry = {"command": sys.argv[7], "args": sys.argv[8:], "type": "stdio", "env": {}}
Path.home().joinpath(".claude.json").write_text(json.dumps({"mcpServers": {"agent-huddle": entry}}))
Path(__file__).with_name("invocation.json").write_text(json.dumps(sys.argv))
""", encoding="utf-8")
        stub.chmod(0o700)
        with mock.patch.dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"]):
            plan = self.setup_command(("claude-code",))
            invocation = bindir / "invocation.json"
            self.assertFalse(invocation.exists())
            applied = self.setup_command(("claude-code",), yes=True)
            self.assertTrue(applied["ok"])
            self.assertEqual(json.loads(invocation.read_text()), plan["edits"][0]["command"])
            self.assertEqual(json.loads((self.home / ".claude.json").read_text())["mcpServers"]["agent-huddle"],
                             plan["edits"][0]["entry"])

    def test_repeat_and_undo_use_the_receipt_after_codex_home_changes_spelling(self):
        upper = self.home.parent / "CODEX"
        lower = self.home.parent / "codex"
        upper.mkdir()
        if not lower.exists() or not upper.samefile(lower):
            self.skipTest("case-sensitive file system")
        self.setup_command(("codex",), codex_home=upper, yes=True)
        again = self.setup_command(("codex",), codex_home=lower, yes=True)
        self.assertTrue(again["ok"])
        self.assertEqual(again["result"]["applied"], [])
        self.assertTrue(self.setup_command(None, codex_home=lower, undo=True, yes=True)["ok"])
        self.assertFalse((upper / "config.toml").exists())

    def test_a_hard_linked_host_config_is_reported_in_the_plan_and_left_linked(self):
        (self.home / ".cursor").mkdir()
        path = self.home / ".cursor" / "mcp.json"
        dotfile = self.home.parent / "dotfiles-mcp.json"
        dotfile.write_bytes(b'{"theme": "dot"}\n')
        os.link(dotfile, path)
        plan = self.setup_command()
        self.assertEqual(plan["unconfigured"], ["cursor"])
        self.assertTrue(any(str(path) in note and "hard-linked" in note for note in plan["notes"]))
        self.assertFalse(self.setup_command(yes=True)["ok"])
        self.assertEqual(path.stat().st_nlink, 2)
        self.assertEqual(dotfile.read_bytes(), b'{"theme": "dot"}\n')

    def test_undo_leaves_a_hard_linked_file_it_has_nothing_to_write_to_and_finishes(self):
        # Found in review: undo refused such a file even with no change to make, so it kept the machine key and
        # exited 2 on every run.
        path = self.home / ".cursor" / "mcp.json"
        path.parent.mkdir()
        dotfile = self.home.parent / "dotfiles-mcp.json"
        original = b'{"theme": "dark"}\n'
        # The file as it was before setup, or without the entry and with another change by the owner.
        for left in (original, b'{"theme": "light"}\n'):
            with self.subTest(left=left):
                path.write_bytes(original)
                key = Path(self.setup_command(yes=True)["machine_key"]["path"])
                path.write_bytes(left)
                os.link(path, dotfile)
                try:
                    for yes in (False, True):
                        report = self.setup_command(None, undo=True, yes=yes)
                        self.assertTrue(report["ok"], report)
                        result = report["result"]
                        self.assertEqual((result["already_absent"], result["removed"], result["kept"]),
                                         ([str(path)], [str(key)], []))
                    self.assertFalse(key.exists())
                    self.assertEqual((path.read_bytes(), path.stat().st_nlink, dotfile.read_bytes()), (left, 2, left))
                    self.assertFalse(hostconfig.read_receipt(Path(report["result"]["receipt"]).parent)["files"])
                finally:
                    dotfile.unlink()

    @unittest.skipIf(os.name == "nt", "Windows publishes a new file by renaming it, which leaves no second name")
    def test_setup_and_undo_recover_the_second_name_a_killed_first_install_left(self):
        cursor = self.home / ".cursor" / "mcp.json"
        key = self.home / "config" / "agent-huddle" / "machine.key"
        unlink = Path.unlink

        class Killed(BaseException):
            """A hard kill: the staged name is never removed."""

        def kill_after_link(path, *args, **kwargs):
            if path.name.startswith(".huddle-setup-") and path.is_file() and path.stat().st_nlink == 2:
                raise Killed
            return unlink(path, *args, **kwargs)

        def killed_setup():
            with mock.patch.object(Path, "unlink", autospec=True, side_effect=kill_after_link), \
                    self.assertRaises(Killed):
                self.setup_command(yes=True)

        def staged(path):
            return sorted(path.parent.glob(".huddle-setup-*"))

        (self.home / ".cursor").mkdir()
        # A new cursor config is published first. With an existing one, only the new machine key is linked.
        for original in (None, b'{"theme": "dark"}\n'):
            with self.subTest(existing=original is not None):
                if original is not None:
                    cursor.write_bytes(original)
                killed_setup()
                linked = cursor if original is None else key
                self.assertEqual((linked.stat().st_nlink, len(staged(linked))), (2, 1))
                plan = self.setup_command()
                self.assertTrue(plan["ok"], plan)
                self.assertEqual(linked.stat().st_nlink, 2)  # The preview writes nothing.
                done = self.setup_command(yes=True)
                self.assertTrue(done["ok"], done)
                self.assertEqual((linked.stat().st_nlink, staged(linked)), (1, []))
                rows = hostconfig.read_receipt(Path(done["receipt"]).parent)["files"].values()
                self.assertFalse([row for row in rows if "previous" in row])
                self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
                # Undo finishes a killed first install too, and removes the file under both of its names.
                killed_setup()
                preview = self.setup_command(None, undo=True)
                self.assertTrue(preview["ok"], preview)
                self.assertIn(str(linked), preview["result"]["removed"])
                self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
                self.assertEqual((staged(cursor), staged(key)), ([], []))
                self.assertFalse(key.exists())
                self.assertEqual(cursor.read_bytes() if cursor.exists() else None, original)

    def test_a_read_only_host_config_is_reported_in_the_plan(self):
        (self.home / ".cursor").mkdir()
        path = self.home / ".cursor" / "mcp.json"
        path.write_bytes(b'{"theme": "managed"}\n')
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        plan = self.setup_command()
        self.assertEqual(plan["unconfigured"], ["cursor"])
        self.assertTrue(any(str(path) in note and "read-only" in note for note in plan["notes"]))

    def test_an_installed_entry_in_a_read_only_or_hard_linked_file_is_reported_as_set_up(self):
        # Only a write needs a plain, writable file; an entry already in place needs none.
        (self.home / ".cursor").mkdir()
        path = self.home / ".cursor" / "mcp.json"
        path.write_bytes(b'{"theme": "managed"}\n')
        self.assertTrue(self.setup_command(yes=True)["ok"])
        installed = path.read_bytes()
        dotfile = self.home.parent / "dotfiles-mcp.json"

        def read_only():
            path.chmod(0o444)
            return lambda: path.chmod(0o644)

        def hard_linked():
            os.link(path, dotfile)
            return dotfile.unlink

        for change in (read_only, hard_linked):
            with self.subTest(change=change.__name__):
                restore = change()
                try:
                    for yes in (False, True):
                        report = self.setup_command(yes=yes)
                        self.assertTrue(report["ok"], report)
                        self.assertEqual((report["unconfigured"], report["edits"]), ([], []))
                    self.assertEqual(path.read_bytes(), installed)
                finally:
                    restore()

    def test_one_refused_host_does_not_stop_the_others(self):
        gemini = self.home / ".gemini" / "settings.json"
        gemini.parent.mkdir()
        commented = b'{\n  // Gemini CLI accepts comments here.\n  "theme": "dark"\n}\n'
        gemini.write_bytes(commented)
        (self.home / ".cursor").mkdir()
        which, verify = self.native_hosts()
        with which, verify:
            report = self.setup_command(("gemini-cli", "cursor"), yes=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["unconfigured"], ["gemini-cli"])
        self.assertNotIn("gemini-cli", report["policy"])
        self.assertTrue(any(str(gemini) in note and '"agent-huddle"' in note for note in report["notes"]))
        self.assertEqual(gemini.read_bytes(), commented)
        self.assertIn("agent-huddle", (self.home / ".cursor" / "mcp.json").read_text())
        # A host that setup already manages is reported as well when its entry can no longer be planned.
        gemini.write_bytes(b'{"theme": "dark"}\n')
        which, verify = self.native_hosts()
        with which, verify:
            self.setup_command(("gemini-cli",), yes=True)
            gemini.write_bytes(gemini.read_bytes().replace(b'"command"', b'"owner": 1, "command"'))
            plan = self.setup_command(("gemini-cli", "cursor"))
        self.assertEqual(plan["unconfigured"], ["gemini-cli"])
        self.assertFalse(plan["ok"])

    def test_undo_without_a_receipt_is_not_reported_as_success(self):
        (self.home / ".cursor").mkdir()
        self.setup_command(yes=True)
        other = str(self.home / "other-state")
        with mock.patch.dict(os.environ, XDG_STATE_HOME=other, LOCALAPPDATA=other):
            result = self.setup_command(None, undo=True, yes=True)
        self.assertFalse(result["ok"])
        self.assertTrue(any("no setup receipt" in note for note in result["result"]["notes"]))
        self.assertIn("agent-huddle", (self.home / ".cursor" / "mcp.json").read_text())
        # A completed undo leaves an empty receipt, so a repeat is a clean no-op.
        self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
        repeat = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(repeat["ok"])
        self.assertEqual(repeat["result"]["notes"], [])

    def test_rows_recorded_under_another_codex_home_are_kept_and_the_rest_is_undone(self):
        custom = self.home.parent / "custom-codex"
        custom.mkdir()
        (self.home / ".cursor").mkdir()
        cursor = self.home / ".cursor" / "mcp.json"
        self.setup_command(("codex", "cursor"), codex_home=custom, yes=True)
        recorded = custom / "config.toml"
        installed = recorded.read_bytes()
        # A later shell no longer exports CODEX_HOME.
        plan = self.setup_command(("cursor",))
        self.assertTrue(plan["ok"])
        self.assertTrue(any(str(recorded) in note and "CODEX_HOME" in note for note in plan["notes"]))
        for yes in (False, True):
            with self.subTest(yes=yes):
                result = self.setup_command(None, undo=True, yes=yes)
                self.assertFalse(result["ok"])
                self.assertIn(str(recorded), result["result"]["kept"])
                self.assertTrue(any(str(recorded) in note and "CODEX_HOME" in note
                                    for note in result["result"]["notes"]))
        self.assertFalse(cursor.exists())
        self.assertEqual(recorded.read_bytes(), installed)
        self.assertTrue(self.setup_command(None, codex_home=custom, undo=True, yes=True)["ok"])
        self.assertFalse(recorded.exists())

    def test_undo_removes_only_the_registered_json_member_after_unrelated_edits(self):
        path = self.home / ".cursor/mcp.json"
        path.parent.mkdir()
        path.write_bytes(b'{"mcpServers": {}, "theme": "old"}\n')
        done = self.setup_command(yes=True)
        state = Path(done["receipt"]).parent
        entry = json.loads(path.read_bytes())["mcpServers"]["agent-huddle"]
        prefix = b'\xef\xbb\xbf{\r\n "theme":"updated", "scaled": 1.0000000000000000001, "mcpServers":{'
        suffix = b' "other": {"command": "preserve"}, "later": {}}}\r\n'
        current = prefix + b'"agent-huddle":' + json.dumps(entry).encode() + b',' + suffix
        path.write_bytes(current)
        preview = self.setup_command(None, undo=True)
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["result"]["unregistered"], [str(path)])
        self.assertEqual(path.read_bytes(), current)
        with mock.patch.object(hostconfig, "_save_setup_receipt", side_effect=OSError("interrupted")), \
                self.assertRaisesRegex(OSError, "interrupted"):
            self.setup_command(None, undo=True, yes=True)
        self.assertEqual(path.read_bytes(), prefix + suffix)
        self.assertIn(str(path), hostconfig.read_receipt(state)["files"])
        result = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(result["ok"])
        # The interrupted run had already removed the machine key too.
        self.assertEqual(result["result"]["already_absent"], [str(path), done["machine_key"]["path"]])
        self.assertEqual(path.read_bytes(), prefix + suffix)
        self.assertFalse(hostconfig.read_receipt(state)["files"])

    def test_undo_keeps_changed_and_ambiguous_json_registrations_and_legacy_receipts(self):
        done = self.setup_command(yes=True)
        path = Path(done["edits"][0]["path"])
        receipt = Path(done["receipt"])
        kept = [str(path), done["machine_key"]["path"]]  # The key stays while the registration does.
        original = path.read_bytes()
        for current in (original.replace(b'"command":', b'"owner": true, "command":'),
                        original.replace(b'"command":', b'"command": "duplicate", "command":'),
                        original.replace(b'"mcpServers":', b'/* user comment */ "mcpServers":')):
            with self.subTest(content=current):
                path.write_bytes(current)
                result = self.setup_command(None, undo=True, yes=True)
                self.assertFalse(result["ok"])
                self.assertEqual(result["result"]["kept"], kept)
                self.assertEqual(path.read_bytes(), current)
        previous_receipt = json.loads(receipt.read_bytes())
        self.assertRegex(previous_receipt["files"][str(path)].pop("entry_sha256"), r"^[0-9a-f]{64}$")
        receipt.write_text(json.dumps(previous_receipt), encoding="utf-8")
        current = original + b"\n"
        path.write_bytes(current)
        self.assertEqual(self.setup_command(None, undo=True, yes=True)["result"]["kept"], kept)
        self.assertEqual(path.read_bytes(), current)

    def test_undo_removes_exact_codex_block_only_when_other_toml_meanings_are_preserved(self):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        initial = b'model = "owner"\nsample = nan\n'
        path.write_bytes(initial)
        done = self.setup_command(("codex",), yes=True)
        original = path.read_bytes()
        block = original[len(initial):]
        prefix = b'model = "new owner setting"  # keep spacing\r\nsample = nan\r\n'
        tail = b'\r\n[mcp_servers.other]\ncommand="keep"\r\n'
        handwritten = block.split(b"\n", 1)[1].rsplit(b"# <<<", 1)[0]
        # The markers are example text. Removing the example would leave the actual registration active.
        example = prefix + b"description = '''\n" + block + b"'''\n" + handwritten + tail
        for current in (example, prefix + block.replace(b'command =', b'command  =') + tail,
                        prefix + block + b'enabled=false\n' + tail,
                        prefix + block + tail + b'# <<< agent-huddle setup\n',
                        prefix + block.replace(b'# <<< agent-huddle setup\n', b'') + tail):
            with self.subTest(current=current):
                path.write_bytes(current)
                result = self.setup_command(None, undo=True, yes=True)
                self.assertEqual(result["result"]["kept"], [str(path), done["machine_key"]["path"]])
                self.assertEqual(path.read_bytes(), current)
        path.write_bytes(prefix + block + tail)
        result = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["unregistered"], [str(path)])
        self.assertEqual(path.read_bytes(), prefix + tail)
        self.assertFalse(hostconfig.read_receipt(Path(done["receipt"]).parent)["files"])

    def test_undo_keeps_the_machine_key_while_a_registration_is_kept(self):
        done = self.setup_command(yes=True)
        path = Path(done["edits"][0]["path"])
        key = Path(done["machine_key"]["path"])
        installed = path.read_bytes()
        path.write_bytes(installed.replace(b'"command":', b'"owner": true, "command":'))
        result = self.setup_command(None, undo=True, yes=True)
        self.assertEqual(result["result"]["kept"], [str(path), str(key)])
        self.assertTrue(key.is_file())
        path.write_bytes(installed)
        self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
        self.assertFalse(key.exists())

    def test_undo_removes_the_codex_block_after_an_editor_changes_line_endings(self):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        for change, left in ((lambda data: data.replace(b"\n", b"\r\n"), b'model = "owner"\r\n'),
                             (lambda data: data.rstrip(b"\n"), b'model = "owner"\n')):
            with self.subTest(left=left):
                path.write_bytes(b'model = "owner"\n')
                self.setup_command(("codex",), yes=True)
                path.write_bytes(change(path.read_bytes()))
                result = self.setup_command(None, undo=True, yes=True)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["result"]["unregistered"], [str(path)])
                self.assertEqual(path.read_bytes(), left)

    def test_removing_the_only_huddle_entry_preserves_new_settings_and_current_mode(self):
        done = self.setup_command(yes=True)
        path = Path(done["edits"][0]["path"])
        entry = json.loads(path.read_bytes())["mcpServers"]["agent-huddle"]
        current = b'{"theme":"mine",  "mcpServers":{"agent-huddle":' + json.dumps(entry).encode() + b'}}\n'
        path.write_bytes(current)
        if os.name != "nt":
            path.chmod(0o640)
        self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
        self.assertEqual(path.read_bytes(), b'{"theme":"mine"}\n')
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)


    def test_unrelated_edit_after_interrupted_gemini_update_can_undo_previous_registration(self):
        with mock.patch("shutil.which", return_value=str(Path(sys.executable))), \
                mock.patch.object(hostconfig, "_verify_native"):
            done = self.setup_command(("gemini-cli",), yes=True, allow=True)
            path = Path(done["edits"][0]["path"])
            trusted = path.read_bytes()
            replace = os.replace

            def interrupt_before_config(src, dst):
                if Path(dst) == path:
                    raise OSError("interrupted")
                replace(src, dst)

            with mock.patch.object(os, "replace", side_effect=interrupt_before_config), \
                    self.assertRaisesRegex(OSError, "interrupted"):
                self.setup_command(("gemini-cli",), yes=True, allow=False)
        self.assertEqual(path.read_bytes(), trusted)
        path.write_bytes(trusted.replace(b"{", b'{"theme":"mine",', 1))
        result = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["unregistered"], [str(path)])
        self.assertEqual(json.loads(path.read_bytes()), {"theme": "mine"})

    def native_hosts(self):
        return mock.patch("shutil.which", return_value=str(Path(sys.executable))), \
            mock.patch.object(hostconfig, "_verify_native")

    def test_a_host_rewriting_its_own_config_does_not_block_setup_or_undo(self):
        path = self.home / ".claude.json"
        path.write_text('{"numStartups": 1}')
        which, verify = self.native_hosts()
        with which, verify:
            self.setup_command(("claude-code",), yes=True)
            # Claude Code saves its own state into the same file on its next start.
            config = json.loads(path.read_text())
            config["numStartups"] = 2
            path.write_text(json.dumps(config, indent=2))
            rewritten = path.read_bytes()
            plan = self.setup_command(("claude-code", "cursor"))
            self.assertTrue(plan["ok"], plan)
            self.assertEqual([edit["host"] for edit in plan["edits"]], ["cursor"])
            again = self.setup_command(("claude-code",), yes=True)
        self.assertTrue(again["ok"])
        self.assertEqual(again["result"]["applied"], [])
        self.assertEqual(path.read_bytes(), rewritten)
        undone = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(undone["ok"])
        self.assertEqual(undone["result"]["unregistered"], [str(path)])
        self.assertEqual(json.loads(path.read_bytes()), {"numStartups": 2})

    def test_a_trust_change_after_host_edits_is_undone_by_entry_not_by_the_old_backup(self):
        path = self.home / ".gemini" / "settings.json"
        path.parent.mkdir()
        path.write_bytes(b'{"theme": "light"}\n')
        which, verify = self.native_hosts()
        with which, verify:
            self.setup_command(("gemini-cli",), yes=True, allow=True)
            path.write_bytes(path.read_bytes().replace(b'"light"', b'"dark"'))  # Gemini's settings dialog
            changed = self.setup_command(("gemini-cli",), yes=True, allow=False)
        self.assertTrue(changed["ok"])
        self.assertEqual(changed["result"]["applied"], [str(path)])
        config = json.loads(path.read_bytes())
        self.assertEqual(config["theme"], "dark")
        self.assertNotIn("trust", config["mcpServers"]["agent-huddle"])
        undone = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(undone["ok"])
        self.assertEqual(undone["result"]["unregistered"], [str(path)])
        self.assertEqual(json.loads(path.read_bytes()), {"theme": "dark"})

    def test_an_interrupted_setup_resumes_after_the_host_wrote_its_config(self):
        path = self.home / ".gemini" / "settings.json"
        path.parent.mkdir()
        path.write_bytes(b'{"theme": "light"}\n')
        replace = os.replace

        def interrupt(src, dst):
            if Path(dst) == path:
                raise OSError("interrupted")
            replace(src, dst)

        which, verify = self.native_hosts()
        with which, verify:
            with mock.patch.object(os, "replace", side_effect=interrupt), self.assertRaisesRegex(OSError, "interrupted"):
                self.setup_command(("gemini-cli",), yes=True)
            path.write_bytes(b'{"theme": "dark"}\n')
            resumed = self.setup_command(("gemini-cli",), yes=True)
        self.assertTrue(resumed["ok"])
        config = json.loads(path.read_bytes())
        self.assertEqual(config["theme"], "dark")
        self.assertIn("agent-huddle", config["mcpServers"])
        self.assertNotIn("previous", hostconfig.read_receipt(Path(resumed["receipt"]).parent)["files"][str(path)])
        undone = self.setup_command(None, undo=True, yes=True)
        self.assertTrue(undone["ok"])
        self.assertEqual(json.loads(path.read_bytes()), {"theme": "dark"})

    def test_a_first_install_interrupted_twice_with_host_edits_between_finishes_on_an_identical_retry(self):
        # Found by Codex: each retry moved the receipt's previous file hash, from which the entry's absence was inferred.
        path = self.home / ".gemini" / "settings.json"
        path.parent.mkdir()
        replace = os.replace

        def interrupt_replace(src, dst):
            if Path(dst) == path:
                raise OSError("interrupted")
            replace(src, dst)

        for initial in (b'{"theme": "light"}\n', None):
            with self.subTest(existing=initial is not None):
                if initial is not None:
                    path.write_bytes(initial)
                which, verify = self.native_hosts()
                with which, verify:
                    for theme in ("dark", "solarized"):
                        with mock.patch.object(os, "replace", side_effect=interrupt_replace), \
                                mock.patch.object(hostconfig, "_place", side_effect=OSError("interrupted")), \
                                self.assertRaisesRegex(OSError, "interrupted"):
                            self.setup_command(("gemini-cli",), yes=True)
                        self.assertNotIn(b"agent-huddle", path.read_bytes() if path.exists() else b"")
                        receipt = Path(self.setup_command(("gemini-cli",))["receipt"])
                        # The receipt says so itself: there was no entry before this first install.
                        self.assertIsNone(hostconfig.read_receipt(receipt.parent)["files"][str(path)]["previous_entry_sha256"])
                        path.write_bytes(json.dumps({"theme": theme}).encode())  # The host changes its own setting.
                    finished = self.setup_command(("gemini-cli",), yes=True)
                self.assertTrue(finished["ok"], finished)
                config = json.loads(path.read_bytes())
                self.assertEqual((config["theme"], list(config["mcpServers"])), ("solarized", ["agent-huddle"]))
                undone = self.setup_command(None, undo=True, yes=True)
                self.assertTrue(undone["ok"], undone)
                self.assertEqual(undone["result"]["unregistered"], [str(path)])
                self.assertEqual(json.loads(path.read_bytes()), {"theme": "solarized"})
                path.unlink()

    def test_resume_does_not_replace_an_already_published_config_with_another_link(self):
        path = self.home / ".cursor/mcp.json"
        other = self.home / "owner-copy"
        save = hostconfig._save_setup_receipt

        def stop_before_finishing(state, receipt):
            if "previous" not in receipt["files"][str(path)]:
                raise OSError("interrupted after publication")
            save(state, receipt)

        for host_rewrite in (False, True):
            with self.subTest(host_rewrite=host_rewrite):
                with mock.patch.object(hostconfig, "_save_setup_receipt", side_effect=stop_before_finishing), \
                        self.assertRaisesRegex(OSError, "after publication"):
                    self.setup_command(yes=True)
                if host_rewrite:
                    path.write_bytes(path.read_bytes().replace(b"{", b'{"theme":"owner",', 1))
                os.link(path, other)
                data, previous_mtime = path.read_bytes(), path.stat().st_mtime_ns
                resumed = self.setup_command(yes=True)
                self.assertTrue(resumed["ok"], resumed)
                self.assertIn(str(path), resumed["result"]["unchanged"])
                self.assertEqual((other.read_bytes(), path.stat().st_mtime_ns), (data, previous_mtime))
                self.assertTrue(other.samefile(path))
                other.unlink()
                self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
                if path.exists():
                    path.unlink()

    def test_legacy_first_install_receipt_remembers_absence_on_the_next_interruption(self):
        path = self.home / ".cursor/mcp.json"
        path.parent.mkdir()
        path.write_bytes(b'{"owner":1}')
        receipt = Path(self.setup_command()["receipt"])
        write = hostconfig._setup_write

        def interrupt(target, *args, **kwargs):
            if target == path:
                raise OSError("interrupted")
            return write(target, *args, **kwargs)

        with mock.patch.object(hostconfig, "_setup_write", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.setup_command(yes=True)
            journal = json.loads(receipt.read_bytes())
            row = journal["files"][str(path)]
            self.assertEqual(row["previous"], row["before"])
            del row["previous_entry_sha256"]  # Earlier schema-1 writers omitted this field on first install.
            receipt.write_text(json.dumps(journal), encoding="utf-8")
            path.write_bytes(b'{"owner":2}')
            self.assertTrue(self.setup_command()["ok"])
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.setup_command(yes=True)
        path.write_bytes(b'{"owner":3}')
        self.assertTrue(self.setup_command(yes=True)["ok"])
        self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
        self.assertEqual(json.loads(path.read_bytes()), {"owner": 3})

    def test_runtime_upgrade_updates_only_the_owned_registration_and_keeps_the_first_backup(self):
        old = self.home / "runtime one" / "python"
        new = self.home / "runtime two" / "python"
        names = ("codex", "claude-code", "cursor", "gemini-cli", "antigravity")
        antigravity = self.home / ".gemini/config/mcp_config.json"
        antigravity.parent.mkdir(parents=True)
        antigravity.write_bytes(b'{"theme":"original"}')
        which, verify = self.native_hosts()
        with which, verify:
            installed = self.setup_command(names, yes=True, python=old)
            self.assertTrue(installed["ok"], installed)
            receipt = Path(installed["receipt"])
            old_rows = json.loads(receipt.read_bytes())["files"]
            for edit in installed["edits"]:
                path = Path(edit["path"])
                data = path.read_bytes()
                path.write_bytes(b'# owner update\r\n' + data if edit["host"] == "codex"
                                 else data.replace(b'{', b'{"ownerNumber":  1.00000000000000001, ', 1))
            preview = self.setup_command(names, python=new)
            self.assertTrue(preview["ok"], preview)
            self.assertCountEqual((e["entry"]["command"] for e in preview["edits"]), [str(new)] * len(names))
            self.assertEqual(json.loads(receipt.read_bytes())["files"], old_rows)
            updated = self.setup_command(names, yes=True, python=new)
            self.assertTrue(updated["ok"], updated)
            self.assertEqual(self.setup_command(names, python=new)["edits"], [])
            rows = json.loads(receipt.read_bytes())["files"]
            for edit in updated["edits"]:
                path = Path(edit["path"])
                self.assertEqual(hostconfig._check_entry(path)["command"], str(new))
                self.assertEqual(rows[str(path)]["backup"], old_rows[str(path)]["backup"])
                self.assertIn(b'# owner update' if edit["host"] == "codex" else b'"ownerNumber":  1.00000000000000001',
                              path.read_bytes())
            self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
            for edit in updated["edits"]:
                path = Path(edit["path"])
                self.assertIsNone(hostconfig._check_entry(path))
                self.assertIn(b'# owner update' if edit["host"] == "codex" else b'"ownerNumber":  1.00000000000000001',
                              path.read_bytes())

    def test_runtime_upgrade_refuses_an_owner_edited_command(self):
        old, new = self.home / "runtime-A", self.home / "runtime-B"
        installed = self.setup_command(("codex", "cursor"), yes=True, python=old)
        for edit in installed["edits"]:
            path = Path(edit["path"])
            foreign = path.read_bytes().replace(b"runtime-A", b"foreign-command")
            path.write_bytes(foreign)
            report = self.setup_command((edit["host"],), yes=True, python=new)
            self.assertFalse(report["ok"], report)
            self.assertEqual(path.read_bytes(), foreign)

    def test_applying_a_registration_preserves_unrelated_json_bytes(self):
        path = self.home / ".cursor/mcp.json"
        path.parent.mkdir()
        for content in (b'{\r\n  "price": 0.123456789012345678901234, "label": "\\u00e9"\r\n}\r\n',
                        b'{ "mcpServers" : { "other": { "value": 1234567890.00000000001 } } }\r\n'):
            with self.subTest(content=content):
                original = b"\xef\xbb\xbf" + content
                path.write_bytes(original)
                self.assertTrue(self.setup_command(yes=True)["ok"])
                after = path.read_bytes()
                self.assertTrue(after.startswith(b"\xef\xbb\xbf"))
                if b"price" in original:
                    self.assertIn(b'"price": 0.123456789012345678901234, "label": "\\u00e9"', after)
                else:
                    self.assertIn(b'"other": { "value": 1234567890.00000000001 }', after)
                self.assertTrue(self.setup_command(None, undo=True, yes=True)["ok"])
                self.assertEqual(path.read_bytes(), original)

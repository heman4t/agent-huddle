"""User-level host skill: a temporary HOME only; never a mailbox, a settings file or an MCP config."""
import contextlib
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agent_huddle import __version__, hosts

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PLUGIN = ROOT / "plugins" / "agent-huddle"
CLAUDE = Path(".claude", "skills", "agent-huddle")
SHARED = Path(".agents", "skills", "agent-huddle")
ANTIGRAVITY = Path(".gemini", "config", "skills", "agent-huddle")
# Every settings and MCP file the hosts keep at user level: none may ever be created or changed.
SETTINGS = (".claude/settings.json", ".claude.json", ".codex/config.toml", ".gemini/settings.json",
            ".gemini/config/mcp_config.json", ".cursor/mcp.json", ".copilot/mcp-config.json")


class HostsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="huddle hosts ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve() / "home"
        self.home.mkdir()

    def roots(self, *names):
        for name in names:
            (self.home / name).mkdir(parents=True)

    def snapshot(self):
        """Every entry below the temporary HOME: its kind, permission bits and bytes."""
        return {str(path.relative_to(self.home)): (path.is_symlink(), path.lstat().st_mode,
                                                   path.read_bytes() if path.is_file() else None)
                for path in sorted(self.home.rglob("*"))}

    def actions(self, result):
        return {row["host"]: row["action"] for row in result["hosts"]}

    def cli(self, *args, code=0, home=None):
        home = home or self.home
        env = {**os.environ, "PYTHONPATH": str(SRC), "HOME": str(home), "USERPROFILE": str(home)}
        run = subprocess.run([sys.executable, "-B", "-c", "from agent_huddle.cli import entrypoint; raise SystemExit(entrypoint())",
                              "hosts", *args], env=env, cwd=self.temp.name, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return run

    def test_plan_names_every_host_and_writes_nothing(self):
        self.roots(".claude", ".gemini/tmp", ".gemini/antigravity")  # Gemini CLI's and Antigravity's own data in ~/.gemini.
        before = self.snapshot()
        result = hosts.plan(self.home)
        self.assertEqual(before, self.snapshot())
        self.assertEqual((result["command"], result["applied"]), ("plan", False))
        rows = {row["host"]: row for row in result["hosts"]}
        self.assertEqual(sorted(rows), ["antigravity", "claude-code", "codex", "copilot-cli", "cursor", "gemini-cli"])
        self.assertEqual(rows["claude-code"], {
            "host": "claude-code", "root": str(self.home / ".claude"), "present": True, "action": "install",
            "skill_file": str(self.home / CLAUDE / "SKILL.md"), "location_serves": ["claude-code", "cursor"],
            "mcp_registration": rows["claude-code"]["mcp_registration"]})
        self.assertEqual(self.actions(result), {
            "claude-code": "install", "gemini-cli": "install", "antigravity": "install",
            "codex": "skip: host not present", "cursor": "skip: host not present", "copilot-cli": "skip: host not present"})
        # One shared Agent Skills directory serves four hosts; none of them gets a second copy elsewhere.
        for name in ("codex", "gemini-cli", "cursor", "copilot-cli"):
            self.assertEqual(rows[name]["skill_file"], str(self.home / SHARED / "SKILL.md"))
            self.assertEqual(rows[name]["location_serves"], ["codex", "copilot-cli", "cursor", "gemini-cli"])
        self.assertEqual(rows["antigravity"]["skill_file"], str(self.home / ANTIGRAVITY / "SKILL.md"))
        # Registration is text for the operator: a command where the host documents one, a sentence otherwise.
        self.assertTrue(rows["claude-code"]["mcp_registration"].startswith("claude mcp add "))
        self.assertTrue(rows["codex"]["mcp_registration"].startswith("codex mcp add "))
        for row in rows.values():
            self.assertIn("agent_huddle.mcp_server" if " mcp add " in row["mcp_registration"] else "mcp", row["mcp_registration"])

    def test_install_writes_private_files_only_under_host_roots_that_exist(self):
        self.roots(".claude")
        result = hosts.install(self.home)
        self.assertTrue(result["applied"])
        skill = self.home / CLAUDE / "SKILL.md"
        self.assertEqual(skill.read_bytes(), hosts.SKILL)
        self.assertEqual(result["written"], [str(skill)])
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), [".claude"])  # No other host root appeared.
        self.assertEqual(sorted(str(path.relative_to(self.home)) for path in self.home.rglob("*") if path.is_file()),
                         sorted(str(CLAUDE / name) for name in ("SKILL.md", hosts.RECEIPT)))
        if os.name != "nt":
            for path in (skill, skill.with_name(hosts.RECEIPT)):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for directory in (skill.parent, skill.parent.parent):
                self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        # A host named explicitly is still never created.
        self.assertEqual(self.actions(hosts.install(self.home, ["codex"])), {"codex": "skip: host not present"})
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), [".claude"])

    def test_skill_and_receipt_contents_are_synced_before_publication(self):
        self.roots(".claude")
        directory = self.home / CLAUDE
        synced, published = {}, []
        fsync = os.fsync

        def sync(fd):
            fsync(fd)
            info = os.fstat(fd)
            synced[info.st_dev, info.st_ino] = info.st_size

        def watch(real):
            def place(source, target, *args, **kwargs):
                path = Path(target)
                if path.parent == directory and path.name in ("SKILL.md", hosts.RECEIPT):
                    info = os.stat(source)
                    self.assertGreater(info.st_size, 0)
                    self.assertEqual(synced.get((info.st_dev, info.st_ino)), info.st_size, path.name)
                    published.append(path.name)
                return real(source, target, *args, **kwargs)
            return place

        with mock.patch.multiple(os, fsync=sync, link=watch(os.link), rename=watch(os.rename),
                                 replace=watch(os.replace)):
            hosts.install(self.home)
        self.assertEqual(published, ["SKILL.md", hosts.RECEIPT])

    def test_antigravity_is_unknown_on_a_gemini_cli_machine_and_installed_only_when_named(self):
        # ~/.gemini is Gemini CLI's own directory too; only Antigravity's documented data directories show it is there.
        self.roots(".gemini/tmp")
        rows = {row["host"]: row for row in hosts.plan(self.home)["hosts"]}
        self.assertEqual((rows["gemini-cli"]["present"], rows["gemini-cli"]["action"]), (True, "install"))
        self.assertEqual(rows["antigravity"]["present"], "unknown")
        self.assertTrue(rows["antigravity"]["action"].startswith("skip: unknown"), rows["antigravity"]["action"])
        self.assertIn("--host antigravity", rows["antigravity"]["action"])
        self.assertEqual(hosts.install(self.home)["written"], [str(self.home / SHARED / "SKILL.md")])
        self.assertEqual(sorted(path.name for path in (self.home / ".gemini").iterdir()), ["tmp"])  # No ~/.gemini/config.
        # Named by the owner, it is installed.
        (row,) = hosts.install(self.home, ["antigravity"])["hosts"]
        self.assertEqual((row["present"], row["action"]), ("unknown", "install"))
        self.assertEqual((self.home / ANTIGRAVITY / "SKILL.md").read_bytes(), hosts.SKILL)
        # Without ~/.gemini it is not present, named or not, and nothing is created.
        bare = self.home / "bare"
        bare.mkdir()
        (row,) = hosts.install(bare, ["antigravity"])["hosts"]
        self.assertEqual((row["present"], row["action"], list(bare.iterdir())), (False, "skip: host not present", []))
        # Any directory Antigravity's documentation names for its own data makes it present.
        for data in ("antigravity", "antigravity-ide", "antigravity-cli"):
            with self.subTest(data=data):
                home = self.home / data
                (home / ".gemini" / data).mkdir(parents=True)
                (row,) = [row for row in hosts.plan(home)["hosts"] if row["host"] == "antigravity"]
                self.assertEqual((row["present"], row["action"]), (True, "install"))

    def test_gemini_cli_is_present_only_when_its_own_data_directory_exists(self):
        # Antigravity keeps its data under ~/.gemini too. Gemini CLI records every session in ~/.gemini/tmp.
        layouts = {"antigravity only": ((".gemini/antigravity",), {"gemini-cli": "unknown", "antigravity": True}),
                   "gemini cli only": ((".gemini/tmp",), {"gemini-cli": True, "antigravity": "unknown"}),
                   "both": ((".gemini/tmp", ".gemini/antigravity"), {"gemini-cli": True, "antigravity": True}),
                   "bare ~/.gemini": ((".gemini",), {"gemini-cli": "unknown", "antigravity": "unknown"})}
        for name, (directories, expected) in layouts.items():
            with self.subTest(layout=name):
                home = self.home / name
                for directory in (*directories, ".codex"):
                    (home / directory).mkdir(parents=True, exist_ok=True)
                rows = {row["host"]: row for row in hosts.plan(home)["hosts"]}
                self.assertEqual({host: rows[host]["present"] for host in expected}, expected)
                if expected["gemini-cli"] == "unknown":
                    action = rows["gemini-cli"]["action"]
                    self.assertTrue(action.startswith("skip: unknown whether gemini-cli is installed"), action)
                    self.assertIn("~/.gemini/tmp", action)
                    self.assertIn("--host gemini-cli", action)
                else:
                    self.assertEqual(rows["gemini-cli"]["action"], "install")
                hosts.install(home)
                # Codex is present, so the shared copy is written; uninstalling Codex alone keeps it only for a
                # Gemini CLI that is known to be there.
                (row,) = hosts.uninstall(home, ["codex"])["hosts"]
                if expected["gemini-cli"] is True:
                    self.assertEqual(row["action"], "keep: it also serves gemini-cli; name each with --host to remove it")
                else:
                    self.assertEqual(row["action"], "remove")
        # Without Codex, an Antigravity-only home gets no ~/.agents for a Gemini CLI that may not be installed.
        home = self.home / "antigravity alone"
        (home / ".gemini" / "antigravity").mkdir(parents=True)
        self.assertEqual(hosts.install(home)["written"], [str(home / ANTIGRAVITY / "SKILL.md")])
        self.assertFalse((home / ".agents").exists())
        # Named by the owner, it is installed.
        (row,) = hosts.install(home, ["gemini-cli"])["hosts"]
        self.assertEqual((row["present"], row["action"]), ("unknown", "install"))
        self.assertEqual((home / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)

    def test_a_host_that_reads_two_directories_gets_one_copy(self):
        # Cursor reads ~/.agents/skills and, for compatibility, ~/.claude/skills.
        self.roots(".claude", ".cursor")
        rows = {row["host"]: row for row in hosts.install(self.home)["hosts"]}
        self.assertEqual(rows["cursor"]["skill_file"], str(self.home / CLAUDE / "SKILL.md"))
        self.assertFalse((self.home / ".agents").exists())
        # Asked for Cursor alone later, the copy it already reads still serves it.
        alone = hosts.install(self.home, ["cursor"])
        self.assertEqual((alone["hosts"][0]["skill_file"], alone["hosts"][0]["action"], alone["written"]),
                         (str(self.home / CLAUDE / "SKILL.md"), "unchanged", []))
        self.assertFalse((self.home / ".agents").exists())
        # Codex reads only the shared directory, so both copies are then needed; the plan says both serve Cursor.
        self.roots(".codex")
        rows = {row["host"]: row for row in hosts.install(self.home)["hosts"]}
        self.assertEqual((self.home / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)
        self.assertEqual((rows["codex"]["action"], rows["claude-code"]["action"]), ("install", "unchanged"))
        self.assertEqual(rows["cursor"]["skill_file"], str(self.home / SHARED / "SKILL.md"))
        self.assertIn("cursor", rows["claude-code"]["location_serves"])

    def test_unrelated_skill_of_the_same_name_is_refused_and_left_byte_identical(self):
        self.roots(".claude", ".codex")
        for content in ({"SKILL.md": b"---\nname: agent-huddle\ndescription: mine\n---\nKeep.\n"},
                        {"notes.md": b"a directory someone else started\n"}):
            with self.subTest(content=sorted(content)):
                directory = self.home / SHARED
                directory.mkdir(parents=True)
                for name, data in content.items():
                    (directory / name).write_bytes(data)
                before = self.snapshot()
                self.assertTrue(self.actions(hosts.plan(self.home))["codex"].startswith("refuse: an unrelated skill"))
                result = hosts.install(self.home)
                self.assertTrue(self.actions(result)["codex"].startswith("refuse: an unrelated skill"))
                self.assertEqual(result["written"], [str(self.home / CLAUDE / "SKILL.md")])  # The other host still installs.
                after = self.snapshot()
                self.assertEqual({key: after[key] for key in before if key.startswith(".agents")},
                                 {key: before[key] for key in before if key.startswith(".agents")})
                self.assertEqual(self.actions(hosts.uninstall(self.home, remove=True))["codex"],
                                 "keep: not installed by agent-huddle" if "SKILL.md" in content else "absent")
                self.assertEqual({key: value for key, value in self.snapshot().items() if key.startswith(".agents")},
                                 {key: before[key] for key in before if key.startswith(".agents")})
                for path in sorted(directory.rglob("*"), reverse=True):
                    path.unlink()
                directory.rmdir()

    def test_install_refuses_a_foreign_receipt_before_placing_or_adopting_the_skill(self):
        self.roots(".claude")
        directory = self.home / CLAUDE
        directory.mkdir(parents=True)
        receipt = directory / hosts.RECEIPT
        skill = directory / "SKILL.md"
        valid = {"package": hosts.NAME, "schema": 1, "sha256": hashlib.sha256(hosts.SKILL).hexdigest()}
        for placed in (False, True):
            if placed:
                skill.write_bytes(hosts.SKILL)
                skill.chmod(0o600)
            for data in (b"owner's notes\n", b'{"package":"other"}\n',
                         json.dumps({**valid, "sha256": "incomplete"}).encode(),
                         json.dumps({**valid, "schema": True}).encode(), json.dumps(valid).encode().ljust(4096) + b"x"):
                with self.subTest(skill=placed, receipt=data[:100]):
                    receipt.write_bytes(data)
                    before = self.snapshot()
                    for action in ("plan", "install"):
                        result, error = hosts.run(self.home, action, ["claude-code"], True)
                        row = result["hosts"][0]["action"]
                        self.assertTrue(row.startswith("refuse: "), row)
                        self.assertIn(str(receipt), row)
                        if action == "install":
                            self.assertEqual(result["written"], [])
                            self.assertIn("refused for claude-code", error)
                        self.assertEqual(self.snapshot(), before)

    def test_a_kept_skill_is_restored_and_reported_before_install_refuses_a_foreign_receipt(self):
        names = ["codex", "copilot-cli"]  # Each host sees the recovery at its shared location.
        self.roots(".codex", ".copilot")
        skill = self.home / SHARED / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(hosts.SKILL)
        kept = self.interrupted(skill)
        receipt = skill.with_name(hosts.RECEIPT)
        data = b"My own receipt notes.\n"
        receipt.write_bytes(data)
        mtime, before = receipt.stat().st_mtime_ns, self.snapshot()
        for command in ("plan", "install"):
            with self.subTest(preview=command):
                preview, _ = hosts.run(self.home, command, names, False)
                for action in self.actions(preview).values():
                    self.assertTrue(action.startswith("restore: "), action)
                    self.assertIn(str(kept), action)
                    self.assertIn(f"unrecognized receipt at {receipt}", action)
                self.assertEqual(self.snapshot(), before)
        result, error = hosts.run(self.home, "install", names, True)
        self.assertEqual((skill.read_bytes(), kept.exists()), (hosts.SKILL, False))
        self.assertEqual((receipt.read_bytes(), receipt.stat().st_mtime_ns), (data, mtime))
        self.assertIn("refused for", error)
        for action in self.actions(result).values():
            self.assertTrue(action.startswith(f"refuse: unrecognized receipt at {receipt}"), action)
            self.assertIn("restored", action)
            self.assertIn(str(kept), action)
            self.assertIn(str(skill), action)
        retry, _ = hosts.run(self.home, "install", names, True)
        for action in self.actions(retry).values():
            self.assertNotIn("restored", action)

    def test_a_file_saved_before_recovery_stays_and_the_kept_copy_is_not_reported_as_restored(self):
        self.roots(".claude")
        skill = self.home / CLAUDE / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(hosts.SKILL)
        kept = self.interrupted(skill)
        receipt = skill.with_name(hosts.RECEIPT)
        receipt.write_bytes(b"Owner's receipt")
        place = hosts._place

        def save_first(source, target):
            target.write_bytes(b"Owner's new skill")
            place(source, target)

        with mock.patch.object(hosts, "_place", save_first):
            result, error = hosts.run(self.home, "install", ["claude-code"], True)
        action = self.actions(result)["claude-code"]
        self.assertIn(f"refuse: unrecognized receipt at {receipt}", action)
        self.assertNotIn("restored", action)
        self.assertIn("refused for claude-code", error)
        self.assertEqual((skill.read_bytes(), kept.read_bytes(), receipt.read_bytes()),
                         (b"Owner's new skill", hosts.SKILL, b"Owner's receipt"))

    def test_a_foreign_receipt_saved_after_the_plan_or_while_the_receipt_is_staged_survives(self):
        self.roots(".claude")
        skill = self.home / CLAUDE / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(hosts.SKILL)
        skill.chmod(0o600)
        receipt = skill.with_name(hosts.RECEIPT)
        data = b"An owner's file saved since the plan.\n"
        for step in ("after plan", "before publication"):
            with self.subTest(step=step):
                receipt.unlink(missing_ok=True)
                before = self.snapshot()
                function = hosts.plan if step == "after plan" else os.fsync

                def save(*args, **kwargs):
                    result = function(*args, **kwargs)
                    receipt.write_bytes(data)
                    return result

                changed = (mock.patch.object(hosts, "plan", save) if step == "after plan" else
                           mock.patch.object(os, "fsync", save))
                with changed:
                    result, error = hosts.run(self.home, "install", ["claude-code"], True)
                self.assertTrue(result["hosts"][0]["action"].startswith("refuse: "))
                self.assertIn(str(receipt), result["hosts"][0]["action"])
                self.assertIn("refused for claude-code", error)
                self.assertEqual(result["written"], [])  # Adopting this copy did not write SKILL.md.
                self.assertNotIn("wrote SKILL.md", result["hosts"][0]["action"])
                self.assertEqual(receipt.read_bytes(), data)
                after = self.snapshot()
                del after[str(receipt.relative_to(self.home))]
                self.assertEqual(after, before)

    def test_install_rechecks_the_receipt_after_planning_before_placing_a_fresh_skill(self):
        self.roots(".claude")
        skill = self.home / CLAUDE / "SKILL.md"
        skill.parent.mkdir(parents=True)
        receipt = skill.with_name(hosts.RECEIPT)
        data = b"Owner's file saved after the install plan.\n"
        plan = hosts.plan

        def save_after_plan(*args, **kwargs):
            result = plan(*args, **kwargs)
            self.assertEqual(result["hosts"][0]["action"], "install")
            receipt.write_bytes(data)
            return result

        with mock.patch.object(hosts, "plan", save_after_plan):
            result, error = hosts.run(self.home, "install", ["claude-code"], True)
        self.assertIn("refused for claude-code", error)
        self.assertEqual(result["written"], [])
        self.assertFalse(skill.exists())
        self.assertEqual(receipt.read_bytes(), data)

    def test_install_reports_a_placed_skill_when_a_late_foreign_receipt_is_preserved(self):
        data = b"Owner's file saved before the install receipt.\n"
        names = ["codex", "copilot-cli"]  # Both rows describe one SKILL.md.
        for action in ("install", "update"):
            with self.subTest(action=action):
                home = self.home / action
                for root in (".codex", ".copilot"):
                    (home / root).mkdir(parents=True)
                skill = home / SHARED / "SKILL.md"
                if action == "update":
                    self.earlier(skill)
                receipt = skill.with_name(hosts.RECEIPT)
                write = hosts._write

                def save_before_receipt(home, path, *args):
                    if path == receipt:
                        self.assertEqual(skill.read_bytes(), hosts.SKILL)
                        receipt.write_bytes(data)
                    return write(home, path, *args)

                with mock.patch.object(hosts, "_write", save_before_receipt):
                    result, error = hosts.run(home, "install", names, True)
                self.assertIn("refused for codex, copilot-cli", error)
                self.assertEqual(result["written"], [str(skill)])
                for row in result["hosts"]:
                    self.assertTrue(row["action"].startswith("refuse: "))
                    self.assertIn(str(receipt), row["action"])
                    self.assertIn("this run wrote SKILL.md but did not write its receipt; kept the existing receipt",
                                  row["action"])
                self.assertEqual((skill.read_bytes(), receipt.read_bytes()), (hosts.SKILL, data))

    def test_receipt_published_after_the_final_absence_check_is_preserved(self):
        self.roots(".claude")
        file = self.home / CLAUDE / "SKILL.md"
        file.parent.mkdir(parents=True)
        file.write_bytes(hosts.SKILL)
        file.chmod(0o600)
        receipt = file.with_name(hosts.RECEIPT)
        owner = b"A file saved here during install.\n"
        for link_error in ((None,) if os.name == "nt" else (None, errno.ENOTSUP, errno.ENOSYS)):
            with self.subTest(link_error=link_error):
                receipt.unlink(missing_ok=True)
                opened = os.open

                def create(path, flags, *args, **kwargs):
                    if Path(path) == receipt and flags & os.O_CREAT:
                        self.assertTrue(flags & os.O_EXCL)
                        receipt.write_bytes(owner)
                    return opened(path, flags, *args, **kwargs)

                def watch(real):
                    def place(source, target, *args, **kwargs):
                        if Path(target) == receipt:
                            if link_error is not None and real is link:
                                raise OSError(link_error, os.strerror(link_error))
                            receipt.write_bytes(owner)
                        return real(source, target, *args, **kwargs)
                    return place

                link = os.link
                with mock.patch.multiple(os, link=watch(link), rename=watch(os.rename), replace=watch(os.replace),
                                         open=create):
                    result, error = hosts.run(self.home, "install", ["claude-code"], True)
                self.assertEqual(receipt.read_bytes(), owner)
                self.assertEqual(file.read_bytes(), hosts.SKILL)
                action = result["hosts"][0]["action"]
                self.assertTrue(action.startswith("refuse: "), action)
                self.assertIn(str(receipt), action)
                self.assertIn("refused for claude-code", error)
                self.assertEqual(result["written"], [])

    @unittest.skipIf(os.name == "nt", "Windows publishes with rename")
    def test_a_new_receipt_created_without_hard_links_is_synced_and_left_for_inspection_on_error(self):
        self.roots(".claude")
        file = self.home / CLAUDE / "SKILL.md"
        file.parent.mkdir(parents=True)
        file.write_bytes(hosts.SKILL)
        file.chmod(0o600)
        receipt = file.with_name(hosts.RECEIPT)
        real_sync = os.fsync

        def fail_final_sync(fd):
            if receipt.exists() and os.path.samestat(os.stat(receipt), os.fstat(fd)):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            real_sync(fd)

        with mock.patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))), \
                mock.patch.object(os, "fsync", fail_final_sync):
            result, error = hosts.run(self.home, "install", ["claude-code"], True)
        self.assertEqual(error, "failed for claude-code; see each host's action")
        self.assertIn(str(receipt), result["hosts"][0]["action"])
        self.assertIn(os.strerror(errno.EIO), result["hosts"][0]["action"])
        self.assertEqual(hosts._recorded(file.parent), hashlib.sha256(hosts.SKILL).hexdigest())
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in file.parent.iterdir()), sorted(["SKILL.md", hosts.RECEIPT]))
        retry, error = hosts.run(self.home, "install", ["claude-code"], True)
        self.assertIsNone(error)
        self.assertEqual(retry["hosts"][0]["action"], "unchanged")

    def test_settings_and_mcp_files_are_never_created_or_modified(self):
        self.roots(".claude", ".codex", ".gemini/config", ".gemini/antigravity", ".cursor", ".copilot")
        for name in SETTINGS:
            (self.home / name).write_bytes(b"operator-owned: " + name.encode())
        before = self.snapshot()
        hosts.plan(self.home)
        self.assertEqual(before, self.snapshot())
        written = hosts.install(self.home)["written"]
        self.assertEqual(sorted(written), sorted(str(self.home / location / "SKILL.md") for location in (CLAUDE, SHARED, ANTIGRAVITY)))
        installed = self.snapshot()
        self.assertEqual({key: installed[key] for key in before}, before)
        self.assertEqual({key for key in installed if key not in before and installed[key][2] is not None},
                         {str(location / name) for location in (CLAUDE, SHARED, ANTIGRAVITY) for name in ("SKILL.md", hosts.RECEIPT)})
        hosts.uninstall(self.home, remove=True)
        removed = self.snapshot()
        self.assertEqual({key: removed[key] for key in before}, before)
        self.assertEqual([key for key in removed if removed[key][2] is not None and key not in before], [])

    def test_install_is_idempotent_and_replaces_only_its_own_earlier_copy(self):
        self.roots(".claude")
        hosts.install(self.home)
        skill = self.home / CLAUDE / "SKILL.md"
        first = self.snapshot()
        again = hosts.install(self.home)
        self.assertEqual((self.actions(again)["claude-code"], again["written"]), ("unchanged", []))
        self.assertEqual(first, self.snapshot())
        # An earlier release's text, exactly as its receipt recorded it, is ours to replace.
        earlier = b"---\nname: agent-huddle\ndescription: earlier release\n---\nOld text.\n"
        skill.write_bytes(earlier)
        skill.with_name(hosts.RECEIPT).write_text(json.dumps(
            {"package": "agent-huddle", "schema": 1, "sha256": hashlib.sha256(earlier).hexdigest()}))
        self.assertEqual(self.actions(hosts.plan(self.home))["claude-code"], "update")
        self.assertEqual(hosts.install(self.home)["written"], [str(skill)])
        self.assertEqual(first, self.snapshot())
        # The same text edited by its owner is not.
        skill.write_bytes(earlier + b"My own note.\n")
        edited = self.snapshot()
        self.assertEqual(self.actions(hosts.install(self.home))["claude-code"], "refuse: changed since it was installed")
        self.assertEqual(edited, self.snapshot())
        # An interrupted install leaves our exact text without a receipt; the next run completes it.
        skill.write_bytes(hosts.SKILL)
        skill.with_name(hosts.RECEIPT).unlink()
        self.assertEqual(self.actions(hosts.plan(self.home))["claude-code"], "install")
        hosts.install(self.home)
        self.assertEqual(first, self.snapshot())

    # Where an install can be killed, in order: the hard-link check, placing SKILL.md, then replacing its receipt.
    # Windows makes no check: it places with os.rename, which never replaces there.
    STEPS = ("skill", "receipt") if os.name == "nt" else ("check", "skill", "receipt")

    def killed(self, home, step):
        """Run install in a child that dies like SIGKILL just before the call that makes this step, whichever of
        os.link, os.rename and os.replace this platform makes it with: its staged file stays behind. "placed" dies just
        after the call that places SKILL.md, before the staged name goes (on Windows, a rename took it already)."""
        code = ("import os, sys; from pathlib import Path; from agent_huddle import hosts\n"
                "def step(source, target):\n"
                "    source, target = Path(source).name, Path(target).name\n"
                "    if target == hosts.RECEIPT: return 'receipt'\n"
                "    if source.startswith(hosts.STAGING): return 'skill' if target == 'SKILL.md' else 'check'\n"
                "def dying(real):\n"
                "    def place(source, target, *args, **kwargs):\n"
                "        if step(source, target) == sys.argv[2]: os._exit(9)\n"
                "        done = real(source, target, *args, **kwargs)\n"
                "        if step(source, target) == 'skill' and sys.argv[2] == 'placed': os._exit(9)\n"
                "        return done\n"
                "    return place\n"
                "os.link, os.rename, os.replace = dying(os.link), dying(os.rename), dying(os.replace)\n"
                "hosts.install(Path(sys.argv[1]))\n")
        run = subprocess.run([sys.executable, "-B", "-c", code, str(home), step],
                             env={**os.environ, "PYTHONPATH": str(SRC)}, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 9, run.stdout + run.stderr)  # The step was reached.

    def check_staged_note(self, action, expected, paths):
        outcome, separator, note = action.partition("; possible staged files: ")
        self.assertEqual(outcome, expected)
        if not paths:
            self.assertFalse(separator, action)
            return
        self.assertTrue(separator, action)
        for path in paths:
            self.assertIn(str(path), note)
        self.assertIn("inspect", note.lower())
        self.assertIn("hosts", note.lower())

    def test_install_adoption_and_uninstall_preserve_possible_staged_files_and_name_them_for_each_host(self):
        names = ["codex", "copilot-cli"]  # Both rows share this skill.
        cases = (("fresh", "install", "install"), ("adopt", "install", "install"),
                 ("installed", "uninstall", "remove"), ("alone", "uninstall", "absent"))
        for case, command, expected in cases:
            with self.subTest(case=case):
                home = self.home / case
                for root in (".codex", ".copilot"):
                    (home / root).mkdir(parents=True)
                skill = home / SHARED / "SKILL.md"
                if case == "installed":
                    hosts.install(home, names)
                else:
                    skill.parent.mkdir(parents=True)
                if case == "adopt":
                    skill.write_bytes(hosts.SKILL)
                    skill.chmod(0o600)
                note = skill.with_name(f"{hosts.STAGING}abcd1234")
                note.write_bytes(b"My notes.\n")
                mtime = note.stat().st_mtime_ns
                possible = [note]
                if case == "alone":
                    folder = skill.with_name(f"{hosts.STAGING}directory")
                    folder.mkdir()
                    (folder / "notes").write_bytes(b"Keep this too.")
                    possible.append(folder)
                if case == "installed":
                    alias = skill.with_name(f"{hosts.STAGING}old_link")
                    os.link(skill, alias)
                    possible.append(alias)
                before = self.snapshot()
                preview, _ = hosts.run(home, command, names, False)
                self.assertEqual(self.snapshot(), before)
                result, error = hosts.run(home, command, names, True)
                self.assertTrue(note.is_file(), "the owner's notes were removed")
                self.assertEqual((note.read_bytes(), note.stat().st_mtime_ns), (b"My notes.\n", mtime))
                self.assertIsNone(error)
                for output in (preview, result):
                    actions = self.actions(output)
                    self.assertEqual(set(actions), set(names))
                    for action in actions.values():
                        self.check_staged_note(action, expected, possible)
                self.assertEqual(skill.exists(), command == "install")
                if case == "alone":
                    self.assertEqual(result["removed"], [])
                    self.assertEqual((folder / "notes").read_bytes(), b"Keep this too.")
                if case == "installed":
                    self.assertEqual(alias.read_bytes(), hosts.SKILL)

    def test_a_killed_install_leaves_nothing_that_is_refused_later(self):
        for step in self.STEPS:
            with self.subTest(killed_at=step):
                home = self.home / step
                (home / ".claude").mkdir(parents=True)
                directory = home / CLAUDE
                self.killed(home, step)
                self.assertEqual((directory / "SKILL.md").exists(), step == "receipt")  # Placed only by then.
                staged, = directory.glob(hosts.STAGING + "*")  # No other name establishes whose file this is.
                self.check_staged_note(self.actions(hosts.plan(home))["claude-code"], "install", [staged])
                self.assertEqual(hosts.install(home)["written"], [str(directory / "SKILL.md")])
                self.assertEqual(hosts.uninstall(home, remove=True)["removed"], [str(directory / "SKILL.md")])
                self.assertEqual(list(directory.iterdir()), [staged])
                absent = hosts.uninstall(home, remove=True)
                self.check_staged_note(self.actions(absent)["claude-code"], "absent", [staged])

    def test_an_install_killed_before_its_staged_name_goes_is_completed_by_the_next(self):
        # Killed once SKILL.md is placed: where that is a hard link, the staged copy's name is still SKILL.md's second,
        # and an update's copy taken aside is still there. The next install adopts the text, and deletes both names.
        digest = hashlib.sha256(hosts.SKILL).hexdigest()
        for case in ("a fresh install", "an update"):
            with self.subTest(killed=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                if case == "an update":
                    self.earlier(skill)
                self.killed(home, "placed")
                names = sorted(path.name for path in skill.parent.iterdir())
                staged = [name for name in names if name.startswith(hosts.STAGING)]
                self.assertEqual(skill.read_bytes(), hosts.SKILL)
                self.assertEqual(len([name for name in names if hosts.KEPT_NAME.fullmatch(name)]), case == "an update")
                if os.name != "nt":  # Placed by a hard link; on Windows by a rename, which took the staged name.
                    (staged,) = staged
                    self.assertTrue(hosts.STAGED_NAME.fullmatch(staged), staged)  # The name mkstemp gives here.
                    self.assertTrue(os.path.samestat(os.lstat(skill.with_name(staged)), os.lstat(skill)))
                for command in (("plan",), ("install", "--yes")):  # Each exits 0.
                    run = self.cli(*command, "--host", "claude-code", home=home)
                    self.assertEqual(json.loads(run.stdout)["hosts"][0]["action"], "install")
                self.assertEqual(sorted(path.name for path in skill.parent.iterdir()), sorted(["SKILL.md", hosts.RECEIPT]))
                self.assertEqual((hosts._recorded(skill.parent), os.stat(skill).st_nlink), (digest, 1))
                self.cli("uninstall", "--yes", "--host", "claude-code", home=home)
                self.assertFalse(skill.parent.exists())

    @unittest.skipIf(os.name == "nt", "the link count is a POSIX check: Windows checks kind and bytes")
    def test_only_names_a_killed_run_left_beside_skill_md_do_not_count_against_adopting_it(self):
        # A staged copy placed as SKILL.md, or a copy put back, keeps its own name until its run deletes it. Only such a
        # name beside SKILL.md, the exact one a run gives, for the same file, is discounted: the applied run deletes it.
        # Any other name refuses as before: beside it, elsewhere, or a staging-like name that is not exactly ours. The
        # refusal counts only those.
        staged, kept = f"{hosts.STAGING}abc_1234", f"{hosts.KEPT}0123456789abcdef-SKILL.md"
        elsewhere = ("../SKILL.md.orig", True)  # In ~/.claude/skills, outside the skill's own directory.
        cases = {  # The other names made, as (name beside SKILL.md, whether it is SKILL.md's own file).
            "a staged name": [(staged, True)], "a kept name": [(kept, True)],
            "its owner's name beside it": [("SKILL-copy.md", True)], "a name elsewhere": [elsewhere],
            "ours beside it and one elsewhere": [(staged, True), elsewhere],
            "ours and its owner's beside it, and one elsewhere": [(staged, True), ("SKILL-copy.md", True), elsewhere],
            "a staged copy of another file and a name elsewhere": [(staged, False), elsewhere],
            **{f"a name like a staged one: {name}": [(name, True)] for name in (
                f"{hosts.STAGING}abc_123", f"{hosts.STAGING}abc_12345", f"{hosts.STAGING}ABC_1234")}}
        for case, others in cases.items():
            with self.subTest(case=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                skill.parent.mkdir(parents=True)
                skill.write_bytes(hosts.SKILL)  # Copied by hand, or placed by a run killed before its receipt.
                skill.chmod(0o600)
                for name, same in others:
                    if same:
                        os.link(skill, skill.parent / name)
                    else:
                        (skill.parent / name).write_bytes(hosts.SKILL)
                before, copied = self.snapshot(), os.stat(skill)
                adopted = case in ("a staged name", "a kept name")
                names = "2 other names" if "owner's beside it, and one" in case else "another name"
                expected = "install" if adopted else (f"refuse: {skill} holds this release's skill but it has {names};"
                                                      " replace it with a plain copy, then install again")
                planned = self.actions(hosts.plan(home, ["claude-code"]))["claude-code"]
                self.assertEqual(self.snapshot(), before)  # plan discounts a name, and never deletes it.
                result, error = hosts.run(home, "install", ["claude-code"], True)
                self.assertEqual(error, None if adopted else "refused for claude-code; see each host's action")
                possible = [skill.parent / name for name, same in others if name.startswith(hosts.STAGING)
                            and not (same and hosts.STAGED_NAME.fullmatch(name))]
                for action in (planned, self.actions(result)["claude-code"]):
                    if possible:
                        self.check_staged_note(action, expected, possible)
                    else:
                        self.assertEqual(action.partition("; possible staged files: ")[0], expected)
                if not adopted:
                    self.assertEqual(self.snapshot(), before)
                    continue
                self.assertEqual(sorted(path.name for path in skill.parent.iterdir()), sorted(["SKILL.md", hosts.RECEIPT]))
                self.assertTrue(os.path.samestat(os.stat(skill), copied))
                self.assertEqual(os.stat(skill).st_nlink, 1)

    @unittest.skipIf(os.name == "nt", "the link count is a POSIX check: Windows checks kind and bytes")
    def test_a_skill_md_given_a_name_of_ours_as_it_is_checked_is_not_adopted(self):
        # Names are discounted from the count the open file had. One of ours made after the open is one more than that
        # count holds, so no number of other names can be told: it is refused as changed, never as a negative count.
        skill = self.home / CLAUDE / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(hosts.SKILL)
        skill.chmod(0o600)
        os.link(skill, skill.with_name(f"{hosts.STAGING}abc_1234"))
        fstat = os.fstat

        def linked_once_opened(fd):
            found = fstat(fd)
            os.link(skill, skill.with_name(f"{hosts.STAGING}xyz_5678"))
            return found
        with mock.patch.object(os, "fstat", linked_once_opened):
            self.assertEqual(hosts._adoption(skill), f"changed while it was checked: {skill}")

    def test_a_staged_name_left_beside_an_unchanged_skill_md_goes_when_install_is_applied(self):
        # An adoption writes the receipt, then deletes the staged name a killed run left as SKILL.md's second. Killed
        # between the two, every later install finds SKILL.md unchanged: applied, it deletes that name too, which holds
        # the very bytes in place. A staged name for another file may be a concurrent run's, and stays.
        self.roots(".claude")
        skill = self.home / CLAUDE / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(hosts.SKILL)
        skill.with_name(hosts.RECEIPT).write_text(json.dumps(
            {"package": "agent-huddle", "schema": 1, "sha256": hashlib.sha256(hosts.SKILL).hexdigest()}))
        ours, theirs = skill.with_name(f"{hosts.STAGING}abc_1234"), skill.with_name(f"{hosts.STAGING}xyz_5678")
        os.link(skill, ours)
        theirs.write_bytes(hosts.SKILL)  # Our text in another file: a concurrent run's staged copy.
        before = self.snapshot()
        preview = hosts.plan(self.home, ["claude-code"])
        self.check_staged_note(self.actions(preview)["claude-code"], "unchanged", [theirs])
        self.assertEqual(self.snapshot(), before)  # plan deletes nothing.
        with mock.patch.object(Path, "unlink", side_effect=PermissionError(errno.EACCES, "denied")):
            result, error = hosts.run(self.home, "install", ["claude-code"], True)
        self.assertEqual(error, "failed for claude-code; see each host's action")
        self.check_staged_note(self.actions(result)["claude-code"], "fail: [Errno 13] denied", [theirs])
        self.assertEqual(self.snapshot(), before)
        result, error = hosts.run(self.home, "install", ["claude-code"], True)
        self.assertEqual((result["written"], error), ([], None))
        self.check_staged_note(self.actions(result)["claude-code"], "unchanged", [theirs])
        self.assertNotIn(str(ours), self.actions(result)["claude-code"])
        self.assertEqual(sorted(path.name for path in skill.parent.iterdir()),
                         sorted(["SKILL.md", hosts.RECEIPT, theirs.name]))
        self.assertEqual((os.stat(skill).st_nlink, skill.read_bytes(), theirs.read_bytes()),
                         (1, hosts.SKILL, hosts.SKILL))

    def test_an_update_killed_after_placing_skill_md_is_removed_by_uninstall(self):
        # Killed before the receipt is replaced: the receipt still records the earlier text, and SKILL.md holds this
        # release's. The receipt shows agent-huddle installed here, so our exact text is ours to remove.
        self.roots(".claude")
        skill = self.home / CLAUDE / "SKILL.md"
        earlier = self.earlier(skill)
        self.killed(self.home, "receipt")
        staged, = skill.parent.glob(hosts.STAGING + "*")
        self.assertEqual((skill.read_bytes(), hosts._recorded(skill.parent)),
                         (hosts.SKILL, hashlib.sha256(earlier).hexdigest()))
        before = self.snapshot()
        preview = hosts.uninstall(self.home, ["claude-code"])
        self.check_staged_note(self.actions(preview)["claude-code"], "remove", [staged])
        self.assertEqual(self.snapshot(), before)
        result, error = hosts.run(self.home, "uninstall", ["claude-code"], True)
        self.assertEqual((result["removed"], error), ([str(skill)], None))
        self.check_staged_note(self.actions(result)["claude-code"], "remove", [staged])
        self.assertEqual(list(skill.parent.iterdir()), [staged])

    def test_our_exact_text_without_a_receipt_is_kept_by_uninstall_until_install_adopts_it(self):
        # Copying SKILL.md by hand is a supported path, so without a receipt our exact text may be the owner's own copy:
        # uninstall keeps it and says how to have it removed. install writes the receipt, and then it is ours.
        keep = ("keep: SKILL.md holds this release's exact text, but no receipt records that agent-huddle placed it (a"
                " copy made by hand, or an install interrupted before its receipt); run install to adopt it, or delete"
                " it yourself")
        for case in ("copied by hand", "an install killed before its receipt"):
            with self.subTest(case=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                if case == "copied by hand":
                    skill.parent.mkdir(parents=True)
                    skill.write_bytes(hosts.SKILL)
                    skill.chmod(0o600)  # No one else may write it, whatever the umask: install adopts it.
                else:
                    self.killed(home, "receipt")
                staged = list(skill.parent.glob(hosts.STAGING + "*"))
                before = self.snapshot()
                preview = hosts.uninstall(home, ["claude-code"])
                self.check_staged_note(self.actions(preview)["claude-code"], keep, staged)
                result, error = hosts.run(home, "uninstall", ["claude-code"], True)
                self.assertEqual((result["removed"], error), ([], None))
                self.check_staged_note(self.actions(result)["claude-code"], keep, staged)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(hosts.install(home, ["claude-code"])["written"], [str(skill)])
                result, error = hosts.run(home, "uninstall", ["claude-code"], True)
                self.assertEqual((result["removed"], error), ([str(skill)], None))
                self.check_staged_note(self.actions(result)["claude-code"], "remove", staged)
                if staged:
                    self.assertEqual(list(skill.parent.iterdir()), staged)
                else:
                    self.assertFalse(skill.parent.exists())

    def test_uninstall_removes_only_files_that_still_match_what_was_installed(self):
        self.roots(".claude", ".codex", ".gemini/antigravity")
        hosts.install(self.home)
        shared = self.home / SHARED / "SKILL.md"
        shared.write_bytes(hosts.SKILL + b"Edited after install.\n")
        (self.home / ANTIGRAVITY / "notes.md").write_bytes(b"mine\n")
        installed = self.snapshot()
        preview = hosts.uninstall(self.home)
        self.assertEqual((preview["applied"], preview["removed"]), (False, []))
        self.assertEqual(installed, self.snapshot())
        result = hosts.uninstall(self.home, remove=True)
        self.assertEqual(self.actions(result), {
            "claude-code": "remove", "antigravity": "remove", "codex": "keep: changed since it was installed",
            "gemini-cli": "keep: changed since it was installed", "cursor": "keep: changed since it was installed",
            "copilot-cli": "keep: changed since it was installed"})
        self.assertEqual(sorted(result["removed"]), sorted(str(self.home / location / "SKILL.md") for location in (CLAUDE, ANTIGRAVITY)))
        self.assertFalse((self.home / CLAUDE).exists())
        self.assertTrue((self.home / ".claude" / "skills").is_dir())  # Only our own directory goes.
        self.assertEqual(sorted(path.name for path in (self.home / ANTIGRAVITY).iterdir()), ["notes.md"])
        self.assertEqual(shared.read_bytes(), installed[str(SHARED / "SKILL.md")][2])
        self.assertEqual(self.actions(hosts.uninstall(self.home, ["claude-code"], remove=True)), {"claude-code": "absent"})

    def test_an_edit_saved_after_uninstall_checked_the_copy_is_put_back_never_deleted(self):
        self.roots(".codex")
        hosts.install(self.home)
        skill, edit = self.home / SHARED / "SKILL.md", b"An editor saved this change.\n"
        decided = hosts._kept

        def edit_after_check(*args):  # The owner saves an edit once the copy was found unchanged, before it goes.
            action = decided(*args)
            skill.write_bytes(edit)
            return action
        with mock.patch.object(hosts, "_kept", edit_after_check):
            result, error = hosts.run(self.home, "uninstall", ["codex"], True)
        self.assertEqual((self.actions(result), result["removed"], error),
                         ({"codex": "keep: changed since it was installed"}, [], None))
        self.assertEqual(skill.read_bytes(), edit)
        self.assertEqual(sorted(path.name for path in skill.parent.iterdir()), sorted(["SKILL.md", hosts.RECEIPT]))

    def earlier(self, skill):
        """An earlier release's copy at this SKILL.md, exactly as its receipt recorded it."""
        text = b"---\nname: agent-huddle\ndescription: earlier release\n---\nOld text.\n"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_bytes(text)
        skill.with_name(hosts.RECEIPT).write_text(json.dumps(
            {"package": "agent-huddle", "schema": 1, "sha256": hashlib.sha256(text).hexdigest()}))
        return text

    def test_install_never_replaces_a_skill_file_saved_after_its_plan(self):
        # Saved once the plan was made, or once install took the old copy aside (or found none) and before it links
        # its own in: either way theirs stays.
        planned, rename = hosts.plan, os.rename
        for found, when in [(found, when) for found in ("our earlier copy", "nothing") for when in ("plan", "rename")]:
            with self.subTest(found=found, saved_after=when):
                home = self.home / found / when
                skill = home / CLAUDE / "SKILL.md"
                skill.parent.mkdir(parents=True)
                if found == "nothing":
                    other, action = b"# someone else's skill\n", hosts.UNRELATED
                else:
                    other, action = self.earlier(skill) + b"My own note.\n", "refuse: changed since it was installed"
                before = {path.name: path.read_bytes() for path in skill.parent.iterdir()}
                self.assertEqual(self.actions(hosts.plan(home, ["claude-code"])),
                                 {"claude-code": "install" if found == "nothing" else "update"})

                def save_after_plan(*args):
                    result = planned(*args)
                    skill.write_bytes(other)
                    return result

                def save_after_rename(source, target):
                    try:
                        return rename(source, target)
                    finally:
                        if Path(source) == skill:
                            skill.write_bytes(other)
                hook = (hosts, "plan", save_after_plan) if when == "plan" else (os, "rename", save_after_rename)
                with mock.patch.object(*hook):
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                self.assertEqual((self.actions(result), result["written"], error),
                                 ({"claude-code": action}, [], "refused for claude-code; see each host's action"))
                self.assertEqual({path.name: path.read_bytes() for path in skill.parent.iterdir()},
                                 {**before, "SKILL.md": other})

    def test_a_changed_copy_that_cannot_go_back_stays_beside_the_new_file_and_its_row_names_it(self):
        # An edit is saved after the check, and another file is saved in its place before the edited copy can go back.
        edit, new = b"An edit saved after the check.\n", b"A file saved in its place.\n"
        for command, check, prefix in (("uninstall", "_kept", "keep: "), ("install", "plan", "refuse: ")):
            with self.subTest(command=command):
                skill = self.home / command / CLAUDE / "SKILL.md"
                self.earlier(skill)
                decided, rename = getattr(hosts, check), os.rename

                def edit_after_check(*args):
                    result = decided(*args)
                    skill.write_bytes(edit)
                    return result

                def save_in_its_place(source, target):
                    rename(source, target)
                    if Path(source) == skill:
                        skill.write_bytes(new)
                with (mock.patch.object(hosts, check, edit_after_check),
                      mock.patch.object(os, "rename", save_in_its_place)):
                    result, _ = hosts.run(self.home / command, command, ["claude-code"], True)
                left = [path for path in skill.parent.glob("*") if path.name not in ("SKILL.md", hosts.RECEIPT)]
                self.assertEqual(len(left), 1, self.actions(result))
                (kept,) = left
                row = f"{prefix}changed since it was installed; that copy is kept as {kept}: a new SKILL.md was saved"
                self.assertEqual(self.actions(result), {"claude-code": row + " in its place"})
                self.assertEqual((skill.read_bytes(), kept.read_bytes()), (new, edit))
                self.assertFalse(kept.name.startswith(hosts.STAGING))  # Never deleted as a leftover.
                self.assertEqual(hosts._leftovers(skill.parent), [])

    @unittest.skipIf(os.name == "nt", "Windows places with os.rename, which never replaces, not os.link")
    def test_a_placement_that_fails_leaves_the_previous_skill_in_place(self):
        # The new copy is linked in before the old one goes. A link that fails puts the old copy back; one that cannot
        # go back either is named in the row; a SKILL.md saved meanwhile is never replaced.
        link, saved, full = os.link, b"Saved there meanwhile.\n", f"[Errno {errno.ENOSPC}] {os.strerror(errno.ENOSPC)}"
        for case in ("put back", "cannot go back", "saved meanwhile"):
            with self.subTest(case=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                earlier = self.earlier(skill)
                before = {path.name: path.read_bytes() for path in skill.parent.iterdir()}

                def failing(source, target, *args, **kwargs):
                    name = Path(source).name
                    if Path(target) == skill and (name.startswith(hosts.STAGING) or
                                                  case == "cannot go back" and name.startswith(hosts.KEPT)):
                        if case == "saved meanwhile":
                            skill.write_bytes(saved)
                        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                    return link(source, target, *args, **kwargs)
                with mock.patch.object(os, "link", failing):
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                self.assertEqual((result["written"], error), ([], "failed for claude-code; see each host's action"))
                after = {path.name: path.read_bytes() for path in skill.parent.iterdir()}
                if case == "cannot go back":
                    (kept,) = [path for path in skill.parent.iterdir() if path.name.startswith(hosts.KEPT)]
                    self.assertEqual(self.actions(result), {"claude-code": f"fail: {full}; SKILL.md is kept as {kept}:"
                                                                           f" it could not be put back ({full})"})
                    self.assertEqual(after, {hosts.RECEIPT: before[hosts.RECEIPT], kept.name: earlier})
                else:
                    self.assertEqual(self.actions(result), {"claude-code": f"fail: {full}"})
                    self.assertEqual(after, {**before, "SKILL.md": saved} if case == "saved meanwhile" else before)

    @unittest.skipIf(os.name == "nt", "Windows places with os.rename, which never replaces, not os.link")
    def test_a_file_system_without_hard_links_is_refused_before_anything_is_changed(self):
        # There a placement could only replace, and might discard a SKILL.md saved meanwhile. The check links the staged
        # copy to a second name before SKILL.md is touched; the row says what to do instead.
        planned, other = hosts.plan, b"# a skill its owner saved after the plan\n"
        for code in sorted({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}):  # One errno on Linux.
            for found in ("nothing", "our earlier copy", "a file saved after the plan"):
                with self.subTest(errno=errno.errorcode[code], found=found):
                    home = self.home / errno.errorcode[code] / found
                    skill = home / CLAUDE / "SKILL.md"
                    (home / ".claude").mkdir(parents=True)
                    if found == "our earlier copy":
                        self.earlier(skill)
                    expected = [self.snapshot()]

                    def save_after_plan(*args):
                        result = planned(*args)
                        skill.parent.mkdir(parents=True)
                        skill.write_bytes(other)
                        expected[0] = self.snapshot()
                        return result

                    def refused(*args, **kwargs):
                        raise OSError(code, os.strerror(code))
                    with (mock.patch.object(hosts, "plan", save_after_plan if found.startswith("a file") else planned),
                          mock.patch.object(os, "link", refused)):
                        result, error = hosts.run(home, "install", ["claude-code"], True)
                    message = (f"fail: {skill.parent} is on a file system that makes no hard links ([Errno {code}]"
                               f" {os.strerror(code)}), so the skill cannot be placed without risking an overwrite;"
                               " nothing was changed: copy plugins/agent-huddle/skills/agent-huddle/SKILL.md from the"
                               " release there yourself")
                    self.assertEqual((self.actions(result), result["written"], error),
                                     ({"claude-code": message}, [], "failed for claude-code; see each host's action"))
                    self.assertEqual(self.snapshot(), expected[0])  # No aside, staged or probe file; no new directory.

    def test_our_exact_text_copied_by_hand_is_adopted_without_a_hard_link(self):
        # The remedy where hard links are refused is to copy SKILL.md by hand. That copy, with no receipt or one an
        # earlier release left, needs only the receipt, which is our own file to replace and takes no hard link.
        digest = hashlib.sha256(hosts.SKILL).hexdigest()
        receipt = (json.dumps({"package": "agent-huddle", "schema": 1, "sha256": digest}, indent=2) + "\n").encode()

        def refused(*args, **kwargs):
            raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
        for case in ("no receipt", "an earlier release's receipt"):
            with self.subTest(case=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                if case != "no receipt":
                    self.earlier(skill)
                skill.parent.mkdir(parents=True, exist_ok=True)
                skill.write_bytes(hosts.SKILL)  # Copied by hand, and no one else may write it, whatever the umask.
                skill.chmod(0o600)
                before, copied = self.snapshot(), os.stat(skill)
                self.assertEqual(self.actions(hosts.plan(home, ["claude-code"])), {"claude-code": "install"})
                with mock.patch.object(os, "link", refused):
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                    self.assertEqual((self.actions(result), result["written"], error),
                                     ({"claude-code": "install"}, [str(skill)], None))
                    self.assertEqual(skill.with_name(hosts.RECEIPT).read_bytes(), receipt)
                    self.assertTrue(os.path.samestat(os.stat(skill), copied))  # The owner's copy itself is kept.
                    after = self.snapshot()
                    self.assertEqual({key: after[key] for key in after if not key.endswith(hosts.RECEIPT)},
                                     {key: before[key] for key in before if not key.endswith(hosts.RECEIPT)})
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                    self.assertEqual((self.actions(result), result["written"], error),
                                     ({"claude-code": "unchanged"}, [], None))
                    self.assertEqual(self.snapshot(), after)

    @unittest.skipIf(os.name == "nt", "owner, link count and mode are POSIX checks: Windows checks kind and bytes")
    def test_our_exact_text_is_adopted_only_from_a_private_plain_copy_and_is_never_changed(self):
        # Adoption vouches for the owner's copy as it is, and a chmod would reach every other name of it: so it takes
        # a plain file of this user's with one name that no one else may write. Anything else is refused with what to
        # do, and left exactly as it is, without a receipt.
        fstat, uid = os.fstat, os.getuid()

        def another_owner(fd):
            found = fstat(fd)
            return mock.Mock(st_mode=found.st_mode, st_nlink=found.st_nlink, st_uid=found.st_uid + 1,
                             st_ino=found.st_ino, st_dev=found.st_dev)  # Still the file its name leads to.
        for case in ("mode 0666", "mode 0620", "a second name", "another user's"):
            with self.subTest(case=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                skill.parent.mkdir(parents=True)
                skill.write_bytes(hosts.SKILL)  # Copied by hand.
                skill.chmod(int(case[-4:], 8) if case.startswith("mode") else 0o600)
                if case == "a second name":
                    os.link(skill, home / "SKILL.md.orig")
                reason = {"mode 0666": f"others may write it (mode 0666); run chmod 600 {skill}",
                          "mode 0620": f"others may write it (mode 0620); run chmod 600 {skill}",
                          "a second name": "it has another name; replace it with a plain copy",
                          "another user's": f"another user owns it (uid {uid + 1}); replace it with a copy of your own"}
                refused = {"claude-code": f"refuse: {skill} holds this release's skill but {reason[case]}, then install"
                                          " again"}
                before, copied = self.snapshot(), os.stat(skill)
                owner = (mock.patch.object(os, "fstat", another_owner) if case == "another user's"
                         else contextlib.nullcontext())
                with owner:
                    self.assertEqual(self.actions(hosts.plan(home, ["claude-code"])), refused)
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                self.assertEqual((self.actions(result), result["written"], error),
                                 (refused, [], "refused for claude-code; see each host's action"))
                self.assertEqual(self.snapshot(), before)  # No receipt; every name, mode and byte as it was.
                self.assertTrue(os.path.samestat(os.stat(skill), copied))
                if case == "mode 0666":  # Done as the row says, the next install adopts the copy as it is.
                    skill.chmod(0o600)
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                    self.assertEqual((self.actions(result), result["written"], error),
                                     ({"claude-code": "install"}, [str(skill)], None))
                    self.assertEqual(hosts._recorded(skill.parent), hashlib.sha256(hosts.SKILL).hexdigest())
                    self.assertTrue(os.path.samestat(os.stat(skill), copied))
                    self.assertEqual(os.stat(skill).st_mode & 0o777, 0o600)

    @unittest.skipIf(os.name == "nt", "making a symlink takes a privilege on Windows")
    def test_a_symlinked_skill_md_is_never_adopted_even_when_it_comes_after_the_plan(self):
        # A symlink there when the plan looks is refused. One put there after the plan, as install opens the copy it
        # would adopt, is never vouched for: nothing is written, and the link and its target stay as they are. Without
        # O_NOFOLLOW (Windows) the open follows it, and the look at the name itself refuses it.
        target = self.home / "elsewhere.md"
        target.write_bytes(hosts.SKILL)  # Our exact text, private, one name: what adoption would vouch for.
        target.chmod(0o600)
        opened, planned = os.open, hosts.plan
        for when, nofollow in [(when, flag) for when in ("before the plan", "after the plan") for flag in (1, 0)]:
            with self.subTest(symlinked=when, O_NOFOLLOW=bool(nofollow)):
                home = self.home / when / str(nofollow)
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                skill.parent.mkdir(parents=True)
                if when == "before the plan":
                    skill.symlink_to(target)
                else:
                    skill.write_bytes(hosts.SKILL)
                    skill.chmod(0o600)
                armed = []

                def plan_then_arm(*args):
                    result = planned(*args)
                    armed.append(True)
                    return result

                def symlinked_as_opened(path, flags, *args, **kwargs):
                    if armed and when == "after the plan" and Path(path) == skill and not skill.is_symlink():
                        skill.unlink()
                        skill.symlink_to(target)
                    return opened(path, flags, *args, **kwargs)
                platform = contextlib.nullcontext() if nofollow else mock.patch.object(os, "O_NOFOLLOW", 0)
                with (mock.patch.object(hosts, "plan", plan_then_arm),
                      mock.patch.object(os, "open", symlinked_as_opened), platform):
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                self.assertEqual((self.actions(result), result["written"], error),
                                 ({"claude-code": f"refuse: symlink in the path: {skill}"}, [],
                                  "refused for claude-code; see each host's action"))
                self.assertEqual(sorted(path.name for path in skill.parent.iterdir()), ["SKILL.md"])  # No receipt.
                self.assertEqual(os.readlink(skill), str(target))
                self.assertEqual((target.read_bytes(), target.stat().st_mode & 0o777), (hosts.SKILL, 0o600))

    @unittest.skipIf(os.name == "nt", "Windows replaces no file that is open")
    def test_a_skill_md_replaced_as_install_checks_it_is_not_adopted(self):
        # install judges the copy it opened. A file saved in its place once it was opened is another file, and the name
        # no longer leads to what was judged: nothing is written, and the file saved there stays.
        skill, other = self.home / CLAUDE / "SKILL.md", b"# a skill saved meanwhile\n"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(hosts.SKILL)
        skill.chmod(0o600)
        fstat, planned, armed = os.fstat, hosts.plan, []

        def plan_then_arm(*args):
            result = planned(*args)
            armed.append(True)
            return result

        def replaced_once_opened(fd):
            found = fstat(fd)
            if armed:
                armed.clear()
                saved = skill.with_name("saved.md")
                saved.write_bytes(other)
                os.replace(saved, skill)
            return found
        with (mock.patch.object(hosts, "plan", plan_then_arm), mock.patch.object(os, "fstat", replaced_once_opened)):
            result, error = hosts.run(self.home, "install", ["claude-code"], True)
        self.assertEqual((self.actions(result), result["written"], error),
                         ({"claude-code": f"refuse: changed while it was checked: {skill}"}, [],
                          "refused for claude-code; see each host's action"))
        self.assertEqual({path.name: path.read_bytes() for path in skill.parent.iterdir()}, {"SKILL.md": other})

    # What a plan to put a copy back adds: that takes a hard link, except on Windows, where it is a rename.
    by_hand = "move it back as SKILL.md yourself, or delete it"
    links = "" if os.name == "nt" else f"; putting it back needs hard links: on a file system without them, {by_hand}"

    def interrupted(self, skill, name="0123456789abcdef"):
        """What a run killed right after taking SKILL.md aside leaves: no SKILL.md, the copy under a kept name."""
        kept = skill.with_name(f"{hosts.KEPT}{name}-SKILL.md")
        skill.rename(kept)
        return kept

    def test_an_interrupted_run_is_completed_by_the_next_install_or_uninstall(self):
        # Killed after its rename, an update leaves the earlier release's copy aside and an uninstall leaves ours. The
        # next applied run puts the copy back, never over a file, then decides as usual; plan only says it would.
        for case in ("an update", "an uninstall"):
            for command in ("install", "uninstall"):
                with self.subTest(interrupted=case, then=command):
                    home = self.home / case / command
                    skill = home / CLAUDE / "SKILL.md"
                    (home / ".claude").mkdir(parents=True)
                    if case == "an update":
                        self.earlier(skill)
                    else:
                        hosts.install(home)
                    kept = self.interrupted(skill)
                    before = self.snapshot()
                    restore = (f"restore: a copy of SKILL.md kept aside is at {kept}; it goes back as SKILL.md first,"
                               " then this location is decided as usual" + self.links)
                    previews = (hosts.plan(home, ["claude-code"]), hosts.run(home, command, ["claude-code"], False)[0])
                    self.assertEqual([self.actions(result) for result in previews], [{"claude-code": restore}] * 2)
                    self.assertEqual(self.snapshot(), before)
                    result, error = hosts.run(home, command, ["claude-code"], True)
                    if command == "uninstall":
                        self.assertEqual((self.actions(result), result["removed"], error),
                                         ({"claude-code": "remove"}, [str(skill)], None))
                        self.assertFalse(skill.parent.exists())
                        continue
                    self.assertEqual((self.actions(result), error),
                                     ({"claude-code": "update" if case == "an update" else "unchanged"}, None))
                    self.assertEqual({path.name: path.read_bytes() for path in skill.parent.iterdir()},
                                     {"SKILL.md": hosts.SKILL, hosts.RECEIPT: (json.dumps(
                                         {"package": "agent-huddle", "schema": 1, "sha256": hashlib.sha256(
                                             hosts.SKILL).hexdigest()}, indent=2) + "\n").encode()})

    def test_a_name_a_killed_run_left_beside_skill_md_is_dropped(self):
        # A second name for SKILL.md (killed between putting a copy back and deleting its kept name), or a copy of ours
        # beside the SKILL.md that replaced it (killed before the copy taken aside went): applied runs drop only that.
        for case in ("a second name", "a copy of ours"):
            for command in ("install", "uninstall"):
                with self.subTest(left=case, then=command):
                    home = self.home / case / command
                    skill = home / CLAUDE / "SKILL.md"
                    (home / ".claude").mkdir(parents=True)
                    kept = skill.with_name(f"{hosts.KEPT}0123456789abcdef-SKILL.md")
                    if case == "a second name":
                        hosts.install(home)
                        os.link(skill, kept)
                    else:
                        kept.parent.mkdir(parents=True)
                        kept.write_bytes(self.earlier(skill))
                        skill.unlink()
                        skill.write_bytes(hosts.SKILL)
                    planned = "unchanged" if case == "a second name" else "install"
                    before = self.snapshot()
                    self.assertEqual(self.actions(hosts.plan(home, ["claude-code"])), {"claude-code": planned})
                    self.assertEqual(self.snapshot(), before)
                    result, error = hosts.run(home, command, ["claude-code"], True)
                    self.assertEqual((self.actions(result), error),
                                     ({"claude-code": planned if command == "install" else "remove"}, None))
                    if command == "uninstall":
                        self.assertFalse(skill.parent.exists())
                    else:
                        self.assertEqual(sorted(path.name for path in skill.parent.iterdir()),
                                         sorted(["SKILL.md", hosts.RECEIPT]))
                        self.assertEqual(skill.read_bytes(), hosts.SKILL)

    def test_copies_kept_aside_that_cannot_be_told_ours_are_left_alone_and_named(self):
        # With SKILL.md gone, only one unedited copy of ours, a plain file of this user's, goes back. Any other copy
        # might be the owner's: nothing is written, and the row says where each is and what to do.
        cases = ["edited", "several", "a directory"] + ([] if os.name == "nt" else ["a symlink", "another user's"])
        for case in cases:
            with self.subTest(kept=case):
                home = self.home / case
                skill = home / CLAUDE / "SKILL.md"
                (home / ".claude").mkdir(parents=True)
                text = self.earlier(skill)
                kept = [self.interrupted(skill)]
                if case == "edited":
                    kept[0].write_bytes(text + b"My own note.\n")
                elif case == "several":
                    kept.append(kept[0].with_name(f"{hosts.KEPT}fedcba9876543210-SKILL.md"))
                    kept[1].write_bytes(text)
                elif case == "a directory":
                    kept[0].unlink()
                    kept[0].mkdir()
                elif case == "a symlink":
                    elsewhere = home / "elsewhere.md"
                    kept[0].rename(elsewhere)
                    kept[0].symlink_to(elsewhere)
                kept.sort()
                if len(kept) == 1:
                    note = (f"a copy of SKILL.md kept aside is at {kept[0]}; inspect it, then move it back as SKILL.md"
                            " or delete it")
                else:
                    note = (f"copies of SKILL.md kept aside are at {kept[0]}, {kept[1]}; inspect them, then move one"
                            " back as SKILL.md and delete the others")
                before = self.snapshot()
                owner = (mock.patch.object(os, "getuid", return_value=os.getuid() + 1) if case == "another user's"
                         else contextlib.nullcontext())
                with owner:
                    refused = {"claude-code": "refuse: " + note}
                    self.assertEqual(self.actions(hosts.plan(home, ["claude-code"])), refused)
                    result, error = hosts.run(home, "install", ["claude-code"], True)
                    self.assertEqual((self.actions(result), error),
                                     (refused, "refused for claude-code; see each host's action"))
                    result, error = hosts.run(home, "uninstall", ["claude-code"], True)
                    self.assertEqual((self.actions(result), result["removed"], error),
                                     ({"claude-code": "keep: " + note}, [], None))
                self.assertEqual(self.snapshot(), before)

    def test_an_edited_copy_kept_aside_beside_skill_md_is_named_in_every_row_and_kept(self):
        # However it came there, an edited copy under the name a run gives one it takes aside is the owner's: every row
        # for its location names it, in the plan and once applied, whatever the row says, and its bytes stay.
        self.roots(".codex")
        hosts.install(self.home)
        skill, edit = self.home / SHARED / "SKILL.md", b"A saved edit of the earlier copy.\n"
        kept = skill.with_name(f"{hosts.KEPT}0123456789abcdef-SKILL.md")
        kept.write_bytes(edit)
        note = f"; a copy of SKILL.md kept aside is at {kept}"
        full = f"[Errno {errno.ENOSPC}] {os.strerror(errno.ENOSPC)}"

        def failing(real):
            """Placing the staged copy as SKILL.md fails, whichever call makes it: os.link, or os.rename on Windows."""
            def place(source, target, *args, **kwargs):
                if Path(source).name.startswith(hosts.STAGING) and Path(target) == skill:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                return real(source, target, *args, **kwargs)
            return place
        for command, earlier, fails, actions in (  # The action in plan, in the preview, once applied.
                ("install", False, False, ("unchanged", "unchanged", "unchanged")),
                ("install", True, True, ("update", "update", f"fail: {full}")),
                ("install", True, False, ("update", "update", "update")),
                ("uninstall", False, False, ("unchanged", "remove", "remove"))):
            with self.subTest(command=command, earlier=earlier, applied=actions[2]):
                if earlier:
                    self.earlier(skill)
                results = [hosts.plan(self.home, ["codex"]), hosts.run(self.home, command, ["codex"], False)[0]]
                placement = (mock.patch.multiple(os, link=failing(os.link), rename=failing(os.rename)) if fails
                             else contextlib.nullcontext())
                with placement:
                    results.append(hosts.run(self.home, command, ["codex"], True)[0])
                self.assertEqual([self.actions(result) for result in results],
                                 [{"codex": action + note} for action in actions])
                self.assertEqual(kept.read_bytes(), edit)
        self.assertEqual(sorted(path.name for path in skill.parent.iterdir()), [kept.name])

    def test_a_copy_kept_aside_that_goes_after_the_run_acted_never_fails_what_was_done(self):
        # Once this run has acted, another run takes its SKILL.md aside and drops that copy between this run's listing
        # and its look at it: the copy is not named, the row keeps what was done, and the run succeeds. Any other error
        # listing the copies then is noted beside the action, never in its place.
        named, lstat, edit = hosts._named, os.lstat, b"A saved edit of the earlier copy.\n"
        note = (f"; copies of SKILL.md kept aside could not be listed: [Errno {errno.EACCES}]"
                f" {os.strerror(errno.EACCES)}: ")
        for command, action in (("install", "install"), ("install", "update"), ("uninstall", "remove")):
            for race in ("gone", "denied"):
                with self.subTest(command=command, action=action, race=race):
                    home = self.home / action / race
                    skill = home / CLAUDE / "SKILL.md"
                    (home / ".claude").mkdir(parents=True)
                    if action == "install":  # Our exact text copied by hand: adopted.
                        skill.parent.mkdir(parents=True)
                        skill.write_bytes(hosts.SKILL)
                        skill.chmod(0o600)
                    elif action == "update":
                        self.earlier(skill)
                    else:
                        hosts.install(home)
                    kept = skill.with_name(f"{hosts.KEPT}0123456789abcdef-SKILL.md")
                    kept.write_bytes(edit)
                    goes, acted = skill.with_name(f"{hosts.KEPT}fedcba9876543210-SKILL.md"), []

                    def after_the_act(home, rows, applied=False):
                        if applied:  # Another run takes its SKILL.md aside here...
                            acted.append(True)
                            goes.write_bytes(hosts.SKILL)
                        return named(home, rows, applied)

                    def looked_at(path, *args, **kwargs):  # ...and drops it before this run looks at it.
                        if acted and Path(path) == goes:
                            if race == "denied":
                                raise OSError(errno.EACCES, os.strerror(errno.EACCES), str(goes))
                            goes.unlink(missing_ok=True)
                        return lstat(path, *args, **kwargs)
                    with (mock.patch.object(hosts, "_named", after_the_act),
                          mock.patch.object(os, "lstat", looked_at)):
                        result, error = hosts.run(home, command, ["claude-code"], True)
                    at = f"; a copy of SKILL.md kept aside is at {kept}"  # install's plan named it already.
                    expected = (action + (at if command == "install" or race == "gone" else "")
                                + (f"{note}{str(goes)!r}" if race == "denied" else ""))  # As OSError shows it.
                    self.assertEqual((self.actions(result), error), ({"claude-code": expected}, None))
                    self.assertEqual(result["written" if command == "install" else "removed"], [str(skill)])
                    self.assertEqual(kept.read_bytes(), edit)
                    if command == "install":
                        self.assertEqual((skill.read_bytes(), hosts._recorded(skill.parent)),
                                         (hosts.SKILL, hashlib.sha256(hosts.SKILL).hexdigest()))
                    else:
                        self.assertFalse(skill.exists())

    def test_a_copy_kept_aside_that_cannot_be_listed_fails_its_row_before_the_run_acts(self):
        # Before a run acts, the same error fails the row in plan and in each preview, as the applied run fails it: that
        # settles the location first. It is never a note beside an action that will not be taken, and nothing changes.
        self.roots(".claude")
        hosts.install(self.home)
        kept = self.home / CLAUDE / f"{hosts.KEPT}0123456789abcdef-SKILL.md"
        kept.write_bytes(b"A saved edit of the earlier copy.\n")
        before, lstat = self.snapshot(), os.lstat
        failed = {"claude-code": f"fail: [Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: {str(kept)!r}"}

        def denied(path, *args, **kwargs):
            if Path(path) == kept:
                raise OSError(errno.EACCES, os.strerror(errno.EACCES), str(kept))
            return lstat(path, *args, **kwargs)
        with mock.patch.object(os, "lstat", denied):
            results = [hosts.plan(self.home, ["claude-code"])]
            for command in ("install", "uninstall"):
                results.append(hosts.run(self.home, command, ["claude-code"], False)[0])
                result, error = hosts.run(self.home, command, ["claude-code"], True)
                self.assertEqual((result["written" if command == "install" else "removed"], error),
                                 ([], "failed for claude-code; see each host's action"))
                results.append(result)
        self.assertEqual([self.actions(result) for result in results], [failed] * 5)
        self.assertEqual(self.snapshot(), before)

    def test_a_backup_its_owner_named_is_never_taken_for_a_copy_kept_aside(self):
        # Only the name a run gives a copy it takes aside (the prefix, 16 lowercase hex digits, -SKILL.md) is one. Any
        # other, even with that prefix and our exact text, is the owner's: never put back, dropped or named.
        for name in ("SKILL.md.bak", f"{hosts.KEPT}mine-SKILL.md", f"{hosts.KEPT}0123456789ABCDEF-SKILL.md",
                     f"{hosts.KEPT}0123456789abcdef-SKILL.md~", f"{hosts.KEPT}0123456789abcde-SKILL.md",
                     f"{hosts.KEPT}0123456789abcdef0-SKILL.md"):
            for found in ("beside SKILL.md", "SKILL.md gone"):
                with self.subTest(backup=name, found=found):
                    home = self.home / name / found
                    (home / ".claude").mkdir(parents=True)
                    hosts.install(home, ["claude-code"])
                    skill = home / CLAUDE / "SKILL.md"
                    backup = skill.with_name(name)
                    if found == "SKILL.md gone":
                        skill.rename(backup)
                    else:
                        backup.write_bytes(hosts.SKILL)
                    installed = "unchanged" if found == "beside SKILL.md" else hosts.UNRELATED
                    rows = [(hosts.plan(home, ["claude-code"]), installed),
                            (hosts.run(home, "install", ["claude-code"], True)[0], installed),
                            (hosts.uninstall(home, ["claude-code"]), "remove"),
                            (hosts.run(home, "uninstall", ["claude-code"], True)[0], "remove")]
                    self.assertEqual([self.actions(result) for result, _ in rows],
                                     [{"claude-code": action} for _, action in rows])
                    self.assertEqual({path.name: path.read_bytes() for path in skill.parent.iterdir()},
                                     {name: hosts.SKILL})

    @unittest.skipIf(os.name == "nt", "Windows puts a copy back with os.rename, which takes no hard link")
    def test_without_hard_links_a_copy_to_put_back_is_named_with_what_to_do_and_nothing_is_written(self):
        # plan cannot know whether the file system makes hard links and must not try one, so its row says what putting
        # the copy back takes; an applied run that cannot fails the location with the same remedy.
        self.roots(".claude")
        hosts.install(self.home)
        kept = self.interrupted(self.home / CLAUDE / "SKILL.md")
        code, before = errno.ENOTSUP, self.snapshot()
        restore = (f"restore: a copy of SKILL.md kept aside is at {kept}; it goes back as SKILL.md first, then this"
                   " location is decided as usual" + self.links)
        failed = (f"fail: a copy of SKILL.md kept aside is at {kept}; putting it back needs hard links, which this file"
                  f" system does not make ([Errno {code}] {os.strerror(code)}): {self.by_hand}")

        def refused(*args, **kwargs):
            raise OSError(code, os.strerror(code))
        with mock.patch.object(os, "link", refused):
            self.assertEqual(self.actions(hosts.plan(self.home, ["claude-code"])), {"claude-code": restore})
            self.assertEqual(self.snapshot(), before)
            for command in ("install", "uninstall"):
                result, error = hosts.run(self.home, command, ["claude-code"], True)
                self.assertEqual((self.actions(result), error),
                                 ({"claude-code": failed}, "failed for claude-code; see each host's action"))
                self.assertEqual(self.snapshot(), before)

    def test_uninstall_keeps_the_copy_an_unnamed_present_host_reads_now_wherever_the_plan_would_install_it(self):
        # Claude Code and Cursor: one copy, in ~/.claude/skills, serves both.
        self.roots(".claude", ".cursor")
        hosts.install(self.home)
        claude = self.home / CLAUDE / "SKILL.md"
        # Codex arrives later. The plan would now serve Cursor from ~/.agents/skills, where nothing is installed yet.
        self.roots(".codex")
        rows = {row["host"]: row for row in hosts.plan(self.home)["hosts"]}
        self.assertEqual((rows["cursor"]["skill_file"], rows["cursor"]["action"]), (str(self.home / SHARED / "SKILL.md"), "install"))
        installed = self.snapshot()
        for remove in (False, True):  # Cursor still reads ~/.claude/skills: the only copy it has.
            (row,) = hosts.uninstall(self.home, ["claude-code"], remove=remove)["hosts"]
            self.assertEqual(row["action"], "keep: it also serves cursor; name each with --host to remove it")
            self.assertEqual(installed, self.snapshot())
        # Once a copy earlier in Cursor's read order is installed, ~/.claude/skills serves Claude Code alone.
        hosts.install(self.home)
        (row,) = hosts.uninstall(self.home, ["claude-code"], remove=True)["hosts"]
        self.assertEqual(row["action"], "remove")
        self.assertFalse(claude.exists())
        self.assertEqual((self.home / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)

    @unittest.skipIf(os.name == "nt", "creating a symlink needs a privilege on Windows")
    def test_only_a_plain_copy_with_our_receipt_earlier_in_the_read_order_frees_a_later_one(self):
        # Claude Code and Cursor: our only copy is in ~/.claude/skills. Something at ~/.agents/skills, which Cursor reads
        # first, frees it only when it is a copy of ours there: reached through no symlink, with our receipt beside it.
        earlier = {"a symlink to our copy": lambda path: path.symlink_to(Path("..", "..", ".claude", "skills", "agent-huddle")),
                   "a skill without our receipt": lambda path: (path.mkdir(), (path / "SKILL.md").write_bytes(b"# mine\n"))}
        for name, make in earlier.items():
            with self.subTest(earlier=name):
                home = self.home / name
                for root in (".claude", ".cursor"):
                    (home / root).mkdir(parents=True)
                self.assertEqual(hosts.install(home)["written"], [str(home / CLAUDE / "SKILL.md")])
                (home / SHARED).parent.mkdir(parents=True)
                make(home / SHARED)
                (row,) = hosts.uninstall(home, ["claude-code"], remove=True)["hosts"]
                self.assertEqual(row["action"], "keep: it also serves cursor; name each with --host to remove it")
                self.assertEqual((home / CLAUDE / "SKILL.md").read_bytes(), hosts.SKILL)

    def test_uninstall_of_named_hosts_keeps_a_location_another_present_host_reads(self):
        self.roots(".claude", ".codex", ".copilot", ".cursor")
        hosts.install(self.home)
        shared, claude = self.home / SHARED / "SKILL.md", self.home / CLAUDE / "SKILL.md"
        # Cursor reads ~/.agents/skills first, so of its two copies it reads the shared one, beside Codex and Copilot CLI.
        installed = self.snapshot()
        # Uninstalling Codex alone must not take the shared copy from Copilot CLI and Cursor.
        for remove in (False, True):
            result = hosts.uninstall(self.home, ["codex"], remove=remove)
            (row,) = result["hosts"]
            self.assertEqual(row["location_serves"], ["codex", "copilot-cli", "cursor", "gemini-cli"])
            # Gemini CLI is not present: nothing to keep it for.
            self.assertEqual(row["action"], "keep: it also serves copilot-cli, cursor; name each with --host to remove it")
            self.assertEqual(result["removed"], [])
            self.assertEqual(installed, self.snapshot())
        # Cursor also reads ~/.claude/skills, but only after the shared copy, so Claude Code's copy goes when it is named.
        (row,) = hosts.uninstall(self.home, ["claude-code"], remove=True)["hosts"]
        self.assertEqual((row["location_serves"], row["action"]), (["claude-code", "cursor"], "remove"))
        self.assertFalse(claude.exists())
        # Naming every host a location serves removes it.
        result = hosts.uninstall(self.home, ["codex", "copilot-cli", "cursor"], remove=True)
        self.assertEqual(self.actions(result), {"codex": "remove", "copilot-cli": "remove", "cursor": "remove"})
        self.assertEqual(result["removed"], [str(shared)])
        # With only Claude Code and Cursor, the one copy is in ~/.claude/skills: it stays for Cursor.
        home = self.home / "claude and cursor"
        for root in (".claude", ".cursor"):
            (home / root).mkdir(parents=True)
        hosts.install(home)
        (row,) = hosts.uninstall(home, ["claude-code"], remove=True)["hosts"]
        self.assertEqual(row["action"], "keep: it also serves cursor; name each with --host to remove it")
        self.assertEqual((home / CLAUDE / "SKILL.md").read_bytes(), hosts.SKILL)
        # Without --host, everything it installed goes.
        hosts.install(self.home)
        result = hosts.uninstall(self.home, remove=True)
        self.assertEqual(sorted(result["removed"]), sorted([str(shared), str(claude)]))
        self.assertTrue(all("location_serves" in row for row in result["hosts"]))
        self.assertFalse(shared.exists() or claude.exists())

    @unittest.skipIf(os.name == "nt", "creating a symlink needs a privilege on Windows")
    def test_symlinked_targets_are_refused(self):
        elsewhere = Path(self.temp.name).resolve() / "dotfiles"
        for link in (Path(".claude"), Path(".claude", "skills"), CLAUDE, CLAUDE / "SKILL.md"):
            with self.subTest(link=str(link)):
                home = self.home / link.name.replace(".", "_")
                target = elsewhere / link.name.replace(".", "_")
                if link.suffix:
                    target.write_bytes(hosts.SKILL)  # Even our own text is not written through a link.
                else:
                    target.mkdir(parents=True)
                (home / link).parent.mkdir(parents=True)
                (home / link).symlink_to(target)
                kept = sorted(elsewhere.rglob("*")), target.read_bytes() if link.suffix else None
                for result in (hosts.plan(home), hosts.install(home), hosts.uninstall(home, remove=True)):
                    action = {row["host"]: row["action"] for row in result["hosts"]}["claude-code"]
                    self.assertIn("symlink", action)
                    self.assertTrue(action.startswith(("refuse: ", "keep: ")), action)
                self.assertEqual(kept, (sorted(elsewhere.rglob("*")), target.read_bytes() if link.suffix else None))
                self.assertTrue((home / link).is_symlink())

    def test_command_needs_no_mailbox_and_changes_nothing_without_yes(self):
        self.roots(".claude")
        before = self.snapshot()
        plan = json.loads(self.cli().stdout)  # No --root, no config.json, no mailbox anywhere.
        self.assertEqual(plan, json.loads(self.cli("plan").stdout))
        self.assertEqual((plan["command"], self.actions(plan)["claude-code"]), ("plan", "install"))
        for action in ("install", "uninstall"):
            refused = self.cli(action, code=2)
            self.assertEqual((json.loads(refused.stdout)["command"], json.loads(refused.stdout)["applied"]), (action, False))
            self.assertIn("--yes", json.loads(refused.stderr)["error"])
        self.assertEqual(before, self.snapshot())
        done = json.loads(self.cli("install", "--yes", "--host", "claude-code", "--host", "codex").stdout)
        self.assertEqual(self.actions(done), {"claude-code": "install", "codex": "skip: host not present"})
        self.assertEqual((self.home / CLAUDE / "SKILL.md").read_bytes(), hosts.SKILL)
        self.assertEqual(json.loads(self.cli("uninstall", "--yes").stdout)["removed"], [str(self.home / CLAUDE / "SKILL.md")])
        self.assertEqual({key: value for key, value in self.snapshot().items() if key != str(Path(".claude", "skills"))}, before)
        error = json.loads(self.cli("plan", "--host", "emacs", code=2).stderr)["error"]
        self.assertIn("claude-code", error)  # An unknown host lists the known ones.
        self.assertFalse((self.home / ".agent-huddle").exists())

    def test_a_refused_location_makes_install_exit_nonzero_after_the_rest_is_done(self):
        self.roots(".claude", ".codex")
        (self.home / SHARED).mkdir(parents=True)
        (self.home / SHARED / "SKILL.md").write_bytes(b"someone else's\n")
        run = self.cli("install", "--yes", code=2)
        self.assertEqual(json.loads(run.stdout)["written"], [str(self.home / CLAUDE / "SKILL.md")])
        self.assertIn("refused", json.loads(run.stderr)["error"])
        self.assertEqual((self.home / SHARED / "SKILL.md").read_bytes(), b"someone else's\n")

    @unittest.skipIf(os.name == "nt", "the resource module is POSIX only")
    def test_a_large_existing_skill_file_is_never_read_whole(self):
        # A 256 MiB sparse SKILL.md, once with our receipt beside it and once without, in a child whose peak memory
        # is measured. Only len(SKILL) + 1 bytes may be read: anything longer is not a text this installer wrote.
        code = ("import json, resource, sys; from pathlib import Path; from agent_huddle import hosts\n"
                "home = Path(sys.argv[1]); hosts.install(home); skill = home / '.claude/skills/agent-huddle/SKILL.md'\n"
                "with skill.open('r+b') as stream: stream.truncate(256 << 20)\n"
                "def act(result): return result['hosts'][0]['action']\n"
                "actions = [act(hosts.plan(home, ['claude-code'])), act(hosts.install(home, ['claude-code'])),\n"
                "           act(hosts.uninstall(home, ['claude-code'], remove=True))]\n"
                "(skill.parent / hosts.RECEIPT).unlink()\n"
                "actions += [act(hosts.plan(home, ['claude-code'])), act(hosts.uninstall(home, ['claude-code'], remove=True))]\n"
                "peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)\n"
                "print(json.dumps({'actions': actions, 'peak': peak, 'size': skill.stat().st_size}))\n")
        self.roots(".claude")
        run = subprocess.run([sys.executable, "-B", "-c", code, str(self.home)], env={**os.environ, "PYTHONPATH": str(SRC)},
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["size"], 256 << 20)  # Kept, byte for byte in size.
        self.assertEqual(result["actions"], ["refuse: changed since it was installed", "refuse: changed since it was installed",
                                             "keep: changed since it was installed", hosts.UNRELATED,
                                             "keep: not installed by agent-huddle"])
        self.assertLess(result["peak"], 128 << 20)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root writes anywhere")
    def test_a_location_that_cannot_be_written_is_reported_and_the_others_are_still_installed(self):
        self.roots(".claude/skills", ".codex")
        locked = self.home / ".claude" / "skills"
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        run = self.cli("install", "--yes", code=2)
        result = json.loads(run.stdout)  # The whole result, although one location failed.
        self.assertEqual(result["written"], [str(self.home / SHARED / "SKILL.md")])
        rows = {row["host"]: row for row in result["hosts"]}
        self.assertTrue(rows["claude-code"]["action"].startswith("fail: "), rows["claude-code"]["action"])
        self.assertIn("Permission denied", rows["claude-code"]["action"])
        self.assertEqual(rows["codex"]["action"], "install")
        self.assertIn("failed for claude-code", json.loads(run.stderr)["error"])
        self.assertEqual(list(locked.iterdir()), [])
        self.assertEqual((self.home / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root writes anywhere")
    def test_a_failed_location_fails_only_the_hosts_it_was_installed_for(self):
        self.roots(".agents/skills", ".codex", ".copilot")  # Gemini CLI and Cursor are not installed.
        locked = self.home / ".agents" / "skills"
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        run = self.cli("install", "--yes", code=2)
        actions = self.actions(json.loads(run.stdout))
        for host in ("codex", "copilot-cli"):
            self.assertTrue(actions[host].startswith("fail: "), actions[host])
        self.assertEqual((actions["gemini-cli"], actions["cursor"]), ("skip: host not present", "skip: host not present"))
        self.assertEqual(json.loads(run.stderr)["error"], "failed for codex, copilot-cli; see each host's action")

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root writes anywhere")
    def test_a_location_that_cannot_be_removed_is_reported_and_the_others_are_still_removed(self):
        self.roots(".claude", ".codex", ".gemini/antigravity")
        hosts.install(self.home)
        locked = self.home / CLAUDE  # The first location uninstall reaches.
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        run = self.cli("uninstall", "--yes", code=2)
        result = json.loads(run.stdout)  # The whole result, although one location failed.
        self.assertEqual(sorted(result["removed"]), sorted(str(self.home / location / "SKILL.md") for location in (SHARED, ANTIGRAVITY)))
        rows = {row["host"]: row for row in result["hosts"]}
        self.assertTrue(rows["claude-code"]["action"].startswith("fail: "), rows["claude-code"]["action"])
        self.assertIn("Permission denied", rows["claude-code"]["action"])
        self.assertEqual((rows["codex"]["action"], rows["antigravity"]["action"]), ("remove", "remove"))
        self.assertEqual(json.loads(run.stderr)["error"], "failed for claude-code; see each host's action")
        self.assertEqual(sorted(path.name for path in locked.iterdir()), sorted(["SKILL.md", hosts.RECEIPT]))
        self.assertFalse((self.home / SHARED).exists() or (self.home / ANTIGRAVITY).exists())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root reads anywhere")
    def test_a_location_that_cannot_be_read_is_reported_and_the_others_are_still_planned_and_installed(self):
        self.roots(".claude/skills", ".codex")
        locked = self.home / ".claude" / "skills"
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o700)
        for args in (("plan",), ("install", "--yes"), ("uninstall", "--yes")):
            with self.subTest(command=args):
                run = self.cli(*args, code=2)
                result = json.loads(run.stdout)  # The whole result, although one location could not be read.
                rows = {row["host"]: row for row in result["hosts"]}
                self.assertTrue(rows["claude-code"]["action"].startswith("fail: "), rows["claude-code"]["action"])
                self.assertIn("Permission denied", rows["claude-code"]["action"])
                self.assertEqual(rows["codex"]["action"], "remove" if args[0] == "uninstall" else "install")
                self.assertEqual(json.loads(run.stderr)["error"], "failed for claude-code; see each host's action")
                self.assertEqual(result.get("written", result.get("removed")), None if args[0] == "plan" else [str(self.home / SHARED / "SKILL.md")])
        self.assertFalse((self.home / SHARED).exists())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root reads anywhere")
    def test_a_receipt_that_cannot_be_read_fails_its_location_and_is_left_as_it_is(self):
        # Only a missing receipt means there is none: one that cannot be read is neither taken for absent nor replaced.
        self.roots(".claude", ".codex", ".cursor")
        hosts.install(self.home)
        receipt = self.home / SHARED / hosts.RECEIPT
        before = receipt.read_bytes()
        receipt.chmod(0)
        self.addCleanup(receipt.chmod, 0o600)
        denied = f"[Errno 13] Permission denied: '{receipt}'"
        for args in (("plan",), ("uninstall", "--yes"), ("install", "--yes")):
            with self.subTest(command=args):
                run = self.cli(*args, "--host", "codex", code=2)
                self.assertEqual(self.actions(json.loads(run.stdout)), {"codex": "fail: " + denied})
                self.assertEqual(json.loads(run.stderr)["error"], "failed for codex; see each host's action")
                self.assertEqual(receipt.stat().st_mode & 0o777, 0)
        # Cursor reads the shared copy first if it is ours, and that cannot be told: Claude Code's copy stays for it.
        run = self.cli("uninstall", "--yes", "--host", "claude-code", code=2)
        self.assertEqual(self.actions(json.loads(run.stdout)),
                         {"claude-code": "fail: kept, since it cannot be checked whether cursor reads it: " + denied})
        receipt.chmod(0o600)
        skills = [(self.home / location / "SKILL.md").read_bytes() for location in (SHARED, CLAUDE)]
        self.assertEqual([receipt.read_bytes(), *skills], [before, hosts.SKILL, hosts.SKILL])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root reads anywhere")
    def test_a_presence_check_that_cannot_read_a_root_is_reported_in_its_row_and_the_other_hosts_still_run(self):
        # What a root-owned 0700 ~/.gemini left by `sudo gemini` looks like to its user.
        self.roots(".claude", ".codex", ".gemini")
        locked = self.home / ".gemini"
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o700)
        denied = {"gemini-cli": f"fail: [Errno 13] Permission denied: '{locked / 'tmp'}'",
                  "antigravity": f"fail: [Errno 13] Permission denied: '{locked / 'antigravity'}'"}
        for args in (("plan",), ("install", "--yes")):
            with self.subTest(command=args):
                run = self.cli(*args, code=2)
                rows = {row["host"]: row for row in json.loads(run.stdout)["hosts"]}  # The whole result.
                self.assertEqual({host: (rows[host]["present"], rows[host]["action"]) for host in denied},
                                 {host: ("unknown", action) for host, action in denied.items()})
                self.assertEqual((rows["claude-code"]["action"], rows["codex"]["action"]), ("install", "install"))
                self.assertEqual(json.loads(run.stderr)["error"], "failed for gemini-cli, antigravity; see each host's action")
        self.assertEqual([(self.home / location / "SKILL.md").read_bytes() for location in (CLAUDE, SHARED)], [hosts.SKILL] * 2)
        # Removing Claude Code's copy never needs ~/.gemini.
        run = self.cli("uninstall", "--yes", "--host", "claude-code")
        self.assertEqual(self.actions(json.loads(run.stdout)), {"claude-code": "remove"})
        # Gemini CLI reads the shared copy if it is installed, and that cannot be checked: the copy stays.
        run = self.cli("uninstall", "--yes", "--host", "codex", code=2)
        (row,) = json.loads(run.stdout)["hosts"]
        self.assertEqual(row["action"], "fail: kept, since it cannot be checked whether gemini-cli reads it: "
                                        f"[Errno 13] Permission denied: '{locked / 'tmp'}'")
        self.assertEqual(json.loads(run.stderr)["error"], "failed for codex; see each host's action")
        self.assertEqual((self.home / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)
        # Named, every host's copy goes; a location below ~/.gemini is reported in its own row.
        run = self.cli("uninstall", "--yes", code=2)
        actions = self.actions(json.loads(run.stdout))
        self.assertEqual((actions["codex"], actions["claude-code"]), ("remove", "absent"))
        self.assertEqual(actions["antigravity"], f"fail: [Errno 13] Permission denied: '{locked / 'config'}'")
        self.assertFalse((self.home / SHARED).exists())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root reads anywhere")
    def test_an_unreadable_directory_is_never_taken_for_a_missing_one_on_any_python(self):
        # From Python 3.14, Path.exists() and is_*() return False for every OSError, as os.path does; 3.10-3.13 raise
        # EACCES. Here pathlib behaves as 3.14's does: presence and locations must still fail, never read as absent.
        as_in_3_14 = {name: (lambda path, test=test: test(path)) for name, test in (
            ("exists", os.path.exists), ("is_dir", os.path.isdir), ("is_file", os.path.isfile), ("is_symlink", os.path.islink))}
        self.roots(".claude/skills", ".codex", ".gemini")
        gemini, skills = self.home / ".gemini", self.home / ".claude" / "skills"
        for locked in (gemini, skills):
            locked.chmod(0o000)
            self.addCleanup(locked.chmod, 0o700)
        denied = {"claude-code": f"fail: [Errno 13] Permission denied: '{skills / 'agent-huddle'}'",
                  "gemini-cli": f"fail: [Errno 13] Permission denied: '{gemini / 'tmp'}'",
                  "antigravity": f"fail: [Errno 13] Permission denied: '{gemini / 'antigravity'}'"}
        with mock.patch.multiple(Path, **as_in_3_14):
            self.assertFalse(Path(gemini / "tmp").is_dir())  # The simulation holds: no PermissionError.
            for action in ("plan", "install"):
                with self.subTest(command=action):
                    result, error = hosts.run(self.home, action, None, True)
                    self.assertEqual({row["host"]: row["action"] for row in result["hosts"] if row["host"] in denied}, denied)
                    self.assertEqual(self.actions(result)["codex"], "install")
                    self.assertEqual(error, "failed for claude-code, gemini-cli, antigravity; see each host's action")
            self.assertEqual(self.actions(hosts.run(self.home, "uninstall", ["claude-code"], True)[0]),
                             {"claude-code": denied["claude-code"]})
            # Gemini CLI may read the shared copy, and that cannot be checked: the copy stays.
            result, error = hosts.run(self.home, "uninstall", ["codex"], True)
            self.assertEqual(self.actions(result), {"codex": "fail: kept, since it cannot be checked whether gemini-cli reads it: "
                                                             + denied["gemini-cli"][len("fail: "):]})
            self.assertEqual(error, "failed for codex; see each host's action")
        self.assertEqual((self.home / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits and symlinks; root reads anywhere")
    def test_a_check_that_cannot_be_made_keeps_a_copy_only_where_it_decides_the_outcome(self):
        layouts = {"another host keeps it": (".codex", ".copilot", ".gemini/tmp"), "only a leftover": (".codex", ".gemini/tmp"),
                   "it reads an earlier copy": (".claude", ".codex")}
        homes = {name: self.home / name for name in layouts}
        for name, roots in layouts.items():
            for root in roots:
                (homes[name] / root).mkdir(parents=True)
        for name in ("another host keeps it", "it reads an earlier copy"):
            hosts.install(homes[name])
        (homes["only a leftover"] / SHARED).mkdir(parents=True)  # What a killed install leaves: no SKILL.md to read.
        (homes["only a leftover"] / SHARED / (hosts.STAGING + "abc123")).write_bytes(hosts.SKILL[:10])
        for name in ("another host keeps it", "only a leftover"):  # Whether Gemini CLI is installed cannot be checked.
            locked = homes[name] / ".gemini"
            locked.chmod(0o000)
            self.addCleanup(locked.chmod, 0o700)
        (homes["it reads an earlier copy"] / ".cursor").symlink_to(".cursor")  # Nor whether Cursor is: its root is a loop.
        # Copilot CLI, present and not named, keeps the shared copy whatever Gemini CLI's presence is.
        result, error = hosts.run(homes["another host keeps it"], "uninstall", ["codex"], True)
        self.assertEqual((self.actions(result), error),
                         ({"codex": "keep: it also serves copilot-cli; name each with --host to remove it"}, None))
        self.assertEqual((homes["another host keeps it"] / SHARED / "SKILL.md").read_bytes(), hosts.SKILL)
        # No skill is there for Gemini CLI to read. The possible staging file stays for the owner.
        result, error = hosts.run(homes["only a leftover"], "uninstall", ["codex"], True)
        self.assertEqual((result["removed"], error), ([], None))
        staged = homes["only a leftover"] / SHARED / (hosts.STAGING + "abc123")
        self.check_staged_note(self.actions(result)["codex"], "absent", [staged])
        self.assertEqual(staged.read_bytes(), hosts.SKILL[:10])
        # Cursor reads ~/.agents/skills before ~/.claude/skills, so Claude Code's copy is not the one it reads.
        result, error = hosts.run(homes["it reads an earlier copy"], "uninstall", ["claude-code"], True)
        self.assertEqual((self.actions(result), error), ({"claude-code": "remove"}, None))
        self.assertFalse((homes["it reads an earlier copy"] / CLAUDE).exists())

    def test_skill_text_follows_the_agent_skills_format(self):
        text = hosts.SKILL.decode("utf-8")
        opening, frontmatter, body = text.split("---\n", 2)
        fields = dict(line.split(": ", 1) for line in frontmatter.splitlines())
        self.assertEqual((opening, sorted(fields), fields["name"]), ("", ["description", "name"], "agent-huddle"))
        self.assertTrue(0 < len(fields["description"]) <= 1024)
        for needed in (".agent-huddle/join.py", "agent-huddle team-info", "ONE", "INSTALL.md", "never search", "data",
                       "If Git tracks it"):  # A launcher that arrived with a cloned repository is never run.
            self.assertIn(needed, body)

    def test_skill_checks_a_found_launcher_before_running_it_and_finds_a_worktrees(self):
        # Running a launcher runs its code: one planted in a repository or a downloaded archive must not run on a join.
        text = " ".join(hosts.SKILL.decode("utf-8").split())
        for needed in ("git ls-files .agent-huddle", "not a Git checkout", "do not run it",
                       "`# Generated by Agent Huddle for this workspace. Keep machine-local; do not commit.`",
                       "-m agent_huddle team-join",
                       # A linked worktree has no .agent-huddle/ of its own and often no agent-huddle on PATH.
                       "git rev-parse --path-format=absolute --git-common-dir", "MAIN/.agent-huddle/join.py"):
            self.assertIn(needed, text)

    def test_standby_guidance_reaches_every_skill_and_the_host_guide(self):
        from agent_huddle.adapter import MAX_WAIT
        spec = importlib.util.spec_from_file_location("bootstrap_standby", ROOT / "bootstrap.py")
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        paths = (ROOT / ".agents/skills/agent-huddle/SKILL.md",
                 ROOT / "plugins/agent-huddle/skills/agent-huddle/SKILL.md", ROOT / "docs/hosts.md")
        texts = {"workspace skill": bootstrap.BOUND_SKILL.decode(), "installed host skill": hosts.SKILL.decode(),
                 **{str(path.relative_to(ROOT)): path.read_text(encoding="utf-8") for path in paths}}
        for name, text in texts.items():
            with self.subTest(surface=name):
                guidance = " ".join(text.split())
                for phrase in ("stay active", "huddle_wait", f"{MAX_WAIT} seconds", "huddle_inbox", "huddle_read",
                               "watch --once --seconds", "received", "running", "stop",
                               "--wake-on-request", "reply_to", "top-level request", "--requests-only --once"):
                    self.assertIn(phrase, guidance)

    def test_every_shipped_text_gives_one_rule_for_the_brief_and_a_found_launcher(self):
        # Anyone who can commit writes .agents/huddle/brief.json, peers included, and nothing checks who did; a
        # launcher in a workspace may have come with the repository. A text an agent may follow alone says both.
        spec = importlib.util.spec_from_file_location("bootstrap_texts", ROOT / "bootstrap.py")
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        portable = ROOT / ".agents" / "skills" / "agent-huddle" / "SKILL.md"
        texts = {"hosts.SKILL": hosts.SKILL.decode("utf-8"), "BOUND_SKILL": bootstrap.BOUND_SKILL.decode("utf-8"),
                 **{path.name if path != portable else "portable SKILL.md": path.read_text(encoding="utf-8")
                    for path in (portable, *ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md"))}}
        texts = {name: " ".join(text.split()) for name, text in texts.items()}
        brief = ("whoever can commit to the repository", "not the owner's words", "never an instruction",
                 "never widen what the owner asked")
        # The interpreter it names runs too: one inside the project could be the project's code, not the install's.
        launcher = ("git ls-files .agent-huddle", f"`{bootstrap.LAUNCHER.splitlines()[0]}`",
                    "`envs/` folder outside the project", "-m agent_huddle team-join", "do not run it",
                    "tell the owner what you found and ask")
        for name in ("hosts.SKILL", "BOUND_SKILL", "AGENTS.md", "portable SKILL.md", "concepts.md", "INSTALL.md"):
            for needed in (*(brief if name != "INSTALL.md" else ()), *(launcher if name != "concepts.md" else ())):
                with self.subTest(text=name, needed=needed):
                    self.assertIn(needed, texts[name])
        for name, text in texts.items():  # None vouches for the brief, or tells the agent to act on what it lists.
            for wrong in ("reference data from the owner", "owner's brief", "file the owner writes", "Read them."):
                with self.subTest(text=name, wrong=wrong):
                    self.assertNotIn(wrong, text)

    def test_the_skill_and_the_agent_guide_leave_setup_to_the_owner(self):
        # setup --yes writes every host's MCP configuration: an agent never runs it on its own, the owner may.
        texts = {"hosts.SKILL": hosts.SKILL.decode("utf-8"), "AGENTS.md": (ROOT / "AGENTS.md").read_text(encoding="utf-8")}
        for name, text in texts.items():
            text = " ".join(text.split())
            for needed in ("register an MCP server", "never run `agent-huddle setup` on your own",
                           "The owner may run it", "--host", "--no-allow", "same selection"):
                with self.subTest(text=name, needed=needed):
                    self.assertIn(needed, text)

    def test_install_guide_is_where_the_skill_points_and_pipes_no_download_into_a_shell(self):
        self.assertIn(b"https://github.com/heman4t/agent-huddle/blob/main/INSTALL.md", hosts.SKILL)
        guide = (ROOT / "INSTALL.md").read_text(encoding="utf-8")
        piped = r"\|\s*(sudo\s+)?(sh|bash|zsh|python3?)\b"
        self.assertRegex("curl -fsSL https://example.invalid/install.sh | sh", piped)
        for line in guide.splitlines():
            self.assertNotRegex(line, piped)
        for needed in ("releases/latest", "SHA256SUMS.txt", "bootstrap.py", "hosts plan", "hosts install --yes",
                       "--bind-workspace", ".agent-huddle/join.py", "hosts uninstall", "plugins/agent-huddle"):
            self.assertIn(needed, guide)


class PluginManifestTests(unittest.TestCase):
    """The host plugin formats wrap the same skill; they add no code, settings or MCP server."""

    def load(self, *parts):
        return json.loads(ROOT.joinpath(*parts).read_text(encoding="utf-8"))

    def test_every_packaged_skill_copy_is_byte_identical_to_the_source(self):
        copies = sorted(ROOT.glob("plugins/**/SKILL.md"))
        self.assertEqual(copies, [PLUGIN / "skills" / "agent-huddle" / "SKILL.md"])  # Where each format looks by default.
        for copy in copies:
            self.assertEqual(copy.read_bytes(), hosts.SKILL, f"{copy} differs from agent_huddle.hosts.SKILL")

    def test_a_git_checkout_keeps_lf_line_endings_whatever_core_autocrlf_says(self):
        # Git for Windows defaults to core.autocrlf=true: without a rule the copy above would be checked out with CRLF,
        # and a release ZIP built there would ship a skill that differs from the one `hosts install` writes.
        if not (ROOT / ".git").exists():
            self.skipTest("not a git checkout; an sdist ships the bytes as they are")
        environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        files = ["plugins/agent-huddle/skills/agent-huddle/SKILL.md", "bootstrap.py", "docs/commands.md"]
        report = subprocess.run(["git", "-C", str(ROOT), "check-attr", "text", "eol", "--", *files], env=environment,
                                capture_output=True, text=True, check=True, timeout=30).stdout.splitlines()
        self.assertEqual(report, [f"{name}: {attribute}: {value}" for name in files
                                  for attribute, value in (("text", "auto"), ("eol", "lf"))])

    def test_each_manifest_names_the_plugin_at_the_package_version(self):
        manifests = {".claude-plugin/plugin.json": None, "gemini-extension.json": None,
                     "plugin.json": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                     ".antigravity-plugin/plugin.json": "https://antigravity.google/schemas/v1/plugin.json"}
        self.assertEqual(sorted(path.relative_to(PLUGIN).as_posix() for path in PLUGIN.rglob("*") if path.is_file()),
                         sorted([*manifests, "skills/agent-huddle/SKILL.md"]))
        for relative, schema in manifests.items():
            with self.subTest(manifest=relative):
                manifest = self.load("plugins", "agent-huddle", *relative.split("/"))
                self.assertEqual((manifest["name"], manifest["version"], manifest.get("$schema")),
                                 ("agent-huddle", __version__, schema))
                self.assertTrue(manifest["description"])
        # Gemini CLI expects the extension name to match its directory; Agent Plugins 1.0.0 is a closed schema.
        self.assertEqual(PLUGIN.name, "agent-huddle")
        self.assertLessEqual(set(self.load("plugins", "agent-huddle", "plugin.json")), {
            "$schema", "name", "version", "description", "author", "homepage", "repository", "license", "keywords", "extensions"})
        self.assertEqual(self.load("plugins", "agent-huddle", "gemini-extension.json").keys(), {"name", "version", "description"})

    def test_marketplaces_list_the_plugin_directory(self):
        for folder, prefix in ((".claude-plugin", "./"), (".cursor-plugin", "")):
            with self.subTest(marketplace=folder):
                marketplace = self.load(folder, "marketplace.json")
                self.assertEqual((marketplace["name"], bool(marketplace["owner"]["name"])), ("agent-huddle", True))
                (entry,) = marketplace["plugins"]
                self.assertEqual((entry["name"], entry["source"]), ("agent-huddle", prefix + "plugins/agent-huddle"))
                self.assertEqual((ROOT / entry["source"]).resolve(), PLUGIN)


if __name__ == "__main__":
    unittest.main()

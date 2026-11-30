"""Offline handoff contract. Build the 0.4.0 wheel before running these tests."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
from contextlib import closing, redirect_stderr
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import venv

SOURCE = Path(__file__).resolve().parents[1]
WHEEL = "agent_huddle-0.4.0-py3-none-any.whl"
# .agents/skills/agent-huddle/SKILL.md exactly as releases 0.3.0 and 0.4.0 wrote it into a bound workspace.
SKILL_0_4_0 = "0f7e32901acaeec01c4ad11322a719d42573364d84b15aaa5129c7a87bf7ce58"


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent huddle install ")
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.bundle = self.work / "bundle"
        (self.bundle / "dist").mkdir(parents=True)
        self.wheel = self.bundle / "dist" / WHEEL
        shutil.copyfile(SOURCE / "dist" / WHEEL, self.wheel)
        shutil.copyfile(SOURCE / "bootstrap.py", self.bundle / "bootstrap.py")
        (self.bundle / "SHA256SUMS.txt").write_text(
            f"{hashlib.sha256(self.wheel.read_bytes()).hexdigest()}  dist/{WHEEL}\n", encoding="utf-8"
        )
        self.target = self.work / "runtime"
        self.mail = self.work / "shared"

    def call(self, *extra, ok=True):
        args = [sys.executable, "-I", str(self.bundle / "bootstrap.py"),
                "--install-dir", str(self.target), "--root", str(self.mail),
                "--project", "demo", "--agent", "writer", "--agents", "writer", "reader", *extra]
        p = subprocess.run(args, cwd=self.work, capture_output=True, text=True, timeout=100)
        self.assertEqual(p.returncode, 0 if ok else 2, p.stdout + p.stderr)
        return json.loads(p.stdout if ok else p.stderr)

    def git(self, *args):
        """Git with none of the caller's GIT_* variables, no system or user configuration and a fixed identity."""
        home = self.work / "git home"
        home.mkdir(exist_ok=True)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_") and key != "XDG_CONFIG_HOME"}
        env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "-c", "user.name=agent-huddle tests", "-c", "user.email=tests@agent-huddle.invalid", *args],
                       env=env, check=True)

    def test_git_follows_none_of_the_callers_git_environment(self):
        # A Git hook runs with GIT_DIR and GIT_INDEX_FILE set; a test's own repository must not follow them anywhere.
        caller, repo = self.work / "caller's repository", self.work / "own repository"
        repo.mkdir()
        with patch.dict(os.environ, {"GIT_DIR": str(caller / "git"), "GIT_INDEX_FILE": str(caller / "index")}):
            self.git("init", "-q", str(repo))
        self.assertTrue((repo / ".git" / "HEAD").is_file())
        self.assertFalse(caller.exists())

    def test_two_seats_share_root_and_reuse_wheel_without_claiming(self):
        writer = self.call("--channel", "review", "--session", "s1")
        self.assertTrue(writer["self_test_passed"])
        self.assertFalse(writer["environment_reused"])
        self.assertFalse(writer["peer_connection_verified"])
        self.assertFalse(writer["identity_claimed"])
        self.assertEqual(writer["identity"], "writer-review")
        prior = json.loads(Path(writer["context_file"]).read_text(encoding="utf-8"))
        self.assertEqual(prior["commands"], writer["commands"])
        db = self.mail / "mailbox.sqlite3"
        config = (self.mail / "config.json").read_bytes()
        original = db.read_bytes()
        reader = self.call("--agent", "reader", "--channel", "review", "--session", "s2")
        self.assertTrue(reader["environment_reused"])
        self.assertEqual(writer["python"], reader["python"])
        self.assertEqual(db.read_bytes(), original)
        self.assertEqual((self.mail / "config.json").read_bytes(), config)
        with closing(sqlite3.connect(db)) as con, con:
            self.assertEqual(con.execute("SELECT count(*) FROM seats").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

        def invoke(command):
            return json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout)

        invoke(writer["commands"]["join"])
        invoke(reader["commands"]["join"])
        sent = invoke(writer["command_prefix"] + ["send", "--project", "demo", "--sender", "writer-review",
                      "--session", "s1", "--recipient", "reader-review", "--id", "probe", "--body", "hello"])
        self.assertEqual(sent["state"], "queued")
        self.assertEqual(invoke(reader["commands"]["inbox"])[0]["body"], "hello")
        args = [arg.replace("{message_id}", "probe").replace("{state}", "received")
                for arg in reader["templates"]["ack"]]
        self.assertEqual(invoke(args)["state"], "received")
        before = db.read_bytes()
        self.call("--agents", "writer", "missing", ok=False)
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual((self.mail / "config.json").read_bytes(), config)

    def test_damaged_wheel_and_bad_identity_fail_before_any_install(self):
        for args in (("--channel", "x"), ("--session", "x"), ("--agent", "unknown"),
                     ("--agents", "writer", "writer"), ("--channel", "UPPER", "--session", "x"),
                     ("--agent", "operator", "--channel", "x", "--session", "s",
                      "--agents", "operator", "writer", "writer-x")):
            with self.subTest(args=args):
                self.call(*args, ok=False)
                self.assertFalse(self.target.exists())
        self.wheel.write_bytes(self.wheel.read_bytes() + b"damaged")
        self.assertIn("checksum", self.call(ok=False)["error"])
        self.assertFalse(self.target.exists())

    def test_unowned_directory_is_never_overwritten(self):
        self.target.mkdir()
        (self.target / "unrelated").write_text("keep")
        self.assertIn("unowned", self.call(ok=False)["error"])
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), ["unrelated"])

    def test_previous_environment_survives_and_modified_new_install_is_refused(self):
        self.target.mkdir()
        (self.target / ".bootstrap-owner.json").write_text('{"package":"agent-huddle","schema":1}')
        old = self.target / "venv" / "keep"
        old.parent.mkdir()
        old.write_text("legacy installation")
        ctx = self.call()
        self.assertEqual(old.read_text(), "legacy installation")
        self.assertFalse(Path(ctx["python"]).is_relative_to(old.parent))
        cli_file = next((self.target / "envs").rglob("agent_huddle/cli.py"))
        cli_file.write_text("# package was edited\n", encoding="utf-8")
        self.assertIn("installed", self.call(ok=False)["error"])
        self.assertEqual(old.read_text(), "legacy installation")

    def test_existing_old_mailbox_cannot_be_migrated_by_setup(self):
        self.mail.mkdir()
        (self.mail / "config.json").write_text('{"version":1,"projects":{"demo":["writer","reader"]}}')
        db = self.mail / "mailbox.sqlite3"
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE legacy(x)")
        before = db.read_bytes()
        self.call(ok=False)
        self.assertEqual(db.read_bytes(), before)

    def test_workspace_binding_installs_idempotent_launcher_skill_and_opt_in_guidance(self):
        repo = self.work / "bound project"
        child = repo / "component"
        child.mkdir(parents=True)
        self.git("init", "-q", str(repo))
        agents = repo / "AGENTS.md"
        agents.write_bytes(b"# Existing instructions\r\nDo not replace these bytes.\r\n")
        args = ("--bind-workspace", str(child), "--default-channel", "review", "--alias", "codex=writer",
                "--add-agent-guidance")
        ctx = self.call(*args)
        binding = ctx["workspace_binding"]
        launch = repo / ".agent-huddle" / "join.py"
        skill = repo / ".agents" / "skills" / "agent-huddle" / "SKILL.md"
        self.assertEqual(Path(binding["launcher"]), launch.resolve())
        self.assertTrue(skill.is_file())
        self.assertIn("join.py", skill.read_text())
        # Claude Code does not read .agents/skills, so the same skill is also where it looks.
        claude_skill = repo / ".claude" / "skills" / "agent-huddle" / "SKILL.md"
        self.assertEqual(claude_skill.read_bytes(), skill.read_bytes())
        self.assertEqual((Path(binding["skill"]), Path(binding["claude_skill"])), (skill.resolve(), claude_skill.resolve()))
        self.assertTrue(agents.read_bytes().startswith(b"# Existing instructions\r\nDo not replace these bytes.\r\n"))
        files = [launch, skill, claude_skill, agents, repo / "CLAUDE.md", repo / "GEMINI.md", Path(binding["team_file"])]
        before = [path.read_bytes() for path in files]
        self.call(*args)
        self.assertEqual(before, [path.read_bytes() for path in files])
        script = [sys.executable, "-I", str(launch), "--agent", "codex", "--session", "chat-1"]
        receipt = subprocess.run(script, cwd=child, capture_output=True, text=True, timeout=15)
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertIn("writer-review", receipt.stdout)
        again = subprocess.run(script, cwd=child, capture_output=True, text=True, timeout=15)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotEqual(subprocess.run(script + ["--workspace", str(self.work)], cwd=child,
                            capture_output=True, timeout=15).returncode, 0)
        with closing(sqlite3.connect(self.mail / "mailbox.sqlite3")) as con, con:
            self.assertEqual(con.execute("SELECT identity,session FROM seats").fetchall(), [("writer-review", "chat-1")])

    def test_created_claude_md_imports_agents_md_and_an_existing_one_is_only_appended_to(self):
        # Claude Code reads AGENTS.md only while the project has no CLAUDE.md. A CLAUDE.md created here must
        # therefore import it, or the project's own instructions stop loading the moment guidance is added.
        bootstrap = self.module()
        rules = b"# Project rules\nRun the linter before every commit.\n"
        for name, existing in (("agents only", {"AGENTS.md": rules}), ("no instruction files", {}),
                               ("own claude file", {"AGENTS.md": rules, "CLAUDE.md": b"# Claude notes\nUse plan mode.\n"}),
                               ("already imports", {"AGENTS.md": rules, "CLAUDE.md": b"@AGENTS.md  \r\n\r\n## Claude Code\r\nUse plan mode.\r\n"})):
            with self.subTest(workspace=name):
                repo = self.work / name
                repo.mkdir()
                self.git("init", "-q", str(repo))
                for file, data in existing.items():
                    (repo / file).write_bytes(data)
                args = ("--bind-workspace", str(repo), "--add-agent-guidance")
                self.call(*args)
                agents, claude = (repo / "AGENTS.md").read_bytes(), (repo / "CLAUDE.md").read_bytes()
                self.assertTrue(agents.startswith(existing.get("AGENTS.md", b"")))
                self.assertEqual(agents.count(bootstrap.GUIDANCE), 1)  # The pointer reaches Claude through the import.
                if "CLAUDE.md" not in existing:
                    self.assertEqual(claude, b"@AGENTS.md\n")
                elif name == "already imports":
                    self.assertEqual(claude, existing["CLAUDE.md"])
                else:  # An existing file is never rewritten: the marked block is appended, as before.
                    self.assertEqual(claude, existing["CLAUDE.md"] + b"\n\n" + bootstrap.GUIDANCE)
                self.assertIn(bootstrap.GUIDANCE, (repo / "GEMINI.md").read_bytes())
                # Lines the owner adds below the import stay, and a rerun changes nothing.
                if claude.startswith(b"@AGENTS.md"):
                    (repo / "CLAUDE.md").write_bytes(claude + b"\n## Claude Code\nKeep answers short.\n")
                before = [(repo / file).read_bytes() for file in ("AGENTS.md", "CLAUDE.md", "GEMINI.md")]
                self.call(*args)
                self.assertEqual(before, [(repo / file).read_bytes() for file in ("AGENTS.md", "CLAUDE.md", "GEMINI.md")])

    def test_invalid_binding_or_config_fails_cleanly_before_mailbox_init(self):
        for args, reason in ((("--bind-workspace", str(self.work / "absent")), "existing directory"),
                             (("--bind-workspace", str(self.work), "--default-channel", "UPPER"), "channel")):
            with self.subTest(args=args):
                error = self.call(*args, ok=False)["error"]
                self.assertIn(reason, error)
                self.assertNotIn("Traceback", error)
                self.assertNotIn("\n", error)
                self.assertFalse(self.mail.exists())
        self.mail.mkdir()
        (self.mail / "config.json").write_text('{"version":1,"projects":{"demo":["writer"]}}')
        error = self.call(ok=False)["error"]
        self.assertIn("at least two agents", error)
        self.assertNotIn("Traceback", error)
        self.assertNotIn("\n", error)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root reads any directory")
    def test_unreadable_workspace_fails_cleanly_before_mailbox_init(self):
        locked = self.work / "locked"
        locked.mkdir(mode=0o000)
        self.addCleanup(locked.chmod, 0o700)
        error = self.call("--bind-workspace", str(locked), ok=False)["error"]
        self.assertIn("Permission denied", error)
        self.assertNotIn("Traceback", error)
        self.assertNotIn("\n", error)
        self.assertFalse(self.mail.exists())

    def module(self):
        spec = importlib.util.spec_from_file_location("bootstrap_under_test", self.bundle / "bootstrap.py")
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        return bootstrap

    def test_failed_or_interrupted_install_leaves_nothing_that_blocks_a_rerun(self):
        bootstrap = self.module()
        argv = ["bootstrap.py", "--install-dir", str(self.target), "--root", str(self.mail),
                "--project", "demo", "--agent", "writer", "--agents", "writer", "reader"]

        def no_ensurepip(builder, context):  # Debian/Ubuntu Python without python3-venv
            raise subprocess.CalledProcessError(1, ["python", "-Im", "ensurepip"])

        def interrupted(prefix):  # Ctrl-C or a host timeout during the self-test
            raise KeyboardInterrupt

        with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()):
            with patch.object(venv.EnvBuilder, "_setup_pip", no_ensurepip):
                self.assertEqual(bootstrap.main(), 2)
            self.assertEqual(list((self.target / "envs").iterdir()), [])
            with patch.object(bootstrap, "smoke", interrupted), self.assertRaises(KeyboardInterrupt):
                bootstrap.main()
            self.assertEqual(list((self.target / "envs").iterdir()), [])
        self.assertFalse((self.target / ".bootstrap.lock").exists())
        self.assertFalse(self.mail.exists())
        ctx = self.call()
        self.assertFalse(ctx["environment_reused"])
        self.assertEqual([p.name for p in (self.target / "envs").iterdir()], [Path(ctx["python"]).parents[1].name])
        # The environment was built under another name; its console script must still start.
        script = Path(ctx["python"]).with_name("agent-huddle.exe" if os.name == "nt" else "agent-huddle")
        self.assertEqual(json.loads(subprocess.run([str(script), "capabilities"], check=True, capture_output=True,
                                                   text=True, timeout=30).stdout)["package_version"], "0.4.0")
        self.assertTrue(self.call()["environment_reused"])

    @unittest.skipIf(os.name == "nt", "a recorded holder is always treated as running on Windows")
    def test_lock_of_a_dead_bootstrap_is_stale_but_a_live_one_is_refused(self):
        self.target.mkdir()
        (self.target / ".bootstrap-owner.json").write_text('{"package":"agent-huddle","schema":1}')
        lock = self.target / ".bootstrap.lock"
        lock.write_text(str(os.getpid()))
        self.assertIn("setup lock exists", self.call(ok=False)["error"])
        self.assertEqual(lock.read_text(), str(os.getpid()))
        finished = subprocess.Popen([sys.executable, "-I", "-c", ""])
        finished.wait()  # e.g. a bootstrap killed by SIGTERM before it could remove its lock
        lock.write_text(str(finished.pid))
        self.assertTrue(self.call()["self_test_passed"])
        self.assertFalse(lock.exists())

    def test_guidance_follows_crlf_and_survives_line_ending_normalisation(self):
        bootstrap = self.module()
        agents = self.work / "AGENTS.md"
        agents.write_bytes(b"# Rules\r\nKeep.\r\n")
        bootstrap.publish_workspace_file(self.work, "AGENTS.md", bootstrap.GUIDANCE, guidance=True)
        written = agents.read_bytes()
        self.assertTrue(written.startswith(b"# Rules\r\nKeep.\r\n"))
        self.assertEqual(written.count(b"\n"), written.count(b"\r\n"))
        bootstrap.publish_workspace_file(self.work, "AGENTS.md", bootstrap.GUIDANCE, guidance=True)
        self.assertEqual(agents.read_bytes(), written)
        # An LF block later normalised to CRLF (Git autocrlf or an editor) is still the same block.
        agents.write_bytes(b"# Rules\n\n" + bootstrap.GUIDANCE)
        agents.write_bytes(agents.read_bytes().replace(b"\n", b"\r\n"))
        normalised = agents.read_bytes()
        bootstrap.publish_workspace_file(self.work, "AGENTS.md", bootstrap.GUIDANCE, guidance=True)
        self.assertEqual(agents.read_bytes(), normalised)

    def test_rebinding_replaces_only_a_launcher_an_earlier_install_generated(self):
        # Upgrading, or a new --install-dir, changes the interpreter path the launcher embeds.
        repo = self.work / "upgraded"
        repo.mkdir()
        self.git("init", "-q", str(repo))
        bootstrap = self.module()
        launch = repo / ".agent-huddle" / "join.py"
        self.call("--bind-workspace", str(repo))
        current = launch.read_bytes()
        old = str(self.work / "old runtime" / "envs" / ("0.3.0-" + "0" * 64) /
                  ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        launch.write_bytes(bootstrap.launcher_bytes(old))
        self.call("--bind-workspace", str(repo))
        self.assertEqual(launch.read_bytes(), current)
        if os.name != "nt":
            self.assertEqual(launch.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(path.name for path in launch.parent.iterdir()), ["join.py", "team.json"])
        # Anything other than an exact generated launcher is the user's and still stops the run,
        # including the generated text pointed at an interpreter outside the installer's layout.
        generated, literal = bootstrap.launcher_bytes(old), repr(old).encode()
        for edited in (generated + b"# local edit\n",
                       generated.replace(literal, b'"' + old.encode() + b'"'),
                       generated.replace(literal, b"__import__('os').getcwd()"),
                       bootstrap.launcher_bytes(str(self.work / "my-wrapper" / "bin" / "python"))):
            with self.subTest(edited=edited[-80:]):
                launch.write_bytes(edited)
                self.assertIn("collision", self.call("--bind-workspace", str(repo), ok=False)["error"])
                self.assertEqual(launch.read_bytes(), edited)

    def test_workspace_setup_refuses_existing_foreign_launcher_before_binding(self):
        repo = self.work / "foreign"
        folder = repo / ".agent-huddle"
        folder.mkdir(parents=True)
        launch = folder / "join.py"
        launch.write_text("# user-owned launcher")
        self.assertIn("collision", self.call("--bind-workspace", str(repo), ok=False)["error"])
        self.assertEqual(launch.read_text(), "# user-owned launcher")
        self.assertFalse((folder / "team.json").exists())
        self.assertFalse((repo / ".agents").exists())

    def test_a_foreign_claude_code_skill_is_left_alone_and_never_fails_the_bind(self):
        # The Claude Code copy is optional: a project's own skill of that name is kept, and 0.4.0 bound such a repo.
        bootstrap = self.module()
        args = ("--default-channel", "review", "--add-agent-guidance")
        for name in ("fresh", "bound by 0.4.0"):
            with self.subTest(workspace=name):
                repo = self.work / name
                repo.mkdir()
                self.git("init", "-q", str(repo))
                launch = repo / ".agent-huddle" / "join.py"
                if name == "bound by 0.4.0":  # Reduced to what 0.4.0 wrote, as in the upgrade test below.
                    self.call("--bind-workspace", str(repo), *args)
                    shutil.rmtree(repo / ".claude")
                    launch.write_bytes(bootstrap.launcher_bytes(str(self.work / "runtime 0.4.0" / "envs" / ("0.4.0-" + "4" * 64) /
                                                                    ("Scripts/python.exe" if os.name == "nt" else "bin/python"))))
                    (repo / "CLAUDE.md").write_bytes(bootstrap.GUIDANCE)
                mine = repo / ".claude" / "skills" / "agent-huddle" / "SKILL.md"
                mine.parent.mkdir(parents=True)
                mine.write_bytes(b"# my own skill of the same name\n")
                binding = self.call("--bind-workspace", str(repo), *args)["workspace_binding"]  # Exit 0.
                self.assertEqual(sorted(path.name for path in mine.parent.iterdir()), ["SKILL.md"])
                self.assertEqual(mine.read_bytes(), b"# my own skill of the same name\n")
                self.assertIsNone(binding["claude_skill"])
                self.assertTrue(binding["claude_skill_note"].startswith(f"not written: {mine.resolve()} "), binding)
                self.assertIn("left untouched", binding["claude_skill_note"])
                # The rest of the binding is written.
                self.assertEqual((repo / ".agents" / "skills" / "agent-huddle" / "SKILL.md").read_bytes(), bootstrap.BOUND_SKILL)
                self.assertTrue(bootstrap.generated_launcher(launch.read_bytes()))
                self.assertNotIn(b"runtime 0.4.0", launch.read_bytes())
                self.assertTrue((repo / ".agent-huddle" / "team.json").is_file())

    def test_a_file_on_the_way_to_the_claude_code_skill_skips_it_before_anything_is_written(self):
        # Below a regular file nothing "exists", so only a check of every step finds it before team-bind runs.
        bootstrap = self.module()
        for step in (".claude", ".claude/skills", ".claude/skills/agent-huddle"):
            with self.subTest(file=step):
                repo = self.work / step.replace("/", " ")
                (repo / step).parent.mkdir(parents=True)
                (repo / step).write_bytes(b"a file, not a directory\n")
                binding = self.call("--bind-workspace", str(repo))["workspace_binding"]  # Exit 0.
                self.assertEqual((repo / step).read_bytes(), b"a file, not a directory\n")
                self.assertIsNone(binding["claude_skill"])
                self.assertEqual(binding["claude_skill_note"],
                                 f"not written: {repo.resolve() / step} is not a directory; it was left untouched")
                self.assertEqual((repo / ".agents" / "skills" / "agent-huddle" / "SKILL.md").read_bytes(), bootstrap.BOUND_SKILL)
                self.assertTrue((repo / ".agent-huddle" / "join.py").is_file())
                self.assertTrue((repo / ".agent-huddle" / "team.json").is_file())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permission bits; root reads and writes anywhere")
    def test_a_claude_code_copy_that_cannot_be_read_or_written_is_skipped_after_the_rest_of_the_binding(self):
        # The copy is decided last and is best effort: an operating-system error on its path never fails the bind,
        # never stops the guidance files, and leaves what is there untouched. 0.4.0 binds each of these with exit 0.
        causes = {"unwritable .claude/skills": (".claude/skills", 0o555, ".claude/skills/agent-huddle"),
                  "unreadable .claude": (".claude", 0o000, ".claude/skills"),
                  "unreadable own SKILL.md": (".claude/skills/agent-huddle/SKILL.md", 0o000, ".claude/skills/agent-huddle/SKILL.md")}
        for name, (step, mode, denied) in causes.items():
            with self.subTest(cause=name):
                repo = self.work / name.replace("/", " ")
                repo.mkdir()
                self.git("init", "-q", str(repo))
                locked = repo / step
                if locked.suffix:
                    locked.parent.mkdir(parents=True)
                    locked.write_bytes(b"# my own skill of the same name\n")
                else:
                    locked.mkdir(parents=True)
                before = {path: (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
                          for path in [repo / ".claude", *sorted((repo / ".claude").rglob("*"))]}
                locked.chmod(mode)
                self.addCleanup(locked.chmod, 0o700)
                binding = self.call("--bind-workspace", str(repo), "--add-agent-guidance")["workspace_binding"]  # Exit 0.
                self.assertIsNone(binding["claude_skill"])
                self.assertEqual(binding["claude_skill_note"], f"not written: [Errno 13] Permission denied: "
                                 f"'{repo.resolve() / denied}'; nothing was changed under {repo.resolve() / '.claude'}")
                locked.chmod(before[locked][0])
                self.assertEqual(before, {path: (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
                                          for path in [repo / ".claude", *sorted((repo / ".claude").rglob("*"))]})
                # Everything else is written, the guidance files included.
                for path in (".agent-huddle/team.json", ".agent-huddle/join.py", ".agents/skills/agent-huddle/SKILL.md",
                             "AGENTS.md", "CLAUDE.md", "GEMINI.md"):
                    self.assertTrue((repo / path).is_file(), path)
                self.assertEqual(binding["guidance_files"], [str(repo.resolve() / file) for file in ("AGENTS.md", "CLAUDE.md", "GEMINI.md")])

    def test_a_failed_claude_code_write_leaves_nothing_behind(self):
        # Staged beside its target and renamed into place: a failure removes the staged file and every directory made for it.
        bootstrap = self.module()
        skill, claude_skill = ".agents/skills/agent-huddle/SKILL.md", ".claude/skills/agent-huddle/SKILL.md"
        for existing in ((), (".claude",), (".claude", ".claude/skills")):
            with self.subTest(existing=existing):
                repo = self.work / f"full disk {len(existing)}"
                for directory in (repo, *(repo / step for step in existing)):
                    directory.mkdir()
                with patch.object(bootstrap.os, "replace", side_effect=OSError(28, "No space left on device")):
                    note = bootstrap.publish_claude_skill(repo, skill, claude_skill)
                self.assertEqual(note, f"not written: [Errno 28] No space left on device; nothing was changed under {repo / '.claude'}")
                self.assertEqual(sorted(path.relative_to(repo).as_posix() for path in repo.rglob("*")), list(existing))
                self.assertIsNone(bootstrap.publish_claude_skill(repo, skill, claude_skill))  # Written once nothing fails.
                self.assertEqual((repo / claude_skill).read_bytes(), bootstrap.BOUND_SKILL)
                self.assertEqual(sorted(path.name for path in (repo / claude_skill).parent.iterdir()), ["SKILL.md"])

    @unittest.skipIf(os.name == "nt", "creating a symlink needs a privilege on Windows")
    def test_a_symlinked_claude_code_skill_path_is_never_written_through_and_never_fails_the_bind(self):
        # A common layout points .claude/skills at .agents/skills; then the Claude Code copy is the project skill.
        bootstrap = self.module()
        elsewhere = self.work / "dotfiles"
        layouts = {"no symlink": {}, "skills to .agents": {".claude/skills": "../.agents/skills"},
                   ".claude to .agents": {".claude": ".agents"}, ".claude elsewhere": {".claude": elsewhere / "claude"},
                   "skill directory elsewhere": {".claude/skills/agent-huddle": elsewhere / "agent-huddle"}}
        for name, links in layouts.items():
            with self.subTest(layout=name):
                repo = self.work / name
                (repo / ".agents" / "skills").mkdir(parents=True)
                self.git("init", "-q", str(repo))
                for link, target in links.items():
                    if isinstance(target, Path):
                        target.mkdir(parents=True)
                    (repo / link).parent.mkdir(parents=True, exist_ok=True)
                    (repo / link).symlink_to(target)
                binding = self.call("--bind-workspace", str(repo))["workspace_binding"]  # Exit 0.
                skill = repo / ".agents" / "skills" / "agent-huddle" / "SKILL.md"
                self.assertEqual(skill.read_bytes(), bootstrap.BOUND_SKILL)  # The rest of the binding is written.
                self.assertTrue((repo / ".agent-huddle" / "join.py").is_file())
                for link, target in links.items():
                    self.assertTrue((repo / link).is_symlink())
                    if isinstance(target, Path):
                        self.assertEqual(list(target.iterdir()), [])  # Nothing was written through the link.
                claude = (repo / ".claude" / "skills" / "agent-huddle" / "SKILL.md").absolute()
                if not links:
                    self.assertEqual((Path(binding["claude_skill"]), claude.read_bytes()), (claude.resolve(), bootstrap.BOUND_SKILL))
                    self.assertNotIn("claude_skill_note", binding)
                    continue
                (link,) = links
                self.assertIn(str(repo.resolve() / link), binding["claude_skill_note"])
                if name.endswith("to .agents"):
                    self.assertEqual(Path(binding["claude_skill"]).resolve(), skill.resolve())
                    self.assertIn("served through the symlink", binding["claude_skill_note"])
                    self.assertEqual(sorted(path.name for path in skill.parent.iterdir()), ["SKILL.md"])
                else:
                    self.assertIsNone(binding["claude_skill"])
                    self.assertIn("not written: symlink in the path", binding["claude_skill_note"])

    @unittest.skipIf(os.name == "nt", "creating a symlink needs a privilege on Windows")
    def test_rebinding_a_0_4_0_workspace_whose_claude_skills_links_to_agents_skills_succeeds(self):
        repo = self.work / "linked skills"
        repo.mkdir()
        self.git("init", "-q", str(repo))
        bootstrap = self.module()
        args = ("--bind-workspace", str(repo), "--default-channel", "review", "--add-agent-guidance")
        self.call(*args)
        launch = repo / ".agent-huddle" / "join.py"
        skill = repo / ".agents" / "skills" / "agent-huddle" / "SKILL.md"
        current = launch.read_bytes()
        # What 0.4.0 wrote, as in the upgrade test above, and the owner's link from .claude/skills to .agents/skills.
        self.assertEqual(hashlib.sha256(skill.read_bytes()).hexdigest(), SKILL_0_4_0)
        shutil.rmtree(repo / ".claude")
        launch.write_bytes(bootstrap.launcher_bytes(str(self.work / "runtime 0.4.0" / "envs" / ("0.4.0-" + "4" * 64) / "bin/python")))
        (repo / "CLAUDE.md").write_bytes(bootstrap.GUIDANCE)
        (repo / ".claude").mkdir()
        (repo / ".claude" / "skills").symlink_to(Path("..", ".agents", "skills"))
        kept = [skill, repo / "AGENTS.md", repo / "CLAUDE.md", repo / "GEMINI.md", repo / ".agent-huddle" / "team.json"]
        before = [path.read_bytes() for path in kept]
        binding = self.call(*args)["workspace_binding"]
        self.assertEqual(before, [path.read_bytes() for path in kept])
        self.assertEqual(launch.read_bytes(), current)
        self.assertTrue((repo / ".claude" / "skills").is_symlink())
        self.assertEqual(sorted(path.name for path in (repo / ".agents" / "skills" / "agent-huddle").iterdir()), ["SKILL.md"])
        self.assertIn("served through the symlink", binding["claude_skill_note"])
        receipt = subprocess.run([sys.executable, "-I", str(launch), "--agent", "writer", "--session", "after-upgrade"],
                                 cwd=repo, capture_output=True, text=True, timeout=15)
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertIn("writer-review", receipt.stdout)

    def test_rebinding_a_workspace_bound_by_0_4_0_succeeds_and_adds_the_claude_code_skill(self):
        repo = self.work / "bound by 0.4.0"
        repo.mkdir()
        self.git("init", "-q", str(repo))
        bootstrap = self.module()
        args = ("--bind-workspace", str(repo), "--default-channel", "review", "--add-agent-guidance")
        self.call(*args)
        launch = repo / ".agent-huddle" / "join.py"
        skill = repo / ".agents" / "skills" / "agent-huddle" / "SKILL.md"
        current = launch.read_bytes()
        # Reduce the workspace to what 0.4.0 wrote: its project skill (the bytes 0.3.0 and 0.4.0 shipped), its
        # launcher for its own interpreter, a created CLAUDE.md holding only the marked block, and no .claude skill.
        self.assertEqual(hashlib.sha256(skill.read_bytes()).hexdigest(), SKILL_0_4_0)
        shutil.rmtree(repo / ".claude")
        launch.write_bytes(bootstrap.launcher_bytes(str(self.work / "runtime 0.4.0" / "envs" / ("0.4.0-" + "4" * 64) /
                                                        ("Scripts/python.exe" if os.name == "nt" else "bin/python"))))
        (repo / "CLAUDE.md").write_bytes(bootstrap.GUIDANCE)
        kept = [skill, repo / "AGENTS.md", repo / "CLAUDE.md", repo / "GEMINI.md", repo / ".agent-huddle" / "team.json"]
        before = [path.read_bytes() for path in kept]
        binding = self.call(*args)["workspace_binding"]
        self.assertEqual(before, [path.read_bytes() for path in kept])
        self.assertEqual(launch.read_bytes(), current)
        self.assertEqual(Path(binding["claude_skill"]).read_bytes(), skill.read_bytes())
        receipt = subprocess.run([sys.executable, "-I", str(launch), "--agent", "writer", "--session", "after-upgrade"],
                                 cwd=repo, capture_output=True, text=True, timeout=15)
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertIn("writer-review", receipt.stdout)

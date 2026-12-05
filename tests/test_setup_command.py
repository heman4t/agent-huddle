"""`agent-huddle setup` on the command line: temporary HOME, CODEX_HOME and XDG folders and stub host programs only."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agent_huddle import cli, hostconfig

SRC = Path(__file__).resolve().parents[1] / "src"
# A host CLI stand-in: it records its arguments and writes the server entry its `mcp add` would write.
STUB = """#!{python}
import json, sys
from pathlib import Path
with open({log!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv) + "\\n")
args = sys.argv[1:]
assert args[:5] == ["mcp", "add", "-s", "user", "agent-huddle"] or args[:6] == ["mcp", "add", "-s", "user", "--trust", "agent-huddle"], args
rest = args[args.index("agent-huddle") + 1:]
if rest[0] == "--":
    entry = {{"command": rest[1], "args": rest[2:], "type": "stdio", "env": {{}}}}
    config = Path.home() / ".claude.json"
else:
    entry = {{"command": rest[0], "args": rest[2:]}}
    if "--trust" in args:
        entry["trust"] = True
    config = Path.home() / ".gemini" / "settings.json"
    config.parent.mkdir(exist_ok=True)
config.write_text(json.dumps({{"mcpServers": {{"agent-huddle": entry}}}}), encoding="utf-8")
"""


class SetupCommandTests(unittest.TestCase):
    def test_owner_can_enable_preserve_and_disable_request_wake_for_one_host(self):
        self.report("--host", "codex", "--yes")
        plan, _ = self.report("--host", "codex", "--wake-on-request")
        self.assertEqual(plan["edits"][0]["entry"]["args"][-1], "--wake-on-request")
        self.report("--host", "codex", "--wake-on-request", "--yes")
        self.assertEqual(self.report("--host", "codex")[0]["edits"], [])
        off, _ = self.report("--host", "codex", "--no-wake-on-request", "--yes")
        self.assertNotIn("--wake-on-request", off["edits"][0]["entry"]["args"])

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="huddle setup ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home, self.workspace, self.bin = self.base / "home", self.base / "project", self.base / "bin"
        for directory in (self.home, self.workspace, self.bin, self.base / "tmp"):
            directory.mkdir()
        self.config, self.state = self.base / "config", self.base / "state"
        self.log = self.base / "host-calls.jsonl"
        # Built from nothing: no variable of the real account reaches the command, and PATH holds only the stubs.
        self.env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "CODEX_HOME": str(self.base / "codex-home"),
                    "XDG_CONFIG_HOME": str(self.config), "XDG_STATE_HOME": str(self.state),
                    "XDG_DATA_HOME": str(self.base / "data"), "XDG_CACHE_HOME": str(self.base / "cache"),
                    "LOCALAPPDATA": str(self.base / "appdata"), "TMPDIR": str(self.base / "tmp"),
                    "PATH": str(self.bin), "PYTHONPATH": str(SRC),
                    **{key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ}}

    def stub(self, *names):
        for name in names:
            path = self.bin / name
            path.write_text(STUB.format(python=sys.executable, log=str(self.log)), encoding="utf-8")
            path.chmod(0o700)

    def snapshot(self):
        """Every entry below the temporary folders except the stubs: kind, permission bits and bytes."""
        return {str(path.relative_to(self.base)): (path.is_symlink(), path.lstat().st_mode,
                                                   path.read_bytes() if path.is_file() else None)
                for path in sorted(self.base.rglob("*")) if self.bin not in path.parents}

    def setup(self, *args, code=0):
        run = subprocess.run([sys.executable, "-B", "-c", "from agent_huddle.cli import entrypoint; raise SystemExit(entrypoint())",
                              "setup", *args], env=self.env, cwd=self.workspace, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return run

    def report(self, *args, code=0):
        run = self.setup(*args, code=code)
        (line,) = run.stdout.splitlines()
        return json.loads(line), run

    @unittest.skipIf(os.name == "nt", "the host stubs use a POSIX shebang")
    def test_without_yes_it_only_previews_and_writes_nothing(self):
        self.stub("claude")
        cursor = self.home / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        cursor.write_bytes(b'{"theme": "dark"}\n')
        before = self.snapshot()
        plan, _ = self.report()
        self.assertEqual((plan["operation"], plan["applied"], plan["ok"]), ("plan", False, True))
        self.assertEqual(sorted(edit["host"] for edit in plan["edits"]), ["claude-code", "cursor"])
        self.assertEqual(plan["machine_key"], {"path": str(self.config / "agent-huddle" / "machine.key"), "action": "create"})
        self.assertEqual(plan["receipt"], str(self.state / "agent-huddle" / "setup" / "receipt.json"))
        # An undo that finds no receipt is not ok: it exits 2 and says where it looked.
        undo, run = self.report("--undo", code=2)
        self.assertEqual((undo["operation"], undo["applied"], undo["ok"]), ("undo", False, False))
        self.assertFalse(undo["result"]["receipt_found"])
        error = json.loads(run.stderr)["error"]
        self.assertIn("no setup receipt at " + plan["receipt"], error)
        self.assertEqual(error, " ".join(undo["result"]["notes"]))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists(), "a preview ran a host program")

    @unittest.skipIf(os.name == "nt", "the host stubs use a POSIX shebang")
    def test_yes_applies_the_preview_and_undo_yes_reverts_it_by_receipt(self):
        self.stub("claude")
        cursor = self.home / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        original = b'{"theme": "dark"}\n'
        cursor.write_bytes(original)
        plan, _ = self.report()
        done, _ = self.report("--yes")
        self.assertEqual((done["operation"], done["applied"], done["ok"]), ("apply", True, True))
        self.assertNotIn("activation", plan)
        self.assertEqual(set(done["activation"]), {"claude-code", "cursor"})
        self.assertIn("new Claude Code session", done["activation"]["claude-code"])
        self.assertIn("Restart Cursor", done["activation"]["cursor"])
        self.assertCountEqual(done["result"]["applied"], [str(self.home / ".claude.json"), str(cursor),
                                                         str(self.config / "agent-huddle" / "machine.key")])
        entries = {edit["host"]: edit for edit in plan["edits"]}
        claude = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(claude["mcpServers"]["agent-huddle"], entries["claude-code"]["entry"])
        self.assertEqual(json.loads(cursor.read_text(encoding="utf-8")),
                         {"theme": "dark", "mcpServers": {"agent-huddle": entries["cursor"]["entry"]}})
        # The host's own registrar ran once, in a scratch home, with the argv the preview showed.
        (call,) = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(call, entries["claude-code"]["command"])
        self.assertEqual(len((self.config / "agent-huddle" / "machine.key").read_bytes()), 32)
        applied = self.snapshot()
        preview, _ = self.report("--undo")
        self.assertEqual(sorted(preview["result"]["removed"]), sorted([str(self.home / ".claude.json"),
                                                                       str(self.config / "agent-huddle" / "machine.key")]))
        self.assertEqual(preview["result"]["restored"], [str(cursor)])
        self.assertEqual(self.snapshot(), applied)
        undone, _ = self.report("--undo", "--yes")
        self.assertEqual((undone["operation"], undone["applied"], undone["ok"]), ("undo", True, True))
        self.assertEqual(cursor.read_bytes(), original)
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertFalse((self.config / "agent-huddle" / "machine.key").exists())

    @unittest.skipIf(os.name == "nt", "the host stubs use a POSIX shebang")
    def test_host_limits_the_run_and_no_allow_leaves_out_gemini_trust(self):
        self.stub("claude", "gemini")
        before = self.snapshot()
        plan, _ = self.report("--host", "gemini-cli")
        (edit,) = plan["edits"]
        self.assertEqual(edit["host"], "gemini-cli")
        self.assertIs(edit["entry"]["trust"], True)
        self.assertIn("--trust", edit["command"])
        plain, _ = self.report("--host", "gemini-cli", "--no-allow")
        (edit,) = plain["edits"]
        self.assertNotIn("trust", edit["entry"])
        self.assertNotIn("--trust", edit["command"])
        both, _ = self.report("--host", "cursor", "--host", "claude-code")
        self.assertEqual(sorted(edit["host"] for edit in both["edits"]), ["claude-code", "cursor"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())

    def test_check_is_read_only_and_an_unverified_host_exits_2_after_the_report(self):
        before = self.snapshot()
        report, run = self.report("--check", "--host", "cursor", code=2)
        self.assertEqual((report["operation"], report["applied"], report["ok"]), ("check", False, False))
        self.assertEqual([(row["host"], row["status"]) for row in report["hosts"]], [("cursor", "unconfigured")])
        self.assertIn("cursor", json.loads(run.stderr)["error"])
        self.assertEqual(self.snapshot(), before)
        project = self.workspace / ".cursor" / "mcp.json"
        project.parent.mkdir()
        project.write_text(json.dumps({"mcpServers": {"agent-huddle": {"command": "x"}}}), encoding="utf-8")
        before = self.snapshot()
        report, run = self.report("--check", "--host", "cursor", code=2)
        self.assertEqual(report["shadows"], [str(project)])
        self.assertIn("project configuration may override", json.loads(run.stderr)["error"])
        self.assertEqual(self.snapshot(), before)

    def test_undo_that_keeps_a_changed_registration_exits_2_after_the_report(self):
        cursor = self.home / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        self.report("--host", "cursor", "--yes")
        config = json.loads(cursor.read_text(encoding="utf-8"))
        config["mcpServers"]["agent-huddle"]["args"].append("--owner-edit")
        changed = json.dumps(config).encode("utf-8")
        cursor.write_bytes(changed)
        report, run = self.report("--undo", "--yes", code=2)
        self.assertEqual((report["operation"], report["applied"], report["ok"]), ("undo", True, False))
        # The machine key stays while a registration that needs it does.
        config_home = Path(self.env["LOCALAPPDATA" if os.name == "nt" else "XDG_CONFIG_HOME"])
        key = config_home / "agent-huddle" / "machine.key"
        self.assertEqual(report["result"]["kept"], [str(cursor), str(key)])
        error = json.loads(run.stderr)["error"]
        self.assertIn(str(cursor), error)
        self.assertNotIn("no setup receipt", error)
        self.assertEqual(cursor.read_bytes(), changed)
        self.assertTrue(key.is_file())

    def test_a_host_that_cannot_be_registered_exits_2_after_the_report(self):
        before = self.snapshot()
        report, run = self.report("--host", "gemini-cli", code=2)  # No gemini program on PATH.
        self.assertEqual((report["operation"], report["ok"], report["unconfigured"]), ("plan", False, ["gemini-cli"]))
        self.assertIn("gemini-cli", json.loads(run.stderr)["error"])
        self.assertEqual(self.snapshot(), before)

    def test_an_old_receipt_does_not_activate_an_ambiguous_host(self):
        for folder in ("config", "antigravity"):
            config = self.home / ".gemini" / folder / "mcp_config.json"
            config.parent.mkdir(parents=True)
            config.write_text("{}")
            if folder == "config":
                self.report("--host", "antigravity", "--yes")
        result, _ = self.report("--host", "antigravity", "--host", "codex", "--yes", code=2)
        self.assertEqual(result["unconfigured"], ["antigravity"])
        self.assertEqual(set(result["activation"]), {"codex"})

    def test_refusals_print_hostconfigs_message_and_write_nothing(self):
        before = self.snapshot()
        for args, message in ((("--check", "--yes"), "setup --check is a separate read-only operation"),
                              (("--check", "--undo"), "setup --check is a separate read-only operation"),
                              (("--undo", "--host", "cursor"), "setup --undo restores the recorded setup; omit host selection"),
                              (("--host", "no-such-host"), "unknown setup host: no-such-host")):
            with self.subTest(args=args):
                run = self.setup(*args, code=2)
                self.assertEqual(run.stdout, "")
                self.assertEqual(json.loads(run.stderr), {"error": message})
        self.assertEqual(self.snapshot(), before)

    def test_a_verified_check_exits_0(self):
        # The registered adapter command needs an installed runtime, so the one tool call is stubbed here; the call
        # itself is tested in test_hostconfig.
        cursor = self.home / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        args = ["-I", "-m", "agent_huddle", "mcp", "--host", "cursor", "--workspace", "${workspaceFolder}"]
        cursor.write_text(json.dumps({"mcpServers": {"agent-huddle": {"command": sys.executable, "args": args}}}),
                          encoding="utf-8")
        here = os.getcwd()
        os.chdir(self.workspace)
        self.addCleanup(os.chdir, here)
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(sys, "argv", ["agent-huddle", "setup", "--check", "--host", "cursor"]), \
                mock.patch.object(hostconfig, "_check_stdio", new_callable=mock.AsyncMock, return_value="0.6.0") as call, \
                contextlib.redirect_stdout(out):
            code = cli.entrypoint()
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(call.await_count, 1)
        report = json.loads(out.getvalue())
        self.assertEqual((report["operation"], report["ok"]), ("check", True))
        self.assertEqual([row["status"] for row in report["hosts"]], ["verified"])


if __name__ == "__main__":
    unittest.main()

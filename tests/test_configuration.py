"""Distribution contract tests, using real CLI processes and isolated stores."""
from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "huddle.py"


def in_process(*argv):
    """The CLI in this process, so a test can stand in another Python version's pathlib."""
    from agent_huddle.cli import entrypoint
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "argv", ["agent-huddle", *argv]), redirect_stdout(out), redirect_stderr(err):
        code = entrypoint()
    return code, out.getvalue(), err.getvalue()


def resolve_until_312(path, strict=False):
    """Path.resolve() on 3.10-3.12: a symlink loop raises RuntimeError, strict or not."""
    try:
        os.stat(os.path.realpath(path))
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RuntimeError(f"Symlink loop from {error.filename!r}") from None
    return type(path)(os.path.realpath(path, strict=strict))


def resolve_from_313(path, strict=False):
    """Path.resolve() from 3.13 is os.path.realpath(): a loop raises nothing unless strict."""
    return type(path)(os.path.realpath(path, strict=strict))


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name) / "mailbox"

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout if code == 0 else result.stderr)

    def configure(self, value):
        self.root.mkdir(exist_ok=True)
        (self.root / "config.json").write_text(json.dumps(value))

    def test_init_and_custom_agents_survive_restart(self):
        self.cli("init", "--project", "sample", "--agents", "writer", "reviewer")
        config = json.loads((self.root / "config.json").read_text())
        self.assertEqual(config, {"version": 1, "projects": {"sample": ["writer", "reviewer"]}})
        self.cli("send", "--project", "sample", "--sender", "writer", "--recipient", "reviewer", "--body", "Review this", "--id", "first")
        rows = self.cli("inbox", "--project", "sample", "--agent", "reviewer")
        self.assertEqual(rows[0]["body"], "Review this")
        self.cli("inbox", "--project", "sample", "--agent", "codex", code=2)

    def test_missing_config_fails_before_creating_database(self):
        error = self.cli("inbox", "--project", "demo", "--agent", "codex", code=2)
        self.assertIn("config", error["error"])
        self.assertFalse((self.root / "mailbox.sqlite3").exists())

    def test_invalid_config_fails_closed(self):
        for value in [{}, {"version": 2, "projects": {"demo": ["a", "b"]}},
                      {"version": True, "projects": {"demo": ["a", "b"]}},
                      {"version": 1, "projects": {}},
                      {"version": 1, "projects": {"demo": ["a", "a"]}},
                      {"version": 1, "projects": {"demo": ["a"]}},
                      {"version": 1, "projects": {"../bad": ["a", "b"]}},
                      {"version": 1, "projects": {"demo": [1, "b"]}},
                      {"version": 1, "projects": {"demo": ["a", "b"]}, "typo": 1}]:
            with self.subTest(value=value):
                self.configure(value)
                self.cli("init", code=2)
                self.assertFalse((self.root / "mailbox.sqlite3").exists())

    def test_malformed_and_duplicate_json_rejected(self):
        self.root.mkdir()
        for content in ['{', '{"version":1,"version":1,"projects":{"demo":["a","b"]}}']:
            (self.root / "config.json").write_text(content)
            self.cli("init", code=2)
            self.assertFalse((self.root / "mailbox.sqlite3").exists())

    def test_every_unreadable_config_is_one_retryable_error(self):
        # A listener retries ConfigurationUnreadable: a file saved in place can be read half-written or mid-typo.
        from agent_huddle.cli import ConfigurationUnreadable, load_configuration
        self.root.mkdir()
        unreadable = {"truncated": b'{"version": 1, "proj', "duplicate key": b'{"version":1,"version":1,"projects":{}}',
                      "not UTF-8": b"\xff\xfe{}", "nested too deeply": b"[" * 40 + b"]" * 40,
                      "one agent": b'{"version": 1, "projects": {"demo": ["a"]}}',
                      "an integer past the digit limit": b'{"version": ' + b"9" * 5200 + b', "projects": {}}'}
        for name, content in unreadable.items():
            with self.subTest(name):
                (self.root / "config.json").write_bytes(content)
                with self.assertRaises(ConfigurationUnreadable) as raised:
                    load_configuration(self.root)
                if name == "duplicate key":  # the message a CLI user sees is unchanged
                    self.assertEqual(str(raised.exception), "duplicate config key: version")

    def test_deeply_nested_config_is_a_clean_error(self):
        self.root.mkdir()
        # Measured before json, whose own limit differs by version (3.14 parses 100000 levels): one reason everywhere.
        for depth in (100000, 40):
            with self.subTest(depth=depth):
                (self.root / "config.json").write_text('{"version": 1, "projects": ' + "[" * depth + "]" * depth + "}")
                self.assertEqual("invalid config JSON: nested too deeply", self.cli("init", code=2)["error"])
                self.assertFalse((self.root / "mailbox.sqlite3").exists())

    def test_init_does_not_overwrite_existing_configuration(self):
        self.cli("init", "--project", "sample", "--agents", "a", "b")
        before = (self.root / "config.json").read_bytes()
        self.cli("init")
        self.cli("init", "--project", "other", "--agents", "c", "d", code=2)
        self.assertEqual((self.root / "config.json").read_bytes(), before)

    def test_projects_isolate_same_message_id(self):
        self.configure({"version": 1, "projects": {"one": ["a", "b"], "two": ["a", "b"]}})
        for project in ("one", "two"):
            self.cli("send", "--project", project, "--sender", "a", "--recipient", "b", "--body", project, "--id", "shared")
            rows = self.cli("inbox", "--project", project, "--agent", "b")
            self.assertEqual([row["body"] for row in rows], [project])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_mailbox_root_in_a_symlink_loop_is_one_json_error_on_every_python(self):
        from agent_huddle.mcp_server import binding
        temp = pathlib.Path(self.temp.name)
        loop = temp / "loop"
        loop.symlink_to(loop)
        self.cli("init", "--project", "demo", "--agents", "a", "b")
        looped = ("--root", str(loop / "mailbox"))
        commands = {"init": (*looped, "init", "--project", "demo", "--agents", "a", "b"), "doctor": (*looped, "doctor"),
                    "inbox": (*looped, "inbox", "--project", "demo", "--agent", "a"),
                    "notices": (*looped, "notices", "--project", "demo", "--agent", "a", "--text", "--cooldown", "60"),
                    "backup": (*looped, "backup", "--out", str(temp / "snapshot")),
                    "backup --out": ("--root", str(self.root), "backup", "--out", str(loop / "snapshot"))}
        mcp = {"AGENT_HUDDLE_MCP_ROOT": str(loop / "mailbox"), "AGENT_HUDDLE_MCP_PROJECT": "demo",
               "AGENT_HUDDLE_MCP_CHANNEL": "work", "HUDDLE_AGENT": "a", "HUDDLE_SESSION": "chat-1"}
        state = {"XDG_STATE_HOME": str(temp / "state"), "LOCALAPPDATA": str(temp / "state")}
        # Path.resolve() raised RuntimeError for a loop up to Python 3.12, and returns without raising from 3.13.
        for python, resolve in (("3.10-3.12", resolve_until_312), ("3.13+", resolve_from_313)):
            with mock.patch.object(pathlib.Path, "resolve", resolve), mock.patch.dict(os.environ, state):
                for name, argv in commands.items():
                    with self.subTest(python=python, command=name):
                        code, out, err = in_process(*argv)
                        self.assertEqual((code, out, len(err.splitlines())), (2, "", 1), err)
                        self.assertEqual(set(json.loads(err)), {"error"})
                with self.subTest(python=python, command="capabilities"):  # it never opens the root
                    self.assertEqual(in_process(*looped, "capabilities")[0], 0)
                with self.subTest(python=python, command="MCP adapter"), self.assertRaises(OSError):
                    binding(mcp)  # main() reports it as one setup error line, exit 2
        self.assertEqual(sorted(path.name for path in temp.iterdir()), ["loop", "mailbox"])

if __name__ == "__main__":
    unittest.main()

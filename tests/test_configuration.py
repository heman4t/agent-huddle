"""Distribution contract tests, using real CLI processes and isolated stores."""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "huddle.py"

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

    def test_deeply_nested_config_is_a_clean_error(self):
        self.root.mkdir()
        (self.root / "config.json").write_text('{"version": 1, "projects": ' + "[" * 100000 + "]" * 100000 + "}")
        self.assertIn("invalid config JSON", self.cli("init", code=2)["error"])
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

if __name__ == "__main__":
    unittest.main()

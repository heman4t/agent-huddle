"""A seat's session is its only credential, so no listing, notice, diagnostic or MCP result prints it.

Seat ownership is cooperative: any process of the same OS account can read the SQLite file, so keeping
sessions out of every output is what stops one chat from casually taking another's seat. The one allowed
place is the caller's own join or team-join receipt.
"""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "huddle.py"
SESSIONS = {"builder": "builder-SESSION-7f3a9c2e", "reviewer": "reviewer-SESSION-1b2d8e44",
            "watcher": "watcher-SESSION-5c6d0a19"}
try:
    from mcp.server.mcpserver import MCPServer  # noqa: F401
    HAS_SDK = True
except ImportError:
    HAS_SDK = False


class SessionPrivacyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        self.root, self.workspace, self.state = top / "mail", top / "repo", top / "state"
        (self.workspace / ".git").mkdir(parents=True)
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.state), "LOCALAPPDATA": str(self.state)}
        self.cli("init", "--project", "demo", "--agents", "builder", "reviewer", "watcher")
        self.cli("team-bind", "--workspace", str(self.workspace), "--project", "demo", "--default-channel", "work")
        joined = self.cli("join", "--project", "demo", "--channel", "work", "--agent", "builder",
                          "--session", SESSIONS["builder"])
        self.assertIn(SESSIONS["builder"], joined)  # the caller's own receipt: the one allowed place
        self.assertPrivate("join receipt", joined, allowed="builder")
        for ident, recipient in (("m1", "reviewer-work"), ("m2", "watcher-work")):
            self.assertPrivate("send receipt", self.cli(
                "send", "--project", "demo", "--sender", "builder-work", "--recipient", recipient, "--id", ident,
                "--body", "please review", "--session", SESSIONS["builder"]))

    def cli(self, *args, root=True):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), *(["--root", str(self.root)] if root else []), *args],
                                capture_output=True, text=True, timeout=10, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout + result.stderr

    def assertPrivate(self, name, output, allowed=None):
        for owner, session in SESSIONS.items():
            if owner != allowed:
                with self.subTest(output=name, session=owner):
                    self.assertNotIn(session, output)

    def test_cli_outputs_and_cooldown_state_never_print_a_session(self):
        # The cooldown state goes to XDG_STATE_HOME on POSIX and LOCALAPPDATA on Windows: both stay in the test directory.
        self.assertEqual((self.env["XDG_STATE_HOME"], self.env["LOCALAPPDATA"]), (str(self.state),) * 2)
        team = self.cli("team-join", "--workspace", str(self.workspace), "--agent", "reviewer",
                        "--session", SESSIONS["reviewer"], root=False)
        self.assertIn(SESSIONS["reviewer"], team)
        self.assertPrivate("team-join receipt", team, allowed="reviewer")
        seat = ("--project", "demo", "--agent", "reviewer-work")
        outputs = {
            "channels": self.cli("channels", "--project", "demo"),
            "channels for one role": self.cli("channels", "--project", "demo", "--channel", "work", "--agent", "reviewer"),
            "inbox": self.cli("inbox", *seat),
            "show": self.cli("show", *seat, "--id", "m1"),
            "watch --once": self.cli("watch", *seat, "--once", "--seconds", "1"),
            "notices": self.cli("notices", *seat),
            "notices --text": self.cli("notices", *seat, "--text"),
            "notices --text --cooldown": self.cli("notices", *seat, "--text", "--cooldown", "300"),
            "ack receipt": self.cli("ack", *seat, "--id", "m1", "--state", "received", "--session", SESSIONS["reviewer"]),
            "capabilities": self.cli("capabilities"),
            "doctor": self.cli("doctor"),
            "team-info": self.cli("team-info", "--workspace", str(self.workspace), root=False),
        }
        for name, output in outputs.items():
            self.assertTrue(output.strip(), name)  # each check reads a real answer, so it can fail
        self.assertIn("reviewer-work", outputs["channels"])
        self.assertIn("m1", outputs["watch --once"])
        # Inside the cooldown the command prints nothing; that silence is checked too.
        outputs["notices --text --cooldown, quiet"] = self.cli("notices", *seat, "--text", "--cooldown", "300")
        self.assertEqual(outputs["notices --text --cooldown, quiet"], "")
        state = sorted(path for path in self.state.rglob("*") if path.is_file())
        self.assertEqual([path.suffix for path in state], [".json", ".lock"])
        outputs["cooldown state file"] = str(state[0]) + "\n" + state[0].read_text()
        outputs["cooldown lock file"] = str(state[1]) + "\n" + state[1].read_text()
        self.assertEqual(json.loads(outputs["capabilities"])["seat_ownership"], "cooperative")
        for name, output in outputs.items():
            self.assertPrivate(name, output)

    def test_team_join_returns_a_working_watcher_only_to_its_holder(self):
        join = self.cli("team-join", "--workspace", str(self.workspace), "--agent", "reviewer",
                        "--session", SESSIONS["reviewer"], root=False)
        self.assertPrivate("team-join receipt", join, allowed="reviewer")
        watch = json.loads(join)["watch_request_command"]
        self.assertEqual(watch[-3:], ["--requests-only", "--once", "--stop-with-parent"])  # host-owned: ends with it
        self.cli("send", "--project", "demo", "--sender", "builder-work", "--recipient", "reviewer-work",
                 "--id", "wake-reviewer", "--kind", "request", "--body", "Review this",
                 "--session", SESSIONS["builder"])
        config = self.workspace.parent / "config"
        config.mkdir(mode=0o700)
        run = subprocess.run(watch, env={**self.env, "XDG_CONFIG_HOME": str(config), "LOCALAPPDATA": str(config)},
                             capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["recipient"], "reviewer-work")
        self.assertPrivate("request watcher output", run.stdout + run.stderr)

    @unittest.skipUnless(HAS_SDK, "install the optional [mcp] SDK extra for MCP results")
    def test_mcp_info_join_and_inbox_never_return_a_session(self):
        from agent_huddle.mcp_server import build
        server = build({"AGENT_HUDDLE_MCP_WORKSPACE": str(self.workspace), "HUDDLE_AGENT": "watcher",
                        "HUDDLE_SESSION": SESSIONS["watcher"]})
        def call(name):
            result = asyncio.run(server.call_tool(name, {}))
            self.assertFalse(getattr(result, "is_error", False), result)
            return str(result)
        outputs = {"huddle_info before joining": call("huddle_info"), "huddle_join": call("huddle_join"),
                   "huddle_info": call("huddle_info"), "huddle_inbox": call("huddle_inbox")}
        self.assertIn("watcher-work", outputs["huddle_join"])
        self.assertIn("m2", outputs["huddle_inbox"])
        for name, output in outputs.items():
            self.assertPrivate(name, output)


if __name__ == "__main__":
    unittest.main()

"""Reversible user-level host setup, exercised only in disposable directories."""
import json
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

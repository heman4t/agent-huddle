"""The per-chat seat key: where it comes from, the HMAC that derives it, the machine key, and its privacy.

One ChatSeat(host=..., machine_key=bytes, environ=mapping) lives for the adapter process. resolve(meta) returns a
private object with .key and .source. The wire test uses the CLI and skips until the adapter is built.
"""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from agent_huddle.channels import SESSION


MACHINE = b"synthetic-private-machine-key-01"
OTHER_MACHINE = b"synthetic-private-machine-key-02"
CHAT = "synthetic-private-chat-a81b"
SECOND_CHAT = "synthetic-private-chat-b73c"


def identity_key(host, machine=MACHINE, environ=None):
    from agent_huddle.chatseat import ChatSeat
    resolver = ChatSeat(host=host, machine_key=machine, environ=environ or {})
    return lambda meta: resolver.resolve(meta).key


def expected_key(machine, host, chat):
    material = f"seat-key-v1|{host}|{chat}".encode()
    digest = hmac.digest(machine, material, "sha256")
    return "m1-" + base64.b32encode(digest).decode("ascii")[:26]


class ChatSeatTests(unittest.TestCase):
    def setUp(self):
        from agent_huddle import chatseat  # fail once per case while the module is absent

    def test_codex_threads_are_distinct_per_call_in_one_adapter(self):
        key = identity_key("codex")
        first = key({"threadId": CHAT})
        second = key({"threadId": SECOND_CHAT})
        self.assertNotEqual(first, second)
        self.assertEqual(key({"threadId": CHAT}), first)

    def test_codex_and_claude_resume_with_the_same_key(self):
        for host, env, meta in (("codex", {}, {"threadId": CHAT}),
                                ("claude-code", {"CLAUDE_CODE_SESSION_ID": CHAT}, {})):
            with self.subTest(host=host):
                first = identity_key(host, environ=env)(meta)
                self.assertEqual(identity_key(host, environ=env)(meta), first)

    def test_host_and_machine_scope_match_the_documented_hmac(self):
        keys = set()
        for host, env, meta in (("codex", {}, {"threadId": CHAT}),
                                ("claude-code", {"CLAUDE_CODE_SESSION_ID": CHAT}, {})):
            for machine in (MACHINE, OTHER_MACHINE):
                with self.subTest(host=host, machine=machine):
                    key = identity_key(host, machine, env)(meta)
                    self.assertTrue(key.startswith("m1-"))
                    self.assertEqual(key[3:].upper(), expected_key(machine, host, CHAT)[3:])
                    keys.add(key)
        self.assertEqual(len(keys), 4)

    def test_fallback_is_stable_in_one_adapter_and_fresh_in_the_next(self):
        for host, env, meta in (("codex", {}, {}), ("claude-code", {}, {}),
                                ("cursor", {"CLAUDE_CODE_SESSION_ID": CHAT}, {"threadId": CHAT})):
            with self.subTest(host=host):
                key = identity_key(host, environ=env)
                first = key(meta)
                self.assertTrue(first)
                self.assertEqual(key(meta), first)
                self.assertNotEqual(identity_key(host, environ=env)(meta), first)

    def test_two_threads_making_the_first_fallback_call_get_one_key(self):
        # The adapter runs each tool call on its own thread, so two chats' first calls can arrive together.
        from agent_huddle.chatseat import ChatSeat
        seat = ChatSeat(host="cursor", machine_key=MACHINE, environ={})
        together = threading.Barrier(2)
        draw = secrets.token_bytes

        def token_bytes(count=None):
            try:
                together.wait(1)  # holds both threads inside a creation made on first use
            except threading.BrokenBarrierError:
                pass
            return draw(count)

        keys = []
        with mock.patch("secrets.token_bytes", token_bytes):
            threads = [threading.Thread(target=lambda: keys.append(seat.resolve({}).key)) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])

    def test_identity_source_names_where_the_key_came_from(self):
        from agent_huddle.chatseat import ChatSeat
        both = {"CLAUDE_CODE_SESSION_ID": CHAT}
        for host, env, meta, source in (("codex", {}, {"threadId": CHAT}, "thread_meta"),
                                        ("codex", both, {"threadId": CHAT}, "thread_meta"),
                                        ("claude-code", both, {}, "claude_session_env"),
                                        ("codex", both, {}, "random"),
                                        ("codex", {}, {"threadId": None}, "random"),
                                        ("codex", {}, {"threadId": ""}, "random"),
                                        ("claude-code", {"CLAUDE_CODE_SESSION_ID": ""}, {}, "random"),
                                        ("claude-code", {}, {"threadId": CHAT}, "random"),
                                        ("gemini-cli", both, {"threadId": CHAT}, "random")):
            with self.subTest(host=host, env=env, meta=meta):
                resolved = ChatSeat(host=host, machine_key=MACHINE, environ=env).resolve(meta)
                self.assertEqual(resolved.source, source)
                self.assertTrue(SESSION.fullmatch(resolved.key))
        self.assertEqual(ChatSeat(host="codex", machine_key=MACHINE, environ={}).resolve(None).source, "random")

    def test_the_key_is_an_hmac_never_a_bare_hash_of_the_chat_id(self):
        key = identity_key("codex")({"threadId": CHAT})
        for material in (CHAT, f"seat-key-v1|codex|{CHAT}"):
            bare = hashlib.sha256(material.encode()).digest()
            self.assertNotIn(key[3:].upper(), (base64.b32encode(bare).decode()[:26], bare.hex()[:26].upper()))
        self.assertNotEqual(key, identity_key("codex", OTHER_MACHINE)({"threadId": CHAT}))

    def test_no_repr_or_error_shows_the_machine_key_or_a_chat_id(self):
        from agent_huddle.chatseat import ChatSeat
        seat = ChatSeat(host="codex", machine_key=MACHINE, environ={"CLAUDE_CODE_SESSION_ID": CHAT})
        resolved = seat.resolve({"threadId": CHAT})
        shown = [repr(seat), str(seat), repr(resolved), str(resolved)]
        for meta in ({"threadId": 12}, {"threadId": [CHAT]}, {"threadId": CHAT * 100}, [CHAT]):
            with self.subTest(meta=str(meta)[:40]), self.assertRaises(ValueError) as caught:
                seat.resolve(meta)
            shown.append(str(caught.exception))
        for host, machine, env in (("codex|" + CHAT, MACHINE, {}), ("codex", MACHINE[:31], {}),
                                   ("claude-code", MACHINE, {"CLAUDE_CODE_SESSION_ID": CHAT * 100})):
            with self.subTest(host=host[:12]), self.assertRaises(ValueError) as caught:
                ChatSeat(host=host, machine_key=machine, environ=env)
            shown.append(str(caught.exception))
        public = "\n".join(shown).casefold()
        for secret in (CHAT, resolved.key, MACHINE.decode(), MACHINE[:31].decode(), MACHINE.hex()):
            self.assertNotIn(secret.casefold(), public)


class MachineKeyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "home"
        self.home.mkdir()
        self.environ = {"XDG_CONFIG_HOME": str(self.home / "config"), "LOCALAPPDATA": str(self.home / "local")}

    def test_the_key_lives_in_the_user_config_directory_of_each_os(self):
        from agent_huddle.chatseat import machine_key_path
        base, default = (("local", ("AppData", "Local")) if os.name == "nt" else ("config", (".config",)))
        self.assertEqual(machine_key_path(self.environ, home=self.home),
                         self.home / base / "agent-huddle" / "machine.key")
        self.assertEqual(machine_key_path({}, home=self.home), self.home.joinpath(*default, "agent-huddle", "machine.key"))
        with self.assertRaisesRegex(ValueError, "absolute"):
            machine_key_path({"XDG_CONFIG_HOME": "relative", "LOCALAPPDATA": "relative"}, home=self.home)

    def test_a_missing_key_is_created_once_as_32_private_bytes(self):
        from agent_huddle.chatseat import load_machine_key, machine_key_path
        path = machine_key_path(self.environ, home=self.home)
        first = load_machine_key(path)
        self.assertEqual(len(first), 32)
        self.assertEqual(path.read_bytes(), first)
        self.assertEqual(load_machine_key(path), first)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["machine.key"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    @unittest.skipIf(os.name == "nt", "POSIX modes and symlinks")
    def test_an_unsafe_key_is_refused_and_left_alone(self):
        from agent_huddle.chatseat import load_machine_key, machine_key_path
        path = machine_key_path(self.environ, home=self.home)
        path.parent.mkdir(parents=True, mode=0o700)
        for data, mode in ((b"k" * 31, 0o600), (b"k" * 33, 0o600), (b"k" * 32, 0o644)):
            with self.subTest(size=len(data), mode=oct(mode)):
                path.write_bytes(data)
                path.chmod(mode)
                with self.assertRaisesRegex(ValueError, "inspect the machine key") as caught:
                    load_machine_key(path)
                self.assertNotIn("kkkk", str(caught.exception))
                self.assertEqual(path.read_bytes(), data)
        path.unlink()
        target = self.home / "elsewhere"
        target.write_bytes(b"k" * 32)
        target.chmod(0o600)
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlink"):
            load_machine_key(path)

    @unittest.skipIf(os.name == "nt", "Windows publishes by rename, which leaves the key no second name")
    def test_a_start_during_another_starts_publication_reads_its_key(self):
        # The first start links its staged file into place and then removes it: the key has two names meanwhile.
        from agent_huddle.chatseat import load_machine_key, machine_key_path
        path = machine_key_path(self.environ, home=self.home)
        linked, resume = threading.Event(), threading.Event()
        link = os.link

        def publish(source, target):
            link(source, target)
            linked.set()
            resume.wait(10)

        created = []
        with mock.patch("os.link", publish):
            creator = threading.Thread(target=lambda: created.append(load_machine_key(path)))
            creator.start()
            try:
                self.assertTrue(linked.wait(10))
                second = load_machine_key(path)
            finally:
                resume.set()
                creator.join(10)
        self.assertEqual(created, [second])
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["machine.key"])

    @unittest.skipIf(os.name == "nt", "hard links of a POSIX first start")
    def test_a_staged_name_left_by_a_start_that_died_is_removed(self):
        from agent_huddle.chatseat import load_machine_key, machine_key_path
        path = machine_key_path(self.environ, home=self.home)
        path.parent.mkdir(parents=True, mode=0o700)
        staged = path.parent / ".machine.key-k2v9x0aa.tmp"
        staged.write_bytes(b"k" * 32)
        staged.chmod(0o600)
        os.link(staged, path)
        self.assertEqual(load_machine_key(path), b"k" * 32)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["machine.key"])
        self.assertEqual(path.stat().st_nlink, 1)
        # Any other second name is still refused, and nothing is removed.
        for other in (path.parent / "copy", self.home / ".machine.key-k2v9x0aa.tmp"):
            with self.subTest(other=str(other.relative_to(self.home))):
                os.link(path, other)
                try:
                    with self.assertRaisesRegex(ValueError, "inspect the machine key"):
                        load_machine_key(path)
                    self.assertTrue(other.exists())
                finally:
                    other.unlink()

    @unittest.skipIf(os.name == "nt", "hard links of a POSIX first start")
    def test_a_reader_leaves_another_starts_staged_file_alone(self):
        # Three starts at once: the first linked its key and is about to remove its staged name; the second has
        # staged its own file and not yet linked it. A reader removes only the name of the key it read: the second
        # start's file is not the key, and removing it would make that start's link fail.
        from agent_huddle.chatseat import load_machine_key, machine_key_path
        path = machine_key_path(self.environ, home=self.home)
        path.parent.mkdir(parents=True, mode=0o700)
        first = path.parent / ".machine.key-first000.tmp"
        first.write_bytes(b"k" * 32)
        first.chmod(0o600)
        os.link(first, path)
        second = path.parent / ".machine.key-second00.tmp"
        second.write_bytes(b"s" * 32)
        second.chmod(0o600)
        self.assertEqual(load_machine_key(path), b"k" * 32)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [second.name, "machine.key"])
        self.assertEqual(second.read_bytes(), b"s" * 32)


class PublicPrivacyTests(unittest.TestCase):
    def test_info_join_error_and_stderr_hide_chat_and_machine_secrets(self):
        if importlib.util.find_spec("agent_huddle.adapter") is None:
            self.skipTest("integration: the stdlib adapter is not built yet")
        import agent_huddle
        from agent_huddle.cli import Mailbox
        from agent_huddle.discovery import bind

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home, project, mailbox = base / "home", base / "repo", base / "mail"
            (project / ".git").mkdir(parents=True)
            mailbox.mkdir()
            roster = ["codex", "claude-code", "reviewer"]
            (mailbox / "config.json").write_text(json.dumps({"version": 1, "projects": {"demo": roster}}))
            prior_umask = os.umask(0o077)
            try:
                Mailbox(mailbox, {"demo": frozenset(roster)}).close()
            finally:
                os.umask(prior_umask)
            bind(project, mailbox, "demo", "build", {"claude": "claude-code"})
            local = home / "local"
            config = home / ".config"
            machine_file = (local if os.name == "nt" else config) / "agent-huddle" / "machine.key"
            machine_file.parent.mkdir(parents=True, mode=0o700)
            machine_file.write_bytes(MACHINE)
            machine_file.chmod(0o600)
            source = Path(agent_huddle.__file__).resolve().parents[1]
            for host in ("codex", "claude-code"):
                with self.subTest(host=host):
                    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
                    env.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(config),
                               LOCALAPPDATA=str(local), APPDATA=str(home / "roaming"),
                               PYTHONPATH=str(source), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
                    meta = {"threadId": CHAT} if host == "codex" else {}
                    if host == "claude-code":
                        env["CLAUDE_CODE_SESSION_ID"] = CHAT
                    with tempfile.TemporaryFile(mode="w+t") as logs, subprocess.Popen(
                        [sys.executable, "-B", "-m", "agent_huddle", "mcp", "--host", host], cwd=project,
                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=logs, text=True
                    ) as child:
                        timeout = threading.Timer(10, child.kill)
                        timeout.start()
                        replies = []
                        def read_reply(mid, method, params):
                            child.stdin.write(json.dumps(dict(jsonrpc="2.0", id=mid, method=method, params=params)) + "\n")
                            child.stdin.flush()
                            line = child.stdout.readline()
                            self.assertTrue(line, f"stdio closed before {method} (exit {child.poll()})")
                            replies.append(line)
                            message = json.loads(line)
                            self.assertEqual(message["id"], mid)
                            return message

                        try:
                            read_reply(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                                         "clientInfo": {"name": "test", "version": "0"}})
                            child.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                            def call(mid, name, args):
                                return read_reply(mid, "tools/call", {"name": name, "arguments": args, "_meta": meta})
                            info = call(2, "huddle_info", {})["result"]
                            self.assertFalse(info.get("isError"))
                            self.assertTrue(info["structuredContent"]["identity_source"])
                            joined = call(3, "huddle_join", {})["result"]
                            self.assertFalse(joined.get("isError"))
                            self.assertTrue(joined["structuredContent"]["identity"])
                            error = call(4, "huddle_read", {"message_id": "missing-test-message"})
                            self.assertTrue(error.get("result", {}).get("isError") or "error" in error)
                            child.stdin.close()
                            child.wait(timeout=5)
                            self.assertEqual(child.returncode, 0)
                            logs.seek(0)
                            public = ("".join(replies) + child.stdout.read() + logs.read()).casefold()
                            bare_digest = hashlib.sha256(CHAT.encode()).digest()
                            for secret in (CHAT, MACHINE.decode(), MACHINE.hex(), base64.b64encode(MACHINE).decode(),
                                           expected_key(MACHINE, host, CHAT), bare_digest.hex(),
                                           base64.b32encode(bare_digest).decode()[:26]):
                                self.assertNotIn(secret.casefold(), public)
                        finally:
                            timeout.cancel()
                            if child.poll() is None:
                                child.kill()


if __name__ == "__main__":
    unittest.main()

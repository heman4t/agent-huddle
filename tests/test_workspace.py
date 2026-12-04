"""Where an adapter's chat works and which project that is. Every checkout, team and pairing lookup is disposable."""
import importlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_huddle.cli import Mailbox
from agent_huddle.discovery import bind, discover, linked_worktree


class WorkspaceFixtures(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        values = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if key in os.environ}
        values.update(HOME=str(self.home), USERPROFILE=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"),
                      XDG_STATE_HOME=str(self.home / ".state"), LOCALAPPDATA=str(self.home / "AppData"),
                      TMPDIR=str(self.base), TEMP=str(self.base), TMP=str(self.base))
        env = patch.dict(os.environ, values, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def checkout(self, folder, origin=None):
        root = self.base / folder
        git = root / ".git"
        git.mkdir(parents=True)
        config = '[core]\n\tbare = false\n[remote "upstream"]\n\turl = https://upstream.invalid/shared\n'
        if origin:
            config += f'[remote "origin"]\n\turl = {origin}\n'
        (git / "config").write_text(config, encoding="utf-8")
        return root

    def local(self, project):
        checkout = self.checkout(project + " checkout")
        mail = self.base / ("mail-" + project)
        mail.mkdir(mode=0o700)
        projects = {project: ["codex", "claude"]}
        (mail / "config.json").write_text(json.dumps({"version": 1, "projects": projects}), encoding="utf-8")
        Mailbox(mail, {project: frozenset(projects[project])}).close()
        bind(checkout, mail, project, None, {})
        return checkout

    def linked(self, main):
        lane = self.base / "linked checkout"
        (lane / "src").mkdir(parents=True)
        entry = main / ".git" / "worktrees" / "lane"
        entry.mkdir(parents=True)
        # Git writes LF in its private pointer files on Windows as well.
        (lane / ".git").write_bytes(os.fsencode("gitdir: " + os.path.relpath(entry, lane) + "\n"))
        (entry / "commondir").write_bytes(b"../..\n")
        (entry / "gitdir").write_bytes(os.fsencode(os.path.relpath(lane / ".git", entry) + "\n"))
        return lane


class FixtureChecks(WorkspaceFixtures):
    """These two controls already run against the 0.5.0 discovery and mailbox code."""

    def test_local_fixture_is_a_real_bound_checkout(self):
        root = self.local("alpha")
        (root / "src").mkdir()
        actual = discover(root / "src")
        self.assertEqual(actual["project"], "alpha")
        self.assertEqual(Path(actual["team_file"]), root / ".agent-huddle" / "team.json")

    def test_linked_fixture_has_a_valid_commondir_and_no_local_binding(self):
        main = self.checkout("main", "https://git.example.invalid/team/project")
        lane = self.linked(main)
        self.assertEqual(linked_worktree(lane), (lane, main, main / ".git"))
        with self.assertRaisesRegex(ValueError, "no workspace team binding"):
            discover(lane / "src")


class WorkspaceSelectionTests(WorkspaceFixtures):
    def pin(self, **kwargs):
        return importlib.import_module("agent_huddle.workspace").WorkspacePin(home=self.home, **kwargs)

    def save_pairing(self, hub_id, *, checkout=None, origins=()):
        from agent_huddle import clientconf, tlspin
        from agent_huddle.remote import PairedRemote
        machine = "c" * 32
        reply = dict(hub_id=hub_id, machine_id=machine, credential="ah1_" + machine + "_" + "d" * 64,
                     project="alpha", roles=["codex"], channels=None, default_channel=None, aliases={},
                     repo_ids=list(origins), send_allowed=True, addresses=["hub.example:8770"], server_proof="e" * 64)
        return clientconf.save_pairing(PairedRemote(reply, tlspin.certificate(bytes(range(32)))),
                                       home=self.home, workspace=checkout)

    def test_remote_marker_uses_linked_checkouts_copy_of_a_nested_bound_directory(self):
        main = self.base / "main"
        nested = main / "component"
        nested.mkdir(parents=True)
        hub = "a" * 32
        self.save_pairing(hub, checkout=nested)
        self.checkout("main")
        lane = self.linked(main)
        place = lane / "component" / "src"
        place.mkdir(parents=True)
        with patch("socket.create_connection", side_effect=AssertionError("discovery connected to a hub")):
            result = self.pin().resolve(roots=[place.as_uri()], cwd=main)
        self.assertEqual(result, {"project": "alpha", "workspace": str(place), "workspace_source": "roots",
                                  "binding": "paired", "registration": None, "remote_hub_id": hub,
                                  "brief_directory": str(lane / "component")})

    def test_remote_markers_pin_the_hub_and_project_and_refuse_broken_bindings(self):
        first, second, local = self.checkout("first"), self.checkout("second"), self.local("alpha")
        one, two = "a" * 32, "b" * 32
        saved = self.save_pairing(one, checkout=first)
        self.save_pairing(two, checkout=second)
        pin = self.pin()
        self.assertEqual(pin.resolve(cwd=first)["remote_hub_id"], one)
        explicit = pin.resolve(cwd=self.home, workspace=str(first))
        self.assertEqual((explicit["workspace_source"], explicit["remote_hub_id"]), ("model", one))
        for other in (local, second):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "another project or mailbox"):
                pin.resolve(cwd=other)
        marker = Path(saved["binding"])
        public = json.loads(marker.read_bytes())
        marker.write_text(json.dumps({**public, "project": "other"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "project"):
            self.pin().resolve(cwd=first, workspace=str(second))
        marker.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "descriptor"):
            self.pin().resolve(cwd=first)
        marker.write_text(json.dumps({**public, "hub_id": "f" * 32}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no saved pairing"):
            self.pin().resolve(cwd=first)

    def test_granted_origin_selects_one_hub_for_host_workspaces_and_refuses_ambiguity(self):
        main = self.checkout("main", "git@GIT.example.invalid:Team/Project.git")
        origin = "git.example.invalid/Team/Project"
        lane = self.linked(main)
        one, two = "a" * 32, "b" * 32
        self.save_pairing(one, origins=[origin])
        pin = self.pin()
        result = pin.resolve(cursor_workspace=str(lane / "src"))
        self.assertEqual((result["remote_hub_id"], result["brief_directory"]), (one, str(lane)))
        self.assertEqual(pin.resolve(cwd=main)["remote_hub_id"], one)
        with self.assertRaisesRegex(ValueError, "no workspace team binding"):
            self.pin().resolve(cwd=self.home, workspace=str(main))
        self.save_pairing(two, origins=[origin])
        with self.assertRaisesRegex(ValueError, "multiple.*hub"):
            self.pin().resolve(cwd=main)
        from agent_huddle.clientconf import bind_saved_pairing
        bind_saved_pairing(two, workspace=main, home=self.home)
        self.assertEqual(self.pin().resolve(cwd=lane)["remote_hub_id"], two)

    def test_host_signal_order_before_model(self):
        roots, claude, cursor, cwd, model = (self.local(p) for p in ("root", "claude", "cursor", "cwd", "model"))
        hints = {"roots": (roots.as_uri(),), "claude_project_dir": str(claude),
                 "cursor_workspace": str(cursor), "cwd": cwd, "workspace": str(model)}
        for key, project in (("roots", "root"), ("claude_project_dir", "claude"),
                             ("cursor_workspace", "cursor"), ("cwd", "cwd")):
            with self.subTest(signal=key):
                result = self.pin().resolve(**hints)
                self.assertEqual(result["project"], project)
                self.assertNotEqual(result["workspace_source"], "model")
                self.assertEqual(Path(result["workspace"]), self.base / (project + " checkout"))
            hints.pop(key)

    def test_each_result_names_its_source_and_carries_the_registration(self):
        checkout = self.local("named")
        nested = checkout / "src"
        nested.mkdir()
        for hint, source in (({"roots": ("https://example.invalid/x", nested.as_uri())}, "roots"),
                             ({"claude_project_dir": str(nested)}, "claude_project_dir"),
                             ({"cursor_workspace": str(nested)}, "cursor_workspace"),
                             ({"cwd": nested}, "cwd"), ({"cwd": self.home, "workspace": str(nested)}, "model")):
            with self.subTest(source=source):
                result = self.pin().resolve(**hint)
                self.assertEqual((result["workspace_source"], result["binding"]), (source, "team"))
                self.assertEqual(Path(result["workspace"]), nested)
                self.assertEqual(result["registration"], discover(nested))

    def test_home_drive_root_and_unexpanded_cursor_hint_yield_to_a_bound_model_path(self):
        model = self.local("model")
        bound_home = self.local("home-signal")
        workspace = importlib.import_module("agent_huddle.workspace")
        for cwd in (bound_home, Path(self.base.anchor)):
            with self.subTest(cwd=cwd):
                pin = workspace.WorkspacePin(home=bound_home)
                result = pin.resolve(cwd=cwd, cursor_workspace="${workspaceFolder}", workspace=str(model))
                self.assertEqual((result["project"], result["workspace_source"]), ("model", "model"))
                self.assertEqual(Path(result["workspace"]), model)

    def test_a_usable_host_signal_outside_any_team_is_not_replaced_by_the_model_path(self):
        model = self.local("model")
        stray = self.checkout("stray")
        with self.assertRaisesRegex(ValueError, "no workspace team binding"):
            self.pin().resolve(cwd=stray, workspace=str(model))

    def test_only_an_absolute_bound_model_checkout_can_be_selected(self):
        valid = self.local("valid")
        unbound = self.checkout("unbound")
        pin = self.pin()
        with patch("os.getcwd", return_value=str(self.base)):
            for value in (valid.name, str(unbound), str(self.base / "missing"), None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    pin.resolve(cwd=self.home, workspace=value)
        nested = valid / "src"
        nested.mkdir()
        result = pin.resolve(cwd=self.home, workspace=str(nested))
        self.assertEqual((result["project"], result["workspace_source"]), ("valid", "model"))

    def test_existing_chat_stays_on_its_first_project_when_signals_change(self):
        first, second = self.local("first"), self.local("second")
        for new_hint in ({"roots": (second.as_uri(),)}, {"workspace": str(second)}):
            with self.subTest(new_hint=new_hint):
                pin = self.pin()
                self.assertEqual(pin.resolve(cwd=first)["project"], "first")
                try:
                    later = pin.resolve(cwd=self.home, **new_hint)
                except ValueError:
                    pass  # Explicitly declining the switch also preserves the pin.
                else:
                    self.assertEqual(later["project"], "first")
                self.assertEqual(pin.resolve(cwd=first)["project"], "first")
        self.assertEqual(self.pin().resolve(cwd=second)["project"], "second")

    def bound(self, folder, mail):
        checkout = self.checkout(folder)
        bind(checkout, mail, "alpha", None, {})
        return checkout

    def test_two_mailboxes_with_one_project_name_are_two_places(self):
        first = self.local("alpha")
        other = self.base / "elsewhere"
        other.mkdir(mode=0o700)
        mail = other / "mail-alpha"
        mail.mkdir(mode=0o700)
        projects = {"alpha": ["codex", "claude"]}
        (mail / "config.json").write_text(json.dumps({"version": 1, "projects": projects}), encoding="utf-8")
        Mailbox(mail, {"alpha": frozenset(projects["alpha"])}).close()
        pin = self.pin()
        self.assertEqual(pin.resolve(cwd=first)["project"], "alpha")
        with self.assertRaisesRegex(ValueError, "another project or mailbox"):
            pin.resolve(cwd=self.bound("twin checkout", mail))

    def test_one_mailbox_spelled_in_another_letter_case_is_the_same_place(self):
        first = self.local("alpha")
        spelled = self.base / "MAIL-ALPHA"
        if not spelled.exists():
            self.skipTest("one folder spelled two ways needs a case-insensitive file system")
        again = self.bound("again checkout", spelled)
        # Windows realpath can canonicalize both registrations before they reach the pin.
        self.assertNotEqual(str(spelled), discover(first)["root"])
        self.assertTrue(os.path.samefile(spelled, discover(again)["root"]))
        pin = self.pin()
        self.assertEqual(pin.resolve(cwd=first)["project"], "alpha")
        self.assertEqual(pin.resolve(cwd=again)["project"], "alpha")


class GitOriginTests(WorkspaceFixtures):
    def test_origin_is_read_from_the_common_config_without_running_git(self):
        workspace = importlib.import_module("agent_huddle.workspace")
        main = self.checkout("main", "https://git.example.invalid/team/alpha")
        clone = self.checkout("clone", "https://git.example.invalid/team/alpha")
        other = self.checkout("other", "https://git.example.invalid/team/beta")
        lane = self.linked(main)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("origin lookup ran a subprocess")):
            origin = workspace.git_origin(main)
            self.assertTrue(origin)
            self.assertEqual(workspace.git_origin(clone), origin)
            self.assertNotEqual(origin, workspace.git_origin(other))
            self.assertEqual(workspace.git_origin(lane / "src"), origin)

    def test_linked_origin_matches_only_an_explicit_paired_lookup(self):
        # An injected project lookup remains usable without a private pairing registry.
        workspace = importlib.import_module("agent_huddle.workspace")
        main = self.checkout("main", "https://git.example.invalid/team/paired")
        other = self.checkout("other", "https://git.example.invalid/team/unpaired")
        lane = self.linked(main)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("origin lookup ran a subprocess")):
            paired = {workspace.git_origin(main): "paired"}
            pin = workspace.WorkspacePin(home=self.home, paired_lookup=paired.get)
            for unrelated in (self.home, other):
                with self.subTest(cwd=unrelated), self.assertRaises(ValueError):
                    pin.resolve(cwd=unrelated)
            self.assertEqual(pin.resolve(cwd=lane / "src")["project"], "paired")
            with self.assertRaises(ValueError):
                workspace.WorkspacePin(home=self.home).resolve(cwd=lane)

    def test_remote_url_forms_of_one_repository_match(self):
        workspace = importlib.import_module("agent_huddle.workspace")
        same = ("https://git.example.invalid/team/alpha", "https://user@GIT.example.invalid/team/alpha.git/",
                "https://git.example.invalid:443/team/alpha", "http://git.example.invalid:80/team/alpha",
                "ssh://git@git.example.invalid:22/team/alpha.git", "ssh://git@git.example.invalid/team/alpha.git",
                "git://git.example.invalid:9418/team/alpha", "git@git.example.invalid:team/alpha.git",
                "git.example.invalid:team/alpha")
        self.assertEqual({workspace.normal_origin(url) for url in same}, {"git.example.invalid/team/alpha"})
        # Another port is another server, which may hold another repository of the same path.
        for url, port in (("ssh://git@git.example.invalid:2222/team/alpha.git", "2222"),
                          ("https://GIT.example.invalid:8443/team/alpha", "8443"),
                          ("ssh://git@git.example.invalid:443/team/alpha", "443")):
            with self.subTest(url=url):
                self.assertEqual(workspace.normal_origin(url), f"git.example.invalid:{port}/team/alpha")
        for local in ("/srv/git/alpha.git", "file:///srv/git/alpha.git", "../alpha", "C:/git/alpha", ""):
            with self.subTest(url=local):
                self.assertIsNone(workspace.normal_origin(local))

    def test_origin_reads_git_config_syntax_and_refuses_what_it_cannot_place(self):
        workspace = importlib.import_module("agent_huddle.workspace")
        main = self.checkout("main")
        config = main / ".git" / "config"
        self.assertIsNone(workspace.git_origin(main))
        config.write_text('[core]\n\tbare = false\n[Remote "origin"] ; comment\n\tfetch = +refs/*:refs/*\n'
                          '\tURL = "https://git.example.invalid/team/quoted.git" # comment\n'
                          '\turl = https://git.example.invalid/team/second\n', encoding="utf-8")
        self.assertEqual(workspace.git_origin(main), "git.example.invalid/team/quoted")
        config.write_text('[remote "Origin"]\n\turl = https://git.example.invalid/team/other\n', encoding="utf-8")
        self.assertIsNone(workspace.git_origin(main))  # subsection names are case-sensitive
        for text in ('[include]\n\tpath = elsewhere\n', '[remote "origin"]\n\turl = https://git.example.invalid/a\\\n'):
            with self.subTest(text=text):
                config.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "cannot read the origin"):
                    workspace.git_origin(main)
        self.assertIsNone(workspace.git_origin(self.home))

    def test_a_broken_local_binding_is_reported_not_replaced_by_a_paired_origin(self):
        workspace = importlib.import_module("agent_huddle.workspace")
        checkout = self.local("broken")
        with open(checkout / ".git" / "config", "a", encoding="utf-8") as out:
            out.write('[remote "origin"]\n\turl = https://git.example.invalid/team/paired\n')
        (checkout / ".agent-huddle" / "team.json").write_text("{}", encoding="utf-8")
        pin = workspace.WorkspacePin(home=self.home, paired_lookup={"git.example.invalid/team/paired": "paired"}.get)
        with self.assertRaisesRegex(ValueError, "invalid workspace team descriptor"):
            pin.resolve(cwd=checkout)


if __name__ == "__main__":
    unittest.main()

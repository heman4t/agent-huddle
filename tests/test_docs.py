"""The documents are part of the product: their commands run and their references match the code."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from string import Template
import unittest
import zipfile

from agent_huddle import __version__

ROOT = Path(__file__).resolve().parents[1]
WHEEL = f"agent_huddle-{__version__}-py3-none-any.whl"
# Spelled so that this file does not match itself.
MACHINE_PATH = re.compile(r"/Use[r]s/\w|/hom[e]/\w|/privat[e]/(?:tmp|var)/|/va[r]/folders/|[A-Za-z]:\\Use[r]s\\")
LINK = re.compile(r"\]\(([^)\s]+)\)")


def blocks(path, name):
    """The sh blocks of a document between its <!-- test: NAME start --> and <!-- test: NAME end --> markers."""
    text = path.read_text(encoding="utf-8")
    found = re.findall(rf"<!-- test: {name} start -->(.*?)<!-- test: {name} end -->", text, re.S)
    return [block for section in found for block in re.findall(r"```sh\n(.*?)```", section, re.S)]


def help_options(*argv):
    """Every --option the real --help output of this command shows, without --help itself."""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}  # for -m agent_huddle.mcp_server, as in the test run
    shown = subprocess.run([sys.executable, "-B", *map(str, argv), "--help"], capture_output=True, text=True,
                           timeout=30, check=True, env=env).stdout
    return sorted(set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", shown)) - {"--help"})


class DocumentTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "the documented commands are POSIX sh")
    @unittest.skipUnless(shutil.which("unzip") and shutil.which("sh") and shutil.which("git"),
                         "needs sh, unzip and git, as the quickstart does")
    def test_the_readme_quickstart_and_the_tutorial_run_as_written(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-huddle docs ")
        self.addCleanup(temporary.cleanup)
        work = Path(temporary.name)
        home, bin_dir = work / "home", work / "bin"
        for directory in (home / "Downloads", home / "code" / "demo", bin_dir):
            directory.mkdir(parents=True)
        # A release ZIP laid out as bundle.py lays it out, with the files the documented commands use.
        files = {f"dist/{WHEEL}": (ROOT / "dist" / WHEEL).read_bytes()}
        for name in ("bootstrap.py", "huddle.py", *(f"src/agent_huddle/{p.name}" for p in (ROOT / "src" / "agent_huddle").glob("*.py"))):
            files[name] = (ROOT / name).read_bytes()
        files["SHA256SUMS.txt"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                                          for name, data in sorted(files.items())).encode()
        with zipfile.ZipFile(home / "Downloads" / f"agent-huddle-{__version__}-release.zip", "w") as release:
            for name, data in files.items():
                release.writestr(name, data)
        # The documents say python3; here it is the interpreter running the tests.
        (bin_dir / "python3").write_text(f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n", encoding="utf-8")
        (bin_dir / "python3").chmod(0o700)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("HUDDLE_", "AGENT_HUDDLE_", "XDG_", "GIT_")) and key != "CODEX_THREAD_ID"}
        env.update(HOME=str(home), PATH=str(bin_dir) + os.pathsep + env.get("PATH", ""),
                   XDG_STATE_HOME=str(home / ".local" / "state"), LOCALAPPDATA=str(home / ".local" / "state"))
        # The demo must also work for an operator who already uses the default mailbox.
        default_mail = home / ".agent-huddle"
        subprocess.run([sys.executable, "-I", str(ROOT / "huddle.py"), "--root", str(default_mail), "init",
                        "--project", "existing", "--agents", "builder", "reviewer"],
                       cwd=home, env=env, check=True, capture_output=True, timeout=30)
        original = {p.name: p.read_bytes() for p in default_mail.iterdir()}
        quickstart, tutorial = blocks(ROOT / "README.md", "quickstart"), blocks(ROOT / "docs" / "tutorial.md", "tutorial")
        self.assertTrue(quickstart and tutorial)
        script = "set -e\n" + "\n".join(quickstart + tutorial)
        run = subprocess.run(["sh", "-c", script], cwd=home, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stdout[-4000:] + run.stderr[-4000:])
        self.assertEqual({p.name: p.read_bytes() for p in default_mail.iterdir()}, original)
        demo_mail = home / ".local" / "share" / "agent-huddle-demo" / "mailbox"
        result = subprocess.run([sys.executable, "-I", str(ROOT / "huddle.py"), "--root", str(demo_mail),
                                 "show", "--project", "demo", "--agent", "codex-general", "--id", "review-001"],
                                cwd=home, env=env, check=True, capture_output=True, text=True, timeout=30)
        request = json.loads(result.stdout)
        self.assertEqual((request["kind"], request["state"]), ("request", "completed"))
        receipts = [json.loads(line) for line in run.stdout.splitlines() if line.startswith('{"status"')]
        self.assertEqual([(r["identity"], r["selection"]) for r in receipts],
                         [("claude-general", "default"), ("codex-general", "default"), ("codex-website", "route")])
        self.assertNotIn(str(home), (home / "code" / "demo" / ".agents" / "huddle" / "brief.json").read_text())
        # The project skill runs a launcher only where Git shows it untracked; anywhere else the chat stops and asks the
        # owner, so the demo where the owner only says "Join the team" must pass that check.
        skill = (home / "code" / "demo" / ".agents" / "skills" / "agent-huddle" / "SKILL.md").read_text(encoding="utf-8")
        (tracked,) = re.findall(r"`(git ls-files [^`]+)`", skill)
        check = subprocess.run(tracked.split(), cwd=home / "code" / "demo", env=env, capture_output=True, text=True,
                               timeout=30)
        self.assertEqual((check.returncode, check.stdout), (0, ""), check.stderr)
        # A notice line the tutorial shows is the line the command printed, word for word.
        shown = re.findall(r"```text\n(agent-huddle: [^\n]*)\n```", (ROOT / "docs" / "tutorial.md").read_text(encoding="utf-8"))
        self.assertTrue(shown)
        for line in shown:
            self.assertIn(line, run.stdout.splitlines())

    def test_install_guide_binding_serves_claude_code_and_gemini_mcp(self):
        if __package__:
            from .test_adapter import _AdapterProcess, private_env
        else:  # unittest discover -s tests imports this module at top level
            from test_adapter import _AdapterProcess, private_env

        temp = tempfile.TemporaryDirectory(prefix="huddle install guide ")
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        bundle, workspace = top / "bundle", top / "project"
        (bundle / "dist").mkdir(parents=True)
        workspace.mkdir()
        wheel = bundle / "dist" / WHEEL
        shutil.copyfile(ROOT / "dist" / WHEEL, wheel)
        shutil.copyfile(ROOT / "bootstrap.py", bundle / "bootstrap.py")
        (bundle / "SHA256SUMS.txt").write_text(
            f"{hashlib.sha256(wheel.read_bytes()).hexdigest()}  dist/{WHEEL}\n", encoding="utf-8")
        env = private_env(top)
        variables = {"BUNDLE": bundle, "WORKSPACE": workspace, "INSTALL_DIR": top / "runtime", "MAILBOX": top / "mail"}
        install, bind = blocks(ROOT / "INSTALL.md", "install-bootstrap")
        for block in (install, bind):
            words = shlex.split(block.replace("\\\n", " "))
            argv = [sys.executable, *(Template(word).substitute(variables) for word in words[1:])]
            run = subprocess.run(argv, cwd=top, env=env, text=True, capture_output=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertTrue(json.loads(run.stdout)["self_test_passed"])

        for host in ("claude-code", "gemini-cli"):
            with self.subTest(host=host):
                chat = _AdapterProcess(self, host, workspace, env)
                info = chat.call("huddle_info")
                self.assertEqual(info["project"], "demo", info)
                self.assertIsNotNone(info["role"], info)
                joined = chat.call("huddle_join")
                self.assertEqual(joined["identity"], f'{info["role"]}-release')
                self.assertEqual(joined["status"], "joined")

    def test_the_quickstart_makes_a_git_repository_only_of_its_own_throwaway_folder(self):
        # Pasted for a real project that is not under Git, `git init` would make it a repository: the demo folder is
        # a throwaway one, and both documents say what happens in a real project instead.
        (quickstart,) = blocks(ROOT / "README.md", "quickstart")
        self.assertEqual([line for line in quickstart.splitlines() if "git init" in line], ["git init -q ~/code/demo"])
        needed = ("A real project is usually a Git checkout already",
                  "asks you to confirm the launcher before running it")
        for document in (ROOT / "README.md", ROOT / "docs" / "tutorial.md"):
            text = " ".join(document.read_text(encoding="utf-8").split())
            with self.subTest(document=document.name):
                self.assertEqual([phrase for phrase in needed if phrase not in text], [])
                self.assertEqual(re.findall(r"(?i)\bstand(?:s|ing)? (?:in )?for your project", text), [])
        intro = (ROOT / "README.md").read_text(encoding="utf-8").split("<!-- test: quickstart start -->")[0]
        self.assertTrue("throwaway demo folder, `~/code/demo`" in " ".join(intro.split()),
                        "the quickstart does not introduce its folder as a throwaway demo folder")

    def test_the_command_reference_shows_every_command_and_option_of_the_real_help(self):
        from agent_huddle.cli import parser
        reference = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        sections = {match[1]: match[2] for match in re.finditer(r"(?ms)^### `([^`]+)`\n(.*?)(?=^#{2,3} |\Z)", reference)}
        commands = sorted(parser().parse_args(["capabilities"]).command_names)
        expected = {f"agent-huddle {name}": help_options(ROOT / "huddle.py", name) for name in commands}
        expected["agent-huddle"] = help_options(ROOT / "huddle.py")
        expected["bootstrap.py"] = help_options(ROOT / "bootstrap.py")
        expected["agent-huddle-mcp"] = help_options("-m", "agent_huddle.mcp_server")  # argparse answers without the extra
        bootstrap = (ROOT / "bootstrap.py").read_text(encoding="utf-8")
        launcher = bootstrap.split('LAUNCHER = """', 1)[1].split('"""', 1)[0]
        expected[".agent-huddle/join.py"] = sorted(set(re.findall(r'add_argument\("(--[a-z-]+)"', launcher)))
        self.assertEqual(sorted(sections), sorted(expected))
        for title, options in expected.items():
            with self.subTest(command=title):
                self.assertEqual([option for option in options if option not in sections[title]], [])

    def test_documented_background_watch_arms_the_joined_local_seat_with_no_timer(self):
        from agent_huddle.cli import parser
        guide = (ROOT / "docs" / "hosts.md").read_text(encoding="utf-8")
        (command,) = re.findall(r"(?m)^agent-huddle (--root ROOT watch .+)$", guide)
        args = parser().parse_args(shlex.split(command))
        self.assertEqual((args.project, args.agent, args.session), ("PROJECT", "FULL-SEAT", "OWN_JOIN_LABEL"))
        self.assertTrue(args.once and args.requests_only and args.stop_with_parent)
        self.assertIsNone(args.seconds)

    def test_the_brief_concepts_shows_is_the_shipped_example(self):
        concepts = (ROOT / "docs" / "concepts.md").read_text(encoding="utf-8")
        (shown,) = re.findall(r"`examples/brief\.json` is a complete example.*?:\n\n```json\n(.*?)```", concepts, re.S)
        self.assertEqual(json.loads(shown), json.loads((ROOT / "examples" / "brief.json").read_text(encoding="utf-8")))

    def test_the_changelog_starts_with_this_version(self):
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertEqual(re.search(r"(?m)^## \[?([0-9][^\]\s]*)", changelog)[1], __version__)

    @unittest.skipUnless((ROOT / ".github" / "workflows" / "tests.yml").exists(), "an sdist or release bundle has no CI")
    def test_the_readme_names_the_platforms_ci_tests(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        jobs = re.findall(r'- \{ os: ([a-z]+)-[\w.]+, python: "(3\.\d+)", mcp: (true|false)', workflow)
        self.assertEqual(len(jobs), workflow.count("- { os: "))
        names = {"ubuntu": "Linux", "macos": "macOS", "windows": "Windows"}
        tested = {}
        for system, version, _ in jobs:
            tested.setdefault(names[system], set()).add(version)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        platforms = " ".join(re.search(r"(?ms)^## Platforms\n(.*?)(?=^## )", readme)[1].split())
        shown = dict(re.findall(r"on (Linux|macOS|Windows) with Python (.*?)(?=, and on |\. )", platforms))
        self.assertEqual({name: set(re.findall(r"3\.\d+", versions)) for name, versions in shown.items()}, tested)
        for system, version, mcp in jobs:
            if mcp == "false":
                self.assertIn(f"{version} (without the MCP extra)", shown[names[system]])

    def test_every_host_that_setup_registers_has_a_page_the_hosts_guide_links(self):
        from agent_huddle.hostconfig import _HOST_CLIENTS
        pages = sorted(page.stem for page in (ROOT / "docs" / "hosts").glob("*.md"))
        self.assertEqual(pages, sorted(_HOST_CLIENTS))
        guide = (ROOT / "docs" / "hosts.md").read_text(encoding="utf-8")
        self.assertEqual([name for name in pages if f"](hosts/{name}.md)" not in guide], [])

    def test_every_relative_link_in_a_document_names_an_existing_file(self):
        documents = sorted([*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md"), *(ROOT / "docs" / "hosts").glob("*.md")])
        self.assertIn(ROOT / "docs" / "tutorial.md", documents)
        self.assertIn(ROOT / "docs" / "hosts" / "codex.md", documents)
        for document in documents:
            for target in LINK.findall(document.read_text(encoding="utf-8")):
                if re.match(r"[a-z]+:", target) or target.startswith("#"):
                    continue
                with self.subTest(document=document.name, link=target):
                    self.assertTrue((document.parent / target.split("#")[0]).exists())

    @unittest.skipUnless(os.path.lexists(ROOT / ".git"), "an sdist or release bundle has no git index to read")
    def test_no_tracked_text_file_names_a_machine_path(self):
        tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True,
                                 timeout=30).stdout.decode("utf-8").split("\0")
        found = []
        for name in filter(None, tracked):
            try:
                text = (ROOT / name).read_text(encoding="utf-8")
            except (UnicodeDecodeError, FileNotFoundError):
                continue
            found += [f"{name}:{number}" for number, line in enumerate(text.splitlines(), 1) if MACHINE_PATH.search(line)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()

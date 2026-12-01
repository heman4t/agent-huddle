# Changelog

## 0.5.0 (2026-11-30)

Upgrade notes: [docs/upgrading.md](docs/upgrading.md#04-to-05). The mailbox format is unchanged.

**Changed**

- The launcher `.agent-huddle/join.py` takes `--path` (default `.`), the place of the task, and routes by it. It
  still joins the team of the workspace it lives in; run in a linked worktree of that workspace, it uses the
  worktree's brief. A rebind replaces the 0.3.0 and 0.4.0 launcher and skill; an edited 0.4.0 skill is a
  collision.
- Messages live 24 hours by default (was one hour); 24 hours is still the maximum.
- `bootstrap.py --add-agent-guidance` creates a missing `CLAUDE.md` holding only `@AGENTS.md`, since Claude Code
  reads `AGENTS.md` only without a `CLAUDE.md`. A 0.4.0 `CLAUDE.md` holding only the join block should become
  `@AGENTS.md` by hand.
- A mailbox root in a symlink loop is one JSON error with exit 2 on every Python (`capabilities` still answers).
- Python 3.14: where the commands and `bootstrap.py` look for a file or folder, one that cannot be examined (a
  permission error, a symlink loop) is now an error as on 3.10 to 3.13; 3.14 used to read it as missing. Checks
  of files the same run has just created or read are left as they are. A config, team or brief file nested too
  deeply is refused for the same reason on every Python.
- The launcher runs `team-join --exact`: it joins only through its own workspace's `.agent-huddle/team.json`.
  When that file is gone it stops with `missing team descriptor: PATH` and how to restore it, instead of
  joining an enclosing binding. A folder whose `.agent-huddle/` holds a `join.py` counts as a workspace, so
  binding it again lands on that folder.
- Bootstrap writes each new binding file whole and fsynced under a hidden staged name
  (`.NAME.agent-huddle-<random>.tmp`), then links it to its name, never over a file: a file already there with
  exactly the expected bytes counts as done, any other is a collision. A bind lists the staged files it finds
  beside the files it publishes in `leftover_files` and `leftover_note`, and never removes them. On a file
  system without hard links, `team-bind` and bootstrap create the required files in place, still never over a
  file, and skip the optional Claude Code copy with a `claude_skill_note`.
- `bootstrap.py --bind-workspace` refuses, before writing anything, an `--install-dir` whose runtime would lie
  inside the project being bound ([upgrading](docs/upgrading.md#an-install-directory-inside-the-project));
  plain installs are unaffected. A file where one of the binding's folders belongs is refused before anything
  is written too.
- Every copy of the skill, and `AGENTS.md`, gives agents one rule for a launcher: run it only when
  `git ls-files` lists it and its interpreter is in an `envs/` folder of the Agent Huddle install, outside the
  project; otherwise ask the owner. The README quickstart and the tutorial run in a throwaway git checkout.
- A `team.json` that cannot be read or parsed is reported as `invalid workspace team descriptor PATH: ...`.

**Added**

- `team-join --exact`: join only through the workspace's own `.agent-huddle/team.json`, as the launcher does.

- The brief, `.agents/huddle/brief.json`: the project's purpose, its channels with their purposes and route
  paths, each role's duty and files to read first ([example](examples/brief.json)). `team-info`, `team-join` and
  the MCP `huddle_info`/`huddle_join` return it as `foundation`, with a live, unavailable or empty roster. A
  brief that cannot be read, or that holds `null`, is reported as `invalid`, never a failure.
- Channel selection: the session's own seat, an explicit `--channel`, the brief route (most literal segments
  wins), the registered default, then the one waiting seat. Equally specific routes stop the join with exit 2
  and `{"error", "notice", "candidates"}`; they never fall through. Route globs take `*`, `?` and `**`; `[` and
  `]` are refused. Join receipts carry `selection` and `route_path`.
- Linked git worktrees without a binding use the main checkout's, read from the worktree's `.git` file without
  running git and refused on any mismatch. Paths are compared by file identity, so another spelling of the
  same folder on a case-insensitive file system matches, and a stale worktree registration is refused. A
  worktree subfolder maps to the same subfolder of the main checkout; the result carries `via_worktree`, and
  the worktree reads its own brief.
- `team-info` works before the mailbox database exists (roster `empty`) and creates nothing of its own; on a
  mailbox in WAL mode, SQLite itself may create the `-wal` and `-shm` files for it and for the MCP read tools.
- `hosts plan|install|uninstall`: puts the skill where Claude Code, Codex, Gemini CLI, Antigravity, Cursor and
  Copilot CLI look for user-level skills, with a receipt, and never touches host settings.
  [INSTALL.md](INSTALL.md) tells an agent what to do when asked to install or join. An update or uninstall
  sets the old file aside and checks it before anything replaces or removes it, and puts it back if the new
  one cannot be placed; every row names a copy left aside (`.agent-huddle-kept-<hex>-SKILL.md`). Uninstall
  removes only a skill that matches its receipt, or this release's exact text beside a receipt; one without a
  receipt is kept, and `install` adopts it by writing the receipt. On a file system without hard links,
  `install` changes nothing and says how to copy the skill by hand.
- A Claude Code copy of the project skill in `.claude/skills/agent-huddle/`; when it cannot be written the
  binding still completes and `claude_skill_note` says why.
- Plugin and marketplace manifests for Claude Code, Codex, Cursor, Gemini CLI, Antigravity and Copilot CLI
  under `plugins/`.
- `notices --text --cooldown SECONDS`, with state under `$XDG_STATE_HOME/agent-huddle/notices` (or
  `%LOCALAPPDATA%` on Windows), never in the mailbox. Notice hook recipes for Claude Code, Codex,
  Gemini CLI and Antigravity ([docs/hosts.md](docs/hosts.md)); each command was run through `sh -c` against a
  test mailbox, not inside the hosts. Hooks that fire together print one notice; where the state cannot be
  written, the notice is still printed and the command exits 2, which the recipes discard.
- `capabilities` reports `"seat_ownership": "cooperative"`; see [docs/security.md](docs/security.md).
- The documentation set in `docs/`, shipped in the sdist and the release ZIP, with tests that run the README
  quickstart and the tutorial and check the command reference against `--help`.

**Packaging**

- The sdist and the release ZIP also ship `INSTALL.md`, `CHANGELOG.md`, `docs/`, `examples/brief.json`, the
  marketplace files and `plugins/`.

## 0.4.0 (2026-11-30)

- A seat's session is private: `channels` reports `held` instead of the holder's session, and no listing,
  notice or diagnostic prints one.
- `send --body-file PATH` (or `-` for standard input) for long or multi-line bodies.
- `notices`: the open messages of a seat without their bodies, and `--text` for one line in a prompt hook.
- An upgrade path from 0.3: the bootstrap replaces the launcher it generated and keeps a second runtime beside
  the first.

## 0.3.0 (2026-11-29)

- Renamed agent-bridge to agent-huddle: package, CLI, MCP server and tools, environment variables and the
  workspace folder. The mailbox format is unchanged.
- About 30 reviewed fixes across the core, discovery, the MCP adapter and the bootstrap.
- CI on Linux and macOS, and a study of alternative tools ([docs/ALTERNATIVES.md](docs/ALTERNATIVES.md)).

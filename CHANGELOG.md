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

**Added**

- The brief, `.agents/huddle/brief.json`: the project's purpose, its channels with their purposes and route
  paths, each role's duty and files to read first ([example](examples/brief.json)). `team-info`, `team-join` and
  the MCP `huddle_info`/`huddle_join` return it as `foundation`, with a live, unavailable or empty roster. A
  brief that cannot be read is reported as `invalid`, never a failure.
- Channel selection: the session's own seat, an explicit `--channel`, the brief route (most literal segments
  wins), the registered default, then the one waiting seat. Equally specific routes stop the join with exit 2
  and `{"error", "notice", "candidates"}`; they never fall through. Route globs take `*`, `?` and `**`; `[` and
  `]` are refused. Join receipts carry `selection` and `route_path`.
- Linked git worktrees without a binding use the main checkout's, read from the worktree's `.git` file without
  running git and refused on any mismatch. A worktree subfolder maps to the same subfolder of the main
  checkout; the result carries `via_worktree`, and the worktree reads its own brief.
- `team-info` works before the mailbox database exists (roster `empty`) and creates nothing.
- `hosts plan|install|uninstall`: puts the skill where Claude Code, Codex, Gemini CLI, Antigravity, Cursor and
  Copilot CLI look for user-level skills, with a receipt, and never touches host settings.
  [INSTALL.md](INSTALL.md) tells an agent what to do when asked to install or join.
- A Claude Code copy of the project skill in `.claude/skills/agent-huddle/`; when it cannot be written the
  binding still completes and `claude_skill_note` says why.
- Plugin and marketplace manifests for Claude Code, Codex, Cursor, Gemini CLI, Antigravity and Copilot CLI
  under `plugins/`.
- `notices --text --cooldown SECONDS`, with state under `$XDG_STATE_HOME/agent-huddle/notices` (or
  `%LOCALAPPDATA%` on Windows), never in the mailbox. Notice hook recipes for Claude Code, Codex,
  Gemini CLI and Antigravity ([docs/hosts.md](docs/hosts.md)); each command was run through `sh -c` against a
  test mailbox, not inside the hosts.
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

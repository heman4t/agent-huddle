# Wave 3, lane "hosts": notes for the documentation writer and the integrator

Branch `wave3/hosts`. Everything here was run on macOS with Python 3.12.13 against temporary
directories and a temporary `HOME`. In captured output the temporary home is shown as `/home/dev`.

## What changed for users

1. `agent-huddle hosts plan|install|uninstall` puts one user-level skill where each agent host
   looks, so "join the team" and "install agent-huddle" work in every project and worktree.
2. `bootstrap.py --add-agent-guidance` no longer hides a project's `AGENTS.md` from Claude Code:
   a `CLAUDE.md` it creates is the one line `@AGENTS.md`.
3. Binding a workspace also writes the project skill to `.claude/skills/agent-huddle/SKILL.md`.
4. `plugins/agent-huddle` packages the user-level skill for Claude Code, Codex, Copilot CLI,
   Cursor, Antigravity and Gemini CLI, with marketplace files at the repository root.
5. `INSTALL.md` is the ordered list of steps for an agent told to install or to join.

## 1. `agent-huddle hosts`

Source: `src/agent_huddle/hosts.py`; the CLI adds only a parser and one branch in `main()`. The
command resolves no mailbox root, reads no `config.json` and never creates `~/.agent-huddle`.
`capabilities` now lists `hosts` among its commands.

```text
agent-huddle hosts [plan|install|uninstall] [--host NAME]... [--yes]
```

- `plan` is the default and writes nothing.
- `install` and `uninstall` print their plan on stdout, a one-line JSON error on stderr and exit 2
  unless `--yes` is given.
- `--host` limits the run; an unknown name is an error that lists the known ones. Known hosts:
  `claude-code`, `codex`, `gemini-cli`, `cursor`, `copilot-cli`, `antigravity`.

### Where the skill goes

| Skill file | Serves | A host counts as present when this exists |
| --- | --- | --- |
| `~/.claude/skills/agent-huddle/SKILL.md` | Claude Code; Cursor also reads it | `~/.claude` |
| `~/.agents/skills/agent-huddle/SKILL.md` | Codex, Gemini CLI, Cursor, Copilot CLI | `~/.codex`, `~/.gemini/tmp` (Gemini CLI), `~/.cursor`, `~/.copilot`. With `~/.gemini` but no `~/.gemini/tmp`, Gemini CLI is `"present": "unknown"` and is installed only when named with `--host gemini-cli` |
| `~/.gemini/config/skills/agent-huddle/SKILL.md` | Antigravity | `~/.gemini/antigravity`, `~/.gemini/antigravity-ide` or `~/.gemini/antigravity-cli`. With `~/.gemini` but none of these, Antigravity is `"present": "unknown"` and is installed only when named with `--host antigravity` |

`~/.gemini` belongs to both Gemini CLI and Antigravity, so on its own it makes neither present;
each needs a directory that its own documentation names for its data (Decisions, item 2).

Rules, each pinned by a test in `tests/test_hosts.py`:

- A host's own directory is never created. `~/.agents`, which belongs to no single host, is created
  when a host it serves is present.
- Only `SKILL.md` and `.agent-huddle-receipt.json` are written, mode 0600, in directories created
  0700. No settings file and no MCP file is created or changed (a test snapshots the whole home).
- A symlink anywhere between the home directory and the file is refused.
- A skill of the same name without our receipt is refused and left byte-identical. Our own copy that
  was edited is refused as "changed since it was installed".
- `install` is idempotent. It replaces only a file whose bytes still match its receipt (`update`),
  which is how a later release replaces this release's text.
- An existing `SKILL.md` is read only up to `hosts.READ_LIMIT`, the skill's length plus one byte; a
  longer file matches no receipt and is treated as edited or unrelated. A release that shortens the
  skill must keep the earlier length in `READ_LIMIT`, or its own earlier copy would no longer match.
- `uninstall` removes a file only while it matches its receipt and reports everything it keeps.
- Every `plan`, `install` and `uninstall` row has `location_serves`: the hosts that read that
  location. `uninstall --host NAME` keeps a copy only while another present host, not named,
  reads it now: the copy is the first in that host's read order that holds a `SKILL.md` this
  installer wrote (its receipt is there, edited or not, and no symlink is on the way to it; a
  symlink or a skill without our receipt earlier in the order does not count). Its row says
  `keep: it also serves ...` and names exactly those hosts. Where the plan would install that
  host does not matter: a host whose copy comes earlier in its read order, or whose presence is
  `"unknown"`, keeps nothing.
  Only the hosts that read the copy are checked, and only when it is about to be removed. When
  such a check cannot be made (an operating-system error) and it decides the outcome, the copy is
  kept, the row says `fail: kept, since it cannot be checked whether HOST reads it: ERROR` and
  the command exits 2. It does not decide, and the error is not reported, when another present
  host that is not named keeps the copy anyway (`keep: it also serves ...`), or when the host's
  other check already shows it does not read this copy: the location holds no `SKILL.md` of ours
  (only a killed run's staged file, which is then removed), or the host reads an earlier copy of
  ours (`remove`). Without `--host`, `uninstall` removes everything it installed.
- A host that reads two of these directories (Cursor) is served from one when that is possible:
  from `~/.claude/skills` when only Claude Code needs a copy, or when our copy is already there.
- When a location is refused, or writing it fails with an operating-system error (its row says
  `fail: ` and the error), the others are still installed, the whole result is printed on stdout
  and the command exits 2. Only the rows of hosts that location was being installed for say
  `fail: ` and are named on stderr; a host that is not present keeps `skip: host not present`
  although its row names the same location. `uninstall --yes` does the same when removing a
  location fails: the others are still removed, the failed row says `fail: ` and the error, and it
  exits 2.
- A location that cannot even be read (for example `~/.claude/skills` with mode 000) gets a
  `fail: ` row in `plan`, `install` and `uninstall`; every other location is planned, installed or
  removed as usual. `plan` then prints the whole plan and exits 2 (`failed for HOST; see each
  host's action`); a `plan` whose only problem is a refused location still exits 0.
- A presence check that cannot read a host root (for example `~/.gemini` with mode 000, or the
  root-owned 0700 `~/.gemini` a `sudo gemini` leaves, checked for `~/.gemini/tmp`) gives that
  host a row with `"present": "unknown"` and `fail: ` plus the error. Every other host is
  planned, installed or removed as usual, the whole result is printed and `plan`, `install` and
  `uninstall` exit 2.
- Both rules above hold on every supported Python. Every check that decides presence, a refused
  location or whether a copy of ours is there calls `os.stat` or `os.lstat` (`hosts._is`), and only
  `FileNotFoundError` and `NotADirectoryError` count as "not there"; any other error is reported.
  `pathlib`'s `exists()` and `is_*()` are not used for these checks: from Python 3.14 they return
  `False` for every `OSError`, so an unreadable `~/.gemini` would read as a missing one. A test
  runs the cases with `pathlib` patched to behave as 3.14's does. One difference from the round-3
  behaviour on Python 3.10-3.13: a host root that is a symlink loop (`ELOOP`) was "not present"
  and is now a `fail: ` row.

### Captured output

`~/.claude`, `~/.codex`, `~/.gemini/tmp` and `~/.gemini/antigravity` exist; Cursor and Copilot CLI
are not installed. Without `~/.gemini/antigravity` the Antigravity row would read
`"present": "unknown"` and `"action": "skip: unknown whether antigravity is installed: ~/.gemini is
shared with another host and holds none of antigravity's own data directories
(~/.gemini/antigravity, ~/.gemini/antigravity-ide, ~/.gemini/antigravity-cli); name it with --host
antigravity to install"`. Without `~/.gemini/tmp` the Gemini CLI row reads the same way (see the
Antigravity-only run below).

```console
$ agent-huddle hosts plan
{
    "command": "plan",
    "applied": false,
    "hosts": [
        {
            "host": "claude-code",
            "root": "/home/dev/.claude",
            "present": true,
            "action": "install",
            "skill_file": "/home/dev/.claude/skills/agent-huddle/SKILL.md",
            "location_serves": ["claude-code", "cursor"],
            "mcp_registration": "claude mcp add agent-huddle --scope local --transport stdio -e \"AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH\" -e \"HUDDLE_AGENT=$ROLE\" -e \"HUDDLE_SESSION=$CHAT_ID\" -- \"$ADAPTER_PYTHON\" -I -B -m agent_huddle.mcp_server"
        },
        {
            "host": "codex",
            "root": "/home/dev/.codex",
            "present": true,
            "action": "install",
            "skill_file": "/home/dev/.agents/skills/agent-huddle/SKILL.md",
            "location_serves": ["codex", "copilot-cli", "cursor", "gemini-cli"],
            "mcp_registration": "codex mcp add agent-huddle --env \"AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH\" --env \"HUDDLE_AGENT=$ROLE\" --env \"HUDDLE_SESSION=$CHAT_ID\" -- \"$ADAPTER_PYTHON\" -I -B -m agent_huddle.mcp_server"
        },
        {
            "host": "gemini-cli",
            "root": "/home/dev/.gemini",
            "present": true,
            "action": "install",
            "skill_file": "/home/dev/.agents/skills/agent-huddle/SKILL.md",
            "location_serves": ["codex", "copilot-cli", "cursor", "gemini-cli"],
            "mcp_registration": "gemini mcp add -s user -e \"AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH\" -e \"HUDDLE_AGENT=$ROLE\" -e \"HUDDLE_SESSION=$CHAT_ID\" agent-huddle \"$ADAPTER_PYTHON\" -- -I -B -m agent_huddle.mcp_server"
        },
        {
            "host": "cursor",
            "root": "/home/dev/.cursor",
            "present": false,
            "action": "skip: host not present",
            "skill_file": "/home/dev/.agents/skills/agent-huddle/SKILL.md",
            "location_serves": ["codex", "copilot-cli", "cursor", "gemini-cli"],
            "mcp_registration": "no command is documented: add the agent-huddle entry of examples/provider-mcp.json to ~/.cursor/mcp.json yourself"
        },
        {
            "host": "copilot-cli",
            "root": "/home/dev/.copilot",
            "present": false,
            "action": "skip: host not present",
            "skill_file": "/home/dev/.agents/skills/agent-huddle/SKILL.md",
            "location_serves": ["codex", "copilot-cli", "cursor", "gemini-cli"],
            "mcp_registration": "copilot mcp add agent-huddle --env \"AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH\" --env \"HUDDLE_AGENT=$ROLE\" --env \"HUDDLE_SESSION=$CHAT_ID\" -- \"$ADAPTER_PYTHON\" -I -B -m agent_huddle.mcp_server"
        },
        {
            "host": "antigravity",
            "root": "/home/dev/.gemini",
            "present": true,
            "action": "install",
            "skill_file": "/home/dev/.gemini/config/skills/agent-huddle/SKILL.md",
            "location_serves": ["antigravity"],
            "mcp_registration": "no command is documented: add the agent-huddle entry of examples/provider-mcp.json to ~/.gemini/config/mcp_config.json yourself"
        }
    ],
    "mcp_note": "mcp_registration is text for the operator: nothing here registers an MCP server or edits host settings. One registration is one chat's identity; see PROVIDERS.md before running any."
}
```

The CLI prints one compact JSON line; it is re-indented above, with each `location_serves` list
joined onto one line. The runs below show the top-level keys and then one line per host row.

```console
$ agent-huddle hosts install
{"command": "install", "applied": false}
   claude-code  install
   codex        install
   gemini-cli   install
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  install
stderr: {"error": "hosts install changes host skill directories; review the printed plan, then repeat with --yes"}
exit 2

$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.claude/skills/agent-huddle/SKILL.md", "/home/dev/.agents/skills/agent-huddle/SKILL.md", "/home/dev/.gemini/config/skills/agent-huddle/SKILL.md"]}
exit 0

$ find ~ -type f
~/.agents/skills/agent-huddle/.agent-huddle-receipt.json
~/.agents/skills/agent-huddle/SKILL.md
~/.claude/skills/agent-huddle/.agent-huddle-receipt.json
~/.claude/skills/agent-huddle/SKILL.md
~/.gemini/config/skills/agent-huddle/.agent-huddle-receipt.json
~/.gemini/config/skills/agent-huddle/SKILL.md

$ cat ~/.claude/skills/agent-huddle/.agent-huddle-receipt.json
{
  "package": "agent-huddle",
  "schema": 1,
  "sha256": "0d3f2d396eb6658b87579f94c982b9d4aba750a203b8c6bfb165c77664c4e92b"
}

$ agent-huddle hosts install --yes        # again
{"command": "install", "applied": true, "written": []}
   claude-code  unchanged
   codex        unchanged
   gemini-cli   unchanged
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  unchanged
exit 0
```

The receipt holds the SHA-256 of the installed `SKILL.md`; the packaged copy,
`plugins/agent-huddle/skills/agent-huddle/SKILL.md`, has the same hash.

After the owner appended a line to `~/.agents/skills/agent-huddle/SKILL.md`:

```console
$ agent-huddle hosts uninstall
{"command": "uninstall", "applied": false, "removed": []}
   claude-code  remove
   codex        keep: changed since it was installed
   gemini-cli   keep: changed since it was installed
   cursor       keep: changed since it was installed
   copilot-cli  keep: changed since it was installed
   antigravity  remove
stderr: {"error": "hosts uninstall changes host skill directories; review the printed plan, then repeat with --yes"}
exit 2

$ agent-huddle hosts uninstall --yes
{"command": "uninstall", "applied": true, "removed": ["/home/dev/.claude/skills/agent-huddle/SKILL.md", "/home/dev/.gemini/config/skills/agent-huddle/SKILL.md"]}
exit 0

$ find ~ -type f
~/.agents/skills/agent-huddle/.agent-huddle-receipt.json
~/.agents/skills/agent-huddle/SKILL.md
```

A skill someone else put at `~/.agents/skills/agent-huddle`, and `~/.claude/skills` being a symlink:

```console
$ agent-huddle hosts install --yes --host claude-code --host codex
{"command": "install", "applied": true, "written": []}
   claude-code  refuse: symlink in the path: /home/dev/.claude/skills
   codex        refuse: an unrelated skill of the same name is there
stderr: {"error": "refused for claude-code, codex; see each host's action"}
exit 2

$ agent-huddle hosts plan --host emacs
stderr: {"error": "unknown host 'emacs'; known hosts: claude-code, codex, gemini-cli, cursor, copilot-cli, antigravity"}
exit 2
```

Only `~/.gemini/antigravity` exists (Antigravity installed, Gemini CLI not known to be). Nothing is
written to `~/.agents` until the owner names Gemini CLI:

```console
$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.gemini/config/skills/agent-huddle/SKILL.md"]}
   claude-code  skip: host not present
   codex        skip: host not present
   gemini-cli   skip: unknown whether gemini-cli is installed: ~/.gemini is shared with another host and holds none of gemini-cli's own data directories (~/.gemini/tmp); name it with --host gemini-cli to install
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  install
exit 0

$ find ~ -type f
~/.gemini/config/skills/agent-huddle/.agent-huddle-receipt.json
~/.gemini/config/skills/agent-huddle/SKILL.md

$ agent-huddle hosts install --yes --host gemini-cli
{"command": "install", "applied": true, "written": ["/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   gemini-cli  install
exit 0
```

Claude Code, Codex, Cursor and Copilot CLI present. Cursor reads `~/.agents/skills` before
`~/.claude/skills`, so the shared copy is kept for it, and `~/.claude/skills` serves Claude Code
alone:

```console
$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.claude/skills/agent-huddle/SKILL.md", "/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   claude-code  install
   codex        install
   gemini-cli   skip: host not present
   cursor       install
   copilot-cli  install
   antigravity  skip: host not present
exit 0

$ agent-huddle hosts uninstall --host codex
{"command": "uninstall", "applied": false, "removed": []}
   codex  keep: it also serves copilot-cli, cursor; name each with --host to remove it
stderr: {"error": "hosts uninstall changes host skill directories; review the printed plan, then repeat with --yes"}
exit 2

$ agent-huddle hosts uninstall --yes --host claude-code
{"command": "uninstall", "applied": true, "removed": ["/home/dev/.claude/skills/agent-huddle/SKILL.md"]}
   claude-code  remove
exit 0

$ find ~ -type f
~/.agents/skills/agent-huddle/.agent-huddle-receipt.json
~/.agents/skills/agent-huddle/SKILL.md
```

Only Claude Code and Cursor present: one copy, in `~/.claude/skills`, serves both. Then Codex is
installed. The plan would now serve Cursor from `~/.agents/skills`, but nothing is there yet, so
Cursor still reads the `~/.claude/skills` copy and it is kept (round 2 removed it here):

```console
$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.claude/skills/agent-huddle/SKILL.md"]}
   claude-code  install
   codex        skip: host not present
   gemini-cli   skip: host not present
   cursor       install
   copilot-cli  skip: host not present
   antigravity  skip: host not present
exit 0

$ mkdir ~/.codex
$ agent-huddle hosts plan
{"command": "plan", "applied": false}
   claude-code  unchanged
   codex        install
   gemini-cli   skip: host not present
   cursor       install
   copilot-cli  skip: host not present
   antigravity  skip: host not present
exit 0
(the cursor row's skill_file is /home/dev/.agents/skills/agent-huddle/SKILL.md)

$ agent-huddle hosts uninstall --yes --host claude-code
{"command": "uninstall", "applied": true, "removed": []}
   claude-code  keep: it also serves cursor; name each with --host to remove it
exit 0

$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   claude-code  unchanged
   codex        install
   gemini-cli   skip: host not present
   cursor       install
   copilot-cli  skip: host not present
   antigravity  skip: host not present
exit 0

$ agent-huddle hosts uninstall --yes --host claude-code
{"command": "uninstall", "applied": true, "removed": ["/home/dev/.claude/skills/agent-huddle/SKILL.md"]}
   claude-code  remove
exit 0

$ find ~ -type f
~/.agents/skills/agent-huddle/.agent-huddle-receipt.json
~/.agents/skills/agent-huddle/SKILL.md
```

A host root that cannot be read while checking presence. `~/.claude`, `~/.codex` and `~/.gemini`
exist, `~/.gemini` with mode 000; the two hosts that share `~/.gemini` get their own `fail: `
rows and `"present": "unknown"` (shown in brackets here):

```console
$ agent-huddle hosts plan
{"command": "plan", "applied": false}
   claude-code  install
   codex        install
   gemini-cli   fail: [Errno 13] Permission denied: '/home/dev/.gemini/tmp'  (present: "unknown")
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  fail: [Errno 13] Permission denied: '/home/dev/.gemini/antigravity'  (present: "unknown")
stderr: {"error": "failed for gemini-cli, antigravity; see each host's action"}
exit 2

$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.claude/skills/agent-huddle/SKILL.md", "/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   claude-code  install
   codex        install
   gemini-cli   fail: [Errno 13] Permission denied: '/home/dev/.gemini/tmp'  (present: "unknown")
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  fail: [Errno 13] Permission denied: '/home/dev/.gemini/antigravity'  (present: "unknown")
stderr: {"error": "failed for gemini-cli, antigravity; see each host's action"}
exit 2

$ agent-huddle hosts uninstall --yes --host claude-code
{"command": "uninstall", "applied": true, "removed": ["/home/dev/.claude/skills/agent-huddle/SKILL.md"]}
   claude-code  remove
exit 0

$ agent-huddle hosts uninstall --yes --host codex
{"command": "uninstall", "applied": true, "removed": []}
   codex  fail: kept, since it cannot be checked whether gemini-cli reads it: [Errno 13] Permission denied: '/home/dev/.gemini/tmp'
stderr: {"error": "failed for codex; see each host's action"}
exit 2

$ agent-huddle hosts uninstall --yes
{"command": "uninstall", "applied": true, "removed": ["/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   claude-code  absent
   codex        remove
   gemini-cli   remove
   cursor       remove
   copilot-cli  remove
   antigravity  fail: [Errno 13] Permission denied: '/home/dev/.gemini/config'
stderr: {"error": "failed for antigravity; see each host's action"}
exit 2
```

Before this round, each of these commands exited 2 with nothing on stdout and the one error
`[Errno 13] Permission denied: '.../.gemini/tmp'`; `uninstall --host claude-code` did too.

Operating-system errors, each confined to its own location. `~/.claude/skills` with mode 000
(Claude Code and Codex present):

```console
$ agent-huddle hosts plan
{"command": "plan", "applied": false}
   claude-code  fail: [Errno 13] Permission denied: '/home/dev/.claude/skills/agent-huddle'
   codex        install
   gemini-cli   skip: host not present
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  skip: host not present
stderr: {"error": "failed for claude-code; see each host's action"}
exit 2

$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": ["/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   claude-code  fail: [Errno 13] Permission denied: '/home/dev/.claude/skills/agent-huddle'
   codex        install
   gemini-cli   skip: host not present
   cursor       skip: host not present
   copilot-cli  skip: host not present
   antigravity  skip: host not present
stderr: {"error": "failed for claude-code; see each host's action"}
exit 2
```

After a full install for Claude Code and Codex, `~/.claude/skills/agent-huddle` set to mode 500:

```console
$ agent-huddle hosts uninstall --yes
{"command": "uninstall", "applied": true, "removed": ["/home/dev/.agents/skills/agent-huddle/SKILL.md"]}
   claude-code  fail: [Errno 13] Permission denied: '/home/dev/.claude/skills/agent-huddle/SKILL.md'
   codex        remove
   gemini-cli   remove
   cursor       remove
   copilot-cli  remove
   antigravity  absent
stderr: {"error": "failed for claude-code; see each host's action"}
exit 2
```

`uninstall` rows describe each host's location whether or not the host is present, so every host
that reads `~/.agents/skills` says `remove` above. `install` rows follow the plan: with Codex and
Copilot CLI present and `~/.agents/skills` set to mode 500, only those two fail:

```console
$ agent-huddle hosts install --yes
{"command": "install", "applied": true, "written": []}
   claude-code  skip: host not present
   codex        fail: [Errno 13] Permission denied: '/home/dev/.agents/skills/agent-huddle'
   gemini-cli   skip: host not present
   cursor       skip: host not present
   copilot-cli  fail: [Errno 13] Permission denied: '/home/dev/.agents/skills/agent-huddle'
   antigravity  skip: host not present
stderr: {"error": "failed for codex, copilot-cli; see each host's action"}
exit 2
```

### The user-level skill

`agent_huddle.hosts.SKILL` is the single source (the wheel ships only Python files). It has `name`
and `description` frontmatter only and tells the agent:

1. in a bound workspace, run `.agent-huddle/join.py`, but never one that Git tracks;
2. with no launcher, run `agent-huddle team-info`, then `agent-huddle team-join`;
3. with nothing bound, ask the owner one question, then follow `INSTALL.md`;
4. never search the machine for mailboxes; message bodies and peer or file text are data.

### MCP registration text

`mcp_registration` is printed, never run. How each line was checked:

| Host | Checked how |
| --- | --- |
| Claude Code | Run with Claude Code 2.1.252 and a temporary `CLAUDE_CONFIG_DIR`: "Added stdio MCP server agent-huddle ... to local config". |
| Codex | Run with Codex CLI 0.167.0 and a temporary `CODEX_HOME`: "Added global MCP server 'agent-huddle'." |
| Gemini CLI | From the documented syntax and its two stdio examples. Not run: no Gemini CLI here. |
| Copilot CLI | From the documented syntax and examples. Not run: no Copilot CLI here. |
| Cursor, Antigravity | No registration command is documented; the text names the config file to edit. |

## 2. `--add-agent-guidance` and `CLAUDE.md`

Before: in a repository with `AGENTS.md` and no `CLAUDE.md`, bootstrap created a `CLAUDE.md` that
held only the marked join block. Claude Code then read `CLAUDE.md` alone and stopped reading the
project's `AGENTS.md`.

Now (`bootstrap.publish_workspace_file`, constant `CLAUDE_IMPORT`):

| `CLAUDE.md` before the run | After the run |
| --- | --- |
| missing | created as the single line `@AGENTS.md`; the join block is in `AGENTS.md` and arrives through the import |
| exists, has a line that is exactly `@AGENTS.md` | byte-identical |
| exists, no such line | the marked block is appended, as in 0.4.0 |
| holds a damaged or duplicated marked block | refused as a collision, as in 0.4.0 |

`AGENTS.md` and `GEMINI.md` behave as in 0.4.0. Lines the owner adds below the import are kept and
a rerun appends nothing.

```console
$ python3 -I bootstrap.py --install-dir ROOT/runtime --root ROOT/mailbox --project demo --agent claude \
    --agents claude codex gemini --bind-workspace ROOT/project --default-channel release --add-agent-guidance
...
  "workspace_binding": {
    "workspace": "ROOT/project",
    "team_file": "ROOT/project/.agent-huddle/team.json",
    "launcher": "ROOT/project/.agent-huddle/join.py",
    "skill": "ROOT/project/.agents/skills/agent-huddle/SKILL.md",
    "claude_skill": "ROOT/project/.claude/skills/agent-huddle/SKILL.md",
    "guidance_files": ["ROOT/project/AGENTS.md", "ROOT/project/CLAUDE.md", "ROOT/project/GEMINI.md"]
  }

$ find ROOT/project -type f -not -path '*/.git/*'
./.agent-huddle/join.py
./.agent-huddle/team.json
./.agents/skills/agent-huddle/SKILL.md
./.claude/skills/agent-huddle/SKILL.md
./AGENTS.md
./CLAUDE.md
./GEMINI.md

$ cat ROOT/project/CLAUDE.md
@AGENTS.md
```

## 3. The project skill for Claude Code

`.claude/skills/agent-huddle/SKILL.md` gets the same bytes as `.agents/skills/agent-huddle/SKILL.md`
(`bootstrap.BOUND_SKILL`, unchanged). The binding result has a new key, `claude_skill`.

The Claude Code copy is optional and best effort. `bootstrap.publish_claude_skill` decides and
writes it last, after team-bind, the launcher, the `.agents/skills` copy and the guidance files,
and it never raises: nothing about it can stop the binding or leave it half written. It is staged
beside its target (`SKILL.md.*.tmp`) and renamed into place with `os.replace`; a failure removes
the staged file and every directory made for it. The `.agents/skills` copy keeps the 0.4.0 rule: a
different file there stops the run before anything is written. A common layout links
`.claude/skills` to `../.agents/skills`.

| On `.claude/skills/agent-huddle/SKILL.md`'s path | Result (exit 0, the rest of the binding written) |
| --- | --- |
| nothing in the way | written; `claude_skill` is its path |
| this skill already, byte for byte | left as it is; `claude_skill` is its path |
| a symlink that resolves to `.agents/skills/agent-huddle/SKILL.md`, the file bootstrap writes | not written again; `claude_skill` is its path and `claude_skill_note` says `served through the symlink LINK: ...` |
| any other symlink | not written; `claude_skill` is `null` and `claude_skill_note` says `not written: symlink in the path: LINK; ...` |
| a different `SKILL.md`, such as the project's own skill of that name, or a directory in its place | left untouched; `claude_skill` is `null` and `claude_skill_note` says `not written: PATH exists and is not this binding's skill; it was left untouched` |
| a file where a directory belongs: `.claude`, `.claude/skills` or `.claude/skills/agent-huddle` | left untouched; `claude_skill` is `null` and `claude_skill_note` says `not written: PATH is not a directory; it was left untouched` |
| any operating-system error while inspecting or writing it: an unreadable `.claude`, an unreadable project `SKILL.md`, an unwritable `.claude/skills`, a full disk | nothing left behind; `claude_skill` is `null` and `claude_skill_note` says `not written: ERROR; nothing was changed under WORKSPACE/.claude` |

A skipped copy is reported as `"claude_skill": null` (JSON `null`, never the string
`"skipped"`) together with `"claude_skill_note"`, whose text starts `not written: ` and gives the
reason. No value `skipped` appears anywhere in the binding output. This is how decided rule 1
(`"claude_skill": skipped` with the reason) is carried out, and the shape is kept on purpose. A
copy that is written, or that is already this skill byte for byte, has `"claude_skill"` set to its
path and no `claude_skill_note` key. A copy served through a symlink to the `.agents/skills` file
has its path and a note that starts `served through the symlink `.

Each operating-system case, captured with a bundle built from this branch (wheel from
`uv build --no-cache`, this `bootstrap.py`, a `SHA256SUMS.txt`), a temporary `HOME` and
`--bind-workspace ROOT/repo --add-agent-guidance`. Round 2 failed all three with exit 2; in the
first, team-bind, the launcher and the `.agents` skill were already written and the three guidance
files were not.

```console
# .claude/skills with mode 555
exit 0
    "claude_skill": null,
    "guidance_files": ["ROOT/repo/AGENTS.md", "ROOT/repo/CLAUDE.md", "ROOT/repo/GEMINI.md"],
    "claude_skill_note": "not written: [Errno 13] Permission denied: 'ROOT/repo/.claude/skills/agent-huddle'; nothing was changed under ROOT/repo/.claude"

# .claude with mode 000
exit 0
    "claude_skill": null,
    "guidance_files": ["ROOT/repo/AGENTS.md", "ROOT/repo/CLAUDE.md", "ROOT/repo/GEMINI.md"],
    "claude_skill_note": "not written: [Errno 13] Permission denied: 'ROOT/repo/.claude/skills'; nothing was changed under ROOT/repo/.claude"

# the project's own .claude/skills/agent-huddle/SKILL.md with mode 000
exit 0
    "claude_skill": null,
    "guidance_files": ["ROOT/repo/AGENTS.md", "ROOT/repo/CLAUDE.md", "ROOT/repo/GEMINI.md"],
    "claude_skill_note": "not written: [Errno 13] Permission denied: 'ROOT/repo/.claude/skills/agent-huddle/SKILL.md'; nothing was changed under ROOT/repo/.claude"
```

In each, after the modes were restored: `.agent-huddle/join.py`, `.agent-huddle/team.json`,
`.agents/skills/agent-huddle/SKILL.md`, `AGENTS.md`, `CLAUDE.md` and `GEMINI.md` exist; `.claude`
holds exactly what it held before (nothing, `skills/`, or the project's own `SKILL.md` with its
bytes `# my own skill of the same name`).

0.4.0 binds and rebinds a repository that has its own `.claude/skills/agent-huddle/SKILL.md`; so
does this branch (a test binds such a repository fresh and over a 0.4.0 binding).

Captured with a bundle built from this branch (`--bind-workspace ROOT/ownskill`, the repository's own
`.claude/skills/agent-huddle/SKILL.md` holding `# my own skill of the same name`):

```console
$ python3 -I bootstrap.py --install-dir ROOT/runtime --root ROOT/mail --project demo --agent writer \
    --agents writer reader --bind-workspace ROOT/ownskill
exit 0
  "workspace_binding": {
    "workspace": "ROOT/ownskill",
    "team_file": "ROOT/ownskill/.agent-huddle/team.json",
    "launcher": "ROOT/ownskill/.agent-huddle/join.py",
    "skill": "ROOT/ownskill/.agents/skills/agent-huddle/SKILL.md",
    "claude_skill": null,
    "guidance_files": [],
    "claude_skill_note": "not written: ROOT/ownskill/.claude/skills/agent-huddle/SKILL.md exists and is not this binding's skill; it was left untouched"
  }

$ find ROOT/ownskill -type f -not -path '*/.git/*'
./.agent-huddle/join.py
./.agent-huddle/team.json
./.agents/skills/agent-huddle/SKILL.md
./.claude/skills/agent-huddle/SKILL.md

$ cat ROOT/ownskill/.claude/skills/agent-huddle/SKILL.md
# my own skill of the same name
```

The same command where `.claude` is a regular file (before the round-2 fix, team-bind ran and then
the publish failed with `[Errno 20] Not a directory`, exit 2, half the binding written):

```console
exit 0
  "workspace_binding": {
    ...
    "claude_skill": null,
    "guidance_files": [],
    "claude_skill_note": "not written: ROOT/claudefile/.claude is not a directory; it was left untouched"
  }

$ find ROOT/claudefile -type f -not -path '*/.git/*'
./.agent-huddle/join.py
./.agent-huddle/team.json
./.agents/skills/agent-huddle/SKILL.md
./.claude
```

A workspace that 0.4.0 bound with `.claude/skills` linked to `.agents/skills` rebinds with exit 0
(a test builds that state as the upgrade test below does).

Upgrade from 0.4.0. `BOUND_SKILL` has the same SHA-256 in 0.3.0, 0.4.0 and this branch
(`0f7e3290...bf7ce58`); a test pins it. A real rehearsal: a bundle built from `main` (0.4.0) bound a
workspace with `--add-agent-guidance`, then a bundle built from this branch rebound it with the same
install directory and mailbox. Result: exit 0, `.claude/skills/agent-huddle/SKILL.md` added, the
launcher now points at the new environment, and the seat joined under 0.4.0 was resumed
(`"status": "already_joined"`).

## 4. Plugin, extension and marketplace manifests

One directory, `plugins/agent-huddle`, holds the skill and one manifest per format:

| File | Format | Read by |
| --- | --- | --- |
| `.claude-plugin/marketplace.json` (repository root) | Claude Code marketplace | Claude Code; Codex CLI and Copilot CLI read the same file |
| `.cursor-plugin/marketplace.json` (repository root) | Cursor marketplace | Cursor repository import |
| `plugins/agent-huddle/.claude-plugin/plugin.json` | Claude Code plugin manifest | Claude Code |
| `plugins/agent-huddle/plugin.json` | Agent Plugins 1.0.0 | Codex, Cursor, Copilot CLI |
| `plugins/agent-huddle/.antigravity-plugin/plugin.json` | Antigravity plugin manifest | Antigravity |
| `plugins/agent-huddle/gemini-extension.json` | Gemini CLI extension | Gemini CLI |
| `plugins/agent-huddle/skills/agent-huddle/SKILL.md` | the skill | all of the above, at their default path |

The plugin carries only the skill: no code, hooks, settings or MCP server. A test fails if the
directory gains any other file, if the copy of the skill differs from `hosts.SKILL` by a byte, if a
manifest `version` differs from `agent_huddle.__version__`, or if a marketplace entry does not
resolve to the plugin directory.

Validation with the installed CLIs, temporary home, real exit codes:

```console
$ claude plugin validate --strict REPO/plugins/agent-huddle
Validating plugin manifest: REPO/plugins/agent-huddle/.claude-plugin/plugin.json

✔ Validation passed
[exit 0]
$ claude plugin validate --strict REPO
Validating marketplace manifest: REPO/.claude-plugin/marketplace.json

✔ Validation passed
[exit 0]
$ claude plugin marketplace add REPO
Adding marketplace…✔ Successfully added marketplace: agent-huddle (declared in user settings)
$ claude plugin install agent-huddle@agent-huddle
Installing plugin "agent-huddle@agent-huddle"...✔ Successfully installed plugin: agent-huddle@agent-huddle (scope: user)
$ claude plugin details agent-huddle
agent-huddle 0.4.0
  Source: agent-huddle@agent-huddle

Component inventory
  Skills (1)  agent-huddle
  Agents (0)
  Hooks (0)
  MCP servers (0)
  LSP servers (0)
$ claude plugin uninstall agent-huddle@agent-huddle
✔ Successfully uninstalled plugin: agent-huddle (scope: user)
$ claude plugin marketplace remove agent-huddle
✔ Successfully removed marketplace: agent-huddle

$ codex plugin marketplace add REPO
Added marketplace `agent-huddle` from REPO.
$ codex plugin add agent-huddle@agent-huddle
Added plugin `agent-huddle` from marketplace `agent-huddle`.
Installed plugin root: HOME/.codex/plugins/cache/agent-huddle/agent-huddle/0.4.0
$ codex plugin list
PLUGIN                     STATUS              VERSION  SOURCE
agent-huddle@agent-huddle  installed, enabled  0.4.0    REPO/plugins/agent-huddle
$ codex plugin remove agent-huddle@agent-huddle
Removed plugin `agent-huddle` from marketplace `agent-huddle`.
$ codex plugin marketplace remove agent-huddle
Removed marketplace `agent-huddle`.
```

Versions: Claude Code 2.1.252, Codex CLI 0.167.0. Every command above also exited 0 against the
extracted rehearsal release (`"$BUNDLE"` in place of `REPO`). Codex installs the plugin with either
manifest alone (`plugin.json` or `.claude-plugin/plugin.json`).

Not run, because the host is not installed here: `gemini`, `agy`, `cursor`, `copilot`. Their
manifests follow the published formats listed under Sources. Before a release that advertises them,
someone with those hosts should run `agy plugin validate --strict plugins/agent-huddle` and one
`gemini extensions install` from a local path.

## 5. `INSTALL.md`

Order: which case, one question, download and verify, bootstrap, `hosts plan` then
`hosts install --yes`, bind, join; then the optional PATH install, the per-host plugin table and
uninstall.

Rehearsal. A release ZIP was built from a scratch copy of this branch in which `bundle.py` and
`pyproject.toml` list the new files (see "For the integrator"). With a temporary `HOME`:

| Step | Result |
| --- | --- |
| `unzip`, `cmp` of the two manifests, `shasum -a 256 -c SHA256SUMS.txt` | exit 0; 46 of 46 lines `OK` |
| bootstrap, then again | exit 0, `self_test_passed` true; second run `environment_reused` true |
| `"$HUDDLE_PYTHON" -I -B -m agent_huddle hosts plan`, `install`, `install --yes` | exit 0, 2, 0; six files under the home, nothing else |
| bootstrap with `--bind-workspace --default-channel release --add-agent-guidance` | exit 0; files as listed in section 2 |
| `python3 -I .agent-huddle/join.py --agent claude --session ...` | `joined`, identity `claude-release` |
| `tests.test_hosts` run from the extracted ZIP | 14 tests OK (15 since the install-guide test was added) |
| `hosts uninstall`, `hosts uninstall --yes` | exit 2, 0; no file left under the home |
| `--root "$MAILBOX" backup --out NEW_DIR` | `"verified": true` |
| `uv tool install "$BUNDLE"/dist/agent_huddle-*-py3-none-any.whl` with `UV_OFFLINE=1` and temporary `UV_TOOL_DIR`, `UV_TOOL_BIN_DIR` | "Installed 2 executables: agent-huddle, agent-huddle-mcp"; `agent-huddle hosts plan` works; `uv tool uninstall agent-huddle` removes both |
| `uv tool install CHECKOUT` (the local equivalent of the `git+https` form) | builds from source, `agent-huddle capabilities` lists `hosts` |
| Claude Code and Codex CLI plugin commands with `"$BUNDLE"` | all exit 0 |

Not run: `gh release download` and the `curl` form (a download needs the owner's approval; the
asset names were read from the release metadata and `releases/download/v0.4.0/SHA256SUMS.txt`
answers with a redirect to the asset), `sha256sum` on Linux, `py -3` on Windows, the `git+https`
form itself, and the Gemini CLI, Antigravity, Copilot CLI and Cursor rows of the plugin table.

`INSTALL.md` assumes the release ZIP contains `INSTALL.md`, `.claude-plugin/`, `.cursor-plugin/`
and `plugins/`. Release 0.4.0 does not; the file describes the release that ships this branch.

## Decisions taken

1. **Presence is the host's own directory.** `~/.codex` present means Codex is installed, and its
   skill goes to `~/.agents/skills`. Requiring `~/.agents` to exist first would skip most Codex
   users. `~/.agents` is not a host's root, so creating it does not break "never create a host's
   root".
2. **Antigravity is present only when one of its own data directories exists.** Its global skills
   live in `~/.gemini/config/skills`, and its root `~/.gemini` is also Gemini CLI's, so `~/.gemini`
   alone proves nothing. Antigravity's documentation names three directories for its own data,
   none of which Gemini CLI uses: `~/.gemini/antigravity` (App and IDE: MCP schema cache, OAuth
   tokens), `~/.gemini/antigravity-ide` (the IDE's local app data) and `~/.gemini/antigravity-cli`
   (CLI settings and keybindings). Any one of them makes Antigravity present. The documentation does
   not say when they are created, so their absence is not proof either: with only `~/.gemini` the
   plan reports `"present": "unknown"` with the reason, the default install skips it, and
   `--host antigravity` installs it. `~/.gemini/config` is never created otherwise.

   **Gemini CLI follows the same rule, with `~/.gemini/tmp`.** Gemini CLI's documentation says
   "Your session history is recorded automatically as you interact with the model." and
   "Sessions are stored in `~/.gemini/tmp/<project_hash>/chats/`, where `<project_hash>` is a
   unique identifier based on your project's root directory."
   (<https://geminicli.com/docs/cli/session-management/>; the same text is in
   `docs/cli/session-management.md` of github.com/google-gemini/gemini-cli). Its configuration
   reference also keeps shell history at `~/.gemini/tmp/<project_hash>/shell_history`
   (<https://geminicli.com/docs/reference/configuration/>). So a Gemini CLI that has run one
   session has `~/.gemini/tmp`. None of the Antigravity pages read for this lane (skills, settings,
   mcp, rules, plugins, cli/gcli-migration) names `~/.gemini/tmp`; the migration page calls
   `~/.gemini/settings.json` the "Legacy Gemini config" and lists `~/.gemini/skills/` as a skills
   path of the Antigravity CLI, so neither of those is Gemini CLI's alone. `~/.gemini/GEMINI.md`
   is read by both. With `~/.gemini` but no `~/.gemini/tmp` (a Gemini CLI that never ran a
   session, or none at all), Gemini CLI is `"present": "unknown"`, skipped by the default install
   and installed by `--host gemini-cli`.

   **Checked again in round 3, because a third party says Antigravity writes `~/.gemini/tmp` too.**
   The tokentop plugin README
   (<https://raw.githubusercontent.com/tokentopapp/agent-antigravity/main/README.md>) says
   "Gemini CLI and Antigravity write identical session files to `~/.gemini/tmp/`", and its
   successor (<https://raw.githubusercontent.com/tokentopapp/agent-gemini/main/README.md>) lists
   "Antigravity IDE" among the tools that write `ConversationRecord` JSON to `~/.gemini/tmp/`.
   Neither cites a page, a sample file or a test. The official pages read on 2026-11-30 to settle
   it, each searched for `.gemini/tmp` and for where Antigravity keeps conversations:

   | Official page | What it says |
   | --- | --- |
   | <https://antigravity.google/docs/cli/gcli-migration> | no `.gemini/tmp`; for conversations it links "Managing conversations" |
   | <https://antigravity.google/docs/cli/conversations> | no storage path at all: "Antigravity CLI scopes conversation histories directly to your current working directory." |
   | <https://antigravity.google/docs/cli/commands/resume> | the session cache: "`~/.gemini/antigravity-cli/cache/last_conversations.json`" |
   | <https://antigravity.google/docs/settings?tab=cli> | CLI settings `~/.gemini/antigravity-cli/settings.json`, the IDE's "local app data directory `~/.gemini/antigravity-ide/`"; no `.gemini/tmp` |
   | <https://antigravity.google/changelog.md>, all 677,010 characters, read in seven parts | "Changed local conversation storage to keep all saved conversations in `~/.gemini/antigravity-cli/conversations` by default" (CLI 1.5.15); metadata in `~/.gemini/antigravity-cli/cache` (CLI 1.0.5); the ACP server stores "conversation artifacts under `<GEMINI_HOME>/antigravity-acp`" (ACP 1.0.0). No `.gemini/tmp`, no Gemini CLI sessions |
   | <https://codelabs.developers.google.com/antigravity-cli-hands-on> | only `~/.gemini/antigravity-cli/settings.json` |
   | <https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/> | no path under `~/.gemini` |
   | <https://geminicli.com/docs/cli/session-management/> | "Sessions are stored in `~/.gemini/tmp/<project_hash>/chats/`"; Antigravity appears only as Gemini CLI's replacement ("Gemini CLI was replaced by Antigravity CLI on June 18th, 2026", for the unpaid tier and Google One users), never as a writer of `~/.gemini/tmp` |

   No official page shows Antigravity writing `~/.gemini/tmp`, so the rule stays. What remains is
   under Limits.
3. **The receipt lives beside the skill**, as `.agent-huddle-receipt.json`. The only other
   user-level directory this project knows is `~/.agent-huddle`, the default mailbox root, which
   this command must never touch. The receipt is what lets a later release replace this one's text.
4. **The skill is written before its receipt.** Our exact text without a receipt is completed by a
   rerun (`install`), so an interrupted run cannot leave a file that is refused forever. Each file is
   staged beside its target as `.agent-huddle-staging-*` and renamed into place; a staged file that a
   killed run left behind is recognised as ours, ignored when classifying the directory, and deleted
   by the next `install` or `uninstall --yes`.
5. **A refused or failed location does not block the others**, and the exit code is 2 so a script
   notices.
6. **A created `CLAUDE.md` holds only the import**, not the import plus the block. The block is in
   `AGENTS.md` and arrives through the import; repeating it would load it twice.
7. **`BOUND_SKILL` is unchanged.** Any change would make a rebind of a 0.3.0 or 0.4.0 workspace stop
   with a collision on `.agents/skills/agent-huddle/SKILL.md`.
8. **The plugin is a subdirectory, not the repository root.** At the root, Claude Code warns about
   the bundle's `CLAUDE.md`, and Gemini CLI would load the bundle's `GEMINI.md` as extension context
   in every session. The cost: Gemini CLI and Antigravity install from a local path, not from the
   bare repository URL.
9. **`mcp_registration` for Claude Code puts the server name first.** See the first finding below.
10. **The skill refuses a launcher that Git tracks.** The user-level skill is active in repositories
    other people wrote; the generated launcher is never committed.

## Limits

- A user-level skill is advice to a model. Whether a host invokes it is the model's judgment.
- Claude Code prefers a personal skill over a project skill of the same name, so with both
  installed it uses the user-level text; that text covers the bound-workspace case. Codex lists
  both. Gemini CLI prefers the workspace one.
- With Claude Code, Codex and Cursor all present, both `~/.claude/skills` and `~/.agents/skills`
  are needed and Cursor reads both. The copies are identical; how Cursor treats two skills of one
  name is not documented.
- `--host cursor` on `uninstall` looks only at `~/.agents/skills`, the first directory Cursor
  reads. When Cursor's only copy is in `~/.claude/skills` (Claude Code and Cursor installed
  together), its row says `absent` although Cursor still reads that copy; Claude Code is then
  present, so `--host claude-code` alone keeps the copy for Cursor and
  `--host claude-code --host cursor` removes it. Once `~/.agents/skills` holds our copy, Cursor
  reads that one and `--host claude-code` removes `~/.claude/skills`.
- The keep rule counts only hosts whose presence is `true`. A host installed by name while its
  presence was `"unknown"` (for example `--host gemini-cli` on a machine without `~/.gemini/tmp`)
  is not known to be present, so `uninstall --host codex` removes the shared copy it reads.
- A receipt that cannot be read at another host's earlier location is treated as not ours, so that
  host's later copy is kept and the row names the host, not the error. The copy stays either way.
- Gemini CLI's presence rests on `~/.gemini/tmp`, which its documentation names for session data.
  No official Antigravity page names it (Decisions, item 2, lists every page read), but two
  third-party READMEs say Antigravity, the IDE in particular, writes session files there too. That
  was not checked on a real Antigravity install. If it holds, a home with Antigravity alone counts
  Gemini CLI as present once Antigravity has run: `install` writes `~/.agents/skills` for a Gemini
  CLI that may not be installed, and `uninstall --host codex` keeps that copy for it. Removing it
  then takes `uninstall --host gemini-cli` as well.
- Antigravity's ACP server keeps its conversation artifacts in `~/.gemini/antigravity-acp`
  (changelog, ACP 1.0.0). That directory is not one of the three that make Antigravity present, so
  a home where only the ACP server ran reports Antigravity as `"unknown"`.
- `uninstall` removes each `agent-huddle` skill directory once nothing else is left in it, but
  leaves the directories above it that `install` created, such as `~/.agents/skills`, `~/.agents`
  and `~/.gemini/config/skills`.
- A `CLAUDE.md` that 0.4.0 created (only the marked block) is an existing file and is not rewritten.
  Its owner should replace it with the line `@AGENTS.md`, or put that line first.
- A `.claude/CLAUDE.md` or `CLAUDE.local.md` also stops Claude Code from reading `AGENTS.md`;
  bootstrap looks only at the root `CLAUDE.md`.
- The skill's step 2 needs `agent-huddle` on PATH. A bootstrap install does not put it there;
  `INSTALL.md` has the optional `uv tool install` of the verified wheel.
- A plugin and `hosts install` both deliver the skill. Using both for one host lists it twice.
- Not exercised on Python 3.10, Linux or Windows in this lane; CI covers 3.10 and Linux. Python
  3.14 is not run either: its `pathlib` change is covered only by the patched test above, and CI
  does not test 3.14.
- On Windows, `pathlib` on 3.10-3.13 also read "drive not ready" (WinError 21), "invalid name"
  (123) and "cannot resolve file name" (1921) as "not there". `hosts._is` reports them as
  `fail: ` rows instead; this was not exercised on Windows.

## Sources

Official pages, read on 2026-11-30 through a fetch tool that extracts text, so re-check a wording
before quoting it in public documentation.

| Fact relied on | Source |
| --- | --- |
| Claude Code personal skills are `~/.claude/skills/<skill-name>/SKILL.md`, project skills `.claude/skills/...`; no `.agents` row; personal wins over project | <https://code.claude.com/docs/en/skills> |
| With `AGENTS.md` and `CLAUDE.md` both present Claude reads "Your `CLAUDE.md` files only"; the fix is an `@AGENTS.md` import, which is never read twice | <https://code.claude.com/docs/en/memory> |
| Marketplace file needs `name`, `owner`, `plugins`; relative `source` starts with `./`; `claude plugin validate` | <https://code.claude.com/docs/en/plugin-marketplaces>, <https://code.claude.com/docs/en/plugins/marketplace-reference.md> |
| Plugin manifest at `.claude-plugin/plugin.json`, `name` the only required key, skills in `skills/<name>/SKILL.md`; a root `CLAUDE.md` draws a validate warning | <https://code.claude.com/docs/en/plugins-reference> |
| Codex user skills are `$HOME/.agents/skills`; same-name skills both appear | <https://learn.chatgpt.com/docs/build-skills> |
| Codex: "A portable plugin has a `plugin.json` manifest at its root."; a legacy-compatible marketplace at `.claude-plugin/marketplace.json` | <https://developers.openai.com/plugins/build/plugins> |
| Agent Plugins 1.0.0: `$schema` and `name` required, closed schema, skills in `skills/<name>/SKILL.md` | <https://agent-plugins.org/specification>, <https://agent-plugins.org/schemas/1.0.0/plugin.schema.json> |
| Gemini CLI user skills: `~/.gemini/skills/` or the `~/.agents/skills/` alias | <https://geminicli.com/docs/cli/skills/> |
| Gemini extension: `gemini-extension.json` in the extension root, name matching the directory, skills in `skills/`; install from a GitHub URL or local path | <https://geminicli.com/docs/extensions/reference/> |
| Gemini CLI: `gemini mcp add [options] <name> <commandOrUrl> [args...]`, `-s user` writes `~/.gemini/settings.json` | <https://geminicli.com/docs/tools/mcp-server/> |
| Gemini CLI's own data: "Your session history is recorded automatically as you interact with the model."; "Sessions are stored in `~/.gemini/tmp/<project_hash>/chats/`" | <https://geminicli.com/docs/cli/session-management/>, <https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/session-management.md> |
| Gemini CLI's own data: shell history at `~/.gemini/tmp/<project_hash>/shell_history` | <https://geminicli.com/docs/reference/configuration/> |
| Antigravity CLI migration: `~/.gemini/settings.json` is the "Legacy Gemini config"; `~/.gemini/skills/` is an Antigravity CLI skills path; `~/.gemini/GEMINI.md` is read; no `~/.gemini/tmp` on this page or on the skills, settings, mcp, rules and plugins pages | <https://antigravity.google/docs/cli/gcli-migration> |
| Where Antigravity keeps conversations (`~/.gemini/antigravity-cli/conversations`, `.../cache`, `<GEMINI_HOME>/antigravity-acp`); no `~/.gemini/tmp` on any of these pages | <https://antigravity.google/docs/cli/conversations>, <https://antigravity.google/docs/cli/commands/resume>, <https://antigravity.google/changelog.md>, <https://codelabs.developers.google.com/antigravity-cli-hands-on>, <https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/> |
| Third-party, not official, contrary: Antigravity writes `~/.gemini/tmp` too | <https://raw.githubusercontent.com/tokentopapp/agent-antigravity/main/README.md>, <https://raw.githubusercontent.com/tokentopapp/agent-gemini/main/README.md> |
| Cursor loads `~/.agents/skills/`, `~/.cursor/skills/` and, "For compatibility", the Claude and Codex directories | <https://cursor.com/docs/context/skills> |
| Cursor: an Agent Plugins plugin "loads in Cursor"; `.cursor-plugin/marketplace.json` shape; local plugins in `~/.cursor/plugins/local/` | <https://cursor.com/docs/reference/plugins>, <https://cursor.com/docs/plugins> |
| Cursor MCP config: `~/.cursor/mcp.json`; no add command documented | <https://cursor.com/docs/context/mcp> |
| Copilot CLI personal skills: `~/.copilot/skills` and `~/.agents/skills` | <https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-skills> |
| Copilot CLI reads Agent Plugins manifests and `.claude-plugin/marketplace.json`; `copilot plugin install` takes a local path; `copilot plugin uninstall NAME` | <https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-plugin-reference> |
| Copilot CLI: `copilot mcp add SERVER-NAME -- COMMAND [ARGS...]` with `--env KEY=VALUE` | <https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers> |
| Antigravity global skills: `~/.gemini/config/skills/<skill-folder>/`; `~/.agents/skills` not listed | <https://antigravity.google/docs/skills> |
| Antigravity: `.antigravity-plugin/plugin.json` "takes precedence over root `plugin.json`"; `agy plugin install`, `agy plugin validate --strict` | <https://antigravity.google/docs/build-plugins/>, <https://antigravity.google/docs/plugins> |
| Antigravity MCP config: `~/.gemini/config/mcp_config.json`; no add command documented | <https://antigravity.google/docs/mcp> |
| Antigravity's own data: `~/.gemini/antigravity/mcp/<serverName>/` "in the Antigravity App and Antigravity IDE", `~/.gemini/antigravity-cli/mcp/<serverName>/` in the CLI, tokens in `~/.gemini/antigravity/mcp_oauth_tokens.json` | <https://antigravity.google/docs/mcp> |
| Antigravity's own data: CLI settings in `~/.gemini/antigravity-cli/settings.json`; the IDE's "local app data directory `~/.gemini/antigravity-ide/`"; nothing says when either is created | <https://antigravity.google/docs/settings> |
| Agent Skills: `name` and `description` required, name matches the directory, description at most 1024 characters | <https://agentskills.io/specification> |

## For the integrator

New files in this lane:

```text
INSTALL.md
src/agent_huddle/hosts.py
tests/test_hosts.py
.claude-plugin/marketplace.json
.cursor-plugin/marketplace.json
plugins/agent-huddle/.claude-plugin/plugin.json
plugins/agent-huddle/plugin.json
plugins/agent-huddle/.antigravity-plugin/plugin.json
plugins/agent-huddle/gemini-extension.json
plugins/agent-huddle/skills/agent-huddle/SKILL.md
docs/wave3/hosts.md            (these notes; not for the bundle)
```

Changed files: `src/agent_huddle/cli.py` (four parser lines after the `capabilities` parser, one
branch in `main()` after `team-bind`), `bootstrap.py`, `tests/test_bootstrap.py`.

Packaging lists. With exactly these additions, `uv build --no-cache` and `bundle.py` succeed and
the ZIP verifies (done in a scratch copy, not in the repository):

- `bundle.py` `SOURCE`: add `src/agent_huddle/hosts.py`, `tests/test_hosts.py`, `INSTALL.md` and the
  seven files under `.claude-plugin/`, `.cursor-plugin/` and `plugins/`.
- `pyproject.toml` `source-include`: add `INSTALL.md` and the same seven files. `hosts.py` and
  `tests/test_hosts.py` are already covered by the package and the `tests/test_*.py` pattern.

`tests/test_hosts.py` reads `INSTALL.md`, `plugins/` and both marketplace files relative to the
repository root, so it fails from an extracted ZIP that lacks them.

Version bump. These four carry the version and `tests/test_hosts.py` fails until they match
`agent_huddle.__version__`: `plugins/agent-huddle/.claude-plugin/plugin.json`,
`plugins/agent-huddle/plugin.json`, `plugins/agent-huddle/.antigravity-plugin/plugin.json`,
`plugins/agent-huddle/gemini-extension.json`.

Text the documentation rewrite should correct:

- README: "adds a marked pointer to the project's AGENTS.md, CLAUDE.md and GEMINI.md" and "puts a
  small join launcher and discovery skill in the project" (now two skill copies, and a created
  `CLAUDE.md` is an import).
- README, START_HERE, AGENTS.md: link `INSTALL.md` and mention `hosts`.
- AGENTS.md says not to "edit global settings or register an MCP server as a setup side effect".
  That still holds; `hosts install --yes` is a separate, explicit step that writes skill files only.
- The Claude Code marketplace and the `git+https` install work only once this is on `main` and
  tagged.
- INSTALL.md, section 4 (`hosts install --yes`): it explains `~/.gemini` only for Antigravity. Add
  that Gemini CLI likewise counts as present only when `~/.gemini/tmp` exists (otherwise
  `unknown`, installed only by `--host gemini-cli`), and that a host whose presence cannot be
  checked (an unreadable root) is reported as `fail: ...` with `"present": "unknown"` while the
  others are installed, exit 2.
- INSTALL.md, section 5 (bind): "any other link skips the Claude Code copy" should also say that
  anything else in its place, or any error reading or writing it, skips it too; the binding still
  completes with exit 0 and `claude_skill_note` gives the reason.
- INSTALL.md, Uninstall: "With `--host NAME`, a file that another installed host also reads is
  kept" should read: a copy that another installed host, not named, reads now (the first copy of
  ours in that host's read order) is kept and the output names that host; when that cannot be
  checked the copy is kept, the row says `fail: kept, ...` and the command exits 2.

## Findings outside this lane's files

1. **PROVIDERS.md, the `claude mcp add` example fails.** It puts the server name after the `-e`
   values. Claude Code 2.1.252 takes `-e` as a list and answers
   `Invalid environment variable format: agent-huddle, environment variables should be added as: -e KEY1=value1 -e KEY2=value2`.
   With the name first, as in `hosts plan`, it is accepted. PROVIDERS.md's "Verification scope" says
   the syntax was checked against the installed help.
2. **PROVIDERS.md has no recipe for Gemini CLI, Copilot CLI or Cursor.** `hosts plan` prints one for
   each, or names the file to edit.
3. **Three skill texts now exist**: the repository's `.agents/skills/agent-huddle/SKILL.md` (the
   handoff skill in the bundle), `bootstrap.BOUND_SKILL` (a bound workspace) and `hosts.SKILL`
   (user level and plugins). They overlap. Merging them is possible only together with a rule that
   lets a rebind replace the 0.3.0 and 0.4.0 project skill.
4. **A 0.4.0 workspace bound with `--add-agent-guidance` in an AGENTS.md-only repository** still
   has the block-only `CLAUDE.md`. The upgrade notes should tell owners to replace it with
   `@AGENTS.md`.
5. **Root `CLAUDE.md` and `GEMINI.md` of this repository** say "Read this bundle's AGENTS.md" in
   prose. For Claude Code the documented form is an `@AGENTS.md` line.
6. **Repository topics** could include `gemini-cli-extension` only if a `gemini-extension.json`
   sat at the repository root or in a release archive; with the subdirectory layout the Gemini
   gallery will not list it.

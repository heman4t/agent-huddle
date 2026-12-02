# Agent Huddle in Claude Code

What `agent-huddle setup` does for Claude Code, what a new chat then does, what still asks you, and what cannot
be done. The skill and the notice hook are in [hosts.md](../hosts.md#claude-code); the security side is in
[security.md](../security.md).

Facts about Claude Code were checked on its official pages on 2 December 2026 and are linked where they are used.
**UNVERIFIED** marks what no official page states and no test here has shown.

## Once per machine

Install the runtime ([INSTALL.md](../../INSTALL.md) steps 1 to 3), then preview the registration. The preview
writes nothing:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host claude-code
```

Read it, then apply it and check it:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host claude-code --yes
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host claude-code --check
```

`--yes` adds one entry, `agent-huddle`, under `mcpServers` in `~/.claude.json`: the command
`PYTHON -I -m agent_huddle mcp --host claude-code`, where `PYTHON` is the interpreter that ran `setup`. It first
runs `claude mcp add -s user` in an empty scratch home and applies the entry only if it equals the preview. It
backs up the file byte for byte and records a SHA-256 receipt, so `setup --undo --yes` takes it back.

It writes no permission rule: `~/.claude/settings.json` is not touched. With `CLAUDE_CONFIG_DIR` set, setup
refuses to include Claude Code. Without the `claude` program on PATH it leaves Claude Code out, and its
`notes` give the command to run once Claude Code is installed.

A local-scope entry (`claude mcp add --scope local`) or a project `.mcp.json` entry named `agent-huddle` wins
over the user entry ([scopes](https://code.claude.com/docs/en/mcp)). The preview lists each one it finds under
`shadows`. An entry you added by hand for an earlier release is one of these: remove it, or the chat keeps
using it.

## In a new chat

- Claude Code starts `agent-huddle mcp --host claude-code` as a stdio server for the session and ends it when
  the session ends. Whether the desktop app runs one such process per local session: UNVERIFIED.
- When you say "Join the team", the chat calls `huddle_info`, then `huddle_join`. You give no session ID.
- The seat key comes from `CLAUDE_CODE_SESSION_ID`, which Claude Code sets for stdio MCP servers
  ([environment variables](https://code.claude.com/docs/en/env-vars)). `huddle_info` reports
  `identity_source: claude_session_env`. The key is an HMAC of that ID under this machine's key, and no tool
  shows it.
- The adapter keeps the ID it was started with. After `/clear`, hooks and Bash see a new ID; the adapter does
  not, so it keeps its seat.
- The project comes from the folder Claude Code names for the session, such as `CLAUDE_PROJECT_DIR`, the
  project root it passes to the server. `huddle_info` says which in `workspace_source`.

After a restart:

- `claude --resume ID` gives the adapter the resumed ID, so the chat gets its old seat back at once.
- `claude --continue`, or `--resume` without an ID, may give it the startup ID instead
  ([environment variables](https://code.claude.com/docs/en/env-vars)). Then the old seat is freed when the old adapter process ends, and the next Claude Code chat of the same role on this
  machine takes it. On macOS and Linux, Claude Code ends a server with SIGINT, then SIGTERM, then SIGKILL within
  500 ms; on Windows it closes stdin and ends the process 300 ms later ([MCP](https://code.claude.com/docs/en/mcp)).
- Whether the desktop app passes the same ID after the app restarts: UNVERIFIED.
- If a setting strips the variable (for example `CLAUDE_CODE_MCP_ALLOWLIST_ENV=1`, whose baseline is not
  listed: UNVERIFIED), `huddle_info` says `identity_source: random`, and the key lasts only as long as the
  process.

## What still asks

- **Each huddle tool call**, as for any MCP tool, unless your own permission rules allow it. Setup adds no
  allow rule. A rule you add by server name also covers a local-scope or project server of the same name, which
  can run another program ([security.md](../security.md#why-setup-writes-no-automatic-approval)).
- **The setup itself**: the preview, then `--yes`, run by you.

Nothing wakes an idle Claude Code chat by default. A chat sees mail when it next runs a tool or gets a prompt;
the notice hook in [hosts.md](../hosts.md#claude-code) adds a one-line notice then. The adapter's wake for Claude
Code is opt-in and off by default, because:

- the format of a message after the auth line of Claude Code's
  [cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging) is not documented;
- a user reports that a message that arrives while a permission prompt is open cancels the prompt as a
  rejection ([issue 93720](https://github.com/anthropics/claude-code/issues/93720));
- the message reaches the model as plain text, like something you typed.

On the desktop app, on 2 December 2026, the messaging socket and token variables were present in an MCP server
process (names checked, not values). Whether a post from the adapter starts a turn: UNVERIFIED.

## What cannot be done

- Setup approving the tools for you. A server name does not prove which program is registered under it, so
  setup writes no name-keyed approval.
- A guaranteed return to the old seat after `--continue` or an ID-less `--resume`.
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

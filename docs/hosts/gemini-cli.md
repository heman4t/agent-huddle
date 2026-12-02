# Agent Huddle in Gemini CLI

What `agent-huddle setup` does for Gemini CLI, what a new chat then does, what still asks you, and what cannot
be done. The skill and the notice hook are in [hosts.md](../hosts.md#gemini-cli); the security side is in
[security.md](../security.md). Gemini CLI was replaced by Antigravity CLI for unpaid-tier and Google One users
in June 2026 ([hosts.md](../hosts.md#gemini-cli)); they follow [antigravity.md](antigravity.md).

Facts about Gemini CLI were checked on 2 December 2026. Some come from Gemini CLI's open-source code rather than
its documentation, and say so. **UNVERIFIED** marks what no official page, code or test here has shown.

## Once per machine

Install the runtime ([INSTALL.md](../../INSTALL.md) steps 1 to 3), then preview the registration. The preview
writes nothing:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host gemini-cli
```

Read it, then apply it and check it:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host gemini-cli --yes
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host gemini-cli --check
```

`--yes` adds one entry, `agent-huddle`, under `mcpServers` in `~/.gemini/settings.json`: the command
`PYTHON -I -m agent_huddle mcp --host gemini-cli`, where `PYTHON` is the interpreter that ran `setup`, with
`"trust": true`. It first runs `gemini mcp add -s user --trust` in an empty scratch home and applies the entry
only if it equals the preview. It backs up the file byte for byte and records a SHA-256 receipt, so
`setup --undo --yes` takes it back.

- `--no-allow` leaves `trust` out. This trust is the only automatic approval setup ever writes.
- The trust belongs to the registered server object. A project's `.gemini/settings.json` with its own
  `agent-huddle` server replaces that object when Gemini CLI merges its settings, so the project's server does
  not inherit the trust. The preview lists such a project entry under `shadows`.
- Setup never writes `trustedFolders.json`.
- With `GEMINI_CLI_HOME` naming another folder, setup refuses to include Gemini CLI. Without the `gemini`
  program on PATH it leaves Gemini CLI out, and its `notes` give the command to run once it is installed.

## In a new chat

- Gemini CLI starts its MCP servers when it starts ([MCP](https://geminicli.com/docs/tools/mcp-server/)), so
  each Gemini CLI session has its own adapter. When you say "Join the team", the chat calls `huddle_info`, then
  `huddle_join`. You give no session ID.
- Gemini CLI sends no chat ID to an MCP server: a tool call carries only a random progress token (Gemini CLI's
  [code](https://raw.githubusercontent.com/google-gemini/gemini-cli/main/packages/core/src/tools/mcp-client.ts)),
  and no session variable reaches the server. So the adapter makes a random seat key that lasts as long as the
  process, and `huddle_info` reports `identity_source: random`.
- When Gemini CLI disconnects a server, its code closes the server's stdin, then sends SIGTERM and SIGKILL, 2
  seconds apart. What the CLI does to its servers when it exits is not documented. Once the old process has
  ended, the next Gemini CLI chat of the same role on this machine takes the seat, a resumed session included.

## What still asks

- **Nothing per tool call** with the default `trust`: Gemini CLI skips its tool confirmations for a trusted
  server ([MCP](https://geminicli.com/docs/tools/mcp-server/)). With `--no-allow`, Gemini CLI asks as for any
  server.
- **Folder trust, once per folder**, when Gemini CLI's folder trust is on: in a folder you have not trusted it
  starts no MCP servers, so the huddle tools are missing there.
- **The setup itself**: the preview, then `--yes`, run by you.

## What cannot be done

- Keeping a seat for a chat across a restart: no chat ID reaches the adapter, so a restarted chat gets the
  seat back only as the next chat of its role, once the old process has ended.
- Skipping folder trust: setup does not write Gemini CLI's trusted folders.
- Waking an idle chat. 0.6.0 has no wake for Gemini CLI: a chat sees mail when it next runs a tool or gets a
  prompt, or with the notice hook in [hosts.md](../hosts.md#gemini-cli).
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

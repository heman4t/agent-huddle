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
- Gemini CLI initializes the stdio server environment with `GEMINI_CLI=1`. That value identifies the host.
  Its MCP tool call carries a fresh progress token per call. Huddle uses a random key for the lifetime of the
  adapter process and reports `identity_source: random`.
  [Gemini CLI host marker](https://github.com/google-gemini/gemini-cli/blob/d2d10b90a3213704c77c31b58cbb5669cfdadecd/packages/core/src/services/shellExecutionService.ts#L79-L84) ·
  [Server environment](https://github.com/google-gemini/gemini-cli/blob/d2d10b90a3213704c77c31b58cbb5669cfdadecd/packages/core/src/tools/mcp-client.ts#L2534-L2556) ·
  [Tool-call metadata](https://github.com/google-gemini/gemini-cli/blob/d2d10b90a3213704c77c31b58cbb5669cfdadecd/packages/core/src/tools/mcp-client.ts#L1600-L1616)
- On normal exit, and when handling SIGINT or SIGTERM, Gemini CLI runs cleanup and asks every MCP client to
  disconnect. For a local stdio child, its SDK closes stdin and waits up to two seconds. If the child is still
  running, it sends SIGTERM, waits up to two more seconds, then sends SIGKILL if needed. This sequence was
  verified in upstream source. Shutdown timing in a live Gemini CLI session remains **UNVERIFIED**. Once the
  old adapter exits, the next Gemini CLI chat of the same role on this machine can claim the seat.
  [Gemini CLI cleanup](https://github.com/google-gemini/gemini-cli/blob/d2d10b90a3213704c77c31b58cbb5669cfdadecd/packages/cli/src/utils/cleanup.ts#L130-L196) ·
  [MCP manager shutdown](https://github.com/google-gemini/gemini-cli/blob/d2d10b90a3213704c77c31b58cbb5669cfdadecd/packages/core/src/tools/mcp-client-manager.ts#L659-L677) ·
  [SDK stdio shutdown](https://github.com/modelcontextprotocol/typescript-sdk/blob/3b73021a0a2272c0c04c3917bcdb03398b3ec63f/src/client/stdio.ts#L218-L257)

## What still asks

- **Nothing per tool call** with the default `trust`: Gemini CLI skips its tool confirmations for a trusted
  server ([MCP](https://geminicli.com/docs/tools/mcp-server/)). With `--no-allow`, Gemini CLI asks as for any
  server.
- **Folder trust, once per folder**, when Gemini CLI's folder trust is on: in a folder you have not trusted it
  starts no MCP servers, so the huddle tools are missing there.
- **Host registration.** You can run it yourself or ask a local agent in this chat to preview the changes
  for this app and apply them after you approve.

## What cannot be done

- Keeping a seat for a chat across a restart: no chat ID reaches the adapter, so a restarted chat gets the
  seat back only as the next chat of its role, once the old process has ended.
- Skipping folder trust: setup does not write Gemini CLI's trusted folders.
- The stdio adapter has no native Gemini CLI wake transport. A local CLI-held seat can run the
  [request-only command](../hosts.md#waiting-for-a-background-command-to-finish) when its host can
  route that command's completion to the originating chat. In other environments, check the inbox on
  the next turn or use the [notice hook](../hosts.md#gemini-cli).
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

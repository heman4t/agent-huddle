# Agent Huddle in Cursor

What `agent-huddle setup` does for Cursor, what a new chat then does, what still asks you, and what cannot be
done. The skill is in [hosts.md](../hosts.md#cursor); the security side is in [security.md](../security.md).

Facts about Cursor were checked on 2 December 2026. Cursor's MCP page is now part of the Grok Build
documentation ([MCP](https://docs.grok.com/build/agents-window/mcp)). It says little about MCP server processes,
so much here is **UNVERIFIED**: no official page or test here has shown it.

## Once per machine

Install the runtime ([INSTALL.md](../../INSTALL.md) steps 1 to 3), then preview the registration. The preview
writes nothing:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host cursor
```

Read it, then apply it and check it:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host cursor --yes
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host cursor --check
```

`--yes` adds one entry, `agent-huddle`, under `mcpServers` in `~/.cursor/mcp.json`: the command
`PYTHON -I -m agent_huddle mcp --host cursor --workspace ${workspaceFolder}`, where `PYTHON` is the interpreter
that ran `setup`. It backs up the file byte for byte and records a SHA-256 receipt, so `setup --undo --yes`
takes it back.

- Cursor's page defines `${workspaceFolder}` as the folder that holds `.cursor/mcp.json`. What it becomes in the
  user-level file is UNVERIFIED. The adapter uses the value only when Cursor has filled it in (no `${` left).
- It writes no approval: not `~/.cursor/permissions.json` and not the in-app allowlist. Existing rules that name
  the server are reported in `notes`.
- The preview lists under `shadows` a project's `.cursor/mcp.json` that also registers `agent-huddle`.

## In a new chat

- Cursor starts `agent-huddle mcp --host cursor`. When you say "Join the team", the chat calls `huddle_info`,
  then `huddle_join`. You give no session ID.
- Cursor sends no chat ID to an MCP server; its page lists none. So the adapter makes a random seat key that
  lasts as long as the process, and `huddle_info` reports `identity_source: random`.
- A forum reply of 27 September 2026 says Cursor runs local MCP servers in one background process shared by
  all Cursor windows
  ([forum](https://forum.cursor.com/t/changes-in-mcp-server-not-detected-until-cursor-restart/173112);
  UNVERIFIED). If so, **all Cursor chats on this machine share one adapter, one key and so one seat**, across
  windows and projects, and the adapter refuses every project but the first one they used.
- Cursor staff have called it a known issue that a reload or restart can leave MCP servers running
  ([forum](https://forum.cursor.com/t/mcp-process-leak-orphaned-children-on-restart/156478)). The adapter ends
  when its stdin closes, which frees the seat for the next Cursor chat of the same role on this machine.

## What still asks

- **Cursor's own approval of MCP tools.** Setup writes none. How often it asks: UNVERIFIED.
- **The setup itself**: the preview, then `--yes`, run by you.

## What cannot be done

- A seat for each Cursor chat. With no chat ID, chats that share an adapter process share its seat, and by the
  report above every Cursor chat on the machine does. For separate seats, use the workspace launcher with each
  chat's own ID ([INSTALL.md](../../INSTALL.md) step 6).
- Setup approving the tools for you: a server name does not prove which program is registered under it.
- Waking an idle chat. 0.6.0 has no wake for Cursor, and no notice hook recipe for Cursor has been checked.
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

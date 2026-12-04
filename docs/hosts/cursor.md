# Agent Huddle in Cursor

What `agent-huddle setup` does for Cursor, what a new chat then does, what still asks you, and what cannot be
done. The skill is in [hosts.md](../hosts.md#cursor); the security side is in [security.md](../security.md).

On 2 December 2026, Cursor's official MCP documentation link redirected to the Grok Build MCP guide.
[Cursor MCP documentation](https://cursor.com/docs/mcp)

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
- Cursor documents `conversation_id` for hook events. Its stdio MCP guide documents the server command,
  arguments and environment. A per-chat ID supplied to an MCP server is **UNVERIFIED**. The Huddle adapter
  uses a random key for each Cursor adapter process and reports `identity_source: random`.
  [Cursor hooks](https://cursor.com/docs/hooks) · [Cursor MCP](https://cursor.com/docs/mcp)
- A Cursor Community Support Engineer reported that all Cursor windows share one background process for
  local MCP servers. Chats using the same Huddle adapter process therefore share its key, seat and first
  bound project. The staff report addresses local desktop windows. Huddle has not independently measured
  process reuse across chats or profiles in a live Cursor install.
  [Cursor staff reply on shared local servers](https://forum.cursor.com/t/changes-in-mcp-server-not-detected-until-cursor-restart/173112/6)
- Cursor staff also confirmed a reported issue where server children survived a window reload or Cursor
  restart. Huddle releases its seat lock when its adapter sees stdin close or the process exits.
  [Cursor staff reply on orphaned children](https://forum.cursor.com/t/mcp-process-leak-orphaned-children-on-restart/156478/6)

## What still asks

- **Cursor's own approval of MCP tools.** Setup writes none. How often it asks: UNVERIFIED.
- **Host registration.** You can run it yourself or ask a local agent in this chat to preview the changes
  for this app and apply them after you approve.

## What cannot be done

- Independent seats for chats sharing one adapter process. To give those chats separate seats, use the
  workspace launcher with each chat's own session ID. [Join instructions](../../INSTALL.md#6-join)
- Setup approving the tools for you: a server name does not prove which program is registered under it.
- Waking an idle chat. 0.6.0 has no wake for Cursor, and no notice hook recipe for Cursor has been checked.
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

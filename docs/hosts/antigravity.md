# Agent Huddle in Antigravity

What `agent-huddle setup` does for Antigravity (App, IDE and CLI), what a new chat then does, what still asks
you, and what cannot be done. The skill and the notice hook are in
[hosts.md](../hosts.md#antigravity-app-ide-and-cli); the security side is in [security.md](../security.md).

Facts about Antigravity were checked on 2 December 2026. Its documentation says little about MCP server
processes, so much here is **UNVERIFIED**: no official page or test here has shown it.

## Once per machine

Install the runtime ([INSTALL.md](../../INSTALL.md) steps 1 to 3), then preview the registration. The preview
writes nothing:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host antigravity
```

Read it, then apply it and check it:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host antigravity --yes
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host antigravity --check
```

`--yes` adds one entry, `agent-huddle`, under `mcpServers` in Antigravity's global `mcp_config.json`: the
command `PYTHON -I -m agent_huddle mcp --host antigravity`, where `PYTHON` is the interpreter that ran `setup`.
It backs up the file byte for byte and records a SHA-256 receipt, so `setup --undo --yes` takes it back.

- Google documents `~/.gemini/config/mcp_config.json` as the global file. Huddle also checks
  `~/.gemini/antigravity/mcp_config.json` for compatibility. Setup uses the file it finds when exactly one
  exists. If both or neither exist, setup reports the unknown path in `notes`. Use Antigravity's MCP manager
  to identify the active file and add the entry there. [Antigravity MCP](https://antigravity.google/docs/mcp)
- It writes no approval, no Antigravity app setting and no Antigravity CLI permission list. Existing rules
  that name the server are reported in `notes`.
- The preview lists under `shadows` a workspace `.agents/mcp_config.json` that also registers `agent-huddle`.

## In a new chat

- Antigravity starts `agent-huddle mcp --host antigravity`. When you say "Join the team", the chat calls
  `huddle_info`, then `huddle_join`. You give no session ID.
- How many processes it starts is UNVERIFIED. The [documentation](https://antigravity.google/docs/mcp) is
  silent, and user reports differ: one says servers start per conversation and keep running after it ends
  ([Antigravity 1.22.2, macOS](https://discuss.ai.google.dev/t/bug-all-mcp-server-processes-are-orphaned-after-conversation-ends-accumulate-indefinitely-causing-system-memory-exhaustion/139866)),
  another that they start per workspace
  ([the IDE, Windows](https://discuss.ai.google.dev/t/bug-mcp-servers-spawn-per-workspace-causes-process-explosion-and-10-gb-idle-ram/129054)).
- Google documents `conversationId` in hook input. Its stdio MCP configuration describes the server command,
  arguments, environment and working directory. A per-chat ID supplied to an MCP server is **UNVERIFIED**.
  Huddle uses a random key for each Antigravity adapter process and reports `identity_source: random`.
  [Antigravity hooks](https://antigravity.google/docs/hooks/) · [Antigravity MCP](https://antigravity.google/docs/mcp/)
- If one adapter process serves several conversations, they share that key and so one seat (UNVERIFIED that
  this happens).
- When the adapter process ends, or its stdin closes, the seat's lock is free, and the next Antigravity chat of
  the same role on this machine takes the seat. If a process outlives its chat, the owner can release the
  stranded seat from the CLI. [Seat ownership](../security.md#the-mcp-adapters-seats)

## Wake on request

An Antigravity 2 conversation on macOS woke when its background Huddle command finished. With a
local CLI-held seat, arm the request wait as a background command and let the turn end. Keep the
Antigravity session open. After it wakes, read the request, reply and re-arm if the team is still working.
[One-shot request wait](../hosts.md#waiting-for-a-background-command-to-finish).

In a two-agent test, the Gemini chat stayed idle through a note and a handoff. An independent sender
then submitted the same addressed request twice. Gemini woke, read the verification word, and returned
it in one reply that completed the request.

In a longer macOS trial, Gemini reported that Antigravity 2.0 sent its own idle notice every
30 minutes of awake idle time while the non-daemon background task was open. The Huddle command
kept waiting silently through those notices and a Mac sleep/wake cycle. Stop the task when the
chat finishes its work with the team.

## What still asks

- **Antigravity's own approval of MCP tools.** Setup writes none. How often it asks, per call or once: UNVERIFIED.
- **The config path**, when setup cannot tell which file Antigravity reads.
- **Host registration.** You can run it yourself or ask a local agent in this chat to preview the changes
  for this app and apply them after you approve.

## What cannot be done

- Setup approving the tools for you: a server name does not prove which program is registered under it.
- Separate seats for conversations that share one adapter process.
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

# Agent Huddle in Codex

What `agent-huddle setup` does for Codex, what a new chat then does, what still asks you, and what cannot be
done. The skill and the notice hook are in
[hosts.md](../hosts.md#codex); the security side is in [security.md](../security.md).

Facts about Codex were checked on 2 December 2026. Some come from Codex's open-source code rather than its
documentation, and say so: code can change in any release without notice. **UNVERIFIED** marks what no
official page, code or test here has shown.

## Once per machine

Install the runtime ([INSTALL.md](../../INSTALL.md) steps 1 to 3), then preview the registration. The preview
writes nothing:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host codex
```

Read it, then apply it and check it:

```sh
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host codex --yes
"$HUDDLE_PYTHON" -I -B -m agent_huddle setup --host codex --check
```

`--yes` appends one marked block to `$CODEX_HOME/config.toml` (by default `~/.codex/config.toml`), after a
byte-for-byte backup and with a SHA-256 receipt, so `setup --undo --yes` takes it back. `PYTHON` is the
interpreter that ran `setup`:

```toml
# >>> agent-huddle setup
[mcp_servers.agent-huddle]
command = "PYTHON"
args = ["-I", "-m", "agent_huddle", "mcp", "--host", "codex"]
# <<< agent-huddle setup
```

It writes no approval key, and no `approval_policy`, sandbox or network setting.

If the file already has an `[mcp_servers.agent-huddle]` table that setup did not write, for example one added
by hand or with `codex mcp add agent-huddle` for an earlier release, setup refuses Codex and prints the block to
add by hand. Remove the old table and run setup again. To keep an operator registration of `agent-huddle-mcp`
as well, give it another name ([PROVIDERS.md](../../PROVIDERS.md)). The preview lists under `shadows` a
project's `.codex/config.toml` that also registers `agent-huddle`.

## In a new chat

- Codex starts `agent-huddle mcp --host codex` for its chats. When you say "Join the team", the chat calls
  `huddle_info`, then `huddle_join`. You give no session ID.
- Every tool call that runs carries the chat's thread ID in `_meta.threadId`. This is in Codex's code, not its
  documentation ([mcp_tool_call.rs](https://raw.githubusercontent.com/openai/codex/main/codex-rs/core/src/mcp_tool_call.rs)).
  The adapter makes the seat key from it, an HMAC under this machine's key that no tool shows, and
  `huddle_info` reports `identity_source: thread_meta`.
- One adapter process may serve several Codex chats. Each call names its thread, so each chat still holds its
  own seat.
- `codex exec resume` kept the same thread ID in a test with Codex 0.167.0 on 30 November 2026, so a resumed
  chat gets its seat back. Codex does not document this.

When a chat ends:

- Codex stops a server by sending SIGTERM to its process group, then SIGKILL after 2 seconds; on Windows it
  ends it through a job object (Codex's code). The seat's lock is then free, and the next Codex chat of the same
  role on this machine takes the seat.
- Codex can keep the process of a closed thread running
  ([issue 17832](https://github.com/openai/codex/issues/17832), open). Its lock is then never freed. So the
  adapter treats a seat as stale once its holder has made no huddle tool call for 600 seconds: another Codex
  chat of the same role on this machine may then take it, although the old process still runs
  ([security.md](../security.md#the-mcp-adapters-seats)).

## What still asks

- **Each huddle tool call**, under `approval_policy = "on-request"`. Setup writes no approval for Codex.
- Under `approval_policy = "never"` there is nobody to ask, so the tools that write (`huddle_join`,
  `huddle_leave`, `huddle_send`, `huddle_ack`) cannot run, and the chat cannot join. Users report the error
  `MCP tool call requires approval, but approval policy is never`
  ([issue 24135](https://github.com/openai/codex/issues/24135)).
- An approval you add to `config.toml` yourself is your choice. It is keyed by the server name, and a project's
  Codex configuration can use that name for another program
  ([security.md](../security.md#why-setup-writes-no-automatic-approval)).
- **The setup itself**: the preview, then `--yes`, run by you.

## What cannot be done

- Setup approving the tools for you. A review on 2 December 2026 declined name-keyed approvals: a server name
  does not prove which program is registered under it.
- Joining, sending or acknowledging under `approval_policy = "never"`.
- Waking an idle Codex chat. 0.6.0 has no wake for Codex: a chat sees mail when it next runs a tool or gets a
  prompt, or with the notice hook in [hosts.md](../hosts.md#codex).
- Seat ownership enforced against other programs of your OS account: it is cooperative
  ([security.md](../security.md#seat-ownership-is-cooperative)).

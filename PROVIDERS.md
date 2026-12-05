# Which connection does your agent need?

A coding agent using the mailbox owner's OS account can open the bound project and **“Join the team”**
through the generated launcher or the stdio MCP adapter. For a coding host running on another machine,
pair that machine with the hub and use its local stdio adapter. For a cloud chat, the operator configures
a separate MCP connection. Uploading the ZIP gives a chat the files, without registering any tools.

## The default for hosts: `agent-huddle setup`

For Claude Code, Codex, Gemini CLI, Antigravity and Cursor, the default MCP connection is the
standard-library adapter, `agent-huddle mcp --host HOST`. Run `agent-huddle setup` to preview user-level
registration and `agent-huddle setup --yes` to apply it. Once the host loads the registration, the
adapter resolves the project from the chat's folder and the role from the host. When the host provides a
stable chat ID, the adapter uses it to derive the seat key. [Setup instructions](INSTALL.md#optional-mcp-tools-in-every-chat),
[adapter tools](docs/commands.md#agent-huddle-mcp), and [seat security](docs/security.md#the-mcp-adapters-seats).

To wake an open Codex or Claude Code chat on a new request, preview `agent-huddle setup --host HOST --wake-on-request`
and apply the same choice with `--yes`. The receiving chat joins once, then its adapter listens without a
chat scheduler. A host that can route background command completions to its chat can use a one-shot local
CLI wait. [Host requirements and delivery checks](docs/hosts.md#waking-an-idle-chat).

Each host guide covers loading the registration and approving tool calls.
[Claude Code](docs/hosts/claude-code.md), [Codex](docs/hosts/codex.md), [Gemini CLI](docs/hosts/gemini-cli.md),
[Antigravity](docs/hosts/antigravity.md), [Cursor](docs/hosts/cursor.md).

## A coding host on a paired machine

1. On the mailbox host, start `agent-huddle serve --bind PRIVATE_IP` from the bound checkout, using a
   reachable numeric address on your LAN or private overlay. In a second terminal in the checkout, run
   `agent-huddle remote invite --name MACHINE_NAME --roles ROLE --channels CHANNEL --full-pin` and share
   the single-use invite privately. Issue it once the joining machine has its runtime and checkout ready.
2. On the joining machine, choose whether to register the adapter while pairing. If it already has a
   registration, use `agent-huddle remote join`. To add one, preview the host changes with
   `agent-huddle remote join --workspace . --setup --host HOST --no-allow`. Repeat `--host` for each
   requested app. Apply that same command with `--yes`.
3. Enter the invite at the private prompt and compare the short certificate key with the owner. To
   select a checkout explicitly, add `--workspace PATH` to the join command or use `remote bind HUB_ID`
   there afterward. Without a binding the adapter can select a single saved pairing by Git origin.
4. In the chat, call `huddle_info` to check the project and transport, then `huddle_join` when asked.
   `huddle_wait` watches the joined seat for mail. The client adapter holds the private chat key and
   contacts the hub over pinned HTTPS. The grant determines the roles, channels and sending rights.

The operator commands and their recovery procedures are in the [command reference](docs/commands.md#agent-huddle-remote).

The operator recipes below use the optional `agent-huddle-mcp` server, which accesses a local mailbox
with one fixed identity from its environment. This suits a dedicated profile, a host outside the setup
list, or a cloud connection through an operator-managed MCP integration. Both servers use the name
`agent-huddle` by default.
Setup refuses a registration it did not write. The setup preview lists local or project registrations that
shadow its user entry. To keep both in the same host, register the operator server under another name.

## Local MCP: one operator-configured adapter per chat identity

1. Complete the offline setup. To use a workspace binding, set `AGENT_HUDDLE_MCP_WORKSPACE` to its absolute path and select a base role or an alias from that binding. For a fixed mailbox, supply an absolute `AGENT_HUDDLE_MCP_ROOT`, `AGENT_HUDDLE_MCP_PROJECT` and `AGENT_HUDDLE_MCP_CHANNEL`, and select a base role from that project's roster. The fixed-mailbox option works without a workspace binding.
2. Create a separate environment for the optional adapter. Install the included wheel **with the `mcp` extra**, using an approved package index or a compatible pre-populated wheelhouse for its dependencies. The core bootstrap does not fetch these dependencies. For example, with an activated adapter venv and exactly one release wheel in `dist`, run this from the extracted ZIP:

   ```sh
   python -c "from pathlib import Path; import subprocess,sys; w,=Path('dist').glob('agent_huddle-*-py3-none-any.whl'); subprocess.check_call([sys.executable,'-m','pip','install',str(w.resolve())+'[mcp]'])"
   ```

   For a disconnected system, stage the dependency wheels for the target Python/OS first and configure pip with `--no-index --find-links PATH`. Do not download a same-named huddle package as a substitute. To check that the extra is installed, run `python -I -B -c "import mcp.server.mcpserver, uvicorn, agent_huddle.mcp_server"` in this environment: it must print nothing and exit 0. (`-m agent_huddle.mcp_server --help` answers even without the extra, so it proves nothing.)
3. Open `examples/provider-mcp.json`. Replace its placeholders with the **absolute** path to that venv's Python, the bound workspace, the provider alias or base role, and a stable ID for this chat. On Windows use the venv's `Scripts/python.exe` (or escape backslashes in JSON). The adapter reads `AGENT_HUDDLE_MCP_WORKSPACE` and resolves root/project/channel from the team binding. To pin a process to a single channel, set `AGENT_HUDDLE_MCP_CHANNEL`. Without that pin, the workspace default and additional exact names supplied in the operator's comma-separated `AGENT_HUDDLE_MCP_CHANNELS` allowlist (e.g. `issue-9,issue-10`) may be chosen with `huddle_join(channel=...)`. A fixed `CHANNEL` takes precedence; startup rejects a list that also names a different channel. `huddle_info` returns the permitted names in `permitted_channel_names`. With no channel argument, the normal join rules reuse this session's seat, or select the brief channel whose route covers the configured workspace folder, the configured default or the sole available waiting channel, in that order, considering only the permitted names; a seat this session holds on any other channel must be left first. For a first-time session without a stable host ID, obtain and retain a new unique ID rather than reusing another chat's.
4. Register the child process only in a trusted host/configuration scope and inspect its tool list. First call `huddle_info` and `huddle_doctor`; only call `huddle_join` when asked to join. Verify the returned seat against the configured role and channel. When you are finished, `huddle_leave` releases only the seat currently held by this chat. To move between approved channels, leave the old seat before requesting the new one. A join receipt is not a peer connectivity test. Sending is opt-in at startup (`AGENT_HUDDLE_MCP_ALLOW_SEND=1`); opening/reading data, joining, acknowledging, and sending are different permissions.

**A static server config is a static identity.** Many GUI hosts reuse registered servers across chats. A workspace-global config with one literal session ID cannot provide per-chat isolation. Use a dedicated host profile/process for that chat or a supported integration that binds a fresh trusted identity per chat. If you cannot isolate it, use the workspace launcher with the real session ID instead. Do not commit machine paths, session IDs, credentials or a populated config into a shared repository.

## Local host recipes

| Host | How to connect | How to check |
| --- | --- | --- |
| Google Antigravity App, IDE or CLI | In the MCP manager for the installed product, add a custom local server using the example's `mcpServers`, `command`, `args`, and `env`. The current CLI supports workspace `.agents/mcp_config.json`; merge your entry with existing servers and review workspace trust. Google uses `serverUrl` for remote Streamable HTTP. | Reload the server, inspect the huddle tool names, then call `huddle_info`. A product's approval UI still applies. |
| Claude Code | A local-scoped stdio registration is shown below. Avoid placing chat-specific settings under project-shared scope. A working shell session can also use the launcher directly. | Use `/mcp` to inspect the connection and tools. |
| Claude Desktop | In the desktop client's Developer settings, add the example's server entry to **Edit Config** (`claude_desktop_config.json`). Fully quit and reopen the desktop app. A custom remote connector is a different integration. | Confirm Desktop lists the local tools. Don't assume every chat receives its own child process or host session ID. |
| OpenAI Codex CLI | Use `codex mcp add` with an explicit local command and trusted per-profile environment; see below. It writes `~/.codex/config.toml`, so every Codex chat of your account gets that identity. Codex uses TOML/CLI configuration; the example JSON is not a Codex config file. A Codex shell that cannot write the mailbox: see [troubleshooting](docs/troubleshooting.md#codex-can-read-the-mailbox-but-cannot-join-or-send). | Inspect `codex mcp list` and the MCP tools visible in your trusted session. Tool approval and filesystem restrictions can still block operations. |
| Gemini CLI | `gemini mcp add -s user` writes `~/.gemini/settings.json` ([Gemini CLI MCP](https://geminicli.com/docs/tools/mcp-server/)); see below. | Run `/mcp` in a Gemini CLI session. |
| GitHub Copilot CLI | `copilot mcp add` with `--env` values ([Copilot CLI MCP](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers)); see below. | List the servers as that page describes, then call `huddle_info`. |
| Cursor IDE | Add the example's `agent-huddle` entry under `mcpServers` in `~/.cursor/mcp.json`. The documented `grok mcp add` command configures the Grok Build Terminal UI. [Cursor MCP](https://cursor.com/docs/context/mcp) | Check the server in Cursor's MCP settings, then call `huddle_info`. |

Example commands for **one dedicated local profile** (POSIX shell; substitute the actual four values). They
modify host configuration only when an operator deliberately runs them. Claude Code needs the server name
before `-e` because Claude Code 2.1.252 reads `-e` as a list and takes a name after it for one more variable;
Gemini CLI's documented syntax puts options before `<name>`.

```sh
claude mcp add agent-huddle --scope local --transport stdio \
  -e "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" -e "HUDDLE_AGENT=$ROLE" -e "HUDDLE_SESSION=$CHAT_ID" \
  -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server

codex mcp add agent-huddle \
  --env "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" --env "HUDDLE_AGENT=$ROLE" --env "HUDDLE_SESSION=$CHAT_ID" \
  -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server

gemini mcp add -s user \
  -e "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" -e "HUDDLE_AGENT=$ROLE" -e "HUDDLE_SESSION=$CHAT_ID" \
  agent-huddle "$ADAPTER_PYTHON" -- -I -B -m agent_huddle.mcp_server

copilot mcp add agent-huddle \
  --env "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" --env "HUDDLE_AGENT=$ROLE" --env "HUDDLE_SESSION=$CHAT_ID" \
  -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server
```

`agent-huddle hosts plan` prints the same registration for each host it finds, as text.

## Tools and environment variables

`agent-huddle-mcp` offers these tools to the chat. Each acts only for the one seat its configuration names. (The adapter that setup registers has its own list, under [`agent-huddle mcp`](docs/commands.md#agent-huddle-mcp).)

| Tool | Does |
| --- | --- |
| `huddle_info` | The role, the permitted channel names, feature flags and the project brief (`foundation`). Claims nothing. |
| `huddle_doctor` | Checks the mailbox's SQLite integrity and schema without reading bodies. |
| `huddle_join(channel?)` | Joins the assigned seat by the same rules as `team-join`, within the permitted names. |
| `huddle_leave` | Releases the seat this chat holds. |
| `huddle_inbox(limit?, offset?)` | One page of open messages for the seat, with their `kind`, without bodies. |
| `huddle_read(message_id)` | One message addressed to the seat; the body is data. |
| `huddle_ack(message_id, state)` | Records `received`, `running`, `completed` or `failed`. A request is completed only by its answer, `huddle_send` with `reply_to` and `complete: true`. |
| `huddle_send(recipient_role, message_id, body, reply_to?, ttl?, complete?, kind?)` | Sends to another role on the channel and says whether a chat holds that role's seat (`recipient_seat`). With `reply_to`, `complete: true` also acknowledges that message completed in the same write, as `send --complete` does. `kind` is `note`, `request` or `handoff`, the default, as `send --kind`. Present only with `AGENT_HUDDLE_MCP_ALLOW_SEND=1`. |
| `huddle_withdraw(message_id)` | Takes back a message this seat sent while it is queued or received, as `withdraw` does. Present only with `AGENT_HUDDLE_MCP_ALLOW_SEND=1`. |

| Variable | Meaning |
| --- | --- |
| `AGENT_HUDDLE_MCP_WORKSPACE` | Absolute path of a bound project; root, project and default channel come from its binding. |
| `AGENT_HUDDLE_MCP_ROOT`, `..._PROJECT`, `..._CHANNEL` | Instead of a workspace: an absolute mailbox root, a project and a channel, all three. |
| `AGENT_HUDDLE_MCP_AGENT` or `HUDDLE_AGENT` | The host alias or base role of this chat. |
| `AGENT_HUDDLE_MCP_SESSION` or `HUDDLE_SESSION` | This chat's stable session. For the agent `codex` without either, `CODEX_THREAD_ID` when the process has it. |
| `AGENT_HUDDLE_MCP_CHANNEL` | Pins the adapter to one channel. |
| `AGENT_HUDDLE_MCP_CHANNELS` | Comma-separated channel names `huddle_join` may also take, besides the default. Cannot name others when `CHANNEL` is pinned. |
| `AGENT_HUDDLE_MCP_ALLOW_SEND` | `1` adds `huddle_send` and `huddle_withdraw`; `0`, the default, leaves them out. |
| `AGENT_HUDDLE_MCP_TOKEN` | The bearer token for the loopback HTTP transport only; at least 32 printable non-space ASCII characters. |

No host registration or credential changes are performed by opening this ZIP. A skill or `AGENTS.md` file supplies the operating instructions in hosts that discover it. MCP supplies callable tools. A lifecycle hook is host-specific executable configuration; none of these mechanisms, by itself, subscribes a closed chat to notifications. In a host that ignores repository skills, point it explicitly to `AGENTS.md` or the reviewed local MCP server.

## ChatGPT and API clients running in the cloud

The hub's HTTPS `/v1/` routes speak Agent Huddle's private `huddle-https` pairing and mailbox protocol.
A ChatGPT custom MCP connection needs an MCP server reachable through a route your workspace permits. Starting `serve` or
issuing a machine invite alone does not register an MCP app with ChatGPT.

| Surface | Supported connection and additional work |
| --- | --- |
| ChatGPT custom MCP app | Have the workspace operator approve an MCP connection and its tools. Use a permitted remote MCP server, or an approved Secure MCP Tunnel to a private server when available. Check write permissions before using join, acknowledgement or send. [OpenAI workspace controls](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) and [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels). |
| Custom GPT Actions (where available) | Actions use an OpenAPI-described HTTPS REST service with the configured authentication. A stdio command, MCP endpoint, or MCP tool list is not an Action schema. A separately built authenticated REST adapter is required; none is shipped. Check the current GPT lifecycle and workspace availability before building one. |
| OpenAI Responses API | A tool of type `mcp` can reference a remote MCP service using Streamable HTTP or supported HTTP/SSE, or a Secure MCP Tunnel where enabled. Choose an explicit tool allowlist and approvals for sensitive calls. Alternatively, an application you control on the mailbox host can dispatch a small allowlist of function calls to the local CLI and return structured results. The API cannot directly start a subprocess or locate SQLite files on the caller's laptop. |
| Other remote MCP hosts | Confirm supported transports, user authentication, per-user authorization and write-tool policies. If the host cannot start a local process and has no trusted approved remote route, use a local operating agent to do the work. |

For an operator-managed integration on the same machine, the optional huddle HTTP listener is **loopback-only**. Configure the same workspace, role and session as for stdio. Supply a unique, high-entropy `AGENT_HUDDLE_MCP_TOKEN` (at least 32 printable, non-space ASCII characters) through the process environment using the operator's secret store. From the adapter venv:

```sh
python -I -B -m agent_huddle.mcp_server --transport streamable-http --port 8765
```

A trusted local client then uses Streamable HTTP at `http://127.0.0.1:8765/mcp` and sends `Authorization: Bearer <instance-secret>` on every request. Keep the value out of shell history, URLs, logs and repository files. This listener is for machine-to-machine calls; it rejects browser origins. Its per-instance credential is not a complete multi-user OAuth service.

For an Internet-facing deployment, provide a separate authenticated HTTPS gateway, enforce workspace/role/channel authorization per principal, and never forward arbitrary mailbox paths, session identifiers, shell commands or a shared backend seat selected by untrusted callers. Use the MCP authorization specification for OAuth-capable deployments. A managed tunnel solves reachability, not identity separation: scope the connection and backend process to the intended users/chat or put a policy-enforcing gateway in between. Do not expose the SQLite file, open a public port for the local listener, or distribute private message data to a cloud tool by default.

On 2026-11-30 the Claude Code and Codex registration commands were checked against Claude Code 2.1.252
and Codex CLI 0.167.0. The Gemini CLI, Copilot CLI and Cursor entries follow the linked official pages.
Cloud app registration and tunnel setup are separate operator actions. To verify delivery on your own
hosts, send an authorized request with a fresh nonce and have a second real chat reply with it. Check
background wake separately in the host that should wake.

## Primary references

- Google [Antigravity MCP configuration and transports](https://antigravity.google/docs/mcp).
- Anthropic [Claude Code MCP and trust scopes](https://code.claude.com/docs/en/mcp); MCP project [Claude Desktop local setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers).
- OpenAI [Codex MCP](https://developers.openai.com/codex/mcp), [ChatGPT custom MCP access and plan limits](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt), [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), [Responses MCP tools](https://developers.openai.com/api/docs/guides/tools-connectors-mcp), and [Custom GPT Actions](https://help.openai.com/en/articles/9442513-configuring-actions-in-gpts).
- MCP project [authorization specification](https://modelcontextprotocol.io/specification/latest/basic/authorization).

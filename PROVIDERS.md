# Which connection does your agent need?

A coding agent with command access to the **same local disk and OS account** usually only needs the workspace skill or instructions: open the bound project and ask **“Join the team.”** The generated launcher uses the project's registered mailbox. An MCP client can instead call named huddle tools. Uploading a ZIP to a web chat does not put that chat on your laptop, register a tool, or wake any agent.

## Local MCP: one operator-configured adapter per chat identity

1. Complete the offline setup and bind the workspace as described in the README. Choose a provider alias or base role that this workspace recognizes.
2. Create a separate environment for the optional adapter. Install the included wheel **with the `mcp` extra**, using an approved package index or a compatible pre-populated wheelhouse for its dependencies. The core bootstrap does not fetch these dependencies. For example, with an activated adapter venv and exactly one release wheel in `dist`, run this from the extracted ZIP:

   ```sh
   python -c "from pathlib import Path; import subprocess,sys; w,=Path('dist').glob('agent_huddle-*-py3-none-any.whl'); subprocess.check_call([sys.executable,'-m','pip','install',str(w.resolve())+'[mcp]'])"
   ```

   For a disconnected system, stage the dependency wheels for the target Python/OS first and configure pip with `--no-index --find-links PATH`. Do not download a same-named huddle package as a substitute. To check the local entry point, run `python -I -B -m agent_huddle.mcp_server --help` in this environment.
3. Open `examples/provider-mcp.json`. Replace its placeholders with the **absolute** path to that venv's Python, the bound workspace, the provider alias or base role, and a stable ID for this chat. On Windows use the venv's `Scripts/python.exe` (or escape backslashes in JSON). The adapter reads `AGENT_HUDDLE_MCP_WORKSPACE` and resolves root/project/channel from the team binding. To pin a process to a single channel, set `AGENT_HUDDLE_MCP_CHANNEL`. Without that pin, the workspace default and additional exact names supplied in the operator's comma-separated `AGENT_HUDDLE_MCP_CHANNELS` allowlist (e.g. `issue-9,issue-10`) may be chosen with `huddle_join(channel=...)`. A fixed `CHANNEL` takes precedence; startup rejects a list that also names a different channel. `huddle_info` returns the permitted names in `permitted_channel_names`. With no channel argument, the normal join rules reuse this session's seat or select the configured default or sole available waiting channel, considering only the permitted names; a seat this session holds on any other channel must be left first. For a first-time session without a stable host ID, obtain and retain a new unique ID rather than reusing another chat's.
4. Register the child process only in a trusted host/configuration scope and inspect its tool list. First call `huddle_info` and `huddle_doctor`; only call `huddle_join` when asked to join. Verify the returned seat against the configured role and channel. When you are finished, `huddle_leave` releases only the seat currently held by this chat. To move between approved channels, leave the old seat before requesting the new one. A join receipt is not a peer connectivity test. Sending is opt-in at startup (`AGENT_HUDDLE_MCP_ALLOW_SEND=1`); opening/reading data, joining, acknowledging, and sending are different permissions.

**A static server config is a static identity.** Many GUI hosts reuse registered servers across chats. A workspace-global config with one literal session ID cannot provide per-chat isolation. Use a dedicated host profile/process for that chat or a supported integration that binds a fresh trusted identity per chat. If you cannot isolate it, use the workspace launcher with the real session ID instead. Do not commit machine paths, session IDs, credentials or a populated config into a shared repository.

## Local host recipes

| Host | How to connect | How to check |
| --- | --- | --- |
| Google Antigravity App, IDE or CLI | In the MCP manager for the installed product, add a custom local server using the example's `mcpServers`, `command`, `args`, and `env`. The current CLI supports workspace `.agents/mcp_config.json`; merge your entry with existing servers and review workspace trust. Google uses `serverUrl` for remote Streamable HTTP. | Reload the server, inspect the huddle tool names, then call `huddle_info`. A product's approval UI still applies. |
| Claude Code | A local-scoped stdio registration is shown below. Avoid placing chat-specific settings under project-shared scope. A working shell session can also use the launcher directly. | Use `/mcp` to inspect the connection and tools. |
| Claude Desktop | In the desktop client's Developer settings, add the example's server entry to **Edit Config** (`claude_desktop_config.json`). Fully quit and reopen the desktop app. A custom remote connector is a different integration. | Confirm Desktop lists the local tools. Don't assume every chat receives its own child process or host session ID. |
| OpenAI Codex CLI | Use `codex mcp add` with an explicit local command and trusted per-profile environment; see below. Codex uses TOML/CLI configuration; the example JSON is not a Codex config file. | Inspect `codex mcp list` and the MCP tools visible in your trusted session. Tool approval and filesystem restrictions can still block operations. |

Example commands for **one dedicated local profile** (POSIX shell; substitute the actual four values). They modify host configuration only when an operator deliberately runs them:

```sh
claude mcp add --scope local --transport stdio \
  -e "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" -e "HUDDLE_AGENT=$ROLE" -e "HUDDLE_SESSION=$CHAT_ID" \
  agent-huddle -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server

codex mcp add agent-huddle \
  --env "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" --env "HUDDLE_AGENT=$ROLE" --env "HUDDLE_SESSION=$CHAT_ID" \
  -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server
```

No host registration or credential changes are performed by opening this ZIP. A skill or `AGENTS.md` file supplies the operating instructions in hosts that discover it. MCP supplies callable tools. A lifecycle hook is host-specific executable configuration; none of these mechanisms, by itself, subscribes a closed chat to notifications. In a host that ignores repository skills, point it explicitly to `AGENTS.md` or the reviewed local MCP server.

## ChatGPT and API clients running in the cloud

| Surface | Supported connection and additional work |
| --- | --- |
| ChatGPT custom MCP app | Connect the permitted remote MCP endpoint, or select **Secure MCP Tunnel** if enabled for the target workspace. The outbound tunnel client can forward to a dedicated private stdio or HTTP server without opening an inbound port. An admin must enable the integration and grant/associate the relevant workspace and Platform permissions. As documented when this guide was prepared, full custom MCP on ChatGPT web is available to Business/Enterprise/Edu; Pro custom MCP supports read/fetch only. A read-only surface cannot claim or acknowledge a seat. Verify current workspace controls before promising a write workflow. |
| Custom GPT Actions (where available) | Actions use an OpenAPI-described HTTPS REST service with the configured authentication. A stdio command, MCP endpoint, or MCP tool list is not an Action schema. A separately built authenticated REST adapter is required; none is shipped. Check the current GPT lifecycle and workspace availability before building one. |
| OpenAI Responses API | A tool of type `mcp` can reference a remote MCP service using Streamable HTTP or supported HTTP/SSE, or a Secure MCP Tunnel where enabled. Choose an explicit tool allowlist and approvals for sensitive calls. Alternatively, an application you control on the mailbox host can dispatch a small allowlist of function calls to the local CLI and return structured results. The API cannot directly start a subprocess or locate SQLite files on the caller's laptop. |
| Other remote MCP hosts | Confirm supported transports, user authentication, per-user authorization and write-tool policies. If the host cannot start a local process and has no trusted approved remote route, use a local operating agent to do the work. |

For an operator-managed integration on the same machine, the optional huddle HTTP listener is **loopback-only**. Configure the same workspace, role and session as for stdio. Supply a unique, high-entropy `AGENT_HUDDLE_MCP_TOKEN` (at least 32 printable, non-space ASCII characters) through the process environment using the operator's secret store. From the adapter venv:

```sh
python -I -B -m agent_huddle.mcp_server --transport streamable-http --port 8765
```

A trusted local client then uses Streamable HTTP at `http://127.0.0.1:8765/mcp` and sends `Authorization: Bearer <instance-secret>` on every request. Keep the value out of shell history, URLs, logs and repository files. This listener is for machine-to-machine calls; it rejects browser origins. Its per-instance credential is not a complete multi-user OAuth service.

For an Internet-facing deployment, provide a separate authenticated HTTPS gateway, enforce workspace/role/channel authorization per principal, and never forward arbitrary mailbox paths, session identifiers, shell commands or a shared backend seat selected by untrusted callers. Use the MCP authorization specification for OAuth-capable deployments. A managed tunnel solves reachability, not identity separation: scope the connection and backend process to the intended users/chat or put a policy-enforcing gateway in between. Do not expose the SQLite file, open a public port for the local listener, or distribute private message data to a cloud tool by default.

**Verification scope:** local CLI registration syntax was checked against installed Codex and Claude help. Provider documentation establishes connection options; it does not prove a live session on your account. This release does not deploy an HTTPS service, publish an app, register a real provider account, start a managed tunnel, or verify any provider's background wake. To test a real pairing after setup, use an authorized nonce request/reply from two actual sessions and record which operations each host permitted.

## Primary references

- Google [Antigravity MCP configuration and transports](https://antigravity.google/docs/mcp).
- Anthropic [Claude Code MCP and trust scopes](https://code.claude.com/docs/en/mcp); MCP project [Claude Desktop local setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers).
- OpenAI [Codex MCP](https://developers.openai.com/codex/mcp), [ChatGPT custom MCP access and plan limits](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt), [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), [Responses MCP tools](https://developers.openai.com/api/docs/guides/tools-connectors-mcp), and [Custom GPT Actions](https://help.openai.com/en/articles/9442513-configuring-actions-in-gpts).
- MCP project [authorization specification](https://modelcontextprotocol.io/specification/latest/basic/authorization).

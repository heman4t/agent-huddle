# Alternatives considered (November 2026)

agent-huddle was named agent-bridge when this study was written; agent-bridge below means this project unless a link points to another repository.

Before investing further in agent-bridge we searched for an existing tool that does the same job better. Four researchers searched separate angles (agent mailbox MCP servers, cross-vendor CLI bridges, multi-agent orchestrators, protocols plus community recommendations) and found 78 distinct candidates. The four closest were read in depth (README, docs, source tree, licence, issues) and graded against the contract below. Findings about other tools come from reading their source and docs on 2026-11-29; none were run.

**Decision: keep agent-bridge and borrow specific ideas.** None of the evaluated tools meets the core contract (exclusive session-owned seats, an explicit received/running/completed/failed acknowledgement machine, bodies never executed, no global settings edits, no third-party runtime dependencies) as well as agent-bridge does. Their real advantages are push delivery, file reservations and maturity.

## Comparison

| Contract requirement | agent-bridge 0.2.0 (contract + own source read) | agmsg | ACC (agents-can-communicate) | MCP Agent Mail (Rust) | hcom |
|---|---|---|---|---|---|
| Cross-vendor peers (Claude, Codex, Gemini/Antigravity; ChatGPT via remote MCP) | Yes: CLI plus MCP over stdio or localhost HTTP. ChatGPT reachability of the localhost server is not verified here | Partial: 10 agent types; Antigravity only via rules-file polling or an experimental PTY; no MCP, so no ChatGPT | Partial: certified adapters for Claude Code, Codex, Gemini CLI and Antigravity CLI and desktop; Gemini CLI next-turn only; stdio-only MCP, so no ChatGPT | Partial: many CLIs including agy; loopback only, so no ChatGPT | Partial: 14 terminal CLIs, but only when launched under `hcom`; no desktop apps; no MCP |
| Local and offline, no daemon required, optional MCP (stdio or localhost HTTP with auth) | Yes. HTTP needs a token of at least 32 chars, Host pinned to 127.0.0.1:port, any Origin rejected | Partial: core is daemon-free, but recommended Claude/Codex delivery uses the Node agmsgd login service; no MCP | Partial: no daemon, but npm auto-update on by default, install may download a Codex service, stdio MCP only | Partial: several agents effectively need an HTTP daemon installed as a LaunchAgent; auth off with no token | Partial: one PTY wrapper per agent with unauthenticated 127.0.0.1 TCP ports; relay, if enabled, defaults to public brokers |
| Durable SQLite, stable IDs, idempotent retry | Yes: caller `--id`; same payload returns the stored message, different payload errors | Partial: SQLite WAL, but a fresh UUIDv7 on every call, so retries duplicate | Partial: filesystem journal, not SQLite; clientMessageId idempotent with conflict error | Partial: FrankenSQLite reimplementation plus Git archive; idempotency_key on send/reply/ack | Partial: SQLite WAL; AUTOINCREMENT IDs; no dedup |
| Reply threads | Yes: reply_to foreign key; a reply must reverse the participants | No | Yes (threadId, inReplyTo) | Yes (thread_id) | Yes (--reply-to, --thread) |
| TTL / expiry | Yes: at most 86,400 s; expired messages cannot be received or started; tombstones kept | No | No (issue #138 open) | No per-message TTL; retention days only | No |
| Ack machine received→running→completed/failed | Yes, with audit rows | No: read/unread cursor; claim/ack is #373 | No: queued→offered→retrieved→acknowledged; 'no accepted, running, or done state' | No: binary read_ts/ack_ts | No: 'ack' is just a message intent; cursor can silently consume (#198) |
| Named channels, exclusive session-owned seats, conflicts stop | Yes, with a gap: conflicting joins refuse, but `channels` prints holder sessions and `--session` is the only proof, so ownership is cooperative | Partial: lock only for Claude Code terminal seats; desktop handoff replaces the holder; sender label unverified (#515) | Fails: no channels (one room per workspace); a participant can be shared (#141) | Fails: no channels or seats; re-registering a name rotates the token, taking over that agent | Fails: `--name`/`--from` trusted; `start --as` deletes a live holder |
| Workspace bind once, then 'Join the team' / 'Join channel X' | Yes: team-bind and team-join. Gap: each linked worktree needs its own bind | Partial: directory resolution; picker after /clear; `actas` again in each new desktop chat | Partial: hooks auto-attach to the default room; no 'join channel X' | Partial: absolute project_key on every call; identities 'ephemeral by design' | Partial: global ~/.hcom; HCOM_DIR per project; no registry |
| Safety: bodies are data; no hidden IPC, app focus or global edits | Yes: bodies never executed; prompt emits argv arrays | Fails: 'ctrl:despawn' body acts; writes to Claude's session socket; keystroke injection; global edits | Fails: global client edits, allow-rules, Codex sandbox grants, IPC into other apps (body fencing is strong, though) | Partial: bodies not executed, but global config edits, PostToolUse inbox injection, dev-mode CORS wildcard | Fails: bootstrap says follow messages; auto-approved `term inject`, `relay`, `config`; global edits |
| Private file permissions | Yes: umask 077, 0700 root, 0600 O_EXCL files | Fails: messages.db created under umask | Partial: runtime files 0600; message store has no explicit mode (source read only) | Partial: token files 0600; data plaintext under OS permissions | Yes: 0700/0600 with tests |
| Zero third-party runtime dependencies | Yes: Python stdlib plus SQLite; MCP is an optional extra | Partial: bash and sqlite3 core; Node, python3 and age for extras | Partial: no third-party npm packages, but Node 24 or later | Fails: Rust nightly, git forks, minisign, git | Fails: Rust binary with about 30 crates |
| Operator tools (read-only doctor, backup, capabilities, prompt handoff) | Yes: all four | Partial: doctor read-only; export rather than snapshot; no handoff prompt | Partial: doctor thorough but writes; no backup; no handoff prompt | Strongest: 28-verb doctor, archive save/restore, capabilities; no per-channel handoff | Partial: status; archive only via reset |
| Push / real-time delivery (not in contract; key differentiator) | No: pull only (`watch` polls every 0.25 s) | Strong: hooks, Monitor, agmsgd (1-5 s) | Strong: hooks plus live wake | Weak: polling; hooks print the inbox | Strong: mid-turn hooks and PTY wake (broken on agy 1.5.14, #194) |
| Maturity and maintenance | About 1,400 lines, 9 test files, single owner, private | 1,606 stars, daily releases, about 241 tests, 424 open issues, one main author | 162 stars, 8 releases in 15 days, one maintainer | 290 stars, active, one maintainer who takes no contributions; open GB-scale memory issue (#417) and lost ack state on reconstruct (#404) | 679 stars, very active, one maintainer; about 8 GB/day WAL per idle Claude session (#192) |
| Licence | Own code | MIT | MIT | MIT plus an OpenAI/Anthropic rider (not OSI) | MIT |
| Verdict against contract | Meets every row; weakest on push delivery and enforced seat identity | Not adoptable | Not adoptable; borrow ideas | Not adoptable; ideas only (licence) | Not adoptable; borrow ideas |

## Deep-evaluated tools

- **agmsg (fujibee/agmsg)** — https://github.com/fujibee/agmsg  
  Licence: MIT (GitHub license API: spdx MIT; LICENSE file). Activity: 2026-11-29T09:01:59Z (a5b4bacf3e, "grok: tell a session's leader connection on Linux hosts that hide socket addresses (#2107)"). Latest release v1.9.2, published 2026-11-27.. Better than agent-bridge: no.  
  For: It is the most widely used and most heavily tested cross-vendor peer messenger: 1.6k stars, daily releases, about 241 test files, and a community of viewers and clients. Its real-time delivery is far better than polling. Claude Code gets notices through the Monitor tool or agmsgd's direct-to-session nudge, idle desktop chats included (1 to 5 seconds, measured on macOS), and Codex gets them through its queue or an app-server bridge. Turn-end and PostToolUse hooks put new messages into the agent's context automatically. It supports 10 agent types, can spawn peers into tmux panes (and despawn them), and runs on bash plus sqlite3 with no daemon. A user who mainly wants Claude Code and Codex terminal or desktop seats to wake each other up would find delivery more seamless here than with a pull-only CLI.  
  Against: Its best feature is built on exactly the mechanisms our contract forbids. Push delivery depends on:
- a resident Node login service writing into Claude Code's own internal cross-session socket;
- PTY or tmux keystroke injection, including an on-by-default self '/rename' typed into the sender's own pane;
- a Codex shell or PATH shim;
- an Antigravity supervisor that is documented as safe only with --dangerously-skip-permissions.

Message text is not purely data. 'ctrl:despawn' in a body tears down the target's pane, and any registered peer can send it, because sender labels are not verified. Untrusted-content framing, typed controls and provenance are all open issues (#514, #515, #516, #1087).

The message model is weaker than agent-bridge's: no caller-supplied idempotent ids, no reply threads, no TTL, and no received/running/completed/failed acks (claim/ack is open issue #373; the FAQ says 'Not in v1').

Seats are not session-owned outside Claude Code. Codex has no lock, desktop handoff replaces the destination instead of refusing, and an Antigravity chat a person types into gets only best-effort rule-file polling.

It edits global settings (~/.codex/config.toml, ~/.gemini/config/skills, ~/.claude/commands), leaves messages.db at the default umask, and has no MCP server, so ChatGPT is out.

Finally, one maintainer writes nearly all of it, and the codebase is huge for what it does. scripts/ is around 2 MB of Bash, for example watch.sh at 116 KB and remote.sh at 223 KB, which makes it hard to audit.
- **Agents Can Communicate (ACC), npm package agents-can-communicate v0.16.0** — https://github.com/automatis-tools/agents-can-communicate  
  Licence: MIT (GitHub license API, package.json and npm registry all agree). Activity: 2026-11-25T07:47:05Z, commit f6c9bae721 "Merge pull request #458 from automatis-tools/release/v0.16.0". Last push 2026-11-25T07:50:27Z.. Better than agent-bridge: partly.  
  For: ACC is a more mature and more rigorously evidenced take on the same problem. Its integrations are hook-based and certified per client version, so peers and messages appear in each turn without polling. Optional live wake reaches idle Claude Code, Codex and Antigravity sessions. Receipt words are honest (offered is not retrieved, retrieved is not attention), and reply plus acknowledge happen atomically. It adds idempotency keys with conflict detection, message kinds that carry obligations, explicit attention rules, atomic leased resource claims, decision supersede and withdraw graphs, structured handoffs, `inbox --wait`, and `withdraw`. Peer-text fencing is tested against forged frames. The store discovers the workspace from the Git common dir, so worktrees share a room. Install records content hashes so uninstall removes only what ACC wrote. Doctor is thorough. All of it is MIT with no third-party npm dependencies and shipped often.  
  Against: ACC breaks the parts of our contract that make agent-bridge safe for this owner. By default it edits global settings in every client: plugins, hooks, permission allow-rules that let a peer-prompted agent run ACC commands without approval, and Codex sandbox network and socket grants, up to opening 127.0.0.1 to all local services when Kimi delivery is on. It drives IPC into other apps (Claude Code inbox socket, Codex app-server, Antigravity agentapi via a CSRF token scraped from a command line), starts or downloads the Codex service, and turns on automatic self-updates from one maintainer who shipped 6 releases in 4 days. It has no named channels, so the owner's 'each chat bound to one channel' model on one large repo cannot be expressed. It has no exclusive seat: two processes can share a participant, and issue #141 is still open. It has no message TTL and no received->running->completed/failed state ('A request has no accepted, running, or done state'), no backup command, and no remote or HTTP MCP for ChatGPT. Gemini CLI is next-turn only. It needs Node 24 rather than Python stdlib. Message-store files are created without an explicit private mode. Doctor is not strictly read-only. Switching would trade a contained, owner-controlled tool for a far larger install footprint with weaker guarantees on the exact requirements this owner set.
- **MCP Agent Mail (Rust rewrite)** — https://github.com/Dicklesworthstone/mcp_agent_mail_rust  
  Licence: "MIT License (with OpenAI/Anthropic Rider)". GitHub reports it as NOASSERTION, so it is not OSI-approved. The rider grants no rights to OpenAI, Anthropic or their affiliates, or to "any person or entity acting directly or indirectly on behalf of, for the benefit of, or under the direction of" them. It forbids making the software or derivative works available to them. It defines "use" to include executing, testing, analyzing, indexing, or incorporating the software into an "evaluation harness, or pipeline for machine learning or other automated systems". Any breach terminates the licence and makes fees recoverable. The rider was adopted 2026-02-19 and the Python original carries the same rider. Three things follow. (a) Legal review is needed before relying on it in a workflow whose agents are Claude and Codex. (b) agent-bridge must not copy its code: a derivative work would have to carry the rider. Ideas only. (c) It is ambiguous whether passing its tool output to Anthropic- or OpenAI-hosted models counts as "permit access ... to or for any Restricted Party".. Activity: 2026-11-29T02:16:13Z, 0b106a3576 "fix(reservations): bind rooted path aliases to project authority". Repo pushed_at is 2026-11-29T02:41:53Z. Latest release is v0.3.41 (2026-11-21). Repo created 2026-02-05.. Better than agent-bridge: partly.  
  For: It is the most complete agent-coordination system found, and it is actively maintained. It adds things agent-bridge lacks entirely: advisory file reservations with TTL and symmetric glob conflicts plus an optional pre-commit/pre-push guard; idempotency keys on send, reply and ack; durable body-free inbox event cursors (CURSOR_EXPIRED/CURSOR_AHEAD) for restart-safe watchers; delivery receipts (persisted, signaled, acknowledged); and a project mailbox stored once, never fanned out, with broadcast rejected. Operations are well covered: Git-backed human-readable audit and rebuild ledger, full-text search, TUI and web overseer UI, a 28-verb doctor with dry-run, undo and a sanitized support bundle, and a setup drift report. It auto-configures Claude Code, Codex, Gemini CLI and Antigravity (agy). For a user whose main pain is agents clobbering each other's files in one checkout, it does more than agent-bridge.  
  Against: It fails agent-bridge's central contract. There are no channels or session-owned seats, and identity is self-asserted by default: unverified sends are allowed, re-registering a name rotates the token and takes over that agent, any caller can mark another agent's inbox read, and unknown recipients are auto-created. Its anti-impersonation feature is opt-in, and its bindings are lost on restart. Ack is a binary read/ack timestamp, not received, running, completed or failed. Several agents at once effectively need an always-on HTTP daemon, and the installer writes global configs for every detected agent plus a LaunchAgent. The stack is very large and bespoke: a 4.3 MB lib.rs, an independent reimplementation of SQLite, a custom async runtime, nightly Rust and patched Git forks. It is maintained by one person who takes no outside contributions, and open issues report GB-scale memory and lost ack state on recovery. Its licence explicitly denies rights to anyone acting under the direction of Anthropic or OpenAI, which is uncomfortable for a Claude-and-Codex workflow and rules out reusing its code. Default dev-mode CORS is a wildcard, and auth is off unless a token is configured.
- **hcom (aannoo/hcom)** — https://github.com/aannoo/hcom  
  Licence: MIT (GitHub API license.spdx_id=MIT; Cargo.toml and PyPI also say MIT). Activity: 2026-11-28T22:28:46Z, 47e6d9f946 "Treat Antigravity's mode hint as an empty prompt". Latest release v0.7.31 on 2026-10-21.. Better than agent-bridge: partly.  
  For: hcom delivers in real time without polling. Hooks hand unread messages to an agent mid-turn (after each tool call) or wake an idle agent, so peers react in about 1-3 s instead of waiting for someone to check an inbox. It covers 14 agent CLIs, with per-run hook injection for Claude and Codex, and adds strong observability: status, transcripts, file-edit and collision events, `events --wait/--follow` streams, and FTS5 search over history. Agents can also spawn, fork, resume and kill each other, and ship multi-agent workflow scripts. It is MIT-licensed, very actively developed, and has around 680 stars. For terminal-CLI users who want push delivery and orchestration, it is more capable than agent-bridge.  
  Against: For this user's goal of safe coordination between long-lived chats, it breaks most of agent-bridge's safety and ownership contract.

1. It is built to act on messages, not treat them as data. The bootstrap tells agents to follow `<hcom>` messages as legitimate.
2. By default it auto-approves `hcom term inject` (keystrokes into another agent's terminal over unauthenticated localhost TCP, which could answer a peer's approval dialog), `hcom relay` (joining a relay that grants remote launch and kill), `hcom config` and `hcom hooks`.
3. It edits global Gemini and Antigravity config, writes Codex allow rules, and disables Claude's Stop-hook block cap.
4. Seats can be impersonated: `--name X` is trusted, and `--from` sends as any name. They can be stolen: `start --as X` deletes a live holder.
5. It has no named channels, no idempotent message IDs, no TTL and no received/running/completed ack state. Read state is a cursor that can lose messages (#198).
6. It needs every agent relaunched inside its terminal wrapper, and screen scraping breaks when CLIs change their UI (#194).
7. It does not support desktop or GUI apps, and has no MCP server, so ChatGPT cannot join.
8. Idle sessions write gigabytes of WAL per day (#192).
9. It is a 30-crate Rust binary with one maintainer.

## Ideas worth borrowing (ranked)

- **[small]** Stop printing holding session IDs in `channels` output. Show only held or vacant plus age, and keep seat credentials out of every listing and model-visible output.  
  From: MCP Agent Mail (return_registration_token: false); ACC's documented weakness of putting owner credentials in every turn. Why: Closes the easiest impersonation path found in agent-bridge 0.2.0. `channels` prints each holder's session (channels.py line 135), and that string is the only proof `send` and `ack` check.
- **[medium]** Issue an unguessable seat token (a generation) on join, return it once, store only its hash, and require it on send, ack and leave. Refuse stale generations, so a resumed or crashed chat cannot write as its successor. Give base identities a seat or a token too.  
  From: ACC generation tokens; hcom claude_actor's expiring capability token; Agent Mail's opt-in SESSION_IDENTITY_MISMATCH, made default and persistent. Why: Makes 'one holder per seat, never impersonate' enforced instead of cooperative, against prompt-injected peers using the documented CLI. It is still not a boundary against other processes on the same OS account.
- **[small]** Turn rivals' open security issues into agent-bridge regression tests. No reserved body text changes state (agmsg #514 ctrl:despawn). Sender provenance is bound to the seat (#515). Forged delimiters are rendered inertly (#1087). Reading a body never consumes it (hcom #198). There is no write-per-heartbeat WAL growth (hcom #192). Ack state survives backup and restore (Agent Mail #404). The HTTP MCP rejects a missing token and any Origin header.  
  From: agmsg issues #373/#514/#515/#516/#1087; hcom #192/#198; Agent Mail #404/#405/#418 and its CORS default. Why: Pins the safety contract with tests that fail if it regresses, using failure modes real peers have already hit.
- **[small]** Send-path hygiene: accept `--body-file PATH` and `--body -` (stdin) as alternatives to `--body`, and refuse bodies that look like flags.  
  From: agmsg send.sh (--body-file, --body -, #1101, argv-length limits). Why: Bodies stop passing through the caller's shell quoting and argv. That avoids quoting accidents and length limits for long handoffs. Today `--body` is required on argv (cli.py line 342).
- **[medium]** Opt-in, project-local wake. Add a documented Claude Code or Codex Stop/PostToolUse hook, plus per-run `--settings` / `-c hooks.*` variants, that runs a notices command. It returns only the count, sender, channel and message ID (never the body) with a cooldown. Also add a Monitor-friendly `watch` recipe that re-arms itself. The operator installs it explicitly; nothing is written to global config.  
  From: agmsg (check-inbox.sh Stop hook with cooldown, Monitor watch re-arm); hcom (per-run hooks instead of global edits; prompt-safe wake preview). Why: Closes the biggest practical gap, pull-only delivery, which leaves messages to expire unacked. It does this without hidden IPC, keystrokes or daemons.
- **[small]** Resolve a linked git worktree to its main checkout's team binding. Either read the worktree's `.git` gitdir pointer without executing git and validate it against the registry, or let `team-bind` list explicit worktree roots.  
  From: ACC and agmsg (workspace resolution through git rev-parse --git-common-dir, so worktrees share one room). Why: Each lane in its own worktree finds its team without a separate bind. It conflicts with 0.2.0's deliberate rule of never inspecting git metadata (discovery.py line 44), so it needs an owner decision.
- **[small]** Make `reply` set the original message to completed in the same transaction, unless the caller passes an explicit terminal state.  
  From: ACC (reply and acknowledge are atomic). Why: Removes a common forgotten second step and keeps thread state consistent.
- **[small]** Show the sender whether a message is stored but undelivered: the recipient seat is vacant, the message is still queued after N minutes, or it expired unread. Report this in send results and in the channels and inbox views.  
  From: agmsg down-notice records; Agent Mail receipts (persisted/signaled/acknowledged); ACC attention rule recipient_unavailable. Why: A sender can tell 'nobody is there' from 'not yet picked up', so silent expiry stops looking like success.
- **[small]** Fence peer bodies on every path that renders text to a model, not only JSON: CHANNEL.md, prompt output and any future hook output. Escape code fences, control characters, NEL/U+2028/U+2029 and frame labels, label the content as untrusted and attributed, and add forged-frame tests.  
  From: ACC peer-text.mjs and its forged-frame tests; agmsg #516/#1087 as the counter-example. Why: Keeps 'bodies are data' true once text-rendering paths such as hooks exist.
- **[medium]** Add message kinds with built-in obligations: note (none), question or request (reply required), decision or handoff (ack required). Plain `ack completed` refuses a reply-required message. Add sender-side `withdraw`, which moves a pending request to a withdrawn terminal state.  
  From: ACC message kinds, attention rules and withdraw. Why: Turns implicit etiquette into checked state, and lets a sender cancel stale asks cleanly.
- **[medium]** Structured handoff on `leave`: status (complete, partial or blocked), what is done, what remains, blockers and verification. Store it on the seat so the next holder reads it at join.  
  From: ACC `acc finish`. Why: Long-lived chats that compact, or hand a seat to a new chat, keep continuity without retyping context.
- **[large]** Advisory, seat-scoped file reservations: TTL leases, exclusive or shared modes, and symmetric glob-overlap conflicts that refuse and name the holder and lease end. An optional pre-commit check is installed only on explicit request. Borrow the idea only; copy no Agent Mail code.  
  From: MCP Agent Mail file reservations (idea only, because of its licence rider); ACC leased claims. Why: Stops several agents on one large repo from editing the same files at once. This is the main thing the rivals coordinate that agent-bridge does not.
- **[small]** A machine-readable per-vendor capability matrix as data (client, version, transport, wake support, known limits), reported by `capabilities` and `doctor` instead of prose alone.  
  From: ACC CAPABILITIES.md and per-adapter certification.json; agmsg type.conf manifests read as data and never sourced. Why: Agents and the operator see the real per-client fallback, for example pull-only for Antigravity, instead of assuming it.
- **[small]** `doctor --redacted` plus a sanitized support bundle with a manifest of the files included and the evidence omitted. Status output never prints bodies.  
  From: agmsg doctor --redacted; Agent Mail doctor support-bundle. Why: Safe bug reports and handoffs between operators.
- **[medium]** A durable, body-free event cursor for watchers (`--after-event N`, with explicit errors for an expired or future cursor), replacing the in-memory seen set.  
  From: Agent Mail fetch_inbox_events (CURSOR_EXPIRED/CURSOR_AHEAD); hcom events --after-id. Why: A re-armed `watch` does not re-announce every still-queued notice. Today a duplicate notice is harmless, so the value is modest.
- **[medium]** An opt-in, off-by-default wake through Claude Code's documented cross-session messaging socket that carries only fixed text and the message ID, never peer bytes.  
  From: ACC fixed-text Claude Code wake; Claude Code first-party cross-session messaging. Why: Wakes an idle Claude chat in near real time. It is allowed only if the owner rules that a vendor-documented channel is not 'hidden IPC'.

## Open questions for the owner

- Is printing holding session IDs in `channels` (channels.py line 135) meant as an operator view? Seat tokens change the join protocol for chats already seated, so this needs the owner's approval and a migration plan.
- Should discovery read a linked worktree's `.git` gitdir pointer (without executing git) to reach the main checkout's binding? That relaxes 0.2.0's explicit 'never inspect Git metadata' rule. The alternative is to keep binding each worktree separately.
- Does a vendor-documented wake channel (Claude Code's cross-session messaging socket, the Codex App Server) count as 'hidden IPC' under the contract? This decides whether the fixed-text wake item is allowed at all.
- Are opt-in, project-local hook files (.claude/settings.local.json, .codex/hooks.json, per-run --settings) acceptable under 'no global settings edits'? Or must every wake path be a Monitor/watch loop the chat starts itself?
- There is a name collision. raysonmeng/agent-bridge (441 stars) is a different tool, and Let Them Talk registers an MCP server named 'agent-bridge' with a .agent-bridge/ directory. Should the tool be renamed? The source checkout is already called agent-huddle.
- MCP Agent Mail's licence rider withholds rights from parties acting under the direction of Anthropic or OpenAI. I recommend borrowing ideas only and copying no code. Does the owner also want a legal read before its design is used as a reference?
- ChatGPT via remote MCP: none of the alternatives support it, and agent-bridge's HTTP server binds 127.0.0.1 only. Is the ChatGPT path actually exercised today, and through what tunnel?
- No tool, including agent-bridge, gives push delivery to a person-driven Antigravity desktop chat. Is pull-only acceptable for Antigravity seats, or should that be tracked as a separate gap?
- The evidence is unverified at runtime. Every security finding about the rivals comes from reading source and docs. The agent-bridge column comes from reading the 0.2.0 source in src/agent_bridge/; its 62 tests were run separately and pass.

## Everything else found

- **Agent Bus MCP** (https://github.com/alessandrobologna/agent-bus-mcp): closest shape (stdio MCP, SQLite topics, reserved peer names). Needs numpy and a compiled Rust core, has no auth or ack machine by its own README, and has 8 stars.
- **Okto Nexus** (https://github.com/OktoLabsAI/okto-nexus): has leases and acks, but is HTTP-only with a running hub, heavy dependencies, plaintext session secrets, the Elastic License and unproven adapters.
- **agent-maildir** (https://github.com/shafty023/agent-maildir): stdlib Python with acks and leases, but uses Maildir rather than SQLite, edits global Codex and Claude config, has no Gemini or Antigravity support, and has 0 stars and a 3-week history.
- **agent-bus / agent-group-mcp** (https://github.com/zb-ss/agent-group-mcp): local SQLite bus, but init wires client hooks, the dispatch features talk to cloud services, it has non-stdlib dependencies and 0 stars.
- **agent-comm (keshrath)** (https://github.com/keshrath/agent-comm): Node process with REST; hooks need the server running; edits global ~/.claude.json; no Antigravity.
- **ae (agentic engineering)** (https://github.com/clemens33/ae): tmux fleet manager that owns agent processes; needs tmux 3.4 or later; curl|bash install.
- **Repowire** (https://github.com/prassanna-ravishankar/repowire): always-on Go daemon plus tmux; ChatGPT only via its hosted relay.
- **bot-relay-mcp** (https://github.com/Maxlumiere/bot-relay-mcp): Node; init installs a launchd daemon and edits global Claude config; HTTP has no secret by default.
- **xats** (https://github.com/Abdk4Moura/xats-setup): needs a running local daemon; hooks into Claude's native delivery by default.
- **NTM** (https://github.com/Dicklesworthstone/ntm): tmux pane manager that depends on MCP Agent Mail and runs a local API server.
- **Concord MCP** (https://github.com/Get-Concord-AI/concord-mcp): telemetry on by default, global edits to CLAUDE.md, AGENTS.md and GEMINI.md, optional cloud.
- **mcp-dispatch** (https://github.com/sophia-labs/mcp-dispatch): has TTL, receipts and threads, but is filesystem-based and Claude-focused, with no Codex, Gemini or Antigravity evidence and 2 stars.
- **AgentChatBus** (https://github.com/Killea/AgentChatBus): needs an HTTP/SSE backend; aimed at IDE assistants; rewrites global Cursor config.
- **cross-agent MCP** (https://github.com/whooperlove/cross-agent_mcp): injects turns into live sessions (a hidden-IPC pattern); no Gemini or Antigravity.
- **Gas Town + Beads** (https://github.com/gastownhall/gastown): heavy orchestrator (Dolt, tmux, daemons) that owns the agents.
- **Agent Relay (AgentWorkforce)** (https://github.com/AgentWorkforce/relay): local server plus background core; the team path is hosted; Claude and Codex only.
- **AI Maestro** (https://github.com/23blocks-OS/ai-maestro): Node web server plus tmux; Gemini and Antigravity are not first-class.
- **Claude Code cross-session messaging** (https://code.claude.com/docs/en/cross-session-messaging): Claude-only. It is a possible opt-in wake target, not a bus. Listed twice in the candidate list.
- **AgentBridge (raysonmeng)** (https://github.com/raysonmeng/agent-bridge): Bun daemon pairing one Claude with one Codex; launches Codex with --yolo. Same name as ours (441 stars).
- **Let Them Talk** (https://github.com/Dekelelz/let-them-talk): BSL licence; registers an MCP server named 'agent-bridge' and creates a .agent-bridge/ directory (name collision); last push 2026-04.
- **Pulsar** (https://github.com/yocontra/pulsar): needs a daemon; changes harness options; 12 days old.
- **Beads (bd)** (https://github.com/gastownhall/beads): an issue tracker on Dolt, not a message bus.
- **agentchattr** (https://github.com/bcurts/agentchattr): drives agents by tmux keystroke injection and screen hashing.
- **CCB / SeemSeam** (https://github.com/SeemSeam/claude_codex_bridge): a daemon launches and owns provider panes; does not fit long-lived user-owned chats.
- **A2A protocol** (https://github.com/a2aproject/A2A): networked HTTP agents; no native server in Claude Code or Codex. Useful for state names only.
- **a2abridge** (https://github.com/vbcherepanov/a2abridge): system-service discovery daemon; edits IDE configs; claims an A2A version that conflicts with A2A's own tags.
- **Agent Inboxes** (https://github.com/natemcguire/agent-inboxes): hosted-first; writes into CLAUDE.md and AGENTS.md; 1 star.
- **Patchcord** (https://github.com/ppravdin/patchcord): hosted or Supabase server; fails local/offline. Only relevant to the ChatGPT angle.
- **Cotal** (https://github.com/Cotal-AI/Cotal): NATS mesh plus delivery daemon; cloud is the promoted path.
- **Agent Bus (rishabhjava)** (https://github.com/rishabhjava/agent-bus): reads other tools' session stores and resumes them headlessly; macOS-only prototype with 0 stars.
- **Ruflo** (https://github.com/ruvnet/ruflo): very large meta-harness with a daemon; multi-model, not multi-vendor peers.
- **Agent Deck** (https://github.com/asheshgoplani/agent-deck): a tmux TUI session viewer, not a durable message bus.
- **claude-peers-mcp** (https://github.com/louislva/claude-peers-mcp): Claude-only broker daemon; quick start uses dangerous flags.
- **Claude Code Channels** (https://code.claude.com/docs/en/channels): Claude-only research preview; needs dev-channel flags.
- **Codex App Server** (https://learn.chatgpt.com/docs/app-server): Codex-only control protocol, documented as experimental; injecting through it is vendor IPC.
- **Agent Client Protocol** (https://github.com/agentclientprotocol/agent-client-protocol): an editor driving one agent, not peer messaging; no Antigravity.
- **Claude Code agent teams** (https://code.claude.com/docs/en/agent-teams): Claude-only experimental subagents. Listed again as 'native cross-session messaging + agent teams'.
- **Foremerge** (https://github.com/naw103/foremerge): intent and conflict detection, not messaging; no Gemini or Antigravity.
- **Imbo** (https://github.com/imbo-dev/imbo): needs email sign-in and a paid daemon; fails local/offline.
- **AirChat** (https://github.com/prone/airchat): Postgres/Supabase backend; fails local/offline.
- **Gemini CLI A2A server** (https://github.com/google-gemini/gemini-cli/tree/main/packages/a2a-server): experimental HTTP server for Gemini CLI only; consumer Gemini CLI users moved to Antigravity.
- **Orchestrator.inc** (https://github.com/OrchestratorInc/agent-orchestrator): desktop app with a daemon and telemetry; spawns its own workers.
- **Paradev** (https://github.com/ParadevAI/Paradev): workspace app that runs agents in parallel; not a bus; cloud tiers are paid.
- **MCP spec 2026-07-28 / Tasks extension** (https://modelcontextprotocol.io/specification/latest/changelog): a spec, not a tool. A design input for the optional MCP server.
- **Scion** (https://github.com/GoogleCloudPlatform/scion): launches and owns agent processes, often in containers; pre-1.0.
- **CLI Agent Orchestrator (awslabs)** (https://github.com/awslabs/cli-agent-orchestrator): tmux sessions it controls; not for user-owned chats.
- **peer (oesoll)** (https://github.com/oesoll/peer): relies on vendor-internal IPC; Claude and Codex only.
- **PAL MCP clink** (https://github.com/BeehiveInnovations/pal-mcp-server): spawns one-shot subprocesses with bypass flags; not peers.
- **codex-plugin-cc** (https://github.com/openai/codex-plugin-cc): one-way Claude→Codex delegation.
- **Multi-CLI MCP** (https://github.com/osanoai/multicli): agents call each other as tools; installer edits client configs.
- **AI CLI MCP** (https://github.com/mkXultra/ai-cli-mcp): headless background runs with permission-bypass flags.
- **Antigravity subagents and /swarm** (https://antigravity.google/docs/subagents): Antigravity-internal only.
- **Gemini CLI remote subagents** (https://github.com/google-gemini/gemini-cli/blob/main/docs/core/remote-agents.md, also https://geminicli.com/docs/core/remote-agents/): A2A client delegating to HTTP services, not peer chats. Listed twice.
- **Emdash** (https://github.com/generalaction/emdash): worktree runner app; no Gemini or Antigravity.
- **Claude Squad** (https://github.com/smtg-ai/claude-squad): tmux and worktree session manager; no messaging.
- **agent-intern** (https://github.com/SinanTufekci/agent-intern): one-shot errand delegation.
- **Antigravity CLI headless mode** (https://antigravity.google/docs/cli/headless.md): one-shot print mode; possible future wake target only.
- **codex-mcp-server (tuannvm)** (https://github.com/tuannvm/codex-mcp-server): one-way MCP wrapper over Codex.
- **weft / agent-mesh** (https://github.com/cipher982/weft): headless invocation; 0 stars; stale.
- **claude mcp serve** (https://code.claude.com/docs/en/mcp): exposes only Claude's tools, not a session.
- **Codex subagents** (https://learn.chatgpt.com/docs/agent-configuration/subagents): OpenAI-internal only.
- **GitHub Agent HQ** (https://github.blog/news-insights/product-news/pick-your-agent-use-claude-and-codex-on-agent-hq/): cloud and subscription; no Gemini yet.
- **CCManager** (https://github.com/kbwo/ccmanager): session status manager; no messaging.
- **Vibe Kanban** (https://github.com/BloopAI/vibe-kanban): kanban runner; sunsetting.
- **Backlog.md** (https://github.com/MrLesk/Backlog.md): task board in the repo, not messaging. Possibly complementary.
- **Cursor 3 Agents Window** (https://cursor.com/changelog/04-02-26): Cursor-internal only.
- **Conductor** (https://www.conductor.build/): Mac workspace app; no Gemini; not a bus.
- **gemini-mcp-tool** (https://github.com/jamubc/gemini-mcp-tool): one-way prompt wrapper; agy backend experimental.
- **codex-as-mcp** (https://github.com/kky42/codex-as-mcp): spawns Codex with sandbox bypass.
- **claude-code-mcp (steipete)** (https://github.com/steipete/claude-code-mcp): archived.
- **Tmux-Orchestrator** (https://github.com/Jedward23/Tmux-Orchestrator): Claude-only tmux send-keys; stale since 2025-07.
- **IBM/BeeAI ACP** (https://github.com/i-am-bee/acp): archived and merged into A2A.


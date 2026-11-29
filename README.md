# Agent Huddle 0.3.0

Coordinate local agents through durable SQLite messages, named channels and session-owned seats. Runs on Python 3.10+ with no third-party runtime dependencies. Start with **START_HERE.md** for the handoff, **AGENTS.md** for installation, or **DEVELOPING.md** to change the code.

**Using Antigravity, Claude, Codex, or a cloud agent?** See [PROVIDERS.md](PROVIDERS.md) for the local launcher, optional MCP tools, and cloud connection requirements. The core installer works offline; the MCP adapter is an optional extra.

## Say “join the team” from a project

The owner registers each project once. Example: the workspace is the current repository, the roster uses provider names, and `release` is its owner-assigned default channel. Run the bootstrap from the extracted ZIP, substituting the actual workspace and persistent local paths:

```sh
python3 bootstrap.py --install-dir "/path/to/private/runtime" --root "/path/to/private/team-mailbox" --project demo --agent codex --agents codex claude gemini --bind-workspace "/path/to/repo" --default-channel release --add-agent-guidance
```

This installs the verified runtime, binds a data-only team descriptor, and puts a small join launcher and discovery skill in the project. The optional guidance flag adds a marked pointer to the project's AGENTS.md, CLAUDE.md and GEMINI.md, preserving existing content. Inspect those changes before sharing them. The launcher and any absolute paths in the local binding belong to this machine. Other machines need their own installation and mailbox. Setup does **not** join a seat.

After binding, open a provider agent in that workspace and ask: **“Join the team.”** Agents following the skill run the local launcher. Codex hosts that expose CODEX_THREAD_ID can simply run `python3 .agent-huddle/join.py`; other hosts supply their own role and stable chat ID or use `--agent claude --new-session` on the first join and retain the returned ID in that conversation. The owner does not have to supply these on every join. Provider adapters may set HUDDLE_AGENT and HUDDLE_SESSION per conversation. Do not store a session ID globally or set it in a shared shell profile. If the roster uses roles instead of provider names, set explicit aliases at registration (for example `--agents builder reviewer --agent builder --alias codex=builder --alias claude=reviewer`).

- `team-info` run from a project subdirectory shows the binding without joining. Discovery stops at the nearest Git worktree boundary and refuses an invalid binding. On POSIX it also stops before an ancestor directory that the caller does not own or that others can write (group-writable is accepted only when the directory's group is the caller's own private group, one named for the caller with no other members, as Linux umask-002 setups use; a shared group such as macOS `staff` never qualifies), and refuses a marker directory, descriptor or mailbox root owned by another account. It never searches other repositories for live mailboxes.
- `team-join` resumes this session's seat first. If there is no existing seat, it uses an explicitly requested channel, then the registered default, then the only vacant match. It does not switch an existing session to another channel or take an occupied seat. If several choices remain, it lists them and asks for the channel only.
- To ask for a named channel: **“Join channel review.”** To leave: issue the explicit leave command with your own session. No watcher or outbound message is started by joining.
- A raw bundle extracted into an unrelated folder is not an authority to choose a target. Use the intended bound workspace or its local launcher. Hosts that load neither skills nor project instructions need the one-line pointer once. Read-only/cloud-only hosts cannot join a local mailbox they can't reach.

## First exchange

After bootstrap, use the full command prefix in the generated context. These short examples assume the installed `agent-huddle` executable is on PATH. The global `--root` goes before the subcommand. The root below is a new private local directory; only run the first command for a new project:

```sh
agent-huddle --root ./mailbox init --project demo --agents builder reviewer
agent-huddle --root ./mailbox doctor
agent-huddle --root ./mailbox join --project demo --agent builder --channel release --session builder-01
agent-huddle --root ./mailbox channels --project demo --agent reviewer
agent-huddle --root ./mailbox send --project demo --sender builder-release --session builder-01 --recipient reviewer-release --id review-001 --body "Please review the requested change."
```

In the separate reviewer's session, using the same physical mailbox:

```sh
agent-huddle --root ./mailbox join --project demo --agent reviewer --channel release --session reviewer-01
agent-huddle --root ./mailbox inbox --project demo --agent reviewer-release
agent-huddle --root ./mailbox ack --project demo --agent reviewer-release --session reviewer-01 --id review-001 --state received
```

Acknowledgement does not execute a task. When the reviewer starts, acknowledge `running`; when finished, reply via `send --reply-to review-001` with a new ID and record `completed` or `failed`. Release the seat with `leave` when done. A channel seat receives messages before being joined. Only its holding session may send or acknowledge as that seat. Base identities remain available for the original channel-free workflow. A session may hold one channel seat per project, and a seat may have one holder. A base that a roster edit names like a held seat still needs that seat's session to send or acknowledge. Do not add a base agent named like an existing `<base>-<channel>` seat: nothing guards an unheld seat's mail from such a base, and `channels` reports the collision as a skipped channel. Joined-seat discovery and checks are cooperative under a single trusted OS account; message privacy from other processes using that account is not enforced.

## Tools for hosts and operators

| Command | What it answers | What it can change |
| --- | --- | --- |
| `team-info` / `team-join` | Which huddle belongs to this workspace, and which seat is assigned? | Info reads the descriptor; join claims exactly one seat transactionally. |
| `capabilities` | What commands does this installed CLI expose? | No mailbox required. |
| `doctor` | Is this portable store readable and compatible, with valid SQLite and foreign-key checks? | Opens the existing database read-only; no init, migration, or message retirement. On a WAL-mode store, SQLite itself creates any missing `mailbox.sqlite3-wal`/`-shm` sidecars in the mailbox directory; the receipt lists them as `sidecars_created`. Does not prove write permissions or peer liveness. Ordinary commands also refuse an incompatible existing layout before writing. |
| `channels --project P [--agent BASE]` | Which active channel seats are occupied or waiting? A channel whose seats collide with the current roster is skipped with a warning on stderr. | Normal mailbox startup and retention apply. |
| `prompt --project P --channel C` | What instructions identify this channel for a partner? | No mailbox maintenance. Optional output file for handoff; see help. |
| `backup --out NEW_DIR` | Can I create and validate a separate portable mailbox snapshot? | Writes the snapshot only to the explicit new backup destination; contains message data. Reading a WAL-mode source can make SQLite create its `-wal`/`-shm` sidecars in the mailbox directory; the receipt lists them as `source_sidecars_created`. |

For an existing 0.2 mailbox:

```sh
agent-huddle capabilities
agent-huddle --root ./mailbox doctor
agent-huddle --root ./mailbox backup --out ./release-cut-backup
agent-huddle --root ./release-cut-backup doctor
```

Use a trusted local disk and a new private destination outside the mailbox. Pause roster edits while backing up. The parent of the new destination directory must already exist. Wait for exit 0 and verified: true before using the snapshot. SQLite supplies database snapshot consistency; the accompanying JSON configuration is a separate file. A backup preserves retained content and seat assignments; control its access and retention separately. To rehearse recovery, put a copy in an isolated directory, run doctor, then use an explicitly authorized test consumer. Do not start real consumers on both the source and restored store. Stop old consumers and explicitly switch clients to the validated root when performing a real cutover.

## Delivery and data lifetime

- Status: queued → received → running → completed or failed; queued → failed and received → failed also allow rejection, even after expiry. Repeating a state is harmless. The actual holder supplies its session ID on channel send/ack. New work and replies stay within their channel.
- Retries reuse the same project, message ID, sender, recipient, reply link and body. Changing payload under that ID fails. TTL (default one hour; maximum 24 hours) is never refreshed on retry. No exactly-once guarantee for external work: inspect effects after a crash.
- Messages are limited to 65,536 UTF-8 bytes. Expired work cannot be claimed or started; running work may finish. Regular mailbox operations retire terminal bodies and acknowledgements after 24 hours; small routing tombstones prevent replay and preserve reply links. A never-claimed queued body is retired the same way 24 hours after it expires. Received or running work is retained even if expired.
- `watch` shows unexpired queued IDs only and never claims or executes anything. It runs for at most 25 minutes, emitting a given ID once per invocation. Exit 3 means timeout without a notice. Operational failures exit 2; an interrupt (Ctrl-C) exits 130; normal success exits 0. CLI arguments and help use argparse; successful operational output is JSON, with non-ASCII text escaped when stdout is not UTF-8. Capability discovery isn't a host plugin or MCP registration.

## Upgrading from 0.2

0.3.0 renames agent-bridge to agent-huddle: the Python package (`agent_huddle`), the CLI (`agent-huddle`, `agent-huddle-mcp`), the MCP server and its `huddle_*` tools, the environment variables (`HUDDLE_*`, `AGENT_HUDDLE_MCP_*`) and the workspace folder (`.agent-huddle/`). The mailbox database format is unchanged, so an existing mailbox root keeps working with the new CLI; the default root is now `~/.agent-huddle`, so name an existing root with `--root`. Re-run the bind step so the workspace gets `.agent-huddle/`, using a new `--install-dir` because the installer does not adopt a 0.2 runtime directory. Re-binding leaves the 0.2 files in place: delete the workspace's `.agent-bridge/` folder and `.agents/skills/agent-bridge/`, and remove the `<!-- agent-bridge:workspace-join:start -->` … `end -->` block from AGENTS.md, CLAUDE.md and GEMINI.md, so agents see only the new launcher.

## Migration and compatibility

A new private root is the safest first installation. The portable version reads an explicit `config.json` with version 1 and a project → agent-list mapping (see examples/config.json). No named project, old chat UUID, workstation path, owner-specific seat exemption, or grace period for cross-channel replies is embedded in this distribution.

For a portable 0.1 store: stop the old consumers, preserve the original, and make an offline copy of the whole private root while no writer holds it. On the **copy**, run `agent-huddle --root COPY init` without roster arguments, then `doctor`. Initializing the copy creates the new schema objects and invokes ordinary retention, which can retire old terminal message bodies; keep the unmodified original. Verify representative messages and project routing before any switch. Do not run both generations on the same live store.

A machine-specific bridge without config.json is not an automatic migration target. Preserve an untouched backup, supply an explicit roster on a disposable copy, and examine any identity that could denote both a configured base and a channel seat. Resolve legacy aliases with the owner rather than recreating implicit session exemptions. If you cannot represent a prior assignment unambiguously, use a fresh root and finish pending work on the old bridge. No live upgrade or registry publishing is performed by this ZIP.

## Design references

- [SQLite transactions](https://www.sqlite.org/lang_transaction.html): seat acquisition and message writes are serialized in a write transaction.
- [SQLite URI modes](https://www.sqlite.org/uri.html) and [PRAGMAs](https://www.sqlite.org/pragma.html): the diagnostic uses a read-only connection; physical database checks and foreign-key checks answer different questions.
- [SQLite online backup](https://www.sqlite.org/backup.html): snapshot using the database API rather than copying just the main file from an active store.
- [Agent Skills specification](https://agentskills.io/specification) and [client discovery guidance](https://agentskills.io/client-implementation/adding-skills-support): one task-specific skill, with explicit file-based instructions for hosts without discovery.

See NOTICE.md for distribution terms. Choosing a public license remains the owner's decision.

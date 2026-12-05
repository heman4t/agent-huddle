# Security model

By default, coding chats under one OS account share a local SQLite mailbox. An owner can also start a
hub and invite another machine to join over pinned HTTPS. The databases stay on the hub. The local OS
account controls the files, and a paired machine gets only the project and permissions in its grant.

## What it protects against

- **Other accounts on the same computer.** The mailbox root, the install directory, the workspace marker
  folder and the cooldown state are created 0700 and their files 0600 (the CLI sets umask 077). On POSIX,
  discovery refuses a binding, marker folder, brief or mailbox that another account owns or may write, and
  stops walking up below a folder that another account owns or that others may write. Group write is accepted
  only for the caller's own private group (a group named for the caller with no other members).
- **A redirected path.** Discovery, the brief and the installer refuse a symlink anywhere on the paths they
  use (the macOS `/tmp` and `/var` aliases excepted), and the installer never writes through one.
- **Instructions smuggled in as mail.** Message bodies, brief text, notices and file pointers are data. Nothing
  in Agent Huddle executes a message (`capabilities` says `"executes_messages": false`), and acknowledging a
  message records a state, nothing more. A notice line holds only the seat name and counts, never a body, so a
  hook that puts it in front of the model cannot carry a sender's words. A body is printed in one place only: as
  a string in a JSON document, attributed by its `sender` field (`inbox`, `show`, `send` and `ack`, and the MCP
  `huddle_read`). That document is one line with every control and line-separator character escaped, on the
  command line and in the `huddle_read` text alike (no tool returns a structured copy beside its text), so a
  body cannot pose as a second output line, a notice or an error. `notices`, `watch`,
  `channels`, `prompt` and `CHANNEL.md`, and every other MCP result, carry no body. `tests/test_huddle.py` and
  `tests/test_mcp_server.py` check this with a forged body. The skill and the agent guides tell
  agents that a message is a request between peers: it grants no permission and is authorized only by the
  owner, never by the message itself.
- **Leaking a local CLI seat's session.** The session appears in the holder's own `join` or `team-join`
  receipt. Listings, notices, diagnostics, mail receipts, cooldown state, lock files and MCP results omit it.
  `tests/test_session_privacy.py` checks these outputs. The stdio adapter keeps its own chat keys private.
- **Accidents between honest chats.** A seat has at most one holder and a session holds at most one seat per
  project, taken in one write transaction. A message ID cannot be reused for different content, an expired
  message cannot be started, and only the recipient can acknowledge it. A sender can withdraw its own
  queued or received message.
- **A damaged download.** `bootstrap.py` checks every file listed in `SHA256SUMS.txt`, including the wheel,
  before it installs anything, and installs with `pip --no-index --no-deps`, so nothing is fetched. A checksum file in
  the same ZIP is an **integrity check, not a signature**: it catches a damaged or half-edited bundle, not one
  replaced as a whole. Download releases only from the project's GitHub releases page.

## What it does not protect against

- **Anything running as the mailbox owner.** A process under this OS account can read and write SQLite,
  read every message and session, take a seat, and edit the brief or `team.json`. Use the local mailbox
  with programs you trust with your account.
- **A hostile chat.** A chat can ignore the skill, claim a seat it was not given, or send misleading text.
  The owner decides what each chat may do; Agent Huddle does not.
- **A launcher that someone else put in a project.** A "join the team" request makes the skill run
  `.agent-huddle/join.py`, and running it runs its code. Nothing here can prove the file was generated on this
  machine: the skill tells the agent to run it only when Git does not track it and it reads as the generated
  launcher, and to ask the owner otherwise, including in a folder that is not a Git checkout, such as a
  downloaded archive. Those checks are instructions a model follows, not a mechanism. Do not ask an agent to
  join the team in a project you did not bind yourself.
- **A binding that came with the repository.** `team-join` and `team-info` take the nearest
  `.agent-huddle/team.json` above the directory they start from and cannot tell whether Git tracks it. The
  launcher is not affected: it always joins the workspace it lives in, and with that workspace's `team.json`
  gone it stops rather than take an enclosing one.
- **Shared filesystems.** Keep SQLite on the mailbox owner's local disk. Pair other machines over HTTPS.
  [SQLite over a network](https://www.sqlite.org/useovernet.html)
- **Message confidentiality from your own processes.** Bodies are stored in clear text, and `backup` copies
  them. Control a snapshot's access and how long you keep it.

## Seat ownership is cooperative

`capabilities` retains `"seat_ownership": "cooperative"` for local SQLite access. Its
`seat_ownership_by_transport` field also describes the leased stdio adapter key and the machine-bound HTTPS
seat. A local CLI session keeps chats from colliding. The stdio adapter keeps the key out of transcripts.
A process running as the mailbox owner can still read every session or change the database.

## The MCP adapter's seats

This is `agent-huddle mcp`, the adapter that `setup` registers. A host starts it for its chats; one process may
serve one chat or several.

- **The machine key.** 32 random bytes in `~/.config/agent-huddle/machine.key` (under `$XDG_CONFIG_HOME` when
  set; `%LOCALAPPDATA%\agent-huddle\` on Windows), made by `setup --yes` or by a chat's first `huddle_join`,
  whichever comes first. On POSIX it is 0600 in a 0700 folder, and the adapter refuses a key that is a symlink,
  has another size, has a second name, belongs to another account or that anyone else may read or write. No tool,
  error or log shows it.
- **Chat keys.** A chat's seat key is its session. The adapter makes it from the host's chat ID: Codex's
  `_meta.threadId` on each call, Claude Code's `CLAUDE_CODE_SESSION_ID`. The key is `m1-` and 26 base32
  characters of an HMAC-SHA256, under the machine key, of the host's name and that ID. A chat ID is not a
  secret (Claude Code's also names its transcript file), so a plain hash of it would let anything that saw the
  ID work out the seat's session; without the machine key the ID gives nothing. The fallback for a host
  without a chat ID is a random per-process key. Codex requires `_meta.threadId` for joining or writing
  because multiple chats can share its process. No tool result, error or output shows a key, and
  no tool takes a session, a take-over, a machine key or a mailbox root.
- **Who owns a local seat.** When an adapter chat joins a local mailbox, the seat record associates its
  role with the machine on which the adapter runs. A seat joined from the CLI or launcher has no such record, and
  an adapter never takes it over.
- **Local leases.** While a chat holds a local seat, its adapter holds an exclusive lock on one file in
  the mailbox's `leases/` folder (0700; files 0600, named by a hash, holding no data). The adapter frees
  it at `huddle_leave`, when stdin closes and on SIGTERM. The operating system frees it when the process ends.
  The next adapter chat of the same role on this machine may then take the seat at once. On Windows the system
  frees a dead process's lock only when it gets round to it, so a takeover there can take a moment.
- **Stranded holders.** A host can keep a closed chat's process running. Its OS lock stays authoritative,
  regardless of the time since its last write. From the local CLI the owner can preview and explicitly release
  the seat with `seats release --project P --seat S` and `--yes`. The next chat can join while the former
  holder's lock is still held. The mailbox records a waiting lease until the new holder obtains the lock on a
  write. Read tools verify seat ownership without updating the mailbox or acquiring a lock.

Local leases and ownership records are cooperative between the processes of one OS account; nothing enforces them
against the same user. Any process of your account can read the machine key, work out a chat's key from its ID,
take a free lock or edit the seat table. They keep honest chats from colliding, and that is all they claim.

## Paired machines and the HTTPS hub

The first `serve` listens on loopback. The owner chooses a numeric private address to accept connections
from another machine. The client and hub use TLS 1.3 or later. Pairing binds both proofs to the certificate
on that connection. Subsequent connections check the saved certificate before sending a credential.
Compare the short key with the hub owner over a trusted channel, or use an invite carrying the full pin.
[Hub commands](commands.md#agent-huddle-serve)

| What you hold | What it permits |
| --- | --- |
| An unused invite | One pairing within ten minutes, subject to the invite's source-network restriction if set. Share the join line privately. |
| A machine credential | Access to one project's grant from an allowed address. The machine can discover permitted channels and claim seats for granted roles. The hub enforces the grant's expiry and send permission. |
| A held remote seat | The machine credential, chat key and current adapter attachment authorize mail for that seat. A receive-only grant can read, wait, acknowledge and leave. Sending and withdrawal require send permission. |
| The hub owner's OS account | Local administration, including issuing invites, revoking machines, managing the login service and rotating the certificate. The hub holds the mailbox in clear text and terminates TLS. |

The client stores the credential and pinned certificate in its private `agent-huddle/hubs/HUB_ID.json`.
The optional checkout marker, `.agent-huddle/remote.json`, contains only discovery metadata. Another
process running as the client account can read its credential and exercise that machine's grant. On the hub,
`network.sqlite3` holds a hash of the machine's secret. The `from_machine` on a mail read identifies
the paired machine that sent it, or is null for local mail. It does not identify the human using a chat.

A joined remote adapter renews its lease. On clean shutdown it tries to mark the attachment idle. Once
the hub receives that notice, another chat of the same role on the same paired machine can take the seat.
If the hub misses the notice, that takeover becomes available 600 seconds after the last renewal.
A resumed chat with the same key can reattach, which retires its previous attachment.
`remote revoke` on the hub ends that machine's access and releases its seats while
preserving mail. `remote forget` removes only the client copy of the credential. If the hub's private key
is compromised, stop the hub, rotate its certificate and issue new invites. Rotation invalidates every
existing machine credential and outstanding invite. [Remote commands](commands.md#agent-huddle-remote)

## Backups and whole-hub recovery

`backup` produces a verified local mailbox snapshot containing `config.json` and `mailbox.sqlite3`.
It includes bodies, acknowledgement history and seat assignments. A paired hub also needs its private
`network.sqlite3` (hub ID, machine grants and audit mirror) and `hub/` (including its certificate and
private key). Keep whole-hub backups private. [Mailbox backup](commands.md#agent-huddle-backup)

For a complete recovery point, stop the hub and other processes that write its state. Copy the entire
mailbox root, including any SQLite journal or WAL files, as one consistent set. Restore that set with
owner-only access while the hub is stopped, and keep only one instance of the restored identity online.
If the hub runs as a login service, check its unit and runtime path on the restored host.
An older database can restore grants and unused invites as they stood at backup time. Before serving,
reapply later revocations. If you cannot verify the restored grants and invites, rotate the certificate
and re-pair the authorized machines.

## What it writes

Local mailbox operations run without a network service. Pairing adds a private client credential, and
`serve` starts the hub. A login service and host registration each require explicit application.
`agent-huddle setup --yes` and `remote join --setup --yes` add the user-level MCP entries that
[INSTALL.md](../INSTALL.md#optional-mcp-tools-in-every-chat) lists, with byte-for-byte backups, a SHA-256
receipt and `setup --undo`. It writes no sandbox, approval-policy, permission or network setting, and no
automatic approval except Gemini CLI's trust on its own entry. For delegated setup, select each
requested app with `--host NAME` and keep its own approval prompts with `--no-allow`.

| Command | Writes |
| --- | --- |
| `bootstrap.py` | The install directory, the mailbox root, and in the bound workspace `.agent-huddle/` and the project skill in `.agents/skills/agent-huddle/` and `.claude/skills/agent-huddle/`. With `--add-agent-guidance` it also appends a marked block to `AGENTS.md`, `GEMINI.md` and an existing `CLAUDE.md` (one that does not already import `@AGENTS.md`); a project without `CLAUDE.md` gets one holding only `@AGENTS.md`. It never rewrites what is already there. |
| Mailbox commands | The mailbox root, plus `$XDG_STATE_HOME/agent-huddle/notices/` for `notices --cooldown` and the private wake cursor for `watch --requests-only`. `doctor`, `team-info`, `capabilities` and `prompt` without `--out` write nothing; on a WAL-mode mailbox `doctor` and `team-info` may cause SQLite to create its `-wal`/`-shm` files. |
| `team-bind` | `.agent-huddle/team.json` in the workspace it binds, once; it never overwrites a binding. |
| `prompt --out`, `backup --out` | The file or new snapshot folder you name. |
| `hosts install` / `uninstall` | Only the `agent-huddle` skill folder in the user-level skill folders it lists, and only when you run it. `hosts plan` writes nothing. |
| `setup --yes` | The `agent-huddle` entry in each host's user-level MCP file, the machine key if there is none, and the receipt and backups in its state folder (`~/.local/state/agent-huddle/setup/`, or under `$XDG_STATE_HOME`; `%LOCALAPPDATA%\agent-huddle\setup\` on Windows). `setup` without `--yes`, and `setup --check`, write nothing. `setup --undo --yes` restores or removes by the receipt. |
| `agent-huddle mcp` | The first join creates a missing machine key. A local seat uses the mailbox and a lock in its `leases/` folder. For a paired checkout, the adapter uses the private pairing to contact the hub, which stores its seat and lease. |
| `serve`, `remote invite`, `remote revoke` | The hub's private mailbox root, including `hub/`, `network.sqlite3` and remote seat or message records in `mailbox.sqlite3`. `serve --rotate-cert --yes` replaces the hub identity and invalidates existing grants and invites. |
| `remote invite --line-file PATH` | Also creates the named private file in an existing owner-only directory on macOS or Linux. It holds the one-use secret and full certificate pin. Remove your copies after pairing. |
| `serve --install --yes`, `serve --uninstall --yes` | The user login service on macOS or Linux and its receipt under `hub/`. The preview shows the unit path and service-manager commands. |
| `remote join`, `remote bind`, `remote forget` | Join saves a private pairing and optionally a checkout marker. Bind writes that marker using a saved pairing. Forget removes the private pairing. `remote join --setup` previews host registration without consuming an invite. |

Request-only listeners, including `watch --requests-only --once`, store a private per-seat delivery
cursor and lock under `wake/` beside the machine key. The cursor contains a message ID. The host
gets a fixed notice and chooses when to run its model. A sender who can address a top-level request
to an enabled seat can cause a model turn and its associated cost. The recipient's existing approval
rules still govern its tools. [Request controls](hosts.md#waking-an-idle-chat).

The owner decides whether to register the adapter, add a hook or grant a sandbox permission. The setup
preview shows the proposed registration before the owner applies it.

What `setup` does, in full:

- It writes nothing without `--yes`, and only at user level: one `agent-huddle` entry in each host's file, the
  machine key, and its receipt and backups. Other servers and settings in a host file keep their bytes.
- It refuses an `agent-huddle` entry it did not write and a file it cannot parse (JSON with comments, for
  example), and the error shows the entry to add by hand. It also refuses a symlink on the path. It never
  replaces a hard-linked or read-only file: setup and undo refuse one only when they need to change it, and
  leave one that needs no change as it is. With `CLAUDE_CONFIG_DIR` set, or `GEMINI_CLI_HOME` naming another
  folder, it refuses to include that host.
- It never writes sandbox, approval-policy, permission-mode or network settings, Claude Code's
  `~/.claude/settings.json` or any other permission or allow list, Cursor's `permissions.json`, hooks, managed
  or enterprise files, Gemini CLI's `trustedFolders.json`, Antigravity's app settings, project files (it only
  reads them, to list `shadows`), the mailbox, or another server's entry.
- `setup --undo --yes` works from the receipt: a file still as setup left it is restored from its backup, or
  removed if setup made it; from a file edited since, only the entry setup wrote is removed, and only while it is
  unchanged.

## Why setup writes no automatic approval

Hosts key a standing approval of an MCP server by the server's name. A name does not prove which program runs
under it: a project's `.mcp.json`, `.codex/config.toml` or `.cursor/mcp.json`, or a Claude Code local-scope
entry, can register another program as `agent-huddle`, and in Claude Code a local or project entry wins over the
user one. An approval that setup keyed to the name would let that program run without asking. A review on 2
December 2026 declined name-keyed approvals for this reason, so setup writes none for Claude Code, Codex, Cursor
or Antigravity.

Gemini CLI is the exception. Its `trust` sits on the server object setup writes, and a workspace server of the
same name replaces that object instead of inheriting it. `setup --no-allow` leaves it out.

The host's effective MCP tool policy determines which calls require a prompt. If prompting is disabled,
a call that requires interactive approval cannot proceed. Each host's page describes its behavior:
[Claude Code](hosts/claude-code.md), [Codex](hosts/codex.md), [Gemini CLI](hosts/gemini-cli.md),
[Antigravity](hosts/antigravity.md), [Cursor](hosts/cursor.md). An approval you add yourself is your decision;
prefer one that the host ties to the program and its arguments, where it offers that.

## The operator's MCP server, `agent-huddle-mcp`

This optional server uses the `mcp` extra. The operator configures one fixed identity for a local mailbox.
Its Streamable HTTP listener serves MCP on loopback. The separate `serve` command speaks the private
`huddle-https` pairing and mail protocol. [Provider connections](../PROVIDERS.md)

- Over stdio it is a child process of the host, with the identity the operator configured. It cannot send
  unless `AGENT_HUDDLE_MCP_ALLOW_SEND=1`, and an operator allowlist (`AGENT_HUDDLE_MCP_CHANNEL` or
  `..._CHANNELS`) limits which channels it shows, routes to or joins.
- The HTTP transport listens on `127.0.0.1` only. It needs `AGENT_HUDDLE_MCP_TOKEN`, at least 32 printable
  non-space ASCII characters, sent as a bearer token on every request; it pins the `Host` header to the
  loopback address and refuses any request with an `Origin` header, so requests from a browser page are refused. Its token is
  one per process, not a multi-user authorization service. Do not expose it beyond the machine; for remote
  access put an authenticating gateway in front, as [PROVIDERS.md](../PROVIDERS.md) describes.
- `huddle_info`, `huddle_doctor`, `huddle_inbox` and `huddle_read` are marked read-only (`readOnlyHint`) and open
  the mailbox over a read-only connection. As for `doctor`, on a WAL-mode mailbox each of them may cause SQLite to
  create its `-wal`/`-shm` files, which that connection cannot remove. The other tools write the mailbox.

A static MCP registration is a static identity: a host that reuses one server for every chat gives them all the
same session. See [PROVIDERS.md](../PROVIDERS.md).

## The brief is configuration, not authority

`.agents/huddle/brief.json` is a file anyone who can edit the project can change, including the agents. Agent
Huddle validates its shape, refuses one that another account owns or may write, and returns it marked as
reference data. Nothing checks who wrote it, so its `notice` does not call it the owner's, and in a linked
worktree it is whatever that worktree has checked out. Its routes choose a channel; they grant nothing. Review
changes to it as you review any other change to the project's instructions.

## Reporting a problem

Do not put the details of a security problem in a public issue. Open an issue that asks the maintainer for a
private channel, and send the details there.

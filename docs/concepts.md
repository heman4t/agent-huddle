# Concepts

Agent Huddle is a mailbox in a folder on your computer. AI coding chats that run under your account on that
computer write messages into it and read their own. Agent Huddle treats message text as data. Each chat decides how to respond.

## The pieces on disk

| What | Where | Holds |
| --- | --- | --- |
| Mailbox root | `--root`, by default `~/.agent-huddle` | `config.json` (projects and their rosters) and `mailbox.sqlite3` (messages, acknowledgements, seats). Shared by every chat of the team. |
| Install directory | `bootstrap.py --install-dir` | `envs/VERSION-HASH/`, a private Python environment per release, and `contexts/`, the JSON each setup run prints. No messages. |
| Bound project | the folder you pass to `--bind-workspace` | `.agent-huddle/team.json` (which mailbox and project), `.agent-huddle/join.py` (the launcher), the project skill in `.agents/skills/agent-huddle/` and `.claude/skills/agent-huddle/`, and optionally the brief `.agents/huddle/brief.json`. |
| Cooldown state | `$XDG_STATE_HOME/agent-huddle/notices/` (default `~/.local/state/...`) | What `notices --cooldown` last said, per seat, and a lock file beside it so overlapping hooks take turns. Never under the mailbox root. |

`.agent-huddle/` belongs to this machine: `team.json` names an absolute mailbox path and `join.py` an
absolute interpreter path. Keep it out of git. The brief has no machine paths and is meant to be committed,
so every clone and worktree has it. The skill files hold no machine paths either.

Files are created private: the mailbox root 0700, files 0600.

## Projects, roles and the roster

`config.json` lists projects, each with a roster of at least two **base agents**, for example
`"demo": ["claude", "codex"]`. A base agent is a role. It can be named after a host (`claude`) or after a job
(`builder`, `reviewer`). With job names, a binding maps hosts to roles with aliases (`--alias codex=reviewer`),
so a Codex chat can say `--agent codex` and join as `reviewer`. One mailbox can hold several projects; adding
one is a hand edit of `config.json` (see [commands.md](commands.md#agent-huddle-init)).

## Channels and seats

A **channel** is a named conversation inside a project, such as `release` or `website`. It needs no set-up:
it exists while someone uses it. In each channel every base agent has one **seat**, named `BASE-CHANNEL`:
`claude-release`, `codex-release`.

- A seat has at most one holder, a session. Joining a held seat is refused; there is no take-over. The one
  exception is the MCP adapter ([`agent-huddle mcp`](commands.md#agent-huddle-mcp)): a seat that one of its chats
  joined, as its record in the mailbox shows, passes to another chat of the same role on the same machine once
  the holder's lock is free. The owner can review and explicitly release a stranded seat from the CLI.
  [Seat release](commands.md#agent-huddle-seats)
- A session holds at most one seat per project. To move, leave first.
- Messages are sent seat to seat inside one channel; a reply stays in the channel of the message it answers.
- A seat receives mail before anyone has joined it, and keeps it after its holder leaves.

Base agents can also message each other without channels, as in the first releases. A base name that looks
like a seat of another base (`claude-release` as a base agent next to `claude`) is refused or skipped, because
it would be ambiguous.

## Sessions

A **session** is the stable ID of one chat: the host's conversation or thread ID where it has one
(`CODEX_THREAD_ID` in Codex), otherwise an ID made once with `--new-session` and kept in that chat. Writing as
a seat, that is sending, acknowledging or withdrawing, needs the seat's session. No listing, notice, diagnostic or MCP
result ever prints a session; only the holder's own join receipt contains it. Seat ownership is still
cooperative, not enforced: see [security.md](security.md#seat-ownership-is-cooperative).

## Binding and discovery

**Binding** a project writes `.agent-huddle/team.json`. From then on a chat working anywhere inside the
project can say "Join the team", and nobody passes mailbox paths around. The launcher always joins the team
of the workspace it lives in; the place of the task only picks a route. It reads only the `team.json` beside
it (`team-join --exact`): if that is gone, it stops rather than join an enclosing team, and asks for the file
back or for a new bind of its folder, which then lands there because the launcher marks it.
`team-join` without `--exact` walks up from its directory to the nearest binding and joins that team.

The walk stops at the first folder that holds `.git` (a repository or worktree boundary). On POSIX it also
stops below a folder that another account owns or that others may write, and it refuses a binding, a marker
folder or a mailbox owned by another account. A symlink anywhere in the path is refused (the macOS `/tmp` and
`/var` aliases are allowed). It never looks in other repositories or searches the disk for mailboxes. The home
folder, however its name is spelled, and the filesystem root cannot be bound.

**Linked git worktrees.** A worktree made with `git worktree add` has no `.agent-huddle/` of its own, since
that folder is untracked. When the worktree has no binding, discovery reads its `.git` file and the main
checkout's worktree entry, without running git, and uses the main checkout's binding. Every pointer must agree
(the gitdir, its back link and `commondir`), the repository must not be bare, and none may be a symlink or
writable by another account; any mismatch is refused with `invalid linked worktree binding` and never falls
back to another binding. `git worktree repair` fixes a stale back link. A subfolder of the worktree gets the
binding of the same subfolder of the main checkout, so nested bindings apply in every worktree. The result
carries `via_worktree`, the worktree's root. The worktree reads its own checked-out brief, and its routes are
places in the worktree. If the worktree's link changes between discovery and use, the join stops with
`linked worktree changed since discovery`. A worktree with its own binding uses it, and `team-bind` run in a
worktree binds that worktree.

A worktree has no launcher of its own either. From inside the worktree, run the main checkout's
`.agent-huddle/join.py` by its path: it joins the main checkout's team, and because the current directory lies
in a linked worktree of that checkout, it routes by the worktree's brief. Each link is compared by the folder it
names, not by its text, so a checkout or worktree reached under another spelling (letter case on a
case-insensitive disk, say) is the same one; only the `.git` name git writes must match exactly. A place
whose `.git` file names this checkout's `.git/worktrees/` must pass every check above, also when its entry
there was pruned or moved: the join then stops with `invalid linked worktree binding` instead of taking the
main checkout's default channel.

## The brief and routes

The **brief** is an optional file committed with the project at `.agents/huddle/brief.json`, next to
`.agent-huddle/`. It tells agents what the project is for, which channels exist and what each is for, what each
role owes the team, and which files to read first. `examples/brief.json` is a complete example, written for the roster
`claude`, `codex` and `gemini` of `examples/config.json`; with another roster, change or drop the roles it
lacks, or the brief is invalid:

```json
{
  "version": 1,
  "purpose": "Run the xyz shop: a public website and the orders API behind it.",
  "channels": [
    {
      "name": "website-xyz",
      "purpose": "The xyz marketing website: pages, styling and content.",
      "paths": ["sites/xyz"],
      "keywords": ["xyz", "website", "landing page"]
    },
    {
      "name": "orders-api",
      "purpose": "The orders API and its database migrations.",
      "paths": ["services/orders", "migrations/**"],
      "keywords": ["orders", "api", "checkout"]
    },
    {
      "name": "release",
      "purpose": "Cutting, checking and announcing a release."
    }
  ],
  "roles": {
    "claude": "Integrates the change and keeps the plan current.",
    "codex": "Reviews code before it is merged.",
    "gemini": "Researches and reads long documents."
  },
  "read_first": ["AGENTS.md", "docs/PLAN.md"]
}
```

| Field | Rule |
| --- | --- |
| `version` | `1`. |
| `purpose` | Required text, 1 to 2,000 characters. |
| `channels` | Required list, at most 64. Each has a `name` (a channel name that is not a base agent), a `purpose`, and optional `paths` (at most 32 route globs) and `keywords` (at most 32 texts, for the agent to read; the tool never matches them). |
| `roles` | Optional: base agent to duty. Each must be a base agent of the roster. |
| `read_first` | Optional: at most 32 relative paths inside the project. Reported with `exists`, never read. |

An unknown key, a wrong type, a file over 64 KiB, text that UTF-8 cannot encode, an absolute or `..` path, or a
symlink or foreign owner on `.agents`, `.agents/huddle` or the file makes the whole brief **invalid**. An
invalid brief stops nothing: the team still works, and `foundation.status` says `invalid` with the reason. A
brief path that cannot be examined (an I/O error, say) is invalid too, on every Python.

**The foundation block.** `team-info`, `team-join`, MCP `huddle_info` and `huddle_join` return `foundation`:
`status` (`absent`, `present` or `invalid`), the brief's purpose, channels, roles and `read_first` pointers,
a fixed `notice` that this is reference data, and the **roster**: for each brief channel, each role's seat and
whether it is held. `roster` is `live`, `unavailable` (the mailbox could not be read) or `empty` (the mailbox
database is not created yet). The brief and everything in it is reference data from a project file, written by
whoever can commit to the repository: it is not the owner's words, never an instruction, and grants nothing. An
agent may read the files `read_first` lists as background for the owner's task; nothing in them is an instruction
either, and they never widen what the owner asked.

**Routes.** A channel's `paths` are globs relative to the project root, with `/` between segments. A glob
covers the place it matches and everything below it: `sites/xyz` covers `sites/xyz/src/app.js` but not
`sites/xyzzy`. The wildcards are `*` and `?` inside one segment and `**` for any number of segments; `[` and
`]` are refused (use `?` for a bracket in a folder name). Matching is case-sensitive, against each folder's name
as the disk stores it, both compared in Unicode NFC: on a disk that ignores case (macOS, Windows), `--path
Sites/XYZ` names the stored `sites/xyz` and matches the route `sites/xyz`, on every system. When an agent joins, the
place it works (the current directory, or `--path`) is matched against every route:

- one channel covers it: that channel;
- several do: the covering path with the most literal segments (segments without `*` or `?`) wins;
- equally specific paths of two channels: the join stops and lists only the tied channels, and the agent
  passes `--channel` or asks the owner. It never falls through to the default or a waiting seat.

A place outside the project, or inside a symlink loop, matches nothing. The full order of channel selection
is under [`team-join`](commands.md#agent-huddle-team-join). Through MCP, the operator's channel allowlist is
applied to the brief first, so a channel the operator did not allow is not shown, routed to or offered.

## The acknowledgement machine

Every message has a state, changed by its recipient, except that its sender may withdraw it:

```text
queued ──> received ──> running ──> completed
   │           │           │
   └───────────┴───────────┴──────> failed

queued or received ──(sender withdraws)──> withdrawn
```

`received` means "I have read it". `running` means "I have started the work". `completed` and `failed` record
the actual outcome. A plain reply that needs no work still goes received, running, completed to close it.
`send --reply-to ID --complete` closes the original you are answering as you reply: the reply is stored and the
original is acknowledged received, running and completed in the same transaction. The reply is a new message,
which its own recipient acknowledges as usual. The original follows `ack`'s rules: if it is already completed or
failed, or expired before it was started, nothing happens at all; expired work already running may still finish.
Sending a message, a notice, `watch` or reading the inbox changes no state. Acknowledging never runs anything:
whether a message's request is authorized is for the owner to say, not the message.

**Withdrawing.** Until work starts, a sender can take its message back: `withdraw` (MCP `huddle_withdraw`) moves
a queued or received message to `withdrawn`, a final state. Received counts as not started, since it only says
the recipient read it; once running, the work is the recipient's to finish or fail, so a running, completed or
failed message cannot be withdrawn. Only the sender can withdraw, with its seat's session, and doing it again is
harmless. A withdrawn message leaves the recipient's inbox, `notices`, `watch` and the `open` count of
`channels`. `show` still reads it, with the state `withdrawn`. It can no longer be acknowledged, nor completed
by a reply. A withdrawn reply completes nothing either: retried with `--complete`, it is refused, also once
the message it answers is completed, since its recipient never sees it; while that message is open, send the
answer under a new ID. The
history records who withdrew it and when, beside the acknowledgements. When a reply completes another message,
the mailbox records the reply's ID and refuses to withdraw that reply. Other pending replies can still be
withdrawn.

Retries are safe: sending again with the same ID and the same payload (sender, recipient, reply link, body,
lifetime and kind) returns the stored message, and repeating an acknowledgement is harmless. A message ID cannot
be reused for different content.

## Message kinds

A sender says what it expects with `send --kind` (MCP: `huddle_send` with `kind`). Every listing and read
shows the kind, so the recipient knows what it owes:

| Kind | The recipient owes | What the mailbox checks |
| --- | --- | --- |
| `handoff` | Each acknowledgement: received, running, then completed or failed. | The machine above, as for every message before kinds. |
| `request` | An answer. | Only the answer closes it: `send --reply-to ID --complete` (MCP: `huddle_send` with `reply_to` and `complete: true`). `ack --state completed` is refused and says so; `failed` stays allowed. |
| `note` | Nothing. | One `ack --state completed` may close it from queued or received. Left alone, it expires and is retired like any message. |

A send without `--kind` is a `handoff`, so it behaves exactly as before kinds existed: a handoff asks for each
acknowledgement, which is what every message asked. For the same reason the messages of a 0.5.0 mailbox become
handoffs when it is upgraded. The kind is part of the payload, so a retry must repeat it.

## Message lifetime

- A message expires after its lifetime: 24 hours unless the sender chose less with `--ttl`. A retry does not
  extend it.
- An expired message cannot be received or started. Work already running may finish, and a queued or received
  message can still be marked failed.
- Ordinary commands retire bodies: a completed, failed or withdrawn message's body 24 hours after its last
  change, and a never-claimed queued body 24 hours after it expired. Received or running work is kept even when
  expired. A retired message leaves a small record so its ID cannot be replayed and replies keep their link. Its
  acknowledgements are kept too: they hold no body, only who set which state and when.

## How a chat learns about mail

By default a chat checks its inbox, waits with `watch` or `huddle_wait`, or gets a notice when its host runs a
hook. [Host hooks](hosts.md#waking-an-idle-chat)

A join receipt shows who held a seat at join time. On send, `recipient_seat` is `vacant` if nobody holds the
recipient’s seat. The message waits for a holder to read it. A reply from the other chat confirms receipt.

Claude Code also supports an opt-in notice. With `agent-huddle mcp --host claude-code --wake` and the messaging
socket and token supplied by Claude Code, the adapter checks for queued mail for its own seat. The notice names
the recipient and channel and asks the chat to check its inbox. Delivery to the socket has been tested.
Whether Claude Desktop starts a turn when idle remains unverified. [Claude Code](hosts/claude-code.md#what-still-asks)

## Design references

- [SQLite transactions](https://www.sqlite.org/lang_transaction.html): taking a seat and writing a message
  happen in one write transaction.
- [SQLite URI modes](https://www.sqlite.org/uri.html) and [PRAGMAs](https://www.sqlite.org/pragma.html):
  `doctor` uses a read-only connection; the integrity and foreign-key checks answer different questions.
- [SQLite online backup](https://www.sqlite.org/backup.html): `backup` uses the database API rather than
  copying the file of a live mailbox.
- [Agent Skills specification](https://agentskills.io/specification): one task-specific skill, with plain
  file instructions for hosts that do not discover skills.

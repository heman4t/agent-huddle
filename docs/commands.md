# Command reference

Every command and option of Agent Huddle 0.9.1, checked against the real `--help` output by
`tests/test_docs.py`. The ideas behind them (projects, seats, the brief) are in [concepts.md](concepts.md).

How to run the CLI:

- installed: the `agent-huddle` program in `INSTALL_DIR/envs/VERSION-HASH/bin/`, or the `command_prefix`
  array from a join receipt or a context file (`python -I -m agent_huddle --root ROOT`);
- on PATH: after `uv tool install` of the release wheel (see [INSTALL.md](../INSTALL.md));
- without installing: `python3 -I huddle.py` from an unpacked release or a checkout.

## Conventions

- **Output.** A successful command prints one JSON line on stdout and exits 0. The exceptions:
  `notices --text` prints one plain line or nothing; `watch` prints one JSON line per notice;
  `hosts`, `bootstrap.py` and `--help` print their own formats; `mcp` speaks MCP. Non-ASCII text is escaped
  when stdout is not UTF-8. DEL, the C1 controls (NEL among them) and U+2028 and U+2029 are always escaped, so
  a JSON line stays one line for any line reader, whatever a message body holds.
- **Errors.** A refused or failed command prints one line `{"error": "..."}` on stderr and exits 2. The
  `team-join` stop line also has `notice` and `candidates`. Ctrl-C exits 130. `watch` exits 3 when it timed
  out without a notice. A bad option is argparse's usage message and exit 2.
- **Names.** A project, agent, session or message ID is 1 to 128 characters: letters, digits, `.`, `_` or
  `-`, starting with a letter or digit. A channel is 1 to 40 lowercase letters, digits or inner hyphens. A
  seat is `BASE-CHANNEL`, for example `claude-release`.
- **Which name a command takes.** `join`, `leave`, `channels` and `prompt` take the base agent in `--agent`
  plus `--channel`. `inbox`, `show`, `ack`, `withdraw`, `watch` and `notices` take the seat in `--agent`.
  `send` takes seats in `--sender` and `--recipient`. Writing as a seat (`send`, `ack`, `withdraw`) needs that
  seat's `--session`.
- **Limits.** A body is 1 to 65,536 UTF-8 bytes and not only white space. A message lives 86,400 seconds
  (24 hours) unless `--ttl` says less.

### `agent-huddle`

```text
agent-huddle [--root ROOT] COMMAND ...
```

`--root ROOT` is the mailbox directory, default `~/.agent-huddle`. It goes before the command.
`team-info`, `team-join` and `mcp` refuse it (the binding names the mailbox), `team-bind` requires it, and
`hosts`, `setup` and `capabilities` open no mailbox. A mailbox root inside a symlink loop is one JSON error with
exit 2 on every Python.

### `agent-huddle init`

```text
agent-huddle --root ROOT init [--project PROJECT --agents A B ...]
```

With `--project` and `--agents` (at least two distinct names), creates `ROOT/config.json` with that one
project and then the database. It never overwrites an existing `config.json`. Without them it opens an
existing configuration, creates or checks the tables, upgrades a 0.5.0 mailbox in place
([upgrading.md](upgrading.md#05-to-06)) and runs retention; that is the step for migrating a copy of an old
mailbox. Every other command that opens the mailbox does the same. Prints
`{"ready": true, "root", "protocol_version": 1, "retention"}`.

A second project, or a change of roster, is an edit of `config.json` in the shape of
`examples/config.json`, made while nothing else writes the mailbox, followed by `doctor`.

### `agent-huddle send`

```text
agent-huddle --root ROOT send --project P --sender SEAT --recipient SEAT [--id ID]
    (--body TEXT | --body-file PATH) [--session SESSION] [--reply-to ID [--complete]] [--ttl SECONDS]
    [--kind note|request|handoff]
```

- `--id` names the message. Without it a random ID is made and printed. Reuse the same ID to retry: the
  same sender, recipient, reply link, body, lifetime (`--ttl`, or the default when it is left out) and kind
  return the stored message; a different payload under that ID is refused. A retry never extends the lifetime.
  Once a message's body is retired its ID is refused for good; when the sender, recipient, reply link, lifetime
  and kind match that message, the error also says how it ended.
- `--body-file PATH` reads the body verbatim as UTF-8, trailing newline included; `-` reads standard input.
  A file over 65,536 bytes or with invalid UTF-8 is refused before the mailbox is opened.
- `--session` is required when the sender is a channel seat.
- `--reply-to ID` links a reply. The reply must reverse the original's sender and recipient, and stay on
  the same channel.
- `--complete` (with `--reply-to` only) also acknowledges the original as completed, in the same transaction
  as the reply. Only the original's recipient can reply, with its seat's `--session`. The original goes through
  each step `ack` would take (queued to received, running, completed), each recorded as an acknowledgement.
  If the original is already completed or failed, or expired before it was started, the command is refused
  and nothing is sent. Expired work that was already running may still be completed, as with `ack`. A retry
  of the same reply with `--complete` returns the stored reply and completes the original if it is still
  open; if it cannot, the error says the reply was already stored. A withdrawn reply never completes the
  original, as its recipient never sees it: a retry of it with `--complete` is refused, also once the original
  is completed. While the original is open, send the answer under a new ID. A note goes straight to completed
  in one step, as `ack` allows, so its expiry does not stop it.
- `--ttl SECONDS` is the lifetime, more than 0 and at most 86,400, the default.
- `--kind` says what the recipient owes ([concepts.md](concepts.md#message-kinds)): a `note` asks nothing, a
  `request` needs an answer sent with `--reply-to ID --complete`, and a `handoff`, the default, is acknowledged
  step by step, as every message was before kinds. Leaving it out means `handoff`, also on a retry.

To wake a peer for a new assignment, send a fresh `request` and omit the reply link, including
when the assignment follows earlier work. The recipient's seat needs an armed request listener.
In this example Claude uses its own mailbox, project and held session to request a review.

```sh
agent-huddle --root "$HUDDLE_ROOT" send --project "$HUDDLE_PROJECT" --session "$HUDDLE_SESSION" \
  --sender claude-dev --recipient codex-dev --id review-42 --kind request --body "Please review change 42."
```

The same request on channel `dev` uses these `huddle_send` arguments.

```json
{"recipient_role": "codex", "message_id": "review-42", "kind": "request", "body": "Please review change 42."}
```

Codex answers with `reply_to="review-42"` and `complete=true`. Linked replies stay quiet.

Sender and recipient must differ and be on the same channel. Prints the stored message, `recipient_seat` and
`recipient_listener`: `recipient_seat` is `held` when a session holds the recipient's seat, `vacant` when none
does (the message waits until a chat joins that seat and reads it), or `not_a_seat` when the recipient is a
base agent. `recipient_listener` is `armed` when a request listener on this machine holds the recipient seat's
listener lease, `unarmed` when none does, or `unknown` when it cannot be checked (including paired remote
seats). Both report the state at the moment of the send or retry, never the holder's session, and `armed` does
not prove the host woke or a peer replied.

### `agent-huddle inbox`

```text
agent-huddle --root ROOT inbox --project P --agent SEAT
```

The seat's open messages (not completed, failed, withdrawn or retired), oldest first, with their bodies and
kinds.
Reading needs no session and changes nothing. A base name reads the base mailbox, which is empty for a channel
workflow: use the seat (`codex-release`).

### `agent-huddle show`

```text
agent-huddle --root ROOT show --project P --agent SEAT --id ID
```

One message, for its sender or recipient only. A body retired after the 24-hour retention is an error.

### `agent-huddle ack`

```text
agent-huddle --root ROOT ack --project P --agent SEAT --id ID --state STATE [--session SESSION]
```

Records what actually happened to a message addressed to this seat. `--state` is `received`, `running`,
`completed` or `failed` (`queued` is listed by the parser but is never a valid new state). Allowed steps:
queued to received or failed; received to running or failed; running to completed or failed. A note may also go
from queued or received straight to completed. A request is completed only by its answer, `send --reply-to ID
--complete`: `--state completed` on it is refused and says so, while `failed` stays allowed. Repeating the
current state is harmless. An expired message cannot be received or started; running work may still finish.
`--session` is required for a channel seat.

### `agent-huddle withdraw`

```text
agent-huddle --root ROOT withdraw --project P --agent SEAT --id ID [--session SESSION]
```

Takes back a message this seat sent, before work on it starts: a `queued` or `received` message becomes
`withdrawn`, a final state ([concepts.md](concepts.md#the-acknowledgement-machine)). Only its sender can, with
`--session` for a channel seat. A running, completed or failed message is refused (`cannot withdraw: the message
is already running`), as is another seat's message (`only the sender may withdraw`). The mailbox refuses to
withdraw a reply that completed the message it answers, even if that reply is still queued or received.
Withdrawing again is harmless, also once the body is retired. A withdrawn message leaves the recipient's
`inbox`, `notices`, `watch` and the `open` count of `channels`. `show` reads it with its state. `ack` and
`send --reply-to ID --complete` refuse it. Its body is retired 24 hours after the withdrawal. Prints the message.

### `agent-huddle watch`

```text
agent-huddle --root ROOT watch --project P --agent SEAT [--seconds N] [--once]
agent-huddle --root ROOT watch --project P --agent SEAT --session SESSION --requests-only --once [--seconds N] [--stop-with-parent]
agent-huddle --root ROOT watch --project P --agent SEAT --session SESSION --requests-only --codex-thread UUID [--seconds N]
```

Waits for unexpired queued messages and prints `{"project", "message_id", "recipient", "kind"}` for each, once
per run, without any body. `--seconds` is the longest wait: default 1200, at most 1500. `--once` returns after
the first notice.
Exit 0 when something was printed, 3 on timeout without one. It never claims or acknowledges anything.
With `--requests-only --once`, the command waits on local mailbox changes for a queued, unexpired top-level
request for this seat. Omit `--seconds` for an indefinite wait, or specify a positive limit up to 1500.
For a channel seat, supply the full seat name and its own CLI join label with `--session`. The command
prints a single notice containing the project, recipient and kind and exits. The request ID and body stay
in the mailbox. A later wait skips the request already announced. Read it with `inbox` and `show`.
If the receiving end of the output pipe closes before the watch can write the notice, the watch exits 2
and the next listener can pick up the request. If the notice may already have reached the reader, the watch
reports `delivery uncertain` on stderr and exits 0. It keeps the request from waking the chat twice.
Check the recipient's inbox and chat before retrying. Neither outcome acknowledges the request.

While a `--requests-only` watch waits, it holds the seat's listener lease on this machine. Between a wake and
the next `watch`, the seat has no listener for a moment. That is normal, not offline.
With `--stop-with-parent`, the one-shot watch also stops, with exit 3, when the process that started it exits,
and it checks that process before it takes a request. A host that ends a chat but not the chat's children
then leaves no orphan listener holding the seat's lease or taking its wakes. The commands that `team-join`
and the channel context generate for hosts include it. The watch reads its starter's process ID as soon as
it loads, and it follows that process before it takes the lease. It stops at once, with a line on stderr,
if that process has already exited. A line on stderr says the watch is waiting unbound when there is no
starter to follow (a detached start, or a host that is a container's first process), when the system offers
no exit event, or on Windows when it runs through a venv's `python.exe`, which is a launcher that waits for
it (so there the flag has no effect yet). Without an exit event, a watch on Linux or macOS still checks its
starter before it takes a request, so it never admits one for a starter that has gone. Nothing polls,
though: a quiet watch whose starter exits keeps the listener lease, and the seat reads armed, until the next
mailbox write wakes the watch and it stops. The binding is also best effort for a starter that exits before
the watch has loaded. If init adopts the watch, the watch reports no starter and runs unbound. If a Linux
child subreaper adopts it, the watch follows the subreaper instead. A guarantee would need the launcher to
pass its own identity or an inherited lifetime handle to the watch.

With `--requests-only --codex-thread UUID`, keep the command running for a joined local CLI seat.
It sends a fixed notice to that Codex thread for each new eligible request. First enrollment skips
mail already waiting in the inbox. The seat keeps a private checkpoint across restarts. Replies,
notes and handoffs stay quiet. Stop the command when the chat stops accepting requests.
An unavailable cursor lock or a request withdrawn before dispatch triggers a short local retry.
Only a refusal from the Codex host increases the retry delay. If delivery is uncertain, the
checkpoint stays in place to prevent a duplicate wake.
[Codex wake setup](hosts/codex.md#wake-on-request).

On filesystems with whole-second timestamps, two mailbox writes can have the same timestamp and
size. An ambiguous notification can take up to two seconds to trigger a rescan. A change in the
file snapshot ends this wait early. Use a local mailbox on each hub. File timestamps from another
machine's clock on a network share can fall outside this check.

For a chat on a paired machine, use `huddle_wait` in the joined chat. The stdio adapter holds that chat's
private seat key. The shell `watch` command reads the local mailbox named by `--root`.

### `agent-huddle notices`

```text
agent-huddle --root ROOT notices --project P --agent SEAT [--text [--cooldown SECONDS]]
```

The same open messages as `inbox`, in the same order, without any body:
`{"project", "agent", "count", "notices": [{"id", "sender", "state", "kind", "age_seconds", "expired"}]}`. The
key is `id` here; every other command says `message_id`.

`--text` prints one line for a prompt hook, built only from the seat name, counts and state names, and
nothing when there is no open mail; both exit 0:

```text
agent-huddle: 2 open messages for reviewer-release (1 queued, 1 running); read them with the inbox command
```

`--cooldown SECONDS` (with `--text` only; more than 0, at most 86,400) prints the line only when mail
arrived for the seat since the last printed line, or SECONDS have passed since it. Otherwise it prints
nothing and exits 0. "Arrived" is judged by the mailbox file's identity and SQLite's row number of the
newest message addressed to the seat, never by text a sender chose, so a restored or re-created mailbox
counts as new mail. The remembered state lives with the caller, never in or under the mailbox root:
`$XDG_STATE_HOME/agent-huddle/notices/` (default `~/.local/state/agent-huddle/notices/`), on Windows
`%LOCALAPPDATA%\agent-huddle\notices\`. One file per mailbox and seat, named by a hash, holding two numbers
and a time: no path, name, body or session. Beside it is an empty `.lock` file of the same name: hooks of one
seat that run at once take turns from the check to the record, so the second sees the first one's line and
stays quiet, and one that waits more than about 2 seconds prints nothing and exits 0. Where no lock can be made
or taken (a state directory the hook may not write, a file system without locks), the hook goes on without its
turn. A relative or missing state location, one inside the mailbox root, a symlink, a directory another account
owns or may write, a directory where the file belongs, or anything but a regular file where the lock belongs is
refused with exit 2, checked before the mailbox opens. The state is a convenience, not a security boundary:
editing it can only repeat a line or hold one back until new mail or the cooldown.

One known case holds a line back: restoring a snapshot *into* the existing `mailbox.sqlite3` (for example with
`cp` or SQLite's `.restore`) keeps the file's identity, so if the seat's newest row number comes back equal to
the remembered one, that arrival is announced only when the cooldown passes. `inbox` still lists the mail, and
the next arrival speaks at once. Switching to a snapshot in its own folder avoids it.

`notices` opens the mailbox like the other commands, so it runs the normal retention pass. It never
claims or acknowledges anything.

### `agent-huddle join`

```text
agent-huddle --root ROOT join --project P --channel C --agent BASE --session SESSION
```

Claims the seat `BASE-C` for this session. Prints `{"identity", "channel", "session"}`. Joining again with
the same session is harmless. A seat held by another session, or a second seat for a session that already
holds one in this project, is refused. A channel needs no set-up: it exists while someone uses it.

### `agent-huddle leave`

```text
agent-huddle --root ROOT leave --project P --channel C --agent BASE --session SESSION
```

Releases the seat; only its holder can. Unfinished messages stay in the mailbox.

### `agent-huddle channels`

```text
agent-huddle --root ROOT channels --project P [--channel C] [--agent BASE]
```

Active channel seats: `{"identity", "agent", "channel", "held", "open", "last_activity", "listener"}` per row,
limited to one channel or one base agent when asked. `held` is true or false; `listener` is `armed`, `unarmed`
or `unknown` for local request listeners on this machine (`armed` does not prove a chat woke or replied); no
output ever shows a holder's session. A channel whose seat name collides with a base agent of the roster is
skipped with a warning on stderr.

### `agent-huddle prompt`

```text
agent-huddle --root ROOT prompt --project P --channel C [--agent BASE] [--out DIR]
```

Hand-off text for a partner chat: instructions plus the `join` and `inbox` argument arrays for each role of
the channel, or only for `--agent`. `--out DIR` also writes `DIR/C.md` (mode 0600) and refuses to overwrite
an existing file.

### `agent-huddle team-bind`

```text
agent-huddle --root ROOT team-bind --project P [--workspace DIR] [--default-channel C] [--alias PROVIDER=ROLE]...
```

Writes `DIR/.agent-huddle/team.json` (default: the current directory), which names the mailbox root, the
project, an optional default channel and provider aliases. `--alias codex=reviewer` lets a chat that says
`--agent codex` join as the base role `reviewer`. The home directory and the filesystem root cannot be
bound, a symlink in the path is refused, and a different existing binding is never overwritten. The folder
bound is the first, from DIR upward, that holds `.agent-huddle/team.json`, the launcher `.agent-huddle/join.py`
or `.git`; without one, DIR itself. `bootstrap.py --bind-workspace` runs this for you and adds the launcher and
the skill. On a file system without hard links (some network shares, FAT and exFAT drives), `team-bind` creates
`team.json` in place only if the file is absent. An interrupted write can leave it empty or incomplete.
Later binds, `team-info` and joins then report `invalid workspace team descriptor PATH`. A write or sync error
makes `team-bind` report `PATH was created but not completely written (...)`. All bytes may already be present
when the final sync fails. A retry reuses the file if it contains the complete, matching binding.
See [troubleshooting.md](troubleshooting.md).

### `agent-huddle team-info`

```text
agent-huddle team-info [--workspace DIR]
```

Finds the binding from DIR (default: the current directory) upward and prints it with the
`foundation` block (the brief and live roster; see [concepts.md](concepts.md#the-brief-and-routes)).
From a linked git worktree without its own binding it prints the main checkout's, with `via_worktree`. It
creates nothing, opens the mailbox read-only, and works before the mailbox database exists (the roster then
says `empty`). As for `doctor`, on a WAL-mode database SQLite itself may create the `-wal` and `-shm` files,
which a read-only connection cannot remove. Use it to check a brief after editing it.

### `agent-huddle team-join`

```text
agent-huddle team-join [--workspace DIR] [--exact] [--agent NAME] [--channel C] [--path PATH]
    [--session ID | --new-session]
```

Joins this workspace's team without being told the mailbox path.

- `--workspace` is where the binding is looked for, from DIR upward (default: the current directory).
- `--exact` takes only DIR's own `.agent-huddle/team.json`: never an enclosing binding, and never the main
  checkout's for a linked worktree. Without one it exits 2 with `missing team descriptor: PATH` and asks to
  restore that file or bind the folder again, before any seat is taken. The generated launcher passes it.
- `--agent` is your base role or a registered alias; default `HUDDLE_AGENT`, or `codex` when
  `CODEX_THREAD_ID` is set.
- `--session` is this chat's stable ID; default `HUDDLE_SESSION`, or `CODEX_THREAD_ID` for codex.
  `--new-session` makes one for a chat that has none; keep the returned `session` and reuse it.
- `--path` is where the task is, matched against the brief's routes (default: the current directory). It
  never changes the team. A path outside the bound workspace routes nothing, unless it lies in a linked git
  worktree of that workspace's checkout: then the worktree's brief applies, as if the join had started there.

The channel is chosen in this order, and the receipt's `selection` says which step chose it:

1. `existing`: the seat this session already holds;
2. `explicit`: `--channel`;
3. `route`: the brief channel whose path covers `--path` most specifically; `route_path` names that path;
4. `default`: the registered default channel, only when no route covers the place;
5. `waiting`: the only channel where this role's seat is vacant.

Two routes that cover the place equally specifically stop the join: exit 2 and one line on stderr,
`{"error", "notice", "candidates"}`, listing only the tied channels. A matched route never falls through to
the default or a waiting seat. Steps 4 and 5 failing with several choices stop the same way, listing every
candidate with its purpose. A routed or requested seat held by another session is refused. The receipt
(`status` `joined` or `already_joined`) has `identity`, `channel`, `project`, `root`, `session`, `listener`,
`selection`, `route_path`, `foundation` and `command_prefix`. `listener` is `armed`, `unarmed` or `unknown`
for this seat on this machine (`armed` does not prove a host will wake). The `inbox_command` and
`watch_request_command` argument arrays run the joined seat's inbox and indefinite request wait. The latter
contains this holder's private session label. Use the arrays directly without a shell.

### `agent-huddle doctor`

```text
agent-huddle --root ROOT doctor
```

Opens the existing database read-only and checks the configuration, the protocol tables, SQLite's
`quick_check` and foreign keys. Prints `{"ready", "read_only", "project_count", "sqlite_version",
"journal_mode", "sidecars_created", "checks"}`. It never creates, migrates or retires anything: a 0.5.0
mailbox passes as it is, and the next command that opens it upgrades it. On a
WAL-mode database SQLite itself may create the `-wal` and `-shm` files; `sidecars_created` lists them. It
does not prove write permission or that a peer is alive.

### `agent-huddle backup`

```text
agent-huddle --root ROOT backup --out NEW_DIR
```

Copies the mailbox with SQLite's online backup into a new directory, then checks the copy. The parent of
NEW_DIR must exist and NEW_DIR must not; it may not be inside the mailbox. Wait for exit 0 and
`"verified": true`. The copy holds message bodies and seat assignments: keep it private. Pause roster
edits while backing up, since `config.json` is copied as a separate file.

A snapshot contains `config.json` and `mailbox.sqlite3`. A paired hub also keeps its grants and audit
mirror in `network.sqlite3` and its TLS identity under `hub/`, outside this snapshot. To rehearse a local
mailbox restore, copy the snapshot to an isolated folder and run `doctor` there.
To switch a local mailbox for real, stop every chat of the old mailbox first, then point the binding at the
snapshot (delete `.agent-huddle/team.json` and bind again with `--root` naming it). Never run chats on both.

### `agent-huddle capabilities`

```text
agent-huddle capabilities
```

What this installed CLI supports, without opening a mailbox: `package_version`, `protocol_version`,
`commands`, `channel_session_required_for`, `transport`, `seat_ownership` (`"cooperative"`; see
[security.md](security.md#seat-ownership-is-cooperative)), `network_service`, `network_operations`,
`optional_interfaces`, `executes_messages` (false) and `background_wake_verified` (false).
The `transports` list and `seat_ownership_by_transport` map distinguish cooperative access to
`local-sqlite`, a key and lease held by the local `mcp-stdio` adapter, and a machine-bound seat over
`huddle-https`. On HTTPS, mail access requires the paired machine's bearer and its chat's seat key.
`network_operations` lists the operations implemented by the foreground hub.
The two optional interfaces are `mcp` and `mcp_adapter`. The `agent-huddle-mcp` server needs the `mcp` extra.
The `agent-huddle mcp` adapter speaks stdio and uses the standard library (`extra` is null).

### `agent-huddle hosts`

```text
agent-huddle hosts [plan|install|uninstall] [--host NAME]... [--yes]
```

Installs the user-level skill where each agent host looks. `plan` (the default) writes nothing; `install` and
`uninstall` act only with `--yes`, and otherwise print the plan and exit 2. `--host` limits the run to
`claude-code`, `codex`, `gemini-cli`, `cursor`, `copilot-cli` or `antigravity`. It opens no mailbox and never
touches settings or MCP files. Locations and rules:
[hosts.md](hosts.md#the-skill-in-every-project-agent-huddle-hosts).

### `agent-huddle setup`

```text
agent-huddle setup [--host NAME]... [--no-allow] [--wake-on-request | --no-wake-on-request] [--yes]
agent-huddle setup --undo [--yes]
agent-huddle setup --check [--host NAME]...
```

Registers this installation's MCP adapter, `PYTHON -I -m agent_huddle mcp --host HOST`, in each agent host's
user-level MCP configuration, once per machine. `PYTHON` is the interpreter that runs `setup`. It opens no
mailbox. The current directory is only read, for project registrations that would override the user one.

- Without `--yes` it prints the preview and writes nothing: for each host the file, the exact entry, the host
  program's own registration command where one is used, and the file's SHA-256 before and after; then `notes`,
  each host's approval `policy`, `shadows` (project files that also register `agent-huddle`), and the paths of
  the machine key and the receipt.
- `--yes` makes the same plan again and applies it. For Claude Code and Gemini CLI the host program's own
  `mcp add` first runs in an empty scratch home, and its entry must equal the preview. Each existing file is
  backed up byte for byte, and the receipt (SHA-256 hashes) is saved before any host file changes. It also
  creates the private machine key if there is none. The `activation` field gives the next step in each
  registered app, including when a restart is needed. In the new chat, check the project and role with
  `huddle_info` before joining. Running setup again reuses an unchanged registration.
- `--undo` previews the reverse of the receipt; `--undo --yes` carries it out. A file still as setup left it
  is restored from its backup, or removed if setup created it. From a file edited since, only the
  `agent-huddle` entry is removed, and only while it is exactly the one setup wrote; otherwise the file is
  kept and listed under `kept`. A read-only or hard-linked file that undo would change is kept too, with the
  reason in `notes`, and the other files are still undone. `--undo` takes no `--host`.
- `--check` writes nothing. For each host it reads the user registration and, when it is this installation's
  command, starts it and calls the read-only `huddle_info` tool once. It does not show that the host loads the
  tools or how the host approves them.
- `--host` limits the run to `claude-code`, `codex`, `gemini-cli`, `cursor` or `antigravity`. The default is
  every host whose configuration, data folder or program is found.
- To enable automatic calls, specify `--host codex` or `--host claude-code` (or both) with `--wake-on-request`.
  The option is off for new registrations. Use `--no-wake-on-request` to turn it off. Omit both options to
  preserve the setting in a setup-managed registration. Reload the registration in the host and join its seat.
- `--no-allow` leaves out the one automatic approval setup can write: Gemini CLI's `trust`, bound to the
  registered server object. Setup writes no automatic approval for Claude Code, Codex, Cursor or Antigravity.
  Codex applies the chat's effective tool policy. A call that needs interactive approval cannot proceed
  if the host forbids prompting.

It prints one JSON line: `operation` (`plan`, `apply`, `undo` or `check`), `applied`, `ok` and the details.
When `ok` is false (a host that cannot be registered, an undo that kept a file or found no receipt, a check that
did not verify every host or found a project registration), the report is followed by an error line and exit 2.
For an undo with no receipt, the error line names where it looked. A
refused combination or configuration is an error line and exit 2, with nothing written. Which files it may
write, and which it never writes: [INSTALL.md](../INSTALL.md#optional-mcp-tools-in-every-chat).

### `agent-huddle mcp`

```text
agent-huddle mcp --host HOST [--workspace PATH] [--wake-on-request | --wake]
```

The MCP adapter that an agent host starts for its chats, one process per chat or one for several. It speaks MCP
on stdin and stdout and needs only the standard library. `--host` is one of the names `hosts` takes; that name,
or the team's alias for it, is the chat's role. The chat's folder is the first usable one of: the roots the
host's MCP client lists (the adapter asks for them when the client says it has roots, and again when it says they
changed), `CLAUDE_PROJECT_DIR` for Claude Code, `--workspace`, and the adapter's working folder. `--workspace` is
the host's workspace folder, used only when the host has filled it in (no `${` left). It refuses `--root`: each
chat's mailbox comes from the binding of the folder it works in. The tools are `huddle_info`, `huddle_join`,
`huddle_leave`, `huddle_send` (with `kind`), `huddle_withdraw`, `huddle_inbox`, `huddle_read`, `huddle_ack`,
`huddle_wait` and `huddle_channels`, which also lists a 0.5.0 mailbox as it is. Nothing is written before the
first `huddle_join`. A chat stays with the first project its `huddle_info`, `huddle_channels` or `huddle_join`
finds, for the life of the process. On a local mailbox, a seat stays locked to the chat until
`huddle_leave`, stdin closes, SIGTERM or SIGINT (each also ends the adapter), or the process ends; a seat left
from the CLI is unlocked at the chat's next call. With `--host codex`, a call that writes and carries no
`_meta.threadId` is refused, since one Codex process may serve several chats; `huddle_info` says so in
`identity_problem`. The adapter records each seat it takes in the mailbox, with the chat's role, a fingerprint of
the machine and the time of the chat's last write. Inbox checks and other read tools leave that time, the
mailbox and lease files untouched. Once the holder's process releases its lock, another adapter chat of the
same machine and role may take the seat. A CLI seat stays with its holder until explicitly released.

In a checkout paired with a 0.7 or newer HTTPS hub, `huddle_info` reports the transport, the hub's capabilities and
whether the machine can send. `huddle_channels` lists the channels visible to the chat's role and includes
a page of their seats. Use `limit` and `offset` to read further roster pages.

After `huddle_join`, call `huddle_wait` for queued mail. It returns immediately when mail is ready and
otherwise waits up to 30 seconds by default (at most 45). The result contains message IDs and other
metadata. Use `huddle_read` for the body and `huddle_ack` to record progress. The adapter renews its
remote seat lease while connected and signals the hub when it closes. Use `huddle_leave` to release the
seat explicitly.

With `--wake-on-request`, a Codex or Claude Code adapter listens for queued, unexpired top-level requests
for the joined seat. It delivers a fixed notice to the host. The recipient reads the message via its inbox.
Notes, handoffs and all replies stay quiet. The legacy Claude Code option `--wake` now selects the same
request-only behavior. The local listener sleeps on mailbox changes. A paired listener holds a bounded
authenticated wait on a hub that advertises request waiting. `huddle_join` and `huddle_info` report
`request_wake`, and Codex also reports `native_queue_available` and `request_wake_transport` for an enabled listener.
`request_wake` is one of these:

- `listening`: the listener is waiting. A local listener reports this only once it holds the seat's listener
  lease.
- `starting`: the listener is still taking that lease. A join waits a moment for it. If the join returns
  `starting`, check `huddle_info` again shortly.
- `retrying`: a delivery or storage check failed for a moment. The listener keeps trying, waiting longer
  each time.
- `unavailable`: the listener has stopped. Join again to start a new one.
- `inactive`: this chat has no listener.

A sentence in its place names why a listener could not start.
[Host setup and verification](hosts.md#waking-an-idle-chat).

### `agent-huddle serve`

```text
agent-huddle serve [--bind ADDRESS] [--port PORT] [--cert CERT_PEM --key KEY_PEM]
agent-huddle --root MAILBOX serve [--bind ADDRESS] [--port PORT] [--cert CERT_PEM --key KEY_PEM]
agent-huddle [--root MAILBOX] serve --install [--bind ADDRESS] [--port PORT] [--yes]
agent-huddle [--root MAILBOX] serve --uninstall [--yes]
agent-huddle [--root MAILBOX] serve --rotate-cert [--yes]
```

Run the foreground HTTPS hub for a bound checkout or an explicitly named private mailbox.
The first start listens on `127.0.0.1:8770`. To pair a machine on your LAN, give the hub's numeric private
address with `--bind`. An additional address shares the same port and limits with the IPv4 loopback listener.
The first JSON line reports the advertised endpoint once all listeners are ready. The hub accepts up to
128 simultaneous connections overall and 16 per source IP. Across accepted connections on all listeners,
a paired machine can have 16 authenticated requests in flight. A request over this limit receives HTTP 429.
Press Ctrl+C to stop.

On macOS and Linux, `serve --install` previews the user login service, including its path, listening endpoint
and service-manager commands. Add `--yes` to install and activate the launchd LaunchAgent or systemd user
unit, then probe the advertised endpoint against the hub's TLS pin and report `readiness` without rolling
back an installed unit. On Linux, the preview flags when the service will stop at logout. `serve --uninstall`
previews removal. Add `--yes` to stop and remove the matching unit. Huddle keeps locally modified or
unrecognized units. On Windows, run the foreground command.

The hub generates a certificate and private key on first start. To supply the initial identity yourself,
pass `--cert CERT_PEM --key KEY_PEM` together on the foreground command. Supply one PEM leaf certificate and
its matching unencrypted PEM private key. The hub keeps its identity under the mailbox root in `hub/cert.pem`
and `hub/key.pem`. Later starts reuse that identity and reject a different supplied certificate.
The hub saves a changed address or port in `hub/listen.json` after binding succeeds. Later starts and
invites reuse the saved endpoint.

To change an established hub's identity, run `serve --rotate-cert` for the number of machine grants and
outstanding invites affected. Stop the hub before applying with `serve --rotate-cert --yes`. Rotation
invalidates those grants and invites, releases the remote seats and retains mailbox history. If interrupted,
rerun the same apply command to finish. Restart the hub and issue a fresh invite per machine. On each client,
run `remote forget HUB_ID`, then `remote join` with its new invite. An existing binding for the same hub
and project can be reused.

| HTTPS operation | What it does |
| --- | --- |
| `POST /v1/pair` | Redeems a single-use invite for a machine credential. |
| `POST /v1/hello` | Returns the authenticated machine's current project and grant. |
| `POST /v1/join` | Claims a channel seat for a chat within the machine's grant. |
| `POST /v1/send` | Sends from the held seat when the grant allows sending. Retry a lost response with the same message and ID. |
| `POST /v1/inbox` | Lists unfinished incoming mail for the held seat, without message bodies. |
| `POST /v1/show` | Reads the body of a message addressed to the held seat. |
| `POST /v1/ack` | Records one acknowledgement step for a message addressed to the held seat. Repeating it is harmless. |
| `POST /v1/withdraw` | Withdraws the held seat's eligible outgoing message from this machine. Requires permission to send. |
| `POST /v1/leave` | Releases the chat's channel seat. |
| `POST /v1/channels` | Lists channels permitted for a granted role and its default channel. |
| `POST /v1/wait` | Waits up to 45 seconds for queued, unexpired mail for the held seat. Returns a body-free page. |
| `POST /v1/lease` | Renews the current adapter attachment or marks it idle when the process closes. |
| `POST /v1/roster` | Pages through public seats in granted channels, including their occupancy and open-mail counts. |
| `POST /v1/capabilities` | Reports the hub's protocol, supported operations and this machine's permission to send. |

The hub allows 60 new messages per machine per rolling minute and 1,000 per rolling 24 hours.
A retry of the same message uses no extra quota. `from_machine` in an inbox row or a displayed message
identifies the original sending machine and is null for local mail. These are HTTPS operations for
protocol clients. The owner CLI commands for pairing, status and grant management appear below.

An interrupted first start can leave only one identity file. If you supplied the initial certificate
and key, rerun the foreground command with the same files to finish the import. For an established hub,
restore its current matching certificate and key from backup. If you have confirmed that a hub with a
partially generated identity was never used, move the leftover aside before starting again.

### `agent-huddle remote`

```text
agent-huddle remote list
agent-huddle --root MAILBOX remote list --project PROJECT
agent-huddle remote invite --name NAME [--roles ROLE,...] [--channels CHANNEL,...] [--no-send]
                           [--from CIDR] [--expires DURATION] [--full-pin] [--line-file PATH]
agent-huddle --root MAILBOX remote invite --project PROJECT --name NAME [options]
agent-huddle remote join [--code-stdin | --code-arg LINE] [--workspace PATH]
                         [--setup [--host NAME ...] [--no-allow] [--yes]]
agent-huddle remote bind HUB_ID [--workspace PATH]
agent-huddle remote status [HUB_ID]
agent-huddle remote forget HUB_ID
agent-huddle remote revoke MACHINE_NAME_OR_ID
agent-huddle --root MAILBOX remote revoke --project PROJECT MACHINE_NAME_OR_ID
```

List the machines paired with this project on the local hub. Inside a bound checkout, `remote list` finds the
project from the current directory. To select a configured project explicitly, supply both `--root` and
`--project`. The JSON result contains `project` and a `machines` array. Each row gives the machine's
`machine_id`, `name` and `project`. A project with no network database returns an empty list. Listing is
read-only and works while the hub is offline.

After starting the hub, run `remote invite` to issue a single-use code valid for ten minutes. Its JSON output
shows the grant, the `join_line` to share privately with the joining machine, and the short certificate key
to compare. `--full-pin` adds the full certificate fingerprint to the line. A loopback endpoint requires
a tunnel for a machine elsewhere. `--line-file PATH` writes the line, with the full fingerprint, to a new
private file instead of printing it, so a chat issuing the invite never shows it. The folder must already
exist, belong to you with mode 0700, and be reached through no link. The command refuses an existing file
or a link at that path before issuing anything. On Windows, where a folder passes on inherited access that
Huddle cannot verify, `--line-file` is refused: print the line and enter it at the private prompt instead.

Invites default to all base roles in the project's roster, all channels and permission to send. Narrow the grant
with `--roles`, `--channels`, `--no-send` and an optional source network in `--from`. An invite issued from the
bound checkout carries its matching provider aliases, permitted default channel and normalized Git origin when
available. With an explicit mailbox and project, the invite takes its roles from that project's roster.
Set `--expires 30d` for a machine that should lose access in 30 days. Durations accept whole seconds
(`s`), minutes (`m`), hours (`h`) or days (`d`). The default grant lasts until revoked. The invite code
itself always expires after ten minutes or on first use, whichever comes first.

On the joining machine, run `remote join` and enter the invite at the hidden prompt. A script can send a
single line on standard input with `--code-stdin`. Passing it with `--code-arg` exposes the invite to shell
history and the process list. The receipt shows the short certificate key to compare with the hub, the paired
project, and the location of the private credential file. Add `--workspace PATH` to bind a specific checkout.
To bind it later, run `remote bind HUB_ID` there. Without an explicit binding, the stdio adapter can select
a saved pairing when exactly one grant matches the checkout's Git origin.

To register the stdio adapter in detected agent hosts on the joining machine, first run `remote join --setup`.
This previews the host configuration changes and leaves the invite unused. Run `remote join --setup --yes`
to pair and apply that registration. As with `setup`, name the hosts with repeated `--host NAME`, and add
`--no-allow` to leave out Gemini CLI's automatic approval. If registration fails after pairing, the command
exits 2 and prints a receipt with `paired: true` and the `retry` command. Fix the reported host issue and run
that `agent-huddle setup ... --yes` to retry using the saved pairing.

From a remotely bound checkout, run `remote status` to reconnect using the saved certificate and read the
current project and permissions. Outside the checkout, supply the hub ID printed by `remote join`.
On the hub, `remote revoke NAME` removes the paired machine's grant. Use its ID from `remote list` if the
name appears more than once. Revocation releases that machine's channel seats and refuses its next
authenticated request. Mail addressed to those seats remains available to their next holders.

On the joining machine, `remote forget HUB_ID` removes that hub's private credential offline. It returns
`forgotten: false` if the record is already absent. Existing workspace bindings keep their hub and project.
To pair again after revocation, forget the old credential, obtain a new invite for the same hub and project,
then run `remote join` without `--workspace`. Run `remote status` from the original checkout to verify access.

### `agent-huddle seats`

```text
agent-huddle --root MAILBOX seats release --project PROJECT --seat SEAT [--yes]
```

Preview a stranded seat to see its role, host and last write. Add `--yes` to release it. The next chat
can join even while the former process holds its lock. Its lease shows `waiting` until a later write acquires
the lock. The former holder discovers the release on its next call. Mail addressed to the seat is preserved.

If the waiting chat restarts with the same chat key, `huddle_join` waits up to five seconds for the former
holder's lock. While that lock is held, the new adapter cannot tell whether its own previous process is still
waiting. If the join reports the seat is held, retry after the former holder releases the lock or exits.

### `bootstrap.py`

```text
python3 -I bootstrap.py --install-dir DIR --root MAILBOX --project P --agent YOU --agents A B ...
    [--channel C --session ID] [--bind-workspace PROJECT_DIR [--default-channel C] [--alias PROVIDER=ROLE]...
    [--add-agent-guidance]]
```

Run from an unpacked release. It checks every file against `SHA256SUMS.txt`, installs the wheel into a
private environment under `--install-dir` (offline), runs a self-test in a temporary mailbox, checks that the
environment's `agent-huddle` program starts, and creates the mailbox only when `--root` is new. An existing
mailbox is checked read-only and never migrated; a different roster is refused. Running it again reuses the
environment after the same checks, leaves the runtime and mailbox as they are, and rewrites the context file.

- `--install-dir` defaults to `.huddle-local` inside the unpacked release and `--root` to `INSTALL_DIR/mailbox`.
  Always pass both, outside the unpacked release, so an upgrade does not leave them behind. With
  `--bind-workspace`, the install directory must also be outside the project: agents refuse a launcher whose
  interpreter lies in the project, so a bind whose interpreter would lie in the folder it binds stops with
  exit 2 before anything is written.
- `--project`, `--agent` and `--agents` name the project, your own base name and the whole roster.
- `--channel` and `--session`, together, prepare `join`/`leave` commands for that seat in the context file.
- `--bind-workspace` binds a project: it writes `.agent-huddle/team.json`, the launcher
  `.agent-huddle/join.py`, and the project skill in `.agents/skills/agent-huddle/` and
  `.claude/skills/agent-huddle/`. `--default-channel` and `--alias` go into the binding.
- `--add-agent-guidance` also adds a marked join pointer to `AGENTS.md` and `GEMINI.md`, and to an existing
  `CLAUDE.md`; a missing `CLAUDE.md` is created as the single line `@AGENTS.md`.

It prints the context (also saved as `context_file`): `python`, `command_prefix`, `commands` and `templates`
(argument arrays to run without a shell), `self_test_passed` and, with a binding, `workspace_binding`.
A channel context includes `commands.watch_request` to run after `commands.join`. When the
Claude Code copy of the skill cannot be written, `claude_skill` is `null` and `claude_skill_note` gives the
reason; the binding still succeeds. Temporary files beside these files, which may belong to an active or an
interrupted bind, are listed in `leftover_files`, never removed: delete them once no bind is running. A failure
prints `{"ready": false, "error"}`
on stderr and exits 2.

### `.agent-huddle/join.py`

```text
python3 -I .agent-huddle/join.py --agent YOUR_PROVIDER --session YOUR_STABLE_CHAT_ID [--path TASK_DIRECTORY] [--channel C]
```

The launcher a binding writes for this machine; do not commit it. Any Python 3 can start it: it hands over
to the installed runtime and runs `team-join --exact` with `--workspace` set to its own workspace and `--path`
to `--path` (default `.`). So it always joins the team of the workspace it lives in, wherever it is run, and
routes by the place of the task. If that workspace's `team.json` is gone, it exits 2 rather than join an
enclosing team; restore the file, or bind this folder again (the launcher makes the bind land here, not on an
enclosing folder). `--agent`, `--session`, `--new-session` and `--channel` are passed on.

### `agent-huddle-mcp`

```text
python -I -B -m agent_huddle.mcp_server [--transport stdio|streamable-http] [--port PORT]
```

The optional MCP adapter (install the `mcp` extra). `--transport` defaults to `stdio`; `streamable-http`
listens on `127.0.0.1` only, at `--port` (default 8765), and needs `AGENT_HUDDLE_MCP_TOKEN`. Its tools and
environment variables are in [PROVIDERS.md](../PROVIDERS.md#tools-and-environment-variables).

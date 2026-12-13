# Changelog

## 0.9.1 (2026-12-13)

- Check `listener` in `channels` and `team-join`, or `recipient_listener` in CLI and MCP send receipts.
  An armed listener holds a local lease. A paired machine's listener reports `unknown`. A reply
  confirms that the peer responded.
- Recheck ambiguous mailbox writes on filesystems with whole-second timestamps. Repeated file
  notifications no longer push the check past its deadline. A changed file or a stop signal can
  interrupt the wait.
- A busy cursor lock or a request withdrawn before dispatch no longer makes the next eligible Codex
  request wait through the host refusal delay. Uncertain deliveries keep their checkpoint to
  prevent duplicate wakes.

## 0.9.0 (2026-12-13)

- `huddle_join` and `huddle_info` report when a request listener is starting, listening, retrying,
  unavailable or inactive. A local listener reports `listening` only after it holds its listener lease.
- Keep a rejoined chat listening through brief configuration read failures. Stop listening when the
  chat loses its seat. Unrelated mail no longer interrupts the delay between Codex delivery retries.
- Recheck the inbox when two rapid mailbox writes share a file timestamp and size. A request could
  previously wait for an unrelated write before waking its recipient.
- Generated one-shot request watches use `--stop-with-parent` to stop when their starter exits where
  supported. See [watch](docs/commands.md#agent-huddle-watch) for platform limits.
- Let the next listener retry a wake when the output pipe or socket closed before delivery. If a
  notice may have reached the chat, report `delivery uncertain` and suppress a duplicate wake.
- Sender help explains how to wake a peer for new work. Send a fresh `request` without `reply_to`.
  Link the answer to the request to keep replies quiet.

## 0.8.0 (2026-12-05)

- Enable request-triggered turns in an open Codex or Claude Code chat with
  `setup --host HOST --wake-on-request`. A new top-level request targets its joined seat. Replies,
  notes and handoffs stay quiet. Claude Code's existing `mcp --wake` option now follows this rule.
- Local adapters sleep on operating-system file notifications. Paired adapters can wait for requests at a
  compatible hub. A local CLI chat can run `watch --requests-only --once` indefinitely and let a host that
  supports command-completion notifications wake it. [Host setup and verification](docs/hosts.md#waking-an-idle-chat).
- A joined local CLI seat can route new requests to an existing Codex Desktop thread with
  `watch --requests-only --codex-thread UUID`. Codex can use its local queue when the default socket is absent.
- Idle Claude Code Desktop, Codex Desktop and Gemini in Antigravity each woke on an addressed request
  and returned one linked reply in live macOS trials. Antigravity can issue its own 30-minute idle
  notice while a background task is running. [Host details](docs/hosts/antigravity.md).
- Rebinding a workspace updates the 0.7.0 managed skills with the new wake and reply instructions.

## 0.7.0 (2026-12-04)

- Chats on paired machines can join the same channel over pinned HTTPS. On the hub, start `serve` and issue
  a single-use invite with `remote invite`. On the joining machine, run `remote join` and supply the invite
  at the private prompt. The stdio adapter can select a pairing by Git origin or by an explicit `remote bind`.
  The owner can restrict roles, channels, sending, source network and grant lifetime.
- On macOS and Linux, `remote invite --line-file PATH` writes the full-pin invite to a new private
  file and returns its path, so a setup chat can hand it off without displaying the secret.
- `remote join --setup` previews host registration before pairing. Select the apps with repeated
  `--host NAME` and preserve their approval prompts with `--no-allow`. Add `--yes` to pair and
  register the adapter. Setup reports how to activate each registered app. A failed registration
  after pairing returns the saved pairing and a scoped retry command.
- The [getting started guide](START_HERE.md) shows how to delegate setup to a coding chat. The
  [offline team guide](docs/offline-team.md) covers local models, separate worktrees, and a second
  computer joining through a private invite.
- In a remotely bound checkout, the stdio adapter can discover the project, join a seat, exchange messages,
  wait for mail, acknowledge or withdraw a message and leave. Retrying a send with its original ID returns
  the stored result. Remote inbox and message reads identify the sending machine, with a null origin for
  messages created locally. A joined chat can monitor queued mail with `huddle_wait`. The hub also exposes
  a paginated roster of seats in granted channels and reports its supported operations.
- `remote list` shows paired machines. `remote revoke` ends a machine's access and releases its seats.
  `remote status` verifies the saved pairing. On the joining machine, `remote forget` removes the saved
  credential so the owner can pair again using a new invite.
- Hub owners can supply a matching certificate and private key at first start. `serve --rotate-cert` previews
  how many grants and invites a rotation will invalidate. Add `--yes` with the hub stopped to rotate the
  certificate and retain mailbox history.
- `serve --install` previews a macOS LaunchAgent or Linux systemd user unit. Add `--yes` to install it.
  The result reports whether the endpoint responded with the expected certificate after installation.
  `serve --uninstall` previews removal of the matching unit. Windows supports foreground operation.
- The quickstart and tutorial use a dedicated demo mailbox. The install guide shows a roster that
  Claude Code and Gemini CLI can join, and the upgrade guide covers existing fixed-identity seats.
- The agent skills explain how to wait for mail while an owner-requested task is active and when to
  stop waiting. Workspace binding recognizes managed skill copies from 0.6.0 during an update.
- The installed skills show the MCP tools for completing a request with a reply and withdrawing a message.
- Retrying a withdrawn reply with `--complete` reports that the reply was withdrawn, even after
  another answer completed the request. The acknowledgement history stays intact.
- A Windows wake worker that fails to write to its named pipe reports the failure to its caller.

## 0.6.0 (2026-12-02)

The mailbox format changes: the first command that opens a 0.5.0 mailbox upgrades it in place, and 0.5.0 then
refuses it. Switch every chat of a mailbox together ([upgrading](docs/upgrading.md#05-to-06)).

**Added**

- `agent-huddle mcp --host HOST [--workspace PATH]`: an MCP adapter that needs only the standard library, for an
  agent host to start for its chats. A chat joins with `huddle_join` and no session ID from the owner. The
  adapter finds the project from the folders the host's MCP client lists as its roots (asked for once the client
  has started, and again when it says they changed; never taken from a tool call), else from the host's workspace
  folder; the role from `--host` or the team's alias for it; and the chat's seat key from the host's chat ID
  (Codex `_meta.threadId`, Claude Code `CLAUDE_CODE_SESSION_ID`) or else a random key. The key is an HMAC under a
  machine secret that the first join creates (`machine.key` in `~/.config/agent-huddle/`,
  `%LOCALAPPDATA%\agent-huddle\` on Windows); adapters that start together, or after one that died while creating
  it, use one key, and no tool shows it. While the chat runs, a lock file in the mailbox's `leases/` folder holds
  its seat; the adapter lets it go and exits when stdin closes, on SIGTERM, and on SIGINT, which Claude Code
  sends before it kills the adapter 500 ms later. In the same transaction as the seat, the adapter records which
  chat holds it: the chat's key, its role and host, a fingerprint of this machine (an HMAC under the machine key,
  never the key) and when the chat last wrote. Reads leave the mailbox and lease files untouched. Another chat
  of the same machine and role can take over once the holder's process releases the lock. An idle holder keeps
  its lock. The owner can inspect a stranded seat using `agent-huddle seats release --project P --seat S` and
  free it with `--yes`. Its successor may join while the old process still holds the lock. Until the successor
  acquires it on a write, `huddle_info` shows `"lease": "waiting"`. A seat left from the CLI frees its lock at the
  chat's next call. The same chat starting again waits up to 5 seconds for its old process to end. On Windows,
  which frees a dead process's lock only after a while, a takeover waits up to 3 seconds for it. A chat stays
  with the first project and mailbox it finds, whether by `huddle_info`, `huddle_channels` or `huddle_join`, for
  the life of the adapter process; a look before the join creates no machine key. A mailbox folder reached under
  another spelling (letter case on a case-insensitive disk) is the same mailbox. With `--host codex`, a call that
  writes (`huddle_join`, `huddle_leave`, `huddle_send`, `huddle_ack`, `huddle_withdraw`) and carries no
  `_meta.threadId` is refused, as one Codex process may serve several chats; `huddle_info` says so in
  `identity_problem`. Its tools are `huddle_info`, `huddle_join`, `huddle_leave`, `huddle_send`,
  `huddle_withdraw`, `huddle_inbox`, `huddle_read`, `huddle_ack`, `huddle_wait` (up to 45 seconds) and
  `huddle_channels`. `capabilities` lists the adapter in `optional_interfaces` as `mcp_adapter`.
  `agent-huddle-mcp` is unchanged.
- `send` and the MCP `huddle_send` report `recipient_seat`: `held` when a chat holds the recipient's seat,
  `vacant` when none does, `not_a_seat` for a base agent. A sender can tell "nobody is there" from "not read
  yet". The other fields are unchanged.
- `send --reply-to ID --complete` (MCP: `huddle_send` with `reply_to` and `complete: true`) stores the reply and
  acknowledges the original received, running and completed in one transaction. Only the original's recipient
  can do it, with its seat's session. It follows `ack`'s rules: an original that is already completed or failed,
  or expired before it was started, is refused and nothing is sent; expired work that was already running may
  still be completed. When a retry of a reply that was already stored cannot complete the original, the error
  says the reply is stored.
- `agent-huddle setup` registers this installation's MCP adapter (`agent-huddle mcp --host HOST`) in each agent
  host's user-level MCP configuration, once per machine. Without `--yes` it only prints the preview. `--yes`
  applies it, with byte-for-byte backups and a SHA-256 receipt; `--undo --yes` reverses it by that receipt;
  `--check` calls one read-only tool through each registration and writes nothing. An interrupted `--yes`
  finishes when repeated with the same options, even after a kill, or is reversed by `--undo --yes`. A read-only
  or hard-linked file is never replaced: setup and undo refuse it only when they need to change it, and undo then
  keeps it and undoes the other files. An undo that finds no receipt exits 2 and names where it looked. `--host`
  limits the hosts and `--no-allow` leaves out Gemini CLI's automatic approval. This changes a rule: Agent Huddle
  used to write no host settings or MCP configuration, and `setup --yes` does, at user level and only when the
  owner runs it. It writes no automatic approval for Claude Code, Codex, Cursor or Antigravity, and no sandbox,
  approval-policy, permission-list or hook settings; Gemini CLI's `trust` stays bound to the registered server
  object. Codex then asks for each tool call under `approval_policy = "on-request"`, and cannot run the write tools
  under `approval_policy = "never"`. The files are listed in
  [INSTALL.md](INSTALL.md#optional-mcp-tools-in-every-chat).
- A Claude Code wake, opt-in and off by default: with `agent-huddle mcp --wake`, the adapter posts a notice to
  its chat's own inbox socket when mail arrives, so an idle Claude Code chat starts a turn. It sends the auth line
  from `CLAUDE_CODE_MESSAGING_TOKEN` first, then one fixed sentence naming only the recipient's own identity and
  channel: never a message body, the message ID or any other text a sender chose. A seat gets at most one notice
  per 120 seconds and a message at most one; the adapter remembers the last 1024 messages it announced. Without
  both variables it does nothing. It is off by default for two reasons: the line it sends after the auth line is
  not documented, only shown in an open bug report
  ([anthropics/claude-code#93720](https://github.com/anthropics/claude-code/issues/93720)), and the same report
  says a post that arrives while a permission prompt is open cancels the prompt as if the user had refused it.
- CI also runs the tests on Windows with Python 3.12 and the MCP extra.
- `send --kind` (MCP: `huddle_send` with `kind`) says what the recipient owes. A `note` asks nothing: one
  `ack --state completed` may close it from queued or received. A `request` needs an answer: `ack --state
  completed` is refused with a hint to answer with `send --reply-to ID --complete` (over MCP, `huddle_send` with
  `reply_to` and `complete=true`), which completes it; `ack --state failed` stays allowed. The MCP `huddle_ack`
  description and the `prompt` hand-off text say so too. A `handoff` is acknowledged step by step. A send without
  `--kind` is a `handoff`, so it behaves as before. `inbox`, `show`, `notices`, `watch`, the MCP `huddle_inbox`,
  `huddle_wait` and `huddle_read`, and every JSON message show the kind. The kind is part of the payload: a retry
  must repeat it.
- `withdraw --id ID` (MCP: `huddle_withdraw`, offered with `huddle_send`, and by `agent-huddle mcp` always) lets
  a sender take back its message before work starts: a queued or received message becomes `withdrawn`, a new
  final state. Only the sender can, with its seat's session; a running, completed or failed message, or another
  seat's, is refused, and a repeat is harmless. A withdrawn message leaves the recipient's inbox, `notices`,
  `watch`, the `open` count of `channels` and the MCP `huddle_inbox` and `huddle_wait`; `show` and `huddle_read`
  report it as withdrawn, and `ack` and `send --reply-to ID --complete` refuse it. Its body is retired 24 hours
  after the withdrawal, and a retry of its send says it was withdrawn. A withdrawn reply completes nothing: a
  retry of it with `--complete` is refused while the message it answers is still open, since the requester never
  sees it. The reply that completed a message cannot be withdrawn (`cannot withdraw: this reply completed the
  message it answers`), so a completed request keeps its answer.
  `capabilities` lists `withdraw` among the commands that need a seat's session.
- The project skill and the user-level skill say how to send: `--kind note`, `request` or `handoff` (the
  default), a request answered with a reply that completes it, and a sender's withdraw of a queued or received
  message. Binding again replaces the 0.5.0 project skill and its Claude Code copy, as it replaces the 0.5.0
  launcher; an edited project skill is a collision and an edited copy is left alone with a note. `hosts install
  --yes` updates the user-level skill.

**Changed**

- Every message has a `kind`, stored in a new column and shown in its JSON. The first command, `team-join` or
  MCP write tool that opens a 0.5.0 mailbox adds the column, a `reply_id` column that names the reply that took
  an acknowledgement step, and the MCP adapter's `adapter_seats` table, in one transaction; every message,
  acknowledgement and seat is kept, and each existing message becomes a `handoff`, acknowledged as before.
  `doctor`, `backup` and `team-info` read a 0.5.0 mailbox without changing it. An MCP read tool says
  `mailbox has the 0.5.0 layout` until something writes it, except `huddle_channels` of
  `agent-huddle mcp`, which lists it as it is. A 0.5.0 runtime refuses an upgraded
  mailbox with `incompatible mailbox schema: columns or primary key of messages` (exit 2) and writes nothing to
  it.
- Retention keeps a retired message's acknowledgements. It still clears the body 24 hours after the message
  finished (or after a never-claimed message expired), but the record of who set which state and when stays.
  The acknowledgements never held a body. The `retention` field of `init` keeps `removed_acknowledgments`, now
  always 0.
- A retry with the same message ID must repeat the lifetime too: a different `--ttl` (or MCP `ttl`), or leaving
  it out when the first send gave one, is refused as `duplicate id has different payload`. An identical retry
  still returns the stored message.
- JSON output always escapes DEL, the C1 controls (NEL among them), U+2028 and U+2029, also on a UTF-8
  stdout. JSON left them raw, so a message body holding one could split the one-line output for a reader that
  breaks lines on them and pose as a second line. The values are unchanged. Message bodies are printed only
  inside JSON; no text-mode output carries one ([security.md](docs/security.md)).
- The MCP `huddle_read` returns the message as the same one escaped JSON line, instead of the SDK's indented
  JSON, which left those characters raw in the text the model reads. The values are unchanged. No tool returns
  structured content, as before; this is now set explicitly.
- A sender's retry of a message whose body was retired now says how that message ended, for example
  `message finished (completed) and its body was retired after 24-hour retention; this id cannot be reused`,
  so a lost reply to a send is not taken for a failed send. Only a send that matches that message's sender,
  recipient, reply link, lifetime and kind gets this; any other send reusing the ID, from another sender or with
  another recipient, reply link, lifetime or kind, still gets only `message retired after retention; id cannot
  be reused`.

- [docs/ALTERNATIVES.md](docs/ALTERNATIVES.md) adds a re-check of the rival tools on 2026-12-02 and status notes
  for 0.5.0. The README lists Python 3.14 among the CI platforms.

**Fixed**

- Windows: the workspace launcher `.agent-huddle/join.py` starts the join and waits for it, then exits with its
  status. It used `os.execv`, which on Windows starts the program as a separate process, splits every argument
  holding a space (the workspace path, when a folder in it has one) and ends the launcher at once with status 0:
  the join failed, and the caller saw success and no receipt. Bind the workspace again to replace a 0.5.0
  launcher, as a rebind replaces the 0.3.0 and 0.4.0 ones; on other systems the launcher works as before.
- Windows: a linked worktree whose `commondir` or `gitdir` back link spells `.git` another way, such as `.GIT`, is
  refused as on other systems; git never writes that. Windows reports every name as the disk spells it, so the
  check passed there.
- Windows: a folder that turns into a symlink loop while it is read as a linked worktree is refused as `invalid
  linked worktree binding`, as on other systems. Windows reports the `.git` below a loop as missing, so the folder
  passed for one with no `.git`.

**Tests**

- Regression tests for failure modes other agent mailboxes have hit ([ALTERNATIVES.md](docs/ALTERNATIVES.md)): no
  body text changes any state, a sender is bound to its seat's session, a body posing as JSON rows or output
  lines stays one value, reading never consumes a message (CLI and MCP), an idle `watch` and the read commands
  write nothing to the mailbox, acknowledgement state and history survive `backup` and a restore, and the HTTP
  MCP transport refuses a missing or wrong token and any `Origin` before a tool runs.

**Docs**

- One page per host that `setup` registers ([Claude Code](docs/hosts/claude-code.md), [Codex](docs/hosts/codex.md),
  [Gemini CLI](docs/hosts/gemini-cli.md), [Antigravity](docs/hosts/antigravity.md),
  [Cursor](docs/hosts/cursor.md)): the one-time preview and `--yes`, what a new chat then does, what still asks
  the owner and what cannot be done, with unconfirmed host facts marked UNVERIFIED. [security.md](docs/security.md)
  describes the adapter's machine key, chat keys, seat ownership, leases and 600-second stale-holder rule, what
  `setup` writes and never writes, and why it writes no automatic approval but Gemini CLI's trust. `hosts.md`,
  `security.md` and the README no longer say Agent Huddle never writes MCP configuration. PROVIDERS.md makes the
  adapter that `setup` registers the default and keeps `agent-huddle-mcp` for operators, and
  [upgrading](docs/upgrading.md#05-to-06) adds `setup` and removing hand-written `agent-huddle` registrations.
  AGENTS.md and the user-level skill say an agent never runs `setup` on its own; the owner may.

## 0.5.0 (2026-12-02)

Upgrade notes: [docs/upgrading.md](docs/upgrading.md#04-to-05). The mailbox format is unchanged.

**Changed**

- The launcher `.agent-huddle/join.py` takes `--path` (default `.`), the place of the task, and routes by it. It
  still joins the team of the workspace it lives in; run in a linked worktree of that workspace, it uses the
  worktree's brief. A rebind replaces the 0.3.0 and 0.4.0 launcher and skill; an edited 0.4.0 skill is a
  collision.
- Messages live 24 hours by default (was one hour); 24 hours is still the maximum.
- `bootstrap.py --add-agent-guidance` creates a missing `CLAUDE.md` holding only `@AGENTS.md`, since Claude Code
  reads `AGENTS.md` only without a `CLAUDE.md`. A 0.4.0 `CLAUDE.md` holding only the join block should become
  `@AGENTS.md` by hand. After an interrupted bind, a retry keeps a fragment in `AGENTS.md`, `CLAUDE.md` or
  `GEMINI.md` as the owner's text and appends the guidance if neither marker is present. A truncated
  `@AGENTS.md` import (such as `@AGEN`) then no longer imports `AGENTS.md`: put `@AGENTS.md` back by hand
  ([troubleshooting](docs/troubleshooting.md#setup-and-the-mailbox)). With an opening marker, the complete block
  and its trailing newline must match.
- A mailbox root in a symlink loop is one JSON error with exit 2 on every Python (`capabilities` still answers).
- Python 3.14: where the commands and `bootstrap.py` look for a file or folder, one that cannot be examined (a
  permission error, a symlink loop) is now an error as on 3.10 to 3.13; 3.14 used to read it as missing. Checks
  of files the same run has just created or read are left as they are. A config, team or brief file nested too
  deeply is refused for the same reason on every Python.
- The launcher runs `team-join --exact`: it joins only through its own workspace's `.agent-huddle/team.json`.
  When that file is gone it stops with `missing team descriptor: PATH` and how to restore it, instead of
  joining an enclosing binding. A folder whose `.agent-huddle/` holds a `join.py` counts as a workspace, so
  binding it again lands on that folder.
- Bootstrap writes each new binding file whole and fsynced under a hidden staged name
  (`.NAME.agent-huddle-<random>.tmp`), then links it to its name, never over a file: a file already there with
  exactly the expected bytes counts as done, any other is a collision. A bind lists the staged files it finds
  beside the files it publishes in `leftover_files` and `leftover_note`. These include
  `.team.json.agent-huddle-<random>.tmp` and stay in place. Without hard links, `team-bind` and bootstrap create
  missing required files in place and skip the optional Claude Code copy with a `claude_skill_note`. If writing
  fails, they report `PATH was created but not completely written (...)` and leave the file for its owner.
  Bootstrap fsyncs a replacement launcher and the install receipts before publishing them.
  It also fsyncs the installed package files and relocated scripts before publishing `.complete.json`.
- `bootstrap.py --bind-workspace` refuses, before writing anything, an `--install-dir` whose runtime would lie
  inside the project being bound ([upgrading](docs/upgrading.md#an-install-directory-inside-the-project));
  plain installs are unaffected. A file where one of the binding's folders belongs is refused before anything
  is written too. On a case-insensitive file system, `--install-dir` accepts the same folder in another case.
  Bootstrap runs the installed `agent-huddle --help` without the caller's `PYTHON*` variables on a fresh install
  and on every reuse, refusing with `runtime program does not start: PROGRAM --help: ...`: on a fresh install it
  removes the new runtime and stops before creating the mailbox; on reuse it preserves the runtime and advises
  deleting it and running bootstrap again to rebuild at the same path. If an unowned install folder contains
  only possible first-install staging files (`.writing-XXXXXXXX`) and perhaps a lock, bootstrap refuses it with
  `unowned nonempty install directory: inspect PATH ...`, naming those files and advising to remove only
  confirmed leftovers; it never deletes them. Such files also stay in an owned install folder.
- Every copy of the skill, and `AGENTS.md`, gives agents one rule for a launcher: run it only when
  `git ls-files .agent-huddle` succeeds and prints nothing (Git does not track it), its first line is the
  generated header, and it only starts the interpreter it names, in an `envs/` folder outside the project;
  otherwise ask the owner. The README quickstart and the tutorial run in a throwaway git checkout.
- A `team.json` that cannot be read or parsed is reported as `invalid workspace team descriptor PATH: ...`.

**Added**

- `team-join --exact`: join only through the workspace's own `.agent-huddle/team.json`, as the launcher does.

- The brief, `.agents/huddle/brief.json`: the project's purpose, its channels with their purposes and route
  paths, each role's duty and files to read first ([example](examples/brief.json)). `team-info`, `team-join` and
  the MCP `huddle_info`/`huddle_join` return it as `foundation`, with a live, unavailable or empty roster. A
  brief that cannot be read, or that holds `null`, is reported as `invalid`, never a failure.
- Channel selection: the session's own seat, an explicit `--channel`, the brief route (most literal segments
  wins), the registered default, then the one waiting seat. Equally specific routes stop the join with exit 2
  and `{"error", "notice", "candidates"}`; they never fall through. Route globs take `*`, `?` and `**`; `[` and
  `]` are refused. Join receipts carry `selection` and `route_path`.
- Linked git worktrees without a binding use the main checkout's, read from the worktree's `.git` file without
  running git and refused on any mismatch. Paths are compared by file identity, so another spelling of the
  same folder on a case-insensitive file system matches, and a stale worktree registration is refused. A
  worktree subfolder maps to the same subfolder of the main checkout; the result carries `via_worktree`, and
  the worktree reads its own brief.
- `team-info` works before the mailbox database exists (roster `empty`) and creates nothing of its own; on a
  mailbox in WAL mode, SQLite itself may create the `-wal` and `-shm` files for it and for the MCP read tools.
- `hosts plan|install|uninstall`: puts the skill where Claude Code, Codex, Gemini CLI, Antigravity, Cursor and
  Copilot CLI look for user-level skills, with a receipt, and never touches host settings.
  [INSTALL.md](INSTALL.md) tells an agent what to do when asked to install or join. An update or uninstall
  sets the old file aside and checks it before anything replaces or removes it, and puts it back if the new
  one cannot be placed; every row names a copy left aside (`.agent-huddle-kept-<hex>-SKILL.md`). A completed
  action still counts as done if that copy disappears or cannot be listed afterward. Uninstall
  removes only a skill that matches its receipt, or this release's exact text beside a receipt; one without a
  receipt is kept. `install` adopts an exact copy by writing only the receipt. It refuses symlinks. On POSIX,
  it also refuses another user's copy, one writable by group or others (mode bits only; ACLs are not examined),
  or one with another hard link. The refusal identifies the link or tells the owner how to replace the copy or
  change its permissions. A staging or backup name left by a killed run for that same file does not count.
  `install --yes` removes a leftover staging link to that same file even for an unchanged skill. Other possible
  staged files are preserved and listed for inspection once no `hosts` run is active. When creating a receipt,
  install preserves any file that appears at its path. An existing receipt can be replaced only if its contents
  passed the final format check. A save after that check can still be overwritten. If the receipt is refused,
  the row reports any skill already restored or written. Staged files are synced before publication. Without
  hard links, install can adopt a hand-copied skill and write and sync a new receipt in place.
- A Claude Code copy of the project skill in `.claude/skills/agent-huddle/`; when it cannot be written the
  binding still completes and `claude_skill_note` says why.
- Plugin and marketplace manifests for Claude Code, Codex, Cursor, Gemini CLI, Antigravity and Copilot CLI
  under `plugins/`.
- `notices --text --cooldown SECONDS`, with state under `$XDG_STATE_HOME/agent-huddle/notices` (or
  `%LOCALAPPDATA%` on Windows), never in the mailbox. Notice hook recipes for Claude Code, Codex,
  Gemini CLI and Antigravity ([docs/hosts.md](docs/hosts.md)); each command was run through `sh -c` against a
  test mailbox, not inside the hosts. Hooks that fire together print one notice; where the state cannot be
  written, the notice is still printed and the command exits 2, which the recipes discard.
- `capabilities` reports `"seat_ownership": "cooperative"`; see [docs/security.md](docs/security.md).
- The documentation set in `docs/`, shipped in the sdist and the release ZIP, with tests that run the README
  quickstart and the tutorial and check the command reference against `--help`.

**Packaging**

- The sdist and the release ZIP also ship `INSTALL.md`, `CHANGELOG.md`, `docs/`, `examples/brief.json`, the
  marketplace files and `plugins/`.

## 0.4.0 (2026-11-30)

- A seat's session is private: `channels` reports `held` instead of the holder's session, and no listing,
  notice or diagnostic prints one.
- `send --body-file PATH` (or `-` for standard input) for long or multi-line bodies.
- `notices`: the open messages of a seat without their bodies, and `--text` for one line in a prompt hook.
- An upgrade path from 0.3: the bootstrap replaces the launcher it generated and keeps a second runtime beside
  the first.

## 0.3.0 (2026-11-29)

- Renamed agent-bridge to agent-huddle: package, CLI, MCP server and tools, environment variables and the
  workspace folder. The mailbox format is unchanged.
- About 30 reviewed fixes across the core, discovery, the MCP adapter and the bootstrap.
- CI on Linux and macOS, and a study of alternative tools ([docs/ALTERNATIVES.md](docs/ALTERNATIVES.md)).

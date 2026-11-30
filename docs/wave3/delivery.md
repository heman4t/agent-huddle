# Wave 3 lane "delivery": notes for the documentation writer

Branch `wave3/delivery`. Four items: a 24-hour default message lifetime, `notices --text --cooldown`,
`seat_ownership` in `capabilities` with a session-privacy test, and verified hook recipes.
Everything below was captured from this branch; nothing here touched a live mailbox.

## 1. Default message lifetime is now 24 hours

**User-facing behaviour.** A message sent without a lifetime now expires after 86,400 seconds (24 hours) instead
of 3,600 (one hour). 86,400 is also the maximum, so the default is "as long as allowed". An explicit lifetime is
validated exactly as before: greater than zero, finite, at most 86,400.

**Why.** On the owner's previous bridge 91 messages expired unacknowledged in one day: the reader's next turn came
later than the one-hour lifetime. Expiry only stops a message from being claimed or started; retention still
retires a never-claimed body 24 hours after it expires, as before.

**One place.** `agent-huddle send --ttl` and the MCP `huddle_send` `ttl` argument now default to "omitted"
(`None`). The store's `send` applies 86,400 when it receives `None`. The CLI, the MCP adapter and any later
remote client therefore get the default from the store, not from their own copy of a number.

```text
$ agent-huddle --root ./mailbox send --project demo --sender builder --recipient reviewer --id review-001 --body "please review"
{"project": "demo", "message_id": "review-001", "sender": "builder", "recipient": "reviewer", "reply_to": null, "body": "please review", "created_at": 1796047110.046646, "expires_at": 1796133510.046646, "state": "queued", "updated_at": 1796047110.046646, "expired": false}
exit=0

$ agent-huddle --root ./mailbox send --project demo --sender builder --recipient reviewer --id review-002 --body "x" --ttl 86401
{"error": "ttl must be greater than zero and at most 86400"}      (stderr)
exit=2

$ agent-huddle send --help
  --ttl TTL             seconds until the message expires (default and
                        maximum: 86400)
```

(`expires_at - created_at` = 86400 in the first receipt.)

**Documents outside this lane that still say one hour (not edited here):**
- `README.md:74`: "TTL (default one hour; maximum 24 hours) is never refreshed on retry." Should read
  "TTL (default and maximum 24 hours) ...".

`bootstrap.py`'s self-test sends without `--ttl` and assumes nothing about the lifetime, so it needed no change.
`tests/test_mcp_server.py:229` passes an explicit `ttl=3600` to the store; it is an explicit value, not the
default, and is outside this lane's region, so it stays.

**Tests.** `tests/test_huddle.py::test_send_defaults_to_24_hours_from_the_store_and_keeps_explicit_bounds`
(CLI default, explicit 86400 and 60, refusals of 0, -1, nan, inf, 86401, the store's own default for
`ttl=None`, the help text) and
`tests/test_mcp_server.py::test_send_without_ttl_gets_the_store_default_and_explicit_bounds_hold`.
The `send` test helper no longer passes `--ttl 3600`, so every other CLI test now runs on the default.

## 2. `notices --text --cooldown SECONDS`

**User-facing behaviour.** A prompt or tool hook fires on every turn. With `--cooldown N` the notice line is
printed only when the seat has open mail **and** either something new has arrived for that seat since the last
printed line, or at least N seconds have passed since it. Otherwise nothing is printed and the exit code is still
0. Without `--cooldown`, `notices --text` behaves exactly as in 0.4.0. Output is still exactly one line or nothing.

- `N` must be greater than zero and at most 86,400 (24 hours), and `--cooldown` is valid only with `--text`.
  Both refusals happen before the mailbox is opened, so a mistyped hook creates no store.
- "New" is judged by a value the store assigns: the SQLite `rowid` of the newest open message addressed to the
  seat. Rows are never deleted (retirement only empties a body), so a later arrival always has a larger rowid.
  Sender-chosen text (ids, bodies) and sender-process times (`created_at`) play no part. An idempotent retry of
  the same message adds no row and is not new. Finishing the newest message is not an arrival either.
- The marker is read before the listing, so a message that arrives between the two reads is counted in this line
  and announced again on the next call (when in doubt, the hook speaks).
- The line is printed first and the state written after. If writing fails, the line was still delivered; the
  command then reports the error on stderr and exits 2 (a hook that discards stderr and ends `|| true` still
  shows the line).

```text
$ agent-huddle --root ./mailbox notices --project demo --agent reviewer --text --cooldown 300
agent-huddle: 1 open message for reviewer (1 queued); read it with the inbox command
$ agent-huddle --root ./mailbox notices --project demo --agent reviewer --text --cooldown 300
$ echo $?
0

$ agent-huddle --root ./mailbox notices --project demo --agent reviewer --cooldown 300
{"error": "--cooldown requires --text"}                                    (stderr, exit 2)
$ agent-huddle --root ./mailbox notices --project demo --agent reviewer --text --cooldown 0
{"error": "cooldown must be greater than zero and at most 86400"}           (stderr, exit 2)
$ XDG_STATE_HOME=relative agent-huddle --root ./mailbox notices ... --text --cooldown 300
{"error": "the notices --cooldown state directory must be absolute (XDG_STATE_HOME or LOCALAPPDATA)"}
$ XDG_STATE_HOME=./mailbox/state agent-huddle --root ./mailbox notices ... --text --cooldown 300
{"error": "the notices --cooldown state directory must be outside the mailbox root"}

$ agent-huddle notices --help
  --cooldown SECONDS  with --text: repeat the line only for new mail or after
                      SECONDS (at most 86400)
```

**Where the state lives (caller side, never the mailbox).** No new table, no file in or under the mailbox root,
no write to the store: a mailbox may later be shared or served to other machines, and what one user's hook has
already said is that user's business.

- POSIX: `${XDG_STATE_HOME:-~/.local/state}/agent-huddle/notices/`. Windows: `%LOCALAPPDATA%\agent-huddle\notices\`.
  An empty `XDG_STATE_HOME` means unset (the shell `:-` rule); a relative one, a missing `LOCALAPPDATA`, or a
  location inside the mailbox root is refused (exit 2).
- One file per (store, seat), named `<sha256>.json`, the hash of the store's resolved path, the project and the
  seat identity. No path or name appears in the file name.
- `agent-huddle/` and `notices/` are created 0700, the file 0600. Writes are atomic: a temporary file in the same
  directory, then `os.replace`.
- Content is the announced marker and the time it was printed, nothing else (no body, sender, session or path):
  `{"marker": 1, "printed_at": 1796047353.9878662}`.
- A missing file means "never printed". An unreadable, malformed or oversized (over 256 bytes) file, or one whose
  time lies in the future, makes the line print, and the file is rewritten.
- A symlinked `agent-huddle/` or `notices/` directory or a symlinked state file is refused with a clear error and
  exit 2, with nothing on stdout. (`~/.local/state` itself may be a symlink; dotfile setups do that.)
- **The state is a convenience, not a security boundary.** Any process of the same OS account can edit or delete
  it. The worst it can do is make a hook repeat a line, or hold one back until new mail arrives or the cooldown
  passes. It never hides mail from `inbox`.

**The store is unchanged (proved once against v0.4.0).** In a scratch directory with a temporary HOME and
`XDG_STATE_HOME`, `git archive v0.4.0 | tar -x -C v040`, then:

```text
NEW = python -B huddle.py --root $B/mailbox                 (this branch)
OLD = python -B -I $B/v040/huddle.py --root $B/mailbox      (v0.4.0)
$NEW init --project demo --agents builder reviewer                -> {"ready": true, ...}
$NEW send --project demo --sender builder --recipient reviewer --id review-001 --body "please review"
                                                                  -> expires_at - created_at = 86400
$NEW inbox --project demo --agent reviewer                        -> [review-001, queued]
$NEW notices --project demo --agent reviewer --text --cooldown 300 -> the line
$NEW notices --project demo --agent reviewer --text --cooldown 300 -> nothing, exit 0
$OLD capabilities                                                 -> {"package_version": "0.4.0", ...}
$OLD doctor   -> {"ready": true, "read_only": true, "project_count": 1, "sqlite_version": "3.53.4", "journal_mode": "delete", "sidecars_created": [], "checks": {"configuration": "ok", "channel_schema": "ok", "quick_check": "ok", "foreign_key_check": "ok"}}
$OLD inbox --project demo --agent reviewer                        -> [review-001, queued, expires_at +86400]
$OLD show --project demo --agent reviewer --id review-001         -> the message
$OLD ack --project demo --agent reviewer --id review-001 --state received   -> state received
$OLD send --project demo --sender reviewer --recipient builder --id reply-001 --reply-to review-001 --body "on it"
                                                                  -> queued (v0.4.0's own 3600 default)
$OLD notices --project demo --agent builder --text                -> agent-huddle: 1 open message for builder (1 queued); ...
$OLD doctor                                                       -> {"ready": true, ... all "ok"}
ls -la $B/mailbox        -> config.json, mailbox.sqlite3 only
sqlite_master            -> tables acknowledgments, messages, seats; indexes bridge_ack_message, bridge_open,
                            bridge_retire, bridge_watch and the autoindexes: the 0.4.0 set, nothing added
state file               -> $B/home/state/agent-huddle/notices/4bbc99a3...e11b8.json (drwx------ dirs, -rw------- file)
```

**Tests.** `tests/test_huddle.py`: `test_notices_cooldown_repeats_only_for_new_mail_or_after_the_window`,
`test_notices_cooldown_never_writes_the_store_or_under_its_root` (byte-identical files under the root before and
after), `test_unusable_cooldown_state_speaks_and_is_rewritten_but_a_symlink_is_refused`,
`test_notices_cooldown_is_bounded_and_needs_text`. New `tests/test_notice_state.py` (location, hash naming,
refusals, due/record rules, unreadable and malformed state, 0600/0700 modes, atomic write that leaves the old file
on failure; one Windows-only location test that is skipped elsewhere). All `HuddleTests` subprocesses now run with
a temporary `XDG_STATE_HOME`. Seven mutations of the new code (comparison, size limit, clock check, symlink
refusal, root check, rowid marker, `--text` requirement) were each killed by these tests.

**Finding outside this lane.** `notices` is not strictly read-only on the store today, and was not in 0.4.0 either:
it opens the store through `Mailbox()`, which creates a missing store and runs the 24-hour retention pass
(`retire_finished`, a write transaction that only changes rows when something is due). The cooldown adds no write
of its own. If `notices` must become strictly read-only (for a served mailbox), it should open the store the way
`doctor` and the MCP read tools do (`mode=ro`, `query_only`).

## 3. Seat ownership is stated honestly: `"seat_ownership": "cooperative"`

**User-facing behaviour.** `capabilities` now says how seats are owned:

```text
$ agent-huddle capabilities
{"package_version": "0.4.0", "protocol_version": 1, "commands": ["ack", "backup", "capabilities", "channels", "doctor", "inbox", "init", "join", "leave", "notices", "prompt", "send", "show", "team-bind", "team-info", "team-join", "watch"], "channel_session_required_for": ["send", "ack"], "transport": "local-sqlite", "seat_ownership": "cooperative", "network_service": false, "optional_interfaces": {"mcp": {"extra": "mcp", "command": "agent-huddle-mcp", "transports": ["stdio", "streamable-http-loopback"]}}, "executes_messages": false, "background_wake_verified": false}
```

(`package_version` still reads 0.4.0: the version bump is the integrator's.)

**What "cooperative" means, for the security-model page.** A seat's session is its only credential. Any process
running under the same OS account can read the SQLite file, and with it every session. So sessions keep honest
chats from colliding and from taking a seat by accident. They do not stop a hostile process of the same account,
and nothing here claims they do. What the tool does guarantee is that no output hands a session to another chat:
no listing, notice, diagnostic, receipt of `send`/`ack`, cooldown state or MCP result prints one. The only place a
session appears is the caller's own `join` or `team-join` receipt.

**Decision: per-seat secret tokens deferred.** Under one OS account a token can be read from transcripts or the
environment as easily as a session from the database, so it would add lockouts (for example after a context
compaction) without stopping the real threat. Revisit when a seat impersonation is recorded, when lane sessions
start holding seats, or when chats bind through MCP. The network plan (0.6.0) adds `seat_ownership_by_transport`
and `transports` beside this field without changing it; neither is added now.

**Tests.** New `tests/test_session_privacy.py` joins seats with distinctive session strings (CLI `join`,
`team-join` and an MCP adapter), sends mail with them, then checks that none of the sessions appears in the stdout
or stderr of: `channels` (all and one role), `inbox`, `show`, `watch --once`, `notices` (JSON, `--text`,
`--text --cooldown` printing and quiet), `ack` and `send` receipts, `capabilities`, `doctor`, `team-info`, the
cooldown state file (name and content), and the MCP `huddle_info` (before and after joining), `huddle_join` and
`huddle_inbox` results. The `join`/`team-join` receipts must contain their own session and no other. Every
checked output is non-empty (except the quiet cooldown call, which must be empty), so each check can fail. Twelve
mutations that made one output print a session (channels, notices JSON, notices text, show, watch, inbox, doctor,
team-info, capabilities, MCP info, join and inbox) were each caught, naming the output that leaked. The MCP half
is skipped when the optional `mcp` extra is absent, like `tests/test_mcp_server.py`.

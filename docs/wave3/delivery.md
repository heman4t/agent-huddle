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
- "New" is judged by values the store and the file system assign, never by sender-chosen text (ids, bodies) or
  sender-process times (`created_at`). The marker is `[st_dev, st_ino, rowid]`: the identity of
  `mailbox.sqlite3` and the SQLite `rowid` of the newest message ever addressed to the seat, in any state. Any
  difference from the remembered marker counts as new.
  - Rows are never deleted (retirement only empties a body), so within one database the rowid changes only when
    mail arrives. An idempotent retry of the same message adds no row and is not new. Finishing a message is not
    an arrival either: the newest row stays the newest.
  - A store restored from `backup` or re-created at the same path starts its rowids again. When the restore puts
    another database file in place (another `st_ino`, as `rm -r mail && cp -Rp snap mail` does), or the newest
    rowid differs from the remembered one, the line speaks at once instead of being held back for up to the
    cooldown. A restore that writes into the existing file keeps its `st_ino`: see "Known limits" below.
  - The state file still holds no path or name: the identity is two numbers.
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
$ XDG_STATE_HOME=$PWD/MAIL/state agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 300
{"error": "the notices --cooldown state directory must be outside the mailbox root"}      (macOS, case-insensitive)
exit=2
$ ln -s loop loop
$ XDG_STATE_HOME=$PWD/loop agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 300
{"error": "the notices --cooldown state directory is in a symlink loop: $PWD/loop/agent-huddle/notices"}
exit=2                                     (nothing on stdout, the same on Python 3.10-3.14)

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
- "Inside the mailbox root" is judged by file identity, not spelling: each existing ancestor of the resolved state
  directory is compared with the root by `(st_dev, st_ino)` (`os.path.samestat`). So `MAIL/state` for a root
  `mail` on a case-insensitive disk (macOS's default) is refused like `mail/state`. A root that does not exist yet
  is compared by its resolved path, since no existing directory can be it.
- One file per (store, seat), named `<sha256>.json`, the hash of the store's resolved path, the project and the
  seat identity. No path or name appears in the file name.
- `agent-huddle/` and `notices/` are created 0700, the file 0600. Writes are atomic: a temporary file in the same
  directory, then `os.replace`.
- Content is the announced marker and the time it was printed, nothing else (no body, sender, session or path):
  `{"marker": [16777234, 230370566, 3], "printed_at": 1796049617.489273}`.
- A restored store speaks at once (captured; the backup was taken of the empty store):

  ```text
  $ agent-huddle --root ./mail backup --out ./snap                       -> {"verified": true, ...}
  (sent m1, m2, m3)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 900
  agent-huddle: 3 open messages for reviewer (3 queued); read them with the inbox command
  state: {"marker": [16777234, 230370566, 3], "printed_at": 1796049617.489273}
  $ rm -r mail && cp -Rp snap mail
  (sent "fresh": rowid 1)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 900
  agent-huddle: 1 open message for reviewer (1 queued); read it with the inbox command
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 900
  exit=0                                                                  (nothing: same marker, inside the window)
  state: {"marker": [16777234, 230370586, 1], "printed_at": 1796049617.61919}
  ```
- A missing file means "never printed". An unreadable, malformed or oversized (over 256 bytes) file, or one whose
  time lies in the future, makes the line print, and the file is rewritten.
- A directory at the file's place is refused with a JSON error and exit 2, with nothing on stdout: `os.replace`
  cannot put a file over a directory, so printing first would repeat the line on every call and never record it.
  The same holds for something other than a directory where `agent-huddle/` or `notices/` belongs (nothing could be
  written into it). The owner removes the entry; nothing here deletes it. Captured, after `rm $STATE; mkdir $STATE`:

  ```text
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 300
  {"error": "refusing a directory in the notices --cooldown state: $XDG_STATE_HOME/agent-huddle/notices/15b1d4cc...89a9.json"}
  exit=2                                                   (the same on every call; nothing on stdout)
  ```
- The file is opened with `O_NOFOLLOW | O_NONBLOCK` and checked with `fstat`. Any other entry that is not a regular
  file (a FIFO, a device, a socket) counts as malformed and is never read or waited on: the line prints and the
  entry is replaced atomically by a regular file. A regular file with bad content keeps the same rule: print and
  rewrite. Captured, after `rm $STATE; mkfifo $STATE`:

  ```text
  prw-r--r--                                               (ls -l $STATE)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 300
  agent-huddle: 1 open message for reviewer (1 queued); read it with the inbox command
  exit=0
  -rw-------                                               (ls -l $STATE)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 300
  exit=0                                                   (inside the cooldown: nothing printed)
  ```
- A symlinked `agent-huddle/` or `notices/` directory or a symlinked state file is refused with a clear error and
  exit 2, with nothing on stdout. (`~/.local/state` itself may be a symlink; dotfile setups do that.)
- A symlink loop anywhere in the state location is found by `os.stat` of the state directory (`ELOOP`, or Windows
  error 1921) before the store opens, and refused the same way. It is not left to `Path.resolve()`, which raises
  `RuntimeError` for a loop up to Python 3.12 and, from 3.13, nothing in non-strict mode
  (https://docs.python.org/3/library/pathlib.html#pathlib.Path.resolve, "Changed in version 3.13").
- An existing `agent-huddle/` or `notices/` directory that another account owns, or that another account may write,
  is refused the same way (exit 2, nothing on stdout, nothing written). The rule is the one team files use, through
  the same function (`discovery._owned`): owned by the caller, never writable by others, and writable by the group
  only when that group is the caller's own private group. Windows skips the check, as it does for team files.
  `mkdir(mode=0o700, exist_ok=True)` never tightens a directory that already exists, which is why this is checked.
- These refusals (symlink, ownership, a directory at the file's place) are checked on every `--cooldown` run, before
  the store opens, not only when mail is waiting. So an owner who tries the hook by hand with an empty inbox sees
  the error at once instead of a silent exit 0 that turns into a refusal (hidden by the recipes, which discard
  stderr) once mail arrives. They are checked again before the state is read and before it is written.
  Captured with an empty inbox (the path is shortened here):

  ```text
  $ chmod 777 $XDG_STATE_HOME/agent-huddle/notices
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 300
  {"error": "the notices --cooldown state directory is writable by another account: $XDG_STATE_HOME/agent-huddle/notices"}
  exit=2
  ```
- **The state is a convenience, not a security boundary.** Any process of the same OS account can edit or delete
  it; the ownership check above keeps other accounts out. The worst an edit can do is make a hook repeat a line, or
  hold one back until new mail arrives or the cooldown passes. It never hides mail from `inbox`.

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
on failure; one Windows-only location test that is skipped elsewhere). All `HuddleTests` and
`SessionPrivacyTests` subprocesses, and every `NoticeStateTests` test, run with both `XDG_STATE_HOME` and
`LOCALAPPDATA` pointing into the test's temporary directory, so no platform writes cooldown state into the runner's
real profile; each class pins that with an assertion. (The Windows half has not run: there is no Windows host here
and CI has no Windows job.) Seven mutations of the new code (comparison, size limit, clock check, symlink
refusal, root check, rowid marker, `--text` requirement) were each killed by these tests.

Round-3 review fixes added: `test_notices_cooldown_treats_a_restored_or_recreated_store_as_new` (the project's own
`backup` restored at the same path, then a re-created database file with the same rowid) and a FIFO at the state
path inside `test_unusable_cooldown_state_speaks_and_is_rewritten_but_a_symlink_is_refused` (both
`tests/test_huddle.py`); `test_a_case_variant_of_the_root_is_still_the_root` (skipped on a case-sensitive file
system), `test_a_state_directory_another_account_owns_or_may_write_is_refused` and the
`[st_dev, st_ino, rowid]` rules in `test_due_unless_the_same_marker_was_said_inside_the_cooldown`
(`tests/test_notice_state.py`); `test_a_symlink_loop_in_the_state_location_is_the_usual_json_error`
(`tests/test_huddle.py`). Each was seen to fail before its fix.

Round-4 review fixes added, in `tests/test_notice_state.py` (each seen to fail before its fix):
`test_a_symlink_loop_in_the_state_location_is_a_json_error_on_every_python` runs `state_file` and the CLI in-process
under both `Path.resolve()` behaviours (3.10-3.12 and 3.13+, the one not native to the runner stood in with
`unittest.mock`), and expects exit 2, the JSON error and nothing on stdout from each.
`test_an_entry_that_cannot_be_examined_is_an_error_not_absent_on_every_python` covers the other pathlib change that
decided a refusal: from Python 3.14, `Path.exists()`, `is_dir()`, `is_file()` and `is_symlink()` return False for
every `OSError` (https://docs.python.org/3/library/pathlib.html, "Querying file type and status", "Changed in version
3.14"), where 3.10-3.13 raise all but a few. The symlink, ownership and "inside the root" checks therefore read
`os.lstat`/`os.stat` themselves and treat only `FileNotFoundError` as "nothing there"; an unsearchable `agent-huddle/`
or mailbox parent is an error (exit 2) on every version, never "no symlink" or "a root that does not exist". The test
runs natively and with those four methods given the 3.14 behaviour through `unittest.mock`.
`test_an_entry_record_could_not_replace_or_write_into_is_refused` (a directory at the file's place, a file at
`notices/`'s) and a directory case in `tests/test_huddle.py::test_unusable_cooldown_state_speaks_and_is_rewritten_but_a_symlink_is_refused`
(exit 2, nothing on stdout, the directory left in place, then the line once it is removed).
`tests/test_huddle.py::test_an_unsafe_cooldown_state_directory_is_reported_even_with_an_empty_inbox` (exit 2 with no
mail, and the store not yet created), and `state_file` added to the calls each refusal test in
`tests/test_notice_state.py` expects to fail.

**Finding outside this lane.** `notices` is not strictly read-only on the store today, and was not in 0.4.0 either:
it opens the store through `Mailbox()`, which creates a missing store and runs the 24-hour retention pass
(`retire_finished`, a write transaction that only changes rows when something is due). The cooldown adds no write
of its own. If `notices` must become strictly read-only (for a served mailbox), it should open the store the way
`doctor` and the MCP read tools do (`mode=ro`, `query_only`).

**Second finding outside this lane (not fixed here).** A symlink loop in `--root` itself still ends in a Python
traceback with exit 1 on 3.10-3.12, for every store command, as in 0.4.0: `main()` calls `args.root.resolve()`
and `entrypoint()` catches only `ValueError`, `sqlite3.Error` and `OSError`. Captured on this branch:

```text
$ ln -s loop loop; agent-huddle --root ./loop notices --project demo --agent reviewer --text
RuntimeError: Symlink loop from '$PWD/loop'                      (last traceback line)
exit=1
```

The result depends on the Python version. From 3.13, `resolve()` raises nothing for the loop, and the first open
under the root fails with `ELOOP`, which `entrypoint()` reports as the usual JSON error with exit 2. Seen on 3.12
with `Path.resolve` replaced by the 3.13 behaviour (`os.path.realpath`):

```text
{"error": "[Errno 62] Too many levels of symbolic links: '$PWD/loop/config.json'"}      exit=2
```

This lane fixed only the cooldown state location (`notice_state.state_file`, above). The shared fix belongs in
`main()` or `entrypoint()`, which the other lanes also edit; it is left to the integrator. Catching `RuntimeError`
alone would leave the versions apart in wording; detecting the loop explicitly, as `state_file` now does with
`os.stat` and `ELOOP`, gives one result on 3.10-3.14.

**Re-check of the Python 3.13/3.14 pathlib changes in this lane's code (round 4).** Two changes decided a refusal and
are fixed above: `Path.resolve()` and symlink loops (3.13), and `Path.exists()`/`is_dir()`/`is_file()`/
`is_symlink()` answering False to every `OSError` (3.14). The remaining calls were checked against the 3.14 pathlib
and os.path pages and give the same result on 3.10-3.14: `Path.is_absolute()` (pure; `PureWindowsPath` already
required a drive and a root, which the 3.13 `ntpath.isabs` change brought `os.path` in line with),
`is_relative_to()` with one argument (only extra arguments were removed in 3.14), `Path.home()` (RuntimeError when
no home can be found, unchanged), `Path.mkdir(exist_ok=True)` (its fallback `is_dir()` now answers False where it
raised, but either way an `OSError` reaches the caller), `Path.unlink(missing_ok=True)`, `Path.stat()`, `os.stat`,
`os.lstat`, `os.open`, `os.replace` and `tempfile.mkstemp`. `os.path.realpath()` in non-strict mode (what
`Path.resolve()` is from 3.13) leaves a component it cannot evaluate unresolved. Its spelling feeds only the
"inside the root" check, whose lexical half can only refuse and whose identity half now raises on any `OSError`
but "not found", so it decides no pass by itself.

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

## 4. Hook recipes to publish (checked against the official pages on 2026-11-30)

Nothing installs these. The owner writes them by hand, and nothing in agent-huddle writes a host's settings.
Every quote below was read on each vendor's official page on 2026-11-30.

### What every recipe has in common

- **One seat, one chat.** The hook names one seat (`--agent claude-release`), and its root and seat belong to this
  machine and this chat. Keep it out of shared, committed settings. Every chat that loads the file runs the hook,
  so remove it when the seat is released or another chat takes it over.
- **Only our own words reach the model.** `notices --text` prints one line built only from the seat name, counts
  and state names. It never prints a body, sender text or a session. That is also why wrapping it in JSON with
  `printf '...%s...'` is safe: the line can contain no `"` or `\`. This was tested with a body holding both.
- **It can never block the user.** Every command discards stderr and ends with exit 0 (`|| true` or `exit 0`).
  Exit 2 blocks or alters the turn on Claude Code, Codex and Gemini CLI. Any other failure (unknown seat, missing
  store, a refused state path) leaves the hook silent. JSON-only hosts get `{}`.
- **`--cooldown`.** New mail is announced on the next hook call. The cooldown only stops the *same* mail from being
  repeated every turn or tool call. 900 s (15 min) is suggested for prompt and tool hooks. 1800 s is suggested for
  Antigravity `PreInvocation`, which fires before each model call and whose injected steps stay in history. All
  hooks for one seat on one machine share one state file, so a line said by the prompt hook is not repeated by
  the tool hook inside the window.
- **Timeouts.** Each recipe sets a short timeout (10 s) so a busy store cannot stall a turn.
- **POSIX shells only.** The commands use `sh` syntax (`$(...)`, `[ ]`, `printf`). On Windows, adapt them or
  run them under Git Bash.
- **Verification level.** For each host, the event, file, shape, stdout and exit-code rules are quoted from its page.
  Each command was run through `sh -c` against a scratch store, across four cases: CLI error, no mail, mail, and
  mail inside the cooldown. Every case exited 0 with empty stderr, and every JSON form parsed. **No recipe was run
  inside a live host.** Those hosts are not installed or not authorised on this machine for this lane, so the
  integrator should treat that as an N0 check.

The driver was a throwaway script, not committed. It ran each command below through `sh -c` against a scratch
store, with one temporary `XDG_STATE_HOME` per recipe. Its output:

```text
unknown seat (CLI exits 2)   plain        rc=0 stderr=''
unknown seat (CLI exits 2)   claude-post  rc=0 stderr=''
unknown seat (CLI exits 2)   gemini       rc=0 stderr='' [json ok] {}
unknown seat (CLI exits 2)   antigravity  rc=0 stderr='' [json ok] {}
no mail                      plain        rc=0 stderr=''
no mail                      gemini       rc=0 stderr='' [json ok] {}
mail, first call             plain        rc=0 stderr='' [plain text] agent-huddle: 1 open message for claude-release (1 queued); read it with the inbox command
mail, first call             claude-post  rc=0 stderr='' [json ok] {"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"agent-huddle: 1 open message for claude-release (1 queued); read it with the inbox command"}}
mail, first call             gemini       rc=0 stderr='' [json ok] {"hookSpecificOutput":{"hookEventName":"BeforeAgent","additionalContext":"agent-huddle: 1 open message for claude-release (1 queued); read it with the inbox command"}}
mail, first call             antigravity  rc=0 stderr='' [json ok] {"injectSteps":[{"systemMessage":{"systemMessage":"agent-huddle: 1 open message for claude-release (1 queued); read it with the inbox command"}}]}
mail, inside the cooldown    plain        rc=0 stderr=''
mail, inside the cooldown    claude-post  rc=0 stderr=''
mail, inside the cooldown    gemini       rc=0 stderr='' [json ok] {}
mail, inside the cooldown    antigravity  rc=0 stderr='' [json ok] {}
```

(Codex PostToolUse prints exactly what Claude PostToolUse prints. The rows for each recipe are identical in shape;
a few repeated rows are omitted here.)

### Claude Code: `UserPromptSubmit` and `PostToolUse`

Source: https://code.claude.com/docs/en/hooks

- **Files.** The page lists `~/.claude/settings.json` ("All your projects"), `.claude/settings.json` ("Yes, can be
  committed to the repo") and `.claude/settings.local.json` ("No, gitignored when Claude Code saves a setting to
  it"). **Use `.claude/settings.local.json`**: the seat is this chat's.
- **Matchers.** `UserPromptSubmit` has "no matcher support | always fires on every occurrence". For `PostToolUse`,
  "If you omit the matcher or use `"*"`, the group activates on every occurrence of the event."
- **Does stdout reach the model?**
  - `UserPromptSubmit`: yes. "Claude Code adds plain-text stdout as context that Claude can see and act on." It is
    "injected as a system reminder that starts with the hook's name".
  - `PostToolUse`: plain stdout does not. Plain text reaches Claude only on `UserPromptSubmit`,
    `UserPromptExpansion`, `SessionStart` and `PostModelSwitch`. Context needs `additionalContext` "inside
    `hookSpecificOutput` alongside the event name". The recipe therefore wraps the line in that JSON.
  - A single JSON object on stdout is read as hook control output, not context. That is why the
    `UserPromptSubmit` recipe uses `--text`.
- **Non-zero exit.**
  - `UserPromptSubmit` exit 2: "Blocks the prompt."
  - `PostToolUse` exit 2: "Shows stderr to Claude; the tool already ran".
  - Any other code is a "Non-blocking error ... The action goes ahead".
  - Timeouts: Claude Code "cancels a `command` ... hook that reaches its `timeout`, discarding the hook's output".
    The default timeout is lowered to 30 s on `UserPromptSubmit`.
- **Shell.** Without `args`, "The `command` string is passed to a shell: `sh -c` on macOS and Linux".
- **Subagents (why the `PostToolUse` command reads its input).** "When a subagent calls a tool, tool events such as
  `PreToolUse` and `PostToolUse` fire the same configured hooks as in the main conversation, and the input carries
  the `agent_id` and `agent_type` common input fields that identify the subagent." `additionalContext` from
  `PostToolUse` is placed "next to the tool result", which for such a call is the subagent's. `agent_id` is the
  "Unique identifier for the subagent or in-process teammate the hook fires in", and "For command hooks, input
  arrives on stdin". Without a guard, a subagent's tool call would take the announcement into the subagent's context
  and, through the shared state file, keep the main chat's prompt and tool hooks quiet for the whole cooldown.
  - The recipe therefore reads its whole input (`input=$(cat ...)`) and exits 0 with nothing on stdout when it
    contains the key `"agent_id"`. `cat` returns when the host closes the input after writing it, and the 10 s
    timeout bounds it otherwise; the command still always exits 0. The match is plain text, so a main-chat call can
    match too: see "Known limits" below.
  - The page does not say in so many words that the main conversation's input has no `agent_id`. Its
    `PostToolUse` and `UserPromptSubmit` examples carry none, and the field is described only for subagents and
    in-process teammates. If a main-chat call ever carried it, the tool hook would stay silent and the
    `UserPromptSubmit` hook would still speak.
  - `UserPromptSubmit` needs no guard: it is not a tool event, and the page lists what else fires it (a scheduled
    task, a background subagent "reporting back to the session that started it", a message "to your main
    conversation"), all in the main conversation.

<!-- recipe: claude-code start -->
```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent claude-release --text --cooldown 900 2>/dev/null || true",
            "timeout": 10
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "input=$(cat 2>/dev/null); case $input in *'\"agent_id\"'*) exit 0;; esac; line=$(/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent claude-release --text --cooldown 900 2>/dev/null); if [ -n \"$line\" ]; then printf '{\"hookSpecificOutput\":{\"hookEventName\":\"PostToolUse\",\"additionalContext\":\"%s\"}}\\n' \"$line\"; else :; fi; exit 0",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```
<!-- recipe: claude-code end -->

Both commands run through `sh -c` against a scratch store (one message waiting for `claude-release`, a temporary
`XDG_STATE_HOME`), each fed a JSON input shaped like the page's examples, in this order:

```text
subagent call (agent_id a1)    PostToolUse       rc=0 stderr='' state_files=0 stdout=''
main chat call                 PostToolUse       rc=0 stderr='' state_files=1 stdout='{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"agent-huddle: 1 open message for claude-release (1 queued); read it with the inbox command"}}'
main chat, inside cooldown     PostToolUse       rc=0 stderr='' state_files=1 stdout=''
prompt, inside cooldown        UserPromptSubmit  rc=0 stderr='' state_files=1 stdout=''
```

The guarded command is pinned by
`tests/test_huddle.py::test_claude_post_tool_use_recipe_leaves_subagent_calls_and_the_cooldown_alone`, which reads
the JSON block above from this file, between the `<!-- recipe: claude-code start -->` and
`<!-- recipe: claude-code end -->` markers, and runs its `PostToolUse` command. There is no copy to drift: with the
guard removed from the block, the test fails. If these notes are folded into another guide, move the block with its
markers and point the test's `NOTES` at that file. The test is skipped, with that reason, only where the notes are
absent and there is no `.git` (an unpacked sdist or release bundle, which do not ship them); in a checkout a missing
file fails it. The `claude-post` rows in the common driver table above were captured before the guard was added; the
guard changes only what happens when the input names a subagent.

`UserPromptSubmit` fires only when a prompt arrives (typed, or one of the cases quoted above), so it never wakes an
idle chat by itself. `PostToolUse` covers long
autonomous stretches. Neither wakes an idle session. Do not use a blocking `Stop` hook for this: it forces the
agent to keep working on whatever arrives (the README already says so).

### OpenAI Codex: `UserPromptSubmit` and `PostToolUse`

Source: https://learn.chatgpt.com/docs/hooks (`developers.openai.com/codex/*` redirects here).

- **Files.**
  - User: `$CODEX_HOME/hooks.json`: "If `CODEX_HOME` is unset, the user file is `~/.codex/hooks.json` on macOS
    and Linux".
  - Project: `.codex/hooks.json`. Codex "loads hooks only from trusted project layers".
  - Inline: "you can also declare hooks inline under `[hooks]` in `config.toml`" (`[[hooks.PostToolUse]]` with
    `[[hooks.PostToolUse.hooks]]` tables).
  - The JSON file has an outer `hooks` object (plus an optional `description`).
- **Trust.** "Before a non-managed hook can run, Codex requires you to review and trust the exact hook definition."
  New or changed hooks "are marked for review and skipped until trusted". Trust them with `/hooks` in the CLI.
  "Hooks are enabled by default."
- **Matchers.** For `UserPromptSubmit`, "`matcher` isn't currently used for this event". For all events, "Use `"*"`,
  `""`, or omit matcher entirely to match every occurrence". `PostToolUse` "runs after supported tools produce
  output, including Bash" (and `apply_patch` and MCP tool calls).
- **Does stdout reach the model?**
  - `UserPromptSubmit`: "Plain text on `stdout` is added as extra developer context."
  - `PostToolUse`: "Plain text on `stdout` is ignored." `hookSpecificOutput.additionalContext` "is added as extra
    developer context". So the recipe wraps the line in that JSON.
- **Non-zero exit.**
  - Exit 2 with a reason on stderr blocks the prompt (`UserPromptSubmit`) or feeds the reason back after the tool
    ran (`PostToolUse`).
  - The page gives no general rule for other non-zero codes. "Exit 0 with no output is treated as success and
    Codex continues."
  - "If `timeout` is omitted, Codex uses `600` seconds for most hooks."
- **Shell and directory.** "Commands run with the session cwd as their working directory." The page does not say
  whether a shell is used, but its own examples use `$(...)`.
- **Subagents: not settled.** The page documents `SubagentStart`/`SubagentStop` (with `agent_id`, "Identifier for
  the subagent") and says "Subagent hooks use the parent session id", but it does not say whether `PostToolUse`
  fires for a tool call made inside a subagent, or whether that input carries `agent_id` (checked 2026-11-30). The
  Codex recipe therefore has no subagent guard. Integrator: check in the N0 session whether a subagent's tool call
  runs this hook; if it does, the same `agent_id` guard as the Claude Code recipe applies only once the page
  documents the field on `PostToolUse`.

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent codex-release --text --cooldown 900 2>/dev/null || true",
            "timeout": 10
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "line=$(/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent codex-release --text --cooldown 900 2>/dev/null); if [ -n \"$line\" ]; then printf '{\"hookSpecificOutput\":{\"hookEventName\":\"PostToolUse\",\"additionalContext\":\"%s\"}}\\n' \"$line\"; else :; fi; exit 0",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

**Codex sandbox note.** A sandboxed Codex command can read the mailbox, so `notices` (a read) works from a
hook. With `--cooldown`, the state file goes to `~/.local/state/agent-huddle/notices/`, which a `workspace-write`
sandbox may not let it write. It was not checked live whether hooks run inside the sandbox. If they do, the line
still prints (it is printed before the state is written), but the write fails. With stderr discarded, the hook then
speaks on every call, as it would without `--cooldown`. Integrator: check this in the N0 session. If it is
confirmed, the troubleshooting page should say so.

### Gemini CLI: `BeforeAgent` (and `AfterTool`)

Sources: https://geminicli.com/docs/hooks/, https://geminicli.com/docs/hooks/reference/ and
https://geminicli.com/docs/hooks/writing-hooks/

- **Who still uses it.** The reference page says: "Unpaid tier and Google One users: Gemini CLI was replaced by
  Antigravity CLI on June 18th, 2026." Those users need the Antigravity recipe below.
- **Files.** "Hooks are configured in `settings.json`." The layers, from highest precedence: "Project settings:
  `.gemini/settings.json` in the current directory", "User settings: `~/.gemini/settings.json`", "System settings:
  `/etc/gemini-cli/settings.json`", then extensions. Use the project file, and keep it uncommitted.
- **Trust.** "Gemini CLI **fingerprints** project hooks." A changed hook "is treated as a **new, untrusted hook**
  and you will be warned before it executes". Hooks can be toggled with `/hooks enable <name>` and
  `/hooks disable <name>`. The page does not say whether hooks are on by default.
- **Does stdout reach the model?** Only as JSON.
  - "Your script **must not** print any plain text to `stdout` other than the final JSON object."
  - Plain text makes parsing fail, and the CLI "will default to "Allow" and treat the entire output as a
    `systemMessage`". That message is "Displayed immediately to the user in the terminal": the user sees it, the
    model does not.
  - `BeforeAgent`: `hookSpecificOutput.additionalContext` is "appended to the prompt for this turn only". It fires
    "after a user submits a prompt, but before the agent begins planning".
  - `AfterTool`: the same field is "appended to the tool result for the agent".
  - The guide's own `BeforeAgent` example prints
    `{"hookSpecificOutput": {"hookEventName": "BeforeAgent", "additionalContext": ...}}`. The recipe uses that shape
    and prints `{}` when there is nothing to say. The page does not say what empty stdout does, so the recipe never
    leaves stdout empty.
- **Non-zero exit.**
  - Exit 2 on `BeforeAgent` "Aborts the turn and erases the prompt from context".
  - Exit 2 on `AfterTool` "Hides the tool result".
  - "`Other`: Warning. A non-fatal failure occurred; the CLI continues with a warning."
  - The timeout is in milliseconds (default 60000).
  - "Hooks run synchronously as part of the agent loop."
- **Matchers.** "A regex (for tools) or exact string (for lifecycle)". `BeforeAgent` takes none. `AfterTool` uses
  `.*`, a regex that matches every tool.

```json
{
  "hooks": {
    "BeforeAgent": [
      {
        "hooks": [
          {
            "name": "agent-huddle-notices",
            "type": "command",
            "timeout": 10000,
            "command": "line=$(/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent gemini-release --text --cooldown 900 2>/dev/null); if [ -n \"$line\" ]; then printf '{\"hookSpecificOutput\":{\"hookEventName\":\"BeforeAgent\",\"additionalContext\":\"%s\"}}\\n' \"$line\"; else echo '{}'; fi; exit 0"
          }
        ]
      }
    ],
    "AfterTool": [
      {
        "matcher": ".*",
        "hooks": [
          {
            "name": "agent-huddle-notices-tool",
            "type": "command",
            "timeout": 10000,
            "command": "line=$(/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent gemini-release --text --cooldown 900 2>/dev/null); if [ -n \"$line\" ]; then printf '{\"hookSpecificOutput\":{\"hookEventName\":\"AfterTool\",\"additionalContext\":\"%s\"}}\\n' \"$line\"; else echo '{}'; fi; exit 0"
          }
        ]
      }
    ]
  }
}
```

No documented Gemini CLI mechanism wakes an idle session.

### Antigravity (App and CLI): `PreInvocation`

Source: https://antigravity.google/docs/hooks.md

- **Files.** Both App and CLI: "**Workspace level**: `.agents/hooks.json`" and "**Global level**:
  `~/.gemini/config/hooks.json`". For the CLI, "Hooks in `~/.gemini/antigravity-cli/settings.json` aren't loaded."
  Use the workspace file and keep it uncommitted.
  - Do not confuse `.agents/hooks.json` with the agent-huddle skill under `.agents/skills/agent-huddle/`. They are
    different files.
- **Shape.** "The `hooks.json` file maps hook names to their event configurations". For `SessionStart`,
  `PreInvocation`, `PostInvocation` and `Stop`, "the structure is simpler (a list of handlers directly under the
  event key) and the matcher is ignored". The timeout is in seconds ("Defaults to `30`"). `"enabled": false`
  disables a hook without removing it.
- **Does stdout reach the model?** Only as JSON. Hooks "return output through **stdout** as JSON".
  - `PreInvocation` "Fires before the model is called". Its stdin carries `invocationNum`, "The 0-indexed sequence
    number of the current model invocation". So it runs before *every* model call in a turn.
  - Its `injectSteps` is a "List of steps to inject into the conversation trajectory before the model is called".
    The page's example is `{"injectSteps": [{"systemMessage": {"systemMessage": "Remember to lint"}}]}`, and the
    recipe uses that shape.
  - "Injected `systemMessage` and `userMessage` steps remain in the conversation history for later turns." That is
    why this recipe uses a longer cooldown: without one, each model call would add another copy to the history.
  - `SessionStart` takes the same `injectSteps`, and can announce mail waiting when a session opens.
  - `PreToolUse` and `PostToolUse` document no context field.
- **Non-zero exit.** The page does not address hook exit codes or failures at all. The recipe always exits 0 and
  prints `{}` when quiet.
- **Trust.** The page has no sentence about approving hooks before they run.

```json
{
  "agent-huddle-notices": {
    "PreInvocation": [
      {
        "type": "command",
        "timeout": 10,
        "command": "line=$(/absolute/path/to/agent-huddle --root /absolute/path/to/mailbox notices --project demo --agent antigravity-release --text --cooldown 1800 2>/dev/null); if [ -n \"$line\" ]; then printf '{\"injectSteps\":[{\"systemMessage\":{\"systemMessage\":\"%s\"}}]}\\n' \"$line\"; else echo '{}'; fi; exit 0"
      }
    ]
  }
}
```

No documented Antigravity mechanism wakes an idle session, and no outside messaging is documented.

### Where no documented hook adds context

- **Cursor.** Not in this lane's scope and not checked here. Do not publish a Cursor recipe until its hooks page has
  been read.
- **Idle wake.** No host above wakes an idle chat with these recipes. Claude Code's `asyncRewake` and socket wake
  are separate wave-3/0.6.0 items (not done here), and none of the other four hosts documents one.
- **Not done in this lane.** The Monitor/watch re-arm recipe from the wave-3 plan. It is not a hook, and it was
  not in this lane's item list.

## Known limits (documented, not fixed)

- **An in-place restore can hold back one new-mail line until the cooldown passes.** The cooldown marker is
  `[st_dev, st_ino, rowid]`. A restore that writes the backup into the existing `mailbox.sqlite3` keeps its inode:
  SQLite's own `sqlite3 mail/mailbox.sqlite3 ".restore snap/mailbox.sqlite3"`, or `cp snap/mailbox.sqlite3 mail/`.
  If the seat's newest rowid in the restored store then reaches the remembered one, the marker is identical and
  that arrival is not announced until the cooldown passes (at most `--cooldown` seconds; 900 or 1800 in the
  recipes). The mail itself is never hidden: `inbox` lists it, and the next arrival speaks at once. Captured with
  `cp` (round-3 review case f5b; f5c, with `.restore`, behaved the same):

  ```text
  (sent m1, m2, m3; backup --out ./snap; sent m4)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 900
  agent-huddle: 4 open messages for reviewer (4 queued); read them with the inbox command
  state: {"marker": [16777234, 230664314, 4], ...}
  $ cp snap/mailbox.sqlite3 mail/mailbox.sqlite3                     (ls -i: 230664314 before and after)
  (sent "fresh": rowid 4 again)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 900
  exit=0                                                             (nothing: the same marker)
  $ agent-huddle --root ./mail inbox --project demo --agent reviewer -> m1, m2, m3, fresh
  (sent "next": rowid 5)
  $ agent-huddle --root ./mail notices --project demo --agent reviewer --text --cooldown 900
  agent-huddle: 5 open messages for reviewer (5 queued); read them with the inbox command
  ```

  On some file systems (ext4, for example) an `rm`-then-copy restore may also reuse the freed inode, with the same
  effect; that case was not reproduced here. Restoring with the store's own tools into a new file avoids it.
- **The Claude Code `PostToolUse` guard matches text, not the `agent_id` field.** The recipe skips any call whose
  input contains `"agent_id"` with both quotes. Inside a JSON string a quote is escaped (`\"`), so a tool input or
  result that only *mentions* `"agent_id"` in running text does not match. A main-chat call still matches when its
  input or result has a key named `agent_id`, a string that is exactly `agent_id` (for example a Grep call whose
  pattern is `agent_id`, round-3 review case `grep_case.py`), or a string that ends in `"agent_id`. The effect is
  only that this one hook call is skipped: it prints nothing and records nothing, so the next tool call or the next
  `UserPromptSubmit` hook still speaks. Narrowing the match (for example to the key form `"agent_id":`) would change
  the published recipe and its pinned test; this lane leaves the recipe as it is. (Checked by piping each of those
  inputs, and a quoted and a bare mention, through the recipe's `case` pattern under `sh`.)

## New files (for `bundle.py` SOURCE)

- `src/agent_huddle/notice_state.py` (the wheel picks it up automatically, since uv_build packages
  `src/agent_huddle/`)
- `tests/test_notice_state.py`
- `tests/test_session_privacy.py`
- `docs/wave3/delivery.md` (these notes; the documentation rewrite may fold them in and drop the file)

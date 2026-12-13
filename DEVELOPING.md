# Develop and reproduce a handoff

Use a separate checkout and a disposable mailbox. Never point a test or an experiment at a live mailbox. The
source entry point is `huddle.py`; `python3 huddle.py capabilities` needs no installation. `bootstrap.py`
installs the wheel and writes a per-agent operating context. `bundle.py` verifies and packages the source and
built distributions.

## Modules

| File | Holds |
| --- | --- |
| `src/agent_huddle/cli.py` | The mailbox (`Mailbox`), the message protocol, retention, and every CLI command. |
| `src/agent_huddle/channels.py` | Rosters, channel seats, joining and leaving, `channels` and `prompt`. |
| `src/agent_huddle/discovery.py` | Finding and writing a workspace binding, linked git worktrees. |
| `src/agent_huddle/team.py` | `team-join`: channel selection and taking a seat in one transaction. |
| `src/agent_huddle/foundation.py` | The brief, its routes and the `foundation` block. |
| `src/agent_huddle/notice_state.py` | The caller-side state of `notices --cooldown`. |
| `src/agent_huddle/hosts.py` | `hosts plan|install|uninstall` and the user-level skill text (`SKILL`). |
| `src/agent_huddle/diagnostics.py`, `snapshot.py` | `doctor` and `backup`. |
| `src/agent_huddle/mcp_server.py` | The optional env-bound MCP server, `agent-huddle-mcp` (needs the `mcp` extra). |
| `src/agent_huddle/mcp_stdio.py` | MCP over stdio with the standard library only: the JSON-RPC wire, version negotiation, the client's roots and shutdown. The caller passes the tool table. |
| `src/agent_huddle/hostconfig.py` | `setup`: the preview, apply, undo and check of the user-level MCP registrations, with the receipt, backups and machine key. |
| `src/agent_huddle/adapter.py` | `agent-huddle mcp`: the MCP adapter's tools, and the seat and lease each chat holds. |
| `src/agent_huddle/mailbox_ops.py` | Reading and writing the mailbox as one joined seat, and what a tool says when it refuses a call, for both MCP servers. |
| `src/agent_huddle/chatseat.py` | Each chat's secret seat key, from the host's chat ID and the machine key. |
| `src/agent_huddle/leases.py` | Seat leases: a lock per seat that a running adapter holds and its death frees. Listener leases: the shared lock request listeners hold, which `wake.listener_status` probes. |
| `src/agent_huddle/workspace.py` | Which folder and project an adapter's chat works in, kept to its first project. |
| `src/agent_huddle/wake.py` | Request selection, a durable per-seat dispatch checkpoint, whether a seat's request listener is armed on this machine, and fixed notices to the Claude Code inbox socket. |
| `src/agent_huddle/parent_exit.py` | Binding a host-owned one-shot listener to the process that started it, through an OS exit event on macOS, Linux and Windows. |
| `src/agent_huddle/mail_events.py` | Interruptible mailbox change waits on macOS, Linux and Windows. |
| `src/agent_huddle/codex_wake.py` | A fixed notice queued on the joined Codex thread through its local app server. |
| `src/agent_huddle/pairing.py` | Network pairing: the invite code and how a typed code is read and shown, the version 1 pairing proofs, their encodings and the short key, and the join line (`ah1:` addresses, code and optional pin). |
| `src/agent_huddle/tlspin.py` | The hub's TLS identity: its Ed25519 key and self-signed certificate (RFC 8032 and RFC 8410, the only crypto written here), and the TLS 1.3 server, pinned-client and pairing contexts. |
| `src/agent_huddle/netcli.py`, `server.py` | The foreground hub, owner commands and version 1 HTTPS handlers. |
| `src/agent_huddle/netseats.py` | Grant-scoped seat selection and lease ownership for remote machines. |
| `src/agent_huddle/netmail.py`, `netaudit.py` | Seat-scoped remote mail, immutable send origins, per-machine quotas and the audit mirror. |
| `src/agent_huddle/netapi.py`, `grants.py` | Request validation, pairing rate limits, invite redemption, machine authentication and project-scoped revocation. |
| `src/agent_huddle/remote.py`, `clientconf.py` | The pairing client, pinned reconnects, private per-hub credentials and public workspace bindings. |
| `bootstrap.py` | Verified install, the workspace launcher (`LAUNCHER`) and the project skill (`BOUND_SKILL`). |

The SQLite indexes are still named `bridge_*`, from the project's first name. Renaming them would change the
mailbox format for no gain, so they stay.

## Send contract for `POST /v1/send`

`agent_huddle.netapi.send_v1(raw_bytes, *, authorized_mail)` implements the request body and receipt. Pass
a UTF-8 JSON object with `id`, `sender`, `recipient` and `body`. Use full seat names for both addresses.
The 0.6 defaults apply when optional fields are omitted. A send has no `reply_to` by default,
`ttl` is a JSON number in seconds (default 86400), `kind` is `handoff` and `complete` is false.
The JSON envelope is limited to 512 KiB and the message body to 64 KiB of UTF-8. Invalid fields or
schema yield 400, a sender different from the authorized seat yields 403, and an oversized envelope
yields 413. If the mailbox finds the seat is no longer held, the call yields 409.

The caller supplies `authorized_mail`, a context manager that yields the mailbox and trusted seat in one
write transaction. After commit, the receipt contains `message_id`, `state`, `kind`, `recipient` and
`recipient_seat`, plus the stored `created_at`, `updated_at` and `expires_at` timestamps. A client can
show the original expiry after a retry. If the response is lost, delivery is unknown. Retry the same
message with the same ID.
To compare lifetimes on retry, the mailbox checks `created_at + ttl` against the expiry stored in SQLite.
Very close fractional lifetimes can round to the same timestamp.

The hub checks the machine bearer, private `X-Huddle-Seat-Key`, held seat and send grant in the
transaction that writes the message. Each machine may originate 60 new messages per rolling minute
and 1,000 per rolling 24 hours across its seats. An identical retry by the originating machine uses
no additional quota. A new send over either limit receives 429.

The message and its immutable origin commit together in `mailbox.sqlite3`. The hub mirrors the project,
message ID, machine ID, body size in UTF-8 bytes and creation time from `send_origins` into
`network.sqlite3`'s `send_audit` table. Pending records can be replayed after an interruption.

## Reading remote mail

`POST /v1/inbox` and `POST /v1/show` require the same bearer and `X-Huddle-Seat-Key`. Send a JSON object
with `agent` set to the full identity of the held seat. Inbox lists unfinished incoming mail with optional
integer `limit` (1–50, default 20) and `offset` (0–1,000,000, default 0). Its `messages` rows exclude
the body. Show also requires `id` and returns the message body to its recipient. An unavailable ID returns
404. Each message in either response includes `from_machine`. It holds the original sending machine's ID
or null for local mail.

`POST /v1/ack` records one acknowledgement step for a message addressed to the held seat, with the same bearer
and key. Its object has exactly `agent`, `id` and `state` (`received`, `running`, `completed` or `failed`), and
the step follows the CLI's rules: forward only, a note may close at once, and a request is completed only by
sending its answer with `reply_to` and `complete`. The reply is exactly `{"message_id", "state"}`. Repeating
the recorded step is harmless. A missing ID and another seat's message both return 404, and a refused step
returns 400. Acknowledging needs no send grant: it is the recipient's own bookkeeping.

## Remote seat claims

A paired client sends a JSON object to `POST /v1/join` on a pinned TLS connection. It supplies its bearer,
`X-Huddle-Protocol: 1` and the content type `application/json`. The body contains a granted base `role` and
the adapter's private chat `key`. The key starts with `m1-` followed by 26 uppercase Base32 characters.
Optional `channel` selects an explicit channel. Optional `routes` contains distinct channel names computed
from the client's local brief. Each requested channel must fall within the grant.

The public receipt contains `project`, `agent`, `channel`, `identity`, `status` and `selection`. Rejoining
with the same machine and key renews the lease. A different key on the same machine can take over the same
role's seat after 600 seconds of inactivity. Its receipt also includes `previous_holder_idle_seconds`.
Malformed requests receive 400, refused credentials 401, grants that exclude the role or channel 403,
and occupied or ambiguous seats 409.

The hub reads the current grant and writes the seat and lease in one SQLite transaction. Revocation first
invalidates the credential, then removes the matching machine's seats. If cleanup is interrupted, a retry,
hub startup or an authorized join can finish it. Startup and authorized joins also release seats whose
grant has expired. Mail stays in the mailbox for the next seat holder.

## Pairing contract for `POST /v1/pair` (version 1)

`pairing.py` computes every value and proof below; the hub and the client follow the rules. The five vectors in
`tests/test_pairing.py` are the reference for the bytes. A change to any value, label or encoding is a new
version (`ah-pair-v2`), never an edit.

Values:

- `code` is `normalize(typed)`: 16 Crockford characters, whatever case or separators were typed.
- `K = HMAC-SHA256(key=code, message=b"agent-huddle pairing v1")`, the raw 32 bytes and never their hex. The
  hub stores K with each invite and never stores the code.
- `fp` is the SHA-256 of the DER certificate the hub presents on the pairing connection. A full-pin join line's
  `sha256=` value is the same quantity.
- `nonce` is 32 bytes from `secrets`, new for every attempt.
- Outside an HMAC key, every 32-byte value is written as exactly 64 lowercase hex characters: in the proof
  messages, in JSON and in the join line. Nothing normalises hex, and `from_hex` refuses every other form.

```
client_proof = HMAC-SHA256(K, "ah-pair-v1|client|" + hex(fp) + "|" + hex(nonce))           147-byte message
server_proof = HMAC-SHA256(K, "ah-pair-v1|server|" + hex(fp) + "|" + hex(nonce)
                              + "|" + hex(SHA-256(credential)))                             212-byte message
```

Proofs are compared with `proof_matches` (`hmac.compare_digest`) and nothing else.

The request is a JSON object with exactly the keys `nonce` and `proof`, both 64 lowercase hex, read with the
unique-field rule and capped at 512 KiB, as for send. A 200 reply carries `hub_id`, `machine_id`, `credential`,
`project`, `roles`, `channels`, `aliases`, `default_channel`, `addresses`, `repo_ids`, `send_allowed` and
`server_proof`. The credential is a printable ASCII bearer, `ah1_<machine_id>_<secret>` with a 256-bit random
secret, and the hub stores only the secret's hash. The server proof covers the credential exactly as sent.

The hub:

1. Counts every attempt, malformed ones included, against 5 per minute per transport source before it takes the
   write lock. An attempt over the limit gets 429.
2. Refuses a malformed request with 400, with a fixed message that names the field and never its value, or with
   413.
3. Starts every write transaction that creates an invite or answers a pair attempt by deleting every expired
   invite, so no expired K waits for startup: a hub can run for weeks.
4. Under `BEGIN IMMEDIATE`, after that purge, computes the expected client proof of every live invite with its
   own certificate's `fp`, honouring each invite's `--from` for the actual peer, and requires exactly one
   match.
5. Deletes that invite, K included, checks that exactly one row changed, creates the machine, its grant and its
   credential hash, commits, and replies 200.
6. When no live invite matches, commits only the purge and answers one generic 401 that carries no server
   proof, so a mistyped, expired and used code look the same. The rate debit stands on every refusal.
7. Treats a failed consume, mint or commit as a storage failure, not a refusal: it rolls back and is never
   reported as a pairing. Store contention gets 503.
8. Keeps at most 64 live invites. A new invite at the cap is refused, and a live invite is never evicted.

The client:

1. Opens one TLS 1.3 connection that never reconnects by itself, and reads `fp` from that socket's certificate.
   A certificate seen on any other connection never counts.
2. With a full-pin line, compares the pin with `fp` after the handshake and before it sends any HTTP byte, and
   on a mismatch closes the connection and reports a certificate mismatch. With a short line, it prints
   `short_key(fp)` for the owner to compare with the hub's.
3. Sends a new nonce and its client proof on that connection. A retry, a reconnect or another address starts
   again at step 1.
4. Accepts replies up to 512 KiB, never follows a redirect, and parses the reply with the unique-field rule.
   If the hub omits the length, a one-byte probe distinguishes an exact-size frame from an oversized one.
   A missing, duplicate or malformed `server_proof`, or a `credential` that is missing, empty or not ASCII text,
   is a failed check. It checks `server_proof` against the received credential before it reads any other field.
   On any failure it discards the reply and pins and stores nothing.
5. Validates the whole reply and the credential's machine id, then stores that connection's DER and its SHA-256
   together in private client state.
6. Treats a response lost after sending, or a 200 it cannot use, as an unknown outcome: the hub may have paired
   this machine. It tells the owner to check the hub's machine list and revoke what they don't recognise. A
   retry needs a new invite.

## Build and test

From the source or the extracted ZIP:

```sh
uv build --offline --no-cache
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
python3 bundle.py --output /absolute/path/agent-huddle-0.9.1-release.zip
```

Use uv with its compatible 0.13 build backend, or make the declared build dependency available offline. The
wheel needs only Python and SQLite. Build before testing: the bootstrap and documentation tests use the real
wheel in `dist/`. After source changes rebuild before shipping; `bundle.py` rejects differences between source
and built artifacts.

When changing the MCP adapter, run the suite in an environment with the `mcp` extra installed, so the
transport tests run; core-only environments skip them. PROVIDERS.md covers the client transports and the checks
that need a real account.

The documents are tested too (`tests/test_docs.py`): the README quickstart and the tutorial run in a temporary
home, `docs/commands.md` must show every command and option of the real `--help`, every relative link must
resolve, and no tracked file may contain a machine path. Change the documentation with the code.

## Adding a file

Two hand-kept lists decide what ships, and `tests/test_bootstrap.py` (`ReleaseListTests`) fails until a new
tracked file is in both: `SOURCE` in `bundle.py`, and `source-include` in `pyproject.toml` (the package, the
readme, the licence and `pyproject.toml` itself are included by uv). Only `.github/` and `.gitignore` stay
behind. Never add a runtime environment, a generated context, a mailbox, a snapshot or a machine-specific
prompt to a release.

## Release checklist

1. Set the version in `pyproject.toml`, `src/agent_huddle/__init__.py`, `bootstrap.py`, `bundle.py`, the four
   plugin manifests under `plugins/agent-huddle/`, the wheel name in `tests/test_bootstrap.py`, and the
   quickstart in `README.md` and `docs/tutorial.md`. `test_one_version_everywhere` and the plugin tests check
   most of them.
2. Add the release to `CHANGELOG.md` (its first heading must be the version) and to `docs/upgrading.md`.
3. If the launcher or the project skill changed, keep the previous release's bytes recognised in `bootstrap.py`
   so a rebind replaces them, with a test.
4. `uv build --no-cache`, run the whole suite, then `bundle.py`.
5. Extract the ZIP to a fresh directory, run the installer twice, run the emitted commands from outside the
   source tree, and go through a channel lifecycle in a disposable root. A local run does not prove that a live
   host wakes up or that a peer is connected.
6. Tag the release and attach the ZIP and its `SHA256SUMS.txt`.

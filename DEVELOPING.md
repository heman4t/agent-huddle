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
| `src/agent_huddle/leases.py` | Seat leases: a lock per seat that a running adapter holds and its death frees. |
| `src/agent_huddle/workspace.py` | Which folder and project an adapter's chat works in, kept to its first project. |
| `src/agent_huddle/wake.py` | The opt-in Claude Code wake: one fixed, body-free notice to the chat's own inbox socket, auth line first, with a cooldown. |
| `src/agent_huddle/pairing.py` | Network pairing (0.7.0, in progress): the invite code, its Crockford base32 alphabet and how a typed code is read. Nothing calls it yet. |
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
This library entry point installs no listener. Header negotiation, authentication, grants, immutable message
origin, wait, the hub and the client are pending.

## Build and test

From the source or the extracted ZIP:

```sh
uv build --offline --no-cache
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
python3 bundle.py --output /absolute/path/agent-huddle-0.6.0-release.zip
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

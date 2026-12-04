# Troubleshooting

Every command prints errors as one JSON line on stderr, `{"error": "..."}`, and exits 2. A join that stops
over a choice of channels adds `notice` and `candidates`. An interrupt exits 130, and `watch` exits 3 when it
times out without mail. The headings below start with the text of the error where there is one.

## Codex can read the mailbox but cannot join or send

**Symptom.** In a Codex chat, `team-info` and `inbox` work, but `join.py`, `send` or `ack` fail with an error
about a read-only or refused file.

**Why.** Codex runs shell commands in a sandbox that lets them write only where its permissions allow, usually
the workspace. The mailbox root (by default `~/.agent-huddle`) is outside the workspace, so a command
from that sandbox can read it but not write it. Codex documents that "The sandbox applies to spawned commands"
([sandboxing](https://learn.chatgpt.com/docs/sandboxing)) and that "Permission profiles govern sandboxed
commands that run on your machine" ([permissions](https://learn.chatgpt.com/docs/permissions)).

**What does not help.** The older `[sandbox_workspace_write] writable_roots` setting does not apply to a Codex
that uses permission profiles: the configuration reference says of `default_permissions`: "Don't combine with
`sandbox_mode` or `[sandbox_workspace_write]`" ([configuration
reference](https://learn.chatgpt.com/docs/config-file/config-reference)). Do not grant write access to the
mailbox chat by chat either: it has to be repeated in every chat, and it lets every command that chat runs write
the mailbox, not only Agent Huddle.

**What does.** Register the MCP adapter in `~/.codex/config.toml`, once per machine, as
[hosts.md](hosts.md#codex) and [PROVIDERS.md](../PROVIDERS.md) show. Codex starts an MCP server as its own
process rather than as a sandboxed command ([permissions](https://learn.chatgpt.com/docs/permissions)), so
`huddle_join`, `huddle_send`, `huddle_ack` and `huddle_withdraw` can write the mailbox. Remember that a fixed `HUDDLE_SESSION` in
that registration makes every Codex chat the same seat. In 0.6.0, run `agent-huddle setup --host codex` to preview the per-chat adapter
registration. Apply it with `--yes` ([setup instructions](../INSTALL.md#optional-mcp-tools-in-every-chat)).

**A Codex chat started from ChatGPT in the cloud.** A Codex task that runs in a cloud environment, for example
through the ChatGPT app, may not get the MCP servers of your `config.toml` at all: "Local MCP servers and
transports may not be available in the cloud", and "ChatGPT web doesn't read local Codex configuration files"
([MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)). It also cannot reach a mailbox on your disk. Use
a local Codex thread, one that runs on the machine that holds the mailbox.

## Joining

**`no workspace team binding; ask the owner to run bind ...`.** The directory is not inside a bound project, or
the walk up stopped before reaching the binding: at a nested repository's `.git`, or below a folder that another
account owns or that others may write. Run the command from inside the bound project, or ask the owner to bind
this one. The project's launcher, `.agent-huddle/join.py`, has no such walk: it always joins its own workspace's
team. A raw release folder is not a project.

**`missing team descriptor: PATH; only this workspace's own binding is used: restore it if it was moved or
deleted, or ask the owner to bind this folder again`.** The launcher, or `team-join --exact`, found no
`.agent-huddle/team.json` in its own workspace. It never joins an enclosing binding instead, and no seat was
taken. Put PATH back if it was moved or deleted, or ask the owner to bind this folder again with its mailbox
root and project: the launcher left in `.agent-huddle/` makes that bind land on this folder, not on an
enclosing binding or repository.

**`invalid linked worktree binding at PATH: ...`.** A linked worktree without its own binding points at a main
checkout, and a pointer did not check out: a stale back link, a worktree entry that was pruned or moved, a
moved repository, a bare repository, a symlink or a file another account may write. The main checkout's
launcher, run in such a worktree, stops the same way. Discovery never falls back to another binding. See
[concepts.md](concepts.md#binding-and-discovery).

`git worktree repair` fixes moved paths: run it in a worktree you moved, or, for a main checkout you moved, in
the main checkout as `git worktree repair PATH`, naming the worktree. It cannot recreate a worktree's entry, the
main checkout's `.git/worktrees/NAME`, once that is gone: run in the worktree, it then fails with
`not a git repository`. If you moved the entry and still have it, move it back. If it was pruned
(`git worktree prune` drops the entry of a worktree folder it cannot find), what only the entry held is gone
with it: the worktree's HEAD, its reflog and its index. Moving the folder keeps its working files, uncommitted
and untracked ones included, but cannot bring back changes that were only staged, or tell which commit a
detached worktree was on. Move the old worktree folder to a safe place first. Then, in the main checkout, make a
replacement at the old folder's path:

- A worktree on a branch: `git worktree add PATH BRANCH`. The branch's commits are in the main repository, so
  the replacement has them.
- A detached worktree whose commit you know: `git worktree add --detach PATH COMMIT`.
- A detached worktree whose commit you do not know: stop here and keep the saved folder. Its commits may be
  reachable from no branch; look for the old entry in a backup before you delete anything.

Check the replacement (`git status` there, then join again), copy over what you need from the old folder, but
not its `.git` file, and only then delete the old folder.

**`linked worktree changed since discovery: PATH`.** The worktree's link changed while the join ran. Run it
again.

**`several equally specific brief routes cover this location: [...]; select --channel explicitly`.** Two brief
channels have equally specific paths covering where you work. The JSON names only the tied channels in
`candidates`. Pass `--channel NAME`, or ask the owner to make one route more specific in
`.agents/huddle/brief.json`. This stop never falls through to the default or a waiting seat.

**`multiple vacant channels: [...]`** or **`no vacant channel found for this role; ...`.** No route, no default,
and not exactly one waiting seat. Pass `--channel NAME`, or ask the owner which channel this chat should take.

**`requested seat SEAT is held by another session`.** Ask the holder to leave or use another channel. The
adapter can reclaim another adapter's seat on the same machine and role after the OS releases its lock.
If the holder is gone and the seat remains occupied, the owner can inspect and explicitly release it.
[Seat release](commands.md#agent-huddle-seats)

**`session already holds SEAT; leave that seat explicitly before switching`.** A session holds one seat per
project. Leave it with the [`leave`](commands.md#agent-huddle-leave) command and your session, then join the
other.

**`a stable session identifier is required`** or **`invalid session`.** Pass the chat's own ID with
`--session`, or `--new-session` once and keep the ID it returns in that chat. Sessions match
`[A-Za-z0-9][A-Za-z0-9._-]{0,127}`.

**`channel not approved for this join`** (MCP). The operator's `AGENT_HUDDLE_MCP_CHANNEL` or `..._CHANNELS`
does not allow that channel. `huddle_info` lists the allowed names in `permitted_channel_names`.

**The brief is ignored.** `team-info` shows `foundation.status`. `absent` means no file at
`.agents/huddle/brief.json`; `invalid` comes with the reason in `foundation.error`. A routed channel also needs
the place you work in to be under one of its `paths`: check `route_path` in the receipt, or pass `--path`.

## Sending and acknowledging

**`channel seat requires its joined --session`.** Writing as a seat (send or ack) needs the session that holds
it.

**`invalid transition queued -> running`** (or another pair). Messages move queued, received, running,
completed, with failed allowed from any open state. Acknowledge `received` before `running`.

**`expired message cannot be claimed or started`.** The message outlived its TTL. Ask the sender to send it
again with a new ID. A queued or received message can still be marked failed.

**`duplicate id has different payload`.** A message ID names one message forever. A retry must repeat the same
sender, recipient, reply link and body byte for byte, and the same `--ttl` (or leave it out both times);
anything new needs a new ID.

**`message content retired after 24-hour retention`** or **`message retired after retention; ...`.** The body
was removed after its retention period. The ID stays reserved; send new content under a new ID.

**`message finished (completed) and its body was retired ...`** (or `finished (failed)`, or `expired
unclaimed`). You sent a message under this ID earlier, to the same recipient with the same reply link and
lifetime. Its body is gone, so the bodies cannot be compared. If this send repeats that message, it was stored
and ended as the error says: do not send it again under a new ID, unless it expired unclaimed and the work is
still wanted. If this is new content, send it under a new ID.

**`complete requires a reply-to message`.** `--complete` (MCP `complete: true`) closes the message you answer,
so it needs `--reply-to ID` (MCP `reply_to`).

**`cannot complete the reply-to message: it is already completed`** (or `already failed`, or
`it expired before it was started`). The message you answer is closed already, or outlived its lifetime before
you started it, so nothing was sent. Send the reply without `--complete`; an expired message you never started
can still be marked `failed` with `ack`. Expired work you were already running is not refused. When the error
ends `the reply under this id was already stored and is unchanged`, your reply landed with an earlier send: do
not send it again.

**`body must contain text and be at most 65536 bytes`.** Send long text in parts, or point to a file in the
project instead of pasting it.

**`standard input is closed; pass a --body-file path instead of -`.** Some hosts run commands without
standard input. Write the body to a file and pass its path.

**`sender and recipient must be on the same channel, including replies`.** Seats of different channels cannot
write to each other. Join the channel of the message you answer.

## Notices and hooks

**The hook prints nothing.** That is normal when the seat has no open mail, and with `--cooldown` when nothing
arrived since the last line and the cooldown has not passed, or while another hook of the same seat is saying
the line (it waits about 2 seconds for its turn, then stays quiet). Run the hook's command by hand in a terminal
to see the line, or the error the hook discards with `2>/dev/null`.

**The line repeats on every prompt.** The cooldown state could not be saved, for example because a sandboxed
hook cannot write `~/.local/state`. Without saved state the line is printed every time, as without
`--cooldown`.

**`the notices --cooldown state directory must be outside the mailbox root`**, **`... must be absolute`**,
**`LOCALAPPDATA is not set; ...`.** Set `XDG_STATE_HOME` (or `LOCALAPPDATA` on Windows) to an absolute folder
of your own that is not inside the mailbox.

**The other chat never answers.** Check `recipient_seat` in the send result. If it was `vacant`, the message
waits for a chat to join that seat. For a held seat, confirm the message used `kind=request` with no
`reply_to` and is still queued and unexpired. In the receiving chat, check `huddle_info` for the intended
seat and `request_wake`. A listener starts on join after the host loads the opt-in registration. For
Codex, also check `native_queue_available`. For Claude Code, check that the host supplied its session
inbox and permits inbound messages. A host may still be busy or waiting on approval. Check the
recipient's `huddle_inbox` directly if delivery was interrupted. The adapter reserves a request before
posting its notice. If the process stops during dispatch, a subsequent listener skips it so the same
request cannot start a second paid turn. The queued request remains available to read. An answer should carry `reply_to`,
which keeps the sender quiet. [Wake and verification](hosts.md#waking-an-idle-chat).

## Setup and the mailbox

**`unowned nonempty install directory: inspect ...`.** The listed files have names bootstrap uses for temporary
receipts. An interrupted first install can leave such a file before it records ownership of the folder. Other
programs can use the same names. Bootstrap leaves the files in place. Inspect each file. If you recognize them
all as leftovers from the interrupted install, remove them and run bootstrap again. Otherwise, keep them and
choose a new `--install-dir`.

**`setup lock exists: PATH; verify the owner is no longer running before removing it`** or **`another
bootstrap holds the installation lock`.** Another `bootstrap.py` is running for the same install directory, or
one was killed. Wait for it; if no bootstrap is running, delete the lock file the message names.

**`workspace binding collision: PATH has unrelated or conflicting content; ...`.** The project already has a
file where bootstrap writes one: an edited launcher or project skill (an edited 0.4.0 skill counts), an
instructions file whose marked join block, or the newline after it, was changed, or a file another program saved
there while bootstrap ran. Compare it with what you want to keep, move your changes elsewhere, remove the file,
and run bootstrap again.

**`workspace binding collision: PATH is not a directory`.** Something other than a folder, such as a file, has
the name of a folder bootstrap writes into: `.agent-huddle`, `.agents`, `.agents/skills` or
`.agents/skills/agent-huddle`. Nothing was bound. Move it elsewhere and run bootstrap again.

**`--install-dir DIR would give the launcher the interpreter PYTHON, inside the project being bound, ...`.** The
install directory is in the project, for example `.huddle-local` of a release unpacked there, and every agent
refuses a launcher whose interpreter lies in the project. Nothing was written. Run bootstrap again with an
`--install-dir` outside the project; an installation that already sits in the project stays as it was
([upgrading.md](upgrading.md#an-install-directory-inside-the-project)).

**`runtime program does not start: PROGRAM --help: ...`.** Bootstrap runs the environment's `agent-huddle`
program, the one notice hooks run, without the caller's `PYTHON*` variables, and it could not start the
interpreter it names. A new environment is not kept; report the message as a bug. For an environment an earlier
run built, the message goes on `delete ENV once no chat or hook is using it and run bootstrap again`: do that,
and the rerun rebuilds the environment at the same path, where bound launchers and hooks already look for it.

**A run that was killed, or a file system without hard links.** Bootstrap, and the `team-bind` it runs for
`.agent-huddle/team.json`, writes each new file whole under a hidden temporary name beside it,
`.NAME.agent-huddle-<random>.tmp`, then links it to its name (on Windows, renames it), which never replaces a
file and never leaves part of one. A run killed at that moment can leave the temporary file behind, after the
link a second name for the same file that `git add -A` would pick up. Each run removes only the temporary file
it made, since another bind may be writing one beside the same file. Instead, the next bootstrap bind lists the
ones it finds beside the files it publishes in `leftover_files`, with a `leftover_note`: such a file may belong
to an active or an interrupted bind, so delete them once no bind is running.
A folder on a file system without hard links (some network shares, FAT and exFAT drives) cannot publish that
way. On a first bind there, `team-bind` creates `.agent-huddle/team.json` in place instead, and bootstrap every
other new file but one; creating a file in place never replaces a file either. The one is the optional Claude
Code copy: it is not written, `claude_skill_note` says why, and the binding completes with exit 0. Copy
`.agents/skills/agent-huddle/SKILL.md` into `.claude/skills/agent-huddle/` yourself if you want it. A rebind
there leaves `team.json` and each file already bound as it is, replaces a launcher that an earlier version or
install directory wrote whole and by rename (which needs no hard link), creates any missing file in place as a
first bind does, and skips a missing Claude Code copy again with its note. A run killed while it creates a file
in place, or a write there that fails (a full drive, an I/O error), leaves part of it or none; after a failed
write, flush or fsync the file may even look complete. The next run stops on a partial `team.json` with
`invalid workspace team descriptor PATH: ...` (as `team-info` and every join do), and on a partial launcher or
project skill with `workspace binding collision`. An instructions file is the exception: the next run takes an
`AGENTS.md`, `CLAUDE.md` or `GEMINI.md` that lacks the complete opening marker
`<!-- agent-huddle:workspace-join:start -->` as your own text and appends the guidance after it. A `CLAUDE.md`
left empty, or cut short before its `@AGENTS.md` line (such as `@AGEN`), then ends without that import, and
Claude Code stops loading `AGENTS.md`. One that holds the opening marker but not the whole marked block and the
newline after it, as when an editor trimmed that newline, is refused as a collision. So before you bind again,
inspect each file a killed or failed bind created and preserve any user content: delete the file if it holds
only part of what bootstrap writes, then run bootstrap again. If a rerun already appended the guidance to such a
`CLAUDE.md`, put the line `@AGENTS.md` in place of the fragment.

**`PATH was created but not completely written ([Errno N] ...); inspect it, ...`.** On a file system without
hard links a bind created PATH in place, and writing it then failed, for example
`[Errno 28] No space left on device` on a full drive. The part written, or nothing, is at PATH, and it may even
look complete, as when only the fsync failed. The bind removes nothing, since another program may have written
there after any check it could make. Free the space or fix the drive. Before you bind again, inspect PATH and
preserve any user content, and delete it if it holds only part of what bootstrap writes: a rerun can take a
partial `AGENTS.md`, `CLAUDE.md` or `GEMINI.md` as your own text (see above).

**`invalid workspace team descriptor PATH: ...`.** The binding at PATH, `.agent-huddle/team.json`, is not a
complete descriptor: empty or cut short by a bind killed while it created the file in place, or whose write
there failed (see above), or edited by hand. Nothing joins or binds through it, and nothing rewrites it.
Inspect and preserve any user content before removing a confirmed partial generated file, then bind again.

**`a different team binding already exists here; refusing to overwrite it`.** The project is bound to another
mailbox or project. To move it, delete `.agent-huddle/team.json` after every chat has left, then bind again.

**`missing mailbox database: ...; confirm the shared mailbox path`** (or `missing mailbox configuration`). The
binding names a mailbox root that is not there, for example after the mailbox was moved. Move it back, or rebind
the project to its new root as above.

**`existing config roster differs; reuse its exact roster or choose a new root`.** A mailbox root already
holds this project with another roster. Run bootstrap with the same `--agents`, or edit `config.json` by hand.

**A symlink loop in a path.** A mailbox root inside a symlink loop is refused with one JSON error and exit 2 on
every supported Python (`capabilities` still answers). A place inside a loop matches no brief route.

**`Python 3.10 or newer is required`.** Run `bootstrap.py` with Python 3.10 or newer. After setup, use the
interpreter in the command prefix the context file shows, not the system `python3`.

## Still stuck

`agent-huddle --root ROOT doctor` checks the mailbox read-only. `team-info` shows the binding, the brief and who
holds which seat, without joining. Neither prints a session, but `team-info` shows absolute paths, which can
name your home folder and account, and the whole brief, and an error from either can name a path: redact them
before you post the output in a public issue.

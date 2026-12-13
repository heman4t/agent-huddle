# Upgrading

Every release from 0.3.0 to 0.5.0 uses the same mailbox format, so seats and open messages carry over and
chats on the old and the new release can share one mailbox while they switch. 0.6 changes the format once:
see [0.5 to 0.6](#05-to-06). Each release installs into its own `envs/VERSION-HASH/` folder. Keep the old runtime
with its compatible mailbox snapshot for rollback.

## Before any upgrade

```sh
SNAPSHOT="$HOME/agent-huddle-backup-$(date +%Y%m%d-%H%M%S)"
agent-huddle --root ~/.agent-huddle doctor
agent-huddle --root ~/.agent-huddle backup --out "$SNAPSHOT"
agent-huddle --root "$SNAPSHOT" doctor
```

Use the executable from the current installation, or its Python with `-I -B -m agent_huddle`, and your real mailbox root. The backup
destination must not exist yet and must be outside the mailbox. Wait for `"verified": true`. See
[`backup`](commands.md#agent-huddle-backup).

## 0.9.0 to 0.9.1

The mailbox format, seats and wake checkpoints are unchanged. Verify the backup above, then install
the 0.9.1 bundle into the same installation directory using the original project, roster and session
options. Follow the [0.8 to 0.9 instructions](#08-to-09) for your host. Keep the old runtime for
rollback and stop the old listener before starting its replacement.

Run `doctor` and check [`channels`](commands.md#agent-huddle-channels) after rejoining. A local
listener reports `armed` while waiting. A chat still using a pre-0.9.0 listener can appear `unarmed`
because that version has no listener lease. A paired listener reports `unknown` from another machine.
Use a new request and a linked reply to verify delivery.

## 0.8 to 0.9

1. Verify the backup above and keep the 0.8 runtime and its command arguments. Extract the 0.9.0 ZIP
   into a fresh directory. Run its `bootstrap.py` with the same install directory, mailbox root, project,
   roster and workspace options. Reuse the channel and session for a channel context. Run `doctor`
   from the new runtime. The mailbox format is unchanged.
2. For an MCP host, update the registration to the new executable, preserving approval and wake
   settings. For a fixed identity, follow [the MCP installation steps](../PROVIDERS.md) and keep the
   same arguments and private environment. Reload the adapter and call `huddle_join`. For a per-chat
   adapter with wake enabled, check `request_wake` in `huddle_info` for `listening`. If it says
   `starting`, check again shortly. Restart any separate CLI listener with the new executable.
3. For a CLI seat, stop the old watch and rejoin with the same session. Run the new
   `watch_request_command` for a one-shot listener. It includes `--stop-with-parent`. If the watch
   reports that it is unbound, including under a Windows virtual environment launcher, stop it
   explicitly when the chat ends. See [watch](commands.md#agent-huddle-watch).

To roll back, stop the 0.9 listener and switch the host registration or CLI commands back to the saved
0.8 runtime and arguments. Rejoin using the same mailbox and rearm the old listener.

## 0.7 to 0.8

1. Back up the mailbox using the commands above. Extract the 0.8.0 ZIP into a fresh directory.
   Run its `bootstrap.py` with the existing install directory, mailbox root, project and roster.
   For a channel context, reuse its channel and session. Repeat the original workspace binding
   options to update the launcher and managed skills.
2. Run `doctor` from the new runtime. Join from the upgraded launcher with the same CLI session, or
   update the host registration to the new executable and reload it. Preserve the host's approval
   settings. Existing seats, messages and acknowledgement history carry over.
3. To enable wake-on-request, choose the instructions for the chat that holds the seat.
   Claude Code Desktop and Antigravity can run the join receipt's `watch_request_command` as a native
   background task. Stop any old watcher before arming the new one. Codex and Claude Code per-chat
   adapters can opt in with `setup --host HOST --wake-on-request`. For paired chats, upgrade the hub
   as well so it advertises request waiting. [Host setup and verification](hosts.md#waking-an-idle-chat).

## 0.6 to 0.7

1. Take the verified 0.6 mailbox backup above. Extract the 0.7.0 ZIP into a fresh directory and run its
   `bootstrap.py` with the same install directory, mailbox root, project, roster and workspace options.
   The installer creates a separate runtime. Existing channel seats, messages and acknowledgement history
   carry over.
2. Run `doctor` using the new runtime. CLI users resume their seat with the updated workspace launcher
   and the same chat session ID. For an MCP host, preview `setup --host NAME` using the new runtime,
   preserving the owner's approval choices. Apply the same selection with `--yes`, reopen the host as
   its setup receipt directs, and have the chat call `huddle_info` and `huddle_join`.
3. For chats on another machine, start the hub and pair that machine. Its public workspace binding uses
   `remote.json`. An existing local workspace binding uses `team.json` and keeps selecting the local mailbox.
   See [remote commands](commands.md#agent-huddle-remote).

## 0.5 to 0.6

0.6 adds message kinds and records which seats were joined by a per-chat adapter. The first 0.6 join or
ordinary mailbox open upgrades the 0.5 schema in one transaction. Existing messages become `handoff` and
existing seats keep their sessions. A CLI command that opens the normal mailbox, including `inbox` and
`init`, also runs the usual retention pass for old finished messages. After migration, 0.5 mailbox
operations fail the schema check.

1. **Pause the old clients.** Pause watches, notice hooks and peer writes, then take the verified backup
   described above. Keep the snapshot and the old runtimes for rollback. To rehearse, make a separate
   working copy of the snapshot and use its path as the test mailbox.
2. **Stage every client.** Extract the verified 0.6 release into a new folder. Run its `bootstrap.py` with
   the existing install directory, mailbox, project, roster and base role as shown in
   [INSTALL.md step 3](../INSTALL.md#3-install-the-runtime). A channel-scoped context also needs its
   original `--channel` and `--session` to regenerate commands for that seat. Keep that session private.
   Bootstrap checks the existing root with `doctor`. It can install the new runtime before the new
   schema goes live. For a previously bound workspace, repeat the original binding options to update its
   launcher and project skills. An edited project skill blocks the bind. An edited Claude Code copy is
   reported in `claude_skill_note`. An installation using explicit mailbox paths can continue without
   a workspace binding.
3. **Choose how existing chats will reconnect.**
   - CLI users can use the upgraded context's join command, or the updated workspace launcher, with
     their existing session. A bound launcher reports `already_joined` for the seat it still holds.
   - A fixed-identity MCP client can keep its seat. Stage the 0.6 wheel with the `mcp` extra in a separate
     environment as in [PROVIDERS.md](../PROVIDERS.md). Update the registration's executable to that
     environment and retain the existing arguments and private environment, including the role, project,
     channel and session. Both explicit-root and
     workspace-bound configurations are supported. Reload the client before it next opens the mailbox.
   - To adopt the per-chat MCP adapter, bind the workspace with a roster or aliases that match its host
     names ([INSTALL.md step 5](../INSTALL.md#5-bind-the-workspace)). Have each affected holder leave its
     legacy seat before the new chat joins it. The per-chat adapter derives a new session key and refuses
     to take over a seat claimed by the CLI or fixed operator. For this transition the owner can preview
     `setup --host HOST`, resolve any existing registration of the same name, then apply the reviewed plan
     with `--yes`. A Claude local-scope or project entry can shadow the user entry. Check `shadows` in the
     preview and reload the host.
4. **Switch together.** Once all clients are ready, run the first 0.6 join. If you need to migrate before
   anyone joins, run the new CLI with `--root MAILBOX init` and omit roster options. Run `doctor` with
   the new runtime, then have each chat check its project and role and join its assigned seat. The
   per-chat adapter's `huddle_info` and `huddle_channels` can inspect a 0.5 mailbox during staging.
   Update notice hooks to the new executable before resuming them. If the user-level skill was previously
   installed, preview `hosts plan` with the new runtime before applying `hosts install --yes`.

To go back, stop the clients and switch to the snapshot from before the upgrade
([rolling back](#rolling-back)). The snapshot contains only the messages present when you took it.

## 0.4 to 0.5

1. Extract the 0.5.0 ZIP into a new empty folder.
2. Run its `bootstrap.py` with the same `--install-dir`, `--root`, `--project`, `--agent`, `--agents` and
   `--bind-workspace` as the first time, and the same `--default-channel`, `--alias` and
   `--add-agent-guidance`, if you used them. It adds `envs/0.5.0-…`, replaces the launcher
   `.agent-huddle/join.py` and the project skill that 0.3.0 or 0.4.0 wrote, and adds the Claude Code copy of the
   skill in `.claude/skills/agent-huddle/`. A launcher or skill you edited stops the run with
   `workspace binding collision`: keep your changes elsewhere, remove the file and run again. If that install
   directory is inside the project, follow [the steps below](#an-install-directory-inside-the-project) instead.
3. In each chat that holds a seat, run `.agent-huddle/join.py` again with its own session. It answers
   `already_joined` with a command prefix for 0.5.0; use only that from then on.
4. Update your notice hooks: the path in each hook names the old `envs/0.4.0-…/bin/agent-huddle`. Point it at
   the 0.5.0 one and add `--cooldown`, as in [hosts.md](hosts.md#the-notice-hook-for-every-host).
5. If you use the MCP adapter, install the 0.5.0 wheel with the `mcp` extra into its environment, as
   [PROVIDERS.md](../PROVIDERS.md) describes, and restart the host.
6. When every seated chat has switched, and step 2 has been run for every workspace bound to this install
   folder (a launcher not rewritten still names `envs/0.4.0-…`), delete `envs/0.4.0-…` from the install folder.

What changes for you:

- **The launcher routes by the place of your task.** It still joins the team of the workspace it lives in, as
  0.4.0 did, and now takes `--path` (default: the current directory) to pick the brief route that covers that
  place. Run from a linked worktree of the workspace, it uses that worktree's brief; from anywhere else, it
  routes nothing. If the workspace's `.agent-huddle/team.json` is gone, it now stops with `missing team
  descriptor` instead of joining an enclosing binding, as 0.4.0's could; restore the file, or bind that folder
  again (the launcher makes the bind land there).
- **Messages live 24 hours by default**, instead of one hour. Pass `--ttl 3600` if you relied on the shorter
  lifetime. Messages sent before the upgrade keep their expiry.
- **`CLAUDE.md`.** 0.4.0's `--add-agent-guidance` created a `CLAUDE.md` holding only the marked join block. Claude
  Code reads `AGENTS.md` only when the project has no `CLAUDE.md`, so replace that file's content with the single
  line `@AGENTS.md` (or put that line first). The 0.5.0 bootstrap does not rewrite an existing `CLAUDE.md`.
- **New, and optional:** the brief and its routes ([concepts.md](concepts.md#the-brief-and-routes)), `hosts` for
  the user-level skill ([hosts.md](hosts.md)), `notices --cooldown`, linked worktrees that use the main checkout's
  binding, and `team-info` before the mailbox database exists.
- **New in the output:** join receipts carry `selection` and `route_path`; `team-info` and `team-join` carry
  `foundation`; `capabilities` reports `"seat_ownership": "cooperative"` and lists `hosts`. A join that has
  several equally specific routes stops with exit 2 instead of choosing.

### An install directory inside the project

0.4.0 bound a project with any `--install-dir`, also one inside the project, such as `.huddle-local` of a
release unpacked there. Its launcher starts an interpreter in the project, which agents now refuse to run, and
the 0.5.0 bootstrap refuses to bind with such a folder: it stops before writing anything and leaves the old
installation as it is. Move the runtime out instead:

1. Run the 0.5.0 `bootstrap.py` with a new `--install-dir` outside the project, and otherwise as in step 2
   above. Name the mailbox you use now with `--root`: if the first install took the default, it is the
   `mailbox` folder inside the old install folder, and it stays in use. This installs the runtime outside the
   project and binds again, which replaces the launcher with one that names the new interpreter.
2. Take steps 3 to 5 above, pointing the hooks at the new install folder.
3. Only then, if you no longer want it, delete the old install folder yourself; bootstrap never deletes, moves
   or changes it. Keep a mailbox that is still in use inside it, and remember that its `envs/0.4.0-…` is what
   [rolling back](#rolling-back) uses.

## 0.3 to 0.4

The same steps as above, with the 0.4.0 ZIP. `channels` rows report `held` instead of `session`: a script that
read a holder's session from the listing has to stop, because a seat's session belongs only to the chat that
holds it. The 0.3.0 CLI still prints holder sessions in `channels`, so delete `envs/0.3.0-…` once every chat
has switched. From 0.3 you can also go straight to 0.5: the 0.5.0 bootstrap recognises the 0.3.0 launcher and
skill.

## 0.2 to 0.3

0.3.0 renamed agent-bridge to agent-huddle: the Python package (`agent_huddle`), the CLI (`agent-huddle`,
`agent-huddle-mcp`), the MCP server and its `huddle_*` tools, the environment variables (`HUDDLE_*`,
`AGENT_HUDDLE_MCP_*`) and the workspace folder (`.agent-huddle/`). The mailbox format is unchanged, so an existing
mailbox keeps working; the default root is now `~/.agent-huddle`, so name an existing root with `--root`.
Bind again with a new `--install-dir`, because the installer does not adopt a 0.2 runtime folder. Then delete
the workspace's `.agent-bridge/` folder and `.agents/skills/agent-bridge/`, and remove the
`<!-- agent-bridge:workspace-join:start -->` … `end -->` block from `AGENTS.md`, `CLAUDE.md` and `GEMINI.md`,
so agents see only the new launcher.

## From 0.1, or from a bridge without `config.json`

A new private root is the safest start. For a portable 0.1 store: stop the old consumers, keep the original,
and copy the whole root while nothing writes to it. On the **copy**, run `agent-huddle --root COPY init` without
roster arguments, then `doctor`. Initializing the copy creates the new tables and runs retention, which can
retire old finished message bodies; keep the unmodified original. Check some messages and the project routing
before switching. Never run two generations on the same live mailbox.

A machine-specific bridge without `config.json` is not migrated automatically. Keep an untouched backup, give an
explicit roster on a disposable copy, and look for any name that could be both a base agent and a channel seat.
If an old assignment cannot be represented without ambiguity, use a fresh root and finish pending work on the
old bridge.

## Rolling back

From 0.6 to 0.5, the mailbox cannot come back with you: 0.5 refuses a mailbox that 0.6 has upgraded. Stop every
chat, switch to the snapshot you made before upgrading, as [`backup`](commands.md#agent-huddle-backup)
describes, and take the steps below with the 0.5 runtime. Messages sent since that snapshot are lost. If you ran
`setup --yes`, first run `setup --undo --yes` with the 0.6 runtime: its entries start `agent-huddle mcp`, which
0.5 does not have.

To go back from 0.5 to 0.4:

1. The `envs/0.4.0-…` folder still works until you delete it: chats can keep or return to its command prefix.
2. The workspace files are 0.5.0's now, and the 0.4.0 bootstrap refuses them as a `workspace binding
   collision`. Delete `.agent-huddle/join.py`, `.agents/skills/agent-huddle/` and `.claude/skills/agent-huddle/`
   (not `team.json`), then run the 0.4.0 `bootstrap.py` with the same options as before.
3. Re-run the 0.4.0 launcher in each seated chat; it answers `already_joined`.
4. Point hooks back at the 0.4.0 executable and drop `--cooldown`, which 0.4.0 does not have.
5. Remove the 0.5.0 user-level skill, which describes 0.5.0: run `hosts uninstall --yes` with the 0.5.0
   runtime ([hosts.md](hosts.md#the-skill-in-every-project-agent-huddle-hosts)), since 0.4.0 has no `hosts`
   command, or remove the plugin from each host you installed it in.

The mailbox needs no change: seats, messages and their expiry carry over both ways. A 0.4.0 client ignores the
brief. If anything is wrong with the mailbox itself, switch to the backup you made before upgrading, as
[`backup`](commands.md#agent-huddle-backup) describes.

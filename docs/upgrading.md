# Upgrading

Every release from 0.3.0 to 0.5.0 uses the same mailbox format, so seats and open messages carry over and
chats on the old and the new release can share one mailbox while they switch. 0.6 changes the format once:
see [0.5 to 0.6](#05-to-06). Each release installs into its own `envs/VERSION-HASH/` folder beside the old one,
so the old command prefix keeps working until you delete it.

## Before any upgrade

```sh
agent-huddle --root ~/.agent-huddle doctor
agent-huddle --root ~/.agent-huddle backup --out ~/agent-huddle-backup-before-0.5
agent-huddle --root ~/agent-huddle-backup-before-0.5 doctor
```

Use the full command prefix from your context file for `agent-huddle`, and your real mailbox root. The backup
destination must not exist yet and must be outside the mailbox. Wait for `"verified": true`. See
[`backup`](commands.md#agent-huddle-backup).

## 0.5 to 0.6

0.6 adds a `kind` column to the mailbox's messages. The first 0.6 command, join or MCP write tool that opens a
0.5 mailbox upgrades it in place, in one transaction: every message, acknowledgement and seat is kept, and each
existing message becomes a `handoff`, which is acknowledged as every message was before. `doctor`, `backup` and
`team-info` read a 0.5 mailbox without changing it. An MCP read tool cannot read it yet and says
`mailbox has the 0.5.0 layout`; any write, such as `init` or `huddle_join`, upgrades it.

From then on 0.5 refuses the mailbox: each 0.5 command, join and MCP tool stops with `incompatible mailbox
schema: columns or primary key of messages` and exit 2, and writes nothing. So 0.5 and 0.6 chats cannot share
a mailbox while they switch:

1. Back up the mailbox, as [above](#before-any-upgrade).
2. Take the steps of [0.4 to 0.5](#04-to-05) with the 0.6 ZIP, for every chat of the mailbox before any of them
   uses it again. A chat still on 0.5 gets the error above until it switches. The bind replaces the launcher,
   the project skill and its Claude Code copy that 0.5.0 wrote; the skill now says how to send each kind of
   message. An edited project skill stops the run with `workspace binding collision`, and an edited Claude Code
   copy is left as it is, with a `claude_skill_note`. If you installed the user-level skill, run `hosts install
   --yes` again to update it.
3. Optional, once per machine: to give every chat the MCP tools, preview `agent-huddle setup` with the 0.6
   runtime, then run `setup --yes` ([INSTALL.md](../INSTALL.md#optional-mcp-tools-in-every-chat)).
4. Then remove the MCP registrations you wrote by hand for 0.5. Setup never overwrites an `agent-huddle` entry it
   did not write: it refuses that host, and the error shows the entry it would add. That happens, for example,
   when Codex's `config.toml` already has an `[mcp_servers.agent-huddle]` table from `codex mcp add`, or
   `~/.gemini/settings.json` or `~/.cursor/mcp.json` has an `agent-huddle` entry. Delete that entry, or rename
   it to keep the operator's server ([PROVIDERS.md](../PROVIDERS.md)), and run setup again. A Claude Code entry
   made with `claude mcp add --scope local`, or a project `.mcp.json` entry, named `agent-huddle` is not refused,
   but it overrides setup's user entry: the preview lists it under `shadows`. Remove it too.

To go back, switch to the backup you made before upgrading ([rolling back](#rolling-back)); 0.5 cannot use the
upgraded mailbox, and messages sent since the backup are not in it.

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

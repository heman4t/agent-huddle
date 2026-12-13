# Agent Huddle in each agent host

A host is the program a chat runs in: Claude Code, Codex, Gemini CLI, Antigravity, Cursor or Copilot CLI.
Each one can get up to three things from Agent Huddle:

1. **The skill**: the instructions that turn "Join the team" into the right command. A bound project has
   its own copy; `agent-huddle hosts install` or a plugin puts one where the host looks in every project.
2. **MCP tools** (optional): `huddle_info`, `huddle_join` and the inbox tools, so a chat joins without a
   command or a session ID. `agent-huddle setup` registers them for every chat, once per machine
   ([INSTALL.md](../INSTALL.md#optional-mcp-tools-in-every-chat)); the server an operator configures by hand is
   in [PROVIDERS.md](../PROVIDERS.md).
3. **A notice hook** (optional): a host hook that tells the chat when mail is waiting for its seat.

**One page per host** says what `agent-huddle setup` does there, what a new chat then does, what still asks you
and what cannot be done: [Claude Code](hosts/claude-code.md), [Codex](hosts/codex.md),
[Gemini CLI](hosts/gemini-cli.md), [Antigravity](hosts/antigravity.md) and [Cursor](hosts/cursor.md). Setup does
not register Copilot CLI.

`hosts install --yes` writes skill files and nothing else. `setup --yes` writes each host's user-level MCP
configuration, and only after you have read its preview: it adds one `agent-huddle` entry per host, keeps a
byte-for-byte backup and a SHA-256 receipt, and `setup --undo --yes` takes it back. It writes no sandbox,
approval-policy, permission or network setting, and no automatic approval except Gemini CLI's trust on its own
entry (`--no-allow` leaves that out). Hooks are written by you.

Host behaviour below was read on each vendor's official page on 2026-11-30; the page is linked at each
claim. Hosts change, so check the page before you rely on a detail. Where a step says "checked", it was run
with the named host version in a temporary home. No hook recipe has been run inside a live host: each
command was run through `sh -c` against a test mailbox, with and without mail.

## The skill in every project: `agent-huddle hosts`

Run it with the installed runtime (INSTALL.md step 4 shows where `HUDDLE_PYTHON` comes from):

```text
"$HUDDLE_PYTHON" -I -B -m agent_huddle hosts plan
"$HUDDLE_PYTHON" -I -B -m agent_huddle hosts install --yes
"$HUDDLE_PYTHON" -I -B -m agent_huddle hosts uninstall --yes
```

`plan` writes nothing. It prints one row per host: whether the host is present, the skill file that would
serve it, the action, which hosts read that location (`location_serves`) and the host's MCP registration
command as text (`mcp_registration`, never run). `install` and `uninstall` without `--yes` print the plan
and exit 2. `--host NAME`, repeated, limits the run to `claude-code`, `codex`, `gemini-cli`, `cursor`,
`copilot-cli` or `antigravity`.

| Skill file | Read by | A host counts as present when this exists |
| --- | --- | --- |
| `~/.claude/skills/agent-huddle/SKILL.md` | Claude Code; Cursor reads it too | `~/.claude` |
| `~/.agents/skills/agent-huddle/SKILL.md` | Codex, Gemini CLI, Cursor, Copilot CLI | `~/.codex`, `~/.gemini/tmp` (Gemini CLI), `~/.cursor`, `~/.copilot` |
| `~/.gemini/config/skills/agent-huddle/SKILL.md` | Antigravity | `~/.gemini/antigravity`, `~/.gemini/antigravity-ide` or `~/.gemini/antigravity-cli` |

`~/.gemini` is shared by Gemini CLI and Antigravity, so on its own it proves neither. With `~/.gemini` but
none of a host's own directories, that host's row says `"present": "unknown"`, the default install skips
it, and `--host gemini-cli` or `--host antigravity` installs it.

Where those directories come from: Gemini CLI says "Sessions are stored in
`~/.gemini/tmp/<project_hash>/chats/`" ([session
management](https://geminicli.com/docs/cli/session-management/)), so a Gemini CLI that has run one session has
`~/.gemini/tmp`. Antigravity's documentation names `~/.gemini/antigravity` for the App and IDE
([MCP](https://antigravity.google/docs/mcp)), and `~/.gemini/antigravity-cli` and `~/.gemini/antigravity-ide`
for the CLI and the IDE ([settings](https://antigravity.google/docs/settings)); it does not say when they are
created. No official Antigravity page read on 2026-11-30 names `~/.gemini/tmp`. Two third-party READMEs say
Antigravity writes session files there too; that was not checked on a real install. If it holds, a home with
only Antigravity counts Gemini CLI as present once Antigravity has run, so `install` writes `~/.agents/skills`
for it and removing that copy takes `uninstall --host gemini-cli` as well.

Other limits:

- Claude Code prefers a personal skill over a project skill of the same name, so with both installed it
  uses the user-level text, which also covers the bound-project case. Codex lists both. Gemini CLI prefers
  the workspace one.
- With Claude Code, Codex and Cursor all present, both `~/.claude/skills` and `~/.agents/skills` get a copy,
  and Cursor reads both; how Cursor treats two skills of one name is not documented.
- `uninstall --host cursor` looks only at `~/.agents/skills`, the first folder Cursor reads.
- The keep rule counts only hosts whose presence is `true`: a host installed by name while it was
  `"unknown"` does not keep a shared copy.
- The skill's second step needs `agent-huddle` on PATH, which a bootstrap install does not do; INSTALL.md has
  the optional `uv tool install` of the verified wheel.

What the command promises, each pinned by a test:

- A host's own directory is never created. `~/.agents`, which belongs to no single host, is created when a
  host it serves is present.
- Only `SKILL.md` and a receipt, `.agent-huddle-receipt.json`, are written: files 0600, new directories 0700.
  A copy you made that `install` adopts keeps its existing mode. No settings file and no MCP file is created
  or changed.
- A symlink anywhere on the way is refused. An unrelated skill of the same name is refused and
  left byte for byte. Its own copy that you edited is refused as "changed since it was installed".
- `install` is idempotent and replaces only a file whose bytes still match its receipt, which is how a later
  release replaces this one's text. `uninstall` removes a file only while it still matches its receipt, or holds
  this release's text beside a receipt, which an update killed before replacing the receipt leaves. Without a
  receipt, this release's exact text may be a copy you made by hand, so `uninstall` keeps it: `keep: SKILL.md
  holds this release's exact text, but no receipt records that agent-huddle placed it (a copy made by hand, or
  an install interrupted before its receipt); run install to adopt it, or delete it yourself`. `install` adopts
  it by writing only the receipt, and `uninstall` then removes it. On every platform, `install` checks that the
  file is regular, its bytes match this release's skill, and the name `SKILL.md` still refers to the opened
  file. On POSIX, including macOS, the owner UID must match the user's UID, and the group and other write bits
  must both be clear. The hard-link count must be one after excluding recognized staging or recovery names
  beside `SKILL.md` that identify the same file (a `.agent-huddle-staging-` name with its eight-character
  suffix, or the recovery name described below). Windows checks only the file kind, bytes and name identity.
  Adoption does not examine access control lists (ACLs) on any platform. `install --yes` removes the staging
  name when it adopts the copy or finds it unchanged. For an unchanged copy, the installer preserves a separate
  staged file that may belong to another run. A refused copy keeps its staging name. Its row reads `refuse: PATH
  holds this release's skill but others may write it (mode 0666); run chmod 600 PATH, then install again`, `...
  but it has another name; replace it with a plain copy, then install again` (or `N other names`, counting only
  the names that are not ours), or `... but another user owns it (uid N); replace it with a copy of your own,
  then install again`. `refuse: changed while it was checked: PATH` can mean that `SKILL.md` was replaced or
  gained another name during the check. `install` and `uninstall` both check the copy they have just taken aside
  with one rename, so an edit saved after the plan was made goes back in place and its row says "changed since
  it was installed"; a file saved there meanwhile is never overwritten. If a new `SKILL.md` was saved before an
  edited copy could go back, the edited copy stays beside it as `.agent-huddle-kept-...-SKILL.md`, and the row
  names it.
- The new copy is placed with a hard link (on Windows, a rename), which never replaces a file, and the old copy
  is deleted only after that: a write that fails puts the old copy back, and if that fails too, its `fail:` row
  names where the old copy is kept. A skills folder on a file system without hard links (FAT, exFAT, some
  network drives) is refused before `SKILL.md` is touched, since a rename that replaces could discard a file
  saved at that moment: `fail: FOLDER is on a file system that makes no hard links (...), so the skill cannot be
  placed without risking an overwrite; nothing was changed: copy
  plugins/agent-huddle/skills/agent-huddle/SKILL.md from the release there yourself`. After copying the skill,
  run `install --yes` again. A `SKILL.md` that holds this release's exact text, with no receipt or an earlier
  recognized one, needs only the receipt. The adoption checks above apply. On success the row says `install` and
  the next run says `unchanged`. If the POSIX mode has a group or other write bit set, `chmod 600` clears those
  bits.
- A run killed after taking `SKILL.md` aside, or a copy that could not go back, leaves it as
  `.agent-huddle-kept-` + 16 lowercase hex digits + `-SKILL.md`. Only that exact name counts: a backup you named
  yourself, even with that prefix, is never put back, deleted or listed. When `SKILL.md` is gone and such a copy
  is the only one, a plain file of yours, unedited (it matches the receipt, or this release's text), `install
  --yes` and `uninstall --yes` first put it back, never over a file, and then decide as usual; `plan` says
  `restore: a copy of SKILL.md kept aside is at PATH; it goes back as SKILL.md first, ...` and writes nothing.
  Putting it back takes a hard link, and `plan` cannot tell whether the file system makes them, so its row adds
  `putting it back needs hard links: on a file system without them, move it back as SKILL.md yourself, or delete
  it`; there the applied run fails the location with `fail: a copy of SKILL.md kept aside is at PATH; putting it
  back needs hard links, which this file system does not make (...): move it back as SKILL.md yourself, or
  delete it`. Beside a `SKILL.md`, a second name for it or an unedited copy of ours is deleted. Every other copy
  is left alone, and every row for its location names it, in `plan` and when applied: with `SKILL.md` gone,
  `refuse: a copy of SKILL.md kept aside is at PATH; inspect it, then move it back as SKILL.md or delete it`
  (`keep: ...` for uninstall); beside one, `; a copy of SKILL.md kept aside is at PATH` after the row's action.
  Once a run has acted, its rows name the copies still there. If they cannot be listed, the row keeps what it
  did and adds `; copies of SKILL.md kept aside could not be listed: ERROR`.
- An entry starting with `.agent-huddle-staging-` may belong to you or another run. Each host row lists the
  possible staged files it leaves in place. If these are the only entries, uninstall reports `absent`. Inspect
  them once no `hosts` command is running and remove only confirmed leftovers. An install can clean up an exact
  staging name that is another hard link to the `SKILL.md` it adopts or finds unchanged.
- A location that is refused, cannot be read or cannot be written gets a `fail:` or `refuse:` row; every
  other location is still handled, and the command exits 2. A presence check that cannot read a host's
  directory gives that host `"present": "unknown"` and a `fail:` row. A receipt that cannot be read fails
  its location too.
- Install recognizes a JSON receipt of at most 4096 bytes with exactly three fields. The `package` must be
  `agent-huddle`, the `schema` must be the integer `1`, and `sha256` must contain 64 lowercase hexadecimal
  characters. Unrecognized contents stay in place and the row names the receipt. If a kept skill can be
  restored, the plan names it and the applied row reports the restoration. If this run wrote `SKILL.md`
  before the receipt was refused, the row reports that too, and `written` includes the skill path.
- At the final check, an absent receipt is published only if its name is still free. On a file system without
  hard links, install creates the new receipt exclusively, writes it in place, and syncs it. An interrupted
  write can leave a partial receipt. Inspect it before retrying. If the final check found a recognized receipt,
  install replaces it by rename. A file saved at that name between the check and the rename can be overwritten.
- `uninstall --host NAME` keeps a copy that another present host, not named, reads now, and its row names
  that host. When that cannot be checked, the copy is kept, the row says `fail: kept, ...` and the command
  exits 2. Each `agent-huddle` skill directory goes once it is empty; the directories above it stay.

A host sees a new user-level skill when its next session starts. A user-level skill is advice to a model:
whether the host uses it is the model's choice.

**Plugins instead.** `plugins/agent-huddle` holds the same skill in each host's plugin format, with the
marketplace files `.claude-plugin/marketplace.json` and `.cursor-plugin/marketplace.json` at the top of the
release. A plugin carries only the skill: no code, hooks, settings or MCP server. Use a plugin or
`hosts install` for a host, not both, or the host lists the skill twice. The install commands are in
[INSTALL.md](../INSTALL.md); Claude Code 2.1.252 and Codex CLI 0.167.0 were checked, the other hosts' commands
follow their published formats and were not run.

## The notice hook, for every host

A hook that pasted message bodies into a model's context would let any sender put words in front of the
model. These recipes only say that mail is waiting:

```text
agent-huddle: 1 open message for claude-release (1 queued); read it with the inbox command
```

`notices --text` builds that line from the seat name, counts and state names only: never a body, a sender's
text or a session. It prints nothing when the seat has no open mail. With `--cooldown SECONDS` it prints the
line only when mail arrived since the last line or SECONDS have passed, so a hook that fires on every turn
does not repeat it. The chat still reads with `inbox`, treats each body as data and acknowledges as usual.
Details of the cooldown are in [commands.md](commands.md#agent-huddle-notices).

Rules every recipe follows:

- **One seat, one chat.** The command names one seat (`--agent claude-release`) and that seat's mailbox.
  Keep it in the project's local, uncommitted settings file. Every chat that loads the file runs the hook,
  so remove it when the seat is released or another chat takes it over.
- **It never blocks the chat.** Every command discards stderr and exits 0. Exit 2 blocks or changes the turn
  in Claude Code, Codex and Gemini CLI, so a broken hook stays silent instead (wrong seat, no mailbox, a
  refused cooldown state directory). Hosts that read JSON get `{}` when there is nothing to say.
- **Cooldown.** 900 seconds is suggested for prompt and tool hooks. Antigravity's `PreInvocation` runs before
  every model call and keeps what it injects in the history, so its recipe uses 1800. All hooks for one seat
  on one machine share one cooldown state file, so a line the prompt hook said is not repeated by the tool hook.
  Hooks that fire at once take turns on a lock file beside it; one kept waiting more than about 2 seconds says
  nothing, since the other is saying the line.
- **Timeout.** Each recipe gives the hook 10 seconds, so a busy mailbox cannot stall a turn.
- **POSIX sh.** The commands use `sh` syntax. On Windows, adapt them or run them under Git Bash.

**Fill in two paths.** `/absolute/path/to/agent-huddle` is the `agent-huddle` program next to the `python`
of your installation: the first item of `command_prefix` in your join receipt is
`INSTALL_DIR/envs/VERSION-HASH/bin/python`, and the program is `agent-huddle` in that same `bin` folder.
That path changes at every upgrade. `/absolute/path/to/mailbox` is the `root` of the join receipt. Then run
the command once by hand while a message is waiting, and once with none, before you put it in a hook.

### Claude Code

Sources: [hooks](https://code.claude.com/docs/en/hooks), [skills](https://code.claude.com/docs/en/skills),
[memory](https://code.claude.com/docs/en/memory), [MCP](https://code.claude.com/docs/en/mcp).

- **Skill.** Claude Code reads personal skills in `~/.claude/skills` and project skills in `.claude/skills`;
  `.agents/skills` is not on its list. A bound project therefore gets a second copy of the project skill at
  `.claude/skills/agent-huddle/SKILL.md`. With a personal and a project skill of the same name, the personal
  one wins.
- **Instructions.** Claude Code reads `CLAUDE.md`. With both `CLAUDE.md` and `AGENTS.md` present it reads
  only `CLAUDE.md`, so a `CLAUDE.md` should import the other with the line `@AGENTS.md`. Binding with
  `--add-agent-guidance` creates a missing `CLAUDE.md` as exactly that line.
- **MCP.** `agent-huddle setup` registers the adapter for every chat ([claude-code.md](hosts/claude-code.md)).
  For an operator's fixed identity instead ([PROVIDERS.md](../PROVIDERS.md)), not beside it:
  `claude mcp add agent-huddle --scope local --transport stdio -e
  "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" -e "HUDDLE_AGENT=$ROLE" -e "HUDDLE_SESSION=$CHAT_ID" --
  "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server`. The server name must come before `-e`: `-e` takes several
  values and would swallow it (checked with Claude Code 2.1.252). Check with `/mcp`.
- **Hook.** Put it in `.claude/settings.local.json`, the file Claude Code keeps out of git, not in the shared
  `.claude/settings.json`. `UserPromptSubmit` runs when a prompt is submitted; Claude Code adds its plain
  stdout to the context, and it takes no matcher. Plain stdout of `PostToolUse` does not reach the model,
  so that command wraps the line in `hookSpecificOutput.additionalContext`. A single JSON object on stdout is
  read as hook control output, which is why the prompt hook uses `--text`. Without `args`, the command runs
  through `sh -c`, which the redirections need. A hook that reaches its `timeout` is cancelled and its output
  discarded.
- **Subagents.** A subagent's tool calls fire the same `PostToolUse` hooks, and their input carries
  `agent_id`. The recipe stays silent for such a call, so the notice is not put beside a subagent's tool
  result and the main chat's cooldown is not used up. The check is a plain text match on `"agent_id"`: a
  main-chat call whose tool input or result has a key or string that is exactly `agent_id` is skipped too.
  Only that one call is skipped; the next tool call or prompt still speaks.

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

`tests/test_huddle.py` runs the `PostToolUse` command of this block, read from between the markers, so the
published text and the test cannot drift. Do not use a `Stop` hook that blocks stopping until mail is
handled: it forces the agent to keep working on whatever arrives.

### Codex

Sources: [hooks](https://learn.chatgpt.com/docs/hooks), [skills](https://learn.chatgpt.com/docs/build-skills),
[MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli),
[permissions](https://learn.chatgpt.com/docs/permissions).

- **Skill and instructions.** Codex reads `AGENTS.md`, and skills in `.agents/skills` of the launch
  directory, the folder above it and the repository root, and in `~/.agents/skills`. Two skills of one name
  are both listed, not merged.
- **MCP.** `agent-huddle setup` registers the adapter for every chat ([codex.md](hosts/codex.md)). For an
  operator's fixed identity instead ([PROVIDERS.md](../PROVIDERS.md)), not beside it:
  `codex mcp add agent-huddle --env "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" --env
  "HUDDLE_AGENT=$ROLE" --env "HUDDLE_SESSION=$CHAT_ID" -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server`
  (checked with Codex CLI 0.167.0). It answers "Added global MCP server": the entry goes into
  `~/.codex/config.toml` and every Codex chat of your account then acts as that one seat. Check with `codex mcp
  list`. A sandboxed Codex shell that cannot write the mailbox is covered in
  [troubleshooting.md](troubleshooting.md#codex-can-read-the-mailbox-but-cannot-join-or-send).
- **Hook.** Use the project file `.codex/hooks.json`; Codex loads hooks only from trusted project layers.
  Codex skips a new or changed hook until you review and trust it with `/hooks`. Plain stdout of
  `UserPromptSubmit` is added as developer context; plain stdout of `PostToolUse` is ignored, so that command
  wraps the line in `hookSpecificOutput.additionalContext`. "Exit 0 with no output is treated as success."
- **Not settled.** The hooks page does not say whether `PostToolUse` fires for a subagent's tool call, so
  this recipe has no subagent check. Whether hooks run inside the command sandbox was not checked: if they
  do and the sandbox cannot write `~/.local/state`, the cooldown state is not saved and the line repeats on
  every call, as it would without `--cooldown`.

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

### Gemini CLI

Sources: [hooks](https://geminicli.com/docs/hooks/) and its
[reference](https://geminicli.com/docs/hooks/reference/), [skills](https://geminicli.com/docs/cli/skills/),
[imports](https://geminicli.com/docs/reference/memport/), [MCP](https://geminicli.com/docs/tools/mcp-server/).

- **Who uses it.** The hooks reference says Gemini CLI was replaced by Antigravity CLI on June 18th, 2026 for
  unpaid-tier and Google One users. They follow the Antigravity section.
- **Skill and instructions.** Gemini CLI reads `GEMINI.md`, which can import another file with an `@path`
  line. Workspace skills are in `.gemini/skills` or the `.agents/skills` alias, user skills in
  `~/.gemini/skills` or `~/.agents/skills`; a workspace skill wins over a user skill of the same name.
- **Plugin.** `gemini extensions install "$BUNDLE/plugins/agent-huddle"` (not run here).
- **MCP.** `agent-huddle setup` registers the adapter for every chat ([gemini-cli.md](hosts/gemini-cli.md)).
  For an operator's fixed identity instead ([PROVIDERS.md](../PROVIDERS.md)), not beside it:
  `gemini mcp add -s user -e "AGENT_HUDDLE_MCP_WORKSPACE=$PROJECT_PATH" -e "HUDDLE_AGENT=$ROLE" -e
  "HUDDLE_SESSION=$CHAT_ID" agent-huddle "$ADAPTER_PYTHON" -- -I -B -m agent_huddle.mcp_server`, written from
  the documented syntax and not run here. `-s user` writes `~/.gemini/settings.json`, so every Gemini CLI chat
  of your account acts as that seat.
- **Hook.** Use the project's `.gemini/settings.json` and keep it uncommitted. Gemini CLI fingerprints project
  hooks and warns before a new or changed one runs. A hook must print only one JSON object on stdout;
  `additionalContext` is added to the prompt for that turn (`BeforeAgent`) or to the tool result
  (`AfterTool`). The recipe prints `{}` when there is nothing to say. The timeout is in milliseconds.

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

### Antigravity (App, IDE and CLI)

Sources: [hooks](https://antigravity.google/docs/hooks), [skills](https://antigravity.google/docs/skills),
[rules](https://antigravity.google/docs/rules), [MCP](https://antigravity.google/docs/mcp),
[plugins](https://antigravity.google/docs/plugins),
[build plugins](https://antigravity.google/docs/build-plugins#lifecycle-hooks),
[CLI reference](https://antigravity.google/docs/cli/reference).

- **Skill.** Antigravity reads workspace skills in `.agents/skills`, and in each parent folder up to the
  repository root, and global skills in `~/.gemini/config/skills`. A bound project's `.agents/skills` copy
  therefore serves it; `hosts install` writes the global copy.
- **Instructions.** Antigravity loads both `AGENTS.md` and `GEMINI.md` cumulatively
  ([rules](https://antigravity.google/docs/rules)), so a workspace bound with `--add-agent-guidance` gives it
  the guidance block twice, which is harmless. Unlike Claude Code and Gemini CLI, `@file` does not inline a
  file's contents in Antigravity: it only resolves the path.
- **Plugin.** `agy plugin install "$BUNDLE/plugins/agent-huddle"` (not run here).
- **MCP.** `agent-huddle setup` registers the adapter for every chat ([antigravity.md](hosts/antigravity.md)).
  For an operator's fixed identity instead ([PROVIDERS.md](../PROVIDERS.md)), not beside it: the
  [CLI reference](https://antigravity.google/docs/cli/reference) lists `agy mcp add`, but documents no flags
  for a local server's command and environment, so add the `agent-huddle` entry of
  `examples/provider-mcp.json` to `~/.gemini/config/mcp_config.json` yourself, or use Antigravity CLI's
  interactive MCP manager. Remote servers use `serverUrl`.
- **Hook.** Use the workspace file `.agents/hooks.json` (not the skill folder `.agents/skills`) and keep it
  uncommitted; the global file is `~/.gemini/config/hooks.json`. Hooks answer on stdout as JSON.
  `PreInvocation` runs before every model call, and its `injectSteps` are added to the conversation and stay
  in the history, hence the longer cooldown. Hooks must exit 0 with JSON on stdout, and any non-zero exit
  code is logged and ignored, failing open
  ([build plugins](https://antigravity.google/docs/build-plugins#lifecycle-hooks)), so the recipe always exits
  0 and prints `{}` when quiet.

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

### Cursor

Sources: [skills](https://cursor.com/docs/context/skills), [plugins](https://cursor.com/docs/reference/plugins),
[MCP](https://cursor.com/docs/context/mcp).

- **Skill.** Cursor reads project skills in `.agents/skills` and `.cursor/skills`, user skills in
  `~/.agents/skills` and `~/.cursor/skills`, and for compatibility the `.claude/skills` and `.codex/skills`
  folders. With Claude Code and Codex also installed it can see two identical copies; how it treats two
  skills of one name is not documented.
- **Plugin.** Copy `"$BUNDLE/plugins/agent-huddle"` to `~/.cursor/plugins/local/agent-huddle` and reload the
  window (not run here).
- **MCP.** `agent-huddle setup` registers the adapter for the IDE ([cursor.md](hosts/cursor.md)). If you
  choose a fixed operator identity instead, add the `agent-huddle` entry from `examples/provider-mcp.json`
  to `~/.cursor/mcp.json`. The documented `grok mcp add` command configures the Grok Build Terminal UI.
  [Fixed-identity setup](../PROVIDERS.md)
- **Hook.** No recipe yet: Cursor's hooks page has not been checked.

### Copilot CLI

Copilot CLI reads personal skills in `~/.copilot/skills` and `~/.agents/skills`
([skills](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-skills)), so `hosts
install` serves it from `~/.agents/skills`. Plugin: `copilot plugin install "$BUNDLE/plugins/agent-huddle"`.
MCP: `copilot mcp add agent-huddle --env ... -- "$ADAPTER_PYTHON" -I -B -m agent_huddle.mcp_server`
([MCP](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers)). Neither was
run here, and no hook recipe has been checked.

## Staying active in a joined chat

When you ask a chat to stay active, it checks its joined seat's `huddle_inbox` for unfinished mail.
With a request listener running, the chat can wait for a host notice without setting a timer. On
arrival, it checks `huddle_inbox`, reads the body with `huddle_read` and uses `huddle_ack` to record
`received` after reading and `running` when authorized work begins. To complete the request it sends
its answer with `reply_to` set to the request ID and `complete=true`.

For an explicit foreground check, `huddle_wait` waits up to 45 seconds and returns immediately for queued
mail. With the local CLI, use the joined seat's `watch --once --seconds 45`, then `inbox` and `show`.
An empty CLI wait exits with code 3. End foreground waiting when the task is complete or you ask it to stop.

## Waking an idle chat

For a Codex or Claude Code chat, preview the registration with `agent-huddle setup --host HOST --wake-on-request`
using `codex` or `claude-code` for `HOST`. Repeat with `--yes` to apply. After the host loads the new
registration, open the intended project chat and call `huddle_join`. Check the `request_wake` status in
the receipt or in `huddle_info`, and keep that session open. To turn automatic calls off, preview and
apply the same setup command with `--no-wake-on-request`.

Send a **top-level request** to the joined seat with `kind=request` and no `reply_to`. The adapter
waits for a mailbox change, selects eligible requests for that seat and delivers a fixed notice through
the host. On a paired machine this requires a hub with request-wait support. The chat can idle between
requests without spending model turns checking for mail. Message bodies stay in the mailbox. The
host controls when to run a queued notice and which actions the chat may take. Replies, notes and
handoffs remain available in the inbox without triggering another turn.

To verify delivery in your own host, let the recipient go idle, then send a request asking it to return
a unique word. Have it reply with `reply_to` and check for the fresh answer and absence of a return wake.
A send receipt records the mailbox write. [Claude Code prerequisites](hosts/claude-code.md#wake-on-request)
and [Codex prerequisites](hosts/codex.md#wake-on-request).

### Waiting for a background command to finish

A host can also route a background command's completion back to the chat that started it. In such a
host, a chat that joined through the trusted local CLI can run the exact `watch_request_command`
argument array from its team-join receipt. A bootstrap channel context supplies the same command as
`commands.watch_request` for use after joining. The arguments have this form:

```sh
agent-huddle --root ROOT watch --project PROJECT --agent FULL-SEAT --session OWN_JOIN_LABEL --requests-only --once --stop-with-parent
```

Claude Code Desktop can run this as a native background Bash task. In a real idle trial it woke,
read the request and returned a linked completion reply. Antigravity passed the same exchange.
Use one listener in the receiving chat and re-arm it after handling the request. The host's ordinary
tool approvals apply to the background command.

Use the CLI and mailbox from the project's installation and the full seat name from the join receipt.
Leave out `--seconds` to wait indefinitely. The command sleeps on mailbox changes, prints one body-free
notice and exits when a new request is ready. The host must route that completion to the right chat to
start a turn. Read the inbox, answer, then arm another wait while the task is active. Stop the command
when finished. An MCP adapter holds its own private seat key. Use this shell route with a CLI-held local
seat and use the adapter's tools for an MCP-held seat.

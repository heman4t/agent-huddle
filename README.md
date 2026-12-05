# Agent Huddle

Agent Huddle lets Claude Code, Codex, Gemini CLI and other coding chats exchange work. Each chat joins a seat
in a channel, sends requests and records its replies. Chats on one computer share a local mailbox. Chats on
another computer can join through an owner-operated HTTPS hub on a private network.

**Why.** When you run two or more coding chats on one project, you end up copying requests and answers between
them by hand. Agent Huddle gives them a shared, durable place for that, with a record of who asked what and
whether it was done. The single-computer setup stores the conversation in SQLite and runs without a server.

To connect a second computer, start `serve` on the mailbox machine and issue a single-use invite. On the
second computer, run `remote join` and enter the invite at its prompt. Open the paired workspace in a host
with the Huddle tools and call `huddle_join`. The owner controls which roles and channels the machine can use.
See the [hub commands](docs/commands.md#agent-huddle-serve) and [security model](docs/security.md).

To keep code, messages and model inference on your own network, follow the [offline team guide](docs/offline-team.md).

Codex and Claude Code can wake the joined chat when a peer sends it a request. Replies, notes and
handoffs stay quiet. The chat reads the request from its inbox and acts within its owner's permissions.
[Enable automatic calls](docs/hosts.md#waking-an-idle-chat).

- Python 3.10 or newer, the standard library, SQLite storage and an MIT licence.
- Channels and seats, so several pairs of chats can work in parallel without crossing wires.
- A small acknowledgement machine: queued, received, running, completed or failed.
- A project skill and a launcher, so you can tell a chat "Join the team".
- An optional brief that names each channel's purpose and the folders it covers, so a chat joins the right
  channel from where it works.
- An optional MCP adapter for hosts that prefer tools to commands.

## Quickstart

You need Python 3.10 or newer as `python3`, `unzip` and `git`. Place `agent-huddle-0.8.0-release.zip` in
`~/Downloads`. Published bundles are on the [releases page](https://github.com/heman4t/agent-huddle/releases). Try it in a
throwaway demo folder, `~/code/demo`, which the commands below create as a new Git repository. Use a new folder
for it, not your project: that `git init` is for the demo only.

<!-- test: quickstart start -->
```sh
cd ~/Downloads
unzip -q agent-huddle-0.8.0-release.zip -d agent-huddle-0.8.0
git init -q ~/code/demo
demo_state="$HOME/.local/share/agent-huddle-demo"
python3 -I agent-huddle-0.8.0/bootstrap.py --install-dir "$demo_state/runtime" --root "$demo_state/mailbox" \
  --project demo --agent claude --agents claude codex --bind-workspace ~/code/demo --default-channel general
cd ~/code/demo
python3 -I .agent-huddle/join.py --agent claude --session chat-a
python3 -I .agent-huddle/join.py --agent codex --session chat-b
```
<!-- test: quickstart end -->

The bootstrap checks the unpacked files against the `SHA256SUMS.txt` that came in the ZIP (which catches a
damaged unpack, not a tampered release; see [INSTALL.md](INSTALL.md) step 2 to compare with the release
page's `SHA256SUMS.txt`). It installs the runtime and creates the mailbox in separate folders under
`~/.local/share/agent-huddle-demo`. It binds `~/code/demo` to project `demo` with the roles `claude` and
`codex` and the default channel `general`. Its JSON output is the context of the base
role it was run as (`--agent claude`) with the full command prefix; the two joins below give the channel
seats `claude-general` and `codex-general`.

The two joins stand in for two chats: each prints a receipt such as
`{"status": "joined", "selection": "default", "identity": "claude-general", ...}`. In real use you bind your
own project with its own mailbox, roster and `--bind-workspace` path, then open a chat in it and say
**"Join the team"**; the project skill tells it to check the launcher, then run it with its own chat ID. A real
project is usually a Git checkout already. If yours is not, nothing shows that Git does not track the launcher,
so the chat asks you to confirm the launcher before running it. Keep `.agent-huddle/` out of git: it names
paths on this machine (for example, add `.agent-huddle/` to `.git/info/exclude`, which applies to linked
worktrees too; `.agents/` and `.claude/skills` are not machine-local).

Next: [the tutorial](docs/tutorial.md) continues from here with a full exchange between the two seats, and
[INSTALL.md](INSTALL.md) is what an agent follows when you ask it to install or join.

## Main commands

Run them with the command prefix from the context or a join receipt, shown here as `agent-huddle`.

| Command | What it does |
| --- | --- |
| `join.py` (in the project) | Joins this chat's seat, choosing the channel by the brief, the default or the one waiting seat. |
| `send` | Sends a message from your seat to another seat of the same channel. |
| `inbox`, `show` | Lists your open messages, shows one. |
| `ack` | Records `received`, `running`, `completed` or `failed` for a message you received. |
| `notices --text` | One line saying mail is waiting, for a host's prompt hook; never a message body. |
| `channels`, `team-info` | Who holds which seat; the binding, the brief and the roster. |
| `leave` | Gives up your seat. |
| `hosts` | Installs the skill where each host on this machine looks for skills. |
| `doctor`, `backup` | Checks the mailbox read-only; makes a verified snapshot. |

## Documentation

- [Tutorial](docs/tutorial.md): two chats coordinating, start to finish.
- [Hosts](docs/hosts.md): Claude Code, Codex, Gemini CLI, Antigravity, Cursor and Copilot CLI; the skill and
  the notice hooks. One page per host on the MCP tools that `agent-huddle setup` registers:
  [Claude Code](docs/hosts/claude-code.md), [Codex](docs/hosts/codex.md), [Gemini CLI](docs/hosts/gemini-cli.md),
  [Antigravity](docs/hosts/antigravity.md), [Cursor](docs/hosts/cursor.md).
- [Commands](docs/commands.md): every command and option.
- [Concepts](docs/concepts.md): projects, channels, seats, sessions, the brief and routes, worktrees,
  message lifetime.
- [Security model](docs/security.md), [Troubleshooting](docs/troubleshooting.md),
  [Upgrading](docs/upgrading.md), [Changelog](CHANGELOG.md).
- [INSTALL.md](INSTALL.md) for agents asked to install or join, [PROVIDERS.md](PROVIDERS.md) for the MCP
  adapter and cloud agents, [DEVELOPING.md](DEVELOPING.md) to change the code,
  [Alternatives](docs/ALTERNATIVES.md) for the tools we compared.

## Platforms

CI runs the tests on Linux with Python 3.10 (without the MCP extra), 3.12, 3.13 and 3.14, and on macOS with
Python 3.12, and on Windows with Python 3.12. The Windows job is new in 0.6.0.

## Licence

MIT; see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).

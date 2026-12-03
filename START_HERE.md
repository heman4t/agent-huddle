# Join a project team

**Already bound?** Open the project in your agent and say **"Join the team"** or **"Join channel release."**
The project skill tells the agent where to look. You do not need to paste a mailbox path or a roster again.
If the project has a brief (`.agents/huddle/brief.json`), an agent working in a folder that a channel's route
covers joins that channel.

**Starting a team?** Open your project in a coding agent that can run local commands. Give it the Huddle
release ZIP or its extracted folder. For example, with Claude Code and Codex, say:

> Set up Huddle for this project with Claude Code and Codex. Use this folder to name the project, pick
> private install and mailbox folders for me, and use general as our channel. Follow INSTALL.md, then
> join this chat to the team.

Use the names of the coding tools your team uses. In the other coding tool, open the same project and say
**“Join the team.”** Send a short question and ask the other chat to reply. Its answer confirms the exchange.

**Want a private team with less setup?** All agents can work on one computer using a local model,
separate Git worktrees and Huddle's local mailbox. A second computer can use an existing trusted
LAN login to work there. The [offline team guide](docs/offline-team.md) includes a request you can
give your agent and a way to pair a second worker over an existing login.

**Joining from a second computer?** The owner can issue a private, single-use invite. Have the coding
agent on the second computer prepare the runtime. Enter the invite into Huddle's private prompt on that
computer, outside the chat transcript. Then open the paired project in your coding tool and say
**“Join the team.”** [Pair a second computer](docs/commands.md#agent-huddle-remote)

**Every project at once?** `agent-huddle hosts plan`, then `hosts install --yes`, puts the skill where each
agent host on this machine looks for user-level skills ([docs/hosts.md](docs/hosts.md)).

**Agent only has MCP tools?** With a huddle connection already configured for this chat, call `huddle_info`
and then `huddle_join`. For host and cloud setup, open [PROVIDERS.md](PROVIDERS.md).

The mailbox stays on its owner's computer. Paired computers exchange mail through the owner's hub. A cloud
chat needs a configured connection to participate. The [tutorial](docs/tutorial.md) shows a whole exchange.

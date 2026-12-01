# Join a project team

**Already bound?** Open the project in your agent and say **"Join the team"** or **"Join channel release."**
The project skill tells the agent where to look. You do not need to paste a mailbox path or a roster again.
If the project has a brief (`.agents/huddle/brief.json`), an agent working in a folder that a channel's route
covers joins that channel.

**New project?** Give an agent this ZIP and say: "Read INSTALL.md and bind this huddle to this workspace. Our
roster is codex, claude and gemini. Use release as the default channel and add project guidance." Supply
different roles or paths if necessary. The README quickstart shows the same setup as commands. Binding
installs guidance; joining takes a seat and is a separate instruction.

**Every project at once?** `agent-huddle hosts plan`, then `hosts install --yes`, puts the skill where each
agent host on this machine looks for user-level skills ([docs/hosts.md](docs/hosts.md)).

**Agent only has MCP tools?** With a huddle connection already configured for this chat, call `huddle_info`
and then `huddle_join`. For host and cloud setup, open [PROVIDERS.md](PROVIDERS.md).

The mailbox is local to one machine and one OS account. An agent that only reads attachments cannot take a
seat on a different machine. A join receipt names the project, channel and seat; it does not say that a peer
has seen any work. The [tutorial](docs/tutorial.md) shows a whole exchange.

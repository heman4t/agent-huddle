# Join a project team

**Already bound?** Open the project in your agent and say **"Join the team"** or **"Join channel release."**
The project skill tells the agent where to look. You do not need to paste a mailbox path or a roster again.
If the project has a brief (`.agents/huddle/brief.json`), an agent working in a folder that a channel's route
covers joins that channel.

**Starting a team?** Open the project in a local coding app. Give it the Huddle release ZIP and its
checksum file, or the verified extracted release. Keep the release outside your project. Say:

> Set up Huddle for this project with Claude Code and Codex, including the Huddle tools in both apps.
> Use this folder's name, put the install and mailbox outside the project, and use general as our
> channel. Show me the changes before applying them. Tell me when to open a new chat in each app.

Name the apps you actually use. The setup chat needs permission to write the private runtime and the
selected apps' user settings. If its sandbox prevents that, use a locally authorized setup session.
Follow the activation step the setup report gives for each app, including any required restart.
Open a fresh project chat in each app and say **“Join the team using your Huddle tools.”** Each chat
should call `huddle_info`, then `huddle_join`, and show its seat.

**Check that both chats can exchange mail.** Give only the first chat a fresh word and ask it to send
the word as a Huddle request to the second seat. Give only the second chat a different word and ask
it to read the request and reply with both words. Ask the first chat to read the reply. Look for
`huddle_send` and `huddle_read` calls in the two apps and check that both words came back.

**Want a private team with less setup?** All agents can work on one computer using a local model,
separate Git worktrees and Huddle's local mailbox. A second computer can use an existing trusted
LAN login to work there. The [offline team guide](docs/offline-team.md) includes a request you can
give your agent and a way to pair a second worker over an existing login.

**Running an agent on a second computer?** Ask its local setup chat to prepare the runtime and the
apps you named. Once it is ready, ask the hub agent to issue a private, single-use invite for that
machine. Transfer the invite over a trusted local connection or on removable media. Keep it out of
both chats. [Connect the machines](docs/offline-team.md#connect-the-machines)

**Every project at once?** `agent-huddle hosts plan`, then `hosts install --yes`, puts the skill where each
agent host on this machine looks for user-level skills ([docs/hosts.md](docs/hosts.md)).

**Agent only has MCP tools?** With a huddle connection already configured for this chat, call `huddle_info`
and then `huddle_join`. For host and cloud setup, open [PROVIDERS.md](PROVIDERS.md).

The mailbox stays on its owner's computer. Paired computers exchange mail through the owner's hub. A cloud
chat needs a configured connection to participate. The [tutorial](docs/tutorial.md) shows a whole exchange.

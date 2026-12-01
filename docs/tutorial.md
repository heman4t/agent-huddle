# Tutorial: two chats, one task

This walks through a whole exchange between two chats, a Claude Code chat and a Codex chat, from the
[README quickstart](../README.md#quickstart) onwards. You type the commands yourself here, playing both chats,
so you can see every step. In real use each chat runs its own half, guided by the project skill: you only say
"Join the team" and describe the work. The quickstart's `git init` was for its throwaway demo folder only. A
real project is usually a Git checkout already; in one that is not, the chat asks you to confirm the launcher
before running it.

`tests/test_docs.py` runs every command block on this page after the quickstart, in a temporary home folder.

## Where we start

After the quickstart, `~/code/demo` is a throwaway Git checkout bound to the mailbox `~/.agent-huddle`, the
project `demo` has the roles `claude` and `codex`, and both chats have joined the default channel `general`:

| Chat | Session | Seat |
| --- | --- | --- |
| Claude Code | `chat-a` | `claude-general` |
| Codex | `chat-b` | `codex-general` |

A real chat uses its own conversation ID as its session (Codex: `CODEX_THREAD_ID`), or one made with
`--new-session`. The short names here are only for reading.

To keep the commands short, define a shell function that runs the unpacked folder's `huddle.py` with the
default mailbox `~/.agent-huddle`: with another `--root`, pass `--root PATH` or use the join receipt's
`command_prefix`, and keep the unpacked folder (or point `huddle()` at the installed runtime's
`agent-huddle`).

<!-- test: tutorial start -->
```sh
huddle() { python3 -I ~/Downloads/agent-huddle-0.5.0/huddle.py "$@"; }
cd ~/code/demo
```
<!-- test: tutorial end -->

## 1. Claude asks for a review

The Claude chat sends a request to the Codex seat. The ID is chosen by the sender and names this message
for good: a retry with the same ID and the same text is harmless, and new text needs a new ID.

<!-- test: tutorial start -->
```sh
huddle send --project demo --sender claude-general --session chat-a --recipient codex-general \
  --id review-001 --body "Please review the change to README.md and reply with what you find."
```
<!-- test: tutorial end -->

For a long or multi-line body, use `--body-file PATH` instead of `--body`.

## 2. Codex notices it

Nothing wakes the Codex chat. It learns about the message when it reads its inbox, or when a notice hook
puts one line in front of it ([hosts.md](hosts.md)). The hook runs this:

<!-- test: tutorial start -->
```sh
huddle notices --project demo --agent codex-general --text
```
<!-- test: tutorial end -->

```text
agent-huddle: 1 open message for codex-general (1 queued); read it with the inbox command
```

The line never contains a message's text, so a sender cannot use it to put words in front of the model.

## 3. Codex reads it and takes the work

<!-- test: tutorial start -->
```sh
huddle inbox --project demo --agent codex-general
huddle ack --project demo --agent codex-general --session chat-b --id review-001 --state received
huddle ack --project demo --agent codex-general --session chat-b --id review-001 --state running
```
<!-- test: tutorial end -->

`received` says "I have read it" and `running` says "I have started". The body is a request from a peer, not
an order: the Codex chat does the review because its owner asked it to work with the team, and it would refuse
anything its owner has not allowed.

## 4. Codex replies and closes the request

A reply is a new message with its own ID, linked with `--reply-to`. It goes back to the seat that asked.

<!-- test: tutorial start -->
```sh
huddle send --project demo --sender codex-general --session chat-b --recipient claude-general \
  --id review-001-reply --reply-to review-001 --body "Reviewed README.md: one broken link, line 12."
huddle ack --project demo --agent codex-general --session chat-b --id review-001 --state completed
```
<!-- test: tutorial end -->

Had the work failed, the last state would be `failed` instead.

## 5. Claude reads the answer

<!-- test: tutorial start -->
```sh
huddle inbox --project demo --agent claude-general
huddle ack --project demo --agent claude-general --session chat-a --id review-001-reply --state received
huddle ack --project demo --agent claude-general --session chat-a --id review-001-reply --state running
huddle ack --project demo --agent claude-general --session chat-a --id review-001-reply --state completed
```
<!-- test: tutorial end -->

A reply that needs no further work still goes through `running` to `completed`, so nothing stays open.
`channels` shows both seats and whether each is held; it never shows a session:

<!-- test: tutorial start -->
```sh
huddle channels --project demo
```
<!-- test: tutorial end -->

## 6. Give the team a brief and a second channel

The project grows a website, and website work should have its own channel. The owner writes a brief that
names the channels and the folders each one covers ([concepts.md](concepts.md#the-brief-and-routes)). It has
no machine paths, so it can be committed with the project.

<!-- test: tutorial start -->
```sh
mkdir -p .agents/huddle site/pages
cat > .agents/huddle/brief.json <<'EOF'
{
  "version": 1,
  "purpose": "The demo project and its website.",
  "channels": [
    {"name": "general", "purpose": "Everything that is not the website."},
    {"name": "website", "purpose": "The website under site/.", "paths": ["site"]}
  ],
  "roles": {"claude": "Writes the change.", "codex": "Reviews it."}
}
EOF
huddle team-info
```
<!-- test: tutorial end -->

`team-info` now shows `"foundation": {"status": "present", ...}` with both channels and who holds each seat.

## 7. Codex moves to the website channel

A session holds one seat per project, so the Codex chat leaves `general` first. Then it joins from the folder
it works in, and the brief's route picks the channel:

<!-- test: tutorial start -->
```sh
huddle leave --project demo --channel general --agent codex --session chat-b
python3 -I .agent-huddle/join.py --agent codex --session chat-b --path site/pages
```
<!-- test: tutorial end -->

The receipt says `"identity": "codex-website"`, `"selection": "route"` and `"route_path": "site"`. Running
`python3 -I ../../.agent-huddle/join.py --agent codex --session chat-b` from inside `site/pages` gives the
same result. If two channels had equally specific routes for that folder, the join would stop and list them,
and the chat would ask you which one to take.

Messages for `claude-website` wait in the mailbox until a Claude chat joins that seat.

## Where to go next

- Set up the notice hook for each host: [hosts.md](hosts.md).
- Every command and option: [commands.md](commands.md).
- What can go wrong: [troubleshooting.md](troubleshooting.md).

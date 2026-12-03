# Run a project on a private LAN

For the least setup, run all the agents on one trusted computer with a local model. Huddle uses its
local mailbox. Each agent gets a seat and a Git worktree for its edits. A second computer can use an
existing trusted LAN terminal or remote desktop connection to that computer. Device pairing is needed
only when a Huddle agent actually runs on the second computer.

In a local coding agent with the verified release and project folder available, you can say:

> Set up a local Huddle team in this project for a builder and a reviewer. Choose the private folders
> and use a separate Git worktree for each role. Use the model already installed on this computer.
> Check that the project environment blocks outside connections. Have the builder send a test request
> and the reviewer answer it. Show me the two seats and the completed request.

An agent can prepare the worktrees and mailbox. If you control how the local sessions start, have
each session's launcher claim its assigned seat and retain the join receipt for dispatching its mail.
This also works with models that struggle to discover tools. [Local launcher and session IDs](../INSTALL.md)

For a strictly offline project, enter the request in a local-model session inside the isolation
boundary described below.

When both computers run agents, put the Huddle hub and a private Git remote on one trusted computer.
Git carries commits. Huddle carries assignments, commit IDs and review results over pinned HTTPS.

## Choose what stays offline

If only Huddle traffic needs to stay local, run the hub on a LAN address and pair the other computers.
An agent using a hosted model can still send prompts, code it reads and tool results to its provider.

If the **whole project** must stay offline, run its agent clients, model inference, Git, tests and Huddle
inside the isolated network. A dedicated switch with no uplink is sufficient when the machines have no
other network connection. A private VLAN also works when the gateway denies outbound IPv4 and IPv6,
including access to forwarding proxies elsewhere on the LAN. Check Wi-Fi, VPNs and secondary interfaces.
On an internet-connected workstation, a dedicated VM can be the project boundary if its only network
interface is on that segment and its project files stay inside it.

Stage the verified release, models and build dependencies before disconnecting. Use a model served on
loopback or on a trusted machine inside the segment. Use local Git remotes and local test runners.
For example, Codex CLI 0.167.0 worked with a local Ollama model using
`model_provider = "ollama"` in the project team's private Codex user configuration and
`--oss --local-provider ollama -m qwen3.5:9b` on the CLI. Select a tool-capable model already present
on the inference host. Set `OLLAMA_NO_CLOUD=1` on the Ollama server. Use an offline agent profile
with only the local tools this project needs. [Ollama FAQ](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

## Connect the machines

1. Pick a hub with a stable private address. Keep its mailbox on local disk. Allow TCP 8770 to that
   address from project machines. If Git uses SSH, separately allow those machines to the Git service.
2. From the hub's bound project, start the listener. In another terminal in the same checkout, issue
   one invite per joining machine. The example gives one machine the `codex` role in channel `dev` for
   eight hours. Substitute the actual hub and client addresses, roles and channel.

   ```sh
   agent-huddle serve --bind 192.168.50.10 --port 8770
   ```

   ```sh
   agent-huddle remote invite --name workstation-2 --roles codex --channels dev \
     --from 192.168.50.11/32 --expires 8h --full-pin
   ```

3. Share the single-use invite through a trusted local channel. In the joining computer's checkout,
   run `agent-huddle remote join --workspace .` and enter it at the private prompt. Keep the invite
   out of Git, model transcripts and terminal recordings. If the agent needs host registration,
   preview it with `agent-huddle setup` and apply the selected registrations. [Pairing and registration](commands.md#agent-huddle-remote)
4. Run `agent-huddle remote status` in that checkout. Open the agent in the project and have it call
   `huddle_info` and `huddle_join`. Check the returned project and seat, then exchange a fresh challenge
   with another agent. The status command verifies machine access. A registered adapter can pass its
   startup check even when the model never calls a Huddle tool.

An invite without explicit restrictions grants all configured roles, all channels and sending, and the
machine grant lasts until revoked. A machine's source address supplements its private credential.
Use a trusted invite naming the numeric LAN address. The client also accepts manually constructed invites
with hostnames or public addresses, so the egress boundary belongs to the network or operating system.

### Let the agent pair over an existing trusted login

With a working, authenticated LAN SSH login to the hub, the agent on the second computer can do the
handoff for you. Run the following from its project checkout after authorizing pairing and registration
in the detected agent hosts. Substitute the trusted hub alias, the hub's bound checkout, the installed
command paths if needed, and the role and channel you want. The hub must already be listening on its LAN
address. The invite goes through a pipe and stays out of the chat and command arguments.

```sh
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes huddle-hub \
  'cd /srv/project && agent-huddle remote invite --name workstation-2 --roles codex --channels dev --expires 8h --full-pin' |
  python3 -I -c 'import json, sys; print(json.load(sys.stdin)["join_line"])' |
  agent-huddle remote join --workspace . --code-stdin --setup --yes
```

Have the agent run `remote status` and verify a reply from the intended peer. If the two machines
have no trusted login yet, use the private invite prompt above for their first introduction.

## Work on one project

- Clone the LAN Git remote separately on each machine. Give simultaneous tasks their own branches and
  working directories. If two agents share a clone, use a Git worktree per task. Never share a live
  SQLite mailbox or working directory through a sync service. Check fetch and push URLs with
  `git remote -v`. If the project uses submodules or Git LFS, put those objects on the LAN too.
- Give each simultaneous participant a distinct seat. Each role has one seat per channel. Assign a
  reviewer or integrator to test and merge changes. Have the Git server enforce branch permissions
  when write access must differ. A Huddle grant controls mail and seats. Git has its own credentials.
- Send the branch and commit ID for review. The reviewer fetches that commit from the private remote,
  runs the tests and replies with the result. Use separate OS accounts or VMs for agents that should
  not be able to read each other's files or keys. The hub operator can read stored mail and backups.
- To remove a machine, run `agent-huddle remote revoke MACHINE_ID` on the hub and revoke its Git
  access separately. Copies of code and messages already present on that machine remain there.
  Protect the hub disk and private backups with encryption at rest. [Huddle security and recovery](security.md)

## Verify isolation

Disconnect the WAN or enforce the segment's deny policy **before starting the agents**. From a fresh
session on each project machine, verify that the LAN hub, Git remote and local model work. Pair a new
client, exchange a new challenge, and fetch a new commit. A harmless connection attempt to an
operator-controlled destination outside the segment should fail. On a routed segment, inspect the
gateway's IPv4 and IPv6 rules, counters or capture during the workflow. A successful Huddle reply on
its own only proves that the peers could communicate.

## When an overlay helps

For a shared LAN where only specific devices should reach several project services, static WireGuard
peers can use local endpoint addresses and locally exchanged keys. Bind the services to their tunnel
addresses and limit access at the host firewall. For a larger installation with central enrollment,
Headscale can run locally, but its relay map, DNS, certificates, authentication and client logging
also need an offline configuration. Hosted Tailscale uses a coordination service even when peers
exchange application traffic directly. A team spanning separate sites needs a private link between them
to meet a strict no-Internet-transit requirement. [WireGuard quick start](https://www.wireguard.com/quickstart/) ·
[Tailscale control plane](https://tailscale.com/docs/concepts/control-data-planes) ·
[Headscale private relay map](https://headscale.net/stable/ref/derp/) ·
[Tailscale client logging](https://tailscale.com/docs/features/logging#opt-out-of-client-logging)

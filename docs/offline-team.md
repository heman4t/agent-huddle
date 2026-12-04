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

Have the setup chat name the selected apps when it previews and applies host registration. In each
new app chat, ask it to call `huddle_info` and `huddle_join`. Give both apps access to the same
project and assign them distinct roles. The [getting started guide](../START_HERE.md) gives an
example for Claude Code and Codex.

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

The setup chat needs local permission to write the runtime, private pairing record and selected
apps' settings. It can run the following steps after you approve their scope. The commands use
`agent-huddle` for the private installation's executable. Substitute your machines' actual
addresses, paths, roles and channel.

1. **Prepare the joining computer first.** Open a checkout of the project that has no local Huddle
   binding. Install the [runtime only](../INSTALL.md#runtime-only-on-a-second-computer). Preview
   `agent-huddle setup --host codex --no-allow` for the example below, apply the same command
   with `--yes` after approval, then run `agent-huddle setup --host codex --check`. Repeat
   `--host NAME` for additional requested apps. A successful adapter check verifies registration.
2. **Start the hub.** Keep its mailbox on local disk. From the bound project on macOS or Linux,
   preview `agent-huddle serve --install --bind 192.168.50.10 --port 8770`, then apply it with
   `--yes` to run the user-level login service. Check that the receipt reports
   `readiness.ready` as `true` before issuing an invite. For a foreground hub, including Windows, run
   `agent-huddle serve --bind 192.168.50.10 --port 8770`. Allow the project devices to reach
   that TCP port on the private interface. Git over SSH needs its own access.
3. **Issue a scoped invite when the joining computer is ready.** In this example the joining
   machine uses the `codex` seat in channel `review`; a hub chat with a different role joins that
   same channel. If the hub already uses `codex` in another channel, it can keep that seat.
   On the hub, choose a new private directory outside checkouts and synced folders. For example
   on macOS or Linux:

   ```sh
   invite_dir=$(cd "$(mktemp -d)" && pwd -P)
   agent-huddle remote invite --name workstation-2 --roles codex --channels review \
     --from 192.168.50.11/32 --expires 8h --line-file "$invite_dir/workstation-2.invite"
   ```

   Before moving the file, check that `addresses` in the receipt lists the hub's LAN address.
   A loopback address works if the joining machine has a tunnel to the hub. The private file
   contains the one-use invite and the full certificate pin. Move it promptly over a trusted
   local connection or removable media. The invite expires within ten minutes. The eight
   hours above apply to the resulting machine grant. Keep the invite out of transcripts and logs.
   On a Windows hub, issue the full-pin invite in your own terminal and enter it at the joining
   computer's private prompt. The trusted-login example below assumes a POSIX shell on the hub.
4. **Pair and check access.** From the joining computer's checkout, run the following with
   `INVITE_FILE` set to the private file's path. Remove the spent invite copies after pairing.

   ```sh
   agent-huddle remote join --workspace . --code-stdin < "$INVITE_FILE"
   agent-huddle remote status
   ```

   Check the project, roles and channels in the authenticated status. If pairing says the **new
   credential was not saved**, the hub has already consumed the invite. Use `remote list` on the
   hub, revoke the new machine ID, correct the reported problem and issue a fresh invite. A receipt
   that says the credential **was saved** gives recovery steps for the remaining workspace binding.
5. **Verify the chats.** Open a new chat in each named app and ask each to call `huddle_info`,
   then `huddle_join` for channel `review`. Give only the hub chat one fresh word and ask it to
   send a request to the other seat. Give only the joining chat a second word and ask it to read
   the request and reply with both. In the hub chat, read back both words. Check for actual
   `huddle_send` and `huddle_read` calls in the two apps. A paired client's remote reads include
   `from_machine`. The hub operator can inspect a **local** adapter seat with the read-only
   `agent-huddle --root MAILBOX seats release --project PROJECT --seat SEAT` preview. Its `host`
   field is the adapter's reported host. Keep the preview's `--yes` switch off.

An invite without explicit restrictions grants all configured roles, all channels and sending, and the
machine grant lasts until revoked. A machine's source address supplements its private credential.
Use a trusted invite naming the numeric LAN address. The client also accepts manually constructed invites
with hostnames or public addresses, so the egress boundary belongs to the network or operating system.

### Let the agent pair over an existing trusted login

If the joining computer already has an authenticated LAN SSH login to the hub, the agent can carry
out steps 3 and 4 through a pipe. Complete the preparation and selected host registration first.
Substitute the trusted hub alias, hub checkout, installed command paths, client address and grant
scope. The example uses Bash on the joining computer and a POSIX shell on the hub.
The hub must already be listening. The full-pin invite stays in the pipe.

```bash
set -o pipefail
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes huddle-hub \
  'cd /srv/project && agent-huddle remote invite --name workstation-2 --roles codex --channels review --from 192.168.50.11/32 --expires 8h --full-pin' |
  python3 -I -c 'import json, sys; print(json.load(sys.stdin)["join_line"])' |
  agent-huddle remote join --workspace . --code-stdin
```

Have the agent check the exit status, run `remote status` and verify the two-word reply from the
intended peer as in step 5.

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

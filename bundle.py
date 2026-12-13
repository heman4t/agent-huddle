"""Build a handoff ZIP from reviewed files and byte-matching distributions."""
from __future__ import annotations
import argparse
import hashlib
from pathlib import Path
import os
import tarfile
import tempfile
import zipfile

VERSION = "0.9.1"
ROOT = Path(__file__).resolve().parent
SOURCE = """LICENSE AGENTS.md CLAUDE.md GEMINI.md START_HERE.md README.md INSTALL.md DEVELOPING.md NOTICE.md PROVIDERS.md CHANGELOG.md
docs/tutorial.md docs/hosts.md docs/commands.md docs/concepts.md docs/security.md docs/offline-team.md docs/troubleshooting.md docs/upgrading.md docs/ALTERNATIVES.md
docs/hosts/claude-code.md docs/hosts/codex.md docs/hosts/gemini-cli.md docs/hosts/antigravity.md docs/hosts/cursor.md
examples/provider-mcp.json pyproject.toml bootstrap.py huddle.py bundle.py examples/config.json examples/brief.json .agents/skills/agent-huddle/SKILL.md
.claude-plugin/marketplace.json .cursor-plugin/marketplace.json plugins/agent-huddle/.claude-plugin/plugin.json plugins/agent-huddle/plugin.json plugins/agent-huddle/.antigravity-plugin/plugin.json plugins/agent-huddle/gemini-extension.json plugins/agent-huddle/skills/agent-huddle/SKILL.md
src/agent_huddle/__init__.py src/agent_huddle/__main__.py src/agent_huddle/cli.py src/agent_huddle/mcp_server.py src/agent_huddle/channels.py src/agent_huddle/discovery.py src/agent_huddle/team.py src/agent_huddle/diagnostics.py src/agent_huddle/snapshot.py src/agent_huddle/foundation.py src/agent_huddle/hosts.py src/agent_huddle/notice_state.py
src/agent_huddle/mcp_stdio.py src/agent_huddle/hostconfig.py src/agent_huddle/leases.py src/agent_huddle/chatseat.py src/agent_huddle/workspace.py src/agent_huddle/mailbox_ops.py src/agent_huddle/adapter.py src/agent_huddle/wake.py src/agent_huddle/netapi.py src/agent_huddle/pairing.py
src/agent_huddle/mail_events.py tests/test_mail_events.py
src/agent_huddle/codex_wake.py tests/test_codex_wake.py tests/test_watch_requests.py tests/test_listener_status.py
src/agent_huddle/parent_exit.py tests/test_parent_bound.py
src/agent_huddle/grants.py src/agent_huddle/tlspin.py tests/test_grants.py tests/test_tlspin.py
src/agent_huddle/netcli.py src/agent_huddle/server.py src/agent_huddle/service.py src/agent_huddle/remote.py src/agent_huddle/clientconf.py
src/agent_huddle/netseats.py tests/test_netseats.py tests/test_remote_join_http.py
src/agent_huddle/netmail.py src/agent_huddle/netaudit.py tests/test_netmail.py tests/test_netaudit.py tests/test_remote_mail_http.py
tests/test_netops.py src/agent_huddle/netlease.py tests/test_netlease.py
src/agent_huddle/remote_adapter.py tests/test_remote_adapter.py
tests/test_adapter_remote_lease.py src/agent_huddle/netrotate.py tests/test_netrotate.py tests/test_network_doctor.py
tests/test_netcli.py tests/test_server.py tests/test_service.py tests/test_server_hello.py tests/test_remote.py tests/test_remote_list.py tests/test_clientconf.py
tests/test_bootstrap.py tests/test_huddle.py tests/test_configuration.py tests/test_channels.py tests/test_discovery.py tests/test_mcp_server.py tests/test_team.py tests/test_doctor.py tests/test_snapshot.py tests/test_foundation.py tests/test_hosts.py tests/test_notice_state.py tests/test_session_privacy.py tests/test_docs.py
tests/test_mcp_stdio.py tests/test_hostconfig.py tests/test_setup_command.py tests/test_claim_hook.py tests/test_leases.py tests/test_chatseat.py tests/test_workspace.py tests/test_mailbox_ops.py tests/test_adapter.py tests/test_wake.py tests/test_netapi.py tests/test_pairing.py""".split()


def build(output: Path) -> None:
    data = {name: (ROOT / name).read_bytes() for name in SOURCE}
    stem = f"agent_huddle-{VERSION}"
    wheel = f"dist/{stem}-py3-none-any.whl"
    sdist = f"dist/{stem}.tar.gz"
    info = f"{stem}.dist-info/"
    packaged = {n[4:]: b for n, b in data.items() if n.startswith("src/")}
    with zipfile.ZipFile(ROOT / wheel) as z:
        members = [m.filename for m in z.infolist() if not m.is_dir()]
        expected = set(packaged) | {info + f for f in ("METADATA", "RECORD", "WHEEL", "entry_points.txt", "licenses/LICENSE")}
        if len(members) != len(expected) or set(members) != expected:
            raise ValueError(f"unreviewed wheel file list: {sorted(set(members) ^ expected)}")
        if z.read(info + "licenses/LICENSE") != data["LICENSE"]:
            raise ValueError("wheel licence differs from LICENSE; rebuild")
        if any(z.read(n) != b for n, b in packaged.items()):
            raise ValueError("wheel source mismatch; rebuild")
    with tarfile.open(ROOT / sdist) as t:
        expected = {f"{stem}/{n}" for n in [*data, "PKG-INFO"]}
        members = [m for m in t if not m.isdir()]
        names = {m.name for m in members}
        original = f"{stem}/pyproject.toml.orig"
        if original in names:
            if t.extractfile(original).read() != data["pyproject.toml"]:
                raise ValueError("unrecognized original build metadata")
            expected.add(original)
        if len(members) != len(expected) or expected != names or any(not m.isfile() for m in members):
            raise ValueError(f"unreviewed source archive members: {sorted(names ^ expected)}")
        for n, b in data.items():
            with t.extractfile(f"{stem}/{n}") as stream:
                if stream.read() != b:
                    raise ValueError(f"source archive differs: {n}")
    data[wheel], data[sdist] = (ROOT / wheel).read_bytes(), (ROOT / sdist).read_bytes()
    data["SHA256SUMS.txt"] = "".join(f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in sorted(data.items())).encode()
    (ROOT / "SHA256SUMS.txt").write_bytes(data["SHA256SUMS.txt"])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in sorted(data.items()):
                zi = zipfile.ZipInfo(name)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o100644 << 16
                z.writestr(zi, content)
        os.replace(tmp, output)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / f"agent-huddle-{VERSION}-release.zip")
    path = parser.parse_args().output.resolve()
    build(path)
    print(path)

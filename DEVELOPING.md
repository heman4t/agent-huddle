# Develop and reproduce a handoff

Use a separate checkout and disposable mailbox. The core is src/agent_bridge/cli.py, with diagnostics and snapshot helpers alongside it. The source entry point is bridge.py; `python3 bridge.py capabilities` needs no installation. bootstrap.py installs the wheel and writes a per-agent operating context. bundle.py verifies and packages the source and built distributions.

From the source or extracted ZIP, run:

```sh
uv build --offline --no-cache
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
python3 bundle.py --output /absolute/path/agent-bridge-0.2.0-release.zip
```

Use uv with its compatible 0.13 build backend or make the declared build dependency available offline. The wheel needs only Python and SQLite. Build before testing: the bootstrap tests exercise the real wheel. After source changes rebuild before shipping; bundle.py rejects differences between source and built artifacts. Include only reviewed source, public guides, examples and tests. Never add a runtime environment, generated context, mailbox, snapshot, or machine-specific prompt to a release.

When changing the MCP adapter, run the suite in an environment with the declared MCP extra installed so the transport tests actually execute. Core-only environments explicitly skip these tests. PROVIDERS.md covers the supported client transports and the remaining checks that need a real account.

Before distribution, extract the ZIP to a fresh directory, run the installer twice, check the emitted commands from outside the source tree, and verify a channel lifecycle in a disposable root. A local simulation is not proof that a live agent host will wake up or that a peer is connected.

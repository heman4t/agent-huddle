"""Preview, verify and reverse the owner's user-scope MCP registrations."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import tempfile


@dataclass(frozen=True)
class Edit:
    path: Path
    before: bytes | None
    after: bytes
    host: str
    command: tuple[str, ...] = ()


def _parse_toml(text):
    try:
        import tomllib
    except ImportError:  # The offline 3.10 bootstrap includes pip with its TOML reader.
        try:
            import tomli as tomllib
        except ImportError:
            try:
                from pip._vendor import tomli as tomllib
            except ImportError:
                raise ValueError("reading Codex TOML needs Python 3.11+ or tomli on Python 3.10") from None
    return tomllib.loads(text)


def _verify_native(edit):
    """Run the host's registrar in an empty home. Publish only the configuration shown in the plan."""
    native_config = {"claude-code": ".claude.json", "gemini-cli": ".gemini/settings.json"}
    expected = json.loads(edit.after)["mcpServers"]["agent-huddle"]
    with tempfile.TemporaryDirectory(prefix="huddle-registrar-") as tmp:
        home = Path(tmp)
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if k in os.environ}
        for key in ("HOME", "USERPROFILE", "GEMINI_CLI_HOME", "TMPDIR", "TMP", "TEMP"):
            env[key] = tmp
        env.update(XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local" / "share"),
                   XDG_CACHE_HOME=str(home / ".cache"), XDG_STATE_HOME=str(home / ".local" / "state"),
                   DISABLE_TELEMETRY="1")
        try:
            result = subprocess.run(edit.command, cwd=home, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"{edit.host} registration command failed: {error}") from error
        if result.returncode:
            raise ValueError(f"{edit.host} registration command exited {result.returncode}")
        try:
            path = home / native_config[edit.host]
            generated = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["agent-huddle"]
        except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"{edit.host} registration did not produce a readable server entry") from error
        if generated != expected:
            raise ValueError(f"{edit.host} registration differs from the preview for {edit.path}")

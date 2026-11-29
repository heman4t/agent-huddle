"""Run the source checkout without installing it."""
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from pathlib import Path
import sys


def main():
    # Isolated Python (-I) omits the script's directory. Load only this package
    # from the checkout, preserving the caller's workspace and module search path.
    source = Path(__file__).resolve().parent / "src"
    spec = PathFinder.find_spec("agent_huddle", [str(source)])
    if spec is None or spec.loader is None:
        raise SystemExit(f"Agent Huddle source package missing from {source}")
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    from agent_huddle.cli import entrypoint
    return entrypoint()


if __name__ == "__main__":
    raise SystemExit(main())

from . import parent_exit  # noqa: F401  first: it reads the pid of the process that started this one
from .cli import entrypoint

raise SystemExit(entrypoint())

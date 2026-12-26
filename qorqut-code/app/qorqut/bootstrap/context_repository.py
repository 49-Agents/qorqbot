from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import sys

from qorqut.instance_paths import InstancePaths
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut_system import private_files


@dataclass(frozen=True)
class ContextRepository:
    path: Path
    runtime: Path
    created: bool
    revision: str | None = None


def provision_context_repository(paths: InstancePaths) -> ContextRepository:
    """Create an empty repository unless something exists at its path, which is then left as found."""
    from qorqut_context import Conflict, Context
    from qorqut_context.engine import initialization_problem

    path, runtime = paths.context, paths.context_runtime
    if os.path.lexists(path):
        if problem := initialization_problem(path):
            raise Conflict(problem[1])
        return ContextRepository(path, runtime, False)
    context = Context.initialize(path, runtime)
    return ContextRepository(path, runtime, True, context.git.head())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Create the Context repository of an instance when it is missing (starts nothing).")
    add_instance_arguments(parser)
    args = parser.parse_args(argv)
    with private_files.private_umask():
        try:
            paths = instance_paths_from_arguments(args, required=("context_engine",))
            result = provision_context_repository(paths)
        except Exception as exc:
            print(f"context repository: failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    state = f"created at {result.revision}" if result.created else "already existed; left untouched"
    print(f"context repository: {result.path} {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

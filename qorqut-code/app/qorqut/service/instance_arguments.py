from pathlib import Path

from qorqut.instance_paths import COMPONENTS, InstancePathError, InstancePaths
from qorqut_operations.contracts import DomainError


def _refused(message):
    return DomainError("invalid_configuration", message)


def add_instance_arguments(parser):
    parser.add_argument("--instance-root", type=Path, default=None, help="Absolute instance root holding operations/")
    parser.add_argument("--component", action="append", default=[], metavar="NAME=ABSOLUTE_PATH",
                        help=f"Explicit component location; repeatable; names: {', '.join(COMPONENTS)}")


def instance_paths_from_arguments(args, *, required):
    if args.instance_root is None:
        raise _refused("Set the explicit instance root with --instance-root")
    components = {}
    for selection in args.component:
        name, _, location = selection.partition("=")
        if not (name and location):
            raise _refused(f"--component must be NAME=ABSOLUTE_PATH, not {selection!r}")
        if name in components:
            raise _refused(f"--component {name} was given more than once")
        components[name] = location
    if missing := [name for name in required if name not in components]:
        raise _refused(f"Set --component NAME=ABSOLUTE_PATH for: {', '.join(missing)}")
    try:
        return InstancePaths(args.instance_root, components)
    except InstancePathError as exc:
        raise _refused(f"Invalid instance paths: {exc}") from exc


def instance_arguments(paths):
    pairs = (f"{name}={location}" for name, location in paths.components.items())
    return ["--instance-root", str(paths.instance_root), *(part for pair in pairs for part in ("--component", pair))]

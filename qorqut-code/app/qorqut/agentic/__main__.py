"""Local JSON command. No store is opened except for an explicit apply."""
import argparse
import json
from pathlib import Path
import sys

from . import ImportFailure, apply_import_plan, build_import_plan, inventory_sources
from .support import unique

MAX_INPUT_BYTES = 96 * 1024 * 1024
# The required and the optional arguments of each operation.
_OPERATIONS = {
    "inventory_sources": ({"source_roots", "selected_extensions"}, {"custom_sources", "email_guidance_root", "export_root"}),
    "build_import_plan": ({"inventory"}, {"existing_files", "previous_import"}),
    "apply_import_plan": ({"plan", "attribution"}, set()),
    "upgrade_prepare": ({"export_root"}, {"selected_extensions", "acknowledge_grants", "retire_extensions"}),
    "upgrade_apply": ({"plan", "attribution"}, set())}


def dispatch(request, *, root=None, state=None, instance_root=None):
    if not isinstance(request, dict) or set(request) != {"operation", "arguments"} or not isinstance(request["arguments"], dict):
        raise ImportFailure("invalid_request", "Expected {operation, arguments}")
    operation, arguments = request["operation"], request["arguments"]
    if not isinstance(operation, str) or operation not in _OPERATIONS:
        raise ImportFailure("unknown_operation", "Unknown offline import operation")
    required, optional = _OPERATIONS[operation]
    if not required <= set(arguments) <= required | optional:
        raise ImportFailure("invalid_arguments", "Missing or unknown operation arguments", operation=operation)
    if operation == "inventory_sources":
        return inventory_sources(**arguments)
    if operation == "build_import_plan":
        return build_import_plan(**arguments)
    if operation == "apply_import_plan":
        if not root or not state:
            raise ImportFailure("invalid_arguments", "apply_import_plan requires explicit --root and --state")
        from qorqut_agentic import AgenticLayer
        return apply_import_plan(AgenticLayer.open(root=root, state=state), **arguments)
    if not instance_root:
        raise ImportFailure("invalid_arguments", "The offline upgrade requires the explicit --instance-root")
    from qorqut.instance_paths import InstancePaths
    from . import upgrade
    paths = InstancePaths(Path(instance_root), {})
    if operation == "upgrade_apply":
        return upgrade.apply_upgrade(paths, **arguments)
    return upgrade.public_plan(upgrade.prepare_upgrade(paths, **arguments))


def unique_object(pairs):
    return unique(pairs, lambda key: ImportFailure("invalid_request", "Duplicate JSON key", key=key))


def _refuse_constant(value):
    raise ValueError(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--root", "--state", "--instance-root"):
        parser.add_argument(option)
    options = vars(parser.parse_args(argv))
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ImportFailure("limit_exceeded", "JSON input exceeds 96 MiB")
        request = json.loads(raw, parse_constant=_refuse_constant, object_pairs_hook=unique_object)
        response = {"ok": True, "result": dispatch(request, **options)}
    except Exception as exc:
        if not isinstance(exc, (ValueError, TypeError, KeyError, OSError)) and not hasattr(exc, "code"):
            raise
        response = {"ok": False, "error": {"code": getattr(exc, "code", "invalid_request"), "message": str(exc),
                                           "details": getattr(exc, "details", {})}}
    print(json.dumps(response, ensure_ascii=False, allow_nan=False))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

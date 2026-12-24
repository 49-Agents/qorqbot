"""One bounded JSON request on stdin, one JSON envelope on stdout.

Runtime configuration is trusted launch configuration, never request data.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from qorqut_system import locks, private_files
from qorqut_system.errors import PrivateFileError

from .errors import AgenticError, InvalidRequestError
from .layer import AgenticLayer
from .runtime import LocalProcessRuntime

MAX_INPUT_BYTES = 96 * 1024 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
OPERATIONS = {
    **{f"catalog.{name}": ("catalog", name) for name in ("list", "read_entry", "read_resource", "validate")},
    **{f"authoring.{name}": ("authoring", name) for name in
       ("apply", "import_package", "update_entry", "remove_entry", "remove_package")},
    **{f"history.{name}": ("history", name) for name in ("status", "diff", "log", "commit", "restore")},
    **{f"changes.{name}": ("changes", name) for name in
       ("list", "get", "cursor", "advance_cursor", "scan", "cursor_head")},
    **{f"tools.{name}": ("tools", name) for name in ("invoke", "test", "receipt", "reconcile")},
    **{f"workflows.{name}": ("workflows", name) for name in
       ("start", "get", "list", "supply_arguments", "start_step", "complete_step", "pause", "resume", "cancel")},
    **{f"overseer.outside.{name}": ("overseer.outside", name) for name in ("record", "get", "list")},
    **{f"overseer.proposals.{name}": ("overseer.proposals", name) for name in ("record", "get", "list")},
    **{f"overseer.deltas.{name}": ("overseer.deltas", name) for name in ("create", "revise", "get", "list")},
    **{f"overseer.{group}.{name}": (f"overseer.{group}", name)
       for group in ("coverage", "materials") for name in ("record", "get")},
    **{f"overseer.inputs.{name}": ("overseer.inputs", name) for name in ("bind", "get")},
    **{f"overseer.review.{name}": ("overseer.review", name) for name in ("save_batch", "get_batch")},
    **{f"overseer.applications.{name}": ("overseer.applications", name) for name in ("get", "list", "save_plan")},
    "lifecycle.recovery_status": (None, "recovery_status"),
    "lifecycle.recover": (None, "recover"),
}
LIFECYCLE_OPERATIONS = {"lifecycle.initialize", "lifecycle.open", "lifecycle.migrate_state"}


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise InvalidRequestError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _constant(value):
    raise InvalidRequestError(f"non-finite JSON number: {value}")


def parse_json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise InvalidRequestError(f"invalid JSON input: {exc}") from exc


def request_parts(request: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(request, dict) or set(request) != {"operation", "arguments"}:
        raise InvalidRequestError("request must contain exactly operation and arguments")
    operation, arguments = request["operation"], request["arguments"]
    if not isinstance(operation, str) or operation not in (OPERATIONS.keys() | LIFECYCLE_OPERATIONS):
        raise InvalidRequestError("unknown operation", details={"operation": operation})
    if not isinstance(arguments, dict):
        raise InvalidRequestError("arguments must be an object")
    return operation, arguments


def _matches(value, annotation) -> bool:
    if annotation in (Any, inspect.Parameter.empty):
        return True
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (Union, types.UnionType):
        return any(_matches(value, part) for part in args)
    if annotation is type(None):
        return value is None
    if annotation is bool:
        return type(value) is bool
    if annotation is int:
        return type(value) is int
    if annotation is float:
        return type(value) in (float, int)
    if origin in (dict, Mapping):
        return isinstance(value, dict) and (not args or all(
            _matches(k, args[0]) and _matches(v, args[1]) for k, v in value.items()))
    if origin in (list, tuple, set, frozenset):
        return isinstance(value, list) and (not args or all(_matches(v, args[0]) for v in value))
    return isinstance(value, annotation) if isinstance(annotation, type) else True


def _call(method, arguments):
    try:
        inspect.signature(method).bind(**arguments)
    except TypeError as exc:
        raise InvalidRequestError(str(exc)) from exc
    annotations = get_type_hints(method.__init__ if isinstance(method, type) else method)
    for name, value in arguments.items():
        if not _matches(value, annotations.get(name, Any)):
            raise InvalidRequestError(f"invalid type for argument {name}", details={"field": name})
    return method(**arguments)


def dispatch(layer: AgenticLayer, request: Any) -> Any:
    """Dispatch only the documented public operations against an injected layer."""
    operation, arguments = request_parts(request)
    if operation in LIFECYCLE_OPERATIONS:
        raise InvalidRequestError("lifecycle initialize/open require explicit CLI paths")
    component, name = OPERATIONS[operation]
    target = layer
    if component:
        for part in component.split("."):
            target = getattr(target, part)
    return _call(getattr(target, name), arguments)


def load_runtimes(path: str | None) -> dict[str, LocalProcessRuntime]:
    if path is None:
        return {}
    if not os.path.isabs(path):
        raise InvalidRequestError("--runtime-config must be an absolute path")
    with open(path, "rb") as handle:
        data = handle.read(65537)
    if len(data) > 65536:
        raise InvalidRequestError("runtime configuration exceeds 65536 bytes")
    config = parse_json(data)
    if not isinstance(config, dict) or set(config) != {"local_process"}:
        raise InvalidRequestError("runtime config must contain exactly local_process")
    options = config["local_process"]
    if not isinstance(options, dict):
        raise InvalidRequestError("local_process must be an object")
    runtime = _call(LocalProcessRuntime, options)
    return {alias: runtime for alias in runtime.interpreters}


# For the owner of a stopped host, after the error itself.
UNFINISHED = ("This change could not be finished automatically, so Qorqbot cannot start yet. Your data is kept. Do not delete "
              "anything in the Qorqbot folder. Save the message above and ask for help with it.")


def _hold_instance_lock(path: str):
    """Take the lock a running host holds for its whole life, so that neither runs beside the other.

    The file must exist: making one here would let a mistyped path pass for a stopped host.
    """
    def refuse(reason):
        return InvalidRequestError(f"--instance-lock {reason}; nothing was changed",
                                   details={"option": "--instance-lock", "path": path})

    if not os.path.isabs(path):
        raise refuse("must be an absolute path")
    folder_path, name = os.path.split(path)
    try:
        folder = private_files.open_folder(folder_path)
    except OSError as exc:
        raise refuse("is not in an existing folder") from exc
    try:
        try:
            handle = locks.open_lock(folder, name, create=False, regular=True, nonblock=True)
        except (OSError, PrivateFileError) as exc:
            raise refuse("is not an existing plain file that can be locked") from exc
        try:
            info = private_files.stat_folder(handle.descriptor)
            if info.st_nlink != 1 or not private_files.is_owner_only_writable(info):
                raise refuse("is not a private plain file of this user")
            try:
                handle.acquire(exclusive=True, wait=False)
            except BlockingIOError:
                raise AgenticError("Qorqbot is running; stop it first. Nothing was changed",
                                   code="instance_in_use", details={"path": path}) from None
            handle.verify()
        except PrivateFileError as exc:
            handle.close()
            raise refuse("was replaced while it was being locked") from exc
        except BaseException:
            handle.close()
            raise
    finally:
        folder.close()
    return handle


def _recover(layer: AgenticLayer, arguments: dict[str, Any], worktrees: str | None, states: str | None,
             instance_lock: str | None, held: list) -> Any:
    """``lifecycle.recover``. The three options are needed only while a publication is pending."""
    options = (("--overseer-worktrees", worktrees), ("--overseer-states", states), ("--instance-lock", instance_lock))
    missing = [option for option, value in options if value is None]
    applications = layer.overseer.applications
    publications = applications.pending_publications()
    if publications and missing:
        raise InvalidRequestError(
            "an interrupted publication is pending; nothing was changed. Run again with " + ", ".join(missing),
            details={"missing_options": missing, "change_ids": [item["change_id"] for item in publications]})
    if instance_lock is not None and (publications or layer.recovery_required):
        held.append(_hold_instance_lock(instance_lock))
    if publications:
        for option, value in options[:2]:
            if not os.path.isdir(value):
                raise InvalidRequestError(f"{option} is not an existing folder; nothing was changed",
                                          details={"option": option, "path": value})
        applications.configure_runtime(worktrees_root=worktrees, states_root=states, external_task_gateway=None)
    try:
        result = _call(layer.recover_stopped, arguments)
    except AgenticError as exc:
        if len(missing) < len(options):
            exc.owner_message = exc.owner_message or UNFINISHED
        raise
    if len(missing) == len(options):
        return result
    note = "" if result["recovered"] else "Nothing needed to be finished; nothing was changed. "
    return {**result, "message": note + "Start Qorqbot again."}


def _refuse_installation(root: str, state: str) -> None:
    """A new layer in the folders of an installation would answer ok, and the installation would then refuse it: its record
    names the layer that was there. The folders are known by their places and by that record or the database beside them."""
    operations = os.path.dirname(os.path.abspath(root))
    if (os.path.abspath(root), os.path.abspath(state)) != (os.path.join(operations, "agentic"),
                                                           os.path.join(operations, ".runtime", "agentic")):
        return
    if any(os.path.lexists(path) for path in (os.path.join(os.path.dirname(operations), "config", "agentic-layer.json"),
                                              os.path.join(operations, ".runtime", "operations.sqlite3"))):
        raise AgenticError("These folders belong to a Qorqbot installation, which would not start with new ones. Nothing was "
                           "changed. Restore a backup instead: ./qorqbot restore", code="installation_owned")


def execute(request: Any, *, root: str, state: str, git_executable: str | None = None,
            runtimes: Mapping[str, Any] | None = None, overseer_worktrees: str | None = None,
            overseer_states: str | None = None, instance_lock: str | None = None, held: list | None = None) -> Any:
    """``held`` receives the instance lock, if one was taken, for the caller to close after it has answered."""
    operation, arguments = request_parts(request)
    options = {"git_executable": git_executable, "runtimes": runtimes}
    if operation == "lifecycle.migrate_state":
        if arguments:
            raise InvalidRequestError("migration takes no arguments")
        return AgenticLayer.migrate_state(root, state)
    if operation in LIFECYCLE_OPERATIONS:
        allowed = {"git_user"} if operation == "lifecycle.initialize" else {"rebind_root"}
        if set(arguments) - allowed:
            raise InvalidRequestError("unknown lifecycle arguments", details={"fields": sorted(set(arguments) - allowed)})
        if operation == "lifecycle.initialize":
            _refuse_installation(root, state)
        factory = AgenticLayer.initialize if operation == "lifecycle.initialize" else AgenticLayer.open
        layer = _call(factory, {"root": root, "state": state, **options, **arguments})
        return {"root": str(layer.root), "state": str(layer.state), "recovery_required": layer.recovery_required}
    layer = AgenticLayer.open(root, state, **options)
    if operation == "lifecycle.recovery_status":
        return _call(layer.stopped_recovery_status, arguments)
    if operation == "lifecycle.recover":
        if held is not None:
            return _recover(layer, arguments, overseer_worktrees, overseer_states, instance_lock, held)
        held = []
        try:
            return _recover(layer, arguments, overseer_worktrees, overseer_states, instance_lock, held)
        finally:
            for handle in held:
                handle.close()
    return dispatch(layer, request)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InvalidRequestError(message)


def main(argv: list[str] | None = None) -> int:
    held: list = []     # the instance lock, when one is taken: kept until the answer is written
    try:
        return _answer(argv, held)
    finally:
        for handle in held:
            handle.close()


def _answer(argv: list[str] | None, held: list) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument("--root", required=True, help="explicit authoring Git root")
    parser.add_argument("--state", required=True, help="explicit runtime state directory outside root")
    parser.add_argument("--git-executable", help="absolute Git executable")
    parser.add_argument("--overseer-worktrees", help="absolute Overseer worktrees folder; to recover a publication")
    parser.add_argument("--overseer-states", help="absolute Overseer worktree state folder; to recover a publication")
    parser.add_argument("--instance-lock", help="absolute lock file the host holds while it runs; to recover a publication")
    parser.add_argument("--runtime-config", help="absolute trusted JSON configuration; opt-in local execution")
    try:
        options = parser.parse_args(argv)
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES:
            raise AgenticError("JSON input exceeds the byte limit", code="limit_exceeded",
                               details={"limit": MAX_INPUT_BYTES})
        request = parse_json(data)
        request_parts(request)
        result = execute(request, root=options.root, state=options.state,
                         git_executable=options.git_executable, runtimes=load_runtimes(options.runtime_config),
                         overseer_worktrees=options.overseer_worktrees, overseer_states=options.overseer_states,
                         instance_lock=options.instance_lock, held=held)
        envelope, exit_code = {"ok": True, "result": result}, 0
    except AgenticError as exc:
        envelope, exit_code = {"ok": False, "error": exc.to_dict()}, 1
        if exc.owner_message:
            envelope["message"] = exc.owner_message
    except Exception as exc:
        envelope, exit_code = {"ok": False, "error": {"code": "internal_error", "message": str(exc)[:2000],
                                                     "details": {"exception": type(exc).__name__}}}, 1
    try:
        output = json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        output, exit_code = b'{"ok":false,"error":{"code":"internal_error","message":"result is not JSON","details":{}}}', 1
    if len(output) > MAX_OUTPUT_BYTES:
        if envelope["ok"]:
            error = {"code": "limit_exceeded",
                     "message": "JSON result exceeds the byte limit; use narrower reads",
                     "details": {"limit": MAX_OUTPUT_BYTES, "operation_completed": True}}
        else:
            original = envelope["error"]
            details = {key: value for key, value in original["details"].items()
                       if key in ("operation_completed", "attempt_recorded") and isinstance(value, bool)}
            error = {"code": original["code"], "message": original["message"][:2000],
                     "details": {**details, "truncated": True, "limit": MAX_OUTPUT_BYTES}}
        output = json.dumps({"ok": False, "error": error}, ensure_ascii=False).encode("utf-8")
        exit_code = 1
    sys.stdout.buffer.write(output + b"\n")
    sys.stdout.buffer.flush()
    return exit_code

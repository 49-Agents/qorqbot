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
from typing import Any, Union, get_args, get_origin, get_type_hints

from qorqut_system import locks, private_files
from qorqut_system.errors import PrivateFileError

from .errors import AgenticError, InvalidRequestError
from .layer import AgenticLayer
from .runtime import LocalProcessRuntime
from .util import dumps, ensure

MAX_INPUT_BYTES = 96 * 1024 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_CONFIG_BYTES = 65536
OPERATIONS = {f"{component}.{name}": (component, name) for component, names in {
    "catalog": "list read_entry read_resource validate",
    "authoring": "apply import_package update_entry remove_entry remove_package",
    "history": "status diff log commit restore",
    "changes": "list get cursor advance_cursor scan cursor_head",
    "tools": "invoke test receipt reconcile",
    "workflows": "start get list supply_arguments start_step complete_step pause resume cancel",
    "overseer.outside": "record get list",
    "overseer.proposals": "record get list",
    "overseer.deltas": "create revise get list",
    "overseer.coverage": "record get",
    "overseer.materials": "record get",
    "overseer.inputs": "bind get",
    "overseer.review": "save_batch get_batch",
    "overseer.applications": "get list save_plan",
}.items() for name in names.split()}
OPERATIONS.update({f"lifecycle.{name}": (None, name) for name in ("recovery_status", "recover")})
LIFECYCLE_OPERATIONS = {"lifecycle.initialize", "lifecycle.open", "lifecycle.migrate_state"}
UNFINISHED = ("This change could not be finished automatically, so Qorqbot cannot start yet. Your data is kept. Do not delete "
              "anything in the Qorqbot folder. Save the message above and ask for help with it.")


def parse_json(data: bytes) -> Any:
    def unique(pairs):
        value = {}
        for key, item in pairs:
            ensure(key not in value, f"duplicate JSON key: {key}")
            value[key] = item
        return value

    def refuse(constant):
        raise InvalidRequestError(f"non-finite JSON number: {constant}")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=refuse)
    except (ValueError, RecursionError) as exc:
        raise InvalidRequestError(f"invalid JSON input: {exc}") from exc


def request_parts(request: Any) -> tuple[str, dict[str, Any]]:
    ensure(isinstance(request, dict) and set(request) == {"operation", "arguments"},
           "request must contain exactly operation and arguments")
    operation, arguments = request["operation"], request["arguments"]
    ensure(isinstance(operation, str) and (operation in OPERATIONS or operation in LIFECYCLE_OPERATIONS),
           "unknown operation", operation=operation)
    ensure(isinstance(arguments, dict), "arguments must be an object")
    return operation, arguments


def _matches(value, annotation) -> bool:
    if annotation is Any:
        return True
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (Union, types.UnionType):
        return any(_matches(value, part) for part in args)
    if origin in (dict, Mapping):
        return isinstance(value, dict) and all(
            _matches(key, args[0]) and _matches(item, args[1]) for key, item in value.items() if args)
    if origin in (list, tuple, set, frozenset):
        return isinstance(value, list) and all(_matches(item, args[0]) for item in value if args)
    if annotation is float:
        return type(value) in (int, float)
    if annotation in (bool, int):  # a bool is no int here
        return type(value) is annotation
    return not isinstance(annotation, type) or isinstance(value, annotation)


def _call(method, arguments):
    try:
        inspect.signature(method).bind(**arguments)
    except TypeError as exc:
        raise InvalidRequestError(str(exc)) from exc
    annotations = get_type_hints(method.__init__ if isinstance(method, type) else method)
    for name, value in arguments.items():
        ensure(_matches(value, annotations.get(name, Any)), f"invalid type for argument {name}", field=name)
    return method(**arguments)


def dispatch(layer: AgenticLayer, request: Any) -> Any:
    operation, arguments = request_parts(request)
    ensure(operation in OPERATIONS, "lifecycle initialize/open require explicit CLI paths")
    component, name = OPERATIONS[operation]
    target = layer
    for part in component.split(".") if component else ():
        target = getattr(target, part)
    return _call(getattr(target, name), arguments)


def load_runtimes(path: str | None) -> dict[str, LocalProcessRuntime]:
    if path is None:
        return {}
    ensure(os.path.isabs(path), "--runtime-config must be an absolute path")
    with open(path, "rb") as handle:
        data = handle.read(MAX_CONFIG_BYTES + 1)
    ensure(len(data) <= MAX_CONFIG_BYTES, f"runtime configuration exceeds {MAX_CONFIG_BYTES} bytes")
    config = parse_json(data)
    ensure(isinstance(config, dict) and set(config) == {"local_process"}, "runtime config must contain exactly local_process")
    ensure(isinstance(config["local_process"], dict), "local_process must be an object")
    runtime = _call(LocalProcessRuntime, config["local_process"])
    return dict.fromkeys(runtime.interpreters, runtime)


def _hold_instance_lock(path):
    """Takes the lock a running host holds. The file has to exist: a mistyped path must not pass for a stopped host."""
    def refuse(reason):
        return InvalidRequestError(f"--instance-lock {reason}; nothing was changed",
                                   details={"option": "--instance-lock", "path": path})

    if not os.path.isabs(path):
        raise refuse("must be an absolute path")
    parent, name = os.path.split(path)
    try:
        folder = private_files.open_folder(parent)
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
                raise AgenticError("Qorqbot is running; stop it first. Nothing was changed", code="instance_in_use",
                                   details={"path": path}) from None
            handle.verify()
        except BaseException as exc:
            handle.close()
            if isinstance(exc, PrivateFileError):
                raise refuse("was replaced while it was being locked") from exc
            raise
    finally:
        folder.close()
    return handle


def _recover(layer, arguments, options, held):
    """``options`` maps the three command options that a pending publication needs to their values or ``None``."""
    missing = [option for option, value in options.items() if value is None]
    applications = layer.overseer.applications
    publications = applications.pending_publications()
    ensure(not (publications and missing),
           "an interrupted publication is pending; nothing was changed. Run again with " + ", ".join(missing),
           missing_options=missing, change_ids=[item["change_id"] for item in publications])
    worktrees, states, instance_lock = options.values()
    if instance_lock is not None and (publications or layer.recovery_required):
        held.append(_hold_instance_lock(instance_lock))
    if publications:
        for option, value in list(options.items())[:2]:
            ensure(os.path.isdir(value), f"{option} is not an existing folder; nothing was changed", option=option, path=value)
        applications.configure_runtime(worktrees_root=worktrees, states_root=states, external_task_gateway=None)
    by_owner = len(missing) < len(options)
    try:
        result = _call(layer.recover_stopped, arguments)
    except AgenticError as exc:
        if by_owner:
            exc.owner_message = exc.owner_message or UNFINISHED
        raise
    if not by_owner:
        return result
    note = "" if result["recovered"] else "Nothing needed to be finished; nothing was changed. "
    return {**result, "message": note + "Start Qorqbot again."}


def _refuse_installation(root, state):
    """An installation refuses a layer that is not the one its record names, so none is made in its folders."""
    root, state = os.path.abspath(root), os.path.abspath(state)
    operations = os.path.dirname(root)
    runtime = os.path.join(operations, ".runtime")
    if root == os.path.join(operations, "agentic") and state == os.path.join(runtime, "agentic") and (
            os.path.lexists(os.path.join(os.path.dirname(operations), "config", "agentic-layer.json"))
            or os.path.lexists(os.path.join(runtime, "operations.sqlite3"))):
        raise AgenticError("These folders belong to a Qorqbot installation, which would not start with new ones. Nothing was "
                           "changed. Restore a backup instead: ./qorqbot restore", code="installation_owned")


def execute(request: Any, *, root: str, state: str, git_executable: str | None = None,
            runtimes: Mapping[str, Any] | None = None, overseer_worktrees: str | None = None,
            overseer_states: str | None = None, instance_lock: str | None = None, held: list | None = None) -> Any:
    """``held`` receives the instance lock, if one is taken, for the caller to close once it has answered."""
    operation, arguments = request_parts(request)
    options = {"git_executable": git_executable, "runtimes": runtimes}
    if operation == "lifecycle.migrate_state":
        ensure(not arguments, "migration takes no arguments")
        return AgenticLayer.migrate_state(root, state)
    if operation in LIFECYCLE_OPERATIONS:
        creating = operation == "lifecycle.initialize"
        unknown = set(arguments) - {"git_user" if creating else "rebind_root"}
        ensure(not unknown, "unknown lifecycle arguments", fields=sorted(unknown))
        if creating:
            _refuse_installation(root, state)
        layer = _call(AgenticLayer.initialize if creating else AgenticLayer.open,
                      {"root": root, "state": state, **options, **arguments})
        return {"root": str(layer.root), "state": str(layer.state), "recovery_required": layer.recovery_required}
    layer = AgenticLayer.open(root, state, **options)
    if operation == "lifecycle.recovery_status":
        return _call(layer.stopped_recovery_status, arguments)
    if operation == "lifecycle.recover":
        mine: list = []
        try:
            return _recover(layer, arguments, {
                "--overseer-worktrees": overseer_worktrees, "--overseer-states": overseer_states,
                "--instance-lock": instance_lock}, mine if held is None else held)
        finally:
            for handle in mine:
                handle.close()
    return dispatch(layer, request)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InvalidRequestError(message)


def _parser():
    parser = _Parser(description=__doc__)
    parser.add_argument("--root", required=True, help="explicit authoring Git root")
    parser.add_argument("--state", required=True, help="explicit runtime state directory outside root")
    for option, text in (
            ("--git-executable", "absolute Git executable"),
            ("--overseer-worktrees", "absolute Overseer worktrees folder; to recover a publication"),
            ("--overseer-states", "absolute Overseer worktree state folder; to recover a publication"),
            ("--instance-lock", "absolute lock file the host holds while it runs; to recover a publication"),
            ("--runtime-config", "absolute trusted JSON configuration; opt-in local execution")):
        parser.add_argument(option, help=text)
    return parser


def _encode(envelope):
    try:
        output = dumps(envelope).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        return b'{"ok":false,"error":{"code":"internal_error","message":"result is not JSON","details":{}}}', 1
    if len(output) <= MAX_OUTPUT_BYTES:
        return output, int(not envelope["ok"])
    if envelope["ok"]:
        error = {"code": "limit_exceeded", "message": "JSON result exceeds the byte limit; use narrower reads",
                 "details": {"limit": MAX_OUTPUT_BYTES, "operation_completed": True}}
    else:
        error = envelope["error"]
        kept = {key: value for key, value in error["details"].items()
                if key in ("operation_completed", "attempt_recorded") and isinstance(value, bool)}
        error = {"code": error["code"], "message": error["message"][:2000],
                 "details": {**kept, "truncated": True, "limit": MAX_OUTPUT_BYTES}}
    return dumps({"ok": False, "error": error}).encode("utf-8"), 1


def main(argv: list[str] | None = None) -> int:
    held: list = []
    try:
        try:
            options = vars(_parser().parse_args(argv))
            data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
            ensure(len(data) <= MAX_INPUT_BYTES, "JSON input exceeds the byte limit", AgenticError, code="limit_exceeded",
                   limit=MAX_INPUT_BYTES)
            request = parse_json(data)
            request_parts(request)
            runtimes = load_runtimes(options.pop("runtime_config"))
            envelope = {"ok": True, "result": execute(request, **options, runtimes=runtimes, held=held)}
        except AgenticError as exc:
            envelope = {"ok": False, "error": exc.to_dict()}
            if exc.owner_message:
                envelope["message"] = exc.owner_message
        except Exception as exc:
            envelope = {"ok": False, "error": {"code": "internal_error", "message": str(exc)[:2000],
                                               "details": {"exception": type(exc).__name__}}}
        output, exit_code = _encode(envelope)
        sys.stdout.buffer.write(output + b"\n")
        sys.stdout.buffer.flush()
        return exit_code
    finally:
        for handle in held:
            handle.close()

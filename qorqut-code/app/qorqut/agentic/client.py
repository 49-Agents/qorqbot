"""One bounded JSON request in the existing authenticated native terminal.

Only the read-only access lookup crosses MCP. All toolkit effects run locally,
once, after that lookup succeeds. No retry of a local effect occurs here.
"""
import argparse
import inspect
import json
from operator import attrgetter
from pathlib import Path
import re
import sys

from qorqut.bootstrap.client import load_registration
from qorqut.bootstrap.mcp_reconnect import ReconnectBridge
from qorqut_agentic import AgenticLayer
from qorqut_agentic.catalog import Selection
from qorqut_agentic.cli import MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, OPERATIONS, dispatch, parse_json
from qorqut_agentic.errors import AgenticError, InvalidRequestError, UnavailableError
from qorqut_agentic.runtime import LocalProcessRuntime
from qorqut_agentic.util import check_operation_id
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.public_ids import is_internal, is_public

from .access import MANAGEMENT_OPERATIONS, validate_context
from .support import is_instance_id

_OVERRIDES = frozenset({"actor", "actor_id", "actor_kind", "selection", "root", "state", "instance_id",
                        "runtime", "runtimes", "runtime_config", "git_executable", "rebind_root",
                        "interpreters", "env", "registration_id", "profile_revision", "can_manage"})
_ACCESS_FIELDS = {"operation", "actor", "selection", "root", "state", "instance_id", "can_manage",
                  "profile_revision", "registration_id", "operation_id_required"}
_ROUTING = ("project_id", "work_type")
_ATTRIBUTED = frozenset(name for name in OPERATIONS if name.startswith("authoring.")) | {"history.restore"}
_HISTORICAL_TOOLS = frozenset({"tools.receipt", "tools.reconcile"})
_CONTROL_AFTER_REVOCATION = frozenset({"workflows.pause", "workflows.cancel"})
# These stay possible for the caller's own run after its project or package is no longer granted.
_HISTORICAL_WORKFLOWS = _CONTROL_AFTER_REVOCATION | {"workflows.get", "workflows.list"}
_OPERATION_ID_OPERATIONS = _CONTROL_AFTER_REVOCATION | {"workflows.start", "workflows.resume", "workflows.complete_step"}
_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_OVERSEER_OPERATIONS = frozenset(name for name in OPERATIONS if name.startswith("overseer."))
_OVERSEER_READS = frozenset("overseer." + name for name in (
    "proposals.get", "proposals.list", "deltas.get", "deltas.list", "coverage.get", "materials.get", "inputs.get",
    "review.get_batch", "applications.get", "applications.list"))
_OVERSEER_MUTATIONS = _OVERSEER_OPERATIONS - _OVERSEER_READS
# Operations whose effect is uncertain when their reply is lost.
_EFFECTS = _OVERSEER_MUTATIONS | {name for name in OPERATIONS if name.startswith(("authoring.", "tools.", "workflows."))} - {
    "tools.receipt", "workflows.get", "workflows.list"} | {
    "history.commit", "history.restore", "changes.scan", "changes.advance_cursor", "lifecycle.recover"}


def local_runtime():
    """Runs package tools as local processes with an empty environment."""
    return LocalProcessRuntime({"python": sys.executable}, env={})


def _refused(message):
    # Only fixed texts: a provider's or transport's own message may hold a URL, a header or a secret.
    return AgenticError(message, code="access_unavailable")


def request_parts(request):
    if (not isinstance(request, dict) or not {"operation", "arguments"} <= set(request)
            or set(request) - {"operation", "arguments", "context"}):
        raise InvalidRequestError("request requires operation, arguments and optional context")
    operation, arguments, context = request["operation"], request["arguments"], request.get("context", {})
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise InvalidRequestError("unknown or installer-only operation")
    if not isinstance(arguments, dict):
        raise InvalidRequestError("arguments must be an object")
    if _OVERRIDES.intersection(arguments) - ({"state"} if operation == "workflows.list" else set()):
        raise InvalidRequestError("actor, selection, paths and runtime configuration are server-derived")
    if "attribution" in arguments and (operation not in _ATTRIBUTED or not isinstance(arguments["attribution"], dict)
                                       or set(arguments["attribution"]) - {"reason", "source_refs"}):
        raise InvalidRequestError("attribution accepts only reason and source_refs")
    try:
        validate_context(context, short_ids=True)
    except DomainError as exc:
        raise InvalidRequestError(exc.message) from None
    return operation, dict(arguments), dict(context)


def _access_payload(result):
    invalid = _refused("Invalid MCP access envelope")
    if not isinstance(result, dict):
        raise invalid
    payload = result.get("structuredContent")
    if payload is None:
        match result.get("content"):
            case [{"type": "text", "text": str(text)}]:
                try:
                    payload = parse_json(text.encode("utf-8"))
                except AgenticError:
                    raise invalid from None
    if not isinstance(payload, dict):
        raise invalid
    if result.get("isError") or payload.get("status") != "ok":
        code = payload["error"].get("code") if isinstance(payload.get("error"), dict) else None
        safe = isinstance(code, str) and _SAFE_CODE.fullmatch(code)
        raise AgenticError("Current native toolkit access was refused", code=code if safe else "access_unavailable")
    if not isinstance(payload.get("data"), dict):
        raise _refused("Invalid MCP access payload")
    return payload["data"]


def _rpc_result(response, identity):
    if (not isinstance(response, dict) or response.get("jsonrpc") != "2.0" or response.get("id") != identity
            or "error" in response or "result" not in response):
        raise _refused("Authenticated MCP request failed")
    return response["result"]


def _routed(selection, context):
    return all(selection.get(field) == value for field, value in context.items())


class NativeClient:
    def __init__(self, registration_path, *, bridge=None):
        self.registration_path = Path(registration_path)
        if not self.registration_path.is_absolute():
            raise InvalidRequestError("--registration must be an explicit absolute path")
        self.bridge = bridge
        self.initialized = self.local_effect_started = False
        self.request_id = 0

    def _call(self, method, params=None):
        self.request_id += 1
        message = {"jsonrpc": "2.0", "id": self.request_id, "method": method, **({} if params is None else {"params": params})}
        return _rpc_result(self.bridge.handle(message), self.request_id)

    def access(self, operation, context):
        """The host's checked answer on what this agent may do now with ``operation``."""
        registration = load_registration(self.registration_path)
        if self.bridge is None:
            self.bridge = ReconnectBridge(self.registration_path)
        if not self.initialized:
            self._call("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "qorqut-agentic-native", "version": "1"}})
            self.bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.initialized = True
        value = _access_payload(self._call("tools/call", {
            "name": "agentic_access", "arguments": {"operation": operation, **context}}))
        if set(value) != _ACCESS_FIELDS:
            raise _refused("Invalid native access binding")
        if (value["operation"] != operation or value["registration_id"] != registration["registration_id"]
                or value["actor"] != {"actor_id": registration["agent_id"], "actor_kind": "agent"}
                or any(type(value[key]) is not bool for key in ("can_manage", "operation_id_required"))
                or type(value["profile_revision"]) is not int or value["profile_revision"] < 1
                or not is_instance_id(value["instance_id"])):
            raise _refused("Native access identity does not match registration")
        if any(not isinstance(value[key], str) or not Path(value[key]).is_absolute() for key in ("root", "state")):
            raise _refused("Invalid native access paths")
        selection = value["selection"]
        if not isinstance(selection, dict) or not isinstance(selection.get("package_ids"), list):
            raise _refused("Native access must supply explicit eligible packages")
        Selection.from_value(selection)
        project, answered = context.get("project_id"), selection.get("project_id")
        # A Project named by its short id is answered with its full one; anything else comes back as it was asked.
        routed = is_internal(answered) if is_public(project) else answered == project
        if not routed or selection.get("work_type") != context.get("work_type"):
            raise _refused("Native routing does not match authorized context")
        if operation in MANAGEMENT_OPERATIONS and not value["can_manage"]:
            raise UnavailableError("Toolkit management is not authorized")
        return value

    @staticmethod
    def _same_binding(first, current):
        for key in ("actor", "root", "state", "instance_id", "registration_id", "operation_id_required"):
            if first[key] != current[key]:
                raise _refused("Native access binding changed during request")

    def execute(self, request):
        self.local_effect_started = False
        operation, arguments, context = request_parts(request)
        if is_public(context.get("project_id")):
            # Runs save the full id, so everything below compares and routes by it.
            context = {**context, "project_id": self.access(operation, context)["selection"]["project_id"]}
        existing_run = operation.startswith("workflows.") and operation != "workflows.start"
        # An existing run and a receipt keep their own saved routing, so the caller's context is not sent for them.
        access = self.access(operation, {} if existing_run or operation in _HISTORICAL_TOOLS else context)
        layer = AgenticLayer.open(access["root"], access["state"], runtimes={"python": local_runtime()},
                                  attribution_source="host_authenticated")
        if layer.instance_id != access["instance_id"]:
            raise AgenticError("Local toolkit instance does not match authenticated access", code="state_mismatch")
        actor, selection = access["actor"], access["selection"]
        if operation == "workflows.list":
            return self._list_runs(layer, arguments, access, context)
        if existing_run:
            run = layer.workflows.get(arguments.get("run_id"))["run"]
            self._own_run(run, actor)
            if not _routed(run["selection"], context):
                raise InvalidRequestError("request context contradicts the workflow's saved context")
            if operation not in _HISTORICAL_WORKFLOWS:
                access = self._eligible_run(layer, run, access, operation, arguments.get("step_id"))
        if operation in _ATTRIBUTED:
            if arguments.get("attribution") is None:
                raise InvalidRequestError("management attribution requires reason and optional source_refs")
            arguments["attribution"] = {**arguments["attribution"], **actor}
        target = attrgetter(".".join(filter(None, OPERATIONS[operation])))(layer)
        parameters = inspect.signature(target).parameters
        if "actor" in parameters:
            arguments["actor"] = actor
        if "selection" in parameters:
            arguments["selection"] = None if operation in _HISTORICAL_TOOLS else selection
        if operation == "catalog.list" and arguments.get("include_unavailable") is True:
            raise InvalidRequestError("native catalog listing cannot include unavailable packages")
        if access["operation_id_required"] and operation in _OPERATION_ID_OPERATIONS:
            check_operation_id(arguments.get("operation_id"))
        self.local_effect_started = operation in _EFFECTS
        result = dispatch(layer, {"operation": operation, "arguments": arguments})
        if operation == "catalog.list":  # The layer reports the issues of the whole tree.
            result["issues"] = [issue for issue in result["issues"] if issue.get("package_id") in selection["package_ids"]]
        return result

    @staticmethod
    def _own_run(run, actor):
        if run["actor"] != actor:
            raise UnavailableError("workflow run is owned by another actor")

    def _eligible_run(self, layer, run, access, operation, step_id):
        """Authorize the run again with the project and work type it was started with."""
        saved = run["selection"]
        current = self.access(operation, {field: saved[field] for field in _ROUTING if saved.get(field) is not None})
        self._same_binding(access, current)
        selection = current["selection"]
        if run["workflow_ref"].split("/", 1)[0] not in selection["package_ids"]:
            raise UnavailableError("the workflow's original package is no longer eligible")
        for step in run["steps"]:
            if step["id"] == step_id and "verifier" in step:
                layer.catalog.read_entry(step["verifier"], selection=selection)
        return current

    def _list_runs(self, layer, arguments, access, context):
        if set(arguments) - {"state", "limit", "offset"}:
            raise InvalidRequestError("unknown workflow list argument")
        state, limit, offset = arguments.get("state"), arguments.get("limit", 100), arguments.get("offset", 0)

        def page(limit, offset):
            return layer.workflows.list(state=state, limit=limit, offset=offset, actor=access["actor"])

        if not context:
            return page(limit, offset)
        found = page(limit, 0)  # Also validates state and limit.
        if type(offset) is not int or offset < 0:
            raise InvalidRequestError("offset must be a nonnegative integer")
        visible, scanned = [], 0
        while True:
            visible += [run for run in found["runs"] if _routed(run["selection"], context)]
            scanned += len(found["runs"])
            if scanned >= found["total"] or not found["runs"]:
                return {"runs": visible[offset:offset + limit], "total": len(visible)}
            found = page(1000, scanned)

    def close(self):
        if self.bridge is not None:
            self.bridge.close()


def _failure(code, message, **details):
    return {"ok": False, "error": {"code": code, "message": message, "details": details}}


def run(registration_path, *, stream, output, bridge=None):
    client = None
    try:
        raw = stream.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise AgenticError("JSON input exceeds the byte limit", code="limit_exceeded")
        request = parse_json(raw)
        client = NativeClient(registration_path, bridge=bridge)
        envelope = {"ok": True, "result": client.execute(request)}
    except AgenticError as exc:
        envelope = {"ok": False, "error": exc.to_dict()}
    except DomainError:
        envelope = _failure("access_unavailable", "Native registration or access is unavailable")
    except Exception:
        envelope = _failure("internal_error", "Native toolkit request failed; inspect history or receipts before retrying",
                            outcome_unknown=bool(client and client.local_effect_started))
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass  # The answer to the operation matters more than the transport's cleanup.
    try:
        data = json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        envelope = _failure("internal_error", "Result is not JSON; inspect receipts before retrying", outcome_unknown=True)
        data = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_OUTPUT_BYTES:
        error = envelope.get("error", {})
        details = {key: value for key, value in error.get("details", {}).items()
                   if key in {"operation_completed", "attempt_recorded", "outcome_unknown"} and type(value) is bool}
        if envelope["ok"]:
            details["operation_completed"] = True
        envelope = _failure(error.get("code", "limit_exceeded"),
                            "Result exceeds the byte limit; inspect history or receipts before retrying",
                            **details, truncated=True, limit=MAX_OUTPUT_BYTES)
        data = json.dumps(envelope).encode("utf-8")
    output.write(data + b"\n")
    return 0 if envelope["ok"] else 1


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InvalidRequestError("Expected --registration with an explicit registration path")


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("--registration", required=True)
    try:
        options = parser.parse_args(argv)
    except InvalidRequestError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}))
        return 1
    return run(options.registration, stream=sys.stdin.buffer, output=sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

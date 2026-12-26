from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from collections.abc import Callable
from typing import Any

from qorqut_system import processes as _processes

from .catalog import Catalog, Entry, Selection, bundle_digest
from .changes import normalize_actor
from .core import LayerContext
from .errors import (InvalidRequestError, NotFoundError, OperationConflictError, RevisionConflictError,
                     RuntimeUnavailableError, StateConflictError, UnavailableError, ValidationFailedError)
from .runtime import ExecutionRequest, ExecutionResult
from .schemas import TOOL_DEFINITION_SCHEMA, validate_instance
from .util import canonical_json, check_operation_id, dumps, ensure, is_ref, json_digest, loads, sha256_hex, unpack


def _process_token():
    return _processes.process_token()


def _runner_alive(token: str | None) -> bool:
    """False only for a process of this host that is known to be gone."""
    return _processes.token_alive(token or "")


def _excerpt(value, limit):  # limit in bytes
    data = value.encode("utf-8", "replace") if isinstance(value, str) else value
    return data[:limit].decode("utf-8", "replace")


def _not_found(invocation_id):
    return NotFoundError(f"no invocation {invocation_id!r}", details={"invocation_id": invocation_id})


def _parse_output(stdout):
    if not stdout.strip():
        raise ValueError("the tool wrote no output; exactly one JSON value is required")
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("the output is not valid UTF-8") from None

    def refuse(constant: str) -> None:
        raise ValueError(f"{constant} is not valid JSON")
    try:
        return json.loads(text, parse_constant=refuse)
    except ValueError as exc:
        raise ValueError(f"the output is not exactly one JSON value: {exc}") from exc


def _checked_result(result, limits):
    if not isinstance(result, ExecutionResult):
        result = ExecutionResult("runtime_error", message="runtime returned an invalid result")
    if not (result.outcome in ("exited", "spawn_failed", "runtime_error", "timeout", "output_overflow")
            and isinstance(result.stdout, bytes) and isinstance(result.stderr, bytes)
            and isinstance(result.stderr_truncated, bool) and isinstance(result.limits, dict)
            and (result.outcome != "exited" or type(result.exit_code) is int)):
        result = ExecutionResult("runtime_error", message="runtime returned an invalid outcome or stream")
    try:
        dumps(result.limits).encode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError):
        result = ExecutionResult("runtime_error", message="runtime returned invalid limits")
    out, err = limits["max_output_bytes"], limits["max_stderr_bytes"]
    if len(result.stdout) > out or len(result.stderr) > err:
        result.outcome = "output_overflow"
        result.stderr_truncated |= len(result.stderr) > err
        result.stdout, result.stderr = result.stdout[:out], result.stderr[:err]
    return result


class Tools:
    def __init__(self, ctx: LayerContext) -> None:
        self.ctx = ctx

    def locate(self, catalog: Catalog, ref: str, selection: Selection) -> Entry:
        ensure(is_ref(ref), "ref must be package-id/entry-id", field="ref")
        entry = catalog.get(ref)
        ensure(entry, f"no valid catalog entry {ref!r}", NotFoundError, ref=ref, issues=catalog.issues_of(ref))
        ensure(entry.kind == "tool", f"{ref} is a {entry.kind}, not a tool", ref=ref)
        return catalog.require_available(entry, selection, "tool ")

    def invoke(self, ref: str, arguments: Any, invocation_id: str, actor: dict[str, str],
               selection: dict[str, Any] | None = None, expected_definition_revision: str | None = None,
               expected_code_revision: str | None = None,
               admit: Callable[[sqlite3.Connection], None] | None = None) -> dict[str, Any]:
        """Run a tool once: the same invocation id always gives the same receipt.

        ``admit`` runs in the transaction that saves the receipt; if it raises, nothing ran and there is no receipt."""
        return {"receipt": self._invoke(ref, arguments, invocation_id, actor, selection, "invoke",
                                        expected_definition_revision, expected_code_revision, admit)}

    def _invoke(self, ref, arguments, invocation_id, actor, selection, purpose, expected_definition=None,
                expected_code=None, admit=None) -> dict[str, Any]:
        ctx = self.ctx
        check_operation_id(invocation_id, "invocation_id")
        actor = normalize_actor(actor)
        chosen = Selection.from_value(selection)
        try:
            fingerprint = json_digest({"ref": ref, "arguments": arguments, "actor": actor,
                                       "expected_definition_revision": expected_definition,
                                       "expected_code_revision": expected_code})
            stdin = canonical_json(arguments).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"arguments must be a JSON value: {exc}", details={"field": "arguments"}) from exc
        existing = self._fetch(invocation_id, actor, chosen)
        if existing is not None:
            return self._replay(existing, fingerprint)
        # A folder of its own for each try: a racing retry must not touch the code this one staged.
        scratch = ctx.store.scratch_dir / "invocations" / f"{sha256_hex(invocation_id.encode())[:24]}-{uuid.uuid4().hex}"
        try:
            with ctx.reading() as catalog:
                entry = self.locate(catalog, ref, chosen)
                definition = entry.definition
                alias, limits = definition["runtime"], definition["limits"]
                runtime = ctx.runtimes.get(alias)
                ensure(runtime is not None, f"no runtime is registered for alias {alias!r}", RuntimeUnavailableError,
                       ref=ref, runtime=alias, registered=sorted(ctx.runtimes))
                problems = validate_instance(arguments, definition["input_schema"])
                ensure(not problems, f"arguments do not match the input schema of {ref}", ValidationFailedError,
                       issues=problems, ref=ref)
                code_revision = self._stage(entry, scratch)
            for kind, expected, actual in (("definition", expected_definition, entry.revision),
                                           ("code", expected_code, code_revision)):
                ensure(expected in (None, actual), f"the {kind} of {ref} changed", RevisionConflictError, ref=ref, kind=kind,
                       expected=expected, actual=actual)
            package = scratch / "package"
            request = ExecutionRequest(
                invocation_id, alias, str(package / definition["code"]), str(package), str(scratch / "work"), stdin,
                float(limits["timeout_seconds"]), int(limits["max_output_bytes"]), int(limits["max_stderr_bytes"]))
            started = ctx.now()
            try:
                with ctx.store.transaction() as conn:
                    if admit is not None:
                        admit(conn)
                    conn.execute(
                        "INSERT INTO invocations(invocation_id, tool_ref, purpose, actor, request_sha256, "
                        "definition_revision, code_revision, status, effect_state, started_at, runner, limits) "
                        "VALUES (?,?,?,?,?,?,?,'in_flight','possible',?,?,?)",
                        (invocation_id, ref, purpose, dumps(actor), fingerprint, entry.revision, code_revision, started,
                         _process_token(), dumps(limits)))
            except sqlite3.IntegrityError:
                return self._replay(self._fetch(invocation_id, actor, chosen), fingerprint)
            ctx.hook("after_receipt_recorded", invocation_id=invocation_id)
            try:
                result = runtime.execute(request)
            except Exception as exc:  # the receipt has to be closed whatever a runtime does
                result = ExecutionResult("runtime_error", message=f"{type(exc).__name__}: {exc}")
            self._finish(invocation_id, _checked_result(result, limits), definition["output_schema"])
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return self._receipt(self._fetch(invocation_id, actor, chosen))

    def _stage(self, entry, scratch):
        """Copy a tool's files, so that what is hashed into the returned code revision is what runs."""
        package = scratch / "package"
        package.mkdir(parents=True, mode=0o700)
        (scratch / "work").mkdir(mode=0o700)
        for item in entry.resources:
            data = self.ctx.tree.read(item.root_path)
            ensure(data is not None and sha256_hex(data) == item.sha256,
                   f"tool file changed while staging: {item.root_path}", StateConflictError, path=item.root_path)
            target = package / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return bundle_digest((item.root_path, item.sha256) for item in entry.resources)

    def _finish(self, invocation_id, result, output_schema):
        status, effect, failure = "failed", "possible", result.outcome
        message = None if result.message is None else str(result.message)[:4096]
        output, issues = None, []
        if failure == "spawn_failed":
            effect = "not_started"
        elif failure == "timeout":
            message = message or "the tool exceeded its time limit and was terminated"
        elif failure == "output_overflow":
            message = message or "the tool wrote more output than its limit and was terminated"
        elif failure == "exited" and result.exit_code != 0:
            failure = "nonzero_exit"
            message = message or f"the tool exited with status {result.exit_code}"
        elif failure == "exited":
            try:
                try:
                    value = _parse_output(result.stdout)
                except ValueError as exc:
                    failure, message = "invalid_output", str(exc)
                else:
                    if found := validate_instance(value, output_schema):
                        issues = [_excerpt(issue, 1024) for issue in found]
                        failure, message = "output_schema_violation", "the output does not match the output schema"
                    else:
                        output = dumps(value)
                        output.encode("utf-8")  # as SQLite will
                        status, effect, failure = "succeeded", "completed", None
            except Exception as exc:  # output may be too deep or too odd to handle, but the tool did run
                failure, output, issues = "invalid_output", None, []
                message = f"tool output could not be processed ({type(exc).__name__}): {_excerpt(str(exc), 1024)}"
        shows_output = failure in ("output_overflow", "nonzero_exit", "invalid_output", "output_schema_violation")
        diagnostics = {
            "stderr": _excerpt(result.stderr, 8192), "stderr_truncated": result.stderr_truncated or len(result.stderr) > 8192,
            "stdout_excerpt": _excerpt(result.stdout, 1024) if shows_output else None,
            "message": None if message is None else _excerpt(message, 4096), "issues": issues}
        with self.ctx.store.transaction() as conn:
            conn.execute("UPDATE invocations SET status = ?, failure_code = ?, effect_state = ?, ended_at = ?, exit_code = ?, "
                         "output = ?, diagnostics = ?, limits = COALESCE(?, limits) "
                         "WHERE invocation_id = ? AND status = 'in_flight'",
                         (status, failure, effect, self.ctx.now(), result.exit_code, output, dumps(diagnostics),
                          dumps(result.limits) if result.limits else None, invocation_id))

    @staticmethod
    def _row(conn, invocation_id):
        return conn.execute("SELECT * FROM invocations WHERE invocation_id = ?", (invocation_id,)).fetchone()

    def recorded(self, conn: sqlite3.Connection, invocation_id: str) -> dict[str, Any] | None:
        """The receipt as stored, without settling one whose process is gone."""
        row = self._row(conn, invocation_id)
        return None if row is None else self._receipt(row)

    def _fetch(self, invocation_id, actor=None, selection=None):
        """Settles the invocation as ``indeterminate`` first when its process is known to be gone."""
        with self.ctx.store.reader() as conn:
            row = self._row(conn, invocation_id)
        if row is None:
            return None
        ensure(actor is None or normalize_actor(actor) == loads(row["actor"]), "invocation is owned by another actor",
               UnavailableError)
        ensure(Selection.from_value(selection).enables(row["tool_ref"].split("/", 1)[0]),
               "invocation package is not allowed by this selection", UnavailableError)
        if row["status"] != "in_flight" or _runner_alive(row["runner"]):
            return row
        with self.ctx.store.transaction() as conn:
            conn.execute("UPDATE invocations SET status = 'indeterminate', effect_state = 'unknown', ended_at = ? "
                         "WHERE invocation_id = ? AND status = 'in_flight'", (self.ctx.now(), invocation_id))
            return self._row(conn, invocation_id)

    def _replay(self, row, fingerprint):
        ensure(row["request_sha256"] == fingerprint,
               f"invocation ID {row['invocation_id']!r} was already used for a different request", OperationConflictError,
               invocation_id=row["invocation_id"], tool_ref=row["tool_ref"])
        return self._receipt(row, replayed=True)

    @staticmethod
    def _receipt(row, replayed=False):
        return {**unpack(row, "actor", "output", "diagnostics", "limits", "reconciliation", names=(
            "invocation_id", "tool_ref", "purpose", "actor", "status", "failure_code", "effect_state",
            "definition_revision", "code_revision", "started_at", "ended_at", "exit_code", "output", "diagnostics",
            "limits", "reconciliation")), "replayed": replayed}

    def receipt(self, invocation_id: str, *, actor=None, selection=None) -> dict[str, Any]:
        check_operation_id(invocation_id, "invocation_id")
        actor = None if actor is None else normalize_actor(actor)
        row = self._fetch(invocation_id, actor, Selection.from_value(selection))
        if row is None:
            raise _not_found(invocation_id)
        return {"receipt": self._receipt(row)}

    def reconcile(self, invocation_id: str, resolution: str, note: str, actor: dict[str, str], *,
                  selection=None) -> dict[str, Any]:
        check_operation_id(invocation_id, "invocation_id")
        actor = normalize_actor(actor)
        effects = {"effect_confirmed": "completed", "no_effect_confirmed": "not_started"}
        ensure(resolution in list(effects), f"resolution must be one of {list(effects)}")
        ensure(isinstance(note, str) and note.strip(), "note must say how the outcome was established")
        row = self._fetch(invocation_id, actor, selection)
        if row is None:
            raise _not_found(invocation_id)
        ensure(row["status"] in ("indeterminate", "in_flight"),
               f"invocation {invocation_id!r} is {row['status']}; only indeterminate calls are reconciled",
               StateConflictError, status=row["status"])
        now = self.ctx.now()
        with self.ctx.store.transaction() as conn:
            changed = conn.execute(
                "UPDATE invocations SET status = 'reconciled', effect_state = ?, reconciliation = ?, "
                "ended_at = COALESCE(ended_at, ?) WHERE invocation_id = ? AND status IN ('indeterminate', 'in_flight')",
                (effects[resolution], dumps({"resolution": resolution, "note": note, "actor": actor, "at": now}), now,
                 invocation_id)).rowcount
        ensure(changed, f"invocation {invocation_id!r} changed state while reconciling", StateConflictError)
        return self.receipt(invocation_id, actor=actor, selection=selection)

    def test(self, ref: str, actor: dict[str, str], cases: list[dict[str, Any]] | None = None,
             selection: dict[str, Any] | None = None) -> dict[str, Any]:
        actor = normalize_actor(actor)
        chosen = Selection.from_value(selection)
        with self.ctx.reading() as catalog:
            entry = self.locate(catalog, ref, chosen)
        cases = entry.definition.get("tests", []) if cases is None else cases
        ensure(isinstance(cases, list), "cases must be a list")
        ensure(cases, f"{ref} has no test cases; define tests in the definition or pass cases", ValidationFailedError,
               ref=ref, issues=["no test cases"])
        issues = validate_instance(cases, TOOL_DEFINITION_SCHEMA["properties"]["tests"])
        ensure(not issues, "invalid tool test cases", issues=issues)
        batch = uuid.uuid4().hex[:12]
        outcomes = []
        for index, case in enumerate(cases):
            expected, invocation_id = case["expect"], f"test-{batch}-{index}"
            try:
                receipt = self._invoke(ref, case["input"], invocation_id, actor, chosen, "test")
                actual = {"status": "succeeded" if receipt["status"] == "succeeded" else "failed",
                          "output": receipt["output"], "failure_code": receipt["failure_code"]}
            except ValidationFailedError as exc:
                invocation_id = None
                actual = {"status": "rejected", "error_code": exc.code, "issues": exc.details.get("issues", [])}
            outcomes.append({"name": case["name"],
                             "passed": all(actual.get(key) == value for key, value in expected.items()),
                             "expected": expected, "actual": actual, "invocation_id": invocation_id})
        return {"ref": ref, "definition_revision": entry.revision, "code_revision": entry.code_revision,
                "passed": all(item["passed"] for item in outcomes), "cases": outcomes}

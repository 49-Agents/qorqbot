"""Synthetic installed-wheel rehearsal. Run with prepared/venv/bin/python -I -B.

All inputs/outputs belong to the supplied scratch root. Real host/module/MCP
handlers run in-process through ASGI. No socket listener, provider, service
lifetime, native model or product agent starts.
"""
import argparse
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from unittest.mock import patch

from starlette.testclient import TestClient
from qorqut_operations.contracts import Principal
from qorqut.agentic import client as native
from qorqut.agentic.installation import open_installation
from qorqut.agentic.support import digest
from qorqut.bootstrap import preparation, skill_refresh
from qorqut.bootstrap.initialize import initialize, load_prepared
from qorqut.bootstrap.mcp_reconnect import ReconnectBridge
from qorqut.bootstrap.bridge_binding import BridgeBinding as ProcessBinding
from qorqut.extensions import installed_selection
from qorqut.instance_paths import InstancePaths
from qorqut.service.runtime import build_runtime
from qorqut.service.web import create_app
from qorqut.transport.auth import Authentication

VERSIONS = {"claude-code": "2.1.263 (Claude Code)", "codex": "codex-cli 0.170.0"}

# Run by the rehearsal's own installed-helper stand-in, with the access record as its first argument.
_FIXTURE_CLIENT = """import json,sys
from pathlib import Path
from qorqut.agentic import client
access=json.loads(Path(sys.argv[1]).read_text())
class Bridge:
 def handle(self,message):
  method=message['method']
  if method.startswith('notifications/'): return None
  if method=='initialize': result={'protocolVersion':'2025-03-26'}
  else:
   args=message['params']['arguments']
   assert args=={'operation':'tools.invoke'}
   result={'isError':False,'content':[{'type':'text','text':json.dumps({'status':'ok','data':access})}]}
  return {'jsonrpc':'2.0','id':message['id'],'result':result}
 def close(self): pass
client.ReconnectBridge=lambda path:Bridge()
raise SystemExit(client.main(sys.argv[3:]))
"""
_SKILL = "packages/imported-host-builtins/native/app/qorqut/agents/skills/cleanup/SKILL.md"
_ASSETS = "packages/imported-host-builtins/native/app/qorqut/agentic/assets/"


def check(value, message):
    if not value:
        raise AssertionError(message)
    return value


def edited(layer, path, body, actor):
    return layer.authoring.apply({"actor_id": actor, "actor_kind": "agent", "reason": "Synthetic explicit owner instruction"},
        [{"op": "edit", "path": path, "expected_sha256": digest((layer.root / path).read_bytes()), "content": body}])


class OpenClient:
    """So a bridge cannot close the shared test client's ASGI lifespan."""

    def __init__(self, client):
        self.client = client

    def stream(self, *args, **kwargs):
        return self.client.stream(*args, **kwargs)

    def close(self):
        pass


def _bridge(registration, client):
    return ReconnectBridge(registration, client=OpenClient(client))


def call(client, registration, operation, arguments=None, context=None):
    request = {"operation": operation, "arguments": arguments or {}}
    if context is not None:
        request["context"] = context
    output = io.BytesIO()
    code = native.run(registration, stream=io.BytesIO(json.dumps(request).encode()), output=output,
                      bridge=_bridge(registration, client))
    value = json.loads(output.getvalue())
    check(code == (0 if value["ok"] else 1), value)
    return value


def _interpreter():
    return {"interpreter": sys.executable, "interpreter_validator": lambda p: Path(p).is_file()}


def _prepare(runtime, agent):
    return preparation.prepare_agent(runtime.resolver, agent, endpoint="http://testserver", versions=VERSIONS,
                                     **_interpreter())


def _private_token(root, agent):
    token = root / (agent.id + ".token")
    token.write_text("synthetic-rehearsal-token-not-a-live-credential")
    token.chmod(0o600)


def _run_executable(path, request, scratch, timeout):
    return subprocess.run([str(path)], input=json.dumps(request), text=True, capture_output=True, timeout=timeout,
                          cwd=scratch, env={"PATH": os.defpath, "TMPDIR": str(scratch), "PYTHONDONTWRITEBYTECODE": "1"})


def _executable(path, data):
    path.write_bytes(data)
    path.chmod(0o700)
    return path


def _notices(runtime):
    with runtime.database.read() as uow:
        return uow.connection.execute("SELECT count(*) FROM inbox_events WHERE source_type='agentic_changes'").fetchone()[0]


def _close(runtime):
    runtime.domains.shared_context.close()
    runtime.database.close()


def _resolution(runtime, manager, evidence):
    seconds, resolved = [], []
    for _ in range(2):
        began = time.perf_counter()
        resolved.append(runtime.resolver.resolve_agent_config(manager).to_dict())
        seconds.append(time.perf_counter() - began)
    before, repeated = resolved
    check(before["effective_config_id"] == repeated["effective_config_id"], "Unchanged resolution changed identity")
    evidence["context_resolution_seconds"] = {"first": round(seconds[0], 4), "subsequent": round(seconds[1], 4)}
    check(max(seconds) < 15, "Context resolution exceeds the existing native request budget")
    check(before["mandatory_context"]["rendered"].count("## Agentic Toolkit") == 1, "Duplicate toolkit context")
    return before


def _guidance(runtime, layer, paths, manager, before, token_root):
    def append(rule):
        edited(layer, _SKILL, (layer.root / _SKILL).read_text() + rule, manager.id)

    def resolve():
        return runtime.resolver.resolve_agent_config(manager)

    append("\nSynthetic new direct rule.\n")
    check(resolve().to_dict()["effective_config_id"] != before["effective_config_id"],
          "Saved skill not reflected in next resolution")
    token_root.mkdir(mode=0o700)
    _private_token(token_root, manager)
    prepared = _prepare(runtime, manager)
    workspace, registration_id = Path(prepared["workspace"]), prepared["registration_id"]
    from qorqut.bootstrap.email_guidance import home as email_home
    guide = email_home(paths, agentic_view=runtime.agentic_view)
    check(guide == paths.agentic_root / "packages/imported-email-management/guidance/email",
          "Incorrect canonical email pointer")
    append("\nSynthetic refresh rule.\n")
    check(skill_refresh.refresh(runtime.resolver, manager, resolve(), registration_id, "codex"), "Skill refresh did not run")
    check(b"Synthetic refresh rule." in (workspace / ".agents/skills/qorqut-cleanup/SKILL.md").read_bytes(),
          "Skill refresh lost current body")
    edited(layer, _ASSETS + "inbox-session-note.md", "Current synthetic session note.", manager.id)
    note = runtime.resolver.bootstrap(manager, registration_id=registration_id, session_id="synthetic-session",
                                      event="prompt", runtime="codex")
    check(note.get("inbox_session_note") == "Current synthetic session note.", "Stale bootstrap session note")
    edited(layer, _ASSETS + "software-ownership.md", "Current synthetic software ownership rule.", manager.id)
    drift = resolve()
    check("native_guidance_changed" in drift.data["preparation"]["projection_drift"], "No explicit orientation drift")
    check(not skill_refresh.refresh(runtime.resolver, manager, drift, registration_id, "codex"),
          "Orientation silently refreshed")
    _prepare(runtime, manager)
    check(b"Current synthetic software ownership rule." in (workspace / "AGENTS.md").read_bytes(),
          "Explicit reprepare failed")
    return prepared


def _configured_launcher(runtime, scratch, transport, worker, registration, ready, evidence):
    authority = native.NativeClient(registration, bridge=_bridge(registration, transport))
    access = authority.access("tools.invoke", {})
    authority.close()
    access_path, runner = scratch / "fixture-access.json", scratch / "fixture-client.py"
    access_path.write_text(json.dumps(access))
    runner.write_text(_FIXTURE_CLIENT)
    command = shlex.join([sys.executable, '-I', '-B', str(runner), str(access_path)])
    helper = _executable(scratch / "fixture-agent-helper", f'#!/bin/sh\nexec {command} "$@"\n'.encode())
    with patch("qorqut.installation.helper_launcher", return_value=str(helper)):
        projection = preparation.build_projection(runtime.resolver, runtime.resolver.resolve_agent_config(worker),
            registration_id=ready["registration_id"], endpoint="http://testserver", **_interpreter())
    launcher = _executable(scratch / "fixture-agentic", projection.files['.qorqut/agentic'])
    child = _run_executable(launcher, {"operation": "tools.invoke", "arguments": {
        "ref": "synthetic-tools/echo", "arguments": {"launcher": True}, "invocation_id": "launcher-echo"}}, scratch, 30)
    check(child.returncode == 0 and json.loads(child.stdout)['result']['receipt']['output']['echo'] == {'launcher': True},
          child.stdout + child.stderr)
    evidence['configured_launcher'] = {'installed_client': True, 'fixture_transport': True, 'http_roundtrip': False,
                                       'invocation_id': 'launcher-echo'}


def _package_files():
    def entry(key, kind, path, description, when="Synthetic check"):
        return {"id": key, "kind": kind, "path": path, "description": description, "when_to_use": when}

    skill = "skills/rehearsal/SKILL.md"
    authored = {"schema_version": 1, "id": "synthetic-tools", "name": "Synthetic tools", "description": "Isolated rehearsal",
                "entries": [entry("echo", "tool", "echo.json", "Echo"), entry("flow", "workflow", "flow.json", "Progress"),
                            entry("new-skill", "skill", skill, "New procedure")]}
    return {
        "agentic.yaml": json.dumps(authored),
        skill: "---\nname: rehearsal\ndescription: Synthetic newly authored procedure.\n---\nFollow the synthetic check.\n",
        "echo.json": json.dumps({"schema_version": 1, "runtime": "python", "code": "echo.py",
                                 "input_schema": {"type": "object"}, "output_schema": {"type": "object"}}),
        "echo.py": "import json,sys,os\nv=json.load(sys.stdin)\nprint(json.dumps({'echo':v,'secret':os.environ.get('SYNTHETIC_SECRET')}))\n",
        "flow.json": json.dumps({"schema_version": 1, "id": "flow", "description": "Synthetic workflow", "steps": [
            {"id": "one", "instructions": "Synthetic first step"},
            {"id": "two", "instructions": "Synthetic second step", "depends_on": ["one"]}]})}


def _native(runtime, layer, scratch, transport, manager, registration, worker, ready, evidence):
    worker_registration = Path(ready["workspace"]) / ".qorqut/registration.json"
    check(transport.post("/mcp", json={}).status_code == 401, "Unauthenticated MCP accepted")

    def manage(operation, arguments=None):
        return call(transport, registration, operation, arguments)

    def work(operation, arguments):
        return call(transport, worker_registration, operation, arguments)

    catalog = manage("catalog.list")
    check(catalog["ok"], catalog)
    files = _package_files()
    change = {"attribution": {"reason": "Synthetic explicit owner request", "source_refs": ["owner:synthetic"]},
              "changes": [{"op": "create", "path": "packages/synthetic-tools/" + path, "content": text}
                          for path, text in files.items()]}
    check(not work("authoring.apply", change)["ok"], "Worker gained management")
    mutation = manage("authoring.apply", change)
    from qorqut_agentic.errors import AgenticError
    check(mutation["ok"] and mutation["result"]["change"]["attribution"]["actor_id"] == manager.id, mutation)
    discovered = work("catalog.read_entry", {"ref": "synthetic-tools/new-skill"})
    check(discovered["ok"], "New procedural skill not visible on the next read")
    check(not manage("catalog.list", {"root": "/forged"})["ok"], "Root override accepted")
    try:
        layer.tools.invoke("synthetic-tools/echo", {}, "host-runtime-refused", {"actor_id": manager.id, "actor_kind": "agent"})
    except AgenticError as error:
        check(error.code == "runtime_unavailable", error)
    else:
        raise AssertionError("Host registered a privileged runtime")
    invoke = work("tools.invoke", {"ref": "synthetic-tools/echo", "arguments": {"test": True},
                                   "invocation_id": "synthetic-invoke"})
    check(invoke["ok"] and invoke["result"]["receipt"]["output"] == {"echo": {"test": True}, "secret": None}, invoke)
    tested = work("tools.test", {"ref": "synthetic-tools/echo", "cases": [{
        "name": "echo", "input": {"x": 1},
        "expect": {"status": "succeeded", "output": {"echo": {"x": 1}, "secret": None}}}]})
    check(tested["ok"] and tested["result"]["passed"], tested)
    _configured_launcher(runtime, scratch, transport, worker, worker_registration, ready, evidence)
    flow = work("workflows.start", {"ref": "synthetic-tools/flow", "operation_id": "synthetic-flow"})
    check(flow["ok"], flow)
    run_id = flow["result"]["run"]["run_id"]

    def complete(step):
        return work("workflows.complete_step", {"run_id": run_id, "step_id": step, "operation_id": "step-" + step})

    progress = complete("one")
    check(progress["ok"], progress)
    layer.authoring.apply({"actor_id": manager.id, "actor_kind": "agent", "reason": "Synthetic revoke"},
        [{"op": "delete", "path": "packages/synthetic-tools/" + path,
          "expected_sha256": digest((layer.root / "packages/synthetic-tools" / path).read_bytes())} for path in files])
    reopened = work("workflows.get", {"run_id": run_id})
    check(reopened["ok"] and reopened["result"]["run"]["steps"][0]["state"] == "completed", reopened)
    check(not complete("two")["ok"], "Revoked package still executed")
    evidence["native"] = {"authenticated_catalog": True, "authoring_identity": manager.id, "worker_management_denied": True,
        "tool_invocation": invoke["result"]["receipt"]["invocation_id"], "tool_test": tested["result"],
        "saved_run": run_id, "reopened_after_revocation": True, "revoked_execution_denied": True}


def run(prepared, scratch):
    check(sys.flags.isolated and not os.environ.get("PYTHONPATH"), "Use Python -I without source PYTHONPATH")
    check(Path(sys.prefix).resolve() == prepared / "venv", "Use the prepared host interpreter")
    scratch.mkdir(parents=True, exist_ok=False)
    config = {"extensions": [
        {"factory": "qorqut_paper.extension:create",
         "config": {"command": str(scratch / "absent-paper-command"), "token_root": str(scratch / "paper-tokens")}},
        {"factory": "qorqut_fastmail.extension:create",
         "config": {"engine_url": "http://127.0.0.1:9", "admin_token_file": str(scratch / "absent-engine-token")}}]}
    selection_file = scratch / "extensions.json"
    selection_file.write_text(json.dumps(config))
    started = time.monotonic()
    receipt = initialize(prepared, scratch / "instance", owner_name="Synthetic Owner", extensions_config=selection_file)
    (scratch / "initialization.json").write_text(json.dumps(receipt, indent=2))
    _, _, components = load_prepared(prepared)
    paths = InstancePaths(scratch / "instance", components)
    selection = installed_selection(config)

    def build(extensions):
        return build_runtime(prepared / "src", paths=paths, extensions=extensions)

    runtime = build(selection)
    layer = runtime.agentic_layer
    manager = Principal(receipt["agents"]["ordubashy"], "agent")
    evidence = {"transport": "in-process ASGI with real MCP authentication/registration and descriptor",
                "initialization_seconds": round(time.monotonic() - started, 3), "instance_id": layer.instance_id,
                "selected_extensions": list(selection.ids), "catalog_valid": layer.catalog.validate()["valid"]}
    check(evidence["catalog_valid"], "Invalid initialized catalog")
    check(layer.catalog.read_entry("agentic-management/bootstrap"), "Missing bootstrap")
    check(layer.catalog.read_entry("agentic-management/manage"), "Missing management skill")
    inventory = json.loads((paths.instance_root / "config/agentic-layer.json").read_text())["inventory"]
    check(all(s.get("provenance_kind") == "committed_export" and s["clean"] is None for s in inventory["sources"]),
          "Export provenance lost")
    evidence["inventory"] = inventory["coverage"]
    evidence["module_runtime_registry"] = "No host execution adapter registered; native client owns LocalProcessRuntime"
    binding = lambda registration: ProcessBinding(registration, ancestor=lambda runtime: None)
    with runtime.owned_preparation(), patch.dict(os.environ, {"SYNTHETIC_SECRET": "not inherited by tools"}), \
            patch("qorqut.installation.helper_launcher", return_value=None), \
            patch.object(preparation, "checkpoint_protocols", return_value={"claude-code": 0, "codex": 0}), \
            patch("qorqut.bootstrap.bridge_binding.BridgeBinding", side_effect=binding):
        from qorqut_agentic import util as agentic_util
        evidence["yaml_loader"] = agentic_util._StrictLoader.__mro__[1].__name__
        before = _resolution(runtime, manager, evidence)
        token_root = scratch / "paper-tokens"
        prepared_manager = _guidance(runtime, layer, paths, manager, before, token_root)
        workspace = Path(prepared_manager["workspace"])
        registration = workspace / ".qorqut/registration.json"
        # There is no create operation for sessions, only the internal path.
        from qorqut.agents.internal_create import ensure_agent
        session_id = ensure_agent(runtime, name="synthetic-session", display_name="Synthetic Session",
            role=receipt["role_pins"]["session"], assignment_brief="Synthetic verification only", agent_runtime="codex",
            plugins=[], scope={"kind": "ecosystem", "global_capabilities": ["read_global_context"]})
        check(session_id, "The synthetic session was not created")
        worker = Principal(session_id, "agent")
        _private_token(token_root, worker)
        ready = _prepare(runtime, worker)
        runtime.freeze_registry()
        authentication = Authentication(runtime.database, paths, bootstrap_token="synthetic" + "x" * 40, signing_key=b"z" * 48)
        web = create_app(runtime, origins=["http://testserver"], manage_lifecycle=False, authentication=authentication)
        with TestClient(web) as transport:
            _native(runtime, layer, scratch, transport, manager, registration, worker, ready, evidence)
        # A malformed override fails before transport, so the real default launcher contacts no server.
        launcher = _run_executable(workspace / ".qorqut/agentic",
                                   {"operation": "catalog.list", "arguments": {"root": "/forged"}}, scratch, 20)
        check(launcher.returncode == 1 and json.loads(launcher.stdout)["error"]["code"] == "invalid_request",
              launcher.stdout + launcher.stderr)
        evidence["launcher"] = {"default_installed_python": True, "override_refused_before_transport": True,
                                "http_roundtrip": False}

        def reconcile():
            runtime.inbox_nudges._run_hook()
            return _notices(runtime)

        count = reconcile()
        edited(layer, _ASSETS + "inbox-session-note.md", "Known manager edit for notice.", manager.id)
        check(reconcile() == count + 1, "Known edit notice missing/duplicated")
        (layer.root / "external-rehearsal.md").write_text("Synthetic external edit")
        check(reconcile() == count + 2, "External notice missing/duplicated")
        check(reconcile() == count + 2, "Repeated reconcile duplicated notices")
        check(layer.changes.list()["changes"][-1]["attribution"]["actor_id"] == "external/unknown",
              "Invented external attribution")
        evidence["notices"] = {"known": 1, "external": 1, "repeat_duplicates": 0}
        check(open_installation(paths, selection.ids)[0].instance_id == layer.instance_id, "Legitimate edits refused")
        from qorqut.operations_history.catalog import catalog as history_catalog
        from qorqut_operations.history_exports import TECHNICAL_EXCLUDED
        history = history_catalog(selection.history())
        check(history.classifications["agentic_inbox_cursor"][1].kind == TECHNICAL_EXCLUDED,
              "Technical cursor leaked into public history")
    _close(runtime)
    runtime = build(selection)
    with runtime.owned_preparation():
        runtime.inbox_nudges._run_hook()
        check(_notices(runtime) == count + 2, "Reopen duplicated inbox notices")
    evidence["notices"]["reopen_duplicates"] = 0
    _close(runtime)
    record_path = paths.instance_root / "config/agentic-layer.json"
    record_bytes = record_path.read_bytes()
    disabled = build(installed_selection(
        {"extensions": [item for item in config["extensions"] if "fastmail" not in item["factory"]]}))
    check("imported-fastmail-metadata" not in disabled.agentic_view.selection({})["package_ids"], "Trusted deactivation failed")
    check(not disabled.registry.known("fastmail_send"), "Disabled native Fastmail operation survived")
    _close(disabled)
    enabled = build(selection)
    check("imported-fastmail-metadata" in enabled.agentic_view.selection({})["package_ids"], "Trusted reactivation failed")
    _close(enabled)
    check(record_path.read_bytes() == record_bytes, "Activation rewrote the host binding")
    evidence["trusted_activation"] = "Fastmail disabled and re-enabled with unchanged record and Operations schema"
    evidence["seconds"] = round(time.monotonic() - started, 3)
    (scratch / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    args = parser.parse_args()
    run(args.prepared.resolve(), args.scratch.absolute())

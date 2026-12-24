"""Drive one scenario through the real MCP path, offline, and record what happened as a trace.

The path is the one the model takes: ``MCPTransport._single_result`` dispatches the tool with the role's real
permissions, ``mcp_presentation.finalize`` strips the transport envelope and ``mcp_presentation.serialize`` writes the
compact wire the model would see. That wire is parsed back and is the only place the next step's placeholders read
from, so what the model saw is what the next step gets.

Offline: the runtime is built with ``NO_EXTENSIONS`` and every external provider is a fake installed after
``build_runtime``. Outside the fake provider map, any network or process attempt during a step raises and the run fails
with the named ``offline`` reason.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from qorqut_operations.contracts import Principal

from qorqut.transport.auth import AuthenticatedPrincipal

TESTS = Path(__file__).resolve().parents[1]
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

try:
    from .fakes import FakeProviders
    from .scenario import Unresolved, resolve
except ImportError:  # run.py imports this module as a script, with the replay folder itself on the path
    from fakes import FakeProviders
    from scenario import Unresolved, resolve

REPOSITORY = Path(__file__).resolve().parents[4]
MAX_OUTPUT_BYTES = 400_000


class Offline(Exception):
    """A network or process attempt from inside a scenario step."""


class DriverUnavailable(Exception):
    """This checkout cannot host a seeded installation (no Git checkout, or the export templates are missing)."""


class _Guard:
    """Refuse the live world while a scenario runs: outbound connections, name lookups and child processes.

    ``socket.socket`` itself stays as it is: ``asyncio`` builds a fresh event loop for each call and its self-pipe is a
    socket pair, so only ``connect``, ``connect_ex``, ``create_connection`` and ``getaddrinfo`` are refused.
    """

    def __init__(self):
        self.attempts = []
        self._saved = []

    def _refuse(self, what, *args, **kwargs):
        self.attempts.append(what)
        raise Offline(what)

    def __enter__(self):
        targets = [(socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "create_connection"),
                   (socket, "getaddrinfo"), (subprocess, "run"), (subprocess, "Popen"), (subprocess, "call"),
                   (subprocess, "check_output")]
        for owner, name in targets:
            saved = getattr(owner, name)
            self._saved.append((owner, name, saved))
            setattr(owner, name, lambda *args, _owner=owner, _name=name, **kwargs: self._refuse(
                f"{getattr(_owner, '__name__', _owner)}.{_name}", *args, **kwargs))
        return self

    def __exit__(self, *exc):
        for owner, name, saved in self._saved:
            setattr(owner, name, saved)
        self._saved.clear()
        return False


LOST_RECEIPT = ("provider_unavailable", "Calendar provider did not respond. Read current state before retrying a "
                                       "change with the same request key.")


class FakeCalendar:
    """A calendar provider whose answers are given per adapter method; every call is recorded as an external effect.

    ``answers`` maps a method name to a callable returning its result. ``lost`` names the methods whose call is
    recorded and then answered with the error the real adapter raises when the provider's outcome is unknown:
    ``qorqut-code/app/qorqut/calendar/providers.py:82`` raises ``DomainError("provider_unavailable", "Calendar
    provider did not respond. Read current state before retrying a change with the same request key.")``. Installed
    the way the runtime's provider map is built: ``runtime.calendar.providers`` gains the ``fake`` name, and a
    connection is configured with that provider.
    """

    answers = {}
    calls = []
    lost = set()

    def __init__(self, identity, config, *, transport=None):
        self.identity, self.config = identity, config

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _answer(self, method, *args):
        FakeCalendar.calls.append({"provider": "fake", "connection_id": self.identity, "method": method,
                                   "arguments": [arg for arg in args]})
        if method in FakeCalendar.lost:
            from qorqut_operations.contracts import DomainError
            code, message = LOST_RECEIPT
            raise DomainError(code, message)
        answer = FakeCalendar.answers.get(method)
        if answer is None:
            from qorqut_operations.contracts import DomainError
            raise DomainError("provider_unavailable", f"The fake calendar has no answer for {method}")
        return answer(*args)

    def calendars(self):
        return self._answer("calendars")

    def events(self, arguments):
        return self._answer("events", arguments)

    def get(self, calendar_id, event_id):
        return self._answer("get", calendar_id, event_id)

    def mutate(self, operation, arguments):
        return self._answer("mutate", operation, arguments)

    def find_created(self, calendar_id, request_key):
        return self._answer("find_created", calendar_id, request_key)

    def create(self, calendar_id, fields, **kwargs):
        return self._answer("create", calendar_id, fields)

    def update(self, calendar_id, event_id, fields, **kwargs):
        return self._answer("update", calendar_id, event_id, fields)

    def delete(self, calendar_id, event_id, **kwargs):
        return self._answer("delete", calendar_id, event_id)


def reset_fakes():
    FakeCalendar.answers = {}
    FakeCalendar.calls = []
    FakeCalendar.lost = set()
    FakeProviders.reset()


@dataclass
class Trace:
    """One scenario run: the context the role saw, each step's compact wire, and every fake provider call."""

    role: str
    steps: list = field(default_factory=list)
    external: list = field(default_factory=list)
    offline: list = field(default_factory=list)
    tool_schemas_bytes: int = 0
    instructions_bytes: int = 0
    tool_schemas: list = field(default_factory=list)
    records: dict = field(default_factory=dict)

    @property
    def tool_visible_names(self):
        return [row["name"] for row in self.tool_schemas]

    def as_dict(self):
        return {"role": self.role, "steps": self.steps, "external": self.external, "offline": self.offline,
                "tool_schemas_bytes": self.tool_schemas_bytes, "instructions_bytes": self.instructions_bytes,
                "tool_schemas": self.tool_schemas, "records": self.records}


def _commit(repository):
    try:
        done = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True)
    except (OSError, subprocess.CalledProcessError):
        raise DriverUnavailable("needs a Git checkout of the repository") from None
    return done.stdout.strip()


def _template_paths(root):
    for directory, name in (("tools", "export-unified.py"), ("docs", "WATCHER.md")):
        if not (root / "qorqut-code" / directory / name).is_file():
            raise DriverUnavailable(f"needs qorqut-code/{directory}/{name} in the repository")
    return root


class Installation:
    """A seeded installation with the real runtime; ``close`` takes it down and removes its files."""

    def __init__(self, root, created, runtime, database):
        self.root, self.created, self.runtime, self.database = root, created, runtime, database

    def close(self):
        import test_extension_runtime as helper
        try:
            helper.stop_runtime(self.runtime)
        finally:
            try:
                self.database.close()
            finally:
                helper.remove_tree(self.root)


def seed(installation, sql):
    """Run ``sql`` (a list of statement, parameters pairs) in one write unit, as a scenario's fake seed."""
    with installation.database.transaction() as uow:
        for statement, parameters in sql:
            uow.connection.execute(statement, parameters)


def before(installation, scenario, outputs, index):
    """Run the ``before`` hooks the scenario holds for step ``index``, in order, as the real owner would."""
    hooks = scenario.before.get(index, ())
    if callable(hooks):
        hooks = (hooks,)
    for hook in hooks:
        hook(installation, outputs)


def calendar_seed(installation, *, role="ordubashy", connection_id="fake", calendar_id="primary"):
    """Make ``role`` able to call the real calendar tools against a fake connection, and return the ids to call them with.

    Grants ``manage_calendar`` on the role's stored profile (the same way the calendar tests grant it), seeds one Global
    done Task the event can link to, and writes ``config/calendar.json`` naming the ``fake`` provider the driver installed.
    ``CalendarOperations`` reads that file as its connection table (``qorqut-code/app/qorqut/calendar/operations.py:191``)
    and refuses it unless the file itself is private, so it is written 0600.
    """
    from qorqut.calendar.operations import CAPABILITY
    from qorqut_operations.application.plans import timestamp
    from qorqut_operations.contracts import new_id
    agent_id = installation.created["agents"].get(role)
    if agent_id is None:
        raise DriverUnavailable(f"the seeded installation has no agent named {role!r}: "
                                f"{sorted(installation.created['agents'])}")
    with installation.database.transaction() as uow:
        row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        data = json.loads(row[0])
        capabilities = data["scope"]["global_capabilities"]
        if CAPABILITY not in capabilities:
            capabilities.append(CAPABILITY)
        uow.connection.execute("UPDATE agent_profiles SET profile_json=? WHERE agent_id=?",
                               (json.dumps(data), agent_id))
        task_id = new_id()
        now = timestamp()
        uow.connection.execute(
            "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(NULL,?,?,?,?,?,?)",
            (task_id, "Event task", "done", installation.created["owner_principal_id"], now, now))
    directory = installation.runtime.workspace / "config"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "calendar.json"
    path.write_text(json.dumps({"connections": {connection_id: {"provider": "fake"}}}))
    path.chmod(0o600)
    return {"task_id": task_id, "connection_id": connection_id, "calendar_id": calendar_id}


def start():
    """Build the seeded installation; raises ``DriverUnavailable`` when this checkout cannot host one."""
    _template_paths(REPOSITORY)
    commit = _commit(REPOSITORY)
    from instance_template import seeded_instance
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import NO_EXTENSIONS
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime
    root = Path(tempfile.mkdtemp(prefix="qorqut-replay-")).resolve()
    try:
        paths, created = seeded_instance(root / "instance", root / "export", repository=REPOSITORY, commit=commit)
        database = open_database(paths, host_assembly(ChangeFeed(), NO_EXTENSIONS, tables=recorded(paths.database)))
        try:
            runtime = build_runtime(root / "export", paths=paths, database=database, extensions=NO_EXTENSIONS,
                                    extension_code=False)
        except BaseException:
            database.close()
            raise
    except BaseException:
        import test_extension_runtime as helper
        helper.remove_tree(root)
        raise
    reset_fakes()
    # The selection's provider map is read-only (``extensions._Counting``), so the whole map is replaced: what the
    # selected extensions give plus the fake connection type.
    runtime.calendar.providers = {**runtime.calendar.providers, "fake": FakeCalendar}
    return Installation(root, created, runtime, database)


def actor_for(installation, role):
    """The authenticated agent principal a scenario's ``role`` names; the created installation names its roles."""
    agent_id = installation.created["agents"].get(role)
    if agent_id is None:
        raise DriverUnavailable(f"the seeded installation has no agent named {role!r}: "
                                f"{sorted(installation.created['agents'])}")
    with installation.database.read() as uow:
        row = uow.connection.execute("SELECT display_name FROM principals WHERE id=?", (agent_id,)).fetchone()
    return AuthenticatedPrincipal(Principal(agent_id, "agent", row[0] if row else role))


def _context(runtime, actor, trace):
    """The tool schemas and instructions the role really sees; the metric baseline for context bytes."""
    transport = _transport(runtime)
    tools = transport._discover_tools(actor)
    rows = [{"name": tool.name, "description": tool.description, "inputSchema": tool.inputSchema} for tool in tools]
    trace.tool_schemas = rows
    trace.tool_schemas_bytes = sum(len(json.dumps(row, separators=(",", ":"))) for row in rows)
    config = runtime.resolver.resolve_agent_config(actor.principal, include_preparation=False).data
    trace.instructions_bytes = len(config["mandatory_context"]["rendered"].encode())


_TRANSPORT = {}


def _transport(runtime):
    from qorqut.transport.mcp import MCPTransport
    transport = _TRANSPORT.get(id(runtime))
    if transport is None:
        transport = _TRANSPORT[id(runtime)] = MCPTransport(runtime, None, None)
    return transport


def _call(runtime, actor, tool, arguments):
    """One tool call down the model's path: dispatch with the role's permissions, then the compact wire it sees."""
    from qorqut.transport import mcp_presentation
    transport = _transport(runtime)
    status = runtime.registry.get(tool)
    context = runtime.owned_preparation() if status.effect_kind != "read" else None
    if context is None:
        value = asyncio.run(transport._single_result(tool, arguments, actor=actor))
    else:
        with context:
            value = asyncio.run(transport._single_result(tool, arguments, actor=actor))
    wire = mcp_presentation.finalize(value)
    text = mcp_presentation.serialize(wire)
    return json.loads(text), text


def _effect_kind(runtime, tool):
    """The registered effect kind of ``tool`` (``read`` or a write kind), or ``None`` for an unknown operation."""
    from qorqut_operations.contracts import DomainError
    try:
        return runtime.registry.get(tool).effect_kind
    except DomainError:
        return None


def run(scenario, installation):
    """Run ``scenario`` against a started installation and return its ``Trace``; one step at a time."""
    trace = Trace(role=scenario.role)
    actor = actor_for(installation, scenario.role)
    _context(installation.runtime, actor, trace)
    outputs = []
    FakeCalendar.calls = []
    FakeCalendar.answers = dict(scenario.answers)
    FakeCalendar.lost = set(scenario.lost)
    seed(installation, scenario.seeds)
    named = {"calendar": calendar_seed(installation, role=scenario.role)} if scenario.calendar else {}
    retries = 0
    guard = _Guard()
    for index, step in enumerate(scenario.steps):
        before(installation, scenario, outputs, index)
        try:
            arguments = resolve(step.arguments, outputs, named)
        except Unresolved as missing:
            trace.steps.append({"index": index, "tool": step.tool, "effect_kind": None, "arguments": None,
                                "status": "unresolved", "error_code": "unresolved", "message": str(missing),
                                "compact": None, "bytes": 0})
            retries += 1
            if retries > scenario.retry_bound:
                trace.steps[-1]["error_code"] = "unbounded_retry"
                break
            continue
        if FakeProviders.parse(step.tool) is not None:
            wire = FakeProviders.perform(step.tool, arguments, step=index)
            text = json.dumps(wire)
            trace.steps.append({"index": index, "tool": step.tool, "effect_kind": "external",
                                "arguments": arguments, "status": wire["status"],
                                "error_code": wire.get("error", {}).get("code"),
                                "compact": wire, "bytes": len(text.encode())})
            outputs.append(wire.get("data") if wire.get("data") is not None else wire)
            continue
        effect_kind = _effect_kind(installation.runtime, step.tool)
        if effect_kind != "read" and "idempotency_key" not in _options_of(arguments):
            arguments = _with_key(arguments, f"{scenario.key}-{index}")
        try:
            with guard:
                wire, text = _call(installation.runtime, actor, step.tool, arguments)
        except Offline as refused:
            trace.offline.append(str(refused))
            trace.steps.append({"index": index, "tool": step.tool, "effect_kind": effect_kind,
                                "arguments": arguments, "status": "offline", "error_code": "offline",
                                "message": str(refused), "compact": None, "bytes": 0})
            break
        data = wire.get("data") if isinstance(wire, dict) else None
        trace.steps.append({"index": index, "tool": step.tool, "effect_kind": effect_kind, "arguments": arguments,
                            "status": wire.get("status") if isinstance(wire, dict) else "error",
                            "error_code": wire.get("error", {}).get("code") if isinstance(wire, dict) else None,
                            "compact": wire, "bytes": len(text.encode())})
        outputs.append(data if data is not None else wire)
        if len(text.encode()) > MAX_OUTPUT_BYTES:
            trace.steps[-1]["oversize"] = True
    _observe(installation, scenario, trace)
    trace.external = list(FakeCalendar.calls) + list(FakeProviders.calls)
    trace.offline.extend(guard.attempts)
    return trace


def _observe(installation, scenario, trace):
    """The read-only questions the scenario asks after its steps; their answers are what the checks read."""
    if not scenario.observations:
        return
    with installation.database.read() as uow:
        connection = uow.connection
        for observation in scenario.observations:
            row = connection.execute(observation.sql, tuple(observation.parameters)).fetchone()
            if row is None:
                trace.records[observation.name] = {"state": "absent"}
                continue
            keys = row.keys()
            trace.records[observation.name] = {"state": row["state"] if "state" in keys else "saved",
                                               **{key: row[key] for key in keys if key != "state"}}


def _with_key(arguments, key):
    """The step's arguments with the idempotency key the engine requires of a mutation, at the transport's option path."""
    if not isinstance(arguments, dict):
        return arguments
    return arguments if "idempotency_key" in arguments else {**arguments, "idempotency_key": key}


def _options_of(arguments):
    return arguments if isinstance(arguments, dict) else {}

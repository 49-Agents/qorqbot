"""Which client and model file into the shared Context: the owner's choice, or Automatic (null), following Ordubashy.

Stored in <runtime>/context-filing.json as {"schema_version": 1, "client": str | null, "model": str | null}.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import threading

from qorqut.managed_runtime import models, options, state as layout
from qorqut_context.claude_runner import ClaudeRunner
from qorqut_context.runner import AppServerRunner, RunnerConfig, RunnerError

SETTINGS_FILE = "context-filing.json"
SCHEMA_VERSION = 1
FIELDS = ("client", "model")
LIMIT = 4096
CLAUDE, CODEX = models.CLAUDE, models.CODEX
CLIENTS = (CLAUDE, CODEX)
NAMES = models.NAMES
DEFAULT_MODELS = {CLAUDE: "claude-sonnet-5-6", CODEX: "gpt-6.1-terra"}
SUGGESTIONS = {CLAUDE: ("claude-sonnet-5-6", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"),
               CODEX: ("gpt-6.1-terra", "gpt-6-astra", "gpt-6-luna", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol")}
_write_lock = threading.RLock()


@dataclass(frozen=True)
class Choice:
    client: str | None = None
    model: str | None = None

    def public(self) -> dict:
        return {"client": self.client, "model": self.model}


def settings_file(paths) -> Path:
    return Path(paths.runtime) / SETTINGS_FILE


def read(paths) -> Choice:
    """Never raises: a bad file is Automatic and an invalid field is dropped."""
    if paths is None:
        return Choice()
    value = layout.read_json(settings_file(paths), LIMIT)
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        return Choice()
    found = {}
    for field in FIELDS:
        try:
            found[field] = options._valid(field, value.get(field))
        except options.OptionsError:
            pass
    return Choice(**found)


def write(paths, **changes) -> Choice:
    """None or "" clears a field. Raises ``options.OptionsError`` (nothing written) or ``OSError``."""
    if unknown := sorted(set(changes) - set(FIELDS)):
        raise options.OptionsError("unknown setting: " + ", ".join(str(item)[:30] for item in unknown))
    checked = {field: options._valid(field, value) for field, value in changes.items()}
    path = settings_file(paths)
    with _write_lock:
        merged = {**read(paths).public(), **checked}
        if path.parent.is_symlink():
            raise OSError("the runtime folder cannot be a symlink")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        layout.write_json_private(path, {"schema_version": SCHEMA_VERSION, **merged})
    return Choice(**merged)


def choose(stored, coordinator, ready) -> str:
    """``stored``, else the ready client, ``coordinator`` first; ``ready`` is asked only when it can matter."""
    if stored in CLIENTS:
        return stored
    first = coordinator if coordinator in CLIENTS else CLAUDE
    for client in sorted(CLIENTS, key=lambda name: name != first):
        try:
            if ready(client):
                return client
        except Exception:
            pass
    return first


def model_for(client, stored_model) -> tuple[str, bool]:
    """(model, whether it is the default); a model of the other client is not used."""
    if stored_model and models.fits(client, stored_model):
        return stored_model, False
    return DEFAULT_MODELS[client], True


def selection(paths, coordinator, ready) -> dict:
    chosen = read(paths)
    client = choose(chosen.client, coordinator, ready)
    model, default = model_for(client, chosen.model)
    return {"client": client, "model": model, "automatic": chosen.client is None, "model_default": default}


def coordinator_client(database, paths, ready) -> str | None:
    try:
        from qorqut.management.identity import configured_ordubashy
        from qorqut.native_chat import store
        with database.read() as uow:
            agent_id = configured_ordubashy(uow)
            profile = store.active_profile(uow.connection, agent_id, paths) if agent_id else None
        return options.effective_client(paths, agent_id, profile, ready) if agent_id and profile else None
    except Exception:
        return None


def owner_environment() -> dict:
    """The owner's HOME, client folders, sign-in and session PATH; a None value leaves the variable out."""
    from qorqut import agent_cli_launch
    environment = dict(agent_cli_launch.owner_variables())
    if path := agent_cli_launch.session_path({}):
        environment["PATH"] = path
    return environment


class FollowingRunner:

    def __init__(self, paths, config: RunnerConfig | None = None, *, coordinator=None, ready_function=None,
                 locate=None, launch=None, environment=None):
        from qorqut import agent_cli_launch
        self.paths = paths
        self.config = config or RunnerConfig()
        self._coordinator = coordinator
        self._ready_function = ready_function or options.ready_function
        self._locate = locate or agent_cli_launch.locate
        self._launch = launch or agent_cli_launch.for_executable
        self._environment = environment or owner_environment

    def choice(self) -> tuple[dict, object]:
        ready = self._ready_function()
        coordinator = None if self._coordinator is None else self._coordinator(ready)
        return selection(self.paths, coordinator, ready), ready

    def for_attempt(self):
        chosen, ready = self.choice()
        client, model = chosen["client"], chosen["model"]

        def unusable(problem, remedy):
            return RunnerError(f"Context filing uses {NAMES[client]}, which is not {problem} for Qorqbot. {remedy} under "
                               "Settings > Agents, or choose the other client for Context filing there, then retry.")

        executable = self._locate(client)
        if not executable:
            raise unusable("installed", "Download it")
        try:
            signed_in = bool(ready(client))
        except Exception:
            signed_in = False
        if not signed_in:
            raise unusable("signed in", "Sign in")
        launch = self._launch(client, executable) or {}
        runner = ClaudeRunner if client == CLAUDE else AppServerRunner
        return runner(replace(self.config, executable=str(executable), model=model, service_tier="default"),
                      environment={**self._environment(), **dict(launch.get("env") or {})},
                      arguments=list(launch.get("args") or []))

    def run(self, **arguments):
        return self.for_attempt().run(**arguments)


def following_runner(database, paths, config: RunnerConfig | None = None) -> FollowingRunner:
    return FollowingRunner(paths, config, coordinator=lambda ready: coordinator_client(database, paths, ready))

"""Which client and model file into the shared Context: the owner's choice, or Automatic, which follows the agents.

Host-local, one small file next to the other runtime settings: ``<runtime>/context-filing.json``::

    {"schema_version": 1, "client": "claude" | "codex" | null, "model": str | null}

``client`` null is **Automatic**: the client Ordubashy uses (``managed_runtime.options.effective_client``: its stored choice, else its
profile's client when that is ready, else the other one when ready), else whichever of Claude Code and Codex is ready; when the
one it names is not ready and the other is, the other files. ``model`` null is the chosen client's filing default
(``DEFAULT_MODELS``). A stored model of the other client's family is never handed to a client (``managed_runtime.models.fits``):
that client's default files instead.

``FollowingRunner`` is the Context runner of an installation started without an explicit ``--context-config``. It answers the
library's ``for_attempt()``: at each filing attempt it reads this file, chooses, finds the CLI exactly as an agent session does
(``agent_cli_launch.locate``), and returns the library runner for that client, started with the owner's own HOME and sign-in
(``agent_cli_launch.owner_variables``) and, for Qorqbot's own copy, its no-update settings. A client that is not installed or
not signed in fails that attempt with a sentence that names the client and where to fix it, which is what Ordubashy and the
owner then read. Effort and every limit stay the library's (``RunnerConfig``). Nothing here runs at import or starts a process
except the attempt's own CLI.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import threading

from qorqut_context.claude_runner import ClaudeRunner
from qorqut_context.runner import AppServerRunner, RunnerConfig, RunnerError

from qorqut.managed_runtime import models, options, state as layout

SETTINGS_FILE = "context-filing.json"
SCHEMA_VERSION = 1
FIELDS = ("client", "model")
LIMIT = 4096
CLAUDE, CODEX = models.CLAUDE, models.CODEX
CLIENTS = (CLAUDE, CODEX)
NAMES = models.NAMES
# The model each client files with when the owner chose none.
DEFAULT_MODELS = {CLAUDE: "claude-sonnet-5-5", CODEX: "gpt-6.1-terra"}
# Names offered as completions in Settings; any other valid name may be typed.
SUGGESTIONS = {CLAUDE: ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"),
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
    """The stored choice. Never raises: a missing, foreign, oversized or malformed file is Automatic with no model, and a stored
    field that does not validate is dropped."""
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
            found[field] = None
    return Choice(**found)


def write(paths, **changes) -> Choice:
    """Apply ``changes`` (``client`` and/or ``model``; ``None`` or an empty text clears one) and return the choice now stored.
    ``options.OptionsError`` for an unknown field or an invalid value (nothing is written); ``OSError`` when it cannot be saved."""
    unknown = sorted(set(changes) - set(FIELDS))
    if unknown:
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
    """The client that files: ``stored`` when the owner chose one; else (Automatic) ``coordinator``, the client Ordubashy uses,
    when it is ready, else the first ready of the two, else ``coordinator`` (or Claude Code), whose attempt then says what is
    missing. ``ready(client)`` is asked only when it can matter; a readiness that cannot be read is "not ready"."""
    if stored in CLIENTS:
        return stored
    first = coordinator if coordinator in CLIENTS else CLAUDE
    for client in (first, *(other for other in CLIENTS if other != first)):
        try:
            if ready(client):
                return client
        except Exception:  # noqa: BLE001
            continue
    return first


def model_for(client, stored_model) -> tuple[str, bool]:
    """``(model, default)``: the stored model when it belongs to ``client``, else the client's filing default."""
    if stored_model and models.fits(client, stored_model):
        return stored_model, False
    return DEFAULT_MODELS[client], True


def selection(paths, coordinator, ready) -> dict:
    """``{client, model, automatic, model_default}``: what the next filing attempt uses."""
    chosen = read(paths)
    client = choose(chosen.client, coordinator, ready)
    model, default = model_for(client, chosen.model)
    return {"client": client, "model": model, "automatic": chosen.client is None, "model_default": default}


def coordinator_client(database, paths, ready) -> str | None:
    """The client Ordubashy uses now, read in its own snapshot, or None when no Ordubashy is configured or it cannot be read."""
    try:
        from qorqut.management.identity import configured_ordubashy
        from qorqut.native_chat import store
        with database.read() as uow:
            agent_id = configured_ordubashy(uow)
            profile = store.active_profile(uow.connection, agent_id, paths) if agent_id else None
        if not agent_id or not profile:
            return None
        return options.effective_client(paths, agent_id, profile, ready)
    except Exception:  # noqa: BLE001 - Automatic then takes whichever client is ready
        return None


def owner_environment() -> dict:
    """The variables a filing CLI gets in place of this service's, as an agent session's client gets them: the owner's own HOME,
    client folders and sign-in (a value of None leaves the variable out), and the PATH a session's client is started with."""
    from qorqut import agent_cli_launch
    environment = dict(agent_cli_launch.owner_variables())
    path = agent_cli_launch.session_path({})
    if path:
        environment["PATH"] = path
    return environment


class FollowingRunner:
    """The library runner contract over the owner's choice: ``for_attempt()`` returns the runner for one filing attempt.

    ``config`` is the library's ``RunnerConfig`` whose effort and limits every attempt keeps; its executable and model are only the
    pipeline's placeholders. ``coordinator(ready)`` returns the client Ordubashy uses (None: unknown). ``ready_function()`` returns a
    fresh ``ready(client)`` for one attempt; ``locate(client)`` the CLI an agent session would run, or None."""

    def __init__(self, paths, config: RunnerConfig | None = None, *, coordinator=None, ready_function=None, locate=None,
                 launch=None, environment=None):
        from qorqut import agent_cli_launch
        self.paths = paths
        self.config = config or RunnerConfig()
        self._coordinator = coordinator
        self._ready_function = ready_function or options.ready_function
        self._locate = locate or agent_cli_launch.locate
        self._launch = launch or agent_cli_launch.for_executable
        self._environment = environment or owner_environment

    def choice(self) -> tuple[dict, object]:
        """``(selection, ready)`` for an attempt starting now."""
        ready = self._ready_function()
        coordinator = self._coordinator(ready) if self._coordinator is not None else None
        return selection(self.paths, coordinator, ready), ready

    def for_attempt(self):
        chosen, ready = self.choice()
        client, model = chosen["client"], chosen["model"]
        name = NAMES[client]
        executable = self._locate(client)
        if not executable:
            raise RunnerError(f"Context filing uses {name}, which is not installed for Qorqbot. Download it under Settings > "
                              f"Model/Provider, or choose the other client for Context filing there, then retry.")
        try:
            signed_in = bool(ready(client))
        except Exception:  # noqa: BLE001
            signed_in = False
        if not signed_in:
            raise RunnerError(f"Context filing uses {name}, which is not signed in for Qorqbot. Sign in under Settings > "
                              f"Model/Provider, or choose the other client for Context filing there, then retry.")
        launch = self._launch(client, executable) or {}
        environment = {**self._environment(), **dict(launch.get("env") or {})}
        arguments = list(launch.get("args") or [])
        config = replace(self.config, executable=str(executable), model=model, service_tier="default")
        if client == CLAUDE:
            return ClaudeRunner(config, environment=environment, arguments=arguments)
        return AppServerRunner(config, environment=environment, arguments=arguments)

    def run(self, **arguments):
        """A caller that does not choose per attempt still runs on the client chosen now."""
        return self.for_attempt().run(**arguments)


def following_runner(database, paths, config: RunnerConfig | None = None) -> FollowingRunner:
    """The runner an installation without an explicit Context configuration files with."""
    return FollowingRunner(paths, config, coordinator=lambda ready: coordinator_client(database, paths, ready))


__all__ = ["CLIENTS", "DEFAULT_MODELS", "SUGGESTIONS", "Choice", "FollowingRunner", "choose", "coordinator_client",
           "following_runner", "model_for", "owner_environment", "read", "selection", "settings_file", "write"]

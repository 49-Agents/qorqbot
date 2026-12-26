from __future__ import annotations

from dataclasses import fields, replace
import json
import os
from pathlib import Path
import stat

from qorqut import agent_cli_launch
from qorqut.agents.roles import SUPPORTED_GLOBAL_ROLES
from qorqut.management.identity import configured_ordubashy
from qorqut.service.changes import CONTEXT_QUEUE_KIND
from qorqut_context.claude_runner import is_claude
from qorqut_context.integration import service as integration
from qorqut_context.integration.service import ContextLocations, ContextSettings
from qorqut_context.runner import AppServerRunner, RunnerConfig
from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import REPEATABLE_GLOBAL_ROLES, current_global_data
from qorqut_system import private_files

CONFIG_BYTES = 64 * 1024
# Eligibility grants nothing: writing still needs the ordinary permission.
INSTRUCT_ROLES = SUPPORTED_GLOBAL_ROLES


def _invalid(problem):
    return DomainError("invalid_configuration", problem)


def runner_config_from_file(path) -> RunnerConfig:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise _invalid("The Context runner configuration needs an absolute path")
    try:
        descriptor = private_files.open_read(path.parent, path.name)
    except OSError as error:
        raise _invalid("The Context runner configuration cannot be read") from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _invalid("The Context runner configuration is not a regular file")
        data = os.read(descriptor, CONFIG_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > CONFIG_BYTES:
        raise _invalid("The Context runner configuration is too large")
    try:
        values = json.loads(data)
    except ValueError as error:
        raise _invalid("The Context runner configuration is not valid JSON") from error
    if not isinstance(values, dict) or set(values) - {item.name for item in fields(RunnerConfig)}:
        raise _invalid("The Context runner configuration names only RunnerConfig fields")
    try:
        return RunnerConfig(**values)
    except Exception as error:
        raise _invalid(f"Invalid Context runner configuration: {error}") from error


def context_locations(paths) -> ContextLocations:
    return ContextLocations(repository=paths.context, runtime=paths.context_runtime, questions=paths.context_questions,
                            locks=paths.locks, operations_root=paths.operations)


def coordinator_of(uow) -> str | None:
    return configured_ordubashy(uow)


def agent_names_of(uow) -> list[str]:
    """Display name, profile name and any single-holder role of each active agent."""
    names = []
    for row in uow.connection.execute(
            "SELECT p.display_name, a.name, a.profile_json FROM agent_profiles a JOIN principals p ON p.id=a.agent_id "
            "WHERE p.kind='agent' AND p.active=1 AND a.status='active' ORDER BY a.name, a.agent_id"):
        names += [row["display_name"], row["name"]]
        profile = current_global_data(row["profile_json"])
        role = profile["role"]["id"] if profile else None
        if role and role not in REPEATABLE_GLOBAL_ROLES:
            names.append(role)
    return names


class ManagedCodexRunner(AppServerRunner):
    """For the bare name ``codex``, runs the copy Qorqbot selects at each run, which PATH may not hold."""

    def run(self, **arguments):
        selected = agent_cli_launch.executable("codex") if self.config.executable == "codex" else None
        if selected is None:
            return super().run(**arguments)
        return AppServerRunner(replace(self.config, executable=selected)).run(**arguments)


def compose_context(application, paths, settings: ContextSettings | None = None) -> integration.ContextComposition:
    """Without an explicit runner or config, filing follows the owner's setting (``filing_client``)."""
    settings = settings or ContextSettings()
    if settings.runner is None and settings.config is None:
        from qorqut.shared_context import filing_client
        settings = replace(settings, runner=filing_client.following_runner(
            getattr(application, "database", None), paths))
    elif settings.runner is None and not is_claude(settings.config):
        settings = replace(settings, runner=ManagedCodexRunner(settings.config))
    return integration.compose_context(application, context_locations(paths), settings, instruct_roles=INSTRUCT_ROLES,
                                       coordinator=coordinator_of, agent_names=agent_names_of)


def wakes_context(event: dict) -> bool:
    """The driver's own transactions never wake its loop."""
    operation = event.get("operation") or ""
    return CONTEXT_QUEUE_KIND in event.get("kinds", ()) and not operation.startswith(integration.DRIVER_OPERATION_PREFIX)


class ContextServices(integration.ContextServices):
    def __init__(self, composition, database, paths, *, programs, reader, changes=None):
        self.changes = changes
        super().__init__(composition, database, context_locations(paths), programs=programs, reader=reader,
                         subscribe_commit=(lambda listener: None) if changes is None else changes.add_listener,
                         unsubscribe_commit=(lambda listener: None) if changes is None else changes.remove_listener,
                         should_wake=wakes_context)

import json
import os
import re
import subprocess

from qorqut.bootstrap.client import path_has_symlink
from qorqut.composition.locations import project_root
from qorqut_operations.contracts import DomainError, Principal
from qorqut_operations.project_lifecycle import owner_may_act
from qorqut_operations.storage import safe_io

ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
IDENTITY_KEYS = frozenset({"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"})
MAX_BYTES = 1024 * 1024
# Failures of one capture; any other one ends the whole read.
SOURCE_READ_ERRORS = frozenset({"payload_too_large", "not_found", "operation_unavailable"})


def _invalid(message):
    return DomainError("validation_error", message)


def _unlinked(path, message):
    if path_has_symlink(path):
        raise DomainError("invalid_configuration", message)
    return path


def _project_id(project):
    return project["id"] if isinstance(project, dict) else project


def _private_entry(key, entry):
    if (ENV_KEY.fullmatch(key) and key not in IDENTITY_KEYS and isinstance(entry, dict) and set(entry) == {"value", "allowed_roles"}
            and isinstance(entry["value"], str) and "\0" not in entry["value"] and isinstance(entry["allowed_roles"], list)
            and all(isinstance(role, str) and role for role in entry["allowed_roles"])):
        return entry["value"], entry["allowed_roles"]
    raise ValueError


def _replacement(pairs):
    if not isinstance(pairs, list) or len(pairs) > 500:
        raise _invalid("Secret settings require at most 500 key/value pairs")
    values = {}
    for pair in pairs:
        if not isinstance(pair, dict) or set(pair) != {"key", "value"} or not all(isinstance(text, str) for text in pair.values()):
            raise _invalid("Each environment entry must contain key and value text")
        key, value = pair["key"].strip(), pair["value"]
        if not key:
            continue
        if not ENV_KEY.fullmatch(key) or set(value) & {"\n", "\r", "\0"} or len(value) > 20000:
            raise _invalid("Invalid environment key or value")
        if key in IDENTITY_KEYS:
            raise _invalid("Identity and Claude parent-session values are not project secrets")
        values[key] = value
    data = "".join(f"{key}={value}\n" for key, value in values.items()).encode()
    if len(data) > MAX_BYTES:
        raise DomainError("payload_too_large", "Project environment exceeds its size limit")
    return data


def desktop_url(local):
    return next((pair["value"] for pair in local.environment_pairs() if pair["key"] == "DESKTOP_CONTROL_URL"), None)


class LocalFiles:
    """A ``project_id`` of None is the Global scope; ``row`` is that project's record, if already read."""

    def __init__(self, runtime):
        self.runtime = runtime

    def project_path(self, project_id, row=None):
        if row is None:
            with self.runtime.database.read() as uow:
                row = uow.repository("projects").get(project_id, required=True)
        return _unlinked(project_root(self.runtime.paths, row), "Registered project path is unavailable")

    def env_path(self, project_id, row=None):
        folder = self.project_path(project_id, row) if project_id else self.runtime.root
        return _unlinked(folder / ".env", "Environment file must not be a link")

    def environment_pairs(self, project_id=None, row=None):
        path = self.env_path(project_id, row)
        try:
            text = safe_io.read_bytes(path, limit=MAX_BYTES).decode()
        except FileNotFoundError:
            return []
        except UnicodeDecodeError:
            raise DomainError("configuration_unavailable", "Settings could not be read") from None
        pairs = {}
        for line in map(str.strip, text.splitlines()):
            key, separator, value = line.removeprefix("export ").partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if separator and ENV_KEY.fullmatch(key):
                pairs[key] = value
        return [{"key": key, "value": value} for key, value in pairs.items()]

    def private_environment(self, project_id=None, *, role=None, owner=False, row=None):
        """Never inherited from Global."""
        path = _unlinked(self.env_path(project_id, row).with_name(".env.private.json"), "Private Settings must not be a link")
        try:
            entries = json.loads(safe_io.read_bytes(path, limit=MAX_BYTES))
            if not isinstance(entries, dict):
                raise ValueError
            checked = {key: _private_entry(key, entry) for key, entry in entries.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise DomainError("invalid_configuration", "Private Settings are unavailable or invalid") from None
        return {key: value for key, (value, roles) in checked.items() if owner or role in roles}

    def settings_role(self, ctx, uow):
        if ctx.principal_kind == "agent":
            profile, _ = self.runtime.resolver.profile(Principal(ctx.principal_id, "agent"), connection=uow.connection)
            return profile.role.id

    def environment(self, project=None):
        identity = _project_id(project)
        rows = self.environment_pairs() + (self.environment_pairs(identity) if identity else [])
        return {row["key"]: row["value"] for row in rows if row["key"] not in IDENTITY_KEYS}

    def agent_environment(self, project, profile):
        return {**self.environment(project), **self.private_environment(_project_id(project), role=profile.role.id)}

    def require_environment_owner(self, context, uow):
        current = self.runtime.application.current_context(context, uow)
        if current.project_id is None:
            installation = uow.repository("installation").get("service")
            owner = installation and installation["owner_principal_id"] == current.principal_id
        else:
            owner = owner_may_act(uow.connection, current.principal_id, current.project_id)
        if current.principal_kind != "human" or not owner:
            raise DomainError("forbidden", "Environment settings require the current scope's owner")
        return current

    def browser_surfaces(self, context, agent_id):
        from qorqut.inbox.focus import valid_desktop_url
        from qorqut.management.identity import configured_ordubashy
        from . import browser_surfaces
        self.runtime.require_authority()
        with self.runtime.database.read() as uow:
            if self.require_environment_owner(context, uow).project_id is not None:
                raise DomainError("forbidden", "Browser surfaces require the installation owner")
            row = uow.connection.execute(
                "SELECT a.profile_json FROM agent_profiles a JOIN principals p ON p.id=a.agent_id "
                "WHERE a.agent_id=? AND a.status='active' AND p.active=1 AND p.kind='agent'", (agent_id,)).fetchone()
            if row is None or not browser_surfaces.global_profile(row["profile_json"]):
                raise DomainError("not_found", "Active registered Global agent was not found")
            desktop_allowed = configured_ordubashy(uow) == agent_id
        return browser_surfaces.agent_surfaces(
            browser_surfaces.read(self.runtime.paths), agent_id, desktop_allowed=desktop_allowed,
            fallback_desktop_url=valid_desktop_url(desktop_url(self)) if desktop_allowed else None)

    def environment_settings(self, context):
        self.runtime.require_authority()
        with self.runtime.database.read() as uow:
            project_id = self.require_environment_owner(context, uow).project_id
            return {"pairs": self.environment_pairs(project_id), "inherited": self.environment_pairs() if project_id else []}

    def replace_environment(self, context, pairs):
        self.runtime.require_authority()
        admission = self.runtime.application.writer_admission
        if admission is None:
            raise DomainError("recovery_not_quiescent", "Environment writes require recovery admission")
        with admission.writer():
            with self.runtime.database.transaction() as uow:
                current = self.require_environment_owner(context, uow)
                maintenance = uow.repository("maintenance_state").get("service")
                if maintenance and maintenance["state"] != "open":
                    raise DomainError("maintenance", "Project secret settings are paused for maintenance", retryable=True)
                data = _replacement(pairs)
                safe_io.atomic_write(self.env_path(current.project_id), data, mode=0o600, enforce_mode=True)
            return self.environment_settings(context)

    def transcripts(self, agent_id=None):
        return list(self.iter_transcripts(agent_id))

    def iter_transcripts(self, agent_id=None):
        archive = self.runtime.native_chat.transcripts
        with self.runtime.database.read() as uow:
            profiles = uow.repository("agent_profiles")
            agents = [profiles.get(agent_id, required=True)] if agent_id else sorted(
                profiles.list(limit=200), key=lambda agent: (agent["created_at"], agent["agent_id"]))
        for agent in agents:
            if agent_id and agent["agent_id"] != agent_id:
                continue
            if agent["profile_json"].get("role", {}).get("id") == "learning-applier":
                if agent_id:
                    raise DomainError("forbidden", "Learning Applier chats are excluded from automatic learning")
                continue
            for capture in archive.listing(agent["agent_id"]):
                try:
                    record = archive.source(agent, capture, archive.content(agent["agent_id"], capture))
                except DomainError as exc:
                    if exc.code not in SOURCE_READ_ERRORS:
                        raise
                    code, reason = exc.code, exc.message
                except UnicodeError:
                    code, reason = "invalid_transcript", "Historical session is not valid UTF-8 text"
                else:
                    yield record
                    continue
                yield {**archive.identity(agent, capture), "source_failure": {
                    "code": code, "reason": reason[:500], "provider": capture.get("provider"), "receipt_id": capture.get("receipt_id")}}

    def git_recent(self, project_id):
        quiet = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_PAGER": "cat"}
        try:
            log = subprocess.run(["git", "log", "-8", "--format=%h%x09%ad%x09%an%x09%s", "--date=short"], env=quiet,
                                 cwd=self.project_path(project_id), capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            raise DomainError("operation_unavailable", "Registered repository history is unavailable") from None
        rows = [line.split("\t", 3) for line in log.stdout.splitlines()] if log.returncode == 0 else []
        return [dict(zip(("hash", "date", "author", "message"), row)) for row in rows if len(row) == 4]

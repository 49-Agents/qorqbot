from contextlib import nullcontext
from threading import Lock

from qorqut import agent_cli_launch
from qorqut.agents.global_scope import active_global
from qorqut.bootstrap.preparation import installed_versions, prepare_agent
from qorqut.composition.locations import agent_workspace
from qorqut.management.identity import require_protected_control
from qorqut_operations.contracts import DomainError, Principal


class ManagedLaunch:
    def __init__(self, runtime, *, service_url, environment=None, version_provider=None, preparation=prepare_agent,
                 capture_transcripts=True, global_environment=None, agent_environment=None):
        if type(capture_transcripts) is not bool:
            raise ValueError("Transcript capture selection must be a boolean")
        self.runtime, self.service_url, self.preparation = runtime, service_url, preparation
        self.environment = environment or (lambda project: {})
        self.global_environment = global_environment or dict
        self.agent_environment = agent_environment
        self.version_provider = version_provider or installed_versions
        self.capture_transcripts = capture_transcripts
        self._versions, self._versions_lock = None, Lock()

    def _environment(self, profile, project):
        if self.agent_environment and profile is not None:
            return self.agent_environment(project, profile)
        return self.environment(project) if project else self.global_environment()

    def _profile(self, agent_id, uow):
        return self.runtime.resolver.profile(Principal(agent_id, "agent"), connection=uow.connection)

    def agent(self, context, selector):
        """``(profile, indexed)`` of the active agent with this id or name."""
        self.runtime.require_authority()
        with self.runtime.database.read() as uow:
            caller = self.runtime.application.current_context(context, uow)
            installation = uow.repository("installation").get("service")
            if (caller.principal_kind != "human" or not installation
                    or installation["owner_principal_id"] != caller.principal_id):
                raise DomainError("forbidden", "Preparing a global agent requires the installation owner")
            found = caller.project_id is None and uow.connection.execute(
                "SELECT * FROM agent_profiles WHERE (agent_id=? OR name=?) AND status='active'",
                (selector, selector)).fetchone()
            if not found:
                raise DomainError("not_found", "Registered active agent was not found in this workspace")
            require_protected_control(uow, caller.principal_id, caller.principal_kind, [found["agent_id"]])
            return self._profile(found["agent_id"], uow)

    def prepare(self, agent_id, versions=None):
        """``versions``: one Claude Code version or ``{client: version}``."""
        def by_client(found):
            return {"claude-code": found} if isinstance(found, str) else dict(found)

        if versions is None:
            with self._versions_lock:
                if self._versions is None:
                    self._versions = by_client(self.version_provider())
                versions = self._versions
        return self.preparation(self.runtime.resolver, Principal(agent_id, "agent"), endpoint=self.service_url,
                                versions=by_client(versions), capture_transcripts=self.capture_transcripts)

    def prepare_managed(self, agent_id):
        """``env`` holds credentials: never pass it as an argument or log it."""
        admission = self.runtime.application.writer_admission
        with nullcontext() if admission is None else admission.writer():
            with self.runtime.database.read() as uow:
                found = uow.connection.execute(
                    "SELECT * FROM agent_profiles WHERE agent_id=? AND status='active'", (agent_id,)).fetchone()
                if found is None or active_global(uow.connection, agent_id) is None:
                    raise DomainError("not_found", "Registered active global agent was not found")
                profile, _ = self._profile(agent_id, uow)
            self.prepare(agent_id)
            env = agent_cli_launch.session_environment(dict(self._environment(profile, None)))
            return {"workspace": str(agent_workspace(self.runtime.paths, agent_id)), "env": env}

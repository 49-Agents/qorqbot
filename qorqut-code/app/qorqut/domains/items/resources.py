from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.resources import READ_OPERATIONS, RelatedResources

from qorqut.agents.global_scope import active_global, reaches_project


class HostResources:
    """The ``ResourceHost``: an agent is an active global that reaches the selected project, never a project member."""

    def __init__(self, application):
        self.application = application

    def read_special(self, ctx, uow, kind, identity, builder):
        if kind != "agent_profiles":
            return None
        project_id, connection = ctx.project_id, uow.connection
        profile = uow.repository(kind, project_id=None).get(identity, required=True)
        principal = uow.repository("principals").get(identity)
        if active_global(connection, identity) is None or not (
                project_id is None or reaches_project(connection, identity, project_id)):
            raise DomainError("invalid_assignee", "Assign an active agent in this project")
        if builder:
            builder.expect(ref("principals", identity, None), principal)
            builder.expect(ref(kind, identity, None, "ecosystem" if project_id else None), profile)
        return profile

    def project_special(self, kind, row):
        return None


def build_related(application, documents) -> RelatedResources:
    return RelatedResources(application, documents, host=HostResources(application), read_operations=dict(READ_OPERATIONS))

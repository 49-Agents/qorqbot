from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import ORDUBASHY_ROLE

ALL_SCOPES = object()


def ordubashies(uow):
    holder = active_role_holder(uow.connection, ORDUBASHY_ROLE)
    return {holder} if holder else set()


def tasks(uow, *, project=ALL_SCOPES, identity=None):
    where, values = '', []
    if project is not ALL_SCOPES:
        where += ' AND t.project_id IS ?'
        values.append(project)
    if identity is not None:
        where += ' AND t.id=?'
        values.append(identity)
    return uow.connection.execute(
        "SELECT DISTINCT t.* FROM installation i "
        "JOIN principals p ON p.id=i.owner_principal_id AND p.kind='human' AND p.active=1 "
        "JOIN relationships r ON r.to_id=p.id AND r.to_type='person' "
        "AND r.from_type='task' AND r.role='assigned_to' "
        "JOIN tasks t ON t.id=r.from_id AND t.project_id IS r.project_id "
        "WHERE i.id='service' AND (t.project_id IS NULL OR EXISTS "
        "(SELECT 1 FROM projects pr WHERE pr.id=t.project_id AND pr.archived_at IS NULL))"
        + where + ' ORDER BY t.project_id,t.created_at,t.id', values)

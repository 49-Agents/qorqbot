import json

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut_operations.contracts import DomainError

PROTECTED_CONTROL_ROLES = frozenset({'dev'})


def installation_owner(uow):
    row = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
    return row[0] if row else None


def ordubashy_profile(uow, identity):
    data = active_global(uow.connection, identity)
    return data is not None and data['role']['id'] == ORDUBASHY_ROLE


def _coordinator_setting(uow):
    installation = uow.repository('installation').get('service')
    return installation and installation['management_coordinator_id']


def configured_ordubashy(uow):
    identity = _coordinator_setting(uow)
    return identity if identity and ordubashy_profile(uow, identity) else None


def require_coordinator(uow):
    if not _coordinator_setting(uow):
        raise DomainError('management_unavailable', 'No management coordinator is configured')
    identity = configured_ordubashy(uow)
    if not identity:
        raise DomainError('management_unavailable', 'Configured coordinator is not an active Ordubashy')
    return identity


def owner_messages(uow, agent_id):
    count = uow.connection.execute(
        """SELECT (SELECT COUNT(*) FROM (SELECT DISTINCT source_key FROM native_inputs
                                         WHERE agent_id=? AND origin='owner' LIMIT 2))
                + (SELECT COUNT(*) FROM (SELECT 1 FROM global_chat_messages WHERE agent_id=? AND role='owner' LIMIT 2))
                + (SELECT COUNT(*) FROM (SELECT 1 FROM owner_conversation_messages WHERE author_role='owner' LIMIT 2))""",
        (agent_id, agent_id)).fetchone()[0]
    return min(2, count)


def private_participants(uow):
    return installation_owner(uow), configured_ordubashy(uow)


def protected_control_target(uow, agent_id):
    """Whatever the profile status, so a stale queued action cannot slip by."""
    row = uow.connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?', (agent_id,)).fetchone()
    if not row:
        return False
    try:
        data = json.loads(row['profile_json'] or '{}')
    except (TypeError, ValueError):
        return False
    role = data.get('role') if isinstance(data, dict) else None
    return isinstance(role, dict) and role.get('id') in PROTECTED_CONTROL_ROLES


def is_active_installation_owner(uow, principal_id, principal_kind):
    owner = installation_owner(uow)
    if principal_kind != 'human' or not owner or principal_id != owner:
        return False
    row = uow.connection.execute('SELECT active FROM principals WHERE id=?', (principal_id,)).fetchone()
    return bool(row and row['active'])


def require_protected_control(uow, principal_id, principal_kind, agent_ids, *, allow_coordinators=False):
    if is_active_installation_owner(uow, principal_id, principal_kind):
        return
    if allow_coordinators and principal_kind == 'agent':
        row = uow.connection.execute(
            'SELECT p.active,a.status,a.profile_json FROM principals p JOIN agent_profiles a '
            'ON a.agent_id=p.id WHERE p.id=?', (principal_id,)).fetchone()
        if row and row['active'] and row['status'] == 'active':
            if json.loads(row['profile_json'])['role']['id'] == 'ordubashy':
                return
    protected = sorted({identity for identity in agent_ids if protected_control_target(uow, identity)})
    if protected:
        actors = 'the installation owner or Ordubashy' if allow_coordinators else 'the installation owner'
        raise DomainError('forbidden', f'Only {actors} may perform this Dev control operation',
                          details={'agent_ids': protected})

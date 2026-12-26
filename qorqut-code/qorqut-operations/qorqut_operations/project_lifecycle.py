from qorqut_operations.contracts import DomainError


def active_project_ids(connection):
    return frozenset(project_id for project_id, in connection.execute("SELECT id FROM projects WHERE archived_at IS NULL"))


def installation_owner_of(connection):
    found = connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
    return found and found[0]


def is_installation_owner(connection, principal_id):
    return principal_id is not None and installation_owner_of(connection) == principal_id


def owner_project_ids(connection, principal_id):
    return active_project_ids(connection) if is_installation_owner(connection, principal_id) else frozenset()


def owner_may_act(connection, principal_id, project_id):
    return project_id is not None and project_id in owner_project_ids(connection, principal_id)


def in_active_project(column):
    """SQL that also holds when ``column`` names no project."""
    return (f"NOT EXISTS (SELECT 1 FROM projects archived_project WHERE archived_project.id={column} "
            "AND archived_project.archived_at IS NOT NULL)")


def is_archived_project(connection, project_id):
    if project_id is None:
        return False
    found = connection.execute("SELECT archived_at FROM projects WHERE id=?", (project_id,)).fetchone()
    return found is not None and found[0] is not None


def require_active_project(connection, project_id):
    if is_archived_project(connection, project_id):
        raise DomainError("project_archived", "This project is archived and is excluded from active work")

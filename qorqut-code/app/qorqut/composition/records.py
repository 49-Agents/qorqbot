from qorqut_operations.tables import force_table_revision

from qorqut.storage import history


class HostRecordEffects:
    tracked_tables = frozenset(history.TRACKED_TABLES)

    def apply_effect(self, context, plan, change, uow, repository, key, values):
        return None

    def force_revision(self, plan, change):
        return force_table_revision(plan, change)

    def record_applied(self, uow, plan, table, before, after, *, actor_id=None):
        history.record_applied(uow, plan, table, before, after, actor_id=actor_id)

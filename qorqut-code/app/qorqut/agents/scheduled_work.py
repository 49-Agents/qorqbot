"""The "Scheduled work waiting" start section: what an agent has approved for later.

It is built fresh at every start from the work that has not run yet, and it is absent when nothing waits. An agent sees
its own items; the configured Global Ordubashy sees everyone's. Times are stated in the owner's zone (the last browser
zone the dashboard reported, else Settings > Timezone)."""
from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import is_coordinator

TITLE = 'SCHEDULED WORK WAITING'
LIMIT = 100


class ScheduledWork:
    def __init__(self, runtime):
        self.runtime = runtime

    @property
    def app(self):
        return self.runtime.application

    def startup(self, principal, context):
        """The section for this agent now: its own waiting work, or everyone's for the coordinator. '' for nothing."""
        items = self.waiting(context)
        if not self.mine(principal):
            items = [item for item in items if item.get('proposer_principal_id') == principal.id]
        return section_text(items, principal)

    def mine(self, principal):
        """Whether this principal is the configured Global Ordubashy, who sees everyone's waiting work."""
        try:
            with self.app.database.read() as uow:
                return is_coordinator(uow.connection, principal.id)
        except DomainError:
            return False

    def waiting(self, context):
        """The waiting items this caller may read, soonest first; an empty list when every read is refused."""
        for arguments in ({'scope': 'global', 'scheduled': True, 'limit': LIMIT},
                          {'scheduled': True, 'limit': LIMIT}):
            try:
                result = self.app.invoke(context, 'signoffs_list', arguments)
            except DomainError:
                # Global scope is refused for an agent without it: the project scope of this start is the fallback.
                continue
            if result.status == 'ok':
                return [item for item in result.data.get('items', ())
                        if (item.get('schedule') or {}).get('state') == 'waiting']
        return []


def section_text(items, principal):
    """The section as the agent reads it: no waiting items, no section."""
    if not items:
        return ''
    lines = [TITLE + ' (times in ' + local_time.agent_label() + '):']
    for item in items:
        schedule = item['schedule']
        state = ('waiting for the owner\'s approval' if schedule.get('needs_approval')
                 else 'approved, runs at its time')
        other = '' if item.get('proposer_principal_id') == principal.id else ' — proposed by ' + str(
            item.get('proposer_display_name') or 'another agent')
        lines.append(f"- {when(schedule['at'])}: {item.get('title') or item.get('operation_name')} ({state}){other}")
    lines.append('Cancelling one is signoffs_cancel_scheduled, when the owner asks.')
    return '\n'.join(lines)


def when(value):
    local = local_time.local(value, local_time.agent_zone())
    return local.strftime('%Y-%m-%d %H:%M %Z') if local else str(value)
"""Durable owner attention and in-app delivery. No agent wakes or external calls."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError, canonical_hash, new_id
from qorqut_operations.storage.repositories import decode_row
from .inputs import acknowledges, browser_action
from .ports import ABSENT

EASTERN = ZoneInfo('America/New_York')
SUMMARY_HOUR = 8
SUMMARY = f'the daily summary ({SUMMARY_HOUR:02d}:00 {EASTERN.key})'
WAITS_LONG = timedelta(days=1)    # a card that waits longer is in the daily summary, also with its notification off

# The one owner selection of the notification tick; the read-only preflight and the transaction share this text.
ACTIVE_OWNERS_SQL = """SELECT DISTINCT p.id FROM principals p
    WHERE p.active=1 AND p.kind='human' AND EXISTS(
    SELECT 1 FROM installation i WHERE i.owner_principal_id=p.id)"""


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def snoozed(attention, now):
    return bool(attention.get('snoozed_until')) and instant(attention['snoozed_until']) > now


def repeats(attention):
    """Whether the owner is reminded every hour while the card waits."""
    return bool(attention['notify'] and (attention['urgent'] or attention['blocking']))


def in_summary(row, now):
    """Whether a waiting card belongs to the daily summary: its notification is on or it has waited long. An urgent or blocking
    one has its own reminders, and something to read is no decision."""
    if repeats(row['attention']) or acknowledges(row['input']):
        return False
    return bool(row['attention']['notify']) or instant(row['created_at']) <= now - WAITS_LONG


class SignoffNotifications:
    def __init__(self, service):
        self.service = service
        self.database = service.database

    def _scopes(self, context, uow):
        context = self.service.app.current_context(context, uow)
        if context.principal_kind != 'human':
            raise DomainError('forbidden', 'Owner attention is available only to humans')
        projects = [dict(b) for b in uow.connection.execute('''SELECT b.id,b.name,b.slug FROM projects b
            JOIN installation i ON i.owner_principal_id=? WHERE b.archived_at IS NULL''',
            (context.principal_id,)) if b['id'] in context.allowed_project_ids]
        installation = uow.repository('installation').get('service')
        if installation and installation['owner_principal_id'] == context.principal_id:
            projects.append({'id': None, 'name': 'Global', 'slug': None})
        return context, projects

    def _pending_rows(self, context, projects, uow, *, lean=False, include_managed=False):
        """Yield visible pending rows in project order. Only the projection differs for the lean queue."""
        columns = ("""s.id,s.proposal_revision,s.payload_hash,s.category,s.review_project_id,s.created_at,
                json_extract(s.preview_json,'$.title') AS title,json_extract(s.preview_json,'$.input.kind') AS input_kind"""
                   if lean else 's.*')
        for project in projects:
            scoped = replace(context, project_id=project['id'], review_project_id=project['id'])
            clause, params = self.service._visibility(scoped, uow)
            if not include_managed and self.service.ports.management is not ABSENT:
                clause += ' AND NOT ('+self.service.ports.management.managed_input_sql+')'
            found = uow.connection.execute(f'''SELECT {columns} FROM signoffs s WHERE {clause} AND s.review_project_id IS ?
                AND s.state='pending' AND s.superseded_by_id IS NULL ORDER BY s.created_at,s.id''', [*params, project['id']])
            for row in found:
                yield project, row

    def _rows(self, context, uow, *, include_managed=False):
        context, projects = self._scopes(context, uow)
        rows = []
        for project, raw in self._pending_rows(context, projects, uow, include_managed=include_managed):
            row = self.service._dto(decode_row(raw), uow, detail=False, ctx=context)
            row.update(project_slug=project['slug'], project_name=project['name'])
            rows.append(row)
        return context, projects, rows

    def shows_live_tab(self, context, signoff_id, uow):
        """Whether the detail read of this Signoff shows the browser's open tab: a request to act in a browser tab that is still
        waiting, with a browser port to ask. That tab is the browser's own and changes with no write to the store, so such a
        detail is never vouched for by a tag. One small read, under the same context and visibility as the detail's own; it
        raises what that read raises for an id the caller cannot see."""
        service = self.service
        row = service._row(service._context(context, uow), signoff_id, uow)
        return (service.ports.tabs is not ABSENT and browser_action((row['preview_json'] or {}).get('input'))
                and row['state'] == 'pending' and not row['superseded_by_id'])

    def queue_rows(self, context, uow):
        """The pending Signoffs of the owner's attention queue, as plain dicts of only what the queue lists.

        The rows are the ones ``_rows`` selects, by the same scopes, the same visibility and, when the host has a management
        port, the same exclusion of questions held for management, in the same order. A row is not built beyond that: listing
        it reads no notes, attention flags, report Tasks, jobs or names. ``input_kind`` is None for a request with no input."""
        context, projects = self._scopes(context, uow)
        return [{**dict(row), 'project_slug': project['slug']}
                for project, row in self._pending_rows(context, projects, uow, lean=True)]

    def overview(self, context, *, all_items=False):
        with self.database.read() as uow:
            context, projects, rows = self._rows(context, uow, include_managed=all_items)
            counts = []
            now = stamp(instant(self.service.clock()))
            for project in projects:
                scoped = [r for r in rows if r['review_project_id'] == project['id']]
                # Something to read is not a decision: it has its own count and is in neither ``signoffs`` nor ``total``.
                pending = [r for r in scoped if not acknowledges(r['input'])]
                tasks = self.service.ports.tasks.open_assigned_count(uow, project['id'], context.principal_id, now)
                urgent = sum(bool(r['attention']['urgent'] or r['attention']['blocking']) for r in pending)
                counts.append({**project, 'signoffs': len(pending), 'tasks': tasks, 'total': len(pending)+tasks, 'urgent': urgent,
                               'to_read': len(scoped) - len(pending)})
            return {'projects': counts, 'urgent': [r for r in rows if r['attention']['urgent'] or r['attention']['blocking']]}

    def _deliver(self, owner, kind, rows, key, now, uow):
        # A disconnected dashboard should see the newest reminder, not a backlog.
        identities = json.dumps([r['id'] for r in rows])
        if kind == 'summary':
            uow.connection.execute("UPDATE signoff_notifications SET dismissed_at=? WHERE owner_id=? AND kind='summary' AND dismissed_at IS NULL", (now, owner))
        uow.connection.execute("""UPDATE signoff_notifications SET dismissed_at=? WHERE owner_id=? AND kind='individual'
            AND dismissed_at IS NULL AND EXISTS(SELECT 1 FROM json_each(signoff_ids_json) told
            WHERE told.value IN (SELECT fresh.value FROM json_each(?) fresh))""", (now, owner, identities))
        uow.connection.execute('''INSERT OR IGNORE INTO signoff_notifications(id,owner_id,delivery_key,kind,signoff_ids_json,created_at)
            VALUES(?,?,?,?,?,?)''', (new_id(),owner,key,kind,identities,now))

    def _may_have_due_work(self, current, eastern):
        """Read-only and conservative: whether the tick below could deliver or schedule anything at this instant.

        Only the stored attention state, the clock and the owners' summary schedule are consulted. Visibility, management
        routing and each owner's scopes are not evaluated here because they can only narrow what the tick does, so a false
        positive merely enters the authoritative path and a false negative cannot happen. Anything unreadable counts as work.
        """
        with self.database.read() as uow:
            try:
                for a in uow.connection.execute("""SELECT a.next_notify_at,a.snoozed_until
                        FROM signoff_attention a JOIN signoffs s ON s.id=a.signoff_id
                        WHERE a.notify=1 AND a.next_notify_at IS NOT NULL AND s.state='pending' AND s.superseded_by_id IS NULL"""):
                    if instant(a['next_notify_at']) <= current and not snoozed(dict(a), current):
                        return True
            except (ValueError, TypeError, AttributeError):
                return True
            if eastern.hour >= SUMMARY_HOUR:
                date = eastern.date().isoformat()
                # Any selected owner without today's schedule entry may need one, even when no notification results.
                for _, last_summary_date in uow.connection.execute(f"""SELECT o.id,(SELECT s.last_summary_date
                        FROM signoff_notification_schedule s WHERE s.owner_id=o.id) FROM ({ACTIVE_OWNERS_SQL}) o"""):
                    if last_summary_date is None or last_summary_date < date:
                        return True
        return False

    def tick(self):
        now = stamp(instant(self.service.clock()))
        current = instant(now)
        eastern = current.astimezone(EASTERN)
        if not self._may_have_due_work(current, eastern):
            return
        # signoff_notifications/signoff_notification_schedule have no capture
        # trigger; an explicit operation is the only way the host change feed's
        # coarse "signoffs" kind learns a new delivery exists, since these
        # writes are not routed through Application.invoke().
        with self.database.transaction(operation="signoffs_notification_tick") as uow:
            self.service.app.ensure_writes_open(uow)
            owners = [r[0] for r in uow.connection.execute(ACTIVE_OWNERS_SQL)]
            due, once = set(), set()
            for owner in owners:
                context = self.service.app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
                _, _, rows = self._rows(context, uow)
                ordinary = []
                for row in rows:
                    a = row['attention']
                    if snoozed(a, current):
                        continue
                    if a['notify'] and a['next_notify_at'] and instant(a['next_notify_at']) <= current:
                        key = canonical_hash({'owner': owner, 'id': row['id'], 'due': a['next_notify_at']})
                        self._deliver(owner,'individual',[row],key,now,uow)
                        (due if repeats(a) else once).add(row['id'])
                    elif in_summary(row, current):
                        ordinary.append(row)
                if eastern.hour >= SUMMARY_HOUR:
                    date = eastern.date().isoformat()
                    schedule = uow.connection.execute('SELECT last_summary_date FROM signoff_notification_schedule WHERE owner_id=?', (owner,)).fetchone()
                    if not schedule or schedule[0] < date:
                        if ordinary:
                            self._deliver(owner,'summary',ordinary,canonical_hash({'owner':owner,'date':date}),now,uow)
                        uow.connection.execute('INSERT INTO signoff_notification_schedule(owner_id,last_summary_date) VALUES(?,?) ON CONFLICT(owner_id) DO UPDATE SET last_summary_date=excluded.last_summary_date', (owner,date))
            for identity in due:
                uow.connection.execute('UPDATE signoff_attention SET next_notify_at=?,updated_at=? WHERE signoff_id=?', (stamp(current+timedelta(hours=1)),now,identity))
            for identity in once:
                uow.connection.execute('UPDATE signoff_attention SET next_notify_at=NULL,updated_at=? WHERE signoff_id=?', (now,identity))

    def announced(self, row, uow):
        """What the owner is sent about this pending card (its DTO) and when, for the agent that has just set its notification."""
        a, now = row['attention'], instant(self.service.clock())
        management = self.service.ports.management
        if management is not ABSENT and uow.connection.execute(
                f'SELECT 1 FROM signoffs s WHERE s.id=? AND ({management.managed_input_sql})', (row['id'],)).fetchone():
            return 'Nothing is sent to the owner: this question waits for the coordinator.'
        if not a['notify']:
            return f'No message is sent. If the card still waits after a day, it is listed in {SUMMARY}.'
        due = a['next_notify_at']
        start = (f"when the owner's snooze ends ({a['snoozed_until']})" if snoozed(a, now)
                 else f'at {due}' if due and instant(due) > now else 'within a minute')
        if repeats(a):
            return f'A message goes to the owner {start}, then one every hour while the card waits.'
        told = f'One message goes to the owner {start}.' if due else 'The owner has already had the message; it is not repeated.'
        return told if acknowledges(row['input']) else f'{told} While the card waits it is also listed in {SUMMARY}.'

    def deliveries(self, context, *, all_items=False):
        with self.database.read() as uow:
            return self.deliveries_in(context, uow, all_items=all_items)

    def deliveries_in(self, context, uow, *, all_items=False):
        """The owner's current deliveries inside a caller's unit of work (also used by the Telegram Signoffs bridge)."""
        context, _, rows = self._rows(context, uow, include_managed=all_items)
        now = instant(self.service.clock())
        awake = [r for r in rows if not snoozed(r['attention'], now)]
        visible = {'individual': {r['id']: r for r in awake if r['attention']['notify']},
                   'summary': {r['id']: r for r in awake if in_summary(r, now)}}
        deliveries = []
        for raw in uow.connection.execute('SELECT * FROM signoff_notifications WHERE owner_id=? AND dismissed_at IS NULL ORDER BY created_at,id', (context.principal_id,)):
            shown = visible[raw['kind']]
            items = [shown[i] for i in json.loads(raw['signoff_ids_json']) if i in shown]
            if items:
                deliveries.append({'id':raw['id'], 'kind':raw['kind'], 'created_at':raw['created_at'], 'items':items})
        return {'items':deliveries}

    def dismiss(self, context, identity):
        with self.database.transaction(operation="signoffs_notification_dismiss") as uow:
            context, _ = self._scopes(context,uow)
            self.service.app.ensure_writes_open(uow)
            row = uow.connection.execute('SELECT * FROM signoff_notifications WHERE id=? AND owner_id=?', (identity,context.principal_id)).fetchone()
            if not row:
                raise DomainError('not_found','Notification does not exist')
            uow.connection.execute('UPDATE signoff_notifications SET dismissed_at=COALESCE(dismissed_at,?) WHERE id=?', (self.service.clock(), identity))
        return {'dismissed':True}

    def snooze(self, context, identity, until):
        try:
            value = instant(until)
        except (ValueError, TypeError, AttributeError):
            raise DomainError('validation_error','Snooze requires a timestamp with timezone') from None
        if not isinstance(until,str) or not ('+' in until[10:] or until.endswith('Z')):
            raise DomainError('validation_error','Snooze requires a timestamp with timezone')
        now = instant(self.service.clock())
        if not now < value <= now + timedelta(days=30):
            raise DomainError('validation_error','Snooze must be in the next 30 days')
        with self.database.transaction(operation="signoffs_notification_snooze") as uow:
            context,_,rows = self._rows(context,uow)
            self.service.app.ensure_writes_open(uow)
            if identity not in {r['id'] for r in rows}:
                raise DomainError('not_found','Pending signoff does not exist')
            row = uow.connection.execute('SELECT signoff_id FROM signoff_attention WHERE signoff_id=?',(identity,)).fetchone()
            if not row:
                raise DomainError('invalid_transition','This signoff has no notification settings')
            uow.connection.execute('UPDATE signoff_attention SET snoozed_until=?,next_notify_at=?,updated_at=? WHERE signoff_id=?', (stamp(value),stamp(value),stamp(now),identity))
            uow.connection.execute('''UPDATE signoff_notifications SET dismissed_at=? WHERE owner_id=? AND kind='individual'
                AND dismissed_at IS NULL AND EXISTS(SELECT 1 FROM json_each(signoff_ids_json) WHERE value=?)''', (stamp(now),context.principal_id,identity))
        return {'signoff_id':identity,'snoozed_until':stamp(value)}

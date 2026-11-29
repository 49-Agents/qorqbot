"""Durable owner attention and in-app delivery. No agent wakes or external calls."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError, canonical_hash, new_id
from qorqut_operations.storage.repositories import decode_row
from .inputs import ACKNOWLEDGE_SQL, acknowledges
from .ports import ABSENT

EASTERN = ZoneInfo('America/New_York')

# The one owner selection of the notification tick; the read-only preflight and the transaction share this text.
ACTIVE_OWNERS_SQL = """SELECT DISTINCT p.id FROM principals p
    WHERE p.active=1 AND p.kind='human' AND EXISTS(
    SELECT 1 FROM installation i WHERE i.owner_principal_id=p.id)"""


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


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

    def _rows(self, context, uow, *, include_managed=False):
        context, projects = self._scopes(context, uow)
        rows = []
        for project in projects:
            scoped = replace(context, project_id=project['id'], review_project_id=project['id'])
            clause, params = self.service._visibility(scoped,uow)
            if not include_managed and self.service.ports.management is not ABSENT:
                clause += ' AND NOT ('+self.service.ports.management.managed_input_sql+')'
            found = uow.connection.execute(f'''SELECT s.* FROM signoffs s WHERE {clause}
                AND s.review_project_id IS ?
                AND s.state='pending' AND s.superseded_by_id IS NULL ORDER BY s.created_at,s.id''', [*params, project['id']])
            for raw in found:
                row = self.service._dto(decode_row(raw), uow, detail=False)
                row.update(project_slug=project['slug'], project_name=project['name'])
                rows.append(row)
        return context, projects, rows

    def scheduled_rows(self, context, uow):
        """The scheduled Signoffs the owner still has to read, in every scope they can see.

        One waiting for its time, one that ran, or one that ended yellow (too late, never run, things changed, failed).
        One still to approve, one cancelled by someone else, and a replaced one are not here: the first is an ordinary
        decision and the others are gone."""
        context, projects = self._scopes(context, uow)
        rows = []
        for project in projects:
            scoped = replace(context, project_id=project['id'], review_project_id=project['id'])
            clause, params = self.service._visibility(scoped, uow)
            found = uow.connection.execute(f'''SELECT s.* FROM signoffs s WHERE {clause}
                AND s.review_project_id IS ? AND s.run_at IS NOT NULL AND s.superseded_by_id IS NULL
                AND (s.state IN ('approved','applied','failed','conflicted')
                     OR (s.state='cancelled' AND coalesce(json_extract(s.error_json,'$.code'),'')='approval_too_late'))
                ORDER BY s.run_at,s.id''', [*params, project['id']])
            for raw in found:
                row = self.service._dto(decode_row(raw), uow, detail=False)
                row.update(project_slug=project['slug'], project_name=project['name'])
                rows.append(row)
        return rows

    def scheduled_today(self, context, uow):
        """What is still waiting to run today, in the owner's zone (the last browser zone, else Settings), soonest first.

        One already approved for later or filed by policy counts; one still to approve is an ordinary decision and the
        summary already lists it. One that ran or ended is not scheduled to run any more."""
        from qorqut_operations import local_time
        zone = local_time.agent_zone()
        today = local_time.local(self.service.clock(), zone).date()
        items = []
        for row in self.scheduled_rows(context, uow):
            schedule = row['schedule'] or {}
            if schedule.get('state') != 'waiting' or schedule.get('needs_approval'):
                continue
            at = local_time.local(row['run_at'], zone)
            if at is None or at.date() != today:
                continue
            items.append({'id': row['id'], 'title': row['title'], 'at': row['run_at'],
                          'state': schedule.get('state'), 'project': row.get('project_name')})
        return sorted(items, key=lambda item: item['at'])

    def raise_ending(self, row, schedule, uow):
        """One urgent mark and one individual delivery for a scheduled ending that needs the owner now.

        The dashboard's existing urgent notice (the Signoff panel and the queue row read ``signoff_attention``) and its
        existing delivery toast and desktop alert (``signoff_notifications`` kind ``individual``) show it. One ending of
        an item is announced once. Never for "too late": that one is yellow alone."""
        reason = {"expired": "It did not run at its scheduled time.",
                  "failed": "It failed at its scheduled time.",
                  "not_confirmed": "Its result was not confirmed after its scheduled time.",
                  "conflicted": "Things changed at its scheduled time, so it did not run."}.get(schedule.get("state"))
        if reason is None:
            return False
        now = self.service.clock()
        self.service.inputs.attention(row["id"], {"notify": True, "urgent": True, "blocking": False,
                                                  "reason": reason, "deadline": None}, uow, once=True)
        owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
        if owner is None:
            return False
        uow.connection.execute("INSERT OR IGNORE INTO signoff_notifications(id,owner_id,delivery_key,kind,"
            "signoff_ids_json,created_at) VALUES(?,?,?,?,?,?)",
            (new_id(), owner[0], canonical_hash({"owner": owner[0], "signoff": row["id"],
                                                 "ending": schedule.get("state")}),
             "individual", json.dumps([row["id"]]), now))
        return True

    def acknowledge_ending(self, signoff_id, uow):
        """The owner acknowledged a scheduled ending: stop its alert and its one delivery.

        The queue's per-stage acknowledgement keeps the item out of the strip; this clears the urgent mark that reopens
        the panel and dismisses the individual delivery that shows the toast again on every page load."""
        owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
        if owner is None:
            return False
        now = self.service.clock()
        cleared = uow.connection.execute(
            "UPDATE signoff_attention SET notify=0, urgent=0, reason='', next_notify_at=NULL, updated_at=? "
            "WHERE signoff_id=? AND (notify=1 OR urgent=1)", (now, signoff_id)).rowcount
        dismissed = uow.connection.execute(
            "UPDATE signoff_notifications SET dismissed_at=? WHERE owner_id=? AND kind='individual' "
            "AND dismissed_at IS NULL AND EXISTS(SELECT 1 FROM json_each(signoff_ids_json) WHERE value=?)",
            (now, owner[0], signoff_id)).rowcount
        return bool(cleared or dismissed)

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
        if kind == 'summary':
            uow.connection.execute("UPDATE signoff_notifications SET dismissed_at=? WHERE owner_id=? AND kind='summary' AND dismissed_at IS NULL", (now, owner))
        else:
            uow.connection.execute("""UPDATE signoff_notifications SET dismissed_at=? WHERE owner_id=? AND kind='individual'
                AND dismissed_at IS NULL AND EXISTS(SELECT 1 FROM json_each(signoff_ids_json) WHERE value=?)""", (now, owner, rows[0]['id']))
        uow.connection.execute('''INSERT OR IGNORE INTO signoff_notifications(id,owner_id,delivery_key,kind,signoff_ids_json,created_at)
            VALUES(?,?,?,?,?,?)''', (new_id(),owner,key,kind,json.dumps([r['id'] for r in rows]),now))

    def _may_have_due_work(self, current, eastern):
        """Read-only and conservative: whether the tick below could deliver or schedule anything at this instant.

        Only the stored attention state, the clock and the owners' summary schedule are consulted. Visibility, management
        routing and each owner's scopes are not evaluated here because they can only narrow what the tick does, so a false
        positive merely enters the authoritative path and a false negative cannot happen. Anything unreadable counts as work.
        """
        with self.database.read() as uow:
            try:
                for a in uow.connection.execute(f"""SELECT a.urgent,a.blocking,a.next_notify_at,a.snoozed_until,
                        {ACKNOWLEDGE_SQL} AS once
                        FROM signoff_attention a JOIN signoffs s ON s.id=a.signoff_id
                        WHERE a.notify=1 AND s.state='pending' AND s.superseded_by_id IS NULL"""):
                    if a['snoozed_until'] and instant(a['snoozed_until']) > current:
                        continue
                    if (a['urgent'] or a['blocking'] or a['once']) and a['next_notify_at'] and instant(a['next_notify_at']) <= current:
                        return True
            except (ValueError, TypeError, AttributeError):
                return True
            if eastern.hour >= 8:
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
                    if not a['notify'] or (a.get('snoozed_until') and instant(a['snoozed_until']) > current):
                        continue
                    if a['urgent'] or a['blocking'] or acknowledges(row['input']):
                        if a.get('next_notify_at') and instant(a['next_notify_at']) <= current:
                            key = canonical_hash({'owner': owner, 'id': row['id'], 'due': a['next_notify_at']})
                            self._deliver(owner,'individual',[row],key,now,uow)
                            # Something to read is announced once and never joins the daily summary.
                            (once if acknowledges(row['input']) else due).add(row['id'])
                    else:
                        ordinary.append(row)
                if eastern.hour >= 8:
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

    def deliveries(self, context, *, all_items=False):
        with self.database.read() as uow:
            return self.deliveries_in(context, uow, all_items=all_items)

    def deliveries_in(self, context, uow, *, all_items=False):
        """The owner's current deliveries inside a caller's unit of work (also used by the Telegram Signoffs bridge)."""
        context, _, rows = self._rows(context, uow, include_managed=all_items)
        now = instant(self.service.clock())
        visible = {r['id']:r for r in rows if r['attention']['notify'] and
            (not r['attention'].get('snoozed_until') or instant(r['attention']['snoozed_until']) <= now)}
        # A scheduled item that ended without running as planned is delivered once, as an individual notice, although
        # it is no longer pending: its attention row says urgent and the item is still here to be read.
        for row in self.scheduled_rows(context, uow):
            if (row['schedule'] or {}).get('state') in ('expired', 'failed', 'not_confirmed', 'conflicted'):
                visible[row['id']] = row
        deliveries = []
        for raw in uow.connection.execute('SELECT * FROM signoff_notifications WHERE owner_id=? AND dismissed_at IS NULL ORDER BY created_at,id', (context.principal_id,)):
            items = [visible[i] for i in json.loads(raw['signoff_ids_json']) if i in visible]
            items = [r for r in items if bool(r['attention']['urgent'] or r['attention']['blocking'] or acknowledges(r['input']))
                     == (raw['kind']=='individual')]
            if items:
                deliveries.append({'id':raw['id'], 'kind':raw['kind'], 'created_at':raw['created_at'], 'items':items})
        # The daily summary says what is scheduled to run today as its own line; an individual notice does not.
        result = {'items': deliveries}
        if any(delivery['kind'] == 'summary' for delivery in deliveries):
            result['scheduled_today'] = self.scheduled_today(context, uow)
        return result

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

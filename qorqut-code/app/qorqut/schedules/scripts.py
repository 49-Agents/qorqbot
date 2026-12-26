"""A routine and its ``schedules`` row share the id. Methods run in the caller's unit of work; writes need a write unit."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.background.schedule import RoutineError, parse_cron, zone
from qorqut_operations.background.schedule import stamp as slot_stamp
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id
from qorqut_operations.routines import reads, runs
from qorqut_operations.storage.repositories import decode_row

from qorqut.schedules.schema import SCHEDULES
from qorqut.schedules.timing import prev_non_fold_slot, stamp, wall_slot_for

ARCHIVED_REASON = 'Its project is archived'
UNAVAILABLE_REASON = 'program not available'
GLOBAL_CAPABILITY = 'manage_global_routines'
STOPPABLE = ('queued', 'running', 'applying', 'waiting_signoff')
RETIRED_MESSAGE = 'Routine is retired'
_STATE = 's.revision, s.status, s.paused_reason, s.when_json, s.next_at, s.last_slot, s.updated_at'


def service_for(runtime):
    service = getattr(runtime, 'script_service', None)
    if service is None:
        raise DomainError('operation_unavailable', 'Routines are not available')
    return service


def slot_key(row, target):
    return {'namespace': row['namespace'], 'routine_id': row['id'], 'target_namespace': target or 'global'}


def _invalid(message):
    return DomainError('validation_error', message)


def _require_global(ctx):
    if GLOBAL_CAPABILITY not in ctx.global_capabilities:
        raise DomainError('forbidden', 'Global routines require the registered global capability')


def _rows(uow, clause, parameters, columns=_STATE):
    found = uow.connection.execute(
        f'SELECT r.*, {columns} FROM routines r JOIN {SCHEDULES} s ON s.id = r.id WHERE {clause}', parameters).fetchall()
    values = [decode_row(row) for row in found]
    for value in values:
        value['when'] = value.pop('when_json')
        value['timezone'] = value['when'].get('timezone')
    return values


class ScriptService:
    def __init__(self, routines, *, clock=None):
        self.routines = routines
        self.programs, self.authority = routines.programs, routines.authority
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def check(self, uow, ctx, definition, when, previous_routine_id=None):
        scope = definition.get('scope') or ('global' if ctx.project_id is None else 'project')
        if scope not in ('global', 'project'):
            raise _invalid('A routine is Global or belongs to a project')
        if scope == 'project' and ctx.project_id is None:
            raise _invalid('A project routine needs its project')
        project = None if scope == 'global' else ctx.project_id
        if scope == 'global':
            _require_global(ctx)
        if when is not None:
            if not isinstance(when, dict) or when.get('kind') != 'cron':
                raise _invalid('A routine runs on a cron time and a timezone')
            try:
                parse_cron(when['cron'])
                zone(when['timezone'])
            except (RoutineError, KeyError, TypeError) as exc:
                raise _invalid(str(exc)) from exc
            when = {'kind': 'cron', 'cron': when['cron'], 'timezone': when['timezone']}
        arguments = definition.get('arguments', {})
        if (definition['program'] in {'learnings.extract', 'learnings.extract_global'}
                and arguments.get('supersession_mode') == 'apply' and ctx.principal_kind != 'human'):
            raise DomainError('forbidden', 'Only the owner may configure automatic learning supersession')
        program = self.programs.require(definition['program'], available=False)
        if not program.routine_allowed:
            raise DomainError('forbidden', 'This program cannot be scheduled as a routine')
        status = definition.get('status', 'active')
        if status not in ('active', 'paused'):
            raise _invalid('A routine is active or paused')
        if not program.unavailable_reason:
            program.validate(arguments)
        elif status != 'paused':
            raise DomainError('operation_unavailable', program.unavailable_reason)
        target = definition.get('target', 'project' if project else 'root')
        if target not in ('project', 'each-project', 'root'):
            raise _invalid('Routine target is project, each-project or root')
        if (target == 'project') != (project is not None):
            raise _invalid('Routine target does not match its scope')
        if ('global' if target == 'root' else 'project') not in program.scope_kinds:
            raise _invalid('Registered program does not support this routine target')
        timeout = definition.get('timeout_seconds', program.timeout_seconds)
        if type(timeout) is not int or not 60 <= timeout <= 7200:
            raise _invalid('A routine timeout is 60 to 7,200 seconds')
        name = (definition.get('name') or '').strip()
        if not 1 <= len(name) <= 80:
            raise _invalid('A routine needs a name of 1 to 80 characters')
        previous = None if previous_routine_id is None else self._joined(uow, ctx, previous_routine_id)
        row = {'name': name, 'job_kind': definition['program'], 'arguments_json': arguments, 'target': target,
               'timeout_seconds': timeout, 'metadata': {'why': definition.get('why', '')}}
        return {'name': name, 'status': status, 'when': when, 'scope': scope, 'project': project,
                'previous': previous, 'row': row}

    def create(self, uow, ctx, definition, when, now=None):
        values = self.check(uow, ctx, definition, when)
        if values['when'] is None:
            raise _invalid('A routine needs a time')
        now_text = stamp(now or self.clock())
        identity = new_id()
        row, scope, project = values['row'], values['scope'], values['project']
        uow.repository('routines', project_id=project).insert({
            **{key: row[key] for key in ('name', 'target', 'job_kind', 'arguments_json', 'timeout_seconds')},
            'namespace': 'global' if project is None else project, 'id': identity, 'project_id': project,
            'scope': scope, 'metadata_json': row['metadata'], 'created_at': now_text})
        uow.repository(SCHEDULES, project_id=project).insert({
            'id': identity, 'scope': scope, 'project_id': project, 'name': values['name'],
            'created_by': ctx.principal_id, 'created_at': now_text, 'updated_by': ctx.principal_id,
            'updated_at': now_text, 'when_json': values['when'], 'occurrence_count': 0, 'next_at': None,
            'last_slot': None, 'action_kind': 'script', 'action_ref_json': {'routine_id': identity},
            'status': values['status'], 'paused_reason': None, 'paused_by': None, 'approval_json': None,
            'legacy_ref': None})
        return identity

    def _live(self, uow, ctx, routine_id):
        row = self._joined(uow, ctx, routine_id)
        if row['status'] == 'ended':
            raise DomainError('not_found', RETIRED_MESSAGE)
        return row

    def edit(self, uow, ctx, routine_id, definition, when=None, expected_revision=None, now=None):
        previous = self._live(uow, ctx, routine_id)
        if expected_revision is not None and previous['revision'] != expected_revision:
            raise DomainError('revision_conflict', 'Routine changed since it was read')
        definition = {**definition, 'scope': previous['scope']}
        values = self.check(uow, ctx, definition, when, routine_id)
        project, row = previous['project_id'], values['row']
        now_text = stamp(now or self.clock())
        metadata = previous.get('metadata_json') or {}
        why = definition['why'] if 'why' in definition else metadata.get('why', '')
        uow.repository('routines', project_id=project).update(
            {'namespace': previous['namespace'], 'id': routine_id},
            {**{key: row[key] for key in ('name', 'target', 'job_kind', 'arguments_json', 'timeout_seconds')},
             'metadata_json': {**metadata, 'why': why}})
        changes = {'name': row['name'], 'updated_by': ctx.principal_id, 'updated_at': now_text}
        if values['when'] is not None and values['when'] != previous['when']:
            # Cleared cursors make the engine take a new baseline, so a new time never fires at once.
            changes.update(when_json=values['when'], next_at=None, last_slot=None)
        if 'status' in definition and definition['status'] != previous['status']:
            changes['status'] = definition['status']
        uow.repository(SCHEDULES, project_id=project).update(routine_id, changes, expected_revision=previous['revision'])
        return routine_id

    def _joined(self, uow, ctx, routine_id):
        found = _rows(uow, 'r.id = ?', (routine_id,))
        if found:
            row = found[0]
            if row['project_id'] is None:
                _require_global(ctx)
            if row['project_id'] is None or ctx.project_id in (None, row['project_id']):
                return row
        raise DomainError('not_found', 'No routine has this id')

    def view(self, uow, ctx, routine_id):
        return self._view(self._joined(uow, ctx, routine_id))

    def _view(self, row):
        program = self.programs.get(row['job_kind'])
        metadata = row.get('metadata_json') or {}
        reason = {'unavailable': 'Imported scheduler progress has not been supplied',
                  'recovery_required': 'An unfinished legacy routine needs an owner disposition'
                  }.get(metadata.get('legacy_progress'))
        available = bool(program and not program['unavailable_reason'])
        return {**row, 'available': available,
                'unavailable_reason': program['unavailable_reason'] if program else 'Program is not registered',
                'scheduling_available': available and not reason, 'scheduling_unavailable_reason': reason,
                'program': row['job_kind'], 'arguments': row['arguments_json'], 'why': metadata.get('why', '')}

    def views(self, uow, ctx, args):
        project = None if args.get('scope') == 'global' else ctx.project_id
        if project is None:
            _require_global(ctx)
        clause = 'r.project_id IS ?' + ('' if args.get('include_ended') else " AND s.status != 'ended'")
        return [self._view(row) for row in _rows(uow, clause + ' ORDER BY r.created_at, r.id', (project,))]

    def runs(self, uow, ctx, args):
        return reads.history(uow, ctx, args, self.clock())

    def costs(self, uow, ctx, args):
        return reads.history(uow, ctx, {**args, 'costs': True}, self.clock())

    def manual_run(self, uow, ctx, routine_id):
        row = self._live(uow, ctx, routine_id)
        targets = runs.targets(row, ctx.allowed_project_ids, uow)
        if not targets:
            raise DomainError('forbidden', 'Routine has no authorized project targets')
        root = row['scope'] == 'global'
        builder = PlanBuilder(replace(ctx, project_id=None) if root else ctx, 'schedules_run_now',
                              {'routine_id': row['id']}, 'Run routine',
                              namespace='global' if root else 'project:' + (ctx.project_id or ''))
        group_id, added = new_id(), []
        for target in targets:
            if runs.active_job(uow, row['id'], target):
                raise DomainError('busy', 'Routine is already running or queued', retryable=True)
            added.append(runs.add_run(self.programs, builder, row, target, uow, group_id=group_id))
        apply_records(builder.ctx, builder.build(), uow)
        return {'routine_run_ids': [run_id for _, run_id in added], 'job_ids': [job_id for job_id, _ in added]}

    def stop(self, uow, ctx, routine_id, job_id, target_project_id=None):
        row = self._live(uow, ctx, routine_id)
        project = row['project_id']
        target = project if target_project_id is None else target_project_id
        if target is not None and (target not in ctx.allowed_project_ids or project not in (None, target)):
            raise DomainError('forbidden', 'Routine job target is outside this scope')
        jobs = uow.repository('jobs', project_id=target)
        job = jobs.get(job_id, required=True)
        if job['definition_ref_json'].get('routine_id') != row['id'] or job['state'] not in STOPPABLE:
            raise DomainError('revision_conflict', 'Routine job is no longer stoppable')
        if {'outputs', 'dispatch_intent'} & set(job['result_json'] or {}):
            raise DomainError('invalid_transition',
                              'Prepared application or external dispatch has begun; pending signoffs can be rejected separately')
        jobs.update(job['id'], {'state': 'cancel_requested'}, expected_revision=job['revision'])
        return {'routine_id': row['id'], 'job_id': job['id'], 'state': 'cancel_requested'}

    def runnable(self, uow, routine_id: str):
        """A DomainError message is the reason to pause the schedule."""
        found = _rows(uow, 'r.id = ?', (routine_id,), 's.revision, s.when_json')
        if not found:
            raise DomainError('not_found', 'Its routine is gone')
        value = found[0]
        program = self.programs.get(value['job_kind'])
        if program is None or program['unavailable_reason']:
            raise DomainError('operation_unavailable', UNAVAILABLE_REASON)
        if value['metadata_json'].get('legacy_progress') in {'unavailable', 'recovery_required'}:
            raise DomainError('operation_unavailable', 'Imported scheduler progress requires an owner disposition')
        try:
            self.programs.require(value['job_kind']).validate(value['arguments_json'])
        except DomainError as error:
            raise _invalid(error.message) from error
        context = self.worker_context(uow, value)
        eligible = [target for target in runs.targets(value, context.allowed_project_ids, uow)
                    if target is None or target in context.allowed_project_ids]
        if not eligible and value['scope'] == 'project':
            raise DomainError('operation_unavailable', ARCHIVED_REASON)
        # An each-project routine without any project stays active.
        kinds = {'global' if value['target'] == 'root' else 'project',
                 *('project' if target else 'global' for target in eligible)}
        if not kinds <= set(self.programs.require(value['job_kind']).scope_kinds):
            raise DomainError('forbidden', 'Routine program does not support its registered target')
        value.update(targets=eligible, context=context)
        return value

    def worker_context(self, uow, row):
        worker_id = self.authority.worker_id(row['job_kind'], uow)
        self.authority.require_worker(worker_id, None, uow)
        projects = frozenset(r[0] for r in uow.connection.execute('SELECT id FROM projects WHERE archived_at IS NULL'))
        return InvocationContext(Principal(worker_id, 'system', 'Routine program'), source='worker',
                                 project_id=row['project_id'], allowed_project_ids=projects)

    def baseline(self, uow, row, now):
        when = row['when']
        slot = prev_non_fold_slot(when['cron'], now, when['timezone'])
        values = {'schedule_revision': row['revision'], 'slot': slot_stamp(slot),
                  'wall_slot': wall_slot_for(slot, when['timezone']), 'state_json': {'first_seen': True, 'done': True}}
        repo = uow.repository('routine_slots')
        for target in row['targets']:
            key = slot_key(row, target)
            prior = repo.get(key)
            if prior is None:
                repo.insert({**key, **values})
            else:
                repo.update(key, values, expected_revision=prior['revision'])

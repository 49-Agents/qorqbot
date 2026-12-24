"""Routines as ``script`` schedules: the plain service the tools, the dashboard reads and the script handler share.

A routine is a registered typed program run by the job workers, never a shell script. Its timing, status and firing log belong to
the schedule with the same id (``action_kind='script'``, ``action_ref_json={"routine_id": id}``); its program, arguments, target,
timeout and run history stay in ``routines`` / ``routine_runs`` / ``routine_slots`` / ``jobs``. Every method runs in the caller's
unit (a write for ``create``/``edit``/``stop``/``manual_run``/``baseline``, any for the reads) and holds the checks that the removed
``routines_*`` tools made, so a card at prepare (``check``) and the apply see one rule."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.background.schedule import RoutineError, parse_cron, zone
from qorqut_operations.background.schedule import stamp as slot_stamp
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id, plain
from qorqut_operations.routines import reads, runs
from qorqut_operations.storage.repositories import decode_row

from qorqut.schedules.schema import SCHEDULES
from qorqut.schedules.timing import next_non_fold_slot, prev_non_fold_slot

ARCHIVED_REASON = 'Its project is archived'
NO_PROJECT_REASON = 'It has no active project to run in'
UNAVAILABLE_REASON = 'program not available'
GLOBAL_CAPABILITY = 'manage_global_routines'
STOPPABLE = ('queued', 'running', 'applying', 'waiting_signoff')
RETIRED_MESSAGE = 'Routine is retired'


def service_for(runtime) -> 'ScriptService':
    """The runtime's script service (made when the routine programs are attached)."""
    service = getattr(runtime, 'script_service', None)
    if service is None:
        raise DomainError('operation_unavailable', 'Routines are not available')
    return service


class ScriptService:
    def __init__(self, routines, *, clock=None):
        self.routines = routines
        self.programs, self.authority = routines.programs, routines.authority
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # ----- the definition -----------------------------------------------------------------------------------------

    @staticmethod
    def _scope(ctx, definition):
        scope = definition.get('scope') or ('global' if ctx.project_id is None else 'project')
        if scope not in ('global', 'project'):
            raise DomainError('validation_error', 'A routine is Global or belongs to a project')
        if scope == 'project' and ctx.project_id is None:
            raise DomainError('validation_error', 'A project routine needs its project')
        return scope, (None if scope == 'global' else ctx.project_id)

    @staticmethod
    def _when(when):
        if not isinstance(when, dict) or when.get('kind') != 'cron':
            raise DomainError('validation_error', 'A routine runs on a cron time and a timezone')
        try:
            parse_cron(when['cron'])
            zone(when['timezone'])
        except (RoutineError, KeyError, TypeError) as exc:
            raise DomainError('validation_error', str(exc)) from exc
        return {'kind': 'cron', 'cron': when['cron'], 'timezone': when['timezone']}

    def check(self, uow, ctx, definition, when, previous_routine_id=None):
        """Every check ``create`` and ``edit`` make, writing nothing. Returns the values to store."""
        scope, project = self._scope(ctx, definition)
        if scope == 'global' and GLOBAL_CAPABILITY not in ctx.global_capabilities:
            raise DomainError('forbidden', 'Global routines require the registered global capability')
        when = self._when(when) if when is not None else None
        arguments = definition.get('arguments', {})
        if (definition['program'] in {'learnings.extract', 'learnings.extract_global'}
                and arguments.get('supersession_mode') == 'apply' and ctx.principal_kind != 'human'):
            raise DomainError('forbidden', 'Only the owner may configure automatic learning supersession')
        program = self.programs.require(definition['program'], available=False)
        if not program.routine_allowed:
            raise DomainError('forbidden', 'This program cannot be scheduled as a routine')
        status = definition.get('status', 'active')
        if status not in ('active', 'paused'):
            raise DomainError('validation_error', 'A routine is active or paused')
        if program.unavailable_reason:
            if status != 'paused':
                raise DomainError('operation_unavailable', program.unavailable_reason)
        else:
            program.validate(arguments)
        target = definition.get('target', 'project' if project else 'root')
        if target not in ('project', 'each-project', 'root'):
            raise DomainError('validation_error', 'Routine target is project, each-project or root')
        if (project is not None and target != 'project') or (project is None and target == 'project'):
            raise DomainError('validation_error', 'Routine target does not match its scope')
        if ('global' if target == 'root' else 'project') not in program.scope_kinds:
            raise DomainError('validation_error', 'Registered program does not support this routine target')
        timeout = definition.get('timeout_seconds', program.timeout_seconds)
        if type(timeout) is not int or not 60 <= timeout <= 7200:
            raise DomainError('validation_error', 'A routine timeout is 60 to 7,200 seconds')
        name = (definition.get('name') or '').strip()
        if not name or len(name) > 80:
            raise DomainError('validation_error', 'A routine needs a name of 1 to 80 characters')
        previous = None
        if previous_routine_id is not None:
            previous = self._joined(uow, ctx, previous_routine_id)
        return {'name': name, 'status': status, 'when': when, 'scope': scope, 'project': project, 'previous': previous,
                'row': {'name': name, 'job_kind': definition['program'], 'arguments_json': arguments, 'target': target,
                        'timeout_seconds': timeout, 'metadata': {'why': definition.get('why', '')}}}

    def create(self, uow, ctx, definition, when, now=None):
        values = self.check(uow, ctx, definition, when)
        if values['when'] is None:
            raise DomainError('validation_error', 'A routine needs a time')
        now_text = slot_stamp_micro(now or self.clock())
        identity = new_id()
        scope, project = values['scope'], values['project']
        uow.repository('routines', project_id=project).insert({
            'namespace': 'global' if project is None else project, 'id': identity, 'project_id': project, 'scope': scope,
            'name': values['name'], 'target': values['row']['target'], 'job_kind': values['row']['job_kind'],
            'arguments_json': values['row']['arguments_json'], 'timeout_seconds': values['row']['timeout_seconds'],
            'metadata_json': values['row']['metadata'], 'created_at': now_text})
        uow.repository(SCHEDULES, project_id=project).insert({
            'id': identity, 'scope': scope, 'project_id': project, 'name': values['name'], 'created_by': ctx.principal_id,
            'created_at': now_text, 'updated_by': ctx.principal_id, 'updated_at': now_text, 'when_json': values['when'],
            'occurrence_count': 0, 'next_at': None, 'last_slot': None, 'action_kind': 'script',
            'action_ref_json': {'routine_id': identity}, 'status': values['status'], 'paused_reason': None, 'paused_by': None,
            'approval_json': None, 'legacy_ref': None})
        return identity

    def edit(self, uow, ctx, routine_id, definition, when=None, expected_revision=None, now=None):
        previous = self._joined(uow, ctx, routine_id)
        if previous['status'] == 'ended':
            raise DomainError('not_found', RETIRED_MESSAGE)
        if expected_revision is not None and previous['revision'] != expected_revision:
            raise DomainError('revision_conflict', 'Routine changed since it was read')
        definition = {**definition, 'scope': previous['scope']}
        values = self.check(uow, ctx, definition, when, routine_id)
        project = previous['project_id']
        now_text = slot_stamp_micro(now or self.clock())
        row = values['row']
        why = definition['why'] if 'why' in definition else (previous.get('metadata_json') or {}).get('why', '')
        uow.repository('routines', project_id=project).update(
            {'namespace': previous['namespace'], 'id': routine_id},
            {'name': row['name'], 'target': row['target'], 'job_kind': row['job_kind'], 'arguments_json': row['arguments_json'],
             'timeout_seconds': row['timeout_seconds'],
             'metadata_json': {**(previous.get('metadata_json') or {}), 'why': why}})
        changes = {'name': row['name'], 'updated_by': ctx.principal_id, 'updated_at': now_text}
        new_when = values['when']
        if new_when is not None and new_when != previous['when']:
            # A new time never fires at once: the engine starts it again from the baseline slot.
            changes.update(when_json=new_when, next_at=None, last_slot=None)
        if 'status' in definition and definition['status'] != previous['status']:
            changes['status'] = definition['status']
        uow.repository(SCHEDULES, project_id=project).update(routine_id, changes, expected_revision=previous['revision'])
        return routine_id

    # ----- reads --------------------------------------------------------------------------------------------------

    def _joined(self, uow, ctx, routine_id) -> dict:
        row = uow.connection.execute(
            f'SELECT r.*, s.revision, s.status, s.paused_reason, s.when_json, s.next_at, s.last_slot, s.updated_at '
            f'FROM routines r JOIN {SCHEDULES} s ON s.id = r.id WHERE r.id = ?', (routine_id,)).fetchone()
        if row is None:
            raise DomainError('not_found', 'No routine has this id')
        value = decode_row(row)
        if value['project_id'] is None:
            if GLOBAL_CAPABILITY not in ctx.global_capabilities:
                raise DomainError('forbidden', 'Global routines require the registered global capability')
        elif ctx.project_id is not None and value['project_id'] != ctx.project_id:
            raise DomainError('not_found', 'No routine has this id')
        value['when'] = value.pop('when_json')
        value['timezone'] = value['when'].get('timezone')
        return value

    def view(self, uow, ctx, routine_id) -> dict:
        return self._view(self._joined(uow, ctx, routine_id))

    def _view(self, row) -> dict:
        program = self.programs.get(row['job_kind'])
        progress = (row.get('metadata_json') or {}).get('legacy_progress')
        reason = {'unavailable': 'Imported scheduler progress has not been supplied',
                  'recovery_required': 'An unfinished legacy routine needs an owner disposition'}.get(progress)
        return {**row, 'available': bool(program and not program['unavailable_reason']),
                'unavailable_reason': program['unavailable_reason'] if program else 'Program is not registered',
                'scheduling_available': bool(program and not program['unavailable_reason'] and not reason),
                'scheduling_unavailable_reason': reason, 'program': row['job_kind'], 'arguments': row['arguments_json'],
                'why': (row.get('metadata_json') or {}).get('why', '')}

    def views(self, uow, ctx, args) -> list[dict]:
        project = None if args.get('scope') == 'global' else ctx.project_id
        if project is None and GLOBAL_CAPABILITY not in ctx.global_capabilities:
            raise DomainError('forbidden', 'Global routines require the registered global capability')
        clause, parameters = 'r.project_id IS ?', (project,)
        if not args.get('include_ended'):
            clause += " AND s.status != 'ended'"
        rows = uow.connection.execute(
            f'SELECT r.*, s.revision, s.status, s.paused_reason, s.when_json, s.next_at, s.last_slot, s.updated_at '
            f'FROM routines r JOIN {SCHEDULES} s ON s.id = r.id WHERE {clause} ORDER BY r.created_at, r.id', parameters).fetchall()
        values = []
        for row in rows:
            value = decode_row(row)
            value['when'] = value.pop('when_json')
            value['timezone'] = value['when'].get('timezone')
            values.append(self._view(value))
        return values

    def runs(self, uow, ctx, args) -> dict:
        return reads.history(uow, ctx, args, self.clock())

    def costs(self, uow, ctx, args) -> dict:
        return reads.history(uow, ctx, {**args, 'costs': True}, self.clock())

    # ----- runs by hand --------------------------------------------------------------------------------------------

    def _builder(self, ctx, row):
        target = replace(ctx, project_id=None) if row['scope'] == 'global' else ctx
        return PlanBuilder(target, 'schedules_run_now', {'routine_id': row['id']}, 'Run routine',
                           namespace='global' if row['scope'] == 'global' else 'project:' + (ctx.project_id or ''))

    def manual_run(self, uow, ctx, routine_id) -> dict:
        row = self._joined(uow, ctx, routine_id)
        if row['status'] == 'ended':
            raise DomainError('not_found', RETIRED_MESSAGE)
        targets = runs.targets(row, ctx.allowed_project_ids, uow)
        if not targets:
            raise DomainError('forbidden', 'Routine has no authorized project targets')
        builder = self._builder(ctx, row)
        group_id, job_ids, run_ids = new_id(), [], []
        for target in targets:
            if runs.active_job(uow, row['id'], target):
                raise DomainError('busy', 'Routine is already running or queued', retryable=True)
            job_id, run_id = runs.add_run(self.programs, builder, row, target, uow, group_id=group_id)
            job_ids.append(job_id)
            run_ids.append(run_id)
        apply_records(builder.ctx, builder.build(), uow)
        return {'routine_run_ids': run_ids, 'job_ids': job_ids}

    def stop(self, uow, ctx, routine_id, job_id, target_project_id=None) -> dict:
        row = self._joined(uow, ctx, routine_id)
        if row['status'] == 'ended':
            raise DomainError('not_found', RETIRED_MESSAGE)
        project = row['project_id']
        target_project = target_project_id if target_project_id is not None else project
        if target_project is not None and (target_project not in ctx.allowed_project_ids
                                           or project is not None and target_project != project):
            raise DomainError('forbidden', 'Routine job target is outside this scope')
        jobs = uow.repository('jobs', project_id=target_project)
        job = jobs.get(job_id, required=True)
        if job['definition_ref_json'].get('routine_id') != row['id'] or job['state'] not in STOPPABLE:
            raise DomainError('revision_conflict', 'Routine job is no longer stoppable')
        if 'outputs' in (job['result_json'] or {}) or 'dispatch_intent' in (job['result_json'] or {}):
            raise DomainError('invalid_transition', 'Prepared application or external dispatch has begun; pending signoffs can be rejected separately')
        jobs.update(job['id'], {'state': 'cancel_requested'}, expected_revision=job['revision'])
        return {'routine_id': row['id'], 'job_id': job['id'], 'state': 'cancel_requested'}

    # ----- for the handler ----------------------------------------------------------------------------------------

    def runnable(self, uow, routine_id: str) -> dict:
        """The routine as the script handler runs it, or a DomainError whose message is the reason the schedule is paused."""
        row = uow.connection.execute(
            f'SELECT r.*, s.revision, s.when_json FROM routines r JOIN {SCHEDULES} s ON s.id = r.id WHERE r.id = ?',
            (routine_id,)).fetchone()
        if row is None:
            raise DomainError('not_found', 'Its routine is gone')
        value = decode_row(row)
        value['when'] = value.pop('when_json')
        value['timezone'] = value['when'].get('timezone')
        program = self.programs.get(value['job_kind'])
        if program is None or program['unavailable_reason']:
            raise DomainError('operation_unavailable', UNAVAILABLE_REASON)
        if value['metadata_json'].get('legacy_progress') in {'unavailable', 'recovery_required'}:
            raise DomainError('operation_unavailable', 'Imported scheduler progress requires an owner disposition')
        try:
            self.programs.require(value['job_kind']).validate(value['arguments_json'])
        except DomainError as error:
            raise DomainError('validation_error', error.message) from error
        context = self.worker_context(uow, value)
        eligible = [t for t in runs.targets(value, context.allowed_project_ids, uow)
                    if t is None or t in context.allowed_project_ids]
        if not eligible and value['scope'] == 'project':
            raise DomainError('operation_unavailable', ARCHIVED_REASON)
        # An each-project routine with no project yet stays active: its slots pass with a firing row and nothing runs.
        kinds = {'global' if value['target'] == 'root' else 'project', *('project' if t else 'global' for t in eligible)}
        if not kinds <= set(self.programs.require(value['job_kind']).scope_kinds):
            raise DomainError('forbidden', 'Routine program does not support its registered target')
        value['targets'] = eligible
        value['context'] = context
        return value

    def worker_context(self, uow, row) -> InvocationContext:
        worker_id = self.authority.worker_id(row['job_kind'], uow)
        self.authority.require_worker(worker_id, None, uow)
        projects = frozenset(r[0] for r in uow.connection.execute('SELECT id FROM projects WHERE archived_at IS NULL'))
        return InvocationContext(Principal(worker_id, 'system', 'Routine program'), source='worker',
                                 project_id=row['project_id'], allowed_project_ids=projects)

    def baseline(self, uow, row, now) -> None:
        """A new or retimed schedule never fires at once: every target's cursor is set to the latest slot at or before ``now``."""
        when = row['when']
        slot = prev_non_fold_slot(when['cron'], now, when['timezone'])
        slot_text, wall = slot_stamp(slot), slot.astimezone(zone(when['timezone'])).strftime('%Y-%m-%dT%H:%M')
        repo = uow.repository('routine_slots')
        for target in row['targets']:
            key = {'namespace': row['namespace'], 'routine_id': row['id'], 'target_namespace': target or 'global'}
            values = {'schedule_revision': row['revision'], 'slot': slot_text, 'wall_slot': wall,
                      'state_json': {'first_seen': True, 'done': True}}
            prior = repo.get(key)
            if prior is None:
                repo.insert({**key, **values})
            else:
                repo.update(key, values, expected_revision=prior['revision'])


def slot_stamp_micro(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')

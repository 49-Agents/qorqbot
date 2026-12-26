from qorqut_operations.contracts import DomainError

from qorqut.schedules import scripts


def _service(runtime):
    return scripts.service_for(runtime)


def check(runtime, uow, ctx, definition: dict, when: dict | None, previous_id: str | None = None):
    _service(runtime).check(uow, ctx, definition, when, previous_id)


def create(runtime, uow, ctx, definition: dict, when: dict, now=None):
    return _service(runtime).create(uow, ctx, definition, when, now=now)


def edit(runtime, uow, ctx, routine_id: str, definition: dict, when: dict | None, expected_revision: int, now=None):
    _service(runtime).edit(uow, ctx, routine_id, definition, when, expected_revision, now=now)


def stop(runtime, uow, ctx, routine_id: str, job_id: str, target_project_id: str | None = None):
    return _service(runtime).stop(uow, ctx, routine_id, job_id, target_project_id)


def costs(runtime, uow, ctx, args: dict):
    return _service(runtime).costs(uow, ctx, args)


def manual_run(runtime, uow, ctx, routine_id: str):
    return _service(runtime).manual_run(uow, ctx, routine_id)


def runs(runtime, uow, ctx, args: dict):
    return _service(runtime).runs(uow, ctx, args)


def program_view(runtime, uow, ctx, routine_id: str):
    try:
        return dict(_service(runtime).view(uow, ctx, routine_id))
    except DomainError as error:
        if error.code != 'not_found':
            raise
        return {}


def routine_view(runtime, uow, ctx, schedule: dict):
    view = program_view(runtime, uow, ctx, schedule['id'])
    when = schedule['when_json'] or {}
    for key, other in (('program', 'job_kind'), ('job_kind', 'program')):
        view.setdefault(key, view.get(other))
    view.setdefault('why', (view.get('metadata_json') or {}).get('why', ''))
    copied = ('id', 'name', 'scope', 'project_id', 'status', 'revision', 'paused_reason', 'next_at', 'updated_at')
    view.update({key: schedule[key] for key in copied},
                namespace=view.get('namespace') or ('global' if schedule['scope'] == 'global' else schedule['project_id']),
                schedule=when.get('cron'), timezone=when.get('timezone'),
                created_at=view.get('created_at') or schedule['created_at'])
    return view

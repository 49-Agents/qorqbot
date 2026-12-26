from qorqut.domains.learnings.operations import EXTRACT_ARGUMENTS, LearningOperations
from qorqut.management.identity import configured_ordubashy
from qorqut.schedules.scripts import ScriptService
from qorqut.signoffs.privacy import PRIVATE_JOB_KINDS
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_context.integration.filing.programs import FilingPrograms
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.background.programs import Program
from qorqut_operations.background.service import BackgroundService
from qorqut_operations.contracts import DomainError
from qorqut_operations.routines.operations import RoutineOperations
from qorqut_operations.storage.quiescence import BoundedWriter

from .learnings import LearningProgram
from .models import ModelCalls
from .repository import repository_status

_LEARNING_TABLES = ('learning_candidates', 'learning_decisions', 'learning_scan_state', 'learning_runs',
                    'learning_history')
_GLOBAL = {'scope_kinds': ('global',), 'global_capabilities': ('read_global_context',)}
_STATUS_FIELDS = ('id', 'project_id', 'kind', 'state', 'created_at', 'updated_at', 'attempts', 'next_retry_at',
                  'initiated_by_principal_id')


def reads_whole_job(ctx, row, uow) -> bool:
    if ctx.principal_kind != 'agent' or row['initiated_by_principal_id'] == ctx.principal_id:
        return True
    return ctx.principal_id == configured_ordubashy(uow)


def _status_only(row, **extra):
    error = row.get('error_json')
    public = {key: row[key] for key in _STATUS_FIELDS}
    public['error_json'] = ({key: error[key] for key in ('code', 'retryable') if key in error}
                            if isinstance(error, dict) else None)
    return {'job': public, 'details_available': False, **extra}


def register_programs(programs, *, models=None, transcript_source=None, maintenance=None, tables=None,
                      backup_downloader=None):
    learning = LearningProgram(models or ModelCalls(None), transcript_source)

    def add(identity, arguments, run, outputs=(), resources=(), permissions=(), **options):
        programs.register(Program(identity, 1, arguments, run, dict.fromkeys((*outputs, *permissions), 'allow'),
                                  outputs, resources, **options))

    def external(identity, arguments, run, **options):
        add(identity, arguments, run, external=True, recover=run, **options)

    FilingPrograms().register(programs)
    # One Global learning stream: no project routine, job or worker membership exists for these.
    for identity in ('learnings.extract', 'learnings.extract_global'):
        add(identity, EXTRACT_ARGUMENTS, learning.run, ('learnings_record_batch',), _LEARNING_TABLES,
            timeout_seconds=7200, **_GLOBAL)
    from .backups import ARGUMENTS, BackupPullProgram
    external('backups.pull', ARGUMENTS, BackupPullProgram(backup_downloader).run, timeout_seconds=900)
    add('repository.status', schema({}), repository_status)
    if tables is not None:
        # Queued project jobs carry this registration's frozen digest, so it must not change.
        version = schema({'version_id': UUID}, ('version_id',))
        external('tables.version', version, tables.history.run)
        external('tables.global-version', version, tables.history.run, **_GLOBAL)
    if maintenance is not None:
        external('maintenance.nightly', schema({}), maintenance.run, timeout_seconds=1800, scope_kinds=('global',))
    return programs


def register_operations(runtime, programs, authority, *, clock=None):
    if programs is not runtime.programs or authority is not runtime.authority:
        raise ValueError("Routine operations use the runtime's one program registry and background authority")
    if getattr(runtime, 'background_operations', None) is not None:
        routines, learnings = runtime.background_operations
        if clock is not None:
            routines.clock = runtime.script_service.clock = clock
        return routines, learnings
    routines = RoutineOperations(programs, authority, clock=clock)
    runtime.script_service = ScriptService(routines, clock=clock)
    learnings = LearningOperations(runtime.application, programs, authority,
                                   documents=runtime.domains.documents).register()

    def job_get(ctx, args, options, uow):
        project_id = None if args.get('scope') == 'global' else ctx.project_id
        row = uow.repository('jobs', project_id=project_id).get(args['job_id'], required=True)
        if row['kind'] in PRIVATE_JOB_KINDS:
            # Recipient and text are frozen in the job; no agent, not even the proposer, reads them.
            installation = uow.repository('installation').get('service')
            if ctx.principal_kind == 'human' and installation and installation['owner_principal_id'] == ctx.principal_id:
                return {'job': row, 'details_available': True}
            if ctx.principal_kind != 'agent':
                raise DomainError('forbidden', 'Private job details require the installation owner')
            return _status_only(row)
        filing = runtime.domains.documents.job_filing(uow, ctx, row)
        extra = {} if filing is None else {'filing': filing}
        if not reads_whole_job(ctx, row, uow):
            return _status_only(row, **extra)
        return {'job': row, 'details_available': True, **extra}

    runtime.registry.register(OperationDescriptor(
        'jobs_get', schema({'job_id': UUID, 'scope': {'enum': ['project', 'global']}}, ['job_id']),
        effect_kind='read', supports_signoff=False, scope_kinds={'project', 'global'},
        resolve_namespace=lambda c, a: 'global' if a.get('scope') == 'global' else 'project:' + c.project_id,
        global_capability='manage_global_routines', read=job_get,
        description=instruction_text('integration-inspect-a-scoped-background-job-the-initiating-agent')))
    runtime.background_operations = (routines, learnings)
    return routines, learnings


def attach_background(runtime, programs, *, model_client_factory=None, transcript_source=None, clock=None,
                      maintenance=None, backup_downloader=None):
    if runtime.background is not None:
        raise ValueError('Background service is already attached')
    if programs is not runtime.programs:
        raise ValueError("Background attachment uses the runtime's one program registry")
    register_programs(programs, models=ModelCalls(model_client_factory), transcript_source=transcript_source,
                      maintenance=maintenance, tables=runtime.domains.tables, backup_downloader=backup_downloader)
    authority = runtime.authority
    runtime.policy.worker_profiles = authority.worker_profiles
    runtime.policy.job_consequence_verifier = authority.verify_consequence
    runtime.policy.job_plan_validator = authority.validate_plan
    from qorqut.overseer.due import register_program as register_overseer_due
    register_overseer_due(runtime, programs)
    routines, learnings = register_operations(runtime, programs, authority, clock=clock)
    # Queue routing is captured once from the registered programs, so callers cannot reroute queued work.
    queues = {}
    for program in programs:
        if program.background_queue != 'general':
            queues.setdefault(program.background_queue, []).append(program.id)
    background = BackgroundService(runtime.application, programs, authority, locks=runtime.locks, clock=clock,
                                   queues=queues)
    background.routines, background.learnings = routines, learnings
    runtime.background = background
    if runtime.recovery_quiescer is not None:
        runtime.recovery_quiescer.background = BoundedWriter(background, 'background',
                                                             running=lambda service: service.is_running())
    return background

"""A real store with the real schedule engine (script handler) and background service over one synthetic Global program.

``build`` gives the database, the program registry, authority, routine operations, script service, engine and background service;
``routine`` saves an active every-minute routine for the program; ``tick`` passes time to the engine and returns the job ids it
queued; ``WriteUnits`` counts the write units a database opens.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

from qorqut_operations.application import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.background.authority import BackgroundAuthority
from qorqut_operations.background.programs import Program, ProgramRegistry, ProgramResult
from qorqut_operations.background.service import BackgroundService
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal, new_id
from qorqut_operations.routines.operations import RoutineOperations
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths

from qorqut.composition.assembly import host_assembly
from qorqut.schedules.engine import ScheduleEngine
from qorqut.schedules.scripts import ScriptService
from qorqut.service.changes import ChangeFeed

from db_template import initialize_target

PROGRAM = 'example.idle_check'
# A second program on its own queue, as a provider's programs are routed to theirs.
OTHER_PROGRAM, OTHER_QUEUE = 'example.provider_check', 'provider'
WRITES = ('INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'BEGIN IMMEDIATE')


class Policy:
    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision('allow', 'test', {})


class WriteUnits:
    """Counts the write units a database opens, by entry point and operation, and the write statements it runs.

    ``write_if_needed`` opens a unit without SQLite's writer and takes it with the first write statement, so a unit of
    it that runs no write statement never held the writer; the statements are counted to tell the two apart."""

    def __init__(self, database):
        self.opened, self.statements = [], []
        for name in ('transaction', 'write_if_needed'):
            original = getattr(database, name)

            def entry(*args, _name=name, _original=original, **kwargs):
                self.opened.append((_name, kwargs.get('operation')))
                return _original(*args, **kwargs)
            setattr(database, name, entry)
        acquire = database._acquire

        def traced():
            connection = acquire()
            connection.set_trace_callback(self._statement)
            return connection
        database._acquire = traced

    def _statement(self, sql):
        if sql.lstrip().upper().startswith(WRITES):
            self.statements.append(sql.split(None, 2)[:2])

    def take(self):
        taken = (self.opened, self.statements)
        self.opened, self.statements = [], []
        return taken


def build(root, *, clock=None, run=None, scope_kinds=('global',)):
    clock = clock or (lambda: datetime(2026, 11, 1, 9, 0, 30, tzinfo=timezone.utc))
    database = initialize_target(Database(root / 'operations.sqlite', assembly=host_assembly(ChangeFeed())))
    owner = new_id()
    programs = ProgramRegistry()
    calls = []

    def default_run(control, arguments):
        calls.append(arguments)
        return ProgramResult()
    for identity, queue in ((PROGRAM, 'general'), (OTHER_PROGRAM, OTHER_QUEUE)):
        programs.register(Program(identity, 1, {'type': 'object', 'additionalProperties': False}, run or default_run,
                                  scope_kinds=scope_kinds, background_queue=queue))
    programs.freeze()
    authority = BackgroundAuthority(database, programs)
    with database.transaction() as uow:
        uow.repository('principals').insert({'id': owner, 'kind': 'human', 'display_name': 'owner'})
        uow.repository('installation').insert({'id': 'service', 'installation_id': new_id(), 'owner_principal_id': owner})
        authority.register_workers(uow)
    application = Application(database, OperationRegistry(), policy=Policy())
    routines = RoutineOperations(programs, authority, clock=clock)
    service = ScriptService(routines, clock=lambda: state.now)
    state = SimpleNamespace(now=clock())
    background = BackgroundService(application, programs, authority, locks=LockPaths.under(root / 'locks'),
                                   clock=clock, queues={OTHER_QUEUE: [OTHER_PROGRAM]})
    runtime = SimpleNamespace(database=database, application=application, script_service=service, background=background)
    engine = ScheduleEngine(runtime, clock=lambda: state.now)

    def tick(now):
        """Pass time to ``now`` and run the engine once; the ids of the jobs it queued."""
        state.now = now
        return [job for ref in engine.tick() for job in ref.get('job_ids', [])]
    return SimpleNamespace(database=database, programs=programs, authority=authority, routines=routines, service=service,
                           engine=engine, tick=tick, owner=owner, background=background, application=application, calls=calls,
                           clock=clock)


def context(fixture, project_id=None):
    return InvocationContext(Principal(fixture.owner, 'human', 'owner'), project_id=project_id, source='dashboard',
                             global_capabilities={'manage_global_routines'}, allowed_project_ids=_projects(fixture))


def _projects(fixture):
    with fixture.database.read() as uow:
        return frozenset(row[0] for row in uow.connection.execute('SELECT id FROM projects WHERE archived_at IS NULL'))


def routine(fixture, schedule='* * * * *', program=PROGRAM, *, target='root', project_id=None, name='Example'):
    """Save an active routine (and its script schedule) at the fixture's current time; its id."""
    definition = {'name': name, 'program': program, 'arguments': {}, 'target': target, 'timeout_seconds': 60}
    with fixture.database.transaction() as uow:
        return fixture.service.create(uow, context(fixture, project_id), definition,
                                      {'kind': 'cron', 'cron': schedule, 'timezone': 'UTC'})


def project(fixture, slug, *, archived=False):
    identity = new_id()
    with fixture.database.transaction() as uow:
        uow.repository('projects').insert({'id': identity, 'slug': slug, 'name': slug, 'workspace': slug,
                                           **({'archived_at': '2026-10-01T00:00:00Z'} if archived else {})})
    return identity


def rows(database, sql, *args):
    with database.read() as uow:
        return [dict(row) for row in uow.connection.execute(sql, args)]

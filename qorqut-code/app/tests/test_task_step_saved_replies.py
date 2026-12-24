"""Current access on the saved replies of the four ``tasks_step_*`` operations.

A call repeated with its key is answered from the saved reply. That reply carries evidence, hook texts, step texts and
hints, so it is returned only to a caller who may still take the action on the Task. A caller who has lost that access
is answered exactly as a new call would be. A repeat never runs the action, the check tool or a hook again. Contexts are
built from the stored profile and the active projects at the time of each call, as a host builds them.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from qorqut.agents.task_plans import plan_key
from qorqut.domains.tasks.relocation import HostRelocation
from qorqut_agentic.runtime import ExecutionResult
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal, plain
from qorqut_operations.global_agents import effective_project_ids
from qorqut_operations.project_lifecycle import owner_project_ids
from qorqut_operations.storage.receipts import IdempotencyReceipts

from test_single_source import STAMP, profile
from test_step_runner import SAY, VERIFY, RunnerFixture

# Words a saved reply carries and a refusal must not.
EVIDENCE, SAID, WRITTEN, REASON = 'mark-evidence', 'mark-said-by-tool', 'mark-hook-text', 'mark-reason'
ONE, TWO, THREE, ADDED, FEEDBACK = 'mark-step-one', 'mark-step-two', 'mark-step-three', 'mark-added', 'mark-feedback'
MARKERS = (EVIDENCE, SAID, WRITTEN, REASON, ONE, TWO, THREE, ADDED, FEEDBACK)
HOOK = [{'tool': SAY}, {'text': WRITTEN}]


class Operation:
    """One ``tasks_step_*`` call on a fresh plan, and the call that is open next."""

    def __init__(self, name, plan, arguments, tools, hooks, following, carries):
        self.name, self.plan, self.arguments = name, plan, arguments
        self.tools, self.hooks, self.following, self.carries = tools, hooks, following, carries


OPERATIONS = {item.name: item for item in (
    Operation('done', [{'text': ONE, 'notify': 'done', 'check': {'kind': 'tool', 'tool': VERIFY},
                        'hooks': {'done': HOOK}}, TWO],
              {'step_id': 's1', 'note': EVIDENCE}, ['verify', 'say'], 2, {'step_id': 's2'}, (EVIDENCE, ONE)),
    Operation('add', [ONE, TWO], {'text': ADDED, 'after': 's1'}, [], 0, {'text': THREE, 'after': 's1'}, (ADDED, ONE, TWO)),
    Operation('skip', [{'text': ONE, 'hooks': {'skipped': HOOK}}, TWO], {'step_id': 's1', 'reason': REASON}, ['say'], 2,
              {'step_id': 's2', 'reason': REASON}, (REASON, ONE)),
    Operation('confirm', [{'text': ONE, 'check': {'kind': 'review'}, 'hooks': {'approved': HOOK}},
                          {'text': TWO, 'check': {'kind': 'review'}}, THREE],
              {'step_id': 's1', 'approved': True}, ['say'], 2, {'step_id': 's2', 'approved': True}, (ONE, TWO)))}

WORKED = (('done', 'worker'), ('add', 'worker'), ('done', 'lead'), ('add', 'lead'), ('skip', 'lead'), ('confirm', 'lead'))


def whole(result):
    """The whole answer of a call, without the id of the request itself."""
    answer = plain(result.to_dict())
    answer.pop('request_id')
    return answer


class Tools:
    """The package tools of the plan: the check and the hook, each run recorded."""

    def __init__(self):
        self.calls, self.passes = [], True

    def execute(self, request):
        name = Path(request.code_path).stem
        self.calls.append(name)
        output = {'passed': self.passes, 'feedback': FEEDBACK} if name == 'verify' else {'text': SAID}
        return ExecutionResult('exited', exit_code=0, stdout=json.dumps(output).encode())


class SavedReplyFixture(RunnerFixture):
    def setUp(self):
        super().setUp()
        self.tools = Tools()
        self.plans.runner.runtimes = {'python': self.tools}
        self.acts, act = [], self.plans.runner.act

        def counted(home, ctx, action, arguments, **options):
            self.acts.append(action)
            return act(home, ctx, action, arguments, **options)
        self.plans.runner.act = counted
        self.key = str(uuid4())
        self.deputy = str(uuid4())
        self.alpha, self.beta = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.deputy, kind='agent', display_name='Deputy', active=1,
                                                     created_at=STAMP, updated_at=STAMP))
            uow.connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,'
                                   "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                                   (self.deputy, self.deputy, 'deputy', '/' + self.deputy, profile('ordubashy'),
                                    STAMP, STAMP))
            for identity, slug in ((self.alpha, 'alpha'), (self.beta, 'beta')):
                uow.repository('projects').insert({'id': identity, 'name': slug, 'slug': slug, 'workspace': slug})

    # -- calls -----------------------------------------------------------------------------------------------------

    def live(self, who):
        """The caller's context as it stands now."""
        with self.db.read() as uow:
            if who == self.owner:
                return InvocationContext(Principal(who, 'human'), global_capabilities={'read_global_context'},
                                         allowed_project_ids=owner_project_ids(uow.connection, who))
            row = uow.connection.execute('SELECT revision,profile_json FROM agent_profiles WHERE agent_id=?',
                                         (who,)).fetchone()
            projects = effective_project_ids(uow.connection, who)
        return InvocationContext(Principal(who, 'agent'), profile_revision=row['revision'],
                                 global_capabilities=set(json.loads(row['profile_json'])['scope']['global_capabilities']),
                                 allowed_project_ids=projects, session_registration_id='reg', inbox_session_id='session')

    def send(self, who, operation, arguments, route, revision=None):
        """A call that selects ``route``: ``'global'``, a project id, or ``None`` to name the Task alone."""
        options = {'idempotency_key': str(uuid4())}
        if route == 'global':
            arguments = {'scope': 'global', **arguments}
        elif route is not None:
            options['project_id'] = route
        if revision is not None:
            options['expected_revision'] = revision
        return self.app.invoke(self.live(who), operation, arguments, options)

    def step_call(self, who, name, task, route='global', key=None, arguments=None):
        options = {'idempotency_key': key or str(uuid4())}
        arguments = {'task_id': task['id'], **(OPERATIONS[name].arguments if arguments is None else arguments)}
        if route == 'global':
            arguments = {'scope': 'global', **arguments}
        elif route is not None:
            options['project_id'] = route
        return self.app.invoke(self.live(who), 'tasks_step_' + name, arguments, options)

    def who(self, role):
        return {'worker': self.worker, 'lead': self.lead, 'owner': self.owner}[role]

    # -- the situation ---------------------------------------------------------------------------------------------

    def row(self, task_id, project=None):
        with self.db.read() as uow:
            return uow.repository('tasks', project_id=project).get(task_id)

    def handed(self, plan, route='global'):
        """A delegated Task with ``plan``, in Global or in the project ``route``."""
        project = None if route == 'global' else route
        created = plain(self.ok(self.send(self.lead, 'tasks_create', {'title': f'Saved replies {uuid4()}'}, route)))['task']
        self.ok(self.send(self.lead, 'tasks_delegate', {'task_id': created['id'], 'worker_id': self.worker,
                                                        'brief': 'Do it.', 'plan': plan}, route, created['revision']))
        return dict(id=created['id'], key=plan_key(self.row(created['id'], project)), project=project)

    def coordinator(self):
        return self.rows("SELECT management_coordinator_id FROM installation WHERE id='service'")[0][0]

    def change(self, task, operation, arguments, route=None):
        """A Task write by whoever is the coordinator now."""
        route = route or task['project'] or 'global'
        revision = self.row(task['id'], None if route == 'global' else route)['revision']
        return self.ok(self.send(self.coordinator(), operation, {'task_id': task['id'], **arguments}, route, revision))

    def remove_plan(self, task, route=None):
        row = self.row(task['id'], route or task['project'])
        worker = row['worker_ids_json'][0]
        self.change(task, 'tasks_delegate', {'worker_id': worker, 'brief': 'Do it.', 'plan': []}, route)

    def close(self, task, route=None):
        self.change(task, 'tasks_complete', {'result': 'Done.'}, route)

    def prepared(self, name, route='global'):
        """A Task whose plan is ready for ``name``: for a confirmation the first step is handed in."""
        task = self.handed(OPERATIONS[name].plan, route)
        if name == 'confirm':
            self.ok(self.step_call(self.worker, 'done', task, route, arguments={'step_id': 's1', 'note': EVIDENCE}))
        return task

    def saved(self, who, name, task, route='global'):
        """The first, successful call under ``self.key``: exactly one action, its tools and its hooks, each once."""
        operation, acts, tools = OPERATIONS[name], len(self.acts), len(self.tools.calls)
        answer = self.step_call(who, name, task, route, self.key)
        self.ok(answer)
        self.assertEqual((self.acts[acts:], self.tools.calls[tools:]), ([name], operation.tools))
        self.assertEqual(sum(kind == 'hook' for step in self.effects(task)['steps'] for kind in step[4]), operation.hooks)
        text = json.dumps(whole(answer))
        # Only a caller on the agent side is handed the hook texts in the answer.
        carried = operation.carries + ((SAID, WRITTEN) if name == 'done' and who == self.worker else ())
        self.assertEqual([word for word in carried if word not in text], [], text)
        return whole(answer)

    def effects(self, task):
        """Everything an action, a check or a hook leaves behind."""
        run = self.plans.workflows().plan_run(task['key'])['run']
        return dict(acts=list(self.acts), tools=list(self.tools.calls),
                    steps=[(step['id'], step['state'], step['verification'], len(step.get('attempts', ())),
                            [record['kind'] for record in step.get('data', ())]) for step in run['steps']],
                    events=self.rows("SELECT event_type,summary FROM inbox_events WHERE source_type='tasks' AND source_id=? "
                                     "AND event_type LIKE 'plan_step%' ORDER BY id", task['id']))

    # -- the ways access is lost -------------------------------------------------------------------------------------

    def replace_worker(self, task, route=None):
        self.change(task, 'tasks_update', {'changes': {'worker_ids': [self.other]}}, route)

    def replace_coordinator(self, task=None, route=None):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (self.deputy,))

    def lose_capability(self, who):
        with self.db.transaction() as uow:
            row = uow.connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?', (who,)).fetchone()
            data = json.loads(row[0])
            data['scope']['global_capabilities'] = []
            uow.connection.execute('UPDATE agent_profiles SET profile_json=?, revision=revision+1 WHERE agent_id=?',
                                   (json.dumps(data), who))

    def archive(self, project):
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE projects SET archived_at=? WHERE id=?', (STAMP, project))

    def move(self, task, destination):
        """The Task, with its plan and worker, moved as ``tasks_move_to_project`` moves it."""
        source = task['project']
        self.tasks.relocation.adapters = (HostRelocation(self.app),)
        ctx = replace(self.live(self.owner), project_id=source, review_project_id=source)
        with self.db.transaction() as uow:
            inspection = self.tasks.relocation.inspect(ctx, uow, source, destination, [task['id']])
            self.assertEqual(inspection.blockers, [])
            self.tasks.relocation.apply(ctx, uow, source, destination, [task['id']], inspection.fingerprint(self.owner),
                                        move_id=str(uuid4()), at=STAMP)
        self.assertIsNone(self.row(task['id'], source))
        self.assertIsNotNone(self.row(task['id'], destination))

    # -- the two outcomes --------------------------------------------------------------------------------------------

    def assert_refused(self, result, code='forbidden'):
        self.assertEqual((result.status, (result.error or {}).get('code')), ('error', code), result.to_dict())
        self.assertIsNone(result.data)
        text = json.dumps(plain(result.to_dict()))
        self.assertEqual([word for word in MARKERS if word in text], [], text)

    def assert_refused_as_new(self, who, name, task, route, code='forbidden'):
        """The old key is answered exactly as a new key is, and neither carries anything of the saved reply."""
        fresh = self.step_call(who, name, task, route)
        self.assert_refused(fresh, code)
        repeated = self.step_call(who, name, task, route, self.key)
        self.assert_refused(repeated, code)
        self.assertEqual(whole(repeated), whole(fresh))

    def assert_saved(self, result, saved):
        self.assertEqual(whole(result), saved)


class LostAccessTests(SavedReplyFixture):
    """The caller's call succeeded; then the caller lost the access it needed."""

    def lose_and_repeat(self, name, role, loss, route='global', then=None, code='forbidden'):
        """``then`` changes the Task's state after the loss; ``code`` is what a new call is then refused with."""
        who, operation = self.who(role), OPERATIONS[name]
        task = self.prepared(name, route)
        saved = self.saved(who, name, task, route)
        self.assert_saved(self.step_call(who, name, task, route, self.key), saved)
        if name == 'confirm':
            self.ok(self.step_call(self.worker, 'done', task, route, arguments={'step_id': 's2', 'note': EVIDENCE}))
        loss(who, task)
        before = self.effects(task)
        # A new key is refused, also for the call that is open next and would succeed with access.
        self.assert_refused(self.step_call(who, name, task, route, arguments=operation.following))
        self.assert_refused_as_new(who, name, task, route)
        self.assertEqual(self.effects(task), before)
        if then is not None:
            then(task)
            before = self.effects(task)
            self.assert_refused_as_new(who, name, task, route, code)
            self.assertEqual(self.effects(task), before)

    def test_a_replaced_coordinator_who_is_now_the_worker_gets_no_saved_skip_or_confirmation(self):
        for name in ('skip', 'confirm'):
            with self.subTest(name):
                self.key = str(uuid4())
                with self.db.transaction() as uow:
                    uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'",
                                           (self.lead,))
                task = self.prepared(name)
                self.saved(self.lead, name, task)
                self.replace_coordinator()
                revision = self.row(task['id'])['revision']
                self.ok(self.send(self.deputy, 'tasks_update', {'task_id': task['id'], 'changes': {'worker_ids': [self.lead]}},
                                  'global', revision))
                before = self.effects(task)
                self.assert_refused_as_new(self.lead, name, task, 'global')
                self.assertEqual(self.effects(task), before)

    def assert_hint_is_withheld(self, plan, arguments, hint):
        task = self.handed(plan)
        data = plain(self.ok(self.step_call(self.worker, 'done', task, key=self.key, arguments=arguments)))
        self.assertIn(hint, data['hint'])
        self.replace_worker(task)
        before = self.effects(task)
        fresh = self.step_call(self.worker, 'done', task, arguments=arguments)
        refused = self.step_call(self.worker, 'done', task, key=self.key, arguments=arguments)
        self.assert_refused(refused)
        self.assertEqual(whole(refused), whole(fresh))
        self.assertNotIn(hint, json.dumps(whole(refused)))
        self.assertEqual(self.effects(task), before)

    def test_the_saved_feedback_of_a_failed_check_is_withheld(self):
        self.tools.passes = False
        self.assert_hint_is_withheld(OPERATIONS['done'].plan, {'step_id': 's1', 'note': EVIDENCE}, FEEDBACK)
        self.assertEqual(self.tools.calls, ['verify'])

    def test_the_saved_hint_of_a_step_handed_in_is_withheld(self):
        self.assert_hint_is_withheld(OPERATIONS['confirm'].plan, {'step_id': 's1', 'note': EVIDENCE},
                                     "waits for the coordinator's confirmation")


class KeptAccessTests(SavedReplyFixture):
    """A caller who still has access gets the saved reply, whatever has happened to the plan and the Task since."""

    def repeat_as_the_work_moves_on(self, name, role):
        who = self.who(role)
        task = self.prepared(name)
        saved = self.saved(who, name, task)

        def repeat():
            before = self.effects(task)
            self.assert_saved(self.step_call(who, name, task, key=self.key), saved)
            self.assertEqual(self.effects(task), before)
        repeat()
        for step in self.effects(task)['steps']:  # the plan goes on to its end
            if step[1] not in ('completed', 'skipped'):
                self.ok(self.step_call(self.lead, 'skip', task, arguments={'step_id': step[0], 'reason': 'Enough.'}))
        repeat()
        self.remove_plan(task)
        refused = self.step_call(who, name, task)
        self.assertIn('This Task has no plan', refused.error['message'])
        repeat()
        self.close(task)
        self.assertEqual(self.row(task['id'])['status'], 'done')
        repeat()


class MovedTaskTests(SavedReplyFixture):
    """The Task moved after the call. The saved reply is judged where the Task is now."""

    def move_and_repeat(self, name, start, route, loss=None, code='forbidden', close=False):
        """``start`` is where the Task begins (``'global'`` or a project), ``route`` what the call selects."""
        who = self.who('worker' if name in ('done', 'add') else 'lead')
        task = self.prepared(name, start)
        saved = self.saved(who, name, task, route)
        self.move(task, self.beta)
        before = self.effects(task)
        self.assert_saved(self.step_call(who, name, task, route, self.key), saved)
        self.assertEqual(self.effects(task), before)
        if loss is None:
            return
        loss(who, task)
        if close:
            self.close(task, self.beta)
        before = self.effects(task)
        # Access is lost where the Task is now.
        there = self.step_call(who, name, task, self.beta)
        if close:
            self.assertIn('This Task is closed', there.error['message'])
        else:
            self.assert_refused(there, code)
        # The old key and a new key, both sent as the first call was, get one answer.
        fresh = self.step_call(who, name, task, route)
        repeated = self.step_call(who, name, task, route, self.key)
        self.assertEqual(whole(repeated), whole(fresh))
        self.assertEqual((repeated.status, repeated.data), ('error', None), repeated.to_dict())
        text = json.dumps(whole(repeated))
        self.assertEqual([word for word in MARKERS if word in text], [], text)
        self.assertEqual(self.effects(task), before)

    def deny_in_beta(self, name):
        resolve = self.policy.resolve

        def denying(ctx, descriptor, targets, uow):
            if ctx.project_id == self.beta and descriptor.name == 'tasks_step_' + name:
                return PolicyDecision('deny', 'test')
            return resolve(ctx, descriptor, targets, uow)
        self.policy.resolve = denying


class SecondLookupTests(SavedReplyFixture):
    """A duplicate that finds the receipt only inside its write transaction: both calls miss the first lookup and run the
    action stage, and the one that commits first saves the reply that the other one is then given."""

    def overlap(self, name, start='global', route='global', lose=None):
        """The outer call, with the identical call made and committed between its action stage and its write."""
        who = self.who('worker' if name == 'done' else 'lead')
        task = self.prepared(name, start)
        lookups, seen, lookup = [], {}, IdempotencyReceipts.lookup

        def recorded(receipts, *arguments):
            found = lookup(receipts, *arguments)
            lookups.append(found is not None)
            return found

        def between():
            with ThreadPoolExecutor(1) as pool:  # another request, on its own thread as a host runs it
                seen['inner'] = pool.submit(self.step_call, who, name, task, route, self.key).result()
            seen['inner_lookups'] = list(lookups)
            if lose is not None:
                lose(task)
            seen['effects'], seen['mark'] = self.effects(task), len(lookups)
        self.interrupt('tasks_step_' + name, between)
        acts, tools = len(self.acts), len(self.tools.calls)
        with patch.object(IdempotencyReceipts, 'lookup', recorded):
            outer = self.step_call(who, name, task, route, self.key)
        # Nothing was found by the outer call's first lookup, nor by the inner call's (its first, its second and the one
        # in ``save``). The outer call's second lookup found the receipt.
        self.assertEqual(seen['inner_lookups'], [False, False, False, False])
        self.assertEqual(lookups[seen['mark']:], [True])
        # Both calls ran the action stage; the check tool and the hook ran once.
        self.assertEqual((self.acts[acts:], self.tools.calls[tools:]), ([name, name], OPERATIONS[name].tools))
        self.assertEqual(sum(kind == 'hook' for step in self.effects(task)['steps'] for kind in step[4]), 2)
        self.assertEqual(self.effects(task), seen['effects'])
        self.ok(seen['inner'])
        carried = OPERATIONS[name].carries + ((SAID, WRITTEN) if name == 'done' else ())
        self.assertEqual([word for word in carried if word not in json.dumps(whole(seen['inner']))], [])
        return who, task, seen['inner'], outer

    def assert_kept(self, name):
        _, _, inner, outer = self.overlap(name)
        self.assert_saved(outer, whole(inner))

    def assert_lost(self, name, lose, start='global', route='global'):
        who, task, _, outer = self.overlap(name, start, route, lose)
        self.assert_refused(outer)
        before = self.effects(task)
        fresh = self.step_call(who, name, task, route)
        self.assert_refused(fresh)
        self.assertEqual(whole(outer), whole(fresh))
        self.assertEqual(self.effects(task), before)

    def test_done_with_access_kept_returns_the_reply_the_other_call_saved(self):
        self.assert_kept('done')

    def test_skip_with_access_kept_returns_the_reply_the_other_call_saved(self):
        self.assert_kept('skip')

    def test_done_is_refused_when_the_worker_is_replaced_before_the_second_lookup(self):
        self.assert_lost('done', self.replace_worker)

    def test_skip_is_refused_when_the_coordinator_is_replaced_before_the_second_lookup(self):
        self.assert_lost('skip', self.replace_coordinator)

    def test_done_named_by_id_alone_is_refused_when_the_worker_is_replaced_before_the_second_lookup(self):
        self.assert_lost('done', self.replace_worker, route=None)

    def test_done_in_a_project_named_by_id_alone_is_refused_when_the_worker_is_replaced_before_the_second_lookup(self):
        self.assert_lost('done', self.replace_worker, start=self.alpha, route=None)


def case(cls, label, method, *arguments):
    def test(self):
        method(self, *arguments)
    test.__name__ = 'test_' + label
    assert not hasattr(cls, test.__name__), test.__name__
    setattr(cls, test.__name__, test)


def register():
    lost, kept, moved = LostAccessTests, KeptAccessTests, MovedTaskTests
    losses = {'worker_replacement': lambda self: lambda who, task: self.replace_worker(task),
              'coordinator_replacement': lambda self: lambda who, task: self.replace_coordinator(),
              'global_capability_loss': lambda self: lambda who, task: self.lose_capability(who),
              'project_archive': lambda self: lambda who, task: self.archive(task['project'])}

    def refused(self, name, role, loss, state=None):
        route = self.alpha if loss == 'project_archive' else 'global'
        then, code = None, 'forbidden'
        if state == 'closed':
            then, code = self.close, 'validation_error'
        elif state == 'without_a_plan':
            then, code = self.remove_plan, 'validation_error'
        self.lose_and_repeat(name, role, losses[loss](self), route, then, code)

    for name, role in WORKED:
        own = 'worker_replacement' if role == 'worker' else 'coordinator_replacement'
        for loss in (own, 'global_capability_loss', 'project_archive'):
            case(lost, f'{name}_by_the_{role}_is_refused_after_{loss}', refused, name, role, loss)
        for state in ('closed', 'without_a_plan'):
            case(lost, f'{name}_by_the_{role}_after_{own}_on_a_task_{state}', refused, name, role, own, state)
    for name in OPERATIONS:
        case(lost, f'{name}_by_the_owner_is_refused_after_project_archive', refused, name, 'owner', 'project_archive')
    for name, role in (*WORKED, *((name, 'owner') for name in OPERATIONS)):
        case(kept, f'{name}_by_the_{role}_returns_the_saved_reply', kept.repeat_as_the_work_moves_on, name, role)

    def travel(self, name, start, route, loss):
        start = self.alpha if start == 'alpha' else start
        route = self.alpha if route == 'alpha' else route
        role = 'worker' if name in ('done', 'add') else 'lead'
        replacement = ((lambda who, task: self.replace_worker(task, self.beta)) if role == 'worker'
                       else (lambda who, task: self.replace_coordinator()))
        lose = {None: None, 'replacement': replacement, 'replacement_and_close': replacement,
                'destination_archive': lambda who, task: self.archive(self.beta),
                'destination_denial': lambda who, task: self.deny_in_beta(name)}[loss]
        code = 'policy_denied' if loss == 'destination_denial' else 'forbidden'
        self.move_and_repeat(name, start, route, lose, code, loss == 'replacement_and_close')

    for name in OPERATIONS:
        for label, start, route in (('global_to_project', 'global', 'global'), ('project_to_project', 'alpha', 'alpha'),
                                    ('global_to_project_named_by_id_alone', 'global', None),
                                    ('project_to_project_named_by_id_alone', 'alpha', None)):
            case(moved, f'{name}_after_{label}_returns_the_saved_reply', travel, name, start, route, None)
            for loss in ('replacement', 'replacement_and_close'):
                case(moved, f'{name}_after_{label}_is_refused_after_{loss}', travel, name, start, route, loss)
        for label, route in (('selected', 'global'), ('named_by_id_alone', None)):
            for loss in ('destination_archive', 'destination_denial'):
                case(moved, f'{name}_{label}_is_refused_after_{loss}', travel, name, 'global', route, loss)


register()


if __name__ == '__main__':
    unittest.main()

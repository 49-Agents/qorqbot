"""Current access on the saved replies of the workflow run step operations.

A call repeated with its key is answered from the saved reply. That reply carries the run's steps, notes, context and hook
texts, so it is returned only to a caller who may still take the action on the run. A caller who has lost that access is
answered exactly as a new call would be. A repeat never runs the action, the check tool or a hook again.

The loss tested is the one the supported operations can leave a caller with: the coordinator becomes a global worker
(``agents_update``) and another coordinator is set up and configured (``agents_create``, ``management_coordinator_set``).
The rows those operations change are written here directly. The host's role rule for these operations is applied, and
contexts are refreshed from the stored profile inside a call, as the host's ``refresh_context`` does."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from qorqut_agentic.runtime import ExecutionResult
from qorqut_operations.contracts import InvocationContext, InvocationOptions, PolicyDecision, Principal, new_id, plain
from qorqut_operations.storage.receipts import IdempotencyReceipts

from qorqut.composition.policy import resolve_operation_policy
from test_workflow_run_steps import FLOW, StepCase

DONE, CONFIRM, SKIP, SUPPLY = ('workflow_step_done', 'workflow_step_confirm', 'workflow_step_skip', 'workflow_run_supply')
OPERATIONS = (DONE, CONFIRM, SKIP, SUPPLY)
NOTE, REASON, SAID, FOUND, AUDIENCE = 'mark-note', 'mark-reason', 'mark-said', 'mark-looked-up', 'mark-audience'
STEP_TEXTS = ('Gather the changes', 'Write the draft', 'Have the draft confirmed', 'Publish it')
MARKERS = (NOTE, REASON, SAID, FOUND, AUDIENCE, *STEP_TEXTS)


class Tools:
    """The package tools of the workflow, each run recorded."""

    def __init__(self):
        self.calls = []

    def execute(self, request):
        name = Path(request.code_path).stem
        self.calls.append(name)
        output = {'verify': {'passed': True, 'feedback': 'fine'}, 'say': {'text': SAID}, 'lookup': {'answer': FOUND}}[name]
        return ExecutionResult('exited', exit_code=0, stdout=json.dumps(output).encode())


class SavedReplyCase(StepCase):
    """Holds no test of its own."""

    def setUp(self):
        super().setUp()
        self.tools, self.acts = Tools(), []
        runner = self.operations.steps.runner
        runner.runtimes = {'python': self.tools}
        # The step runner works the engine through its own layer, so supplying is counted there.
        workflows = runner.workflows()
        act, supply = runner.act, workflows.supply_arguments

        def acted(home, ctx, action, arguments, **options):
            self.acts.append(action)
            return act(home, ctx, action, arguments, **options)

        def supplied(*arguments):
            self.acts.append('supply')
            return supply(*arguments)
        runner.act, workflows.supply_arguments = acted, supplied
        app, registry = self.runtime.application, self.runtime.registry
        allow = app.policy.resolve

        def resolve(ctx, descriptor, targets, uow):
            if descriptor.name in OPERATIONS and ctx.principal_kind == 'agent':
                role = self.profile(uow, ctx.principal_id)[1]['role']['id']
                if resolve_operation_policy(descriptor.name, {}, {}, registry, role_id=role, scope='global').mode == 'deny':
                    return PolicyDecision('deny', 'workflow_run_role')
            return allow(ctx, descriptor, targets, uow)
        app.policy.resolve = resolve

        def refresh(ctx, uow):
            if ctx.principal_kind != 'agent':
                return ctx
            revision, data = self.profile(uow, ctx.principal_id)
            return replace(ctx, profile_revision=revision,
                           global_capabilities=frozenset(data['scope']['global_capabilities']))
        app.context_resolver = refresh

    @staticmethod
    def profile(uow, identity):
        row = uow.connection.execute('SELECT revision,profile_json FROM agent_profiles WHERE agent_id=?', (identity,)).fetchone()
        return row['revision'], json.loads(row['profile_json'])

    # -- calls -----------------------------------------------------------------------------------------------------------

    def live(self, who):
        """The caller's context as it stands now."""
        if who == 'owner':
            return self.owner_ctx
        identity = {'agent': self.worker, 'lead': self.lead}[who]
        with self.runtime.database.read() as uow:
            revision, data = self.profile(uow, identity)
        return InvocationContext(Principal(identity, 'agent'), source='mcp', profile_revision=revision,
                                 global_capabilities=set(data['scope']['global_capabilities']))

    def send(self, who, operation, arguments, key=None):
        """The whole answer of a call, without the id of the request itself."""
        result = self.runtime.application.invoke(self.live(who), operation, {'scope': 'global', **arguments},
                                                 InvocationOptions(idempotency_key=key or new_id()))
        answer = plain(result.to_dict())
        answer.pop('request_id')
        return answer

    def good(self, who, operation, arguments, key=None):
        answer = self.send(who, operation, arguments, key)
        self.assertEqual(answer['status'], 'ok', answer)
        return answer

    # -- the situation ---------------------------------------------------------------------------------------------------

    def prepared(self, operation):
        """A running run on which ``operation`` is the next call: the run, that call's arguments and the call open after it."""
        run = self.running(FLOW)
        gather = {'run_id': run, 'step_id': 'gather', 'note': NOTE}
        supply = {'run_id': run, 'arguments': {'audience': AUDIENCE}}
        draft = {'run_id': run, 'step_id': 'draft', 'output': {'ok': True}, 'note': NOTE}
        if operation == DONE:
            return run, gather, (SUPPLY, supply)
        if operation == SKIP:
            return run, {'run_id': run, 'step_id': 'gather', 'reason': REASON}, (SUPPLY, supply)
        self.good('agent', DONE, gather)
        if operation == SUPPLY:
            return run, supply, (DONE, draft)
        self.good('agent', SUPPLY, supply)
        self.good('agent', DONE, draft)
        self.good('agent', DONE, {'run_id': run, 'step_id': 'approve', 'note': NOTE})
        return run, {'run_id': run, 'step_id': 'approve', 'approved': True}, (DONE, {'run_id': run, 'step_id': 'publish'})

    def effects(self, run):
        """Everything an action, a check or a hook leaves behind."""
        return dict(acts=list(self.acts), tools=list(self.tools.calls), engine=self.engine(run), events=self.events())

    def coordinator_becomes_a_worker(self):
        deputy = new_id()
        with self.runtime.database.transaction() as uow:
            _, data = self.profile(uow, self.lead)
            data['role'] = {'id': 'global-worker'}
            uow.connection.execute('UPDATE agent_profiles SET profile_json=?, revision=revision+1 WHERE agent_id=?',
                                   (json.dumps(data), self.lead))
            uow.repository('principals').insert({'id': deputy, 'kind': 'agent', 'display_name': 'Deputy'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': deputy, 'principal_id': deputy, 'name': 'deputy', 'workspace': '/deputy', 'status': 'active',
                'profile_json': {'name': 'deputy', 'status': 'active', 'role': {'id': 'ordubashy'}, 'runtime': 'claude-code',
                                 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
            uow.connection.execute("UPDATE installation SET management_coordinator_id=? WHERE id='service'", (deputy,))

    # -- the outcomes ----------------------------------------------------------------------------------------------------

    def assert_refused(self, answer, code):
        self.assertEqual((answer['status'], (answer.get('error') or {}).get('code')), ('error', code), answer)
        self.assertIsNone(answer.get('data'))
        text = json.dumps(answer)
        self.assertEqual([word for word in MARKERS if word in text], [], text)

    def assert_carries_the_run(self, answer):
        text = json.dumps(answer)
        self.assertEqual([word for word in STEP_TEXTS if word not in text], [], text)


class LostAccessTests(SavedReplyCase):
    """The coordinator's call succeeded; then the coordinator became a global worker."""

    def lose_and_repeat(self, operation, code):
        run, arguments, following = self.prepared(operation)
        key = new_id()
        saved = self.good('lead', operation, arguments, key)
        self.assert_carries_the_run(saved)
        self.assertEqual(self.send('lead', operation, arguments, key), saved)
        self.coordinator_becomes_a_worker()
        before = self.effects(run)
        fresh = self.send('lead', operation, arguments)
        repeated = self.send('lead', operation, arguments, key)
        self.assert_refused(fresh, code)
        self.assert_refused(repeated, code)
        self.assertEqual(repeated, fresh)
        self.assertNotEqual(self.send('lead', *following)['status'], 'ok')
        self.assertEqual(self.effects(run), before)

    def test_done_gives_a_former_coordinator_no_saved_reply(self):
        self.lose_and_repeat(DONE, 'forbidden')

    def test_supply_gives_a_former_coordinator_no_saved_reply(self):
        self.lose_and_repeat(SUPPLY, 'forbidden')

    def test_confirm_stays_refused_to_a_former_coordinator(self):
        self.lose_and_repeat(CONFIRM, 'policy_denied')

    def test_skip_stays_refused_to_a_former_coordinator(self):
        self.lose_and_repeat(SKIP, 'policy_denied')


class SecondLookupTests(SavedReplyCase):
    """A duplicate that finds the receipt only inside its write transaction: both calls miss the first lookup and run the
    action stage, and the one that commits first saves the reply that the other one is then given."""

    def interrupt(self, operation, between):
        """Run ``between`` once, after the engine change of the next ``operation`` call and before its write transaction."""
        descriptor = self.runtime.application.registry.get(operation)
        original, fired = descriptor.external, []

        def external(ctx, plan):
            original(ctx, plan)
            if not fired:
                fired.append(True)
                between()
        object.__setattr__(descriptor, 'external', external)
        self.addCleanup(object.__setattr__, descriptor, 'external', original)

    def overlap(self, operation, lose=None):
        """The outer call, with the identical call made and committed between its action stage and its write."""
        run, arguments, _ = self.prepared(operation)
        key, lookups, seen, lookup = new_id(), [], {}, IdempotencyReceipts.lookup

        def recorded(receipts, *given):
            found = lookup(receipts, *given)
            lookups.append(found is not None)
            return found

        def between():
            with ThreadPoolExecutor(1) as pool:  # another request, on its own thread as a host runs it
                seen['inner'] = pool.submit(self.send, 'lead', operation, arguments, key).result()
            seen['inner_lookups'] = list(lookups)
            if lose is not None:
                lose()
            seen['effects'], seen['mark'] = self.effects(run), len(lookups)
        self.interrupt(operation, between)
        acts, tools = len(self.acts), len(self.tools.calls)
        with patch.object(IdempotencyReceipts, 'lookup', recorded):
            outer = self.send('lead', operation, arguments, key)
        # Neither call found anything at first; the outer call's second lookup found the receipt.
        self.assertFalse(any(seen['inner_lookups']), seen['inner_lookups'])
        self.assertEqual(lookups[seen['mark']:], [True])
        # Both calls ran the action stage; the tool ran once.
        action, ran = {DONE: ('done', ['say']), SUPPLY: ('supply', ['lookup'])}[operation]
        self.assertEqual((self.acts[acts:], self.tools.calls[tools:]), ([action, action], ran))
        self.assertEqual(self.effects(run), seen['effects'])
        self.assertEqual(seen['inner']['status'], 'ok', seen['inner'])
        self.assert_carries_the_run(seen['inner'])
        return run, arguments, seen['inner'], outer

    def assert_kept(self, operation):
        _, _, inner, outer = self.overlap(operation)
        self.assertEqual(outer, inner)

    def assert_lost(self, operation):
        run, arguments, _, outer = self.overlap(operation, self.coordinator_becomes_a_worker)
        self.assert_refused(outer, 'forbidden')
        before = self.effects(run)
        self.assertEqual(outer, self.send('lead', operation, arguments))
        self.assertEqual(self.effects(run), before)

    def test_done_with_access_kept_returns_the_reply_the_other_call_saved(self):
        self.assert_kept(DONE)

    def test_supply_with_access_kept_returns_the_reply_the_other_call_saved(self):
        self.assert_kept(SUPPLY)

    def test_done_is_refused_when_the_coordinator_is_replaced_before_the_second_lookup(self):
        self.assert_lost(DONE)

    def test_supply_is_refused_when_the_coordinator_is_replaced_before_the_second_lookup(self):
        self.assert_lost(SUPPLY)


class KeptAccessTests(SavedReplyCase):
    """A caller who still has access gets the saved reply, however far the run has got since."""

    def repeat_as_the_run_moves_on(self, operation, who):
        run, arguments, following = self.prepared(operation)
        key = new_id()
        saved = self.good(who, operation, arguments, key)
        self.assert_carries_the_run(saved)

        def repeat():
            before = self.effects(run)
            self.assertEqual(self.send(who, operation, arguments, key), saved)
            self.assertEqual(self.effects(run), before)
        repeat()
        self.good('agent', *following)  # one more step
        repeat()
        for step in self.engine(run)['steps']:
            if step['state'] not in ('completed', 'skipped'):
                self.good('lead', SKIP, {'run_id': run, 'step_id': step['id'], 'reason': 'Enough.'})
        self.good('agent', 'workflow_run_finish', {'run_id': run, 'summary': 'Done.', 'output': {'url': 'fixture'}})
        self.assertEqual(self.record(run)['state'], 'done')
        # A new call is refused for the run's state; that takes nothing from a repeat.
        refused = self.send(who, operation, arguments)
        self.assertEqual(refused['error']['code'], 'invalid_transition', refused)
        repeat()


def case(label, *arguments):
    def test(self):
        self.repeat_as_the_run_moves_on(*arguments)
    test.__name__ = 'test_' + label
    setattr(KeptAccessTests, test.__name__, test)


for who, operations in (('agent', (DONE, SUPPLY)), ('lead', OPERATIONS), ('owner', OPERATIONS)):
    for operation in operations:
        case(f'{operation}_by_the_{who}_returns_the_saved_reply', operation, who)


if __name__ == '__main__':
    unittest.main()

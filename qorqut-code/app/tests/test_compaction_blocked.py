"""Recovery from a full context stops after two attempts: the blocked state, its one notice and its exits. The compaction
controller and the opener's gate are the real ones; the sessions are the fakes of ``test_native_compaction``."""
from datetime import timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import BLOCKED_TEXT
from qorqut.domains.compaction_handoff import stamp
from qorqut.instance_paths import InstancePaths
from qorqut.native_chat.chat import NativeChat
from qorqut.native_chat.compaction import OPENING_RECEIPT_SECONDS, CompactionController
from qorqut.native_chat.opener import SessionOpener
from qorqut.native_chat.session_commands import SessionCommands

from test_compaction_handoff import HandoffCase
from test_native_compaction import WORKER_OLD, Managed, Opener, Session

FRESH = tuple(f'00000000-0000-4000-8000-0000000000a{number}' for number in range(1, 6))


class Gate(SessionOpener):
    """The real opener up to the host: a replacement goes to the compaction fake, and an ordinary open is only recorded."""

    def __init__(self, runtime, fake):
        super().__init__(runtime, managed_of=lambda: fake.managed, probe=None, registry=None, locks=None, wake=lambda: None,
                         adopt=None, limits=lambda: (1.0, 0.0, 1.0), spawn=lambda target, *args: target(*args))
        self.fake, self.opens = fake, []

    def replace(self, *args, **kwargs):
        return self.fake.replace(*args, **kwargs)

    def _live(self, profile):
        return 'binding' if profile['agent_id'] in self.fake.managed.hosts else None

    def _bound(self, profile, text, key, new_conversation, deadline, total, **more):
        if self._live(profile) is None:
            self.opens.append((profile['agent_id'], text, new_conversation))
            self.fake.managed.hosts[profile['agent_id']] = Session(self.fake.session)
        return 'binding'


class BlockedTests(HandoffCase):
    def setUp(self):
        super().setUp()
        self.as_role('session')
        self.clock = 1000.0
        self.managed = Managed(self.lead)
        self.managed.snapshot = lambda agent_id: {}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        paths = InstancePaths(Path(folder.name).resolve(), {})
        for agent in (self.lead, self.worker):
            (paths.agent_workspace(agent) / '.qorqut').mkdir(parents=True)
        self.fake = Opener(self.managed, paths.operations / 'agents')
        self.runtime = NS(database=self.db, application=self.app, compaction_handoff=self.tool, paths=paths)
        self.gate = Gate(self.runtime, self.fake)
        self.runtime.native_chat = NS(managed=self.managed, opener=self.gate)
        self.controller = CompactionController(self.runtime, mode='on', clock=lambda: self.clock,
                                               spawn=lambda target, *args: target(*args))
        self.runtime.compaction = self.controller
        self.controller._context = lambda agent_id, uow: self.ctx(agent_id)
        self.controller._profile = lambda agent_id, uow: {'agent_id': agent_id}

    def as_role(self, role):
        """The fixture's agent holds this role (a session by default: the Learning Applier is not offered while Testing mode is off)."""
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id',?) WHERE agent_id=?",
                                   (role, self.worker))

    # -- what happens ---------------------------------------------------------------------------------------------------

    def step(self, times=1):
        for _ in range(times):
            self.clock += 6.0
            self.now += timedelta(seconds=6)
            self.controller.step()

    def dies(self, agent_id):
        """The running conversation ends a turn on a hard context error, and the controller reads it."""
        self.managed.hosts[agent_id].last_turn = {'status': 'error', 'error_kind': 'context_full', 'error': 'Prompt is too long'}
        self.step()

    def block(self, agent_id):
        """The conversation is too large: both asks die, it is replaced, and the fresh conversation dies too."""
        self.fake.sessions[agent_id] = FRESH[0]
        self.managed.hosts[agent_id] = session = Session(WORKER_OLD)
        self.dies(agent_id)
        for _ in range(2):
            session.end_turn()
            self.step()
        self.step(2)
        self.fake.sessions[agent_id] = FRESH[1]
        self.dies(agent_id)
        self.assertTrue(self.controller.blocked(agent_id))

    def unconfirmed(self, agent_id):
        """Both asks die and the conversation is replaced, but the fresh one never confirms the opening it was given."""
        self.fake.sessions[agent_id], self.fake.deliver = FRESH[0], False
        self.managed.hosts[agent_id] = session = Session(WORKER_OLD)
        self.dies(agent_id)
        for _ in range(2):
            session.end_turn()
            self.step()
        self.step()
        workspace, text = self.fake.workspaces / agent_id, self.fake.texts[-1]
        compaction_opening.release(workspace, compaction_opening.pending(workspace, FRESH[0], text), FRESH[0])
        self.clock += OPENING_RECEIPT_SECONDS
        self.step(2)
        self.assertTrue(compaction_opening.paused_uncertain(workspace))
        self.assertEqual(len(self.fake.replaced), 1)
        return self.managed.hosts[agent_id]

    def listed(self, agent_id):
        with self.db.read() as uow:
            return [message['id'] for message in self.tool.form(self.ctx(agent_id), uow)['messages']]

    def event(self, agent_id, actor_id, kind='note_added', *, after=1):
        """One pending inbox item of the agent, written ``after`` seconds from now."""
        with self.db.transaction() as uow:
            event = uow.connection.execute(
                'INSERT INTO inbox_events(project_id,source_type,source_id,source_revision,actor_id,event_type,summary,'
                "visibility_json,created_at) VALUES(NULL,'tasks',?,1,?,?,'Something','{}',?)",
                (self.pay, actor_id, kind, stamp(self.now + timedelta(seconds=after)))).lastrowid
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (agent_id, event))

    def notices(self):
        with self.db.read() as uow:
            return [tuple(row) for row in uow.connection.execute(
                'SELECT e.source_id,d.agent_id FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
                "WHERE e.event_type='context_blocked'")]

    def pending(self, agent_id):
        with self.db.read() as uow:
            return uow.connection.execute('SELECT COUNT(*) FROM inbox_deliveries WHERE agent_id=? AND acknowledged_at IS NULL',
                                          (agent_id,)).fetchone()[0]

    def chat_state(self, agent_id):
        chat = NS(managed=None, opener=self.gate, _account_problem=lambda found: None, _is_off=lambda agent: False)
        chat._is_blocked = lambda agent: NativeChat._is_blocked(chat, agent)
        return NativeChat._managed_summary(chat, {'agent_id': agent_id})

    def commands(self, agent_id):
        chat = NS(runtime=self.runtime, database=self.db, opener=self.gate, arbiter=NS(locks=lambda agent: mock.MagicMock()),
                  backend=NS(wake=lambda: None), _compaction_view_for_row=lambda row: {'id': row['id']},
                  _managed_session=lambda *args, **kwargs: ({'agent_id': agent_id, 'workspace': str(
                      self.runtime.paths.agent_workspace(agent_id))}, None))
        return SessionCommands(chat)

    # -- the tests ------------------------------------------------------------------------------------------------------

    def test_two_attempts_block_the_agent_with_one_notice_and_no_wake_opens_it(self):
        self.event(self.worker, self.owner, after=-60)
        self.block(self.worker)
        self.assertEqual((len(self.fake.replaced), self.managed.hosts, self.notices()), (1, {}, [(self.worker, self.lead)]))
        state = self.chat_state(self.worker)
        self.assertEqual((state['last_turn_status'], state['turn_error'], state['closed_text']), ('error', BLOCKED_TEXT, BLOCKED_TEXT))
        for source in ('inbox', 'attention', 'broadcast', 'direct_message'):
            with self.assertRaises(DomainError):
                self.gate.wake({'agent_id': self.worker}, source)
        self.assertFalse(self.gate.wakeable(self.worker))
        self.step(5)
        self.assertEqual((self.gate.opens, len(self.fake.replaced), len(self.notices()), self.pending(self.worker)), ([], 1, 1, 1))

    def test_a_completed_turn_in_the_fresh_conversation_resets_the_count(self):
        self.fake.sessions[self.worker] = FRESH[0]
        self.managed.hosts[self.worker] = session = Session(WORKER_OLD)
        self.dies(self.worker)
        for _ in range(2):
            session.end_turn()
            self.step()
        self.step(2)
        fresh = self.managed.hosts[self.worker]
        fresh.last_turn = {'status': 'completed'}
        self.step()
        self.dies(self.worker)
        self.assertEqual((self.controller.blocked(self.worker), len(fresh.sent), self.notices()), (False, 1, []))

    def test_a_new_owner_message_gets_one_attempt_with_the_bounded_opening(self):
        self.as_role('learning-applier')
        self.gate.offered = lambda agent: True
        opened = self.say('Keep the launch date.', 10)
        self.block(self.worker)
        long = self.say('x' * 5000, 120.5)        # after the block, before the next message
        self.gate.open({'agent_id': self.worker}, 'Shorter.', 'owner-key-0001')
        opening = self.fake.texts[-1]
        self.assertIn(f' …[cut: read all of it with conversation_history_get {long}]', opening)
        self.assertNotIn('x' * 3001, opening)
        self.assertNotIn('Shorter.', opening)                   # it follows as its own input, once
        self.assertEqual((self.gate.opens, self.fake.replaced[-1][1], self.managed.hosts[self.worker].sent), ([], FRESH[0], []))
        self.step()
        self.assertFalse(self.controller.blocked(self.worker))
        waiting = [row for row in self.rows() if not row['opened_at']]
        self.assertEqual(waiting, [])
        with self.db.read() as uow:
            listed = [message['id'] for message in self.tool.form(self.ctx(self.worker), uow)['messages']]
        self.assertIn(opened, listed)                            # left open before the block, and still listed
        self.fake.sessions[self.worker] = FRESH[2]
        self.dies(self.worker)
        self.assertEqual((self.controller.blocked(self.worker), len(self.notices()), len(self.fake.replaced)), (True, 2, 2))
        self.assertEqual(self.gate.wake({'agent_id': self.worker}, 'telegram'), 'waking')     # an owner source
        self.assertEqual(len(self.fake.replaced), 3)

    def test_an_agent_that_reads_by_id_gets_the_section_cap_after_a_block_and_names_no_search(self):
        self.as_role('learning-applier')
        self.gate.offered = lambda agent: True
        for number in range(2000):
            self.say(f'Request {number}. '.ljust(4000, 'x'), number / 100)
        self.block(self.worker)
        self.gate.wake({'agent_id': self.worker}, 'ordubashy', wait=True, force=True)
        opening = self.fake.texts[-1]
        section = opening[opening.index("THE OWNER'S MESSAGES"):opening.index('\n\nNO HANDOFF WAS FILED')]
        self.assertLessEqual(len(section), 120_000)
        self.assertIn('read one in full with conversation_history_get by the ID on its line.', section)
        self.assertIn('older messages are not listed, from ', section)
        self.assertNotIn('conversation_history_search', opening)

    def test_ordubashys_forced_wake_ends_the_block_in_the_same_way(self):
        self.block(self.worker)
        self.assertEqual(self.gate.wake({'agent_id': self.worker}, 'ordubashy', wait=True, force=True), 'live')
        self.assertIn('<qorqut-handoff>', self.fake.texts[-1])
        self.step()
        self.assertEqual((self.controller.blocked(self.worker), len(self.fake.replaced), self.gate.opens), (False, 2, []))
        self.dies(self.worker)
        self.assertEqual((self.controller.blocked(self.worker), len(self.notices()), len(self.fake.replaced)), (True, 2, 2))

    def test_a_blocked_ordubashy_shows_it_in_chat_and_sends_nothing(self):
        self.block(self.lead)
        self.assertEqual((self.chat_state(self.lead)['turn_error'], self.notices()), (BLOCKED_TEXT, []))

    def test_only_a_comment_the_owner_wrote_after_the_block_ends_it(self):
        self.event(self.worker, self.owner, after=-60)           # already pending when the block is set
        self.block(self.worker)
        self.event(self.worker, self.lead)                       # an agent's comment or relay
        self.step(3)
        self.assertEqual(len(self.fake.replaced), 1)
        self.event(self.worker, self.owner)
        self.step(3)
        self.assertEqual((self.controller.blocked(self.worker), len(self.fake.replaced), self.pending(self.worker)), (False, 2, 3))
        self.fake.sessions[self.worker] = FRESH[2]
        self.dies(self.worker)
        self.step(3)
        self.assertEqual((self.controller.blocked(self.worker), len(self.fake.replaced)), (True, 2))

    def test_an_unconfirmed_opening_expires_when_its_conversation_reaches_the_limit_and_the_handoff_is_asked_again(self):
        first = self.say('Keep the launch date.', 10)
        fresh = self.unconfirmed(self.worker)
        late = self.say('And book the car in.', 121)
        fresh.usage = {'tokens': 410_000, 'window': 1_000_000, 'at': 'now'}
        self.now += timedelta(minutes=5)
        self.step(2)
        request, = fresh.sent
        self.assertIn('Your context is nearly full.', request)
        self.assertEqual([request.count(text) for text in ('Keep the launch date.', 'And book the car in.')], [1, 1])
        self.assertEqual(self.listed(self.worker), [first, late])
        self.assertEqual((len(self.fake.texts), self.controller.blocked(self.worker)), (1, False))
        self.assertTrue(self.rows()[0]['opened_json']['expired'])
        self.assertFalse(compaction_opening.waiting(self.fake.workspaces / self.worker, None))

    def test_an_unconfirmed_opening_for_ordubashy_waits_until_520k_to_expire(self):
        self.say('Keep the launch date.', 10)
        fresh = self.unconfirmed(self.lead)
        fresh.usage = {'tokens': 410_000, 'window': 1_000_000, 'at': 'now'}
        self.now += timedelta(minutes=5)
        self.step(2)
        self.assertEqual(fresh.sent, [])
        self.assertIsNone(self.rows()[0]['opened_at'])
        fresh.usage = {'tokens': 520_000, 'window': 1_000_000, 'at': 'now'}
        self.step(2)
        self.assertEqual(len(fresh.sent), 1)
        self.assertTrue(self.rows()[0]['opened_json']['expired'])
        self.assertEqual(self.rows()[1]['request_json']['limit'], 520_000)

    def test_a_context_error_in_the_conversation_of_an_unconfirmed_opening_blocks_at_once(self):
        first = self.say('Keep the launch date.', 10)
        self.unconfirmed(self.worker)
        self.dies(self.worker)
        self.step(3)
        self.assertEqual((self.controller.blocked(self.worker), self.notices()), (True, [(self.worker, self.lead)]))
        self.assertEqual((len(self.fake.texts), self.worker in self.managed.hosts), (1, False))
        self.assertEqual(self.listed(self.worker), [first])
        self.fake.deliver, self.fake.sessions[self.worker] = True, FRESH[1]
        self.event(self.worker, self.owner)
        self.step(3)                                       # its exits work as for any block
        self.assertEqual((self.controller.blocked(self.worker), len(self.fake.texts)), (False, 2))

    def test_an_owner_signoff_answer_after_the_block_ends_it(self):
        self.block(self.lead)
        self.event(self.lead, self.owner, 'response_submitted')
        self.step(3)
        self.assertEqual((self.controller.blocked(self.lead), len(self.fake.replaced)), (False, 2))

    def test_a_new_conversation_after_a_failed_exit_leaves_no_compaction_behind(self):
        opened = self.say('Keep the launch date.', 10)
        self.block(self.worker)
        self.fake.fail = 'cli_unavailable'
        with self.assertRaises(DomainError):
            self.gate.open({'agent_id': self.worker}, 'Shorter.', 'owner-key-0003')
        self.gate.open({'agent_id': self.worker}, 'Start over.', 'owner-key-0004', True)
        chat = NS(runtime=self.runtime, _compaction_view_for_row=lambda row: row)
        with self.db.read() as uow:
            view = NativeChat._compaction_view(chat, uow, self.worker)
            listed = [message['id'] for message in self.tool.form(self.ctx(self.worker), uow)['messages']]
        self.assertEqual((self.controller.blocked(self.worker), view), (False, None))
        self.assertIn(opened, listed)
        self.fake.replace = mock.Mock(return_value=FRESH[2])
        self.commands(self.worker).clear(self.owner, self.worker, 'clear-key-0002')      # not refused

    def test_compact_ends_the_block_without_an_ask_and_carries_the_note_once(self):
        self.block(self.worker)
        result = self.commands(self.worker).compact(self.owner, self.worker, note='Only the invoice, nothing else.')
        self.assertTrue(result['started'])
        opening = self.fake.texts[-1]
        self.assertEqual((opening.count('Only the invoice, nothing else.'),
                          opening.count("THE OWNER'S NOTE WITH /compact, IN THEIR EXACT WORDS")), (1, 1))
        self.step()
        self.assertEqual((self.controller.blocked(self.worker), self.managed.hosts[self.worker].sent), (False, []))

    def test_clear_and_new_conversation_end_the_block_with_their_own_fresh_conversation(self):
        self.block(self.worker)
        self.fake.replace = mock.Mock(return_value=FRESH[2])     # /clear's replacement is not a handoff opening
        self.commands(self.worker).clear(self.owner, self.worker, 'clear-key-0001')
        self.assertFalse(self.controller.blocked(self.worker))
        self.managed.hosts[self.worker] = Session(FRESH[2])
        self.dies(self.worker)
        self.assertTrue(self.controller.blocked(self.worker))
        self.fake.session = FRESH[3]
        self.gate.open({'agent_id': self.worker}, 'Start over.', 'owner-key-0002', True)
        self.assertEqual((self.gate.opens, self.controller.blocked(self.worker)), ([(self.worker, 'Start over.', True)], False))
        self.dies(self.worker)
        self.assertTrue(self.controller.blocked(self.worker))


if __name__ == '__main__':
    unittest.main()

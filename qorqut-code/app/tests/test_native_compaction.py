"""Qorqut's own compaction of an agent's conversation: when the handoff is asked for, what happens when it is filed or
not, how the conversation is replaced, and how a flow continues after the service or the session went away. The filing tool and
its storage are real; the managed session and the opener are stand-ins."""
import contextlib
import json
import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import NAMESPACE_URL, uuid4, uuid5

from qorqut_operations.contracts import DomainError, Principal

from qorqut.bootstrap import compaction_opening
from qorqut.domains.compaction_handoff import ENDS_TURN, STOP_AFTER
from qorqut.instance_paths import InstancePaths
from qorqut.native_chat import compaction, projection
from qorqut.native_chat import background_left
from qorqut.native_chat.compaction import CompactionController, limit, transcript_tail

from test_compaction_handoff import START, STOPPED, HandoffCase

OLD, NEW = 'aaaaaaaa-0000-4000-8000-000000000001', 'bbbbbbbb-0000-4000-8000-000000000002'
WORKER_OLD, WORKER_NEW = 'cccccccc-0000-4000-8000-000000000003', 'dddddddd-0000-4000-8000-000000000004'


class Session:
    """One running session as its host answers for it."""

    def __init__(self, session, transcript=None):
        self.record, self.client, self.transcript = {'session_id': session}, self, transcript
        self.usage, self.phase, self.refuse, self.kind = None, 'idle', False, 'claude'
        self.last_turn = None
        self.sent, self.ledger, self.interrupts = [], {}, 0

    def status(self):
        return {'status': 'ok', 'state': 'ready', 'phase': self.phase, 'session_id': self.record['session_id'],
                'transcript_path': self.transcript, 'usage': self.usage, 'client': self.kind,
                'last_turn': self.last_turn}

    def send(self, text, message_uuid, steer=False):
        if self.refuse:
            return {'status': 'rejected', 'reason': 'host_busy'}
        if message_uuid not in self.ledger:
            self.ledger[message_uuid] = False
            self.sent.append(text)
            self.phase = 'working'
        return {'status': 'ok'}

    def lookup(self, message_uuid, fence=False):
        return {'status': 'ok', 'seen': message_uuid in self.ledger, 'finished': bool(self.ledger.get(message_uuid))}

    def interrupt(self):
        self.interrupts += 1
        return {'status': 'ok'}

    def end_turn(self):
        self.ledger = {key: True for key in self.ledger}
        self.phase = 'idle'


class Managed:
    """The running sessions by agent; ``host`` is the coordinator's."""

    def __init__(self, lead):
        self.hosts, self.lead, self.closed, self.listed, self.handled = {}, lead, [], 0, 0

    @property
    def host(self):
        return self.hosts.get(self.lead)

    @host.setter
    def host(self, value):
        self.hosts.pop(self.lead, None) if value is None else self.hosts.__setitem__(self.lead, value)

    def handle(self, agent_id):
        self.handled += 1
        return self.hosts.get(agent_id)

    def running_hosts(self):
        self.listed += 1
        return [{'agent_id': agent_id} for agent_id in self.hosts]

    def close(self, agent_id, mode='graceful'):
        self.closed.append(mode)
        self.hosts.pop(agent_id, None)
        return True


class Opener:
    """``SessionOpener.replace`` as the controller sees it (the real one is tested in ``test_managed_wake``)."""

    def __init__(self, managed, workspaces):
        self.managed, self.replaced, self.texts = managed, [], []
        self.workspaces = workspaces
        self.deliver = True
        self.off, self.fail, self.session, self.on_close = False, None, NEW, None
        self.fail_only, self.sessions = None, {}       # the agents whose open fails; the fresh conversation of an agent

    def replace(self, profile, closing, compose, key, *, close_seconds=45.0, handoff=False):
        if not handoff:
            raise AssertionError("Compaction must open its replacement as the handoff")
        if self.off:
            raise DomainError('agent_off', 'This agent is turned off')
        agent_id = profile['agent_id']
        self.replaced.append((profile, closing, key))
        running = self.managed.hosts.get(agent_id)
        if running is not None and running.record['session_id'] == closing:
            self.managed.close(agent_id, 'graceful')
        if self.on_close:
            self.on_close()
        text = compose()
        if self.fail and agent_id in (self.fail_only or (agent_id,)):
            raise DomainError(self.fail, 'The session could not be started', retryable=True)
        fresh = self.sessions.get(agent_id, self.session)
        self.managed.hosts[agent_id] = Session(fresh)
        if fresh == closing:
            raise DomainError('not_replaced', 'The closed conversation was opened again', retryable=True)
        self.texts.append(text)
        if self.deliver:
            workspace = self.workspaces / agent_id
            opening = compaction_opening.pending(workspace, fresh, text)
            compaction_opening.release(workspace, opening, fresh)
            compaction_opening.publish(workspace, opening["handoff"], fresh)
        return fresh

    def wakeable(self, agent_id):
        return not self.off


class Resolver:
    """``runtime.resolver`` as the opening composer sees it: one fixed briefing, or a failure while composing it."""

    def __init__(self, rendered):
        self.rendered, self.briefed, self.error = rendered, None, None
        self.material = None

    def require_agentic_view(self):
        return NS(read_snapshot=lambda: contextlib.nullcontext())

    def resolve_agent_config(self, principal, include_preparation=True):
        return NS(to_dict=lambda: {'mandatory_context': {'rendered': ''}})

    def start_briefing(self, principal, data, *, include_material=False):
        if self.error is not None:
            raise self.error
        self.briefed = principal
        return {'rendered': self.rendered, 'material': self.material}


class NativeCompactionTests(HandoffCase):
    def setUp(self):
        super().setUp()
        self.clock = 1000.0
        self.managed = Managed(self.lead)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        paths = InstancePaths(Path(folder.name).resolve(), {})
        self.workspaces = paths.operations / "agents"
        for agent in (self.lead, self.worker):
            (paths.agent_workspace(agent) / ".qorqut").mkdir(parents=True)
        self.opener = Opener(self.managed, self.workspaces)
        self.managed.host = self.session = Session(OLD)
        self.runtime = NS(database=self.db, application=self.app, compaction_handoff=self.tool, paths=paths,
                          native_chat=NS(managed=self.managed, opener=self.opener))
        with self.db.transaction() as uow:
            uow.connection.execute('PRAGMA defer_foreign_keys=ON')
            self.configure(uow)
        self.controller = self.make()

    def configure(self, uow):
        """The lead is the installation's configured coordinator."""
        from qorqut.management.identity import configured_ordubashy
        if configured_ordubashy(uow) != self.lead:
            self.fail('the fixture has another coordinator than the lead')

    def make(self, **more):
        controller = CompactionController(self.runtime, **{'mode': 'on', 'clock': lambda: self.clock,
                                                           'spawn': lambda target, *args: target(*args), **more})
        self.runtime.compaction = controller
        controller._context = lambda agent_id, uow: self.ctx(agent_id)
        controller._profile = lambda agent_id, uow: {'agent_id': agent_id}
        return controller

    def step(self, seconds=6.0, controller=None):
        self.clock += seconds
        self.now += timedelta(seconds=seconds)
        (controller or self.controller).step()

    def fill(self, tokens=530_000, window=1_000_000, session=None):
        (session or self.session).usage = {'tokens': tokens, 'window': window, 'at': 'now'}

    def ask_owner(self, *, session=OLD, note='Keep the launch decision.'):
        with self.db.transaction() as uow:
            return self.tool.ask(self.ctx(self.lead), uow, reason='owner',
                                 context={'session_id': session, 'asks': 1, 'note': note})

    def join(self, agent_id=None, session=WORKER_OLD):
        """A second agent with a running session."""
        self.managed.hosts[agent_id or self.worker] = joined = Session(session)
        return joined

    def rows_of(self, agent_id):
        return [row for row in self.rows() if row['agent_id'] == agent_id]

    def file_for(self, agent_id, note='Paid.'):
        """The handoff of one agent, with the paragraph on workers only for the coordinator."""
        arguments = {'scope': 'global', 'messages': [{'id': 'm1', 'status': 'done', 'note': note}], 'stopped': STOPPED,
                     **({'workers': 'Nobody holds anything from me.'} if agent_id == self.lead else {})}
        return self.ok(self.app.invoke(self.ctx(agent_id), 'compaction_handoff_file', arguments, {'idempotency_key': str(uuid4())}))

    def file_handoff(self):
        return self.filed([{'id': 'm1', 'status': 'partly', 'note': 'Liam is paid; Sanzida is not.', 'task_id': self.pay,
                            'next_step': 'Lead pays Sanzida'}])

    def test_a_finished_watch_over_the_limit_gets_no_notice_request_or_successor(self):
        finished = set()
        self.runtime.watcher = NS(runs=NS(finished_conversation=lambda conn, agent, conversation: conversation in finished))
        self.fill()
        self.step()                                  # asked while its run was still running
        self.assertEqual(len(self.session.sent), 1)
        finished.add(OLD)
        self.session.end_turn()
        self.step()
        self.fill(360_000)                           # the notice's range, then over the limit again
        self.step()
        self.fill()
        self.step()
        self.managed.host = None                     # closed by the run driver
        self.step()
        self.assertEqual((len(self.session.sent), self.opener.replaced), (1, []))
        row, = self.rows_of(self.lead)
        self.assertEqual((row['opened_json']['session'], row['filed_at']), (None, None))

    def test_the_watcher_over_the_limit_gets_no_notice_or_request_and_another_agent_is_still_asked(self):
        watcher = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': watcher, 'kind': 'agent', 'display_name': 'Watcher'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': watcher, 'principal_id': watcher, 'name': 'watcher', 'workspace': '/watcher', 'status': 'active',
                'profile_json': {'name': 'watcher', 'status': 'active', 'role': {'id': 'watcher'}, 'runtime': 'claude-code',
                                 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
        watching = self.join(watcher)
        self.fill(360_000, session=watching)                 # the notice's range, then over the limit
        self.step()
        self.fill(session=watching)
        self.fill()                                          # the lead
        self.step()
        self.assertEqual((watching.sent, self.rows_of(watcher), self.opener.replaced), ([], [], []))
        self.assertEqual(len(self.session.sent), 1)
        self.assertIn('compaction_handoff_file', self.session.sent[0])

    def test_notices_wait_for_the_fresh_conversation_but_never_longer_than_the_time_to_file(self):
        held = lambda: self.controller.holds_notices(self.lead)
        self.assertFalse(held())
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.assertTrue(held())
        self.file_handoff()
        self.session.end_turn()
        self.step()
        self.step()
        self.assertEqual((self.managed.host.record["session_id"], held()), (NEW, False))
        # A replacement that does not come to an end: the host of this conversation never takes the request.
        self.fill(session=self.managed.host)
        self.managed.host.refuse = True
        self.step()
        self.assertTrue(held())
        self.step(compaction.ASK_SECONDS)
        self.assertEqual((self.controller.under_way(self.lead), held()), (True, False))

    def test_queued_opening_recovers_after_the_successor_and_controller_restart(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.deliver = False
        self.step()
        self.step()
        row = self.rows_of(self.lead)[0]
        workspace = self.workspaces / self.lead
        sent = self.opener.texts[-1]
        self.assertIsNone(row["opened_at"])
        self.assertFalse(compaction_opening.pending(workspace, NEW, "An early message."))

        self.managed.host = None  # the host had queued the prompt, but no native hook received it
        self.opener.session = WORKER_NEW
        self.opener.deliver = True
        restarted = self.make()
        self.step(controller=restarted)
        self.step(controller=restarted)
        recorded = self.rows_of(self.lead)[0]
        self.assertEqual(self.opener.texts, [sent, sent])
        self.assertEqual(recorded["opened_json"]["session"], WORKER_NEW)
        self.assertIsNotNone(recorded["opened_at"])
        self.assertIsNone(compaction_opening.pending(workspace, "unrelated-session", "An early message."))

    def test_received_opening_is_not_replayed_when_the_controller_restarts(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.step()  # native receipt is durable, but the controller has not written opened_at
        self.assertIsNone(self.rows_of(self.lead)[0]["opened_at"])
        reopened = self.make()
        self.step(controller=reopened)
        self.step(controller=reopened)
        self.assertEqual(len(self.opener.texts), 1)
        self.assertEqual(self.rows_of(self.lead)[0]["opened_json"]["session"], NEW)

    def test_native_rollout_reconciles_admission_without_publication_receipt(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.deliver = False
        self.step()
        row = self.rows_of(self.lead)[0]
        workspace = self.workspaces / self.lead
        text = self.opener.texts[-1]
        marker = compaction_opening.pending(workspace, NEW, text)
        compaction_opening.release(workspace, marker, NEW)
        self.step()
        self.assertIsNone(self.rows_of(self.lead)[0]["opened_at"])
        self.managed.host.kind = "codex"
        self.managed.host.transcript = self.transcript({
            "type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": text}]}})
        self.step()
        self.assertEqual(self.rows_of(self.lead)[0]["opened_json"]["session"], NEW)
        self.assertIsNone(compaction_opening.staged(workspace, row["id"]))
        self.assertEqual(len(self.opener.texts), 1)

    def test_unconfirmed_receipt_is_not_replayed_after_timeout(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.deliver = False
        self.step()
        row = self.rows_of(self.lead)[0]
        workspace = self.workspaces / self.lead
        text = self.opener.texts[-1]
        marker = compaction_opening.pending(workspace, NEW, text)
        compaction_opening.release(workspace, marker, NEW)
        self.step(compaction.OPENING_RECEIPT_SECONDS + 1)
        restarted = self.make()
        self.step(controller=restarted)
        self.assertIsNone(self.rows_of(self.lead)[0]["opened_at"])
        self.assertTrue(compaction_opening.staged(workspace, row["id"])["paused"])
        self.assertEqual(self.opener.texts, [text])

    def test_paused_opening_does_not_retry_even_with_the_host_present(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.deliver = False
        self.step()
        row = self.rows_of(self.lead)[0]
        workspace = self.workspaces / self.lead
        compaction_opening.pause(workspace, row["id"], self.now.isoformat())
        reopened = self.make()
        self.step(controller=reopened)
        self.assertEqual(len(self.opener.texts), 1)
        self.assertIsNone(self.rows_of(self.lead)[0]["opened_at"])
        compaction_opening.rearm(workspace)
        self.opener.deliver = True
        self.step(compaction.CHECK_SECONDS + 1, controller=reopened)
        self.step(controller=reopened)
        self.assertEqual(len(self.opener.texts), 2)
        self.assertIsNotNone(self.rows_of(self.lead)[0]["opened_at"])

    def retries(self, controller=None):
        """Let a failing opening use every attempt it has."""
        for _ in range(3):
            self.step(compaction.RETRY_SECONDS, controller=controller)

    def test_a_paused_undelivered_opening_is_rearmed_once_after_thirty_minutes(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.fail = "open_busy"
        self.step()
        self.retries()
        row, = self.rows_of(self.lead)
        workspace = self.workspaces / self.lead
        self.assertEqual((len(self.opener.replaced), compaction_opening.staged(workspace, row["id"])["paused"]), (3, True))
        restarted = self.make()
        self.step(29 * 60, controller=restarted)
        self.assertEqual(len(self.opener.replaced), 3)
        self.opener.off = True                             # off or paused by the owner: not re-armed
        self.step(61, controller=restarted)
        self.assertTrue(compaction_opening.staged(workspace, row["id"])["paused"])
        self.opener.off = False
        self.step(controller=restarted)
        self.retries(restarted)
        self.assertEqual(len(self.opener.replaced), 6)
        again = self.make()
        self.step(compaction.REARM_SECONDS + 1, controller=again)
        self.step(compaction.REARM_SECONDS + 1, controller=again)
        self.assertEqual(len(self.opener.replaced), 6)
        self.assertTrue(compaction_opening.staged(workspace, row["id"])["paused"])

    def test_a_paused_opening_with_uncertain_delivery_is_never_sent_again(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.deliver = False
        self.step()
        row, = self.rows_of(self.lead)
        workspace = self.workspaces / self.lead
        marker = compaction_opening.pending(workspace, NEW, self.opener.texts[-1])
        compaction_opening.release(workspace, marker, NEW)
        self.step(compaction.OPENING_RECEIPT_SECONDS + 1)
        restarted = self.make()
        self.step(compaction.REARM_SECONDS + 1, controller=restarted)
        self.step(compaction.REARM_SECONDS + 1, controller=restarted)
        self.assertEqual(len(self.opener.replaced), 1)
        self.assertTrue(compaction_opening.staged(workspace, row["id"])["paused"])

    def test_a_filed_handoff_unopened_for_a_day_expires_and_its_open_messages_are_listed_again(self):
        self.say("Renew the domain.", 10)
        self.say("Pay the creators today.", 15)
        unanswered = self.say("And book the car in.", 20)
        self.filed([{"id": "m1", "status": "done", "note": "Renewed."},
                    {"id": "m2", "status": "partly", "note": "Half paid.", "task_id": self.pay}])
        notes = self.seen(self.pay)
        self.opener.fail = "open_busy"
        self.fill()
        self.step()                                        # asked again; no newer filing follows
        for _ in range(2):
            self.session.end_turn()
            self.step()
        self.step()
        self.retries()
        workspace = self.workspaces / self.lead
        row, = self.rows_of(self.lead)
        self.assertEqual((row["opened_at"], compaction_opening.waiting(workspace, None)), (None, True))
        self.step(compaction.EXPIRE_SECONDS)
        row, = self.rows_of(self.lead)
        self.assertEqual(row["opened_json"], {"unanswered": [unanswered], "closed": None, "session": None, "expired": True})
        self.assertIsNotNone(row["opened_at"])
        self.assertFalse(compaction_opening.waiting(workspace, None))
        self.assertEqual(self.seen(self.pay), notes)
        self.assertEqual([message["text"] for message in self.form()], ["Pay the creators today.", "And book the car in."])

    def say_now(self, text):
        """An owner message written at the clock's time, which then moves on: no two share a time unless a test makes them."""
        identity = self.say(text, (self.now - START).total_seconds() / 60)
        self.now += timedelta(seconds=1)
        return identity

    def test_replay_late_transcripts(self):
        """Owner messages that arrive at every point of a recovery reach the next conversation once and in order, and the
        handoff after it asks for a status of each one that was not answered."""
        self.say('Renew the domain.', 10)
        self.say('Pay the creators.', 20)
        self.fill()
        self.step()                                        # the first ask
        self.say_now('Late one: after the first ask.')
        self.session.end_turn()
        self.step()                                        # no filing: the second ask lists what arrived since the first
        self.assertEqual(len(self.session.sent), 2)
        self.assertNotIn('Late one', self.session.sent[0])
        self.assertEqual(self.session.sent[1].count('Late one: after the first ask.'), 1)
        self.say_now('Late two: at the very moment of the second ask.')
        row, = self.rows()
        self.assertEqual(self.said[-1]['at'], row['listed_until'])
        self.say_now('Late three: before the filing.')
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Renewed.'},
                    {'id': 'm2', 'status': 'partly', 'note': 'Half paid.', 'task_id': self.pay},
                    {'id': 'm3', 'status': 'done', 'note': 'Seen.'}])
        self.say_now('Late four: after the filing.')
        self.opener.on_close = lambda: self.say_now('Late five: while the conversation closed.')
        self.session.end_turn()
        self.step()
        self.step()
        row, = self.rows()
        self.assertEqual((row['opened_json']['session'], row['opened_json']['unanswered']), (NEW, []))
        text, = self.opener.texts
        said = [message['text'] for message in self.said]
        self.assertEqual([text.count(message) for message in said], [1] * 7)
        places = [text.index(message) for message in said]
        self.assertEqual(places, sorted(places))
        listed = text.index("THE OWNER'S MESSAGES TO YOU, IN THEIR EXACT WORDS")
        arrived = text.index("THE OWNER'S MESSAGES THAT ARRIVED WHILE YOU WERE FILING.")
        self.assertTrue(listed < places[0] and places[2] < arrived < places[3])

        self.opener.on_close = None
        self.say_now('Late six: after the fresh conversation opened.')
        fresh = self.managed.host
        self.fill(session=fresh)
        self.step()                                        # the next handoff, asked of the fresh conversation
        request, = fresh.sent
        expected = [message['text'] for message in self.said if message['text'] not in ('Renew the domain.',
                                                                                         'Late one: after the first ask.')]
        self.assertEqual([message['text'] for message in self.form()], expected)
        self.assertEqual([request.count(message) for message in expected], [1] * 6)

    def test_late_messages_of_an_unconfirmed_opening_are_sent_once_and_listed_by_the_next_handoff(self):
        self.say('Pay the creators.', 20)
        self.fill()
        self.step()
        self.say_now('Late one: before the filing.')
        self.filed([{'id': 'm1', 'status': 'done', 'note': 'Paid.'}])
        self.say_now('Late two: after the filing.')
        self.session.end_turn()
        self.opener.deliver = False
        self.step()
        text, = self.opener.texts
        workspace = self.workspaces / self.lead
        compaction_opening.release(workspace, compaction_opening.pending(workspace, NEW, text), NEW)
        late = ['Late one: before the filing.', 'Late two: after the filing.']
        self.assertEqual([text.count(message) for message in late], [1, 1])
        self.step(compaction.OPENING_RECEIPT_SECONDS + 1)  # no receipt: the delivery is uncertain
        restarted = self.make()
        self.step(compaction.REARM_SECONDS + 1, controller=restarted)
        row, = self.rows()
        self.assertEqual((self.opener.texts, len(self.opener.replaced), row['opened_at']), ([text], 1, None))
        fresh = self.managed.host
        self.assertEqual(fresh.sent, [])
        self.step(compaction.EXPIRE_SECONDS, controller=restarted)
        self.assertTrue(self.rows()[0]['opened_json']['expired'])
        self.fill(session=fresh)
        self.step(controller=restarted)                    # the next handoff, asked of the conversation that may have it
        request, = fresh.sent
        self.assertEqual([request.count(message) for message in late], [1, 1])
        self.assertEqual([message['text'] for message in self.form()], late)
        self.assertEqual(self.opener.texts, [text])

    def test_opening_receipt_wins_when_the_send_acknowledgment_is_lost(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        replace = self.opener.replace

        def lose_ack(*args, **kwargs):
            replace(*args, **kwargs)
            raise DomainError("transport_error", "Lost acknowledgment", retryable=True)

        with mock.patch.object(self.opener, "replace", side_effect=lose_ack):
            self.step()
            self.step(compaction.RETRY_SECONDS + 1)
        self.assertEqual(len(self.opener.texts), 1)
        self.assertEqual(self.rows_of(self.lead)[0]["opened_json"]["session"], NEW)

    def test_a_restart_during_the_second_ask_counts_from_the_original_times(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        first = self.rows_of(self.lead)[0]["requested_at"]
        self.session.end_turn()
        self.step()                                        # the second ask
        self.step(600)
        restarted = self.make()
        self.step(1.0, controller=restarted)               # picked up from its row
        self.step(compaction.ASK_SECONDS - 602, controller=restarted)
        self.assertIsNone(restarted._flows[self.lead]["stopping"])
        self.step(2.0, controller=restarted)               # only the remaining time has passed
        self.assertIsNotNone(restarted._flows[self.lead]["stopping"])
        self.session.end_turn()
        for _ in range(3):
            self.step(controller=restarted)
        row, = self.rows_of(self.lead)
        self.assertEqual((len(self.session.sent), len(self.opener.replaced), row["request_json"]["asks"]), (2, 1, 2))
        self.assertEqual(row["request_json"]["first_asked_at"], first)
        self.assertNotEqual(row["requested_at"], first)
        self.assertEqual(row["opened_json"]["session"], NEW)

    def test_a_row_without_the_recovery_times_still_continues(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        row, = self.rows_of(self.lead)
        first = row["requested_at"]
        old = {key: value for key, value in row["request_json"].items() if key not in ("first_asked_at", "accepted_at")}
        with self.db.transaction() as uow:
            uow.repository("compactions").update(row["id"], {"request_json": old})
        restarted = self.make()
        self.step(controller=restarted)
        self.session.end_turn()
        self.step(controller=restarted)                    # picked up: the host has the request
        self.step(controller=restarted)                    # its turn ended without a filing: asked once more
        row, = self.rows_of(self.lead)
        self.assertEqual((len(self.session.sent), row["request_json"]["asks"], row["request_json"]["first_asked_at"]),
                         (2, 2, first))

    def test_a_restart_with_two_opening_tries_used_makes_one_more_and_pauses(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.fail = "open_busy"
        self.step()
        self.step(compaction.RETRY_SECONDS)                # the second try
        restarted = self.make()
        for _ in range(3):
            self.step(compaction.RETRY_SECONDS, controller=restarted)
        row, = self.rows_of(self.lead)
        self.assertEqual((len(self.opener.replaced), row["request_json"]["tries"]), (3, 0))
        self.assertTrue(compaction_opening.staged(self.workspaces / self.lead, row["id"])["paused"])

    def test_a_turn_started_after_the_opening_was_given_up_gets_its_stop_wait(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        failure = DomainError("open_busy", "The session could not be closed", retryable=True)
        with mock.patch.object(self.opener, "replace", side_effect=failure) as replace:
            self.step()
            for _ in range(3):
                self.step(compaction.RETRY_SECONDS)
        self.assertEqual((replace.call_count, self.controller._flows), (3, {}))
        self.managed.host = None
        self.step(compaction.STOP_SECONDS + compaction.CLOSE_SECONDS)
        self.managed.host = self.session = Session(OLD)    # the old conversation runs again, with a turn in progress
        self.session.phase = "working"
        self.step()
        self.step()
        self.assertEqual(self.opener.replaced, [])
        self.session.end_turn()
        self.step()
        self.assertEqual(len(self.opener.replaced), 1)

    def test_a_row_reused_for_another_conversation_gets_a_new_first_ask_time(self):
        self.say("Pay the creators today.", 10)
        self.fill()
        self.step()
        first = self.rows_of(self.lead)[0]["requested_at"]
        self.managed.host = self.session = Session(NEW)
        self.fill()
        self.step()                                        # the flow of the earlier conversation is dropped
        self.step()                                        # its row is asked for again in this one
        row, = self.rows_of(self.lead)
        self.assertEqual((row["request_json"]["session_id"], row["request_json"]["first_asked_at"]), (NEW, row["requested_at"]))
        self.assertNotEqual(row["requested_at"], first)

    # -- when ---------------------------------------------------------------------------------------------------------

    def test_the_limit_is_the_earlier_of_seventy_percent_and_45k_before_the_end_of_the_working_window(self):
        self.assertEqual(limit(), 400_000)
        self.assertEqual(limit(1_000_000), 400_000)        # the model holds far more: the limit stands
        self.assertEqual(limit(200_000), 140_000)          # a smaller model limit wins
        self.assertEqual(limit(100_000), 55_000)           # 45,000 before the end comes before 70% here
        self.assertEqual(limit('unknown'), 400_000)
        self.assertEqual(limit(ordubashy=True), 520_000)
        self.assertEqual(limit(1_000_000, ordubashy=True), 520_000)
        self.assertEqual(limit(600_000, ordubashy=True), 420_000)    # 70% of a smaller window beats Ordubashy's 520,000
        self.assertEqual(limit(200_000, ordubashy=True), 140_000)
        self.assertEqual(limit(100_000, ordubashy=True), 55_000)
        self.assertEqual(limit('unknown', ordubashy=True), 520_000)

    def test_nothing_is_asked_below_the_limit_without_a_reading_or_while_it_is_off(self):
        self.say('Pay the creators today.', 10)
        self.step()                                        # the client has reported nothing yet
        self.fill(519_999)
        self.step()
        self.assertEqual((self.session.sent, self.rows()), ([], []))
        self.fill(520_000)
        off = self.make(mode='off')
        off.step()
        self.assertEqual(self.session.sent, [])
        with mock.patch.dict('os.environ', {compaction.ENVIRONMENT: '0'}):
            self.assertFalse(CompactionController(self.runtime).enabled)
        self.step()
        self.assertEqual(len(self.session.sent), 1)

    def test_a_session_of_a_client_this_does_not_know_keeps_its_own_compaction(self):
        self.say('Pay the creators today.', 10)
        self.session.kind = 'gemini'
        self.fill()
        self.step()
        self.assertEqual((self.session.sent, self.rows()), ([], []))

    def test_a_codex_session_is_asked_at_the_limit_and_not_below_it_in_each_mode_as_claude_codes(self):
        self.say('Pay the creators today.', 10)
        self.session.kind = 'codex'
        self.fill(519_999, 828_400)                        # Codex's reported window with the raised setting: Ordubashy's limit is 520,000
        self.step()
        self.assertEqual((self.session.sent, self.rows()), ([], []))
        self.fill(520_000, 828_400)
        self.step(controller=self.make(mode='off'))
        self.assertEqual(self.session.sent, [])
        for mode, agent_id, session, expected in (('on', self.lead, OLD, 520_000), ('only', self.worker, WORKER_OLD, 400_000)):
            with self.subTest(mode=mode):
                self.managed.hosts.clear()
                host = self.join(agent_id, session)
                host.kind = 'codex'
                self.fill(expected, 828_400, session=host)
                self.step(controller=self.make(mode=mode))
                request, = host.sent
                self.assertTrue(request.startswith('<qorqut-handoff-request>\nYour context is nearly full.'))
                self.assertEqual(self.rows_of(agent_id)[0]['request_json']['limit'], expected)

    def test_nothing_is_sent_before_the_limit_then_the_request(self):
        for tokens in (250_000, 350_000, 400_000, 519_999):
            self.fill(tokens)
            self.step()
            self.assertEqual((self.session.sent, self.rows()), ([], []))
        self.fill(520_000)
        self.step()
        request, = self.session.sent
        self.assertTrue(request.startswith('<qorqut-handoff-request>'))
        self.assertEqual(len(self.rows()), 1)

    def test_ordubashy_compacts_at_520k_while_other_agents_stay_at_400k(self):
        self.say('Pay the creators today.', 10)
        worker = self.join()
        self.fill(400_000)
        self.fill(399_999, session=worker)
        self.step()
        self.assertEqual((self.session.sent, worker.sent, self.rows()), ([], [], []))
        self.fill(400_000, session=worker)
        self.step()
        self.assertEqual((self.session.sent, len(worker.sent)), ([], 1))
        self.assertEqual(self.rows_of(self.worker)[0]['request_json']['limit'], 400_000)
        self.fill(520_000)
        self.step()
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(self.rows_of(self.lead)[0]['request_json']['limit'], 520_000)

    def test_a_codex_conversation_is_replaced_with_the_last_messages_of_its_rollout(self):
        self.say('Pay the creators today.', 10)
        self.session.kind = 'codex'
        self.session.transcript = self.transcript(
            self.codex_said('user', 'Pay the creators today.'), self.codex_said('assistant', 'Sent the transfer to Liam.'))
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.step(1.0)
        text, = self.opener.texts
        self.assertIn('THE LAST MESSAGES OF THE CLOSED CONVERSATION, WORD FOR WORD\nOWNER: Pay the creators today.\n'
                      'YOU: Sent the transfer to Liam.', text)

    def test_the_client_compacting_by_itself_is_one_warning_line_each_time(self):
        self.session.kind = 'codex'
        self.session.status = lambda: {'status': 'ok', 'state': 'ready', 'phase': 'idle', 'session_id': OLD, 'client': 'codex',
                                       'usage': None, 'client_compacted': self.compacted}
        self.compacted = None
        with self.assertLogs(compaction.LOG, 'WARNING') as logged:
            self.step()
            self.compacted = {'count': 1, 'at': '2026-11-28T10:00:00Z'}
            self.step()
            self.step()                                    # the same one again: nothing more
            self.compacted = {'count': 2, 'at': '2026-11-28T11:00:00Z'}
            self.step()
            compaction.LOG.warning('end')
        lines = logged.output[:-1]
        self.assertEqual(len(lines), 2)
        self.assertIn(self.lead, lines[0])
        self.assertIn(OLD, lines[0])
        self.assertIn('by itself', lines[1])
        self.assertEqual(self.rows(), [])

    def test_at_the_limit_the_handoff_is_asked_for_once_and_the_row_says_why(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        request, = self.session.sent
        self.assertTrue(request.startswith('<qorqut-handoff-request>\nYour context is nearly full. Stop the work'))
        self.assertTrue(request.endswith('m1 [2026-11-18 09:10 UTC, chat] Pay the creators today.\n</qorqut-handoff-request>'))
        row, = self.rows()
        self.assertEqual((row['reason'], row['filed_at'], row['request_json']), ('context', None, {
            'tokens': 530_000, 'window': 1_000_000, 'limit': 520_000, 'session_id': OLD, 'asks': 1,
            'first_asked_at': row['requested_at'], 'accepted_at': row['requested_at']}))

    def test_an_owner_row_starts_below_the_limit_without_usage_and_includes_its_note(self):
        identity, _ = self.ask_owner()
        self.step()
        self.assertEqual(self.controller._flows[self.lead]['reason'], 'owner')
        self.step(1.0)
        request, = self.session.sent
        self.assertIn('The owner asked to compact this conversation now (/compact).', request)
        self.assertIn("The owner's note for this handoff: «Keep the launch decision.»", request)
        row, = self.rows_of(self.lead)
        self.assertEqual((row['id'], row['reason'], row['request_json']['session_id'], row['request_json']['note']),
                         (identity, 'owner', OLD, 'Keep the launch decision.'))

    def test_a_staged_owner_row_is_retargeted_to_the_conversation_running_when_seen(self):
        identity, _ = self.ask_owner(session=OLD)
        self.managed.host = self.session = Session(NEW)
        self.step()
        row, = self.rows_of(self.lead)
        self.assertEqual((row['id'], row['request_json']['session_id'], self.controller._flows[self.lead]['session']),
                         (identity, NEW, NEW))
        self.step(1.0)
        self.assertEqual(len(self.session.sent), 1)
        self.assertIn('The owner asked to compact this conversation now (/compact).', self.session.sent[0])

    def test_a_staged_owner_row_for_an_asleep_agent_runs_when_its_conversation_is_seen_running(self):
        self.managed.host = None
        identity, _ = self.ask_owner(session=OLD)
        self.step()
        self.assertEqual((self.controller._flows, self.rows_of(self.lead)[0]['id']), ({}, identity))
        self.managed.host = self.session = Session(OLD)
        self.step()
        self.step(1.0)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(self.rows_of(self.lead)[0]['reason'], 'owner')

    def test_owner_turn_errors_give_up_after_two_asks_and_replace_without_a_filing(self):
        identity, _ = self.ask_owner()
        self.step()
        self.step(1.0)
        self.session.turn_error = 'Prompt is too long'
        self.session.end_turn()
        self.step(1.0)
        self.assertEqual(len(self.session.sent), 2)
        self.session.end_turn()
        self.step(1.0)
        self.step(1.0)
        self.step(1.0)
        row, = self.rows_of(self.lead)
        self.assertEqual((row['id'], row['reason'], row['request_json']['asks'], row['filed_at']), (identity, 'owner', 2, None))
        self.assertIsNotNone(row['opened_at'])
        self.assertEqual(row['opened_json'], {'unanswered': [], 'closed': OLD, 'session': NEW})

    def test_an_unfiled_owner_row_without_a_flow_is_abandoned_after_thirty_minutes(self):
        identity, _ = self.ask_owner()
        requested = (self.tool.clock() - timedelta(minutes=31)).isoformat(timespec='microseconds').replace('+00:00', 'Z')
        with self.db.transaction() as uow:
            uow.repository('compactions').update(identity, {'requested_at': requested})
        workspace = self.workspaces / self.lead
        compaction_opening.stage(workspace, identity, OLD, '<qorqut-handoff>unconfirmed</qorqut-handoff>')
        with self.assertLogs(compaction.LOG, level='WARNING') as captured:
            self.step()
            self.step()
        warning = 'Owner-requested compaction of ' + self.lead + ' was abandoned after 30 minutes without a handoff'
        self.assertEqual([line for line in captured.output if warning in line], ['WARNING:qorqut.native_chat.compaction:' + warning])
        row, = self.rows_of(self.lead)
        self.assertEqual(row['opened_json'], {'unanswered': [], 'closed': None, 'session': None})
        self.assertIsNone(compaction_opening.staged(workspace, identity))
        for _ in range(5):
            self.step(1.0)
        self.assertEqual((len(self.session.sent), len(self.rows()), self.managed.closed), (0, 1, []))

    def test_a_request_the_host_does_not_take_is_sent_again_with_the_same_id(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.session.refuse = True
        self.step()
        self.step(1.0)
        self.assertEqual(self.session.sent, [])
        self.session.refuse = False
        self.step(1.0)
        self.step(1.0)
        self.assertEqual((len(self.session.sent), len(self.session.ledger), len(self.rows())), (1, 1, 1))

    # -- a hard context error -----------------------------------------------------------------------------------------

    def prompt_too_long(self):
        self.session.last_turn = {'status': 'error', 'error_kind': 'context_full', 'error': 'Prompt is too long'}

    def test_a_claude_context_error_with_no_usage_starts_the_recovery(self):
        self.say('Pay the creators today.', 10)
        self.prompt_too_long()
        self.step()
        request, = self.session.sent
        self.assertTrue(request.startswith('<qorqut-handoff-request>'))
        row, = self.rows()
        self.assertEqual((row['reason'], row['request_json']), ('context', {
            'cause': 'context_full', 'session_id': OLD, 'asks': 1,
            'first_asked_at': row['requested_at'], 'accepted_at': row['requested_at']}))

    def test_a_codex_context_error_below_the_limit_starts_the_recovery(self):
        self.say('Pay the creators today.', 10)
        self.session.kind = 'codex'
        self.fill(100_000, 272_000)
        # a host from before the label: only Codex's own name for the error
        self.session.last_turn = {'status': 'error', 'reason': 'contextWindowExceeded'}
        self.step()
        self.assertEqual(len(self.session.sent), 1)
        row, = self.rows()
        self.assertEqual((row['reason'], row['request_json']['cause'], row['request_json']['tokens']),
                         ('context', 'context_full', 100_000))

    def test_both_asks_dying_on_the_context_error_replace_the_conversation_once_without_a_filing(self):
        self.say('Pay the creators today.', 10)
        self.prompt_too_long()
        self.step()
        self.session.end_turn()
        self.step(1.0)
        self.assertEqual(len(self.session.sent), 2)
        self.session.end_turn()
        for _ in range(3):
            self.step(1.0)
        row, = self.rows()
        self.assertEqual((len(self.opener.replaced), row['request_json']['asks'], row['request_json']['cause'], row['filed_at']),
                         (1, 2, 'context_full', None))
        self.assertEqual((row['opened_json']['closed'], row['opened_json']['session']), (OLD, NEW))

    def test_a_context_error_followed_by_a_completed_turn_starts_nothing(self):
        self.prompt_too_long()
        self.session.last_turn = {'status': 'completed'}
        self.step()
        self.assertEqual((self.session.sent, self.rows(), self.controller._flows), ([], [], {}))

    def test_the_fresh_conversation_does_not_start_a_second_recovery_from_the_old_error(self):
        self.say('Pay the creators today.', 10)
        self.prompt_too_long()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.step()
        self.step()
        self.step()
        fresh = self.managed.host
        self.assertEqual((fresh.record['session_id'], fresh.sent, len(self.rows()), len(self.opener.replaced)),
                         (NEW, [], 1, 1))
        self.assertIsNotNone(self.rows()[0]['opened_at'])

    # -- every agent --------------------------------------------------------------------------------------------------

    def test_an_agent_that_is_not_the_coordinator_is_asked_files_and_has_its_conversation_replaced(self):
        worker = self.join()
        self.say('Pay the creators today.', 10)
        self.fill(session=worker)
        self.step()
        request, = worker.sent
        self.assertTrue(request.startswith('<qorqut-handoff-request>\nYour context is nearly full.'))
        row, = self.rows()
        self.assertEqual((row['agent_id'], row['request_json']['session_id'], self.session.sent), (self.worker, WORKER_OLD, []))
        self.file_for(self.worker)
        worker.end_turn()
        self.opener.sessions[self.worker] = WORKER_NEW
        self.step(1.0)
        (profile, closing, key), = self.opener.replaced
        self.assertEqual((profile, closing, key), ({'agent_id': self.worker}, WORKER_OLD, 'compaction:' + row['id']))
        self.assertTrue(self.opener.texts[0].startswith('<qorqut-handoff>\nThis conversation continues your work.'))
        self.assertNotIn('YOUR WORKERS', self.opener.texts[0])
        self.step(1.0)
        row, = self.rows()
        self.assertEqual(row['opened_json'], {'unanswered': [], 'closed': WORKER_OLD, 'session': WORKER_NEW})
        self.assertEqual(self.managed.hosts[self.worker].record['session_id'], WORKER_NEW)
        self.assertEqual((self.managed.hosts[self.lead], self.controller._flows), (self.session, {}))

    def test_two_agents_in_a_flow_at_once_do_not_affect_each_other(self):
        worker = self.join()
        self.say('Pay the creators today.', 10)
        self.fill()
        self.fill(session=worker)
        self.step()
        self.assertEqual((len(self.session.sent), len(worker.sent), set(self.controller._flows)), (1, 1, {self.lead, self.worker}))
        self.file_for(self.worker)                          # only the worker files
        worker.end_turn()
        self.opener.sessions[self.worker] = WORKER_NEW
        self.step(1.0)
        self.step(1.0)
        self.assertEqual((len(self.opener.replaced), self.managed.closed, bool(self.rows_of(self.worker)[0]['opened_at'])), (1, ['graceful'], True))
        self.assertEqual((self.managed.hosts[self.lead], bool(self.rows_of(self.lead)[0]['opened_at']), set(self.controller._flows)),
                         (self.session, False, {self.lead}))
        # The coordinator files later and its open fails; a second agent that fills meanwhile still opens.
        other = self.join(self.worker, WORKER_NEW)
        self.say('And book the car in.', 125)
        self.now += timedelta(minutes=10)
        self.fill(session=other)
        self.step()
        self.file_for(self.lead)
        self.file_for(self.worker, 'Booked.')
        self.session.end_turn()
        other.end_turn()
        self.opener.fail, self.opener.fail_only, self.opener.sessions[self.worker] = 'open_busy', {self.lead}, 'eeeeeeee-0000-4000-8000-000000000005'
        self.step(1.0)
        self.step(1.0)
        self.assertEqual([bool(row['opened_at']) for row in (self.rows_of(self.lead)[0], self.rows_of(self.worker)[-1])], [False, True])
        for _ in range(3):
            self.step(compaction.RETRY_SECONDS)
        self.assertEqual((bool(self.rows_of(self.lead)[0]['opened_at']), set(self.controller._flows)), (False, set()))

    def test_one_agents_failure_does_not_stop_the_pass_for_another(self):
        worker = self.join()
        self.say('Pay the creators today.', 10)
        self.fill()
        self.fill(session=worker)
        self.session.status = mock.Mock(side_effect=RuntimeError('host gone'))
        self.step()
        self.assertEqual((len(worker.sent), self.session.sent), (1, []))
        self.file_for(self.worker)
        worker.end_turn()
        self.step(1.0)
        self.assertEqual(len(self.opener.replaced), 1)

    def test_an_idle_pass_lists_the_sessions_once_and_reads_each_agent_once_in_five_seconds(self):
        self.join()
        self.step()
        self.assertEqual((self.managed.listed, self.managed.handled), (1, 2))
        for _ in range(4):
            self.step(1.0)
        self.assertEqual((self.managed.listed, self.managed.handled), (1, 2))
        self.step(1.0)
        self.assertEqual((self.managed.listed, self.managed.handled), (2, 4))
        self.managed.hosts.clear()                         # an agent with no running session is never read
        self.step()
        self.assertEqual((self.managed.listed, self.managed.handled), (3, 4))

    # -- filed --------------------------------------------------------------------------------------------------------

    def test_a_filing_with_parts_opens_the_next_conversation_through_the_controller(self):
        self.say('Pay the creators and fix the car.', 10)
        self.fill()
        self.step()
        self.filed([{'id': 'm1', 'status': 'on_tasks', 'note': 'Both started.', 'parts': [
            {'task_id': self.pay, 'part': 'Pay the creators', 'next_step': 'Pay Sanzida'},
            {'task_id': self.car, 'part': 'Fix the car'}]}])
        self.session.end_turn()
        self.step(1.0)
        text, = self.opener.texts
        self.assertIn('Pay the creators and fix the car.\n    ON TASKS: Both started.\n'
                      f'      - Pay the creators Read: Task "Pay creators" ({self.pay}). Next step: Pay Sanzida\n'
                      f'      - Fix the car Read: Task "Fix the car" ({self.car}).', text)
        self.assertNotIn('NO STATUS', text)
        self.step(1.0)
        row, = self.rows()
        self.assertEqual(row['opened_json'], {'unanswered': [], 'closed': OLD, 'session': NEW})
        with self.db.read() as uow:
            self.assertEqual(self.tool.continued(uow, self.lead, NEW),
                             {'conversation_id': OLD, 'at': row['opened_at'], 'reason': 'context'})
        self.assertEqual(self.form(), [])

    def test_once_filed_and_the_turn_has_ended_the_conversation_is_closed_and_a_fresh_one_gets_the_opening(self):
        self.say('Pay the creators today.', 10)
        self.session.transcript = self.transcript(
            {'type': 'user', 'message': {'role': 'user', 'content': 'Pay the creators today.'}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Sent the transfer to Liam.'}]}})
        self.fill()
        self.step()
        self.file_handoff()
        self.step(1.0)                                     # filed, but the turn is still running
        self.assertEqual((self.managed.closed, self.opener.replaced), ([], []))
        self.session.end_turn()
        self.step(1.0)
        self.assertEqual(self.managed.closed, ['graceful'])
        (profile, closing, key), = self.opener.replaced
        row, = self.rows()
        self.assertEqual((profile, closing, key), ({'agent_id': self.lead}, OLD, 'compaction:' + row['id']))
        text, = self.opener.texts
        self.assertTrue(text.startswith('<qorqut-handoff>\nThis conversation continues your work.'))
        self.assertIn('</qorqut-handoff>\n\n<qorqut-startup-briefing>\n', text)
        self.assertTrue(text.endswith(compaction.BRIEFING_POINTER + '\n</qorqut-startup-briefing>'))
        self.assertIn('[2026-11-18 09:10 UTC, chat] Pay the creators today.\n    PARTLY: Liam is paid; Sanzida is not. '
                      'Read: Task "Pay creators" (' + self.pay + '). Next step: Lead pays Sanzida', text)
        self.assertIn('THE LAST MESSAGES OF THE CLOSED CONVERSATION, WORD FOR WORD\nOWNER: Pay the creators today.\n'
                      'YOU: Sent the transfer to Liam.', text)
        self.assertIsNone(row['opened_at'])                # the replacement ran on its own thread; the next pass records it
        self.step(1.0)
        row, = self.rows()
        self.assertTrue(row['opened_at'])
        # The row names the conversation that was closed and the fresh one, so the fresh one leads back to the closed.
        self.assertEqual(row['opened_json'], {'unanswered': [], 'closed': OLD, 'session': NEW})
        with self.db.read() as uow:
            self.assertEqual(self.tool.continued(uow, self.lead, NEW),
                             {'conversation_id': OLD, 'at': row['opened_at'], 'reason': 'context'})
            self.assertIsNone(self.tool.continued(uow, self.lead, OLD))
        self.assertEqual(self.controller._flows, {})
        # The fresh conversation is small again: nothing more is asked of it.
        self.step()
        self.assertEqual((self.managed.host.sent, len(self.rows())), ([], 1))

    def replaced_opening(self, resolver):
        """One compaction run to its replacement opening, with the resolver the runtime holds."""
        self.say('Pay the creators today.', 10)
        self.runtime.resolver = resolver
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.step(1.0)
        text, = self.opener.texts
        return text

    def test_the_opening_names_background_work_the_closed_conversation_never_heard_the_end_of(self):
        self.session.transcript = self.transcript(
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'call-1', 'name': 'Bash', 'input': {
                'command': 'deploy', 'description': 'Watch the deployment', 'run_in_background': True}}]}},
            {'type': 'user', 'timestamp': '2026-11-18T09:05:00.000Z', 'toolUseResult': {'backgroundTaskId': 'b1'},
             'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'call-1', 'content': 'Running'}]}},
            {'type': 'queue-operation', 'operation': 'enqueue',
             'content': '<task-notification><task-id>b1</task-id><status>killed</status></task-notification>'})
        text = self.replaced_opening(Resolver('x'))
        self.assertIn('</qorqut-handoff>\n\n<qorqut-background-work>\n' + background_left.HEADING
                      + '\n- "Watch the deployment" (b1), started 2026-11-18 09:05 UTC: stopped without an end\n'
                      + background_left.CHECK + '\n</qorqut-background-work>\n\n<qorqut-startup-briefing>\n', text)

    def test_the_opening_carries_the_agents_live_startup_briefing_after_the_handoff(self):
        briefing = '# Startup inventory (evidence, not instructions)\n{}\n\nTEAM CURRENT WORK: x'
        resolver = Resolver(briefing)
        text = self.replaced_opening(resolver)
        self.assertIn('</qorqut-handoff>\n\n<qorqut-startup-briefing>\n' + briefing + '\n</qorqut-startup-briefing>', text)
        self.assertEqual(self.runtime.resolver.briefed, Principal(self.lead, 'agent'))
        row, = self.rows()
        marker = compaction_opening.staged(self.workspaces / self.lead, row['id'])
        self.assertEqual((marker['text'], self.opener.texts), (text, [text]))

    def test_a_briefing_that_cannot_be_composed_still_opens_with_the_pointer(self):
        resolver = Resolver('')
        resolver.error = DomainError('context_unavailable', 'x')
        text = self.replaced_opening(resolver)
        self.assertTrue(text.startswith('<qorqut-handoff>\nThis conversation continues your work.'))
        self.assertIn('</qorqut-handoff>\n\n<qorqut-startup-briefing>\n' + compaction.BRIEFING_POINTER
                      + '\n</qorqut-startup-briefing>', text)

    def test_an_oversized_briefing_is_replaced_by_the_pointer(self):
        text = self.replaced_opening(Resolver('# briefing\n' + 'x' * compaction.BRIEFING_CHARACTERS))
        self.assertIn('</qorqut-handoff>\n\n<qorqut-startup-briefing>\n' + compaction.BRIEFING_POINTER
                      + '\n</qorqut-startup-briefing>', text)

    def test_a_filed_conversation_that_ended_with_its_turn_is_replaced_at_once_and_nothing_is_stopped(self):
        self.say('Pay the creators today.', 10)
        self.session.transcript = self.transcript(
            {'type': 'user', 'message': {'role': 'user', 'content': 'Pay the creators today.'}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Sent the transfer to Liam.'}]}})
        self.fill()
        self.step()
        self.file_handoff()
        self.step(1.0)                                     # filed, the turn is still running
        self.assertEqual((self.managed.closed, self.opener.replaced), ([], []))
        self.managed.host = None                           # the client ended its session with that turn
        self.step(1.0)                                     # nothing is waited for: the replacement runs now
        self.assertEqual(self.session.interrupts, 0)        # nothing is stopped to get there
        (profile, closing, _), = self.opener.replaced
        self.assertEqual((profile, closing), ({'agent_id': self.lead}, OLD))
        text, = self.opener.texts
        self.assertIn('OWNER: Pay the creators today.\nYOU: Sent the transfer to Liam.', text)
        self.step(1.0)
        self.assertTrue(self.rows()[0]['opened_at'])
        self.assertEqual(self.controller._flows, {})

    def test_the_turn_of_an_input_that_waited_in_the_client_is_let_finish(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.session.phase = 'working'                     # an input that waited in the client began its own turn
        self.step(1.0)
        self.assertEqual((self.session.interrupts, self.managed.closed, self.opener.replaced), (0, [], []))
        self.session.phase = 'idle'
        self.step(1.0)
        self.assertEqual((self.session.interrupts, self.managed.closed, len(self.opener.replaced)), (0, ['graceful'], 1))

    def test_only_a_client_that_ends_the_turn_itself_is_told_so(self):
        codex = self.join()
        codex.kind = 'codex'
        self.fill()
        self.fill(session=codex)
        self.step()
        for session, said, unsaid in ((self.session, ENDS_TURN, STOP_AFTER), (codex, STOP_AFTER, ENDS_TURN)):
            self.assertIn(said, session.sent[0])
            self.assertNotIn(unsaid, session.sent[0])

    def test_a_turn_that_goes_on_after_the_filing_is_interrupted_and_then_replaced(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.step(1.0)
        self.step(compaction.STOP_SECONDS - 5)
        self.assertEqual((self.session.interrupts, self.managed.closed), (0, []))
        self.step(10.0)
        self.assertEqual((self.session.interrupts, self.managed.closed), (1, []))
        self.step(1.0)
        self.assertEqual(self.session.interrupts, 1)       # asked to stop once
        self.step(compaction.CLOSE_SECONDS)                # still running: it is closed whatever it does
        self.assertEqual((self.managed.closed, len(self.opener.replaced)), (['graceful'], 1))

    # -- not filed ----------------------------------------------------------------------------------------------------

    def test_a_turn_that_ends_without_a_filing_is_asked_once_more_and_then_closed_without_one(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.session.end_turn()
        self.step(1.0)
        first, second = self.session.sent
        self.assertTrue(second.startswith('<qorqut-handoff-request>\nYour turn ended and no handoff was filed. File it now'))
        self.assertIn('Your context is nearly full.', second)
        self.assertEqual((len(self.session.ledger), self.rows()[0]['request_json']['asks'], self.managed.closed), (2, 2, []))
        self.session.end_turn()
        self.step(1.0)                                     # given up; the turn has ended
        self.step(1.0)
        self.assertEqual((len(self.session.sent), self.managed.closed, len(self.opener.replaced)), (2, ['graceful'], 1))
        text = self.opener.texts[0]
        self.assertIn('[2026-11-18 09:10 UTC, chat] Pay the creators today.\n    NO STATUS: your handoff did not say', text)
        self.assertIn('NO HANDOFF WAS FILED before the previous conversation closed.', text)
        self.step(1.0)
        row, = self.rows()
        self.assertEqual((bool(row['opened_at']), row['opened_json']['unanswered']), (True, [self.said[0]['id']]))

    def test_a_request_that_is_neither_filed_nor_finished_is_given_up_on_after_a_while(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.step(compaction.ASK_SECONDS - 60)
        self.assertEqual(self.managed.closed, [])
        self.step(120.0)                                   # given up: the turn is still running
        self.step(compaction.STOP_SECONDS + 1)
        self.assertEqual(self.session.interrupts, 1)
        self.session.end_turn()
        self.step(1.0)
        self.assertEqual((self.managed.closed, len(self.opener.replaced), len(self.session.sent)), (['graceful'], 1, 1))

    def test_a_handoff_filed_before_it_was_asked_for_does_not_count_as_the_answer(self):
        self.say('Pay the creators today.', 10)
        self.file_handoff()                                # the agent filed on its own, an hour before the context filled
        self.now += timedelta(hours=1)
        self.say('And book the car in.', 90)
        self.fill()
        self.step()
        self.assertEqual(len(self.session.sent), 1)
        self.step(1.0)
        self.assertEqual(self.managed.closed, [])          # the old filing is not the answer to this request
        self.session.end_turn()
        self.step(1.0)
        self.session.end_turn()
        self.step(1.0)
        self.step(1.0)
        text = self.opener.texts[0]
        self.assertIn('PARTLY: Liam is paid; Sanzida is not.', text)
        self.assertIn('THIS HANDOFF WAS FILED AT 2026-11-18 11:00 UTC, BEFORE THE CONVERSATION ENDED.', text)
        self.assertIn('And book the car in.\n    NO STATUS', text)

    # -- the service or the session went away --------------------------------------------------------------------------

    def test_a_restarted_service_continues_the_flow_from_its_row_without_asking_twice(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        again = self.make()                                # the service restarted; the host, detached, kept running
        self.session.usage = None                          # even with no reading: the row says a handoff was asked for
        self.step(controller=again)
        self.step(1.0, again)
        self.assertEqual(len(self.session.sent), 1)
        self.file_handoff()
        self.session.end_turn()
        self.step(1.0, again)
        self.assertEqual((self.managed.closed, len(self.opener.replaced)), (['graceful'], 1))
        self.step(1.0, again)
        self.assertTrue(self.rows()[0]['opened_at'])

    def test_when_the_conversation_stops_running_the_flow_waits_and_continues_when_it_runs_again(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.managed.host = None                           # an idle close, a crash, the owner ending the session
        self.step(1.0)
        self.assertEqual(self.controller._flows, {})
        self.step()
        self.assertEqual((self.opener.replaced, self.rows()[0]['opened_at']), ([], None))
        self.managed.host = self.session = Session(OLD)    # something opened the agent: the same conversation, resumed
        self.step()
        self.step(1.0)
        request, = self.session.sent                       # the new host never got the request: it is sent to it
        self.assertIn('Pay the creators today.', request)
        self.assertEqual(len(self.rows()), 1)
        self.file_handoff()
        self.session.end_turn()
        self.step(1.0)
        self.assertEqual(len(self.opener.replaced), 1)

    def test_another_conversation_is_not_given_a_request_that_was_made_for_the_closed_one(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.managed.host = self.session = Session(NEW)    # the owner started a new conversation meanwhile
        self.step(1.0)
        self.step()
        self.assertEqual((self.session.sent, self.managed.closed), ([], []))
        self.fill()                                        # much later it fills too: the waiting row is asked for again
        self.step()
        self.assertEqual(len(self.session.sent), 1)
        row, = self.rows()
        self.assertEqual(row['request_json']['session_id'], NEW)

    # -- the open ------------------------------------------------------------------------------------------------------

    def test_an_open_that_fails_is_tried_again_and_the_row_keeps_waiting_when_it_keeps_failing(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.fail = 'open_busy'
        self.step(1.0)
        self.assertEqual(len(self.opener.replaced), 1)
        self.step(5.0)                                     # not yet
        self.assertEqual(len(self.opener.replaced), 1)
        self.step(compaction.RETRY_SECONDS)
        self.step(compaction.RETRY_SECONDS)
        self.assertEqual(len(self.opener.replaced), 3)
        self.step(compaction.RETRY_SECONDS)
        self.assertEqual((len(self.opener.replaced), self.controller._flows, self.rows()[0]['opened_at']), (3, {}, None))
        self.assertEqual(self.managed.closed, ['graceful'])         # the conversation was closed once; nothing ran after it
        # Nothing was opened, so no conversation is recorded as closed or as the fresh one.
        self.assertIsNone(self.rows()[0]['opened_json'])
        with self.db.read() as uow:
            self.assertIsNone(self.tool.continued(uow, self.lead, NEW))

    def test_an_open_that_only_resumed_the_closed_conversation_is_not_recorded_as_replaced(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.session = OLD                          # what came up is the old conversation, resumed
        self.step(1.0)
        self.assertEqual((self.rows()[0]['opened_at'], self.rows()[0]['opened_json']), (None, None))
        self.opener.session = NEW
        self.step(compaction.RETRY_SECONDS)
        self.step(1.0)
        self.assertEqual((len(self.opener.replaced), bool(self.rows()[0]['opened_at'])), (2, True))
        self.assertEqual(self.rows()[0]['opened_json'], {'unanswered': [], 'closed': OLD, 'session': NEW})

    def test_an_agent_the_owner_turned_off_is_not_opened_again(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.opener.off = True
        self.step(1.0)
        self.step(compaction.RETRY_SECONDS)
        self.assertEqual((self.opener.replaced, self.controller._flows, self.rows()[0]['opened_at']), ([], {}, None))

    def test_the_opening_is_written_after_the_close_so_a_message_that_reached_the_closing_conversation_is_in_it(self):
        self.say('Pay the creators today.', 10)
        self.fill()
        self.step()
        self.file_handoff()
        self.session.end_turn()
        self.now += timedelta(minutes=10)
        self.opener.on_close = lambda: self.say('And book the car in.', 125)       # typed while the conversation was closing
        self.step(1.0)
        text, = self.opener.texts
        self.assertIn("THE OWNER'S MESSAGES THAT ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them.\n"
                      '[2026-11-18 11:05 UTC, chat] And book the car in.', text)

    # -- the client's own compaction ----------------------------------------------------------------------------------

    def test_only_in_the_only_mode_is_an_agents_session_started_without_the_clients_own_compaction(self):
        self.assertTrue(self.make(mode='only').replaces_client(self.lead))
        self.assertTrue(self.make(mode='only').replaces_client(self.worker))
        self.assertFalse(self.make(mode='only').replaces_client(self.owner))       # not an agent
        self.assertFalse(self.make(mode='only').replaces_client('nobody'))
        self.assertFalse(self.make(mode='on').replaces_client(self.worker))
        self.assertFalse(self.make(mode='off').replaces_client(self.worker))
        with mock.patch.object(self.db, 'read', side_effect=RuntimeError('database gone')):
            self.assertFalse(self.make(mode='only').replaces_client(self.worker))  # cannot tell: the client's stays on
        self.assertFalse(self.make(mode='on').replaces_client(self.lead))          # on: the client's stays behind this one
        self.assertFalse(self.make(mode='off').replaces_client(self.lead))
        self.assertTrue(self.make(mode='only').enabled)
        with mock.patch.dict('os.environ', {compaction.ENVIRONMENT: ''}):
            self.assertEqual(compaction.mode_by_environment(), 'only')     # the default
        for value, mode in (('1', 'on'), ('on', 'on'), ('only', 'only'), (' ONLY ', 'only'), ('0', 'off'), ('off', 'off')):
            with mock.patch.dict('os.environ', {compaction.ENVIRONMENT: value}):
                self.assertEqual(compaction.mode_by_environment(), mode)

    # -- the last messages --------------------------------------------------------------------------------------------

    def transcript(self, *records):
        folder = Path(tempfile.mkdtemp(prefix='compaction tail '))
        self.addCleanup(__import__('shutil').rmtree, folder, True)
        path = folder / 'conversation.jsonl'
        path.write_text(''.join(json.dumps(record) + '\n' for record in records) + 'not json\n')
        return str(path)

    def test_the_tail_is_the_last_messages_before_the_request_word_for_word(self):
        said = lambda text: {'type': 'user', 'message': {'role': 'user', 'content': text}}
        does = lambda *blocks: {'type': 'assistant', 'message': {'content': list(blocks)}}
        path = self.transcript(
            said('Pay the creators today. The card is 4111 1111 1111 1111 and the password: hunter2.'),
            said('<qorqut-system-input id="abcdefgh" type="inbox_nudge">\nYou have new inbox events.\n</qorqut-system-input>'),
            {'type': 'user', 'isMeta': True, 'message': {'content': 'Caveat: a note of the client'}},
            does({'type': 'thinking', 'thinking': 'private'}, {'type': 'text', 'text': 'Paying Liam now.'},
                 {'type': 'tool_use', 'name': 'wise_transfer', 'input': {'to': 'Liam', 'memo': 'x' * 400}}),
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'accepted ' + 'y' * 1200}]}},
            {'type': 'assistant', 'isSidechain': True, 'message': {'content': [{'type': 'text', 'text': 'a subagent speaking'}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't2', 'is_error': True,
                                                      'content': [{'type': 'text', 'text': 'no such payee'}]}]}},
            {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'And book the car in.'}},
            {'type': 'attachment', 'attachment': {'type': 'queued_command',
                                                  'prompt': '<qorqut-handoff-request>\nYour context is nearly full.\n</qorqut-handoff-request>'}},
            does({'type': 'text', 'text': 'Filing my handoff.'}))
        self.assertEqual(transcript_tail(path).split('\n'), [
            'OWNER: Pay the creators today. The card is [number removed] and the password: [removed]',
            'YOU: Paying Liam now.',
            'TOOL CALL: wise_transfer {"to": "Liam", "memo": "' + 'x' * 276 + ' …[cut]',
            'TOOL RESULT: accepted ' + 'y' * 991 + ' …[cut]',
            'TOOL RESULT: ERROR [{"type": "text", "text": "no such payee"}]',
            'OWNER: And book the car in.'])

    def test_a_stopped_call_in_the_tail_does_not_tell_the_next_conversation_to_stop_and_wait(self):
        stopped = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
                   "the new_string was NOT written to the file). STOP what you are doing and wait for the user to tell you how "
                   "to proceed. Correction to the text above: this call was stopped while running. The instruction to stop and "
                   "wait still stands.")
        path = self.transcript(
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'inbox_list', 'input': {}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'is_error': True,
                                                      'content': [{'type': 'text', 'text': stopped}]}]}},
            {'type': 'user', 'message': {'content': [{'type': 'text', 'text': '[Request interrupted by user for tool use]'}]}})
        tail = transcript_tail(path)
        self.assertEqual(tail.split('\n'), ['TOOL CALL: inbox_list {}', 'TOOL RESULT: ' + compaction.STOPPED_CALL_NOTE])
        self.assertNotIn('wait for the user', tail)
        self.assertNotIn('still stands', tail)

    @staticmethod
    def codex_said(role, text):
        kind = 'output_text' if role == 'assistant' else 'input_text'
        return {'type': 'response_item', 'payload': {'type': 'message', 'role': role, 'content': [{'type': kind, 'text': text}]}}

    def test_the_tail_of_a_codex_rollout_is_the_last_messages_before_the_request_word_for_word(self):
        said = self.codex_said
        item = lambda **payload: {'type': 'response_item', 'payload': payload}
        event = lambda kind, **payload: {'type': 'event_msg', 'payload': {'type': kind, **payload}}
        path = self.transcript(
            {'type': 'session_meta', 'payload': {'id': OLD, 'instructions': 'base'}},
            said('developer', '<permissions instructions>\nfull access\n</permissions instructions>'),
            said('user', '<environment_context>\n<cwd>/x</cwd>\n</environment_context>'),
            said('user', '# AGENTS.md instructions for /x/agent\n\n<INSTRUCTIONS>\nYou are Ordubashy.\n</INSTRUCTIONS>'),
            said('developer', 'Start hook text, plain.'),
            {'type': 'turn_context', 'payload': {'model': 'gpt'}},
            event('task_started'),
            said('user', 'Pay the creators today. The card is 4111 1111 1111 1111 and the password: hunter2.'),
            event('user_message', message='Pay the creators today.'),
            said('user', '<qorqut-system-input id="abcdefgh" type="inbox_nudge">\nYou have new inbox events.\n</qorqut-system-input>'),
            item(type='reasoning', summary=[{'type': 'summary_text', 'text': 'private'}]),
            said('assistant', 'Paying Liam now.'),
            item(type='custom_tool_call', name='exec', input='wise transfer --to Liam --memo ' + 'x' * 400, call_id='c1',
                 status='completed'),
            item(type='custom_tool_call_output', call_id='c1', output='accepted ' + 'y' * 1200),
            item(type='function_call', name='qorqut__ping', arguments='{"to": "Liam"}', call_id='c2'),
            item(type='function_call_output', call_id='c2', output=[{'type': 'input_text', 'text': 'no such payee'}]),
            item(type='additional_tools', tools=[]),
            {'type': 'world_state', 'payload': {'x': 1}}, {'type': 'token_usage_record', 'payload': {'tokens': 1}},
            {'type': 'compacted', 'payload': {'message': 'This session is being continued'}},
            {'type': 'something_new', 'payload': ['odd']}, item(type='message', role='user', content='not a list'),
            item(type='local_shell_call', action={}), {'type': 'response_item', 'payload': 'odd'},
            event('agent_message', message='Paying Liam now.'),
            said('user', 'And book the car in.'),
            said('user', '<qorqut-handoff-request>\nYour context is nearly full.\n</qorqut-handoff-request>'),
            said('assistant', 'Filing my handoff.'))
        self.assertEqual(transcript_tail(path, 'codex').split('\n'), [
            'OWNER: Pay the creators today. The card is [number removed] and the password: [removed]',
            'YOU: Paying Liam now.',
            'TOOL CALL: exec wise transfer --to Liam --memo ' + 'x' * 269 + ' …[cut]',
            'TOOL RESULT: accepted ' + 'y' * 991 + ' …[cut]',
            'TOOL CALL: qorqut__ping {"to": "Liam"}',
            'TOOL RESULT: no such payee',
            'OWNER: And book the car in.'])
        self.assertEqual(transcript_tail(path), '')        # read as a Claude Code transcript it says nothing
        self.assertEqual(transcript_tail(path, 'claude'), '')

    def test_the_two_tagged_messages_are_never_the_owners_in_a_codex_conversation(self):
        request = '<qorqut-handoff-request>\nYour context is nearly full.\n</qorqut-handoff-request>'
        opening = '<qorqut-handoff>\nThis conversation continues your work.\n</qorqut-handoff>'
        path = self.transcript(self.codex_said('user', opening), self.codex_said('assistant', 'Continuing.'))
        self.assertEqual(transcript_tail(path, 'codex'), 'YOU: Continuing.')
        projector = projection.Projector('codex', OLD)
        projector.feed(NS(kind='json', value={'type': 'session_meta', 'payload': {'id': OLD}}, offset=0, length=10, end=10))
        for offset, text in ((10, request), (20, opening)):
            result = projector.feed(NS(kind='json', value={'type': 'event_msg', 'payload': {'type': 'user_message', 'message': text}},
                                       offset=offset, length=10, end=offset + 10))
            self.assertEqual((result.entries, result.hidden), ((), True))

    def test_hidden_handoff_turn_for_claude_until_a_visible_owner_message(self):
        projector = projection.Projector('claude', OLD)

        def feed(kind, text, offset, final=False):
            value = {'type': kind, 'sessionId': OLD, 'uuid': str(offset), 'message': {
                'content': [{'type': 'text', 'text': text}], 'stop_reason': 'end_turn' if final else None}}
            return projector.feed(NS(kind='json', value=value, offset=offset, length=10, end=offset + 10))

        feed('user', 'Please do this.', 0)
        before = feed('assistant', 'Doing it.', 10, final=True)
        self.assertEqual((before.entry.text, before.completion.preview), ('Doing it.', 'Doing it.'))
        request = '<qorqut-handoff-request>File now.</qorqut-handoff-request>'
        self.assertEqual(feed('user', request, 20).entries, ())
        projector = projection.Projector('claude', OLD, projection.ProjectorState.load(projector.state.dump()))
        for kind, text, final in (('assistant', 'Filing.', False),
                                  ('user', '<qorqut-handoff-notice>Internal.</qorqut-handoff-notice>', False),
                                  ('assistant', 'Filed.', True), ('assistant', 'Still hidden.', True)):
            result = feed(kind, text, 30, final=final)
            self.assertEqual((result.entries, result.completion), ((), None))
        self.assertEqual(feed('user', 'Are you there?', 40).entry.text, 'Are you there?')
        after = feed('assistant', 'Yes.', 50, final=True)
        self.assertEqual((after.entry.text, after.completion.preview), ('Yes.', 'Yes.'))

    def test_hidden_handoff_turn_for_codex_including_the_turn_end_fallback(self):
        projector = projection.Projector('codex', OLD)

        def feed(value, offset):
            return projector.feed(NS(kind='json', value=value, offset=offset, length=10, end=offset + 10))

        def user(text):
            return {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': text}}

        def assistant(text, channel='final'):
            return {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'channel': channel,
                    'content': [{'type': 'output_text', 'text': text}]}}

        def end(text):
            return {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': text}}

        feed({'type': 'session_meta', 'payload': {'id': OLD}}, 0)
        feed(user('Please do this.'), 10)
        before = feed(assistant('Doing it.'), 20)
        self.assertEqual((before.entry.text, before.completion.preview), ('Doing it.', 'Doing it.'))
        feed(end('Doing it.'), 30)
        feed(user('<qorqut-handoff-request>File now.</qorqut-handoff-request>'), 40)
        projector = projection.Projector('codex', OLD, projection.ProjectorState.load(projector.state.dump()))
        for offset, value in ((50, assistant('Filing.', 'commentary')),
                              (60, user('<qorqut-handoff-notice>Internal.</qorqut-handoff-notice>')),
                              (70, assistant('Filed.')), (80, end('Filed.'))):
            result = feed(value, offset)
            self.assertEqual((result.entries, result.completion), ((), None))
        self.assertEqual(feed(user('Are you there?'), 90).entry.text, 'Are you there?')
        after = feed(end('Yes.'), 100)
        self.assertEqual((after.entry.text, after.completion.preview), ('Yes.', 'Yes.'))

    def test_the_tail_keeps_the_newest_messages_within_its_bounds_and_is_empty_without_a_transcript(self):
        records = [{'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': f'step {number} ' + 'z' * 900}]}}
                   for number in range(30)]
        tail = transcript_tail(self.transcript(*records))
        self.assertLessEqual(len(tail), compaction.TAIL_CAP)
        self.assertTrue(tail.endswith('step 29 ' + 'z' * 900))
        self.assertNotIn('step 17 ', tail)                 # twelve messages at most
        self.assertEqual(transcript_tail(None), '')
        self.assertEqual(transcript_tail('/nonexistent/conversation.jsonl'), '')
        self.assertEqual(transcript_tail(self.transcript({'type': 'response_item', 'payload': {'role': 'user'}})), '')
        codex = [self.codex_said('assistant', f'step {number} ' + 'z' * 900) for number in range(30)]
        tail = transcript_tail(self.transcript(*codex), 'codex')
        self.assertLessEqual(len(tail), compaction.TAIL_CAP)
        self.assertTrue(tail.endswith('step 29 ' + 'z' * 900))
        self.assertNotIn('step 17 ', tail)
        self.assertEqual(transcript_tail('/nonexistent/rollout.jsonl', 'codex'), '')

    def talk(self, *records):
        """The host has no usage (a provider whose live stream carries none); the transcript has the conversation."""
        self.session.usage, self.session.transcript = None, str(self.workspaces / 'talk.jsonl')
        Path(self.session.transcript).write_text(''.join(json.dumps(record) + '\n' for record in records))

    def test_without_live_numbers_the_last_answers_own_count_and_an_error_text_has_none(self):
        def answer(tokens):
            return {'type': 'assistant', 'message': {'content': [], 'usage': {'input_tokens': tokens, 'cache_read_input_tokens': 20_000}}}
        self.talk(answer(400_000))
        self.step()
        self.assertEqual(self.session.sent, [])
        self.talk(answer(510_000), {'type': 'assistant', 'message': {'content': [], 'usage': {'input_tokens': 0}}})
        self.step()
        self.assertEqual(len(self.session.sent), 1)

    def test_without_any_numbers_the_text_is_measured_against_the_models_own_limit(self):
        self.talk({'type': 'user', 'message': {'content': 'word ' * 120_000}})                  # 150,000 tokens
        self.step()
        self.assertEqual(self.session.sent, [])
        with mock.patch.object(compaction.sessions, 'get', lambda connection, agent: {'model': 'small', 'client': 'claude'}), \
                mock.patch.object(compaction.session_models, 'entry_for_row', lambda paths, row: {'context_tokens': 200_000}):
            self.step()
        self.assertEqual(len(self.session.sent), 1)


class ResumeCutNoteTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'conversation.jsonl'
        self.database = NS(connection=sqlite3.connect(':memory:'))
        self.database.connection.row_factory = sqlite3.Row
        self.database.connection.executescript('''
            CREATE TABLE native_sessions (agent_id TEXT, provider TEXT, conversation_id TEXT, generation INTEGER,
                ended_at TEXT, transcript_path TEXT);
            CREATE TABLE native_captures (agent_id TEXT, provider TEXT, conversation_id TEXT, transcript_path TEXT);
        ''')
        database = self.database

        @contextlib.contextmanager
        def read():
            yield NS(connection=database.connection)

        self.database.read = read
        stopped = ("The user doesn't want to proceed with this tool use. STOP what you are doing and wait for the user to tell "
                   "you how to proceed.")
        self.records = [
            {'type': 'assistant', 'timestamp': '2026-12-20T11:05:10.000Z',
             'message': {'content': [{'type': 'tool_use', 'id': 'call-1', 'name': 'inbox_list', 'input': {}}]}},
            {'type': 'user', 'timestamp': '2026-12-20T11:05:21.000Z',
             'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'call-1', 'is_error': True, 'content': stopped}]}},
            {'type': 'user', 'timestamp': '2026-12-20T11:05:22.000Z',
             'message': {'content': '[Request interrupted by user for tool use]'}},
        ]

    def session(self, ended_at):
        connection = self.database.connection
        connection.execute('DELETE FROM native_sessions')
        if ended_at is not None:
            connection.execute('INSERT INTO native_sessions VALUES (?,?,?,?,?,?)',
                               ('agent-1', 'claude', 'conversation-1', 1, ended_at, str(self.path)))
        connection.commit()

    def note(self):
        self.path.write_text(''.join(json.dumps(record) + '\n' for record in self.records))
        return compaction.resume_cut_note(self.database, 'agent-1', 'conversation-1')

    def test_only_a_stopped_call_followed_by_a_nearby_process_end_gets_the_note(self):
        self.session('2026-12-20T11:05:29.000Z')
        note = self.note()
        self.assertEqual(note, compaction.RESUME_CUT_NOTE.format(time='11:05', tool_clause=', during the call inbox_list'))

        base = list(self.records)
        self.records = [{'type': 'user', 'timestamp': '2026-12-20T11:05:22.000Z',
                         'message': {'content': '[Request interrupted by user]'}}]
        self.assertEqual(self.note(), compaction.RESUME_CUT_NOTE.format(time='11:05', tool_clause=''))

        self.records = base
        self.records.extend([
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'No response requested.'}]}},
            {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'later'}},
            {'type': 'user', 'message': {'content': '<qorqut-handoff-notice>internal</qorqut-handoff-notice>'}},
        ])
        self.assertEqual(self.note(), note)

        self.records = base + [
            {'type': 'user', 'origin': {'kind': 'system'},
             'message': {'content': '<qorqut-system-input id="m1" type="wake">Take up your work.</qorqut-system-input>'}}
        ]
        self.assertIsNone(self.note())

        self.session('2026-12-20T11:10:21.000Z')
        self.records = base
        self.assertIsNone(self.note())

        self.session('2026-12-20T11:05:29.000Z')
        self.records.append({'type': 'user', 'origin': {'kind': 'human'}, 'message': {'content': 'Keep going.'}})
        self.assertIsNone(self.note())

    def test_a_resumed_conversation_is_told_of_lost_background_work_within_the_start_hooks_limit(self):
        # Output files where the client keeps them have long paths; the note must still fit beside the cut turn's.
        tasks = Path(self.folder.name) / ('-workspace-' + 'x' * 110) / 'tasks'
        tasks.mkdir(parents=True)

        def launch(number):
            identity = f'b{number}'
            (tasks / f'{identity}.output').write_text('so far')
            return [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': identity, 'name': 'Bash', 'input': {
                        'description': f'Check number {number} ' + 'and more ' * 20, 'run_in_background': True}}]}},
                    {'type': 'user', 'timestamp': '2026-12-20T11:00:00.000Z', 'toolUseResult': {
                        'backgroundTaskId': identity, 'backgroundOutputPath': str(tasks / f'{identity}.output')},
                     'message': {'content': [{'type': 'tool_result', 'tool_use_id': identity, 'content': 'Running'}]}}]

        stopped = self.records
        self.records = [record for number in range(6) for record in launch(number)]
        self.session('2026-12-20T11:05:29.000Z')
        alone = self.note()
        self.assertTrue(alone.startswith(background_left.HEADING))
        self.assertLessEqual(len(alone), compaction.RESUME_NOTE_CHARACTERS)
        # With a cut turn too, both fit; the start hook would leave out a longer note altogether.
        self.records += stopped
        both = self.note()
        self.assertTrue(both.startswith('Your last turn was cut off at 11:05 UTC'))
        self.assertIn('\n\n' + background_left.HEADING, both)
        self.assertIn('"Check number 5 ', both)                       # the latest is named even then
        self.assertIn('earlier; their output files are in the same folder', both)
        self.assertLessEqual(len(both), compaction.RESUME_NOTE_CHARACTERS)

        self.session(None)
        self.assertIsNone(self.note())

    def test_a_codex_turn_abort_gets_the_same_note(self):
        self.records = [
            {'type': 'session_meta', 'timestamp': '2026-12-20T11:05:10.000Z',
             'payload': {'id': 'conversation-1', 'model_provider': 'openai'}},
            {'type': 'event_msg', 'timestamp': '2026-12-20T11:05:21.000Z',
             'payload': {'type': 'turn_aborted', 'turn_id': 'turn-1'}},
        ]
        self.session('2026-12-20T11:05:29.000Z')
        self.database.connection.execute("UPDATE native_sessions SET provider='codex'")
        note = self.note()
        self.assertEqual(note, compaction.RESUME_CUT_NOTE.format(time='11:05', tool_clause=''))

        self.records.insert(1, {'type': 'response_item', 'timestamp': '2026-12-20T11:05:20.000Z',
                                'payload': {'type': 'function_call', 'call_id': 'call-1', 'name': 'tasks_get', 'arguments': '{}'}})
        self.assertEqual(self.note(), compaction.RESUME_CUT_NOTE.format(time='11:05', tool_clause=', during the call tasks_get'))

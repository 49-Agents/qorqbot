"""What one build of the owner's attention queue costs: the agent profiles are read in one query, the owner is resolved once per
request, and the owner's viewed and discarded files are read only when they changed and locked only when something is written."""
from datetime import date
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, new_id

import qorqut.attention_queue as attention_queue
import qorqut.reply_notifications as reply_notifications
from qorqut.attention_queue import discarded, queue, viewed
from qorqut.reply_notifications import replies

from private_thread_runtime import build_runtime, create, reply, with_schedules
from test_attention_queue_revalidation import STAMP

PROFILE_QUERY = re.compile(r'FROM agent_profiles\s+WHERE\s+agent_id', re.I)


class Build(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.runtime = runtime = with_schedules(build_runtime(self.directory))
        self.addCleanup(runtime.database.close)
        runtime.changes = runtime.database.assembly.change_publisher
        self.statements = []

    def trace(self):
        """Record every statement of every connection of the runtime's database from now on."""
        database = self.runtime.database
        connect = database._connect

        def traced():
            connection = connect()
            connection.set_trace_callback(self.statements.append)
            return connection
        database._connect = traced
        self.addCleanup(setattr, database, '_connect', connect)
        for connection in list(database._pool):
            connection.set_trace_callback(self.statements.append)

    def agent(self, name):
        """An active supported global with an unread reply, so the queue lists it as a candidate."""
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': name})
            uow.repository('agent_profiles', project_id=None).insert({'agent_id': identity, 'principal_id': identity,
                'name': name, 'workspace': str(self.directory / name), 'status': 'active',
                'profile_json': {'name': name, 'status': 'active', 'role': {'id': 'session'}, 'runtime': 'test',
                    'icon': 'star', 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
            uow.connection.execute('INSERT INTO native_replies(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,'
                'completion_sequence,receipt_id,raw_offset,raw_length,completed_at,indexed_at,preview) VALUES(?,?,?,?,?,?,?,1,?,0,1,?,?,?)',
                (new_id().replace('-', '') * 2, identity, 'claude', name, name, 'native_id', name, name, STAMP, STAMP, 'A finished reply'))
        return identity

    def stored_presentation(self, agent_id):
        with self.runtime.database.read() as uow:
            data = json.loads(uow.connection.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?', (agent_id,)).fetchone()[0])
        return {key: data[key] for key in ('role', 'icon', 'name', 'scope') if key in data}


class ProfileQueryTests(Build):
    def test_every_candidate_gets_its_profile_from_one_query(self):
        runtime = self.runtime
        for number in range(3):
            reply(runtime, create(runtime, title=f'Thread {number}'), f'Answer {number}')
        agents = [self.agent(f'worker-{number}') for number in range(4)]
        self.trace()
        items = queue(runtime, runtime.owner)['items']
        self.assertGreaterEqual(len(items), 5)
        self.assertEqual(len([statement for statement in self.statements if PROFILE_QUERY.search(statement)]), 1)
        for item in items:
            if item.get('agent_id'):
                self.assertEqual(item['presentation'], self.stored_presentation(item['agent_id']), item['kind'])
            else:
                self.assertNotIn('presentation', item)
        self.assertTrue({item['agent_id'] for item in items if item['kind'] == 'global'} >= set(agents))
        self.assertNotIn('viewbox', {item['kind'] for item in items})

    def test_a_queue_with_no_agent_candidates_reads_no_profile(self):
        self.trace()
        queue(self.runtime, self.runtime.owner)
        self.assertEqual([statement for statement in self.statements if PROFILE_QUERY.search(statement)], [])


class OwnerCheckTests(Build):
    def setUp(self):
        super().setUp()
        self.owner = self.runtime.owner.principal_id
        signoff = create(self.runtime)
        reply(self.runtime, signoff)

    def counted(self):
        """Count the read units a call opens and the owner lookups its two modules make."""
        calls = {'reads': 0, 'queue': 0, 'replies': 0}
        read = self.runtime.database.read

        def counting_read(*arguments, **options):
            calls['reads'] += 1
            return read(*arguments, **options)
        patchers = [patch.object(self.runtime.database, 'read', counting_read)]
        for name, module in (('queue', attention_queue), ('replies', reply_notifications)):
            real = module.installation_owner

            def counting_owner(uow, _real=real, _name=name):
                calls[_name] += 1
                return _real(uow)
            patchers.append(patch.object(module, 'installation_owner', counting_owner))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls

    def test_the_queue_resolves_the_owner_once_and_replies_do_not_look_again(self):
        calls = self.counted()
        queue(self.runtime, self.runtime.owner)
        self.assertEqual((calls['queue'], calls['replies']), (1, 0))
        self.assertEqual(calls['reads'], 3)         # the owner check's own unit, the reply build and the queue itself

    def test_an_owner_resolved_by_the_request_is_not_looked_up_again(self):
        calls = self.counted()
        queue(self.runtime, self.runtime.owner, owner=self.owner)
        self.assertEqual((calls['queue'], calls['replies']), (0, 0))
        self.assertEqual(calls['reads'], 2)         # the reply build and the queue itself
        calls.update(reads=0)
        replies(self.runtime, self.runtime.owner, True, 0, owner=self.owner)
        self.assertEqual((calls['queue'], calls['replies'], calls['reads']), (0, 0, 1))

    def test_replies_called_alone_still_resolve_the_owner_in_their_own_unit(self):
        calls = self.counted()
        replies(self.runtime, self.runtime.owner)
        self.assertEqual((calls['queue'], calls['replies'], calls['reads']), (0, 1, 1))

    def test_a_caller_who_is_not_the_owner_is_refused_as_before(self):
        runtime = self.runtime
        for owner in (None, self.owner):
            for ctx in (runtime.worker, runtime.coordinator):
                with self.subTest(owner=owner, caller=ctx.principal_kind):
                    with self.assertRaises(DomainError) as refused:
                        queue(runtime, ctx, owner=owner)
                    self.assertEqual((refused.exception.code, str(refused.exception)), ('forbidden', 'Attention queue is owner-only'))
                    with self.assertRaises(DomainError) as refused:
                        replies(runtime, ctx, owner=owner)
                    self.assertEqual((refused.exception.code, str(refused.exception)), ('forbidden', 'Reply notifications are owner-only'))
        # The owner the request resolved decides, not the context's own claim: another principal's id is not the owner's.
        with self.assertRaises(DomainError) as refused:
            queue(runtime, runtime.owner, owner=runtime.worker.principal_id)
        self.assertEqual(refused.exception.code, 'forbidden')
        with self.assertRaises(DomainError) as refused:
            replies(runtime, runtime.owner, owner=runtime.worker.principal_id)
        self.assertEqual(refused.exception.code, 'forbidden')


class SavedFilesTests(Build):
    def setUp(self):
        super().setUp()
        self.owner = self.runtime.owner.principal_id
        self.folder = self.runtime.paths.runtime / 'dashboard-preferences'
        self.day = date.today().isoformat()
        self.old = 'calendar:2001-01-01:["conn","cal","event"]'
        self.new = f'calendar:{self.day}:["conn","cal","event"]'

    def watch(self):
        """Count the locks taken, the files read and the directories made from now on."""
        calls = {'locks': 0, 'reads': 0, 'folders': 0}
        held, read_text, mkdir = attention_queue.locks.held, Path.read_text, Path.mkdir

        def counting_held(*arguments, **options):
            calls['locks'] += 1
            return held(*arguments, **options)

        def counting_read(path, *arguments, **options):
            calls['reads'] += path.suffix == '.json'
            return read_text(path, *arguments, **options)

        def counting_mkdir(path, *arguments, **options):
            calls['folders'] += path.name == 'dashboard-preferences'
            return mkdir(path, *arguments, **options)
        for patcher in (patch.object(attention_queue.locks, 'held', counting_held), patch.object(Path, 'read_text', counting_read),
                        patch.object(Path, 'mkdir', counting_mkdir)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls

    def test_a_read_with_no_files_makes_no_folder_and_takes_no_lock(self):
        calls = self.watch()
        for _ in range(2):
            self.assertEqual((viewed(self.runtime.paths.runtime, self.owner), discarded(self.runtime.paths.runtime, self.owner)), (set(), set()))
        self.assertEqual(calls, {'locks': 0, 'reads': 0, 'folders': 0})
        self.assertFalse(self.folder.exists())

    def test_reads_of_unchanged_files_parse_nothing_and_take_no_lock(self):
        directory = self.runtime.paths.runtime
        viewed(directory, self.owner, ['a', 'b'])
        discarded(directory, self.owner, [self.new])
        viewed(directory, self.owner), discarded(directory, self.owner)       # the first read of each file parses it
        calls = self.watch()
        for _ in range(3):
            self.assertEqual(viewed(directory, self.owner), {'a', 'b'})
            self.assertEqual(discarded(directory, self.owner), {self.new})
        self.assertEqual(calls, {'locks': 0, 'reads': 0, 'folders': 0})
        # The answer is the caller's own copy: changing it changes nothing stored or shared.
        viewed(directory, self.owner).add('c')
        self.assertEqual(viewed(directory, self.owner), {'a', 'b'})

    def test_a_changed_file_is_read_again_whoever_changed_it(self):
        directory = self.runtime.paths.runtime
        viewed(directory, self.owner, ['a'])
        self.assertEqual(viewed(directory, self.owner), {'a'})
        path = next(self.folder.glob('*.attention.json'))
        path.write_text(json.dumps(['a', 'written elsewhere']))          # another process, same inode
        calls = self.watch()
        self.assertEqual(viewed(directory, self.owner), {'a', 'written elsewhere'})
        self.assertEqual((calls['reads'], calls['locks']), (1, 0))
        replacement = path.with_name('replacement.json')
        replacement.write_text(json.dumps(['replaced']))
        replacement.replace(path)
        self.assertEqual(viewed(directory, self.owner), {'replaced'})
        self.assertEqual(calls['reads'], 2)

    def test_writes_still_take_the_lock_and_are_seen_by_the_next_read(self):
        directory = self.runtime.paths.runtime
        calls = self.watch()
        self.assertEqual(viewed(directory, self.owner, ['a']), {'a'})
        self.assertEqual(calls['locks'], 1)
        self.assertGreaterEqual(calls['folders'], 1)
        self.assertEqual(viewed(directory, self.owner, ['b'], ['a']), {'b'})
        self.assertEqual(viewed(directory, self.owner), {'b'})
        self.assertEqual(calls['locks'], 2)
        self.assertEqual(viewed(directory, self.owner, unviewed=['b']), set())
        self.assertEqual(viewed(directory, self.owner), set())

    def test_old_discarded_keys_are_dropped_under_the_lock_when_read(self):
        directory = self.runtime.paths.runtime
        self.folder.mkdir(parents=True)
        path = self.folder / (__import__('hashlib').sha256(self.owner.encode()).hexdigest() + '.calendar-discarded.json')
        path.write_text(json.dumps([self.old, self.new]))
        calls = self.watch()
        self.assertEqual(discarded(directory, self.owner), {self.new})        # the pruning write happens, as before
        self.assertEqual(calls['locks'], 1)
        self.assertEqual(json.loads(path.read_text()), [self.new])
        calls.update(reads=0)
        self.assertEqual(discarded(directory, self.owner), {self.new})
        self.assertEqual((calls['locks'], calls['reads']), (1, 0))            # and a read of the pruned file is cheap again

    def test_a_new_day_prunes_what_the_stored_answer_still_held(self):
        directory = self.runtime.paths.runtime
        soon_old = 'calendar:2026-11-01:["conn","cal","event"]'
        with patch.object(attention_queue, 'date', type('Day', (), {'today': staticmethod(lambda: date(2026, 11, 20))})):
            self.assertEqual(discarded(directory, self.owner, [soon_old]), {soon_old})
            self.assertEqual(discarded(directory, self.owner), {soon_old})
        calls = self.watch()
        with patch.object(attention_queue, 'date', type('Day', (), {'today': staticmethod(lambda: date(2026, 12, 20))})):
            self.assertEqual(discarded(directory, self.owner), set())          # thirty days later it is out of the window
        self.assertEqual(calls['locks'], 1)

    def test_the_queue_uses_them_without_changing_its_answer(self):
        runtime = self.runtime
        signoff = create(runtime)
        reply(runtime, signoff)
        first = queue(runtime, runtime.owner)
        viewed_ids = next(item for item in first['items'] if item['kind'] == 'signoff')['viewed_ids']
        queue(runtime, runtime.owner, {'viewed': viewed_ids})
        queue(runtime, runtime.owner)               # the first read of each file parses it
        calls = self.watch()
        second = queue(runtime, runtime.owner)
        self.assertNotIn(signoff['id'], {item.get('signoff_id') for item in second['items']})
        self.assertEqual((calls['locks'], calls['reads']), (0, 0))
        queue(runtime, runtime.owner, {'unviewed': viewed_ids})
        self.assertIn(signoff['id'], {item.get('signoff_id') for item in queue(runtime, runtime.owner)['items']})


if __name__ == '__main__':
    unittest.main()

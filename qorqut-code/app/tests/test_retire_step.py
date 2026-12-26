"""The retire pre-step end to end: hand-over, archive, journal, folder moves, dry run, and its place in the upgrade."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.instance_paths import InstancePaths
from qorqut.migration import retire_permanent_workers as retire
from qorqut.migration import upgrade

WORKER, OLD, MANAGER, OWNER = 'worker00-0000-0000-0000-000000000001', 'oldmgr00-0000-0000-0000-000000000002', 'manager0-0000-0000-0000-000000000003', 'owner000-0000-0000-0000-000000000004'
KEEPER = 'keeper00-0000-0000-0000-000000000005'


def profile(role, status='active'):
    return json.dumps({'role': {'id': role}, 'scope': {'kind': 'ecosystem'}, 'status': status})


def checked_files(archive):
    """Every place that the archive's ``SHA256SUMS`` names, each proven against its file. The format is that of ``sha256sum``."""
    found = set()
    for line in os.fsdecode((Path(archive) / 'SHA256SUMS').read_bytes()).split('\n')[:-1]:
        digest, name = line.lstrip('\\').split('  ', 1)
        if line.startswith('\\'):
            name = re.sub(r'\\(.)', lambda found: '\n' if found[1] == 'n' else found[1], name)
        if hashlib.sha256((Path(archive) / name).read_bytes()).hexdigest() != digest:
            raise AssertionError(f'{name} does not have the checksum in SHA256SUMS')
        found.add(name)
    return found


class RetireStepTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name) / 'instance'
        (root / 'operations' / '.runtime').mkdir(parents=True)
        self.paths = InstancePaths(root, {})
        before = upgrade.chain(tables=())[upgrade.STATES.index('session_schedules')][0]
        Database(self.paths.database, assembly=before).initialize_target().close()
        self.db = sqlite3.connect(self.paths.database, isolation_level=None)
        self.addCleanup(self.db.close)
        install_sql_functions(self.db)
        db = self.db
        for identity, kind in ((OWNER, 'human'), (MANAGER, 'agent'), (WORKER, 'agent'), (OLD, 'agent'), (KEEPER, 'agent')):
            db.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES(?,?,?,'now','now')", (identity, kind, identity[:7]))
        db.execute("INSERT INTO installation(id,installation_id,owner_principal_id,created_at,updated_at,management_coordinator_id) "
                   "VALUES('service','11111111-1111-4111-8111-111111111111',?,'now','now',?)", (OWNER, MANAGER))
        for identity, name, role, status in ((MANAGER, 'ordubashy', 'ordubashy', 'active'), (WORKER, 'atlas', 'global-worker', 'active'),
                                             (OLD, 'ordubashy-old', 'ordubashy', 'inactive'), (KEEPER, 'watcher', 'watcher', 'active')):
            db.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,status,profile_json,created_at,updated_at) "
                       "VALUES(?,?,?,?,?,?,'now','now')", (identity, identity, name, '/w/' + name, status, profile(role, status)))
        for identity in (WORKER, OLD, MANAGER):
            folder = self.paths.agent_workspace(identity)
            (folder / 'files').mkdir(parents=True)
            (folder / 'files' / 'note.txt').write_text(identity)
        db.execute("INSERT INTO tasks(project_id,id,title,status,worker_ids_json,created_by,created_at,updated_at) "
                   "VALUES(NULL,'t1','Open task','open',?,?,'now','now')", (json.dumps([WORKER]), OWNER))
        db.execute("INSERT INTO reminders(id,project_id,creator_id,authority_principal_id,recipient_id,text,state,next_at,created_at,updated_at) "
                   "VALUES('r1',NULL,?,?,?,'Call back','scheduled','later','now','now')", (OWNER, OWNER, WORKER))
        for identity, sender, recipients, status in (('b-end', WORKER, [WORKER], 'active'), ('b-trim', OWNER, [WORKER, KEEPER], 'active'),
                                                     ('b-keep', OWNER, [KEEPER], 'active')):
            db.execute("INSERT INTO broadcasts(id,project_id,sender_id,name,created_by,delivery,message,recipients_json,timing_json,status,"
                       "created_at,updated_at) VALUES(?,NULL,?,?,?,'inbox','hi',?,?,?,'now','now')",
                       (identity, sender, identity, sender, json.dumps([{'agent_id': a, 'project_id': None} for a in recipients]),
                        json.dumps({'kind': 'cron', 'schedule': '0 9 * * 1', 'timezone': 'Europe/Oslo'} if identity == 'b-end' else {'kind': 'once', 'at': 'x'}), status))
        db.execute("UPDATE broadcasts SET message=? WHERE id='b-end'", ('Weekly report ' + 'x' * 700,))
        db.execute("INSERT INTO inbox_events(id,source_type,source_id,event_type,summary,created_at) VALUES(1,'signoffs','s1','response_submitted','Owner said yes','now')")
        db.execute("INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,1)", (WORKER,))
        db.execute("INSERT INTO signoffs(id,review_scope_kind,proposer_principal_id,operation_name,operation_version,proposal_revision,payload_hash,"
                   "change_set,preview_json,expected_targets_json,policy_binding_json,affected_scope_json,state,updated_sequence,created_at,updated_at) "
                   "VALUES('s1','global',?,'tasks_update',1,1,'h',x'00','{}','[]','{}','{}','approved',1,'now','now')", (WORKER,))
        db.execute("INSERT INTO signoffs(id,review_scope_kind,proposer_principal_id,operation_name,operation_version,proposal_revision,payload_hash,"
                   "change_set,preview_json,expected_targets_json,policy_binding_json,affected_scope_json,state,updated_sequence,created_at,updated_at) "
                   "VALUES('s2','global',?,'delegated_assignments_create',1,1,'h',x'00','{}','[]','{}','{}','pending',2,'now','now')", (MANAGER,))
        db.execute("UPDATE change_sequences SET value=2 WHERE name='signoffs'")
        self.notices = []
        patcher = mock.patch.object(retire, '_notice', lambda connection, report, archive: self.notices.append((report, archive)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_step(self):
        self.db.execute('BEGIN IMMEDIATE')
        return retire.run(self.db, self.paths, now='2026-12-20T10:00:00Z')

    def test_hand_over_archive_and_post_commit_moves(self):
        self.db.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.profile_revision',1) WHERE agent_id=?", (WORKER,))
        retirement = self.run_step()
        self.db.execute('COMMIT')
        archive = Path(retirement.archive)
        self.assertEqual(archive.name, 'permanent-workers-20261220')
        self.assertEqual(archive.parent, self.paths.instance_root / 'archive')
        self.assertFalse(Path(str(archive) + '.partial').exists())
        # Not moved before finish(): the folder is still in place, the journal plans both moves.
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual(len(retire._journal(archive / 'moves.jsonl')[0]), 2)
        self.assertEqual(retirement.finish(), [])
        self.assertFalse(self.paths.agent_workspace(WORKER).exists())
        self.assertTrue(self.paths.agent_workspace(MANAGER).exists())          # the coordinator's folder stays
        self.assertEqual((archive / 'folders' / WORKER / 'files' / 'note.txt').read_text(), WORKER)
        self.assertEqual(retirement.finish(), [])                              # idempotent
        # What was written.
        for name in ('README.md', 'HANDOVER.md', 'SHA256SUMS', 'moves.jsonl'):
            self.assertTrue((archive / name).exists(), name)
        exported = json.loads((archive / 'agents' / f'atlas-{WORKER[:8]}.json').read_text())
        self.assertEqual(len(exported['tasks']), 1)
        self.assertEqual(len(exported['agent_profiles']), 1)
        self.assertIn(WORKER[:8], (archive / 'HANDOVER.md').read_text())
        self.assertIn('Owner said yes', (archive / 'HANDOVER.md').read_text())
        self.assertIn('Open task', (archive / 'HANDOVER.md').read_text())
        sums = dict(line.split('  ', 1)[::-1] for line in (archive / 'SHA256SUMS').read_text().splitlines())
        self.assertIn('HANDOVER.md', sums)
        self.assertNotIn('moves.jsonl', sums)
        # Database.
        self.assertEqual(json.loads(self.db.execute("SELECT worker_ids_json FROM tasks WHERE id='t1'").fetchone()[0]), [MANAGER])
        self.assertEqual(self.db.execute("SELECT recipient_id FROM reminders WHERE id='r1'").fetchone()[0], MANAGER)
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'retired')
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (OLD,)).fetchone()[0], 'retired')
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (MANAGER,)).fetchone()[0], 'active')
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (KEEPER,)).fetchone()[0], 'active')
        retired = self.db.execute(
            "SELECT revision, json_extract(profile_json, '$.profile_revision') FROM agent_profiles WHERE status='retired'"
        ).fetchall()
        self.assertEqual(len(retired), 2)
        for revision, profile_revision in retired:
            self.assertEqual(revision, profile_revision)
        self.assertEqual(self.db.execute("SELECT outcome FROM inbox_deliveries WHERE agent_id=?", (WORKER,)).fetchone()[0], 'agent retired')
        self.assertEqual(self.db.execute("SELECT state FROM signoffs WHERE id='s2'").fetchone()[0], 'conflicted')   # removed tool's card closed
        self.assertEqual(len(self.notices), 1)

    def test_recurring_messages_end_or_lose_only_the_retired_recipient(self):
        self.run_step()
        rows = {row[0]: row[1:] for row in self.db.execute('SELECT id,status,recipients_json FROM broadcasts')}
        self.assertEqual(rows['b-end'][0], 'cancelled')                         # its sender retires
        self.assertEqual(rows['b-trim'][0], 'active')
        self.assertEqual([item['agent_id'] for item in json.loads(rows['b-trim'][1])], [KEEPER])
        self.assertEqual(rows['b-keep'], ('active', json.dumps([{'agent_id': KEEPER, 'project_id': None}])))

    def test_refuses_without_paths_and_skips_when_nothing_to_archive(self):
        self.db.execute('BEGIN IMMEDIATE')
        with self.assertRaisesRegex(DomainError, 'Run the offline upgrade command'):
            retire.run(self.db, None)
        self.db.execute('ROLLBACK')
        self.db.execute("UPDATE agent_profiles SET status='retired' WHERE agent_id IN (?,?)", (WORKER, OLD))
        for identity in (WORKER, OLD):
            import shutil
            shutil.rmtree(self.paths.agent_workspace(identity))
        # Already-retired profiles are archived too: they have no folder any more but still hold rows, so an archive is made.
        self.db.execute('BEGIN IMMEDIATE')
        self.assertTrue(retire.run(self.db, self.paths).summary['archived'])
        self.assertEqual(self.notices, [])                                      # only already retired agents: nobody is told again
        self.db.execute('ROLLBACK')
        self.db.execute("DELETE FROM agent_profiles WHERE agent_id IN (?,?)", (WORKER, OLD))
        self.notices.clear()
        self.db.execute('BEGIN IMMEDIATE')
        result = retire.run(self.db, None)
        self.db.execute('ROLLBACK')
        self.assertFalse(result.summary['archived'])
        self.assertEqual(self.notices, [])

    def test_failed_transaction_leaves_no_archive_and_moves_nothing(self):
        retirement = self.run_step()
        copy = Path(self.notices[0][0]['handover_path'])
        self.assertTrue(copy.is_file())
        self.db.execute('ROLLBACK')
        retirement.discard()
        self.assertFalse(copy.exists())
        self.assertFalse((self.paths.instance_root / 'archive' / 'permanent-workers-20261220').exists())
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'active')

    def test_unwritable_archive_stops_before_any_change(self):
        (self.paths.instance_root / 'archive').write_text('a file where the folder must be')
        self.db.execute('BEGIN IMMEDIATE')
        with self.assertRaisesRegex(DomainError, 'could not be written'):
            retire.run(self.db, self.paths)
        self.db.execute('ROLLBACK')
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'active')

    def test_existing_handover_copy_is_never_overwritten(self):
        copy = self.paths.agent_workspace(MANAGER) / 'work' / 'permanent-workers-20261220-HANDOVER.md'
        copy.parent.mkdir(parents=True)
        copy.write_text('Keep this file')
        self.db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(DomainError):
            retire.run(self.db, self.paths, now='2026-12-20T10:00:00Z')
        self.db.execute('ROLLBACK')
        self.assertEqual(copy.read_text(), 'Keep this file')
        self.assertFalse((self.paths.instance_root / 'archive' / 'permanent-workers-20261220').exists())
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'active')

    def test_coordinator_copy_ends_with_the_absolute_archive_path(self):
        retirement = self.run_step()
        self.db.execute('COMMIT')
        archive = Path(retirement.archive)
        copy = self.paths.agent_workspace(MANAGER) / 'work' / f'{archive.name}-HANDOVER.md'
        lines = copy.read_text().rstrip('\n').split('\n')
        self.assertEqual(lines[-1], f'Archive: {archive.absolute()}')
        self.assertEqual(sum(1 for line in lines if line.startswith('Archive: ')), 2)   # the relative wording stays above it
        self.assertNotIn('Archive: /', (archive / 'HANDOVER.md').read_text())

    def test_journal_is_relative_and_the_archive_can_be_moved_as_a_whole(self):
        retirement = self.run_step()
        self.db.execute('COMMIT')
        archive = Path(retirement.archive)
        plans = retire._journal(archive / 'moves.jsonl')[0]
        self.assertEqual(len(plans), 2)
        for plan in plans:
            self.assertFalse(Path(plan['source']).is_absolute())
            self.assertEqual(self.paths.instance_root / plan['source'], self.paths.agent_workspace(plan['agent_id']))
            self.assertEqual(plan['dest'], 'folders/' + Path(plan['source']).name)
        self.assertNotIn(str(archive), (archive / 'HANDOVER.md').read_text())
        retire._perform(archive, self.paths.instance_root, {OLD})              # half done
        moved = Path(self.folder.name) / 'elsewhere' / 'kept-archive'
        moved.parent.mkdir()
        archive.rename(moved)
        self.assertEqual(retire._perform(moved, self.paths.instance_root), [])
        self.assertFalse(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual((moved / 'folders' / WORKER / 'files' / 'note.txt').read_text(), WORKER)
        self.assertEqual((moved / 'folders' / OLD / 'files' / 'note.txt').read_text(), OLD)
        self.assertEqual(retire._perform(moved, self.paths.instance_root), [])  # idempotent

    def test_an_older_journal_with_absolute_paths_still_finishes(self):
        retirement = self.run_step()
        self.db.execute('COMMIT')
        archive = Path(retirement.archive)
        old = [{'op': 'plan', 'agent_id': p['agent_id'], 'source': str(self.paths.instance_root / p['source']),
                'dest': str(archive / p['dest'])} for p in retire._journal(archive / 'moves.jsonl')[0]]
        (archive / 'moves.jsonl').write_text(''.join(json.dumps(p) + '\n' for p in old))
        self.assertEqual(retire.finish_moves(self.db, self.paths), [])
        self.assertFalse(self.paths.agent_workspace(WORKER).exists())
        self.assertTrue((archive / 'folders' / WORKER / 'files' / 'note.txt').exists())

    def test_interrupted_moves_finish_at_the_next_upgrade_only_for_retired_agents(self):
        retirement = self.run_step()
        self.db.execute('COMMIT')
        retire._perform(retirement.archive, self.paths.instance_root, {OLD})                              # the process died after one move
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual(retire.finish_moves(self.db, self.paths), [])
        self.assertFalse(self.paths.agent_workspace(WORKER).exists())
        self.assertTrue(self.paths.agent_workspace(MANAGER).exists())
        # A journal of an upgrade that never committed moves nothing.
        self.db.execute("UPDATE agent_profiles SET status='active' WHERE agent_id=?", (WORKER,))
        later = Path(retirement.archive).parent / 'permanent-workers-20261221'
        later.mkdir()
        (self.paths.agent_workspace(WORKER)).mkdir(parents=True)
        (later / 'moves.jsonl').write_text(json.dumps({'op': 'plan', 'agent_id': WORKER, 'source': str(self.paths.agent_workspace(WORKER)),
                                                       'dest': str(later / 'folders' / 'x')}) + '\n')
        self.assertEqual(retire.finish_moves(self.db, self.paths), [])
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())

    def test_ended_recurring_message_is_kept_in_handover_event_and_dry_run(self):
        text = retire.render(retire.plan(self.db, self.paths))
        self.assertIn('Becomes a session schedule (Ordubashy recreates it) (1)', text)
        self.assertIn('cron 0 9 * * 1, timezone Europe/Oslo', text)
        self.assertNotIn('ended b-end', text)
        self.assertIn('b-trim', text)                                           # trimmed ones stay in their own list
        retirement = self.run_step()
        self.db.execute('COMMIT')
        handover = (Path(retirement.archive) / 'HANDOVER.md').read_text()
        self.assertIn('## Recurring messages to recreate as session schedules (1)', handover)
        self.assertIn('Recreate it as a session schedule (sessions_start with a schedule / schedules_session_set) if it is still wanted.', handover)
        for wanted in ('id b-end', '- cron: 0 9 * * 1', '- timezone: Europe/Oslo', 'x' * 700, 'former sender: atlas'):
            self.assertIn(wanted, handover)
        report, archive = self.notices[0]
        copy = Path(report['handover_path'])
        self.assertEqual(copy.parent, self.paths.agent_workspace(MANAGER) / 'work')
        self.assertEqual(copy.read_text(), handover.rstrip('\n') + f'\n\nArchive: {Path(archive).absolute()}\n')
        self.assertIn('x' * 700, copy.read_text())
        head = retire._notice_items(report, 300)
        self.assertIn('b-end', head)
        self.assertIn('0 9 * * 1 Europe/Oslo', head)
        self.assertIn('…', head)                                                # the long text is visibly cut
        self.assertLessEqual(len(head), 300)

    def test_notice_names_every_ended_recurring_message_even_with_long_texts(self):
        cron = json.dumps({'kind': 'cron', 'schedule': '15 7 * * *', 'timezone': 'America/Manaus'})
        once = json.dumps({'at': '2026-11-09T20:15:00Z', 'kind': 'once', 'next': '2026-11-09T20:15:00Z'})
        rows = [{'id': '1a2b3c4d-0000-4000-8000-000000000001', 'message': 'Daily field service report is due ' + 'a' * 600,
                 'outcome': 'ended', 'status': 'active', 'name': 'n', 'timing_json': cron},
                {'id': '5e6f7a8b-0000-4000-8000-000000000002', 'message': 'Owner stop ' + 'b' * 600,
                 'outcome': 'ended', 'status': 'paused', 'name': 'n', 'timing_json': once},
                {'id': '9c0d1e2f-0000-4000-8000-000000000003', 'message': 'Daily fire door test',
                 'outcome': 'ended', 'status': 'active', 'name': 'n', 'timing_json': cron}]
        report = {'broadcasts': rows}
        for room in (500 - 235, 200, 120):
            text = retire._notice_items(report, room)
            self.assertLessEqual(len(text), room)
            for row in rows:
                self.assertIn(row['id'][:8], text)
            self.assertNotIn('+', text.replace('15 7 * * *', ''))                 # nothing is collapsed into "+N more"
        full = retire._notice_items(report, 500 - 235)
        for wanted in ('15 7 * * * America/Manaus', 'once 2026-11-09T20:15:00Z', '[not active]'):
            self.assertIn(wanted, full)
        self.assertNotIn('b' * 20, full)                                         # the paused one carries no text
        self.assertEqual(full.index('1a2b3c4d') < full.index('5e6f7a8b'), True)  # to-recreate items come first

    def test_only_active_recurring_messages_are_listed_for_recreation(self):
        self.db.execute("INSERT INTO broadcasts(id,project_id,sender_id,name,created_by,delivery,message,recipients_json,timing_json,status,"
                        "created_at,updated_at) VALUES('b-once',NULL,?,'stop',?,'inbox','Owner stop',?,?,'paused','now','now')",
                        (WORKER, WORKER, json.dumps([{'agent_id': WORKER, 'project_id': None}]),
                         json.dumps({'kind': 'once', 'at': '2026-11-09T20:15:00Z'})))
        text = retire.render(retire.plan(self.db, self.paths))
        self.assertIn('Becomes a session schedule (Ordubashy recreates it) (1)', text)
        self.assertIn('not recreated: paused or one-off (text in HANDOVER.md) (1)', text)
        retirement = self.run_step()
        self.db.execute('COMMIT')
        handover = (Path(retirement.archive) / 'HANDOVER.md').read_text()
        self.assertIn('## Recurring messages to recreate as session schedules (1)', handover)
        self.assertIn('## Recurring messages ended, not to recreate (paused or one-off) (1)', handover)
        recreate = handover.split('## Recurring messages to recreate')[1].split('## Recurring messages ended, not')[0]
        self.assertIn('id b-end', recreate)
        self.assertNotIn('b-once', recreate)
        self.assertIn('id b-once', handover.split('not to recreate')[1])

    def test_agent_current_work_is_exported_listed_and_dropped(self):
        self.db.execute("CREATE TABLE IF NOT EXISTS agent_current_work(agent_id TEXT PRIMARY KEY,item_json TEXT,work_updated_at TEXT NOT NULL,"
                        "work_reviewed_at TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1)")
        self.db.execute("INSERT INTO agent_current_work VALUES(?, '{\"x\":1}', 'a', 'b', 1)", (MANAGER,))
        text = retire.render(retire.plan(self.db, self.paths))
        self.assertIn('- current-work/agent_current_work: 1 rows', text)
        self.assertIn('- agent_current_work', text.split('Tables dropped')[1])
        retirement = self.run_step()
        self.db.execute('COMMIT')
        exported = json.loads((Path(retirement.archive) / 'current-work' / 'agent_current_work.json').read_text())
        self.assertEqual([row['agent_id'] for row in exported], [MANAGER])

    def test_a_store_with_only_current_work_is_archived_before_its_table_is_dropped(self):
        # A former worker that was given another role keeps its row and is not retired.
        self.db.execute('DELETE FROM agent_profiles WHERE agent_id=?', (OLD,))
        self.db.execute('UPDATE agent_profiles SET profile_json=? WHERE agent_id=?', (profile('learning-applier'), WORKER))
        self.db.execute("INSERT INTO agent_current_work(agent_id,item_json,work_updated_at,work_reviewed_at) VALUES(?,'{\"x\":1}','a','b')", (WORKER,))
        result = upgrade.apply(self.db, paths=self.paths)
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='agent_current_work'").fetchone())
        self.assertTrue(result['retired']['archived'])
        exported = json.loads((Path(result['retired']['archive']) / 'current-work' / 'agent_current_work.json').read_text())
        self.assertEqual([(row['agent_id'], row['item_json']) for row in exported], [(WORKER, '{"x":1}')])
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())

    @unittest.skipIf(os.name == 'nt', 'needs links, pipes and names that Windows does not have')
    def test_the_checksums_hold_for_the_moved_folders(self):
        files = self.paths.agent_workspace(WORKER) / 'files'
        for name in ('two\nlines', 'back\\slash', 'SHA256SUMS', 'moves.jsonl'):
            (files / name).write_text(name)
        (files / 'link').symlink_to('note.txt')
        os.mkfifo(files / 'pipe')
        (files / 'closed').write_text('No right to read this')
        (files / 'closed').chmod(0)
        archive = Path(upgrade.apply(self.db, paths=self.paths)['retired']['archive'])
        below = f'folders/{WORKER}/files'
        self.assertEqual((archive / below / 'note.txt').read_text(), WORKER)
        without = {'SHA256SUMS', 'moves.jsonl', *([f'{below}/closed'] if os.geteuid() else [])}   # root may read everything
        self.assertEqual(checked_files(archive), {path.relative_to(archive).as_posix() for path in archive.rglob('*')
                                                  if path.is_file() and not path.is_symlink()} - without)
        self.assertEqual(f'- "{below}/closed"' in (archive / 'README.md').read_text(), bool(os.geteuid()))

    def test_finish_moves_at_start_is_idempotent_and_silent_without_a_journal(self):
        from contextlib import contextmanager

        class Uow:
            connection = self.db

        class Database:
            reads = 0
            @contextmanager
            def read(inner):
                inner.reads += 1
                yield Uow()
        database = Database()
        self.assertEqual(retire.finish_moves_at_start(database, self.paths), [])
        self.assertEqual(database.reads, 0)                                     # no journal: the database is not even read
        self.assertEqual(retire.finish_moves_at_start(database, None), [])
        retirement = self.run_step()
        self.db.execute('COMMIT')
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual(retire.finish_moves_at_start(database, self.paths), [])
        self.assertFalse(self.paths.agent_workspace(WORKER).exists())
        self.assertTrue(self.paths.agent_workspace(MANAGER).exists())
        self.assertEqual(retire.finish_moves_at_start(database, self.paths), [])  # a complete journal: nothing, no error
        self.assertEqual(retirement.finish(), [])

    def test_dry_run_lists_everything_and_writes_nothing(self):
        before = self.db.execute('PRAGMA data_version').fetchone()
        text = retire.render(retire.plan(self.db, self.paths))
        for wanted in ('atlas', 'ordubashy-old', 'Open task', 'Call back', 'Owner said yes', 'b-end', 'b-trim', 'permanent-workers-'):
            self.assertIn(wanted, text)
        self.assertFalse((self.paths.instance_root / 'archive').exists())
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'active')
        self.assertEqual(before, self.db.execute('PRAGMA data_version').fetchone())

    def test_upgrade_apply_runs_the_step_between_session_schedules_and_the_delegation_transforms(self):
        result = upgrade.apply(self.db, paths=self.paths)
        later = list(upgrade.STATES[upgrade.STATES.index('worker_current_work_removal') + 1:])   # the transforms after it
        self.assertEqual(result['added'], ['delegation_columns', 'delegation_tables', 'viewbox_tables',
                                          'terminal_control_removal', 'worker_current_work_removal', *later])
        self.assertTrue(result['retired']['archived'])
        self.assertEqual(result['folder_problems'], [])
        self.assertFalse(self.paths.agent_workspace(WORKER).exists())
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'retired')
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='agent_viewbox_items'").fetchone())
        # A second run changes nothing and archives nothing.
        again = upgrade.apply(self.db, paths=self.paths)
        self.assertEqual((again['added'], again['retired']), ([], None))

    def test_upgrade_exports_terminal_control_and_unpins_before_dropping_tables(self):
        grants = [{'id': 'agent-terminal-control'}, {'id': 'keep-this-plugin'}]
        self.db.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.plugins',json(?)) WHERE agent_id=?",
                        (json.dumps(grants), KEEPER))
        self.db.execute("INSERT INTO terminal_commands(id,issuer_id,targets_json,action,expires_at,created_at,updated_at) "
                        "VALUES('command',?,?,'start','later','now','now')", (MANAGER, json.dumps([WORKER])))
        self.db.execute("INSERT INTO terminal_actions(id,batch_id,proposer_id,target_id,action,binding_json,state,created_at,updated_at) "
                        "VALUES('action','batch',?,?,'start','{}','completed','now','now')", (MANAGER, WORKER))
        result = upgrade.apply(self.db, paths=self.paths)
        terminal = Path(result['retired']['archive']) / 'terminal-control'
        self.assertEqual(json.loads((terminal / 'terminal_commands.json').read_text())[0]['id'], 'command')
        self.assertEqual(json.loads((terminal / 'terminal_actions.json').read_text())[0]['id'], 'action')
        self.assertIn('agent-terminal-control', (terminal / 'profiles.json').read_text())
        profile = json.loads(self.db.execute('SELECT profile_json FROM agent_profiles WHERE agent_id=?', (KEEPER,)).fetchone()[0])
        self.assertEqual(profile['plugins'], [{'id': 'keep-this-plugin'}])
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='terminal_commands'").fetchone())

    def test_upgrade_dry_run_rolls_back_and_apply_without_paths_refuses(self):
        result = upgrade.apply(self.db, paths=self.paths, dry_run=True)
        self.assertIn('atlas', result['report'])
        self.assertEqual(upgrade.inspect(self.db)['store'], 'session_schedules')
        self.assertTrue(self.paths.agent_workspace(WORKER).exists())
        with self.assertRaisesRegex(DomainError, 'Run the offline upgrade command'):
            upgrade.apply(self.db)
        self.assertEqual(upgrade.inspect(self.db)['store'], 'session_schedules')
        self.assertEqual(self.db.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (WORKER,)).fetchone()[0], 'active')


class NoticeTests(unittest.TestCase):
    def test_notice_goes_to_the_coordinator_as_workers_retired_with_the_handover_path(self):
        db = sqlite3.connect(':memory:')
        db.executescript('''CREATE TABLE installation(id TEXT PRIMARY KEY,management_coordinator_id TEXT);
            INSERT INTO installation VALUES('service','manager');
            CREATE TABLE inbox_events(id INTEGER PRIMARY KEY AUTOINCREMENT,project_id TEXT,source_type TEXT,source_id TEXT,source_revision INTEGER,
              actor_id TEXT,event_type TEXT,summary TEXT,visibility_json TEXT,created_at TEXT);
            CREATE TABLE inbox_deliveries(agent_id TEXT,event_id INTEGER,required INTEGER,acknowledged_at TEXT,outcome TEXT);''')
        report = {'profiles': [{'agent_id': 'w'}], 'tasks': [{}], 'reminders': [], 'owner_answers': [], 'broadcasts': []}
        with mock.patch('qorqut.management.identity.ordubashy_profile', lambda uow, identity: True), \
                mock.patch('qorqut_operations.discussion.events.eligible_agents', lambda uow, project, agents: set(agents)):
            retire._notice(db, report, '/x/archive/permanent-workers-20261220')
        row = db.execute('SELECT event_type,source_type,summary,actor_id FROM inbox_events').fetchone()
        self.assertEqual(row[0], 'workers_retired')
        self.assertIn('/x/archive/permanent-workers-20261220/HANDOVER.md', row[2])
        self.assertIsNone(row[3])
        self.assertEqual(db.execute('SELECT agent_id,required FROM inbox_deliveries').fetchone(), ('manager', 1))

    def test_notice_carries_ended_recurring_messages_within_the_inbox_limit(self):
        db = sqlite3.connect(':memory:')
        db.executescript('''CREATE TABLE installation(id TEXT PRIMARY KEY,management_coordinator_id TEXT);
            INSERT INTO installation VALUES('service','manager');
            CREATE TABLE inbox_events(id INTEGER PRIMARY KEY AUTOINCREMENT,project_id TEXT,source_type TEXT,source_id TEXT,source_revision INTEGER,
              actor_id TEXT,event_type TEXT,summary TEXT,visibility_json TEXT,created_at TEXT);
            CREATE TABLE inbox_deliveries(agent_id TEXT,event_id INTEGER,required INTEGER,acknowledged_at TEXT,outcome TEXT);''')
        rows = [{'id': f'bcast-{i}', 'message': f'Campaign report {i} ' + 'y' * 700, 'outcome': 'ended', 'status': 'active', 'name': 'n',
                 'timing_json': json.dumps({'kind': 'cron', 'schedule': '0 9 * * 1', 'timezone': 'Europe/Oslo'})} for i in range(2)]
        pointer = '/instance/operations/agents/manager/work/permanent-workers-HANDOVER.md'
        report = {'profiles': [{'agent_id': 'w'}], 'tasks': [], 'reminders': [], 'owner_answers': [], 'broadcasts': rows,
                  'handover_path': pointer}
        with mock.patch('qorqut.management.identity.ordubashy_profile', lambda uow, identity: True), \
                mock.patch('qorqut_operations.discussion.events.eligible_agents', lambda uow, project, agents: set(agents)):
            retire._notice(db, report, '/x/archive/permanent-workers-20261220')
        summary = db.execute('SELECT summary FROM inbox_events').fetchone()[0]
        self.assertLessEqual(len(summary), 500)
        for wanted in ('HANDOVER.md', 'Recreate it as a session schedule', 'bcast-0', 'bcast-1', '0 9 * * 1 Europe/Oslo', '…'):
            self.assertIn(wanted, summary)
        self.assertLess(summary.index(pointer), summary.index('Recreate it as a session schedule'))
        self.assertLess(summary.index('Recreate it as a session schedule'), summary.index('bcast-0'))
        self.assertIn('bcast-0 0 9 * * 1 Europe/Oslo "Campaign report 0', summary)


if __name__ == '__main__':
    unittest.main()

"""``instruction_at``: what an agent's instructions said at a past time, read from the layer's Git history and the change ledger.

Every test builds a temporary Git repository with dated commits and a ledger with the agentic module's own schema; the texts are
synthetic."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from qorqut_agentic.store import DB_NAME, DDL
from qorqut_operations.contracts import DomainError

from qorqut.trace import instructions as trace
from qorqut.trace.instructions import Git, Ledger, Lookup, Refusal, Sources

import test_experience

GIT = shutil.which('git')
UTC = timezone.utc
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC).timestamp()
WORKER_YAML = ('schema_version: 1\nid: worker\nversion: 1.0.0\nscope_brief: ecosystem-agent\n'
               'brief: roles/imported/native/roles/worker/BRIEF.md\nskills:\n  - id: s1\n'
               '    path: operations/imported-role-skills/native/skills/s1/SKILL.md\n')


def at(day, hour=10, minute=0, month=11):
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def stamp(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%S.000000Z')


class Layer:
    """A layer repository with a ledger beside it, written the way the agentic module writes them."""

    def __init__(self, directory: Path):
        self.root, self.state = directory / 'agentic', directory / 'state'
        self.root.mkdir()
        self.state.mkdir()
        self.run('init', '-q', '-b', 'agentic')
        self.db = sqlite3.connect(self.state / DB_NAME)
        self.db.executescript(DDL)
        self.sequence = 0

    def run(self, *args, when=None):
        environment = {'PATH': os.environ['PATH'], 'HOME': str(self.state), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
        if when:
            environment.update(GIT_AUTHOR_DATE=when.isoformat(), GIT_COMMITTER_DATE=when.isoformat())
        done = subprocess.run([GIT, '-C', str(self.root), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-c', 'commit.gpgsign=false', *args], capture_output=True, env=environment, check=True)
        return done.stdout.decode().strip()

    def commit(self, when, subject='Agentic managed update', write=None, delete=(), move=()):
        for old, new in move:
            (self.root / new).parent.mkdir(parents=True, exist_ok=True)
            (self.root / old).rename(self.root / new)
        for name in delete:
            (self.root / name).unlink()
        for name, text in (write or {}).items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        self.run('add', '-A')
        self.run('commit', '-q', '-m', subject, when=when)
        return (self.root / '.git' / 'refs' / 'heads' / 'agentic').read_text().strip()

    def change(self, when, files, reason='Owner-approved deployment of dev-abcdef1: update the installed instructions',
               kind='external_scan', trust='host_installer'):
        """``files``: ``(path, action, before_text, after_text, commit)``; the hashes are of those texts."""
        self.sequence += 1
        self.db.execute('INSERT INTO changes(change_id, created_at, kind, actor_id, actor_kind, reason, source_refs, trust, package_ids,'
                        'entry_refs, details) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (f'c{self.sequence}', stamp(when), kind, 'host', 'host', reason, '[]', trust, '[]', '[]', '{}'))
        for number, (path, action, before, after, commit) in enumerate(files):
            self.db.execute('INSERT INTO change_files VALUES (?,?,?,?,?,?,?)',
                            (f'c{self.sequence}', number, path, action, digest(before), digest(after), commit))
        self.db.commit()

    def sources(self, **more):
        return Sources(git=Git(GIT, self.root), ledger=Ledger(self.state / DB_NAME), **more)


def digest(text):
    return None if text is None else sha256(text.encode()).hexdigest()


def lookup(layer, **more):
    return Lookup(layer.sources(**more), zone=UTC, now=NOW)


def when(moment):
    return moment.timestamp()


def build_history(layer, into):
    """BRIEF changed twice (v1 on the 1st, v2 on the 5th, v3 on the 10th); a note renamed on the 12th; a skill deleted on the 14th.
    The ledger notes each change a minute or two before its commit. Sets ``v`` and ``c1``..``c5`` on ``into``."""
    brief = 'roles/r/BRIEF.md'
    into.v = {n: f'brief version {n}\n' for n in (1, 2, 3)}
    into.c1 = layer.commit(at(1), write={brief: into.v[1], 'roles/r/notes.md': 'notes\n' * 20, 'skills/s2/SKILL.md': 'skill two\n'})
    layer.change(at(1, 9, 59), [(brief, 'create', None, into.v[1], into.c1),
                                ('roles/r/notes.md', 'create', None, 'notes\n' * 20, into.c1),
                                ('skills/s2/SKILL.md', 'create', None, 'skill two\n', into.c1)])
    into.c2 = layer.commit(at(5), write={brief: into.v[2]})
    layer.change(at(5, 9, 58), [(brief, 'edit', into.v[1], into.v[2], into.c2)])
    into.c3 = layer.commit(at(10), write={brief: into.v[3]})
    layer.change(at(10, 9, 57), [(brief, 'edit', into.v[2], into.v[3], into.c3)])
    into.c4 = layer.commit(at(12), move=[('roles/r/notes.md', 'roles/r/notes-renamed.md')])
    layer.change(at(12, 9, 56), [('roles/r/notes.md', 'delete', 'notes\n' * 20, None, into.c4),
                                 ('roles/r/notes-renamed.md', 'create', None, 'notes\n' * 20, into.c4)])
    into.c5 = layer.commit(at(14), delete=['skills/s2/SKILL.md'])
    layer.change(at(14, 9, 55), [('skills/s2/SKILL.md', 'delete', 'skill two\n', None, into.c5)])


class Reading:
    def text(self, path, moment, **more):
        return lookup(self.layer, **more).at(when(moment), None, path, 0)


@unittest.skipUnless(GIT, 'Git is needed')
class Case(Reading, unittest.TestCase):
    """A fresh empty layer for each test."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layer = Layer(Path(directory.name))
        self.directory = Path(directory.name)

    def build(self):
        build_history(self.layer, self)
        return self.layer


@unittest.skipUnless(GIT, 'Git is needed')
class BuiltHistory(Reading, unittest.TestCase):
    """One layer with a built history for all the tests of a class, which only read it."""

    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.layer = Layer(Path(directory.name))
        build_history(cls.layer, cls)


class VersionByTimeTests(BuiltHistory):
    def test_a_file_changed_twice_gives_the_version_in_force_at_each_time(self):
        for moment, number, commit in ((at(2), 1, self.c1), (at(5, 9, 57), 1, self.c1), (at(6), 2, self.c2), (at(10, 10, 0), 3, self.c3),
                                       (at(13), 3, self.c3)):
            found = self.text('roles/r/BRIEF.md', moment)
            self.assertEqual((found['status'], found['text'], found['commit']), ('found', self.v[number], commit), moment)
            self.assertTrue(found['matches_ledger'])
            self.assertEqual(found['sha256'], digest(self.v[number]))

    def test_the_ledgers_time_decides_when_a_change_took_effect_even_before_its_commit(self):
        found = self.text('roles/r/BRIEF.md', at(5, 9, 59))              # edited 09:58 (ledger), committed 10:00
        self.assertEqual((found['text'], found['commit']), (self.v[2], self.c2))
        self.assertTrue(any('committed it only at' in note for note in found['notes']))

    def test_the_effective_time_is_the_ledgers_change_time_and_the_commit_time_is_given_too(self):
        found = self.text('roles/r/BRIEF.md', at(6))
        self.assertEqual(found['in_force_since'], '2026-11-05T09:58:00+00:00')
        self.assertEqual(found['committed_at'], '2026-11-05T10:00:00+00:00')
        self.assertEqual((found['change']['sequence'], found['change']['action']), (2, 'edit'))

    def test_a_time_before_the_first_commit_says_the_file_did_not_exist_yet(self):
        found = self.text('roles/r/BRIEF.md', datetime(2026, 10, 1, tzinfo=UTC))
        self.assertEqual(found['status'], 'absent')
        self.assertIn('did not exist yet', found['why'])
        self.assertNotIn('text', found)

    def test_a_time_in_the_future_is_refused(self):
        with self.assertRaises(Refusal):
            lookup(self.layer).at(NOW + 3600, None, 'roles/r/BRIEF.md', 0)

class VersionFromOwnHistoryTests(Case):
    def test_a_change_the_ledger_saw_but_git_committed_later_is_found_by_its_hash(self):
        brief = 'roles/r/BRIEF.md'
        c1 = self.layer.commit(at(1), write={brief: 'one\n'})
        self.layer.change(at(1, 9, 59), [(brief, 'create', None, 'one\n', c1)])
        # An edit made on the 3rd and scanned then, but committed only on the 8th.
        c2 = self.layer.commit(at(8), write={brief: 'two\n'}, subject='Preserve owner instruction edits')
        self.layer.change(at(3, 8), [(brief, 'edit', 'one\n', 'two\n', c2)], kind='external_scan', trust='external_unknown',
                          reason='Observed by an explicit scan')
        found = self.text(brief, at(5))
        self.assertEqual((found['status'], found['text'], found['commit']), ('found', 'two\n', c2))
        self.assertEqual(found['in_force_since'], '2026-11-03T08:00:00+00:00')
        self.assertTrue(any('committed it only at' in note for note in found['notes']))
        self.assertEqual(self.text(brief, at(2))['text'], 'one\n')

    def test_a_text_the_layer_never_committed_says_why_and_offers_the_nearest_commits(self):
        brief = 'roles/r/BRIEF.md'
        c1 = self.layer.commit(at(1), write={brief: 'one\n'})
        self.layer.change(at(1, 9, 59), [(brief, 'create', None, 'one\n', c1)])
        self.layer.change(at(3, 8), [(brief, 'edit', 'one\n', 'edited and never committed\n', None)], kind='apply',
                          reason='Owner-authorized repair')
        c2 = self.layer.commit(at(8), write={brief: 'three\n'})
        self.layer.change(at(8, 9, 59), [(brief, 'edit', 'edited and never committed\n', 'three\n', c2)])
        found = self.text(brief, at(5))
        self.assertEqual(found['status'], 'unrecoverable')
        self.assertIn('No commit of the layer holds a text with that hash', found['why'])
        self.assertIn(c1[:8], found['why'])
        self.assertIn(c2[:8], found['why'])
        self.assertNotIn('text', found)
        self.assertEqual(self.text(brief, at(9))['text'], 'three\n')

    def test_a_path_the_ledger_does_not_know_is_read_from_the_last_commit_and_says_it_was_not_checked(self):
        c1 = self.layer.commit(at(1), write={'plain.md': 'plain\n'})
        found = self.text('plain.md', at(2))
        self.assertEqual((found['status'], found['text'], found['commit']), ('found', 'plain\n', c1))
        self.assertIsNone(found['matches_ledger'])
        self.assertTrue(any('not checked' in note for note in found['notes']))

    def test_the_first_half_of_a_managed_update_is_flagged(self):
        brief = 'roles/r/BRIEF.md'
        c1 = self.layer.commit(at(1), write={brief: 'owner lines\n'})
        self.layer.change(at(1, 9, 59), [(brief, 'create', None, 'owner lines\n', c1)])
        c2 = self.layer.commit(at(5), write={brief: 'release text\n'}, subject='Resolve approved instruction update: stage')
        self.layer.change(at(5, 9, 59), [(brief, 'edit', 'owner lines\n', 'release text\n', c2)])
        found = self.text(brief, at(5, 10, 1))
        self.assertEqual(found['text'], 'release text\n')
        self.assertTrue(any('first half of a managed update' in note for note in found['notes']))


class RenameAndDeleteTests(BuiltHistory):
    def test_a_renamed_path_asked_before_the_rename_is_followed_to_its_old_name(self):
        found = self.text('roles/r/notes-renamed.md', at(8))
        self.assertEqual((found['status'], found['file'], found['text']), ('found', 'roles/r/notes.md', 'notes\n' * 20))
        self.assertTrue(any('another name' in note for note in found['notes']))

    def test_the_old_name_after_the_rename_says_where_the_file_went(self):
        found = self.text('roles/r/notes.md', at(13))
        self.assertEqual(found['status'], 'absent')
        self.assertIn('renamed', found['why'])
        self.assertIn('roles/r/notes-renamed.md', found['why'])

    def test_both_names_give_the_text_on_the_side_of_the_rename_where_they_existed(self):
        self.assertEqual(self.text('roles/r/notes.md', at(8))['text'], 'notes\n' * 20)
        self.assertEqual(self.text('roles/r/notes-renamed.md', at(13))['text'], 'notes\n' * 20)

    def test_a_deleted_path_says_when_and_by_which_change(self):
        found = self.text('skills/s2/SKILL.md', at(15))
        self.assertEqual(found['status'], 'absent')
        self.assertIn('deleted', found['why'])
        self.assertEqual(found['change']['sequence'], 5)
        self.assertEqual(self.text('skills/s2/SKILL.md', at(13))['text'], 'skill two\n')

    def test_a_path_that_never_existed_offers_paths_with_the_same_ending(self):
        found = self.text('elsewhere/r/BRIEF.md', at(8))
        self.assertEqual(found['status'], 'absent')
        self.assertIn('No file with this path', found['why'])
        self.assertEqual(found['similar_paths'], ['roles/r/BRIEF.md'])

    def test_a_path_outside_the_layer_is_refused(self):
        for path in ('../secret', 'a/../b', '/', ' ', 'a\nb', 'a\x00b'):
            with self.assertRaises(Refusal):
                trace.InstructionAt.clean(path)
        self.assertEqual(trace.InstructionAt.clean('/roles\\r/BRIEF.md'), 'roles/r/BRIEF.md')


class PagingTests(Case):
    def test_a_long_text_pages_without_loss_and_every_page_fits_the_limit(self):
        long = ''.join(f'line {n}: "quoted" text with escapes\n' for n in range(2500))
        c1 = self.layer.commit(at(1), write={'big.md': long})
        self.layer.change(at(1, 9, 59), [('big.md', 'create', None, long, c1)])
        pieces, cursor = [], 0
        while True:
            page = lookup(self.layer).at(when(at(2)), None, 'big.md', cursor)
            self.assertLess(len(json.dumps(page, ensure_ascii=False)), trace.RESULT_LIMIT)
            self.assertEqual((page['from_character'], page['characters']), (cursor, len(long)))
            pieces.append(page['text'])
            if 'next_cursor' not in page:
                break
            cursor = int(page['next_cursor'])
            self.assertEqual(cursor, page['to_character'])
        self.assertGreater(len(pieces), 2)
        self.assertEqual(''.join(pieces), long)

    def test_a_cursor_beyond_the_end_is_refused(self):
        c1 = self.layer.commit(at(1), write={'small.md': 'small\n'})
        self.layer.change(at(1, 9, 59), [('small.md', 'create', None, 'small\n', c1)])
        with self.assertRaises(Refusal):
            lookup(self.layer).at(when(at(2)), None, 'small.md', 99)

    def test_the_list_of_pieces_pages_too(self):
        self.build()
        names = {f'operations/runtime-instructions/messages/{"n" * 60}-{n:03d}.md': 'text\n' for n in range(400)}
        c = self.layer.commit(at(15), write=names)
        self.layer.change(at(15, 9, 59), [(p, 'create', None, t, c) for p, t in names.items()])
        seen, cursor = [], 0
        while True:
            page = lookup(self.layer).at(when(at(16)), None, None, cursor)
            self.assertLess(len(json.dumps(page, ensure_ascii=False)), trace.RESULT_LIMIT)
            seen += [line.split('   ')[0] for line in page['pieces'].splitlines() if line.startswith('nnnn')]
            if 'next_cursor' not in page:
                break
            self.assertEqual(int(page['next_cursor']), page['to_piece'])
            cursor = int(page['next_cursor'])
        self.assertEqual(len(set(seen)), 400)


    def test_many_unrecoverable_pieces_are_capped_and_the_result_still_fits_the_limit(self):
        names = [f'operations/runtime-instructions/messages/u{n:03d}.md' for n in range(80)]
        commit = self.layer.commit(at(1), write={name: 'old\n' for name in names})
        self.layer.change(at(1, 9, 59), [(name, 'create', None, 'old\n', commit) for name in names])
        self.layer.change(at(2), [(name, 'edit', 'old\n', 'never committed\n', None) for name in names], kind='apply',
                          reason='Owner-authorized repair ' + 'with a long reason ' * 30)
        page = lookup(self.layer).at(when(at(3)), None, None, 0)
        self.assertLess(len(json.dumps(page, ensure_ascii=False)), trace.RESULT_LIMIT)
        self.assertEqual(len(page['not_recoverable']), trace.MAX_UNRECOVERABLE + 1)
        self.assertTrue(page['not_recoverable'][-1].startswith('and 70 more'))
        self.assertTrue(all(len(item) <= trace.UNRECOVERABLE_ITEM for item in page['not_recoverable']))


class WithoutGitTests(Case):
    def test_without_git_the_result_says_so_and_still_answers_from_the_other_sources(self):
        self.build()
        documents = [{'path': 'context/agent-foundation.md', 'versions': [
            {'version': 1, 'at': when(at(1)), 'content': 'foundation\n', 'reason': 'History baseline'}]}]
        sources = Sources(git=Git(None, self.layer.root), ledger=Ledger(self.layer.state / DB_NAME), documents=lambda: documents)
        found = Lookup(sources, zone=UTC, now=NOW).at(when(at(8)), None, 'roles/r/BRIEF.md', 0)
        self.assertEqual(found['status'], 'unrecoverable')
        self.assertIn('Git', found['why'])
        self.assertIn('cannot be shown', found['why'])
        listing = Lookup(sources, zone=UTC, now=NOW).at(when(at(8)), None, None, 0)
        self.assertTrue(any('Git is not available' in message for message in listing['could_not_read']))
        self.assertIn('agent-foundation.md', listing['pieces'])

    def test_a_folder_that_is_no_repository_is_a_plain_failure_not_an_error(self):
        empty = self.directory / 'empty'
        empty.mkdir()
        found = Lookup(Sources(git=Git(GIT, empty), ledger=None), zone=UTC, now=NOW).at(when(at(8)), None, 'x.md', 0)
        self.assertEqual(found['status'], 'unrecoverable')
        self.assertTrue(any('no Git repository' in message for message in found['could_not_read']))

    def test_a_missing_ledger_is_said_and_the_text_is_still_read_from_git(self):
        c1 = self.layer.commit(at(1), write={'plain.md': 'plain\n'})
        found = Lookup(Sources(git=Git(GIT, self.layer.root), ledger=None), zone=UTC, now=NOW).at(when(at(2)), None, 'plain.md', 0)
        self.assertEqual((found['status'], found['text'], found['commit']), ('found', 'plain\n', c1))
        self.assertTrue(any('ledger' in message for message in found['could_not_read']))


class PiecesTests(Case):
    FILES = {
        'roles/imported/native/roles/worker/role.yaml': WORKER_YAML,
        'roles/imported/native/roles/worker/BRIEF.md': 'worker brief\n',
        'operations/imported-role-skills/native/skills/s1/SKILL.md': 'skill one\n',
        'operations/imported-role-skills/native/skills/s1/references/more.md': 'more\n',
        'operations/imported-role-skills/native/skills/other/SKILL.md': 'not this role\'s\n',
        'user-preferences/SKILL.md': 'preferences\n',
        'plugins/imported-mail/agentic.yaml': 'native:\n  owner: mail-tool\n',
        'plugins/imported-mail/guidance/SKILL.md': 'mail guidance\n',
        'plugins/imported-mail-templates/guidance/SKILL.md': 'a template nobody reads\n',
        'plugins/imported-other/guidance/SKILL.md': 'other plugin\n',
    }
    AGENT = {'id': 'a1', 'name': 'Worker', 'role': {'id': 'worker', 'version': '1.0.0'}, 'status': 'active', 'plugins': ['mail-tool']}

    def start(self):
        self.runtime_files = {f'operations/runtime-instructions/messages/m{n}.md': f'message {n}\n' for n in range(3)}
        self.tools = {'operations/tool-instructions/messages.json': '{"a": "b"}\n'}
        files = {**self.FILES, **self.runtime_files, **self.tools}
        commit = self.layer.commit(at(8), write=files)
        self.layer.change(at(8, 9, 59), [(p, 'create', None, t, commit) for p, t in files.items()],
                          reason='Owner-approved deployment of dev-1234567: update the installed instructions')
        self.commit = commit

    def listing(self, moment, agent=AGENT, **more):
        return lookup(self.layer, **more).at(when(moment), agent, None, 0)

    def test_the_pieces_in_force_for_an_agent_come_with_commit_time_and_size(self):
        self.start()
        out = self.listing(at(9))
        lines = out['pieces'].splitlines()
        self.assertIn('operations/imported-role-skills/native/skills/s1/', lines)
        self.assertIn(f'SKILL.md   {self.commit[:8]}   2026-11-08T09:59:00+00:00   10', lines)
        self.assertIn('user-preferences/', lines)
        self.assertIn('roles/imported/native/roles/worker/', lines)
        self.assertTrue(any(line.startswith('role.yaml   ') for line in lines))
        self.assertIn('operations/imported-role-skills/native/skills/s1/references/', lines)
        self.assertEqual(out['layer']['commits'], 1)
        self.assertEqual(out['release']['last_recorded']['id'], 'dev-1234567')
        self.assertIsNone(out['release']['next_recorded'])
        self.assertIn('session_start', out['conversation_start'])

    def test_only_this_agents_role_skills_and_plugins_are_listed(self):
        self.start()
        text = self.listing(at(9))['pieces']
        self.assertIn('imported-role-skills/native/skills/s1/', text)
        self.assertIn('more.md', text)
        self.assertNotIn('skills/other/', text)
        self.assertIn('plugins/imported-mail/guidance/', text)
        self.assertNotIn('imported-mail-templates', text)
        self.assertNotIn('imported-other', text)

    def test_without_an_agent_only_the_shared_pieces_are_listed_and_it_says_so(self):
        self.start()
        out = self.listing(at(9), agent=None)
        self.assertIn('user-preferences/', out['pieces'])
        self.assertNotIn('worker', out['pieces'])
        self.assertTrue(any('No agent was named' in note for note in out['notes']))

    def test_pieces_that_lived_only_in_release_code_are_named_with_the_day_the_layer_got_them(self):
        self.start()
        early = self.listing(at(2))
        self.assertEqual(early['pieces_total'], 0)
        self.assertEqual(sorted(entry['piece'][:20] for entry in early['only_in_release_code']),
                         ['Shared instructions:', 'Tool-instruction tex'])
        self.assertTrue(any('begins at' in note for note in early['notes']))
        self.assertTrue(all(entry['first_in_the_layer'] == '2026-11-08T10:00:00Z' for entry in early['only_in_release_code']))
        self.assertTrue(all('release\'s own code' in entry['before_then'] for entry in early['only_in_release_code']))
        late = self.listing(at(9))
        self.assertNotIn('only_in_release_code', late)

    def test_the_host_texts_count_from_the_day_the_host_read_them(self):
        # The folder the layer held before the host read ``app/qorqut/`` is a copy nobody read.
        old = 'operations/imported-host-builtins/native/app/bazarlyk/agentic/assets/identity.md'
        new = 'operations/imported-host-builtins/native/app/qorqut/agentic/assets/identity.md'
        c1 = self.layer.commit(at(1), write={old: 'old identity\n'})
        c2 = self.layer.commit(at(8), write={new: 'new identity\n'})
        self.layer.change(at(1, 9, 59), [(old, 'create', None, 'old identity\n', c1)])
        self.layer.change(at(8, 9, 59), [(new, 'create', None, 'new identity\n', c2)])
        before = self.listing(at(5), agent=None)
        self.assertNotIn('identity.md', before['pieces'])
        self.assertIn('2026-11-08T10:00:00Z', json.dumps(before['only_in_release_code']))
        self.assertIn('identity.md', self.listing(at(9), agent=None)['pieces'])
        copy = self.text(old, at(5))
        self.assertTrue(any('no agent was given' in note for note in copy['notes']))

    def test_a_piece_whose_text_cannot_be_recovered_is_listed_and_named_apart(self):
        self.start()
        path = 'user-preferences/SKILL.md'
        self.layer.change(at(9), [(path, 'edit', 'preferences\n', 'an edit git never held\n', None)], kind='apply')
        out = self.listing(at(10), agent=None)
        self.assertIn('text not recoverable', out['pieces'])
        self.assertTrue(any(item.startswith(path) for item in out['not_recoverable']))
        self.assertEqual(self.text(path, at(8, 12))['text'], 'preferences\n')

    def test_the_ledgers_deletion_removes_a_piece_the_last_commit_still_holds(self):
        self.start()
        self.layer.change(at(9), [('user-preferences/SKILL.md', 'delete', 'preferences\n', None, None)], kind='apply')
        self.assertNotIn('user-preferences/', self.listing(at(10), agent=None)['pieces'])
        self.assertIn('user-preferences/', self.listing(at(8, 12), agent=None)['pieces'])

    def test_the_release_timeline_names_releases_and_the_deployments_that_name_none(self):
        self.layer.change(at(1), [], reason='Approved deployment of public main with the first instructions')
        self.layer.change(at(5), [], reason='Approved deployment of main-1a2b3c4: update the installed instructions')
        self.layer.change(at(6), [], reason='Keep one reminder line in the installed instructions')
        self.layer.change(at(7, 12), [], reason='Approved print controls deployment: show the new controls')
        self.layer.change(at(9), [], reason='Approved deployment of dev-5d6e7f8: update the installed instructions')
        self.layer.commit(at(1), write={'x.md': 'x\n'})
        release = self.listing(at(8), agent=None)['release']
        self.assertEqual((release['last_recorded']['id'], release['next_recorded']['id']), ('main-1a2b3c4', 'dev-5d6e7f8'))
        self.assertEqual([item['reason'][:35] for item in release['deployments_without_a_release_id']],
                         ['Approved print controls deployment:'])
        self.assertIn('changed no instruction', release['note'])
        first = self.listing(at(2), agent=None)['release']
        self.assertIsNone(first['last_recorded'])
        self.assertIn('public main', first['deployments_without_a_release_id'][0]['reason'])
        self.assertIsNone(first['deployments_without_a_release_id'][0]['id'])
        later = self.listing(at(10), agent=None)['release']
        self.assertEqual((later['last_recorded']['id'], later['next_recorded'], later['deployments_without_a_release_id']),
                         ('dev-5d6e7f8', None, []))

    def test_the_documents_a_role_names_are_listed_from_their_baseline_and_earlier_ones_are_said_unrecoverable(self):
        self.start()
        documents = [
            {'path': 'context/agent-foundation.md', 'versions': [{'version': 1, 'at': when(at(5)), 'content': 'foundation\n',
                                                                    'reason': 'History baseline of existing content; earlier edits were not recorded'}]},
            {'path': 'context/operating/ecosystem-agent.md', 'versions': [{'version': 1, 'at': when(at(5)), 'content': 'scope\n', 'reason': None}]},
            {'path': 'context/operating/business-agent.md', 'versions': [{'version': 1, 'at': when(at(5)), 'content': 'business\n', 'reason': None}]}]
        out = self.listing(at(9), documents=lambda: documents)
        self.assertIn('agent-foundation.md   version 1   2026-11-05T10:00:00+00:00   11', out['pieces'])
        self.assertIn('ecosystem-agent.md', out['pieces'])
        self.assertNotIn('business-agent.md', out['pieces'])
        early = self.listing(at(3), documents=lambda: documents)
        self.assertTrue(any('earlier edits were not recorded' in item for item in early['not_recoverable']))
        text = lookup(self.layer, documents=lambda: documents).at(when(at(9)), None, 'context/operating/ecosystem-agent.md', 0)
        self.assertEqual((text['status'], text['text'], text['version']), ('found', 'scope\n', 1))
        gone = lookup(self.layer, documents=lambda: documents).at(when(at(3)), None, 'context/agent-foundation.md', 0)
        self.assertEqual(gone['status'], 'unrecoverable')
        self.assertIn('earlier edits were not recorded', gone['why'])

    def test_before_the_layer_a_role_is_listed_from_its_published_copy(self):
        self.start()
        files = {'1.0.0': {'roles/worker/BRIEF.md': b'old brief\n', 'roles/worker/role.yaml': b'id: worker\n', 'skills/s1/SKILL.md': b's\n',
                           'other.txt': b'x'},
                 '2.0.0': {'roles/worker/BRIEF.md': b'newer brief\n'}}
        versions = [{'id': 'worker', 'version': '1.0.0', 'digest': 'sha256:a', 'at': when(at(1))},
                    {'id': 'worker', 'version': '2.0.0', 'digest': 'sha256:b', 'at': when(at(6))}]
        more = dict(role_versions=lambda role: versions if role == 'worker' else [], role_files=lambda ref: files[ref['version']])
        out = self.listing(at(3), **more)
        self.assertIn('artifact:worker@1.0.0/roles/worker/', out['pieces'])
        self.assertNotIn('other.txt', out['pieces'])
        self.assertIn('published copy 1.0.0', out['pieces'])
        self.assertTrue(any('1.0.0 of worker is the newest published' in note for note in out['notes']))
        text = lookup(self.layer, **more).at(when(at(3)), None, 'artifact:worker@1.0.0/roles/worker/BRIEF.md', 0)
        self.assertEqual((text['status'], text['text']), ('found', 'old brief\n'))
        self.assertEqual(lookup(self.layer, **more).at(when(at(3)), None, 'artifact:worker@9.9.9/x', 0)['status'], 'absent')
        self.assertNotIn('published copy', self.listing(at(9), **more)['pieces'])


class TimeTests(unittest.TestCase):
    def test_times_are_read_in_the_owners_zone_unless_they_carry_an_offset(self):
        zone = ZoneInfo('America/Manaus')                     # UTC-4 all year
        parse = lambda text: trace.parse_time(text, zone, NOW)
        self.assertEqual(parse('2026-12-03T12:00Z'), datetime(2026, 12, 3, 12, tzinfo=UTC).timestamp())
        self.assertEqual(parse('2026-12-03T12:00:00+03:00'), datetime(2026, 12, 3, 9, tzinfo=UTC).timestamp())
        self.assertEqual(parse('2026-12-03T12:00'), datetime(2026, 12, 3, 16, tzinfo=UTC).timestamp())
        self.assertEqual(parse('2026-12-03 12:00'), parse('2026-12-03T12:00'))
        self.assertEqual(parse('2026-12-03'), datetime(2026, 12, 3, 4, tzinfo=UTC).timestamp())
        self.assertEqual(parse('9:30'), datetime(2026, 12, 4, 13, 30, tzinfo=UTC).timestamp())
        for bad in ('yesterday', '2026-13-40', ''):
            with self.assertRaises(Refusal):
                parse(bad)

    def test_a_time_is_shown_in_the_owners_zone_with_the_offset(self):
        self.assertEqual(trace.shown(datetime(2026, 12, 3, 16, tzinfo=UTC).timestamp(), ZoneInfo('America/Manaus')),
                         '2026-12-03T12:00:00-04:00')
        self.assertIsNone(trace.shown(None, UTC))


class GitReadingTests(Case):
    def test_git_runs_read_only_without_locks_and_never_asks_for_status(self):
        self.layer.commit(at(1), write={'a.md': 'a\n'})
        calls, real = [], subprocess.run

        def spy(command, **options):
            calls.append(command)
            return real(command, **options)

        with patch.object(trace.subprocess, 'run', spy):
            lookup(self.layer).at(when(at(2)), None, 'a.md', 0)
            lookup(self.layer).at(when(at(2)), None, None, 0)
        verbs = set()
        for command in calls:
            self.assertIn('--no-optional-locks', command)
            self.assertNotIn('status', command)
            self.assertNotIn('commit', command)
            verbs.add(next(word for word in command if word in ('log', 'cat-file', 'ls-tree')))
        self.assertEqual(verbs, {'log', 'cat-file', 'ls-tree'})

    def test_quoted_paths_are_read_back(self):
        self.assertEqual(trace.unquote('"a\\tb\\"c\\\\d\\303\\251"'), 'a\tb"c\\dé')
        self.assertEqual(trace.unquote('plain/path.md'), 'plain/path.md')

    def test_a_path_with_spaces_is_found(self):
        c1 = self.layer.commit(at(1), write={'dir one/file two.md': 'spaced\n'})
        found = self.text('dir one/file two.md', at(2))
        self.assertEqual((found['status'], found['text'], found['commit']), ('found', 'spaced\n', c1))

    def test_a_binary_file_is_not_shown_as_text(self):
        (self.layer.root / 'blob.bin').write_bytes(b'\0\1\2')
        self.layer.commit(at(1))
        found = self.text('blob.bin', at(2))
        self.assertEqual(found['status'], 'found')
        self.assertIsNone(found['text'])
        self.assertIn('binary', found['why'])


class OperationTests(test_experience.ExperienceCase):
    """The registered operation: who may call it, how it finds the instance's layer and ledger, and how it resolves an agent."""

    def setUp(self):
        super().setUp()
        if not GIT:
            self.skipTest('Git is needed')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.layer = Layer(Path(directory.name))
        c1 = self.layer.commit(at(1), write={
            'roles/imported/native/roles/learning-applier/role.yaml': 'id: learning-applier\nscope_brief: ecosystem-agent\n',
            'roles/imported/native/roles/learning-applier/BRIEF.md': 'applier brief v1\n'})
        self.layer.change(at(1, 9, 59), [('roles/imported/native/roles/learning-applier/BRIEF.md', 'create', None, 'applier brief v1\n', c1)])
        self.runtime.paths = NS(runtime=self.runtime.paths.runtime, agentic_root=self.layer.root, agentic_runtime=self.layer.state)

    def test_the_operation_is_registered_and_belongs_to_the_learning_applier_alone(self):
        self.assertIn('instruction_at', {entry.name for entry in self.runtime.registry.entries()})
        from qorqut.composition.policy import EXPERIENCE_WORK, resolve_operation_policy
        self.assertIn('instruction_at', EXPERIENCE_WORK)
        for role, mode in (('learning-applier', 'allow'), ('ordubashy', 'deny'), ('global-worker', 'deny'), (None, 'deny')):
            self.assertEqual(resolve_operation_policy('instruction_at', {}, {}, self.runtime.registry, role_id=role, scope='global').mode,
                             mode, role)

    def test_it_reads_nothing_and_changes_nothing(self):
        entry = next(entry for entry in self.runtime.registry.entries() if entry.name == 'instruction_at')
        self.assertEqual(entry.effect_kind, 'read')
        self.assertEqual(set(entry.exposure), {'mcp'})

    def test_the_learning_applier_reads_a_text_through_the_operation(self):
        found = self.ok('instruction_at', {'time': '2026-11-02T12:00Z',
                                           'path': 'roles/imported/native/roles/learning-applier/BRIEF.md'})
        self.assertEqual((found['status'], found['text'], found['matches_ledger']), ('found', 'applier brief v1\n', True))
        self.assertEqual(found['time']['utc'], '2026-11-02T12:00:00Z')

    def test_an_agent_is_found_by_name_and_listed_with_its_role_pieces(self):
        out = self.ok('instruction_at', {'time': '2026-11-02T12:00Z', 'agent': 'overseer'})
        self.assertEqual((out['agent']['name'], out['agent']['role']['id']), ('Overseer', 'learning-applier'))
        self.assertIn('BRIEF.md', out['pieces'])
        by_id = self.ok('instruction_at', {'time': '2026-11-02T12:00Z', 'agent': self.applier.principal_id})
        self.assertEqual(by_id['agent']['id'], self.applier.principal_id)

    def test_an_unknown_or_ambiguous_agent_is_refused_in_plain_words(self):
        self.refused('instruction_at', {'time': '2026-11-02T12:00Z', 'agent': 'nobody'}, code='not_found', says='No agent')
        self.agent('twin-a', 'Twin')
        self.agent('twin-b', 'Twin')
        self.refused('instruction_at', {'time': '2026-11-02T12:00Z', 'agent': 'Twin'}, says='Several agents are named')

    def test_the_other_roles_and_the_owner_cannot_call_it(self):
        args = {'time': '2026-11-02T12:00Z', 'path': 'x.md'}
        for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker):
            self.assertEqual(self.call('instruction_at', args, ctx=ctx).status, 'error')

    def test_a_bad_time_or_cursor_or_path_is_refused_by_the_operation(self):
        self.refused('instruction_at', {'time': 'last week'}, says='not an ISO date')
        self.refused('instruction_at', {'time': '2026-11-02', 'path': '../x'}, says='path')
        self.refused('instruction_at', {'time': '2027-01-01'}, says='future')
        result = self.call('instruction_at', {'time': '2026-11-02', 'path': 'x.md', 'cursor': 'abc'})
        self.assertEqual(result.status, 'error')

    def test_an_instance_without_a_layer_gets_a_plain_answer(self):
        self.runtime.paths = NS(runtime=self.runtime.paths.runtime)
        out = self.ok('instruction_at', {'time': '2026-11-02', 'path': 'x.md'})
        self.assertEqual(out['status'], 'unrecoverable')
        self.assertTrue(out['could_not_read'])

    def test_shared_documents_come_from_the_instance_database(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO documents(id, namespace, kind, path, revision, created_at, updated_at, archived) "
                "VALUES ('d1','global','shared_instruction','context/agent-foundation.md',4,'2026-09-17T00:00:00Z','2026-09-17T00:00:00Z',0)")
            uow.connection.execute(
                "INSERT INTO qdv_document_versions(namespace, document_id, version, content, content_sha256, author_id, created_at, reason) "
                "VALUES ('global','d1',1,'the foundation\n','x','system:history-baseline','2026-10-15T00:00:00+00:00','baseline')")
        later = self.ok('instruction_at', {'time': '2026-11-02T12:00Z', 'path': 'context/agent-foundation.md'})
        self.assertEqual((later['status'], later['text']), ('found', 'the foundation\n'))
        earlier = self.ok('instruction_at', {'time': '2026-10-01', 'path': 'context/agent-foundation.md'})
        self.assertEqual(earlier['status'], 'unrecoverable')
        self.assertIn('baseline', earlier['why'])


if __name__ == '__main__':
    unittest.main()

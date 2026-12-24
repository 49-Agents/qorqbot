"""notes_list pages by the note's own date; the briefing's notes section follows the same order before its cap.

A note's recency is its note date (front matter ``date``), not the time it was created, registered or edited: the
backfill registers old notes late, and a late edit of an old note must not displace a note with a newer date of its
own. ``notes_list`` selects its page by that key, and the briefing sorts the page by the same key before it shows the
few newest, so a cap applied earlier cannot hide the December notes the backfill brings in."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
from tempfile import TemporaryDirectory
import unittest

from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed
from qorqut.domains.project_briefing import ProjectBriefing, _Briefing
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, Principal, PolicyDecision, new_id
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import DocumentSources
from qorqut_operations.documents.serialization import document_bytes
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.storage.database import Database

UTC = timezone.utc
STAMP = datetime(2026, 6, 1, tzinfo=UTC)


def stamp(start, minutes):
    return (start + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def day(start, days):
    return (start + timedelta(days=days)).date().isoformat()


class NoteDatesFixture(unittest.TestCase):
    """Two projects of plain project notes: one where date order follows creation order, one where it does not."""

    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.root = Path(cls.temp.name).resolve()
        cls.database = Database(cls.root / 'operations.sqlite', assembly=host_assembly(ChangeFeed()))
        cls.database.initialize_target()
        cls.owner_id = new_id()
        cls.alpha, cls.beta = new_id(), new_id()
        cls.registry = OperationRegistry(())
        cls.app = Application(cls.database, cls.registry, policy=type('Policy', (), {
            'resolve': lambda _, ctx, descriptor, *args, **kwargs: PolicyDecision('allow', 'test')})())
        cls.store = DocumentStore(cls.database, operations_root=cls.root,
            document_root=lambda project, path: cls.root)
        cls.sources = DocumentSources(cls.store, SourceLibrary(cls.store))
        cls.sources.register(cls.registry, cls.app)
        ProjectBriefing(cls.app).register(cls.registry)
        cls.notes = {'alpha': [], 'beta': []}
        with cls.database.transaction() as uow:
            uow.repository('principals').insert({'id': cls.owner_id, 'kind': 'human', 'display_name': 'Owner'})
            uow.repository('installation').insert({'id': 'service', 'installation_id': new_id(),
                                                   'owner_principal_id': cls.owner_id})
            for project_id, slug in ((cls.alpha, 'alpha'), (cls.beta, 'beta')):
                uow.repository('projects').insert({'id': project_id, 'slug': slug, 'name': slug.title(),
                                                   'workspace': str(cls.root / slug)})
            # Alpha: 60 notes whose dates follow their creation order — the newest by date are created last.
            for index in range(1, 61):
                cls.add_note(uow, cls.alpha, f'Alpha {index}', day(datetime(2026, 5, 1, tzinfo=UTC), index),
                             stamp(STAMP, index), stamp(STAMP, index))
            # Beta: the ten December notes are created (and never edited after) first; fifty older-dated notes are
            # created later and edited later still, so every other order signal points away from the note dates.
            for index in range(10):
                cls.add_note(uow, cls.beta, f'December {index + 1}', day(datetime(2026, 12, 1, tzinfo=UTC), index),
                             stamp(datetime(2026, 11, 1, tzinfo=UTC), index), stamp(datetime(2026, 11, 1, tzinfo=UTC), index))
            for index in range(50):
                later = datetime(2026, 11, 2, tzinfo=UTC)
                cls.add_note(uow, cls.beta, f'Old {index + 1}', day(datetime(2026, 1, 1, tzinfo=UTC), index),
                             stamp(later, index), stamp(later, index + 60))

    @classmethod
    def add_note(cls, uow, project_id, title, date, created_at, updated_at):
        identity = new_id()
        data = document_bytes({'title': title, 'date': date, 'author_id': cls.owner_id}, f'# {title}\n\nA body to keep.\n')
        path = f'notes/{identity}.md'
        (cls.root / path).parent.mkdir(parents=True, exist_ok=True)
        (cls.root / path).write_bytes(data)
        uow.connection.execute(
            'INSERT INTO documents(id,project_id,namespace,kind,path,content_hash,metadata_json,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?)',
            (identity, project_id, project_id, 'project_owned_note', path, 'sha256:' + hashlib.sha256(data).hexdigest(),
             json.dumps({'title': title, 'date': date, 'author_id': cls.owner_id}), created_at, updated_at))
        cls.notes['alpha' if project_id == cls.alpha else 'beta'].append(
            {'id': identity, 'title': title, 'date': date})
        return identity

    @classmethod
    def tearDownClass(cls):
        cls.database.close()
        cls.temp.cleanup()

    def context(self, project_id):
        return InvocationContext(Principal(self.owner_id, 'human'), source='dashboard', project_id=project_id,
                                 allowed_project_ids=frozenset({self.alpha, self.beta}))

    def listing(self, project_id, args):
        with self.database.read() as uow:
            return self.sources.read('notes_list', self.context(project_id), args, uow)

    def briefing_notes(self, project_id):
        with self.database.read() as uow:
            return _Briefing(self.app, self.context(project_id), uow, datetime(2026, 12, 11, tzinfo=UTC)).notes()


class NoteListOrderTests(NoteDatesFixture):
    def test_sixty_notes_newest_by_date_created_last_fill_the_page_in_date_order(self):
        page = self.listing(self.alpha, {'target_project_id': self.alpha, 'limit': 50})
        expected = sorted(self.notes['alpha'], key=lambda note: (note['date'], note['id']), reverse=True)[:50]
        self.assertEqual([row['id'] for row in page['items']], [note['id'] for note in expected])
        self.assertTrue(page['next_cursor'])

    def test_the_next_page_continues_the_date_order(self):
        first = self.listing(self.alpha, {'target_project_id': self.alpha, 'limit': 50})
        second = self.listing(self.alpha, {'target_project_id': self.alpha, 'limit': 50, 'cursor': first['next_cursor']})
        expected = sorted(self.notes['alpha'], key=lambda note: (note['date'], note['id']), reverse=True)[50:]
        self.assertEqual([row['id'] for row in second['items']], [note['id'] for note in expected])
        self.assertFalse(second['next_cursor'])

    def test_notes_created_later_with_older_dates_do_not_displace_newer_dates(self):
        """The registered backlog: old-dated notes created late must not hide the December notes before the cap."""
        page = self.listing(self.beta, {'target_project_id': self.beta, 'limit': 50})
        selected = {row['id'] for row in page['items']}
        december = {note['id'] for note in self.notes['beta'] if note['title'].startswith('December')}
        oldest = next(note['id'] for note in self.notes['beta'] if note['title'] == 'Old 1')
        self.assertTrue(december <= selected, 'every December note must survive the 50-row cap')
        self.assertNotIn(oldest, selected, 'the oldest-dated note is the one the cap drops')
        expected = sorted(self.notes['beta'], key=lambda note: (note['date'], note['id']), reverse=True)[:50]
        self.assertEqual([row['id'] for row in page['items']], [note['id'] for note in expected])


class BriefingNotesTests(NoteDatesFixture):
    def test_the_briefing_lists_the_newest_notes_by_date(self):
        section = self.briefing_notes(self.alpha)
        expected = sorted(self.notes['alpha'], key=lambda note: (note['date'], note['id']), reverse=True)[:4]
        self.assertEqual([item['title'] for item in section['items']], [note['title'] for note in expected])

    def test_a_late_edit_of_an_old_note_does_not_hide_the_december_notes(self):
        """The beta notes edited last are the old ones: the section still shows the newest dates, not the newest edits."""
        section = self.briefing_notes(self.beta)
        expected = sorted(self.notes['beta'], key=lambda note: (note['date'], note['id']), reverse=True)[:4]
        self.assertEqual([item['title'] for item in section['items']],
                         ['December 10', 'December 9', 'December 8', 'December 7'])
        self.assertEqual([item['title'] for item in section['items']], [note['title'] for note in expected])


if __name__ == '__main__':
    unittest.main()

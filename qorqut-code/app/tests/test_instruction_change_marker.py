"""The change marker of the instruction layer moves for a change and for nothing else, on a real authoring root."""
import os
import sys
import unittest
from unittest import mock

from qorqut_agentic import changes, core
from qorqut_agentic.errors import AgenticError

import test_instruction_snapshot_reuse as fixtures

SKILL, SKILL_PATH = fixtures.SKILL, fixtures.SKILL_PATH


class MarkerTests(unittest.TestCase):
    write_skill, apply_skill = fixtures.Fixture.write_skill, fixtures.Fixture.apply_skill

    def setUp(self):
        fixtures.Fixture.setUp(self)
        self.scan()
        self.scan()

    def make_resolver(self):
        """The layer alone is enough here."""

    def scan(self):
        return self.layer.changes.scan()

    def marker(self):
        return self.layer.catalog.change_marker()

    def body(self):
        return self.layer.catalog.read_resource('demo', 'skills/greeting/SKILL.md')['content']

    def assertMoves(self, action, moves=True):
        before = self.marker()
        action()
        (self.assertNotEqual if moves else self.assertEqual)(self.marker(), before)

    def test_a_clean_scan_leaves_the_marker(self):
        self.body()
        self.assertMoves(self.scan, moves=False)

    def test_the_first_scan_of_a_process_moves_it(self):
        other = type(self.layer).open(self.tree, self.root / 'state')
        self.assertMoves(other.changes.scan)
        self.assertMoves(other.changes.scan, moves=False)

    def test_a_hand_edit_moves_it_after_one_scan(self):
        self.write_skill(SKILL + '\nBy hand.\n')
        self.assertMoves(self.scan)
        self.assertMoves(self.scan, moves=False)

    def test_content_that_was_read_and_put_back_before_the_scan_moves_it(self):
        def snapshot():
            with self.layer.catalog.read_snapshot():
                pass

        for read in (self.body, self.layer.catalog.revision, snapshot):
            with self.subTest(read=read):
                self.write_skill(SKILL + '\nBy hand.\n')
                read()
                self.write_skill(SKILL)
                self.assertMoves(self.scan)
                self.assertMoves(self.scan, moves=False)

    def test_content_that_changed_between_the_walk_and_the_read_moves_it(self):
        read = self.layer._ctx.tree.read

        def changed(path, **options):
            self.write_skill(SKILL + '\nBy hand.\n')
            return read(path, **options)

        with mock.patch.object(self.layer._ctx.tree, 'read', changed):
            self.assertTrue(self.body().endswith('By hand.\n'))
        self.write_skill(SKILL)
        self.assertMoves(self.scan)

    @unittest.skipIf(sys.platform == 'win32', 'Windows allows symbolic links only to some accounts')
    def test_a_new_symlink_moves_it(self):
        link = self.tree / 'plugins/demo/link'
        os.symlink('agentic.yaml', link)
        self.assertMoves(self.scan)
        self.assertMoves(self.scan, moves=False)
        link.unlink()
        self.scan()
        os.symlink('agentic.yaml', link)
        self.layer.catalog.validate()
        link.unlink()
        self.assertMoves(self.scan)

    def test_a_legacy_folder_moves_it(self):
        (self.tree / 'packages/old').mkdir(parents=True)
        self.assertMoves(self.scan, moves=False)
        (self.tree / 'packages/old/note.md').write_text('Kept from before.\n')
        self.assertMoves(self.scan)
        self.assertMoves(self.scan, moves=False)

    def test_a_scan_that_raises_moves_it(self):
        before = self.marker()
        with mock.patch.object(changes.Changes, 'scan_locked', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.scan()
        self.assertNotEqual(self.marker(), before)
        with mock.patch.object(core, 'legacy_content', side_effect=AgenticError('refused')):
            self.assertMoves(self.scan)

    def test_an_authoring_write_moves_it(self):
        self.assertMoves(lambda: self.apply_skill(SKILL + '\nApplied.\n'))

    def test_one_holder_that_changed_something_is_enough(self):
        lock = self.layer._ctx.store.lock

        def nested(outer_unchanged, inner_unchanged):
            with lock(exclusive=True) as outer:
                with lock(exclusive=True) as inner:
                    inner.unchanged = inner_unchanged
                with lock(exclusive=False):
                    pass
                outer.unchanged = outer_unchanged

        self.assertMoves(lambda: nested(True, True), moves=False)
        self.assertMoves(lambda: nested(True, False))
        self.assertMoves(lambda: nested(False, True))


if __name__ == '__main__':
    unittest.main()

"""The native Git reference transaction, run against a real Git repository it builds itself.

The transaction is the only place that moves a layout's reference, and its whole point is that a refusal leaves the
reference where it was and Git's own lock file away. Nothing else in the suite runs it, so this builds a repository with
two commits, moves HEAD back to the first, and drives `layout_git._transaction` through its three ends: the commit, a
guard that refuses after prepare, and a parent the reference does not hold.
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from qorqut.agentic import layout_git
from qorqut_operations.contracts import DomainError

GIT = shutil.which("git")


@unittest.skipUnless(GIT, "Git is not installed")
class LayoutTransaction(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.git = layout_git._runner(self.repo, self.home)
        self.git.run(["init", "-q"])
        self.git_dir = self.repo / self.text(self.git.run(["rev-parse", "--git-dir"]))

    @staticmethod
    def text(result):
        return result.stdout.decode("utf-8").strip()

    def commit(self, content, message):
        (self.repo / "file.txt").write_text(content)
        self.git.run(["add", "file.txt"])
        self.git.run(["-c", "user.name=Layout Test", "-c", "user.email=layout@example.invalid",
                      "commit", "-q", "-m", message])
        return self.text(self.git.run(["rev-parse", "HEAD"]))

    def head(self):
        return self.text(self.git.run(["rev-parse", "HEAD"]))

    def two_commits(self):
        parent = self.commit("one\n", "one")
        candidate = self.commit("two\n", "two")
        self.git.run(["reset", "-q", "--hard", parent])
        return parent, candidate

    def assert_no_lock(self):
        self.assertFalse((self.git_dir / "HEAD.lock").exists(), "the transaction left Git's lock file behind")

    def test_head_moves_from_the_parent_to_the_candidate(self):
        parent, candidate = self.two_commits()
        self.assertEqual(self.head(), parent)
        layout_git._transaction(self.git, parent, candidate, lambda: None)
        self.assertEqual(self.head(), candidate)
        self.assert_no_lock()

    def test_a_guard_that_refuses_leaves_head_as_it_was_and_no_lock_behind(self):
        parent, candidate = self.two_commits()

        def guard():
            raise DomainError("operation_conflict", "the guard refused after prepare")

        with self.assertRaises(DomainError) as caught:
            layout_git._transaction(self.git, parent, candidate, guard)
        self.assertEqual(str(caught.exception), "the guard refused after prepare")
        self.assertEqual(self.head(), parent)
        self.assert_no_lock()

    def test_a_parent_the_reference_does_not_hold_is_refused_with_the_transactions_words(self):
        parent, candidate = self.two_commits()
        other = self.commit("three\n", "three")
        self.git.run(["reset", "-q", "--hard", parent])

        with self.assertRaises(DomainError) as caught:
            layout_git._transaction(self.git, other, candidate, lambda: None)
        self.assertEqual(str(caught.exception), "Git reference transaction ended before acknowledgement")
        self.assertEqual(self.head(), parent)
        self.assert_no_lock()


if __name__ == "__main__":
    unittest.main()
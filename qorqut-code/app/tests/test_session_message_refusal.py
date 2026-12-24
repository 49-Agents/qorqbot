"""A session refused an agent message is told what to do instead."""
import unittest

from qorqut.composition.catalog import builtin_registry
from qorqut.composition.policy import SESSION_MESSAGE_OPERATIONS, resolve_operation_policy

SENTENCE = ("A session reports to its manager with session_report (done, question or blocked); "
            "it cannot send agent messages.")


class SessionMessageRefusal(unittest.TestCase):
    def test_the_refusal_names_session_report(self):
        registry = builtin_registry()
        for name in sorted(SESSION_MESSAGE_OPERATIONS):
            with self.subTest(name=name):
                decision = resolve_operation_policy(name, {}, {}, registry, role_id='session', scope='global')
                self.assertEqual(decision.mode, 'deny')
                self.assertEqual(decision.binding.get('refusal'), SENTENCE)


if __name__ == '__main__':
    unittest.main()

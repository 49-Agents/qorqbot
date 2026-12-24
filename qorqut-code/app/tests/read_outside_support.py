"""Shared pieces for the tests that prove a read's provider call runs with no database unit open.

``CountedDatabase`` wraps the real ``Database`` and counts the units open at any moment; a fake provider records that number
at each call. ``AllowPolicy`` is the one authority policy those tests install: capability and account gates are checked
before it, by the engine and by the extension's own account check. Nothing here contacts a provider or a network.
"""
from contextlib import contextmanager

from qorqut_operations.contracts import PolicyDecision


class CountedDatabase:
    """The real ``Database``, counting the units that are open at any moment.

    Every call goes to the real object: only the two ways a unit opens are wrapped, so a test can ask how many units
    were open while a provider call ran."""

    def __init__(self, database):
        self.database = database
        self.open_units = 0

    def __getattr__(self, name):
        return getattr(self.database, name)

    @contextmanager
    def _counted(self, unit):
        with unit as uow:
            self.open_units += 1
            try:
                yield uow
            finally:
                self.open_units -= 1

    def read(self, **options):
        return self._counted(self.database.read(**options))

    def transaction(self, **options):
        return self._counted(self.database.transaction(**options))


class AllowPolicy:
    """The authority policy of these tests: every operation is allowed; the capability gate was checked before it."""

    def resolve(self, context, descriptor, targets, uow):
        return PolicyDecision("allow", "test", {"global_capability": descriptor.global_capability})
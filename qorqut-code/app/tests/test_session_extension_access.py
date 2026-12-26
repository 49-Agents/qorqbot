"""A session may use the account tools of the Google, Fastmail and treg extensions (once Ordubashy granted them at its start);
a role that is neither worker, session nor the coordinator still may not."""
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import sys
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError

for extension, code in (("google", "code"), ("fastmail", "code"), ("treg", "code")):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / extension / code))

from qorqut_fastmail import operations as fastmail  # noqa: E402
from qorqut_google.gmail.operations import GmailOperations  # noqa: E402
from qorqut_treg.operations import TregOperations  # noqa: E402


class Uow:
    connection = object()

    def repository(self, name):
        return SimpleNamespace(get=lambda key: {"owner_principal_id": "owner"})


class Resolver:
    def __init__(self, role):
        self.role = role

    def profile(self, principal, *, connection):
        return SimpleNamespace(data={"role": {"id": self.role}, "status": "active"}, scope=SimpleNamespace(kind="ecosystem")), None


def context(capabilities):
    return SimpleNamespace(project_id=None, global_capabilities=capabilities, principal_kind="agent", principal_id="a1",
                           principal="a1")


class SessionExtensionAccess(unittest.TestCase):
    def check(self, role, call):
        with mock.patch("qorqut.agents.session_access.active_global", return_value={"role": {"id": role}}), \
                mock.patch("qorqut.management.ManagementService._coordinator", return_value="nobody"):
            return call(Resolver(role))

    def attempts(self):
        gmail_capability = __import__("qorqut_google.gmail", fromlist=["CAPABILITY"]).CAPABILITY
        yield "google", lambda r: GmailOperations(SimpleNamespace(resolver=r, programs=None), None).access(context({gmail_capability}), Uow())
        yield "fastmail", lambda r: fastmail.account_authority(context({fastmail.CAPABILITY}), Uow(), r)
        yield "treg", lambda r: TregOperations(SimpleNamespace(resolver=r, database=None), None).access(context(set()), Uow())

    def test_a_session_passes_and_a_watcher_is_refused(self):
        for name, call in self.attempts():
            for role in ("session",):
                with self.subTest(extension=name, role=role):
                    self.assertIsNone(self.check(role, call))
            with self.subTest(extension=name, role="watcher"):
                with self.assertRaises(DomainError):
                    self.check("watcher", call)


if __name__ == "__main__":
    unittest.main()

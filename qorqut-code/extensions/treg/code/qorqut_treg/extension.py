import re

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.extension_contract import SetupField
from qorqut.extension_setup import KeySetup
from qorqut.extensions import Extension

from . import operations
from .client import TregClient

ID = "treg"
FIELDS = (SetupField("key", "treg key", True),)
KEY = re.compile(r"[A-Za-z0-9._~+/=:-]{16,2048}")
REFUSED = "treg did not accept this key."


class Treg(Extension):
    id = ID

    def __init__(self, *, client=None):
        self.client = client or TregClient()
        self.folder = self.handler = self.operations = None

    def catalog(self):
        return (CatalogContribution(ID, entries=operations.catalog_entries()),)

    def tables(self):
        return (StorageContribution(ID, {operations.CALLS_TABLE: TableSpec(("id",))},
                                    schema=operations.CALLS_STATEMENTS),)

    def install(self, runtime):
        self.folder = runtime.extension_private(ID)
        self.handler = KeySetup(self.folder, FIELDS, self.check)
        self.operations = operations.TregOperations(runtime, self).register(runtime.registry)
        runtime.paid_lookups.provide(ID, self.operations.paid, state=self.operations.state)

    def setup_handler(self):
        return self.handler

    def check(self, values):
        key = values.get("key")
        key = key.strip() if isinstance(key, str) else ""
        if not KEY.fullmatch(key):
            raise DomainError("invalid_key", REFUSED)
        try:
            self.client.account(key)
        except DomainError as problem:
            message = REFUSED if problem.code == "invalid_key" else problem.message
            raise DomainError(problem.code, message) from None


def create(config=None):
    if config:
        raise DomainError("invalid_installation", "treg takes no configuration.")
    return Treg()

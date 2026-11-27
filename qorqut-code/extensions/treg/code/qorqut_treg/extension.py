"""The treg extension: ``qorqut_treg.extension:create``.

treg (treg.to) is a hosted gateway to thousands of outside tools behind one key. This extension puts it on the central
Qorqut MCP as four Global read operations (``treg_search``, ``treg_tool_get``, ``treg_lookup``, ``treg_balance``), so
every agent client reaches it the same way and the service, not the agent, decides what may run and what it may cost.

treg follows the extension contract (``docs/EXTENSION-CONTRACT.md``): it is one built-in folder, it gives Qorqbot only
its tools, its install, its key set-up and its own table, and Qorqbot supplies the routes, the card and the private
folder. The owner types the key on the treg card in Settings, Connections, or Ordubashy hands it in with
``extensions_setup``; ``KeySetup`` checks it with treg and keeps it in ``setup.json`` in treg's private folder. The
one optional setting, the lookup ceiling, lives beside it in ``settings.json``.

The factory and ``install`` read no key and no settings file, start nothing and contact nothing.
"""

from __future__ import annotations

import re

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.extension_contract import SetupField
from qorqut.extension_setup import KeySetup
from qorqut.extensions import Extension

from . import config as settings
from . import operations
from .client import TregClient

ID = "treg"
FIELDS = (SetupField("key", "treg key", True),)
# A treg key is one opaque token: printable, no spaces. Nothing else about its shape is assumed.
KEY = re.compile(r"[A-Za-z0-9._~+/=:-]{16,2048}")
# The one sentence a refused key gets. It never holds any part of the key.
REFUSED = "treg did not accept this key."


class Treg(Extension):
    id = ID

    def __init__(self, *, client=None):
        self.client = client or TregClient()
        self.folder = self.handler = self.operations = None

    # -- declarations ----------------------------------------------------------------------------------------------
    def catalog(self):
        return (CatalogContribution(ID, entries=operations.catalog_entries()),)

    def tables(self):
        return (StorageContribution(ID, {operations.CALLS_TABLE: TableSpec(("id",))},
                                    schema=operations.CALLS_STATEMENTS),)

    # -- runtime wiring --------------------------------------------------------------------------------------------
    def install(self, runtime):
        self.folder = runtime.extension_private(ID)
        self.handler = KeySetup(self.folder, FIELDS, self.check)
        self.operations = operations.TregOperations(runtime, self).register(runtime.registry)
        runtime.paid_lookups.provide(ID, self.operations.paid, state=self.operations.state)

    def setup_handler(self):
        return self.handler

    # -- the owner's key -------------------------------------------------------------------------------------------
    def check(self, values) -> None:
        """Ask treg whether it accepts the typed key. Nothing is saved here; ``KeySetup`` writes it on acceptance.

        A key treg refuses gets one fixed sentence that never holds any part of the key. A treg that cannot be
        reached keeps its own fixed sentence, so the owner is not told that a good key was wrong."""
        key = values["key"].strip() if isinstance(values.get("key"), str) else ""
        if not KEY.fullmatch(key):
            raise DomainError("invalid_key", REFUSED)
        try:
            self.client.account(key)
        except DomainError as problem:
            if problem.code != "invalid_key":
                raise DomainError(problem.code, problem.message) from None
            raise DomainError("invalid_key", REFUSED) from None


def create(config=None):
    """The declaration. treg takes no configuration (the ceiling is a private file, read at a call), as the contract's
    example extensions do; a configuration entry left over from an older installation is refused rather than ignored."""
    if config:
        raise DomainError("invalid_installation", "treg takes no configuration.")
    return Treg()
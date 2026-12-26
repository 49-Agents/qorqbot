"""A fault gives fewer record types, never a failed call."""

from __future__ import annotations

import hashlib
import logging
from weakref import WeakKeyDictionary

from qorqut.extension_contract import read_record_types
from qorqut_operations.tasks.record_types import NO_RECORD_TYPES, RecordType, RecordTypes

LOGGER = logging.getLogger(__name__)
RECORDS = "records.yaml"
NOTHING = ({}, frozenset(), {})


class HostRecordTypes:
    def __init__(self, registry):
        self.registry = registry
        self._parsed: dict[tuple[str, str], tuple[RecordType, ...]] = {}  # by extension id and content digest
        self._read: WeakKeyDictionary = WeakKeyDictionary()  # per unit of work
        self._told: set = set()

    def fault(self, ext_id, finding, *, refuse=False):
        """Logged once; ext_id None is the registry read itself."""
        if (ext_id, finding) in self._told:
            return
        self._told.add((ext_id, finding))
        if ext_id is None:
            LOGGER.warning("Record types of extensions are not used: %s", finding)
            return
        LOGGER.warning("Record types of the extension %s are not used: %s", ext_id, finding)
        if refuse:
            try:
                self.registry.refuse(ext_id, finding)
            except Exception:
                LOGGER.exception("The extension %s could not be refused.", ext_id)

    def _types_of(self, ext_id):
        try:
            content = self.registry.plugin_file(ext_id, RECORDS)
            if content is None:
                return ()
            key = (ext_id, hashlib.sha256(content).hexdigest())
            if key not in self._parsed:
                types, findings = read_record_types(lambda path: content if path == RECORDS else None,
                                                    extension_id=ext_id)
                if findings:
                    self.fault(ext_id, findings[0], refuse=True)
                    types = ()
                self._parsed[key] = tuple(RecordType.from_entry(ext_id, item) for item in types)
            return self._parsed[key]
        except Exception as error:
            self.fault(ext_id, f"its {RECORDS} copy cannot be used ({type(error).__name__}).")
            return ()

    def _installed(self, uow):
        """(types by extension, ready ids, their agents)."""
        if uow in self._read:
            return self._read[uow]
        try:
            entries = self.registry.list(connection=uow.connection)
        except Exception as error:
            self.fault(None, f"the installed extensions cannot be read ({type(error).__name__}).")
            return NOTHING
        ready = {entry.id: frozenset(entry.agents) for entry in entries if entry.status == "ready" and entry.agents}
        declared = {ext_id: self._types_of(ext_id) for ext_id in ready}
        owners: dict[str, list[str]] = {}
        for ext_id, types in declared.items():
            for item in types:
                owners.setdefault(item.id, []).append(ext_id)
        repeated = {type_id for type_id, holders in owners.items() if len(holders) > 1}
        for type_id in sorted(repeated):
            for ext_id in owners[type_id]:
                others = ", ".join(holder for holder in owners[type_id] if holder != ext_id)
                self.fault(ext_id, f"the record type id {type_id!r} is also declared by {others}.")
        kept = {ext_id: tuple(item for item in types if item.id not in repeated) for ext_id, types in declared.items()}
        self._read[uow] = found = (kept, frozenset(ready), ready)
        return found

    def _types(self, uow, agent=None):
        if not self.registry.found:
            return NO_RECORD_TYPES
        kept, active, agents = self._installed(uow)
        return RecordTypes(item for ext_id, types in kept.items()
                           if ext_id in active and (agent is None or agent in agents[ext_id]) for item in types)

    def active(self, uow):
        return self._types(uow)

    def for_caller(self, ctx, uow):
        return self._types(uow, ctx.agent_id)

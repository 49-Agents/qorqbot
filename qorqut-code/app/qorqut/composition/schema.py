from __future__ import annotations

from qorqut_context.integration import registration as context_registration
from qorqut_operations import actions, crm, discussion, tags, tasks
from qorqut_operations.documents.schema import REQUIRED_LIFECYCLES
from qorqut_operations.storage.assembly import AssemblyError, StorageContribution

from . import capture, schema_ddl, tables


def record_contributions() -> tuple[StorageContribution, ...]:
    return (*(domain.storage_contribution() for domain in (tags, discussion, tasks, actions)),
            *context_registration.storage_contributions())


def storage_contributions() -> tuple[StorageContribution, ...]:
    specs, fixed, owned = tables.TABLE_SPECS, tables.IMMUTABLE_FIELDS, set()
    for names in schema_ddl.OWNER_TABLES.values():
        for name in names:
            if name in owned:
                raise AssemblyError(f"Table {name} is assigned to two schema owners")
            owned.add(name)
    if schema_ddl.OWNER_SCHEMA.keys() != schema_ddl.OWNER_TABLES.keys():
        raise AssemblyError("Generated schema and table ownership name different owners")
    if unowned := sorted(specs.keys() - owned):
        raise AssemblyError(f"Repository specifications without a schema owner: {', '.join(unowned)}")
    if stray := sorted(fixed.keys() - specs.keys()):
        raise AssemblyError(f"Immutable columns for undeclared tables: {', '.join(stray)}")
    # Records come before the host tables that reference them; the CRM guards and the capture triggers sit on host tables.
    return (*record_contributions(),
            *(StorageContribution(owner, {name: specs[name] for name in names if name in specs},
                                  {name: fields for name, fields in fixed.items() if name in names},
                                  schema_ddl.OWNER_SCHEMA[owner],
                                  required_lifecycles=REQUIRED_LIFECYCLES if owner == "documents" else frozenset())
              for owner, names in schema_ddl.OWNER_TABLES.items()),
            crm.storage_contribution(), capture.capture_contribution())

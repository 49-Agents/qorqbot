"""Frozen storage of extensions that left the application, for stores that carry it and have not recorded its adoption."""
from types import MappingProxyType

from qorqut_operations.history_exports import HistoryContribution, PRIVATE_EXCLUDED, TECHNICAL_EXCLUDED, TableClassification
from qorqut_operations.storage.assembly import StorageContribution

from . import telegram
from .frozen import CONTENT, TELEGRAM_MEDIA

GROUPS = MappingProxyType({
    "content": (CONTENT,),
    "telegram": (StorageContribution(telegram.OWNER, telegram.TABLE_SPECS, telegram.IMMUTABLE_FIELDS, telegram.SCHEMA),
                 TELEGRAM_MEDIA)})
# The table whose presence says that a store carries the storage.
MARKERS = MappingProxyType({"content": "content_session_invocations", "telegram": "telegram_state"})
ADOPTION = MappingProxyType({"telegram": "python -m qorqut.migration.telegram_tables"})
OWNERS = frozenset(item.owner for group in GROUPS.values() for item in group)

_REASONS = {
    "content_session_invocations": "Installation and service runtime bookkeeping is not an authored operational record.",
    "telegram_file_payloads": "Outbound file snapshot metadata names owner-bound files and private source identity; the bytes "
                              "live only in the private bridge state and are never exported."}
_PRIVATE = "Owner communication transport and raw requests may contain private message contents."


def _classified(ext_id, kind, tables):
    return HistoryContribution(ext_id, classifications=tuple(
        TableClassification(name, kind, _REASONS.get(name, _PRIVATE)) for name in sorted(tables)))


_HISTORY = {"content": _classified("content", TECHNICAL_EXCLUDED, [MARKERS["content"]]),
            "telegram": _classified("telegram", PRIVATE_EXCLUDED, [*telegram.TABLE_SPECS, *TELEGRAM_MEDIA.tables])}


def _owners(items):
    return {getattr(item, "owner", None) for item in items}


def carried(names, recorded=()):
    """The ids whose marker table is among the store's table ``names`` and that its record (``recorded`` ids) lacks."""
    adopted = set(recorded)
    return tuple(ext_id for ext_id, marker in MARKERS.items() if marker in names and ext_id not in adopted)


def contributions(ids):
    return tuple(item for ext_id in ids for item in GROUPS[ext_id])


def adoption(ext_id):
    """The offline command that puts the frozen tables in the store's record, if there is one."""
    return ADOPTION.get(ext_id)


def storage_of(extensions, tables):
    """``(selected, rest)``: the selected extensions' storage with the retired storage of ``tables``, and the other tables.

    The order is by extension id, as when the retired extensions were selected; one selected again brings its own."""
    tables, selected = tuple(tables), extensions.storage()
    held = OWNERS & _owners(tables)
    if not held:
        return selected, tables
    provided = _owners(selected)
    groups = [(extension.id, extension.storage()) for extension in extensions.extensions]
    groups += [(ext_id, group) for ext_id, group in GROUPS.items()
               if _owners(group) <= held and not _owners(group) & provided]
    groups.sort(key=lambda entry: entry[0])
    return (tuple(item for _, group in groups for item in group),
            tuple(item for item in tables if getattr(item, "owner", None) not in OWNERS))


def history(assembly, selected=()):
    """How the history export treats the retired tables of ``assembly``; ``selected`` extensions classify their own."""
    return tuple(_HISTORY[ext_id] for ext_id, group in GROUPS.items()
                 if ext_id not in selected and _owners(group) <= set(assembly.owners))

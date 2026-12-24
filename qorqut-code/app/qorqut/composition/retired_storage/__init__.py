"""The storage of extensions that were taken out of the application, kept for the stores that still carry it.

Telegram and the Content sessions were extensions with tables of their own. A store prepared while they were selected has their
owners and statements in its target identity, in the place their ids gave them among the selected extensions, so a store opened
with a selection that no longer names them is refused. Their code is gone (the Content sessions come back later, and what they
stored stays; Telegram comes back as a contract extension that declares only ``tables()``), so the host keeps a frozen description
of each one's storage, the modules beside this one, copied unchanged from what shipped, and composes it for a store that still
carries it. ``extension_tables.recorded`` says which: a store carries the storage when its named table is in it (``MARKERS``) and
the store's record of extension tables has no row for that extension id yet. A row means the tables were adopted into the record,
which composes them from then on; a row that composes different statements refuses the store as any other record does. Nothing
reads or writes those tables, and nothing is dropped, converted or migrated here: adopting them is the extension's own offline
command. A store that never had them composes exactly as it did, and an extension selected again supplies its own storage in
place of its frozen one.

``storage_of`` is where the order is made, and ``history`` gives the classification that keeps the tables out of the history
export."""

from types import MappingProxyType

from qorqut_operations.history_exports import HistoryContribution, PRIVATE_EXCLUDED, TECHNICAL_EXCLUDED, TableClassification
from qorqut_operations.storage.assembly import StorageContribution

from . import content, telegram, telegram_media

# Each extension's storage contributions in the order its ``storage()`` returned them, by extension id.
GROUPS = MappingProxyType({
    "content": (StorageContribution(content.OWNER, schema=content.SCHEMA, required_tables=content.REQUIRED_TABLES),),
    "telegram": (StorageContribution(telegram.OWNER, telegram.TABLE_SPECS, telegram.IMMUTABLE_FIELDS, telegram.SCHEMA),
                 StorageContribution(telegram_media.OWNER, telegram_media.TABLE_SPECS, telegram_media.IMMUTABLE_FIELDS,
                                     telegram_media.SCHEMA))})
# The table whose presence says that a store carries the extension's storage.
MARKERS = MappingProxyType({"content": "content_session_invocations", "telegram": "telegram_state"})
# The offline command that adopts an extension's frozen storage into the store's record, where one exists.
ADOPTION = MappingProxyType({"telegram": "python -m qorqut.migration.telegram_tables"})
OWNERS = frozenset(item.owner for group in GROUPS.values() for item in group)

_PRIVATE = "Owner communication transport and raw requests may contain private message contents."
_FILES = ("Outbound file snapshot metadata names owner-bound files and private source identity; the bytes live only in the "
          "private bridge state and are never exported.")
_BOOKKEEPING = "Installation and service runtime bookkeeping is not an authored operational record."
_HISTORY = MappingProxyType({
    "content": HistoryContribution("content", classifications=(
        TableClassification("content_session_invocations", TECHNICAL_EXCLUDED, _BOOKKEEPING),)),
    "telegram": HistoryContribution("telegram", classifications=tuple(
        TableClassification(name, PRIVATE_EXCLUDED, _FILES if name == "telegram_file_payloads" else _PRIVATE)
        for name in sorted((*telegram.TABLE_SPECS, *telegram_media.TABLE_SPECS))))})


def carried(names, recorded=()):
    """The ids of the extensions whose frozen storage a store holds, from the names of the tables it has (``names``) and the
    ids its record of extension tables names (``recorded``), in id order.

    A frozen description counts while its marker table is there and the record does not name the extension yet; once the record
    has its row, the row composes the tables and the frozen description is not composed at all."""
    named = set(recorded)
    return tuple(ext_id for ext_id, marker in MARKERS.items() if marker in names and ext_id not in named)


def contributions(ids):
    """The frozen storage contributions of the extensions ``ids``, in the order given and each one's own order."""
    return tuple(item for ext_id in ids for item in GROUPS[ext_id])


def adoption(ext_id):
    """The offline command that adopts ``ext_id``'s frozen storage into the store's record, or None when it has none."""
    return ADOPTION.get(ext_id)


def storage_of(extensions, tables):
    """``(storage, rest)``: the storage the store's target is composed from in the place of the selected extensions' own, and
    ``tables`` (what the store records, ``extension_tables.recorded``) without the retired storage in it.

    ``storage`` is the storage of the selected extensions together with the frozen storage of every retired extension that
    ``tables`` carries, in the order of the extension ids: the order the store's identity was made in while the retired
    extensions were selected. A selected extension whose own storage provides those owners wins over the frozen description (a
    store opened with the extension selected again is composed from its own storage), while a selected extension that declares
    no storage of those owners is still composed from the frozen one: that store carries the tables until its extension adopts
    them. Without any retired storage in ``tables`` it is ``extensions.storage()`` and ``tables`` as they are."""
    tables = tuple(tables)
    held = {getattr(item, "owner", None) for item in tables} & OWNERS
    if not held:
        return extensions.storage(), tables
    rest = tuple(item for item in tables if getattr(item, "owner", None) not in OWNERS)
    selected = extensions.storage()
    provided = {getattr(item, "owner", None) for item in selected}
    groups = [(extension.id, extension.storage()) for extension in extensions.extensions]
    groups += [(ext_id, group) for ext_id, group in GROUPS.items()
               if {item.owner for item in group} <= held and not provided.intersection(item.owner for item in group)]
    return tuple(item for _, group in sorted(groups, key=lambda entry: entry[0]) for item in group), rest


def history(assembly, selected=()):
    """The history classification of each retired extension whose storage ``assembly`` carries and whose id is not in
    ``selected`` (a selected extension gives its own): its tables are classified and not exported."""
    owners = set(assembly.owners)
    return tuple(_HISTORY[ext_id] for ext_id, group in GROUPS.items()
                 if ext_id not in selected and {item.owner for item in group} <= owners)
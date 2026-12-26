"""Types that extensions add. A record of one is a Task of the type it is ``based_on``, with ``record_type`` among its typed
attributes and the values of the extra fields among its custom fields."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import re

TYPE_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class RecordType:
    id: str
    extension_id: str
    based_on: str
    label: str
    plural: str
    fields: Mapping[str, dict] = field(default_factory=dict)  # definitions as in the configuration of a scope
    labels: tuple[tuple[str, str], ...] = ()  # (field, label) in the order of display

    @classmethod
    def from_entry(cls, extension_id, entry):
        """``entry`` is one of a ``records.yaml`` that the extension checker has passed."""
        fields, labels = {}, []
        for item in entry.get("fields") or ():
            fields[item["id"]] = {"type": item["type"]}
            if item["type"] == "enum":
                fields[item["id"]]["values"] = [*item["values"]]
            labels.append((item["id"], item["label"]))
        return cls(entry["id"], extension_id, entry["based_on"], entry["label"], entry["plural"], fields, tuple(labels))

    def public(self):
        return {"id": self.id, "label": self.label, "plural": self.plural, "based_on": self.based_on, "extension": self.extension_id,
                "fields": [{"id": name, "label": label, **self.fields[name]} for name, label in self.labels]}


class RecordTypes:
    def __init__(self, types=()):
        self.types = {}
        for item in types:
            if item.id in self.types:
                raise ValueError("Record type ids are unique: " + item.id)
            self.types[item.id] = item

    def get(self, record_type):
        return self.types.get(record_type) if isinstance(record_type, str) else None

    def ids(self):
        return tuple(self.types)

    def fields_for(self, record_type, scope_fields):
        found = self.get(record_type)
        return {**scope_fields, **found.fields} if found else scope_fields

    def public(self):
        return [item.public() for item in self.types.values()]


NO_RECORD_TYPES = RecordTypes()


class FixedRecordTypes:
    """The ``record_types`` provider of the Task service: ``active`` are the types that writes are checked against, ``for_caller``
    those that a caller is shown."""

    def __init__(self, types: RecordTypes = NO_RECORD_TYPES):
        self.types = types

    def active(self, uow):
        return self.types

    def for_caller(self, ctx, uow):
        return self.types

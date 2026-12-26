"""Labels for Tasks and Actions, in one catalog for the whole installation. A tag gives no access and belongs to no project."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import re
import unicodedata

from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import DomainError, new_id

LABEL_LIMIT = 64
TAG_LIST_LIMIT = 100
LABEL_SCHEMA = {"type": "string", "minLength": 1, "maxLength": LABEL_LIMIT}
LABELS_SCHEMA = {"type": "array", "items": LABEL_SCHEMA, "maxItems": TAG_LIST_LIMIT, "uniqueItems": True}
_APPLIED = ("SELECT i.*, t.label_key, t.label FROM item_tags i JOIN tags t ON t.id=i.tag_id "
            "WHERE i.project_id IS ? AND i.item_type=?{} ORDER BY t.label_key")


def display_label(value) -> str:
    if not isinstance(value, str):
        raise DomainError("validation_error", "A tag is a text label")
    label = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip()
    if not 1 <= len(label) <= LABEL_LIMIT or any(unicodedata.category(char).startswith("C") for char in label):
        raise DomainError("validation_error", f"A tag is a visible label of 1 to {LABEL_LIMIT} characters")
    return label


def label_key(value) -> str:
    return display_label(value).casefold()


def distinct_labels(values: Iterable) -> list[str]:
    labels = {}
    for label in map(display_label, values):
        labels.setdefault(label.casefold(), label)
    if len(labels) > TAG_LIST_LIMIT:
        raise DomainError("validation_error", f"An item carries at most {TAG_LIST_LIMIT} tags")
    return [*labels.values()]


def catalog_row(uow, key):
    return uow.connection.execute("SELECT * FROM tags WHERE label_key=?", (key,)).fetchone()


def add_label(builder, key, label):
    """Plans the catalog entry and returns its id."""
    tag_id = new_id()
    builder.record("tags", tag_id, None, {"id": tag_id, "label_key": key, "label": label, "created_by": builder.ctx.principal_id,
                                          "created_at": builder.at}, project_id=None, label=label)
    return tag_id


def applied_tags(uow, project_id, item_type, item_id):
    """The ``item_tags`` rows of the item with the ``label_key`` and ``label`` of each tag, in the order of the keys."""
    return uow.connection.execute(_APPLIED.format(" AND i.item_id=?"), (project_id, item_type, item_id)).fetchall()


def item_labels(uow, project_id, item_type: str, item_id: str) -> list[str]:
    return [row["label"] for row in applied_tags(uow, project_id, item_type, item_id)]


def labels_by_item(uow, project_id, item_type: str) -> dict[str, list[str]]:
    found = {}
    for row in uow.connection.execute(_APPLIED.format(""), (project_id, item_type)):
        found.setdefault(row["item_id"], []).append(row["label"])
    return found


def matches(item_labels_: Sequence[str], wanted: Sequence[str]) -> bool:
    held = {label.casefold() for label in item_labels_}
    return all(label_key(label) in held for label in wanted)


def _snapshot(tag_id, name):
    return {"id": tag_id, "name": name, "project_id": None}


def snapshot_order(snapshots: Iterable[dict]) -> list[dict]:
    return sorted(snapshots, key=lambda tag: (tag["name"].casefold(), tag["id"]))


def tag_snapshots(uow, project_id, item_type: str, item_id: str) -> list[dict]:
    """The tags as revisions of the item keep them. ``project_id`` is always None there."""
    return snapshot_order(_snapshot(row["tag_id"], row["label"]) for row in applied_tags(uow, project_id, item_type, item_id))


def plan_item_tags(builder, uow, item_type: str, item_id: str, project_id, desired: Sequence[str], *, created=False) -> dict:
    """Plans that the item, new if ``created``, has exactly the ``desired`` labels, and returns the labels ``added``, the keys
    ``removed`` and the snapshots of the resulting ``tags``."""
    wanted = {label_key(label): display_label(label) for label in desired}
    current = {} if created else {row["label_key"]: row for row in applied_tags(uow, project_id, item_type, item_id)}
    added, tags = [], []
    removed = sorted(current.keys() - wanted.keys())
    for key in removed:
        row = dict(current[key])
        builder.record("item_tags", {"item_type": item_type, "item_id": item_id, "tag_id": row["tag_id"]}, row, {}, action="delete",
                       project_id=project_id, label=key)
    for key, label in wanted.items():
        if key in current:
            tags.append(_snapshot(current[key]["tag_id"], current[key]["label"]))
            continue
        entry = catalog_row(uow, key)
        if entry is None:
            tag_id = add_label(builder, key, label)
        else:
            tag_id = entry["id"]
            builder.expect(ref("tags", tag_id, None), dict(entry))
        tags.append(_snapshot(tag_id, entry["label"] if entry else label))
        added.append(label)
        identity = {"item_type": item_type, "item_id": item_id, "tag_id": tag_id}
        builder.record("item_tags", identity, None, {**identity, "applied_by": builder.ctx.principal_id, "applied_at": builder.at},
                       project_id=project_id, label=label)
    return {"added": added, "removed": removed, "tags": snapshot_order(tags)}

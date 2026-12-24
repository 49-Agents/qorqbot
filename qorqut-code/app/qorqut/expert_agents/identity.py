"""Stable, profile-free identities for loaded Expert classes."""

from pathlib import Path
from uuid import UUID, uuid5

from qorqut_operations.contracts import DomainError, Principal

from . import classes

NAMESPACE = UUID("fa90e04b-7027-4bbc-9424-f8cabd7d5163")


def principal_id(class_id):
    return str(uuid5(NAMESPACE, "expert-class:" + class_id))


def _folder_ids(root):
    """The class ids named by the folders under ``loaded-classes``: a directory listing, no class file is read.

    Every agent's policy check asks whether its principal is an Expert identity, so the common answer (no) must not parse
    any class; only a principal that matches a folder loads that class."""
    return [folder.name for folder in classes._folders(Path(root) / classes.LOADED_CLASSES)
            if classes.CLASS_ID.fullmatch(folder.name)]


def class_for(root, identity):
    """Return the loaded class whose deterministic principal matches, or None."""
    if not isinstance(identity, str) or not identity:
        return None
    for class_id in _folder_ids(root):
        if principal_id(class_id) == identity:
            try:
                return classes.get(root, class_id)
            except DomainError:
                return None
    return None


def principal_ids(root):
    return frozenset(principal_id(class_id) for class_id in _folder_ids(root))


def ensure(class_def, uow):
    """Create or update the class's principal within the caller's write transaction."""
    identity = principal_id(class_def.id)
    repository = uow.repository("principals")
    row = repository.get(identity)
    name = class_def.title + " (expert)"
    if row is None:
        row = repository.insert({"id": identity, "kind": "agent", "display_name": name, "active": 1})
    elif row["kind"] != "agent" or not row["active"]:
        raise DomainError("invalid_principal", "Expert identity is unavailable")
    elif row["display_name"] != name:
        row = repository.update(identity, {"display_name": name}, expected_revision=row["revision"])
    return Principal(row["id"], row["kind"], row["display_name"])

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut.release_worker.lifetime import (atomic_json, exclusion, identity, local_instance, reference_lock,
                                            process_state)

_OWNER_KEYS = ("host", "target", "target_instance", "boot_id", "pid_namespace", "pid", "started", "registration_id",
               "session_id", "conversation_provenance")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def owner_identity(owner, *, registration_id=None, session_id=None, binding=None):
    """Never holds native arguments, and claims no thread from a shared PID."""
    pid, started = owner.split(":")[:2]
    value = {**(binding or local_instance()), "pid": int(pid), "started": started,
             "registration_id": registration_id or "legacy_unknown_registration", "session_id": session_id or None,
             "conversation_provenance": "verified" if session_id else "ambiguous"}
    value["target"] = value.get("execution_target", value.get("target", "local"))
    return {name: value.get(name) for name in _OWNER_KEYS}


def cache(root, owner, references=(), *, registration_id=None, session_id=None, binding=None, slots=(),
          invocation_observed=False):
    """Pin the references of a process lifetime; returns the pin file."""
    group = owner_identity(owner, registration_id=registration_id, session_id=session_id, binding=binding)
    group["installation_root"] = str(Path(root))
    if group["target"] == "local":
        if identity(group["pid"]) != group["started"]:
            raise DomainError("inbox_binding_ambiguous", "Cached commands need a verified native process start")
        if (all(group.get(key) for key in ("target_instance", "boot_id", "pid_namespace"))
                and process_state(group)[0] != "alive"):
            raise DomainError("inbox_binding_ambiguous",
                              "Cached commands need the same verified target/boot/namespace lifetime")
    path = Path(root) / "state/process-pins" / f"cached-{digest(group)}.json"
    with exclusion(root, shared=True), reference_lock(root):
        value = json.loads(path.read_text()) if path.exists() else {
            "format": 2, "cached_client": True, **group, "slots": []}
        existing = {slot["id"]: slot for slot in value["slots"]}
        for slot in slots:
            previous = existing.get(slot["id"])
            # Observing a captured invocation again invalidates its migrated claim.
            if previous and previous["state"] == "pending" and not invocation_observed:
                continue
            existing[slot["id"]] = {**slot, "state": "pending", "discovery": (previous or {}).get("discovery", 0) + 1}
        if references:
            refs = sorted(set(map(str, references)))
            provenance = {"source": "legacy_coarse", "location": ["unresolved"], "projection": digest(refs),
                          "invocation": digest(refs), "kind": "unknown"}
            existing[digest(provenance)] = {"id": digest(provenance), **provenance, "references": refs,
                                            "state": "pending", "reason": "legacy_slot_identity_unproved"}
        value["slots"] = sorted(existing.values(), key=lambda slot: slot["id"])
        value["references"] = sorted({ref for slot in value["slots"] for ref in slot["references"]})
        atomic_json(path, value)
    return path


def pending_references(value):
    """``(references, reasons)`` still held by a pin."""
    if value.get("format") != 2:
        return value.get("references", []), ["legacy_slot_identity_unproved"]
    pending = [slot for slot in value["slots"] if slot.get("state") != "resolved"]
    return (sorted({ref for slot in pending for ref in slot["references"]}),
            sorted({slot["reason"] for slot in pending}))


def resolve_slots(value, evidence):
    """Apply a fresh response of the configured trusted probe adapter."""
    owner = {key: value.get(key) for key in ("installation_root", *_OWNER_KEYS)}
    for item in evidence:
        if item.get("owner") != owner:
            continue
        for slot in value.get("slots", []):
            if slot["kind"] == "unknown" or item.get("slot_id") != slot["id"]:
                continue
            provenance = item.get("native_provenance", {})
            exact = (isinstance(provenance, dict) and provenance.get("client_build")
                     and provenance.get("supported_contract")
                     and provenance.get("slot_enumeration_complete") is True
                     and provenance.get("source") == slot["source"]
                     and provenance.get("location") == slot["location"])
            replacement = item.get("replacement_references", [])
            root = Path(value["installation_root"]) if replacement else None
            stable = bool(replacement) and all(
                ".." not in Path(ref).parts and (ref == str(root / "bin/agent-helper")
                                                 or ref.startswith(f"{root / 'runtime/agent-tools'}/"))
                for ref in replacement)
            result = item.get("result")
            if (all(item.get(key) == slot.get(key) for key in ("projection", "invocation", "discovery")) and exact
                    and (result == "native_slot_removed" or result == "stable_invocation_verified" and stable)):
                slot["state"], slot["reason"] = "resolved", result
    return value

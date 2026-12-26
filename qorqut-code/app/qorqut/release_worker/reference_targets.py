import json
from pathlib import Path
import time
from uuid import uuid4

from .lifetime import atomic_json, reference_lock, retire_process_pin


def configured_adapters(config):
    """Target name to adapter; empty, since no transport is installed: every foreign reference stays unknown."""
    return {}


def _unknown(reason, **more):
    return {"state": "unknown", "reason": reason, **more}


def _overruled(original, response, lifecycle_ended, item):
    """The (state, reason) that replaces what the target answered, or None."""
    if lifecycle_ended and original.get("target_instance") == response["target_instance"]:
        return "exited", "verified_exact_container_" + response["target_lifecycle"]
    if not all(original.get(key) for key in ("target_instance", "boot_id", "pid_namespace")):
        return "unknown", "historical_target_identity_unproved"
    if original["target_instance"] != response["target_instance"]:
        return "unknown", "target_instance_changed"
    if original["boot_id"] != response["boot_id"]:
        rebooted = (item["state"], item.get("reason")) == ("exited", "verified_target_reboot")
        return None if rebooted else ("unknown", "boot_change_without_process_exit_evidence")
    if original["pid_namespace"] != response["pid_namespace"]:
        return "unknown", "pid_namespace_changed_without_lifecycle_proof"
    return None


def _verified_entries(request, response):
    if not isinstance(response, dict) or any(
            response.get(key) != request[key] for key in ("version", "request_id", "nonce", "target", "target_instance")):
        raise ValueError("stale_or_wrong_target_probe_response")
    provenance = response.get("provenance")
    ended = provenance == "trusted_target_lifecycle" and response.get("target_lifecycle") in {"destroyed", "stopped"}
    if not ended and not (provenance == "installed_target_local_probe"
                          and response.get("boot_id") and response.get("pid_namespace")):
        raise ValueError("unproved_target_probe_provenance")
    requested = {record["id"]: record for record in request["records"]}
    entries = {}
    for item in response.get("processes", []):
        original = requested.get(item.get("id"))
        if (original is None or item["id"] in entries or any(item.get(key) != original[key] for key in ("pid", "started"))
                or item.get("state") not in {"alive", "exited", "unknown"}):
            raise ValueError("wrong_or_duplicate_process_probe_response")
        if item["id"] not in response.get("coverage", []):
            continue
        if verdict := _overruled(original, response, ended, item):
            item = {**item, "state": verdict[0], "reason": verdict[1], "slot_evidence": []}
        same_start = item.get("observed_started") == original["started"]
        if item["state"] == "alive" and not same_start:
            raise ValueError("unproved_live_process_identity")
        if item["state"] == "exited" and same_start:
            raise ValueError("unproved_exited_process_identity")
        if not response.get("capabilities", {}).get("exact_native_slots"):
            item = {**item, "slot_evidence": []}
        entries[item["id"]] = item
    return entries


def _failure(error):
    from qorqut_operations.contracts import DomainError
    if isinstance(error, DomainError):
        return "target_probe_" + error.code
    if isinstance(error, FileNotFoundError):
        return "target_probe_missing_helper"
    return "target_probe_invalid_response" if isinstance(error, (ValueError, KeyError, TypeError)) else "target_probe_unavailable"


def _foreign_records(root, retire_exited):
    """(record id, path, value) of every reference that another target holds."""
    for folder in ("process-pins", "cached-client-targets"):
        for path in sorted((root / "state" / folder).glob("*.json")):
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(value, dict):
                if retire_exited and folder == "process-pins" and value.get("cached_client", False) is False:
                    retire_process_pin(root, path)
                if value.get("target", "local") != "local":
                    yield f"{folder}/{path.name}", path, value


def reconcile(config, *, adapters=None, retire_exited=False):
    """The stored copy of the result is only for diagnosis."""
    from qorqut.bootstrap.runtime_references import resolve_slots
    root = Path(config["root"])
    if adapters is None:
        adapters = configured_adapters(config)
    records = list(_foreign_records(root, retire_exited))
    outcomes = {}
    deadline = time.monotonic() + 5
    for target in sorted({value["target"] for _, _, value in records} | set(adapters), key=str):
        selected = {}
        for index, (key, path, value) in enumerate(record for record in records if record[2]["target"] == target):
            if index >= 1000:
                outcomes[key] = _unknown("target_probe_batch_limit")
            elif "pid" not in value or "started" not in value:
                outcomes[key] = _unknown("reference_identity_incomplete")
            else:
                selected[key] = path, value
        adapter = adapters.get(target)
        entries, failure = {}, "configured_target_transport_unavailable"
        observed = None
        if adapter is not None and adapter.target == target and time.monotonic() < deadline:
            request = {"version": 1, "request_id": uuid4().hex, "nonce": uuid4().hex,
                       "target": adapter.target, "target_instance": adapter.instance,
                       "records": [{**value, "id": key} for key, (_, value) in selected.items()]}
            try:
                response = adapter.probe(request)
                entries = _verified_entries(request, response)
                incomplete = response.get("errors")
                observed = {"state": "unknown" if incomplete else "observed",
                            "reason": "target_reference_coverage_incomplete" if incomplete else "fresh_target_execution_pins",
                            "references": response.get("additional_references", [])}
                failure = "target_probe_incomplete_or_denied"
            except Exception as error:
                entries, failure = {}, _failure(error)
        outcomes[f"target:{target}"] = observed or _unknown(failure, references=[])
        for key, (path, value) in selected.items():
            item = entries.get(key) or _unknown(failure)
            outcomes[key] = {name: item[name] for name in ("state", "reason", "pid", "started", "observed_started") if name in item}
            if item["state"] == "alive" and value.get("cached_client"):
                with reference_lock(root):
                    # Read again: the client may have added references during the probe.
                    current = json.loads(path.read_text())
                    resolve_slots(current, item.get("slot_evidence", []))
                    atomic_json(path, current)
    atomic_json(root / "state/reference-target-status.json", {"observations": outcomes})
    return outcomes

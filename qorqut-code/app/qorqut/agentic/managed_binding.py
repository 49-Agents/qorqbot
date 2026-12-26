from copy import deepcopy
import json

from . import managed_intent
from .layout_intent import _conflict
from .support import canonical, digest, is_hex, sealed, without
from .upgrade import MAX_RECORD, _unique


def derive(prior_raw, intent, resulting_commit):
    """``(record, its exact bytes, their SHA-256)`` of the binding after an update whose intent is already validated."""
    if (not isinstance(intent, dict) or intent.get("prior_binding_sha256") != digest(prior_raw)
            or intent.get("receipt_sha256") != digest(without(intent, "receipt_sha256"))):
        raise _conflict("Managed candidate inputs differ")
    if not is_hex(resulting_commit, 40):
        raise _conflict("Malformed managed resulting commit")
    plan, prior = intent["plan"], json.loads(prior_raw, object_pairs_hook=_unique)
    if not plan["changes"] and resulting_commit != intent["head"]:
        raise _conflict("Binding-only update must retain the original commit")
    supplied, inventory = plan["import"], plan["target_inventory"]
    record = deepcopy({
        **{key: prior[key] for key in ("version", "instance_id", "root", "state", "initial_commit", "preferences_seed")},
        "selected_extensions": plan["selected_extensions"], "inventory": inventory, "inventory_sha256": digest(inventory),
        "import_manifest": sealed({
            "schema_version": 1, "source_digest": supplied["source_digest"], "plan_digest": plan["plan_digest"],
            "previous_import_digest": supplied["previous_supplier_digest"], "existing_digest": supplied["existing_digest"],
            "files": supplied["desired_files"], "bindings": inventory["bindings"]}, "manifest_digest"),
        "source_manifest_sha256": plan["export"]["source_manifest_sha256"], "management_seed": plan["management_seed"]["desired"],
        "overseer_seed": plan["overseer_seed"]["desired"],
        "managed_upgrade": {
            "format_version": 1, "plan_digest": plan["plan_digest"], "prior_binding_sha256": intent["prior_binding_sha256"],
            "intent_sha256": intent["receipt_sha256"], "resulting_commit": resulting_commit}})
    raw = canonical(record) + b"\n"
    if len(raw) > MAX_RECORD:
        raise _conflict("Managed candidate exceeds binding size bound")
    return record, raw, digest(raw)


def candidate(paths, prior_raw, intent, resulting_commit):
    """``derive`` for an intent that is checked first and not applied yet."""
    return derive(prior_raw, managed_intent.validate(paths, intent, prior_raw), resulting_commit)

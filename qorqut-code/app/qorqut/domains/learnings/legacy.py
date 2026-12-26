from qorqut_operations.contracts import DomainError

RETIRED_MESSAGE = (
    "The procedural learning-delta route is retired in this target; new proposals, decisions, edits, work transitions, "
    "reconciliations and engine imports must use Overseer. Retained old records stay readable and the read-only legacy "
    "pending inventory lists what an owner migration decision would need.")


def is_procedural(item):
    return isinstance(item, dict) and item.get("bucket") == "delta"


def require_context(item):
    if is_procedural(item):
        raise DomainError("forbidden", RETIRED_MESSAGE)
    return item


def context_only_items(items):
    return [item for item in items if not is_procedural(item)]


def guard_batch(items, evidence, lookup):
    """Refuses a batch that holds or relates to anything procedural; ``lookup`` maps an id to its stored candidate or None."""
    refused = sorted(str(item.get("id")) for item in items if is_procedural(item))
    refused += [f"relation:{line.get(end)}" for line in evidence for end in ("of", "into") if is_procedural(lookup(line.get(end)))]
    if refused:
        raise DomainError("forbidden", f"{RETIRED_MESSAGE} Refused: {', '.join(refused[:20])}")


def compose(*validators):
    """One target validator running the given ones in order; None entries are left out, and None is returned for none."""
    present = [validator for validator in validators if validator is not None]
    if len(present) < 2:
        return present[0] if present else None

    def validate(context, plan, uow):
        for validator in present:
            validator(context, plan, uow)

    return validate

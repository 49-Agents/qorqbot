from copy import deepcopy


def merge_settings(previous, changes):
    """A copy of ``previous`` with ``changes``, in which None removes a key and a mapping is merged in its turn."""
    merged = deepcopy(previous) if isinstance(previous, dict) else {}
    for key, value in changes.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = merge_settings(merged.get(key), value) if isinstance(value, dict) else deepcopy(value)
    return merged

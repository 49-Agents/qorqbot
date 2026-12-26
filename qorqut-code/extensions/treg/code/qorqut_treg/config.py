import json

from qorqut_operations.contracts import DomainError

SETTINGS_FILE = "settings.json"
KEYS = frozenset({"lookup_ceiling_usd"})
DEFAULT_CEILING_USD = 1.00
MAX_CEILING_USD = 1.00
INVALID = ("treg's lookup ceiling cannot be read: settings.json in treg's private folder is damaged or holds a value "
           "outside 0 to 1.00. Tell the owner.")


def ceiling(folder):
    try:
        data = folder.read(SETTINGS_FILE, max_bytes=4096)
        if data is None:
            return DEFAULT_CEILING_USD
        # Only a ValueError from the parse is refused; one from the folder read propagates.
        try:
            saved = json.loads(data)
        except ValueError:
            saved = None
        if isinstance(saved, dict) and not set(saved) - KEYS:
            value = saved.get("lookup_ceiling_usd", DEFAULT_CEILING_USD)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= MAX_CEILING_USD:
                return float(value)
    except DomainError:
        pass
    raise DomainError("invalid_configuration", INVALID)

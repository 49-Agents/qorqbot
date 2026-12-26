import json
import re
from functools import lru_cache

from .sources import packaged


def _parse(body):
    document = json.loads(body)
    if document.get("format") != 1 or not isinstance(document.get("messages"), dict):
        raise ValueError("Invalid tool instruction library")
    for key, value in document["messages"].items():
        if not (re.fullmatch("[a-z][a-z0-9-]*", key) and isinstance(value, str) and value.strip()):
            raise ValueError("Invalid tool instruction: " + key)
    return document["messages"]


@lru_cache(maxsize=1)
def defaults():
    return _parse(packaged("operations/tool-instructions/messages.json").read_bytes())


def text(key):
    return defaults()[key]


@lru_cache(maxsize=1)
def _known():
    """A pattern for the packaged texts, the longest first, and the key of each text."""
    keys = {body: key for key, body in defaults().items()}
    return re.compile("|".join(map(re.escape, sorted(keys, key=lambda body: (-len(body), body))))), keys


class ToolInstructions:
    def __init__(self, body):
        self.messages = _parse(body)
        if self.messages.keys() != defaults().keys():
            raise ValueError("Tool instruction IDs do not match the installed native bindings")

    def description(self, value):
        """Replaces each packaged text inside ``value``, in one pass."""
        pattern, keys = _known()
        return pattern.sub(lambda found: self.messages[keys[found[0]]], value)

    def metadata(self, value):
        """Changes the ``description`` strings alone, at any depth."""
        if isinstance(value, list):
            return [self.metadata(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {key: self.description(item) if key == "description" and isinstance(item, str) else self.metadata(item)
                for key, item in value.items()}

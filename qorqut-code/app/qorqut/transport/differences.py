"""What changed from one answer of a read to a later one, for a reader that holds the first. It knows of the answers no more than the
field that names an item in each of their lists (``keys``)."""
import hashlib
import json

from qorqut_operations.contracts import plain

# The bytes of ``contracts.canonical_bytes``, without its copy of a value that is plain already.
_ENCODER = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"), default=plain)


def _encode(value):
    return _ENCODER.encode(value).encode()


def _digest(encoded):
    return hashlib.sha256(encoded).digest()


def _ids(value, key):
    """The ids of a list whose items all have one of their own, else None: such a list is sent whole."""
    if key is None or not isinstance(value, (list, tuple)):
        return None
    ids = [item.get(key) if isinstance(item, dict) else None for item in value]
    named = all(type(one) in (str, int) for one in ids) and len(set(ids)) == len(ids)
    return ids if named else None


class Sent:
    """What is remembered of an answer: its tag, and a hash of each field and of each listed item, not the answer."""

    __slots__ = ("tag", "fields", "lists")

    def __init__(self, tag, fields, lists):
        self.tag, self.fields, self.lists = tag, fields, lists


class Answer:
    """``data`` is an answer's object. ``sent`` is what to remember once a reader has it."""

    def __init__(self, data, keys):
        self.data, fields, lists, parts = data, {}, {}, []
        for name in sorted(data):
            ids = _ids(data[name], keys.get(name))
            if ids is None:
                encoded = _encode(data[name])
                fields[name] = _digest(encoded)
            else:
                items = [_encode(item) for item in data[name]]
                lists[name], encoded = dict(zip(ids, map(_digest, items))), b"[" + b",".join(items) + b"]"
            parts.append(_encode(name) + b":" + encoded)
        self.encoded = b"{" + b",".join(parts) + b"}"
        self.sent = Sent(hashlib.sha256(self.encoded).hexdigest(), fields, lists)

    def since(self, sent, **also):
        """The message, as JSON, that leads a reader from ``sent`` (None: it holds nothing) to this answer. ``also``: more fields."""
        head = _encode({**also, "base": None if sent is None else sent.tag, "tag": self.sent.tag})[:-1]
        if sent is not None:
            changed = _encode(self._changed(sent))
            if len(changed) * 2 <= len(self.encoded) or sent.tag == self.sent.tag:
                return head + b"," + changed[1:]
        return head + b',"full":' + self.encoded + b"}"

    def _changed(self, sent):
        fields, lists = self.sent.fields, self.sent.lists
        # A list that had no ids, or has none now, is a field like the others.
        changed = {"set": {name: self.data[name] for name in self.data
                           if (name not in sent.lists if name in lists else sent.fields.get(name) != fields[name])}, "lists": {}}
        gone = [name for name in (*sent.fields, *sent.lists) if name not in self.data]
        if gone:
            changed["unset"] = gone
        for name in lists.keys() & sent.lists.keys():
            now, before = lists[name], sent.lists[name]
            items = [item for item, (one, digest) in zip(self.data[name], now.items()) if before.get(one) != digest]
            order = list(now)
            if items or order != list(before):
                changed["lists"][name] = {"items": items, **({"order": order} if order != list(before) else {})}
        return changed

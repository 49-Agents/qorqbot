from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from types import MappingProxyType
from typing import Any

NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAXIMUM_LEVELS = 4
MAXIMUM_ITEMS = 10_000


class HistoryCompositionError(ValueError):
    """Trusted assembly code composed the export wrongly; no request can cause it."""


class FieldValueError(ValueError):
    """Never holds the value: only the path and the Python type may reach a log."""

    def __init__(self, path, reason):
        super().__init__(f"{path}: {reason}")
        self.path, self.reason = path, reason


def require(valid, message):
    if not valid:
        raise HistoryCompositionError(message)


def named(value):
    return isinstance(value, str) and NAME.fullmatch(value)


def _unexpected(path, expected, value):
    return FieldValueError(path, f"expected {expected} ({type(value).__name__})")


@dataclass(frozen=True, kw_only=True)
class FieldType:
    nullable: bool = False

    kind = "field"
    _levels = 0  # how many containers nest here, this one included

    def __post_init__(self):
        require(type(self.nullable) is bool, "nullable must be a boolean")

    def check(self, value: Any, path: str) -> Any:
        """The normalized value; raises ``FieldValueError``."""
        if value is not None:
            return self._check(value, path)
        if not self.nullable:
            raise FieldValueError(path, "null is not allowed")

    def describe(self) -> dict[str, Any]:
        return {"type": self.kind, "nullable": self.nullable, **self._details()}

    def _details(self):
        return {}


def _declare_choices(field, kind, noun):
    object.__setattr__(field, "choices", tuple(field.choices))
    FieldType.__post_init__(field)
    require(all(type(choice) is kind for choice in field.choices), f"{type(field).__name__} choices must be {noun}")


def _chosen(field, value, path):
    if field.choices and value not in field.choices:
        raise FieldValueError(path, f"{field.kind} is not one of the declared choices")
    return value


@dataclass(frozen=True, kw_only=True)
class Text(FieldType):
    choices: tuple[str, ...] = ()
    max_length: int | None = None

    kind = "text"

    def __post_init__(self):
        _declare_choices(self, str, "strings")
        limit = self.max_length
        require(limit is None or type(limit) is int and limit > 0, "Text max_length must be a positive integer")

    def _check(self, value, path):
        if type(value) is not str:
            raise _unexpected(path, "text", value)
        try:
            value.encode()
        except UnicodeEncodeError:
            raise FieldValueError(path, "text is not valid Unicode") from None
        _chosen(self, value, path)
        if self.max_length is not None and len(value) > self.max_length:
            raise FieldValueError(path, "text exceeds its declared length")
        return value

    def _details(self):
        details = {"choices": list(self.choices)} if self.choices else {}
        return details if self.max_length is None else {**details, "max_length": self.max_length}


@dataclass(frozen=True, kw_only=True)
class Integer(FieldType):
    choices: tuple[int, ...] = ()

    kind = "integer"

    def __post_init__(self):
        _declare_choices(self, int, "integers")

    def _check(self, value, path):
        if type(value) is not int:
            raise _unexpected(path, "integer", value)
        return _chosen(self, value, path)

    def _details(self):
        return {"choices": list(self.choices)} if self.choices else {}


@dataclass(frozen=True, kw_only=True)
class Real(FieldType):
    kind = "real"

    def _check(self, value, path):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise _unexpected(path, "a finite number", value)
        return float(value)


@dataclass(frozen=True, kw_only=True)
class Boolean(FieldType):
    kind = "boolean"

    def _check(self, value, path):
        # SQLite stores a flag as 0 or 1.
        if type(value) not in (bool, int) or value not in (0, 1):
            raise _unexpected(path, "a boolean", value)
        return bool(value)


def _require_shallow(child):
    require(child._levels < MAXIMUM_LEVELS, "Structured schemas are limited to four levels")


@dataclass(frozen=True, kw_only=True)
class Obj(FieldType):
    """Has exactly these properties."""

    fields: Mapping[str, FieldType]

    kind = "object"

    def __post_init__(self):
        require(isinstance(self.fields, Mapping), "Object properties are a mapping of names to FieldType declarations")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        super().__post_init__()
        require(self.fields, "An object schema declares at least one property")
        for name, child in self.fields.items():
            require(NAME.fullmatch(name), "Object property names are lowercase identifiers")
            require(isinstance(child, FieldType), "Object properties are FieldType declarations")
            _require_shallow(child)

    @property
    def _levels(self):
        return 1 + max(child._levels for child in self.fields.values())

    def _check(self, value, path):
        if not isinstance(value, Mapping):
            raise _unexpected(path, "an object", value)
        for problem, names in (("undeclared", [str(name) for name in value if name not in self.fields]),
                               ("missing", [name for name in self.fields if name not in value])):
            if names:
                raise FieldValueError(path, f"{problem} properties: {', '.join(sorted(names)[:5])}")
        return {name: child.check(value[name], f"{path}.{name}") for name, child in self.fields.items()}

    def _details(self):
        return {"fields": {name: child.describe() for name, child in sorted(self.fields.items())}}


@dataclass(frozen=True, kw_only=True)
class Arr(FieldType):
    item: FieldType
    max_items: int

    kind = "array"

    def __post_init__(self):
        super().__post_init__()
        require(isinstance(self.item, FieldType), "An array declares its item type")
        require(type(self.max_items) is int and 1 <= self.max_items <= MAXIMUM_ITEMS,
                f"An array declares a bound of 1 to {MAXIMUM_ITEMS} items")
        _require_shallow(self.item)

    @property
    def _levels(self):
        return 1 + self.item._levels

    def _check(self, value, path):
        if not isinstance(value, (list, tuple)):
            raise _unexpected(path, "a list", value)
        if len(value) > self.max_items:
            raise FieldValueError(path, "list exceeds its declared bound")
        return [self.item.check(item, f"{path}[{index}]") for index, item in enumerate(value)]

    def _details(self):
        return {"item": self.item.describe(), "max_items": self.max_items}

from __future__ import annotations

from qorqut_operations.storage.locks import LockPaths

from qorqut.instance_paths import InstancePaths


def lock_paths(paths: InstancePaths) -> LockPaths:
    return LockPaths.under(paths.locks)


class FileTargetResolver:
    """Finds the registered root and relative path of a prepared file resource by its type, else by ``default``."""

    def __init__(self, default):
        if not callable(default):
            raise TypeError("A default file target resolver is required")
        self._default, self._by_type, self._sealed = default, {}, False

    def register(self, resource_type, resolver):
        if self._sealed:
            raise ValueError("File target resolvers are registered before the service starts")
        if resource_type in self._by_type:
            raise ValueError(f"File target resolver already registered: {resource_type}")
        if not callable(resolver):
            raise TypeError("A file target resolver must be callable")
        self._by_type[resource_type] = resolver
        return self

    def seal(self):
        self._sealed = True
        return self

    def __call__(self, resource):
        resolver = self._by_type.get(resource.resource_type, self._default)
        return resolver(resource)

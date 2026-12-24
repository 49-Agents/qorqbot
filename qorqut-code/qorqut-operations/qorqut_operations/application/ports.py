"""Injected authority and delivery boundaries; domain handlers stay synchronous.

Every port below is a typed seam the trusted host composes: the engine imports nothing from the host, and an
absent port fails closed (a protected mutation without a ``SignoffStager`` is unavailable)."""

from collections.abc import Sequence
from typing import Protocol

from qorqut_operations.contracts import ChangeSet, InvocationContext, InvocationOptions, OperationResult, PolicyDecision
from .registry import OperationDescriptor


class PolicyResolver(Protocol):
    def resolve(self, context: InvocationContext, operation: OperationDescriptor,
                targets: tuple, uow) -> PolicyDecision: ...


class SignoffStager(Protocol):
    """Stages one exact prepared change for owner review."""

    def stage(self, context: InvocationContext, operation: OperationDescriptor,
              change_set: ChangeSet, options: InvocationOptions, uow) -> OperationResult: ...


class FileExecutor(Protocol):
    def pending(self, context: InvocationContext, operation: OperationDescriptor,
                options: InvocationOptions, input_hash: str, uow, *, namespace: str | None = None) -> ChangeSet | None: ...

    def execute(self, application, context: InvocationContext, operation: OperationDescriptor,
                change_set: ChangeSet, options: InvocationOptions, input_hash: str) -> OperationResult: ...

    def recover_pending(self, application, *, limit: int = 50) -> Sequence: ...

    def recover_at_start(self, application) -> Sequence: ...



from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError

# refusals that mean "this caller may not read that now"
REFUSED = frozenset({"forbidden", "policy_denied", "not_found", "operation_unavailable", "validation_error",
                     "scope_required", "project_archived", "context_refresh_required", "invalid_principal"})


def admit_read(application, ctx, operation, arguments, uow):
    """Exactly the admission `Application.invoke` performs for a read, without running it; returns the context to use."""
    registry = application.registry
    descriptor, bound = registry.get(operation), registry.bind_arguments(operation, arguments)
    namespace = application.namespace(ctx, descriptor, bound)
    if namespace == "global":
        ctx = replace(ctx, project_id=None, review_project_id=None)
    if application.authorize(ctx, descriptor, (), uow, namespace=namespace, arguments=bound).mode != "allow":
        raise DomainError("policy_denied", "The read operation is not permitted")
    return ctx


def may_read(application, ctx, operation, arguments, uow) -> bool:
    try:
        admit_read(application, ctx, operation, arguments, uow)
        return True
    except DomainError as refusal:
        if refusal.code not in REFUSED:
            raise
        return False

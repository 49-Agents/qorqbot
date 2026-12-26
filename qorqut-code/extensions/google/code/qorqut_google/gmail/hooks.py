from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import DomainError, PolicyDecision

from qorqut.extensions import owner_sends_decision

from . import operations, program
from .outcome import gmail_outcome

# HTTP statuses; every code starts with google_ so that no other extension maps the same one.
STATUSES = {"google_account_mismatch": 409, "google_request_conflict": 409, "google_sender_identity_denied": 403,
            "google_reconnect_required": 409, "google_api_not_enabled": 409, "google_scope_missing": 409}


def sending_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    refused = owner_sends_decision(role_id)
    if refused is not None:
        return refused
    # The owner reviews the exact content even with an allow override.
    denied = overrides.get(name, defaults.get(name)) == "deny"
    return PolicyDecision("deny" if denied or scope != "global" else "signoff", "gmail_owner_approval")


class Gmail:
    def __init__(self, host):
        self.host = host
        self.runtime = self.operations = self.program = None

    def catalog_entries(self):
        return operations.catalog_entries()

    def catalog(self):
        return (CatalogContribution("google", entries=operations.catalog_entries()),)

    def global_capabilities(self):
        return (operations.CAPABILITY,)

    def policy_rules(self):
        return {name: sending_policy for name in operations.SENDING}

    def global_discovery_operations(self):
        return tuple(operations.SENDING)

    def private_signoffs(self):
        return {name: self.visible for name in operations.SENDING}

    def visible(self, context, uow):
        if context.principal_kind != "agent":
            return False
        return (context.principal_id == self.host.agent_id()
                or operations.CAPABILITY in getattr(context, "global_capabilities", ()))

    def signoff_outcomes(self):
        return {name: gmail_outcome for name in operations.SENDING}

    def operation_guidance(self):
        return {}

    def error_statuses(self):
        return dict(STATUSES)

    def register(self, runtime):
        self.runtime = runtime
        self.operations = operations.GmailOperations(runtime, self.host)
        self.operations.register(runtime.registry)
        self.program = program.register(runtime.programs, self.operations)
        runtime.application.gmail = self.operations  # the durable program rechecks authority through this

    def register_worker(self, reactivate=False):
        """Create the missing system workers; ``reactivate`` also re-enables this program's own disabled one."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", "Background programs are not installed")
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow, reactivate=(operations.PROGRAM,) if reactivate else ())

    def retire_worker(self):
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            return False
        with self.runtime.database.transaction() as uow:
            return authority.retire_worker(operations.PROGRAM, uow)

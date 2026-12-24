"""What the Gmail tools contribute to the ``google`` extension: one object, ``Gmail(host)``.

Each method returns what the matching ``qorqut.extensions.Extension`` hook returns (empty when there is nothing), so the
``google`` extension merges them into its own hooks, and calls ``register(runtime)`` from its ``install``. ``host`` is that
extension and offers three things:

* ``host.connection()`` -> the public connection record plus ``account_id`` (the engine's id of the Gmail account), or None
  while Gmail is not connected;
* ``host.engine()`` -> ``qorqut.mail_engine.client.Engine``;
* ``host.agent_id()`` -> the bound Global Ordubashy's id, or None.

Access: the ``manage_gmail`` capability on a profile (the bound Ordubashy gets it when set-up finishes; any other agent only
by the owner's grant) plus the same account authority check the Fastmail tools make. Until the capability is on some profile
the tools are not offered to anyone, so their descriptions are in no agent's start.
"""

from __future__ import annotations

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import PolicyDecision

from qorqut.extensions import owner_sends_decision

from . import operations, program
from .outcome import gmail_outcome

OWNER = "google"      # the one catalog owner of the ``google`` extension; two contributions with one owner are refused
# Stable HTTP statuses for this extension's own refusals. Every code starts with ``google_``, as the contract asks of the codes of
# an extension: the host refuses two selected extensions that map the same code, and the Fastmail extension (which may be
# selected beside this one) maps its own.
STATUSES = {"google_account_mismatch": 409, "google_request_conflict": 409, "google_sender_identity_denied": 403,
            "google_reconnect_required": 409, "google_api_not_enabled": 409, "google_scope_missing": 409}


def sending_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # A mail in the owner's name is the coordinator's alone to propose: a worker sends him the request.
    refused = owner_sends_decision(role_id)
    if refused is not None:
        return refused
    # Exact-content owner review remains mandatory even with an allow override.
    denied = overrides.get(name, defaults.get(name)) == "deny"
    return PolicyDecision("deny" if denied or scope != "global" else "signoff", "gmail_owner_approval")


class Gmail:
    def __init__(self, host):
        self.host = host
        self.runtime = self.operations = self.program = None

    # -- declarations ----------------------------------------------------------------------------------------------
    def catalog_entries(self):
        """The operation metadata alone, for an extension that builds its single catalog contribution itself."""
        return operations.catalog_entries()

    def catalog(self):
        return (CatalogContribution(OWNER, entries=operations.catalog_entries()),)

    def global_capabilities(self):
        return (operations.CAPABILITY,)

    def policy_rules(self):
        return {name: sending_policy for name in operations.SENDING}

    def global_discovery_operations(self):
        return tuple(operations.SENDING)

    def private_signoffs(self):
        """A held mail carries its full text: besides the owner, only the bound Ordubashy and an agent holding the
        capability (who may have proposed it) can read it. Never grants ordinary Signoff access; it only narrows."""
        return {name: self.visible for name in operations.SENDING}

    def visible(self, context, uow):
        if context.principal_kind != "agent" or getattr(context, "delegation_assignment_id", None) is not None:
            return False
        return (context.principal_id == self.host.agent_id()
                or operations.CAPABILITY in getattr(context, "global_capabilities", ()))

    def signoff_outcomes(self):
        return {name: gmail_outcome for name in operations.SENDING}

    def operation_guidance(self):
        return {}      # everything an agent needs is in the tool descriptions: existing installations get no new seed text

    def error_statuses(self):
        return dict(STATUSES)

    # -- runtime wiring --------------------------------------------------------------------------------------------
    def register(self, runtime):
        """Called from the ``google`` extension's ``install``: registers the operations and the one durable program on the
        still-open registries. No worker starts here."""
        self.runtime = runtime
        self.operations = operations.GmailOperations(runtime, self.host)
        self.operations.register(runtime.registry)
        self.program = program.register(runtime.programs, self.operations)
        runtime.application.gmail = self.operations      # the durable program rechecks authority through this

    def register_worker(self, reactivate=False):
        """The maintenance step of a new program: create the missing system workers, and never reactivate a disabled one,
        except with ``reactivate``, which makes this program's own inactive worker active again (Google was connected again
        after a disconnect set it inactive). Set-up calls it when Google is connected: an existing installation has no worker
        for ``gmail.account_mutation`` until then, and without it no change can be proposed (the tools say so with one fixed
        message)."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            from qorqut_operations.contracts import DomainError
            raise DomainError("operation_unavailable", "Background programs are not installed")
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow, reactivate=(operations.PROGRAM,) if reactivate else ())

    def retire_worker(self):
        """Set this program's worker inactive: Google was disconnected, so nothing is proposed or run for it until it is
        connected again. The worker's principal stays, as the jobs it ran refer to it. A program with no worker is left alone."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            return False
        with self.runtime.database.transaction() as uow:
            return authority.retire_worker(operations.PROGRAM, uow)

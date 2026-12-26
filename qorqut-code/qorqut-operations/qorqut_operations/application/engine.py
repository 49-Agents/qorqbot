"""One authenticated invocation path for adapters, workers, and prepared approvals."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
import json

from qorqut_operations.contracts import (ChangeSet, DomainError, InvocationContext, InvocationOptions,
    OperationResult, PolicyDecision, canonical_hash, plain, utc_now)
from qorqut_operations.errors import NotInEffect
from qorqut_operations.global_agents import effective_project_ids, global_profile
from qorqut_operations.local_time import shown
from qorqut_operations.project_lifecycle import is_archived_project, is_installation_owner, owner_may_act
from qorqut_operations.records import public_inputs, receipt_ids
from qorqut_operations.storage.directory_layout import ACTION as DIRECTORY_ACTION
from qorqut_operations.storage.receipts import ApplyReceipts, IdempotencyReceipts, file_application_id
from qorqut_operations.authority import AuthorityGate, AuthorityLedger, worker_claim
from .plans import held_until, on_current_records
from .registry import OperationRegistry
from .review import ReviewScopeException, review_scope


RULES_CHANGED = "The rules for this action changed after it was prepared"


@dataclass(frozen=True)
class ApprovalBinding:
    signoff_id: str
    payload_hash: str


class Application:
    def __init__(self, database, registry: OperationRegistry, *, policy=None, signoffs=None,
                 context_resolver=None, file_executor=None, writer_admission=None,
                 review_exceptions=(), authority_adapters=()):
        self.database, self.registry = database, registry
        self.authority = AuthorityGate(database, authority_adapters)
        self.policy, self.signoffs = policy, signoffs
        self.context_resolver, self.file_executor = context_resolver, file_executor
        self.writer_admission = writer_admission
        self.review_exceptions = tuple(review_exceptions)
        if any(type(exception) is not ReviewScopeException for exception in self.review_exceptions):
            raise TypeError("Review exceptions are typed contributions made by trusted assembly code")
        self._target_resolvers = {}

    def register_target_resolver(self, resource_type, resolver):
        if resource_type in self._target_resolvers:
            raise ValueError(f"Target resolver already registered: {resource_type}")
        self._target_resolvers[resource_type] = resolver

    @staticmethod
    def result(context, value):
        metadata = dict(request_id=context.request_id, configuration_revision=context.configuration_revision,
                        context_refresh_required=context.context_refresh_required)
        if isinstance(value, OperationResult):
            return replace(value, **metadata)
        return OperationResult(status="ok", data=value, **metadata)

    def _with_receipt_id(self, connection, context, namespace, descriptor, key, result):
        """The ``ok`` answer of a proof write with its receipt ID, once it has one to show."""
        if result.status != "ok" or not receipt_ids.is_proof(self.registry, descriptor.name):
            return result
        applied = file_application_id(context.principal_id, namespace, descriptor.name, key)
        if connection.execute("SELECT 1 FROM apply_receipts WHERE id=?", (applied,)).fetchone() is None:
            applied = receipt_ids.direct_target(context.principal_id, namespace, descriptor.name, key)
        return replace(result, receipt_id=receipt_ids.shown_receipt_id(connection, self.registry, applied))

    def _file_answer(self, context, namespace, descriptor, key, result):
        if not receipt_ids.is_proof(self.registry, descriptor.name):
            return self.result(context, result)
        with self.database.read() as uow:
            return self._with_receipt_id(uow.connection, context, namespace, descriptor, key, self.result(context, result))

    def invoke(self, context: InvocationContext, operation_name: str, arguments=None, options=None):
        """Return the same typed envelope on success, denial, validation, or conflict."""
        try:
            with self.database.observe(operation_name, getattr(context, 'request_id', None), job_id=getattr(context, 'job_id', None)):
                return self.invoke_or_raise(context, operation_name, arguments, options)
        except DomainError as exc:
            result = OperationResult.failure(exc)
            return (self.result(context, result) if isinstance(context, InvocationContext) else result)

    def current_context(self, context, uow):
        current = self.context_resolver(context, uow) if self.context_resolver else context
        if not isinstance(current, InvocationContext) or current.principal_id != context.principal_id:
            raise DomainError("invalid_principal", "Context refresh cannot replace the authenticated principal")
        if current.source != context.source or current.request_id != context.request_id:
            raise DomainError("invalid_principal", "Context refresh cannot replace transport provenance")
        if current.owner_session_project_id != context.owner_session_project_id:
            raise DomainError("invalid_principal", "Context refresh cannot replace owner-session provenance")
        if (current.owner_session_project_id is not None
                and (current.owner_session_project_id not in current.allowed_project_ids
                     or current.project_id not in (None, current.owner_session_project_id))):
            raise DomainError("invalid_principal", "Owner-session provenance is outside its bound project")
        if (current.inbox_session_id, current.inbox_generation) != (context.inbox_session_id, context.inbox_generation):
            current = replace(current, inbox_session_id=context.inbox_session_id, inbox_generation=context.inbox_generation)
        actor = uow.repository("principals").get(current.principal_id)
        if actor is None or not actor["active"] or actor["kind"] != current.principal_kind:
            raise DomainError("invalid_principal", "Principal is missing or inactive")
        if current.principal_kind == "agent":
            profile = uow.connection.execute("SELECT status, revision FROM agent_profiles WHERE agent_id = ?",
                                             (current.principal_id,)).fetchone()
            # A host may recognize a narrowly scoped principal which deliberately has no agent registration.
            agent_resolver = getattr(self.policy, 'agent_resolver', None)
            profileless = getattr(agent_resolver, 'validate_profileless_agent', None)
            if profile is None and callable(profileless) and profileless(current, uow):
                uow.actor_id = current.principal_id
                return current.select_project(current.project_id)
            if profile is None or profile["status"] != "active":
                raise DomainError("inactive_agent", "Agent profile is missing or inactive")
            found = global_profile(uow.connection, current.principal_id)
            # Only current supported globals act; an unsupported-role, inactive or malformed profile is
            # history, never an executable registration.
            if found is None:
                raise DomainError("forbidden", "Only active global agents may invoke operations")
            scope = found["profile"]["scope"]
            if profile["revision"] != current.profile_revision:
                raise DomainError("context_refresh_required", "Agent configuration changed", retryable=True,
                                  current_revision=profile["revision"])
            # A global agent's project access is the active directory in this transaction.
            if not current.allowed_project_ids <= effective_project_ids(uow.connection, current.principal_id):
                raise DomainError("forbidden", "Invocation scope is not granted by the current profile")
            if not current.global_capabilities <= set(scope.get("global_capabilities", ())):
                raise DomainError("forbidden", "Invocation global capabilities are not granted by the current profile")
        uow.actor_id = current.principal_id
        return current.select_project(current.project_id)

    @staticmethod
    def _options_context(context, options):
        current = context.select_project(options.project_id)
        review = options.review_project_id or current.review_project_id or current.project_id
        if review is not None and review not in current.allowed_project_ids:
            raise DomainError("forbidden", "Review project is outside the principal's scope")
        return replace(current, review_project_id=review)

    @staticmethod
    def _input_hash(descriptor, arguments, options, project_id, review_project_id):
        given = {**plain(options), "project_id": project_id, "review_project_id": review_project_id, "idempotency_key": None}
        del given["reason"]            # said beside the call: the same call with other words is still the same call
        if options.not_before is None:
            del given["not_before"]    # receipts written before there was a send time still match
        if options.about_tasks is None:
            del given["about_tasks"]
        return canonical_hash({"operation": descriptor.name, "version": descriptor.version,
            "arguments": arguments, "options": given})

    @staticmethod
    def _explained(descriptor, plan, reason):
        """The card's preview with the reason of the call: the operation's own ``rationale`` or ``reason`` argument, else the
        ``reason`` every tool call can carry. The owner decides on the card alone, so a tool call that gives none is refused."""
        own = plan.arguments.get("reason")
        said = plan.preview.get("rationale") or (own if isinstance(own, str) else reason)
        if said and said.strip():
            return {**plain(plan.preview), "rationale": said.strip()}
        if reason is not None:
            name = "rationale" if "rationale" in descriptor.input_schema.get("properties", {}) else "reason"
            raise DomainError("validation_error", f"The owner decides this call on a card. Give {name}: one or two sentences "
                              "on why now and what it answers")
        return plan.preview

    def _locate(self, context, descriptor, arguments, options, uow):
        """A call that selects no project runs where the record it names is, exactly as if it had selected it.

        For every caller source except an internal worker (workers and jobs run in the namespaces stored with their work)
        and for a descriptor with ``locate_scope``. The hook looks the record
        up within the caller's current reach (this transaction's refreshed context) and
        returns the owning namespace it found, or ``None`` to keep the caller's selection. A found project becomes
        ``options.project_id`` here, before namespace resolution, authorization, policy, the idempotency key and input
        hash, and plan preparation, so the call is the explicit one in every respect: a staged plan carries that
        namespace and its approval rebuilds the proposer from it, never from this lookup. A mutation replayed with an
        idempotency key whose receipt binds this exact input in another reachable namespace (the record moved since) is
        sent back to that receipt rather than run again. A hook never replaces a project the caller selected.

        An operation that takes its Global selection from an argument (the Signoff tools' ``scope``) has no project to
        select for a record found in Global, so its hook states that scope in the arguments it returns, with namespace
        ``global``. Those arguments are then the call's own for namespace resolution, the input hash and the plan, so it
        is the explicit ``scope=global`` call in every respect too.

        First, for every caller source, a descriptor with ``complete_references`` has the project written into each record
        reference of the arguments that names none; those arguments are the call's own from here on."""
        if descriptor.complete_references is not None:
            # A record reference that names no project gets the project that holds the record (``records/references.py``).
            completed = descriptor.complete_references(self, context, arguments, uow)
            if completed is not arguments:
                arguments = plain(completed)
        if descriptor.locate_scope is None or context.source == "worker":
            return context, arguments, options
        attach = getattr(descriptor.locate_scope, "attach", None)
        if attach is not None:
            attach(self)
        arguments, namespace = descriptor.locate_scope(context, arguments, uow)
        arguments = plain(arguments)
        if namespace is None:
            return context, arguments, options
        if context.project_id is not None:
            raise DomainError("invalid_plan", "A located record cannot replace the selected project")
        if descriptor.effect_kind != "read" and options.idempotency_key is not None:
            namespace = self._receipt_namespace(context, descriptor, arguments, options, uow) or namespace
        if namespace.startswith("project:"):
            options = replace(options, project_id=namespace.removeprefix("project:"))
            context = self._options_context(context, options)
        elif namespace != "global":
            raise DomainError("invalid_plan", "Unknown located namespace")
        return context, arguments, options

    def _receipt_namespace(self, context, descriptor, arguments, options, uow):
        """The reachable namespace whose saved receipt for this key and operation was made from exactly this input."""
        candidates = ["global", *("project:" + project for project in sorted(context.allowed_project_ids))]
        rows = uow.connection.execute(
            "SELECT target_namespace, input_hash FROM idempotency_receipts WHERE principal_id=? AND operation_name=? "
            f"AND idempotency_key=? AND target_namespace IN ({','.join('?' * len(candidates))}) ORDER BY target_namespace",
            (context.principal_id, descriptor.name, options.idempotency_key, *candidates)).fetchall()
        for row in rows:
            project = row["target_namespace"].removeprefix("project:") if row["target_namespace"] != "global" else None
            if self._input_hash(descriptor, arguments, replace(options, project_id=project),
                                project, project) == row["input_hash"]:
                return row["target_namespace"]
        return None

    def namespace(self, context, descriptor, arguments):
        if descriptor.resolve_namespace:
            namespace = descriptor.resolve_namespace(context, arguments)
        elif descriptor.scope_kinds == {"global"}:
            namespace = "global"
        elif context.project_id and "project" in descriptor.scope_kinds:
            namespace = "project:" + context.project_id
        elif "agent_workspace" in descriptor.scope_kinds and context.agent_id:
            namespace = "agent:" + context.agent_id
        else:
            raise DomainError("scope_required", "Operation requires a selected project")
        if namespace == "global":
            if "global" not in descriptor.scope_kinds or not descriptor.global_capability:
                raise DomainError("forbidden", "Operation has no registered global capability")
            if descriptor.global_capability_selected(context.global_capabilities) is None:
                raise DomainError("forbidden", "Global capability is not granted")
        elif namespace.startswith("project:"):
            if "project" not in descriptor.scope_kinds:
                raise DomainError("forbidden", "Operation target differs from the selected project")
            if context.project_id:
                if namespace != "project:" + context.project_id:
                    raise DomainError("forbidden", "Operation target differs from the selected project")
            elif not (descriptor.resolve_namespace and namespace.removeprefix("project:") in context.allowed_project_ids):
                raise DomainError("scope_required", "Operation requires a selected project")
        elif namespace.startswith("agent:"):
            if "agent_workspace" not in descriptor.scope_kinds or namespace != "agent:" + (context.agent_id or ""):
                raise DomainError("forbidden", "Agent workspace is outside the principal's scope")
        else:
            raise DomainError("invalid_plan", "Unknown target namespace")
        return namespace

    def authorize(self, context, descriptor, targets, uow, *, namespace=None, arguments=None):
        owner_session_route = (context.owner_session_project_id is not None
                               and getattr(descriptor, "owner_session", False))
        if owner_session_route and context.project_id != context.owner_session_project_id:
            raise DomainError("forbidden", "Owner-only route is outside the owner-session project")
        if context.source not in descriptor.exposure and not owner_session_route:
            raise DomainError("forbidden", "Operation is not exposed to this caller")
        if descriptor.owner_only:
            installation = uow.repository("installation").get("service") if namespace == "global" else None
            global_owner = bool(installation and installation["owner_principal_id"] == context.principal_id)
            if context.principal_kind != "human" or not (global_owner or owner_may_act(uow.connection, context.principal_id, context.project_id)):
                raise DomainError("forbidden", "This operation requires the owning human")
            return PolicyDecision("allow", "owner")
        if context.project_id and context.principal_kind == "human":
            if not owner_may_act(uow.connection, context.principal_id, context.project_id):
                raise DomainError("forbidden", "Principal may not act in this project")
        if descriptor.plugin_requirement and context.principal_kind == "agent" and namespace != "global":
            if descriptor.plugin_requirement not in {ref.id for ref in context.enabled_plugin_refs}:
                raise NotInEffect("forbidden", "Required plugin is not enabled")
        if self.policy is None:
            raise DomainError("policy_denied", "No authority policy is installed")
        effective = (descriptor.project_policy
                     if namespace not in (None, "global") and descriptor.global_capability else descriptor)
        decision = self.policy.resolve(context, effective, tuple(targets), uow)
        if not isinstance(decision, PolicyDecision):
            raise DomainError("invalid_policy", "Policy resolver returned an invalid decision")
        if decision.mode == "deny":
            # A rule may say what the caller should do instead (``binding["refusal"]``); it grants nothing.
            refusal = decision.binding.get("refusal")
            kind = NotInEffect if decision.provenance in ("not_in_effect", "plugin_unavailable") else DomainError
            raise kind("policy_denied", refusal if isinstance(refusal, str) and refusal
                       else "Operation is denied by the active policy")
        if decision.mode == "signoff" and not descriptor.supports_signoff:
            raise DomainError("invalid_policy", "Operation cannot stage its exact effects")
        # Also covers composed effects and trusted transport bridges that authorize before their own dispatch.
        self.authority.guard(context, descriptor, uow)
        return decision

    @staticmethod
    def ensure_writes_open(uow):
        state = uow.repository("maintenance_state").get("service")
        if state and state["state"] != "open":
            raise DomainError("maintenance", state["message"] or "Writes are unavailable during maintenance", retryable=True)

    @staticmethod
    def _validate_replay(context, descriptor, arguments, replay, uow):
        """Saved receipts keep exact-once behaviour but never outlive the authority they were issued under."""
        if descriptor.replay_validator is not None and replay.status != "error":
            descriptor.replay_validator(context, arguments, replay, uow)

    def current_decisions(self, context, plan, uow):
        """Current policy decisions for a stored plan's operation and composed effects, without target checks."""
        return self._decisions(context, self.registry.get(plan.operation_name), plan.expected_targets, plan.changes, uow,
                               namespace=plan.target_namespace)

    def _decisions(self, context, descriptor, targets, changes, uow, *, namespace=None):
        names = {descriptor.name, *descriptor.derived_effects}
        names.update(change.operation_name for change in changes if change.operation_name)
        decisions = {}
        for name in sorted(names):
            effect = self.registry.get(name)
            if namespace == "global" and effect.global_capability and effect.global_capability not in context.global_capabilities:
                raise DomainError("forbidden", "Composed effect requires an ungranted global capability")
            decisions[effect.name] = self.authorize(context, effect, targets, uow, namespace=namespace)
        return decisions

    # Stored for the record, never compared: a revision counter or artifact version
    # moves whenever anything about a profile, role or plugin is rewritten, and an
    # installation republishes roles many times a day.  Comparing them invalidated
    # every proposal the owner had not yet reached, for reasons unrelated to the
    # change under review.  What authority actually granted is compared: the mode,
    # and the rest of each decision's binding.  Provenance names the code branch
    # that granted the mode, so renaming one must not strand stored proposals.
    @staticmethod
    def _authority_facts(binding):
        binding = plain(binding)
        if not isinstance(binding, dict):
            return binding
        binding.pop("profile_revision", None)
        binding.pop("policy_revision", None)
        operations = binding.get("operations")
        for entry in operations.values() if isinstance(operations, dict) else ():
            if not isinstance(entry, dict):
                continue
            entry.pop("provenance", None)
            inner = entry.get("binding")
            if isinstance(inner, dict):
                inner.pop("profile_revision", None)
                role = inner.get("role")
                if isinstance(role, dict) and "id" in role:
                    inner["role"] = {"id": role["id"]}
        return binding

    # A rule that no longer asks the owner took nothing from what he approves, so an operation prepared for his approval
    # still matches when it is allowed now. The other way round it does not.
    @classmethod
    def _binding_matches(cls, current, prepared):
        if canonical_hash(current) == canonical_hash(prepared):
            return True
        current, prepared = cls._authority_facts(current), cls._authority_facts(prepared)
        asked = prepared.get("operations") if isinstance(prepared, dict) else None
        for name, entry in ((current.get("operations") or {}) if asked and isinstance(current, dict) else {}).items():
            if entry.get("mode") == "allow" and (asked.get(name) or {}).get("mode") == "signoff":
                entry["mode"] = "signoff"
        return canonical_hash(current) == canonical_hash(prepared)

    @staticmethod
    def _binding(context, decisions):
        return {**({"job_id": context.job_id} if context.job_id is not None else {}),
                "profile_revision": context.profile_revision, "policy_revision": context.policy_revision,
                "operations": {name: {"mode": decision.mode, "provenance": decision.provenance,
                                      "binding": plain(decision.binding)} for name, decision in decisions.items()}}

    @staticmethod
    def _owner_keeps(context, resource, uow, descriptor) -> bool:
        """Only for an operation that declares ``owner_reaches_archived``: the installation owner may name a record of an ARCHIVED
        project (to keep or release it). Archived projects stay out of every other operation's reach."""
        return (descriptor is not None and descriptor.owner_reaches_archived
                and uow is not None and context.principal_kind == "human" and resource.project_id is not None
                and is_installation_owner(uow.connection, context.principal_id)
                and is_archived_project(uow.connection, resource.project_id))

    def _scope_plan(self, context, plan, uow=None, descriptor=None):
        references = {target.resource for target in plan.expected_targets}
        written = {change.resource for change in plan.changes}
        if len(references) != len(plan.expected_targets):
            raise DomainError("invalid_plan", "Prepared targets must be unique")
        for change in plan.changes:
            if change.resource not in references:
                raise DomainError("invalid_plan", "Every effect must have an expected target")
        tables = self.database.assembly.tables
        file_resources = [change.resource for change in plan.changes if change.kind == "file"]
        if len(set(file_resources)) != len(file_resources):
            raise DomainError("invalid_plan", "A file can have only one exact prepared effect")
        for resource in references:
            if resource.project_id is not None:
                if ((not self._owner_keeps(context, resource, uow, descriptor) and resource.project_id not in context.allowed_project_ids)
                        or (resource in written and plan.target_namespace != "global"
                            and resource.project_id != context.project_id)):
                    raise DomainError("forbidden", "Prepared target is outside the selected project")
                if resource.namespace not in (None, "project:" + resource.project_id, resource.project_id):
                    raise DomainError("invalid_plan", "Conflicting resource namespace")
            elif resource.namespace == "global":
                if resource in written and plan.target_namespace != "global":
                    raise DomainError("forbidden", "Project operations cannot mutate global resources")
            elif resource.namespace == "ecosystem" and (plan.target_namespace == "global" or resource not in written):
                pass  # A project plan may pin, never write, an ecosystem record such as a global assignee's profile.
            elif resource.namespace and resource.namespace != plan.target_namespace:
                raise DomainError("forbidden", "Prepared resource namespace differs from operation scope")
            elif resource.resource_type in tables and tables[resource.resource_type].scope_column:
                if plan.target_namespace.startswith("project:"):
                    raise DomainError("invalid_plan", "Project resource references require an explicit project ID")

    def _review_scope(self, context, plan):
        return review_scope(context, plan, self.review_exceptions)

    def resolve_target(self, context, resource, uow):
        custom = self._target_resolvers.get(resource.resource_type)
        if custom:
            row = custom(context, resource, uow)
            return dict(row) if row is not None else None
        tables = self.database.assembly.tables
        if resource.resource_type not in tables:
            raise NotInEffect("invalid_plan", "Prepared resource type has no registered resolver")
        spec = tables[resource.resource_type]
        repository = uow.repository(resource.resource_type, project_id=resource.project_id)
        keys = tuple(key for key in spec.keys if key != spec.scope_column)
        if len(keys) == 1:
            return repository.get(resource.resource_id)
        try:
            key = json.loads(resource.resource_id)
        except (ValueError, TypeError) as exc:
            raise DomainError("invalid_plan", "Composite resource references require a canonical JSON key") from exc
        if not isinstance(key, dict) or set(key) != set(keys):
            raise DomainError("invalid_plan", "Invalid composite resource key")
        return repository.get(key)

    def _rederived_targets(self, plan):
        """Targets whose revision must not be compared because the operation re-derives them.

        A profile, principal or membership row that an operation merely read while
        deciding advances with every unrelated rewrite, and an installation
        republishes and re-adopts roles many times a day.  Where the operation
        re-checks those same facts from current state at approval, comparing the
        counter adds nothing and strands proposals the owner has not yet reached.
        Only the rows the plan does not write, and only where the operation says so.
        """
        declared = self.registry.get(plan.operation_name).rederived_basis
        if not declared:
            return frozenset()
        written = {change.resource for change in plan.changes}
        return {target.resource for target in plan.expected_targets
                if target.resource.resource_type in declared and target.resource not in written}

    def _directory_applier(self):
        applier = getattr(self.file_executor, "file_applier", None) or getattr(self.signoffs, "file_applier", None)
        if applier is None or not hasattr(applier, "verify_directory"):
            raise DomainError("operation_unavailable", "Directory effects need the installed file applier")
        return applier

    def check_targets(self, context, plan, uow, *, receipt_id=None, allow_unverified_files=False):
        """Hold the plan to the state it was prepared on. Returns the plan to apply: the same effects on the current records
        (see ``on_current_records``)."""
        files_verified = set()
        recovering_files = {}
        if allow_unverified_files and not receipt_id:
            raise DomainError("invalid_plan", "File recovery requires an exact durable application receipt")
        if receipt_id:
            receipt = ApplyReceipts(uow).get(receipt_id)
            if receipt["payload_hash"] != plan.payload_hash or receipt["change_set"] != plan.canonical:
                raise DomainError("invalid_plan", "Application receipt does not bind this change set")
            for change in plan.changes:
                if change.kind == "file":
                    progress = receipt["progress_json"].get(ApplyReceipts.progress_key(change.resource), {})
                    if not progress.get("verified") or progress.get("after_hash") != change.values.get("after_hash"):
                        if not allow_unverified_files:
                            raise DomainError("apply_incomplete", "Prepared file effects are not verified")
                        recovering_files[change.resource] = change.values
                    else:
                        files_verified.add(change.resource)
                        if change.action == DIRECTORY_ACTION:
                            # A directory is re-proven from its recorded identity each time it is relied on, never from its hash.
                            self._directory_applier().verify_directory(change, progress)
        rederived, moved = self._rederived_targets(plan), {}
        tables = self.database.assembly.tables
        for target in plan.expected_targets:
            claim = uow.repository("resource_claims").get(ApplyReceipts.resource_key(plan, target.resource))
            if claim and claim["apply_id"] != receipt_id:
                raise DomainError("busy", "Resource has an unfinished application", retryable=True)
            current = self.resolve_target(context, target.resource, uow)
            revision_key = (tables[target.resource.resource_type].revision_column
                            if target.resource.resource_type in tables else "revision")
            revision = current.get(revision_key) if current and revision_key else None
            if target.resource in recovering_files:
                values = recovering_files[target.resource]
                actual = current.get("content_hash") if current else None
                actual = actual.removeprefix("sha256:") if actual is not None else None
                if actual not in (values.get("before_hash"), values.get("after_hash")):
                    raise DomainError("revision_conflict", "Recoverable file target has unexpected content", current_revision=revision)
            elif target.resource not in files_verified:
                if (current is not None) != target.exists:
                    raise DomainError("revision_conflict", "Prepared target existence changed", current_revision=revision)
                if target.content_hash is not None:
                    actual_hash = current.get("content_hash") if current else None
                    if actual_hash is None or actual_hash.removeprefix("sha256:") != target.content_hash.removeprefix("sha256:"):
                        raise DomainError("revision_conflict", "Prepared target content changed", current_revision=revision)
            if (target.revision is not None and revision != target.revision
                    and target.resource not in rederived):
                moved[target.resource] = current
        if not moved:
            return plan
        # What was already done outside for this exact plan, or written to a file, belongs to the records as they were.
        descriptor = self.registry.get(plan.operation_name)
        fixed = descriptor.external or descriptor.deliver or any(change.kind == "file" for change in plan.changes)
        return on_current_records(plan, moved, fixed=bool(fixed))

    @staticmethod
    def _check_approval(plan, approval, uow):
        if not isinstance(approval, ApprovalBinding) or approval.payload_hash != plan.payload_hash:
            raise DomainError("approval_required", "Exact owner approval is required")
        row = uow.repository("signoffs", project_id=plan.review_project_id).get(approval.signoff_id)
        if (row is None or row["state"] != "approved" or row["payload_hash"] != plan.payload_hash
                or row["change_set"] != plan.canonical or row["proposer_principal_id"] != plan.principal_id):
            raise DomainError("approval_required", "No active approval binds this exact prepared change")

    def validate_prepared(self, context, plan, uow, *, approval=None, receipt_id=None, allow_unverified_files=False,
                          require_approval=True):
        """Revalidate stored authority and targets without executing a domain handler."""
        self.ensure_writes_open(uow)
        return self._validated(context, plan, uow, approval=approval, receipt_id=receipt_id,
                               allow_unverified_files=allow_unverified_files, require_approval=require_approval)[:2]

    def refusal(self, context, plan, uow):
        """The refusal that the owner's approval of this stored plan would meet now, or None. The operation's own check is
        left out unless it is a ``local_check``: it may ask a provider."""
        actor = uow.actor_id
        try:
            self._validated(context, plan, uow, approval=None, receipt_id=None, require_approval=False, own_check=False)
        except DomainError as error:
            return error
        finally:
            uow.actor_id = actor
        return None

    def _validated(self, context, plan, uow, *, approval, receipt_id, allow_unverified_files=False, require_approval=True,
                   own_check=True):
        """The validated context and descriptor, and the plan to apply (see ``check_targets``)."""
        context = self.current_context(context, uow)
        descriptor = self.registry.get(plan.operation_name)
        if (plan.principal_id != context.principal_id or descriptor.version != plan.operation_version
                or self.namespace(context, descriptor, plan.arguments) != plan.target_namespace):
            raise DomainError("invalid_plan", "Prepared change is not bound to this caller and operation version")
        self._scope_plan(context, plan, uow, descriptor)
        if plan.encoding_version == 2 and plan.review_scope != self._review_scope(context, plan):
            raise DomainError("invalid_plan", "Prepared review destination differs from target ownership")
        descriptor.validate(plan.arguments)
        self.authority.guard(context, descriptor, uow, plan=plan)
        if self.policy is not None and hasattr(self.policy, "validate_plan"):
            self.policy.validate_plan(context, descriptor, plan, uow)
        decisions = self._decisions(context, descriptor, plan.expected_targets, plan.changes, uow, namespace=plan.target_namespace)
        binding = self.authority.check_proposal(context, descriptor, plan, uow)
        if not self._binding_matches(self._binding(context, decisions), binding):
            raise DomainError("revision_conflict", RULES_CHANGED)
        if require_approval and (descriptor.signoff_category == "platform_action"
                or any(decision.mode == "signoff" for decision in decisions.values())
                or self.authority.needs_owner_signoff(context, descriptor, uow)):
            self._check_approval(plan, approval, uow)
        if require_approval and any(change.kind == "file" for change in plan.changes) and not receipt_id:
            raise DomainError("apply_incomplete", "File effects require a verified durable application receipt")
        current = self.check_targets(context, plan, uow, receipt_id=receipt_id, allow_unverified_files=allow_unverified_files)
        if descriptor.validate_targets and (own_check or descriptor.local_check):
            descriptor.validate_targets(context, current, uow)
        return context, descriptor, current

    def apply_prepared(self, context, plan, uow, *, approval=None, receipt_id=None, _writes_checked=False):
        """Finalize only exact validated effects inside the caller's short transaction.

        ``_writes_checked`` is for this engine alone: its own write unit has already read the maintenance state and
        written nothing since, so reading it again in the same unit could not answer differently."""
        # This transaction already owns SQLite's write lock. The outer invocation
        # or file executor takes recovery admission before opening it; taking a
        # filesystem lock here would invert recovery's lock order.
        uow.require_write()
        if not _writes_checked:
            self.ensure_writes_open(uow)
        context, descriptor, current = self._validated(context, plan, uow, approval=approval, receipt_id=receipt_id)
        effect_id = self.authority.admit_plan(context, descriptor, plan, uow,
            signoff_id=approval.signoff_id if isinstance(approval, ApprovalBinding) else None)
        result = self.result(context, descriptor.apply(context, current, uow))
        if result.status in ("error", "signoff_required"):
            raise DomainError("invalid_result", "An apply handler must complete or enqueue its exact prepared effects")
        result = descriptor.validate_output(result)
        if effect_id is not None:
            AuthorityLedger.finish(uow, effect_id, claim=worker_claim(context), state="succeeded",
                                   receipt={"kind": "transaction_committed", "operation": descriptor.name,
                                            "apply_receipt_id": receipt_id, "payload_hash": plan.payload_hash})
        voided = self.signoffs.void_outdated_by(plan, uow) if self.signoffs is not None else ()
        return replace(result, warnings=(*result.warnings, *voided)) if voided else result

    def invoke_or_raise(self, context, operation_name, arguments=None, options=None):
        """Run mutations under the installed recovery admission gate."""
        descriptor = self.registry.get(operation_name)
        admission = (self.writer_admission.writer()
                     if descriptor.effect_kind != "read" and self.writer_admission is not None
                     else nullcontext())
        with admission:
            for left in range(descriptor.server_retries, -1, -1):
                try:
                    result = self._invoke_or_raise(context, operation_name, arguments, options)
                    break
                except DomainError as error:
                    if not descriptor.server_retries or error.code not in {"busy", "revision_conflict"}:
                        raise
                    if not left:
                        error.retryable = True
                        raise
            return descriptor.project_result(result) if descriptor.project_result else result

    def _invoke_or_raise(self, context, operation_name, arguments=None, options=None):
        if not isinstance(context, InvocationContext):
            raise DomainError("invalid_principal", "An authenticated invocation context is required")
        options = options if isinstance(options, InvocationOptions) else InvocationOptions.from_mapping(options)
        descriptor = self.registry.get(operation_name)
        if descriptor.transport_only:
            raise DomainError("operation_unavailable", "This tool requires its authenticated MCP dispatcher")
        if options.not_before is not None and not descriptor.sends:
            raise DomainError("validation_error", "not_before is only for tools that send a message or an email")
        outside = None
        with self.database.read() as uow:
            # A public name the caller typed is translated to the internal id it names before the arguments validate, so
            # the operation, the plan and the idempotency hash all see the internal id (see ``records.public_inputs``).
            # The operation's own reference declarations say which bare ids name a record of a fixed kind.
            arguments = self.registry.bind_arguments(
                operation_name, {} if arguments is None else arguments,
                translate=lambda values: public_inputs.translate(uow.connection, descriptor.input_schema, values,
                                                                 references=descriptor.complete_references))
            if descriptor.effect_kind != "read" and options.idempotency_key is None:
                raise DomainError("validation_error", "Mutations require an idempotency_key")
            context = self._options_context(self.current_context(context, uow), options)
            required_plugin = self.registry.required_plugin_for(operation_name)
            if (required_plugin and context.principal_kind == "agent"
                    and required_plugin not in {ref.id for ref in context.enabled_plugin_refs}):
                raise DomainError("forbidden", "Requested tool alias requires an enabled plugin")
            context, arguments, options = self._locate(context, descriptor, arguments, options, uow)
            namespace = self.namespace(context, descriptor, arguments)
            if namespace == "global":
                context = replace(context, project_id=None, review_project_id=None)
            elif namespace.startswith("project:") and context.project_id is None:
                # A resolver-supplied project target (identity-routed email
                # sends) selects that project for the whole invocation.
                options = replace(options, project_id=namespace.removeprefix("project:"))
                context = self._options_context(context, options)
            self.authorize(context, descriptor, (), uow, namespace=namespace)
            self.authority.guard(context, descriptor, uow, arguments=arguments)
            if descriptor.effect_kind == "read":
                if descriptor.read_outside is None:
                    return descriptor.validate_output(self.result(context, descriptor.read(context, arguments, options, uow)))
                outside = descriptor.read_outside
            else:
                input_hash = self._input_hash(descriptor, arguments, options, context.project_id, context.review_project_id)
                replay = IdempotencyReceipts(uow).lookup(context.principal_id, namespace, descriptor.name,
                                                         options.idempotency_key, input_hash)
                if replay:
                    self._validate_replay(context, descriptor, arguments, replay, uow)
                    return self._with_receipt_id(uow.connection, context, namespace, descriptor,
                                                 options.idempotency_key, self.result(context, replay))
                pending = (self.file_executor.pending(context, descriptor, options, input_hash, uow, namespace=namespace)
                           if self.file_executor and hasattr(self.file_executor, "pending") else None)
                if pending is None:
                    if options.not_before is not None and options.not_before <= utc_now():
                        raise DomainError("validation_error", "not_before has passed; leave it out to send as soon as the owner approves")
                    if options.about_tasks and self.signoffs is not None:
                        self.signoffs.about.tasks(context, options.about_tasks, uow)    # refused before anything is prepared
                    plan = descriptor.prepare(context, arguments, options, uow)
                    if (not isinstance(plan, ChangeSet) or plan.operation_name != descriptor.name
                            or plan.operation_version != descriptor.version or plan.principal_id != context.principal_id
                            or plan.target_namespace != namespace or canonical_hash(plan.arguments) != canonical_hash(arguments)):
                        raise DomainError("invalid_plan", "Prepare handler returned an incorrectly bound change set")
                    if options.not_before is not None:
                        plan = held_until(plan, options.not_before)
                    self._scope_plan(context, plan, uow, descriptor)
                    self.authority.guard(context, descriptor, uow, plan=plan)
                    decisions = self._decisions(context, descriptor, plan.expected_targets, plan.changes, uow, namespace=namespace)
                    needs_signoff = (descriptor.signoff_category == "platform_action"
                        or any(decision.mode == "signoff" for decision in decisions.values())
                        or self.authority.needs_owner_signoff(context, descriptor, uow))
                    if options.supersedes_signoff_id and not needs_signoff:
                        raise DomainError("validation_error", "Replacing a signoff requires the current policy to stage a new proposal; policy now permits immediate execution")
                    review_project = namespace.removeprefix("project:") if namespace.startswith("project:") else None
                    if options.review_project_id and options.review_project_id != review_project:
                        raise DomainError("validation_error", "Review destination is determined by resource ownership")
                    review_scope = self._review_scope(context, plan)
                    plan = replace(plan, policy_binding=self._binding(context, decisions),
                                   preview=self._explained(descriptor, plan, options.reason) if needs_signoff else plan.preview,
                                   review_project_id=review_project, review_scope=review_scope, encoding_version=2,
                                   proposer_agent_id=context.agent_id,
                                   initiated_by_principal_id=context.initiated_by_principal_id)
                    if self.policy is not None and hasattr(self.policy, "validate_plan"):
                        self.policy.validate_plan(context, descriptor, plan, uow)
                    self.check_targets(context, plan, uow)
                    if descriptor.validate_targets:
                        descriptor.validate_targets(context, plan, uow)
        if outside is not None:
            # A read whose handler needs no database: its unit is closed and the pooled connection is free for the
            # provider call that follows.
            return descriptor.validate_output(self.result(context, outside(context, arguments, options)))
        if pending is not None:
            return self._file_answer(context, namespace, descriptor, options.idempotency_key,
                                     self.file_executor.execute(self, context, descriptor, pending, options, input_hash))
        if not needs_signoff and any(change.kind == "file" for change in plan.changes):
            if self.file_executor is None:
                raise DomainError("operation_unavailable", "Durable file execution is not installed")
            return self._file_answer(context, namespace, descriptor, options.idempotency_key,
                                     self.file_executor.execute(self, context, descriptor, plan, options, input_hash))
        if descriptor.external is not None and not needs_signoff:
            descriptor.external(context, plan)  # Slow provider calls never hold SQLite's write lock.
        if descriptor.deliver is not None and not needs_signoff:
            descriptor.deliver(context, plan)  # Delivery runs outside SQLite's write lock before the final receipt.
        with self.database.transaction() as uow:
            self.ensure_writes_open(uow)
            context = self._options_context(self.current_context(context, uow), options)
            if namespace == "global":
                context = replace(context, project_id=None, review_project_id=None)
            receipts = IdempotencyReceipts(uow)
            replay = receipts.lookup(context.principal_id, namespace, descriptor.name, options.idempotency_key, input_hash)
            if replay:
                self.authorize(context, descriptor, (), uow, namespace=namespace)
                self._validate_replay(context, descriptor, arguments, replay, uow)
                return self._with_receipt_id(uow.connection, context, namespace, descriptor, options.idempotency_key,
                                             self.result(context, replay))
            if needs_signoff:
                current = self._decisions(context, descriptor, plan.expected_targets, plan.changes, uow, namespace=namespace)
                if not self._binding_matches(self._binding(context, current), plan.policy_binding):
                    raise DomainError("revision_conflict", RULES_CHANGED)
                self.check_targets(context, plan, uow)
                if self.signoffs is None:
                    raise DomainError("operation_unavailable", "Owner signoff staging is not installed")
                result = self.result(context, self.signoffs.stage(context, descriptor, plan, options, uow))
                if result.status != "signoff_required":
                    raise DomainError("invalid_result", "Signoff staging must return a proposal reference")
                told = tuple(f"{fact['label']}: {fact['text']}" + (f", {shown(fact['at'])}" if fact.get("at") else "")
                             for fact in plan.preview.get("facts") or () if fact.get("answer"))
                if told:
                    result = replace(result, warnings=(*result.warnings, *told))
            else:
                # The maintenance state was read at this unit's start and nothing has been written since.
                result = self.apply_prepared(context, plan, uow, _writes_checked=True)
            if options.about_tasks and self.signoffs is not None:
                self.signoffs.about.link_card(context, descriptor.name, result, options.about_tasks, uow)
            receipts.save(context.principal_id, namespace, descriptor.name, options.idempotency_key, input_hash, result)
            receipt_ids.register_receipt_id(uow.connection, self.registry, descriptor.name, result, receipt_ids.direct_target(
                context.principal_id, namespace, descriptor.name, options.idempotency_key))
            return self._with_receipt_id(uow.connection, context, namespace, descriptor, options.idempotency_key, result)

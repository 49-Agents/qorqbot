"""The host objects behind the constructor's ports; an absent one fails closed:

* ``policy``: ``resolve(context, descriptor, targets, uow) -> PolicyDecision``, optionally ``validate_plan(context, descriptor, plan,
  uow)`` and ``agent_resolver``.
* ``signoffs``: ``stage(context, descriptor, plan, options, uow)`` returns the ``signoff_required`` result, and
  ``void_outdated_by(plan, uow)`` the warnings about proposals that an applied plan made void. ``about.tasks`` checks the Tasks a
  call says its card is about, and ``about.link_card`` links them to it.
* ``context_resolver(context, uow)``: the caller's authority of this moment.
* ``file_executor``: see ``storage.executor.PreparedFileExecutor``. ``writer_admission``: ``writer()``, held around every write."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
import json
from typing import Any

# ``records`` imports these modules back, so they come before it.
from .plans import held_until, on_current_records, own_keys, revision_column
from .registry import OperationDescriptor, OperationRegistry
from .review import ReviewScopeException, review_scope
from qorqut_operations.authority import AuthorityGate, AuthorityLedger, worker_claim
from qorqut_operations.contracts import (ChangeSet, DomainError, InvocationContext, InvocationOptions, OperationResult,
                                         PolicyDecision, canonical_hash, plain, utc_now)
from qorqut_operations.errors import NotInEffect
from qorqut_operations.global_agents import effective_project_ids, global_profile
from qorqut_operations.local_time import shown
from qorqut_operations.project_lifecycle import is_archived_project, is_installation_owner, owner_may_act
from qorqut_operations.records import public_inputs, receipt_ids
from qorqut_operations.storage.directory_layout import ACTION as DIRECTORY_ACTION
from qorqut_operations.storage.receipts import ApplyReceipts, IdempotencyReceipts, file_application_id


@dataclass(frozen=True)
class ApprovalBinding:
    signoff_id: str
    payload_hash: str


@dataclass
class _Call:
    context: InvocationContext
    descriptor: OperationDescriptor
    arguments: dict[str, Any]
    options: InvocationOptions
    namespace: str
    input_hash: str = ""

    @property
    def key(self):
        return self.context.principal_id, self.namespace, self.descriptor.name, self.options.idempotency_key


def _forbid(message):
    raise DomainError("forbidden", message)


def _invalid_plan(message):
    raise DomainError("invalid_plan", message)


def _project_of(namespace):
    return namespace.removeprefix("project:") if namespace.startswith("project:") else None


def _digest(value):
    return value and value.removeprefix("sha256:")


def _has_plugin(context, plugin):
    return any(ref.id == plugin for ref in context.enabled_plugin_refs)


def _granted(binding):
    """What a stored binding says was granted. Revisions move whenever a profile or role is written again, and provenance only
    names a branch of the policy code: neither may strand a proposal that waits for the owner."""
    binding = plain(binding)
    binding.pop("policy_revision", None)
    binding.pop("profile_revision", None)
    operations = binding.get("operations")
    for entry in operations.values() if isinstance(operations, dict) else ():
        if isinstance(entry, dict):
            entry.pop("provenance", None)
            if isinstance(inner := entry.get("binding"), dict):
                inner.pop("profile_revision", None)
                if isinstance(role := inner.get("role"), dict) and "id" in role:
                    inner["role"] = {"id": role["id"]}
    return binding


def _require_same_authority(current, prepared):
    if canonical_hash(current) == canonical_hash(prepared):
        return
    current, prepared = _granted(current), _granted(prepared)
    asked = prepared.get("operations") or {}
    for name, entry in (current["operations"] if asked else {}).items():
        # What the owner is asked to approve may since be allowed without asking, never the other way round.
        if entry["mode"] == "allow" and (asked.get(name) or {}).get("mode") == "signoff":
            entry["mode"] = "signoff"
    if canonical_hash(current) != canonical_hash(prepared):
        raise DomainError("revision_conflict", "The rules for this action changed after it was prepared")


def _explained(descriptor, plan, reason):
    """The preview with the words that say why. ``reason`` is None only when no tool call asks, and then it may stay without."""
    given = plan.arguments.get("reason")
    words = plan.preview.get("rationale") or (given if isinstance(given, str) else reason)
    if words and words.strip():
        return {**plan.preview, "rationale": words.strip()}
    if reason is None:
        return plan.preview
    name = "rationale" if "rationale" in descriptor.input_schema.get("properties", {}) else "reason"
    raise DomainError("validation_error", f"The owner decides this call on a card. Give {name}: one or two sentences "
                      "on why now and what it answers")


class Application:
    def __init__(self, database, registry: OperationRegistry, *, policy=None, signoffs=None, context_resolver=None,
                 file_executor=None, writer_admission=None, review_exceptions=(), authority_adapters=()):
        self.database, self.registry, self.policy, self.signoffs = database, registry, policy, signoffs
        self.context_resolver, self.file_executor, self.writer_admission = context_resolver, file_executor, writer_admission
        self.authority = AuthorityGate(database, authority_adapters)
        self.review_exceptions = tuple(review_exceptions)
        if any(type(exception) is not ReviewScopeException for exception in self.review_exceptions):
            raise TypeError("Review exceptions are typed contributions made by trusted assembly code")
        self._target_resolvers = {}

    def register_target_resolver(self, resource_type, resolver):
        """``resolver(context, resource, uow)`` gives the current row, or None, of a type that is no table."""
        if resource_type in self._target_resolvers:
            raise ValueError(f"Target resolver already registered: {resource_type}")
        self._target_resolvers[resource_type] = resolver

    @staticmethod
    def result(context, value):
        about = {name: getattr(context, name) for name in ("request_id", "configuration_revision", "context_refresh_required")}
        return replace(value, **about) if isinstance(value, OperationResult) else OperationResult(status="ok", data=value, **about)

    def _shown(self, call, result, uow=None):
        """The answer, with the public id of its receipt when it proves a change."""
        if result.status != "ok" or not receipt_ids.is_proof(self.registry, call.descriptor.name):
            return result
        if uow is None:
            with self.database.read() as uow:
                return self._shown(call, result, uow)
        receipt = file_application_id(*call.key)
        if uow.connection.execute("SELECT 1 FROM apply_receipts WHERE id=?", (receipt,)).fetchone() is None:
            receipt = receipt_ids.direct_target(*call.key)
        return replace(result, receipt_id=receipt_ids.shown_receipt_id(uow.connection, self.registry, receipt))

    def invoke(self, context: InvocationContext, operation_name: str, arguments=None, options=None):
        try:
            with self.database.observe(operation_name, getattr(context, "request_id", None), job_id=getattr(context, "job_id", None)):
                return self.invoke_or_raise(context, operation_name, arguments, options)
        except DomainError as exc:
            failure = OperationResult.failure(exc)
            return self.result(context, failure) if isinstance(context, InvocationContext) else failure

    def current_context(self, context, uow):
        """The authority the caller has now. The unit's writes are attributed to the caller from here on."""
        current = self.context_resolver(context, uow) if self.context_resolver else context
        replaced, owner_project = None, context.owner_session_project_id
        if not isinstance(current, InvocationContext) or current.principal_id != context.principal_id:
            replaced = "the authenticated principal"
        elif (current.source, current.request_id) != (context.source, context.request_id):
            replaced = "transport provenance"
        elif current.owner_session_project_id != owner_project:
            replaced = "owner-session provenance"
        if replaced:
            raise DomainError("invalid_principal", f"Context refresh cannot replace {replaced}")
        if owner_project is not None and (owner_project not in current.allowed_project_ids
                                          or current.project_id not in (None, owner_project)):
            raise DomainError("invalid_principal", "Owner-session provenance is outside its bound project")
        current = replace(current, inbox_session_id=context.inbox_session_id, inbox_generation=context.inbox_generation)
        actor = uow.repository("principals").get(current.principal_id)
        if actor is None or not actor["active"] or actor["kind"] != current.principal_kind:
            raise DomainError("invalid_principal", "Principal is missing or inactive")
        if current.principal_kind == "agent":
            self._check_agent(current, uow)
        uow.actor_id = current.principal_id
        return current.select_project(current.project_id)

    def _check_agent(self, context, uow):
        agent, connection = context.principal_id, uow.connection
        registered = connection.execute("SELECT status, revision FROM agent_profiles WHERE agent_id = ?", (agent,)).fetchone()
        if registered is None:
            # A host may know a narrowly scoped principal that has no agent profile on purpose.
            known = getattr(getattr(self.policy, "agent_resolver", None), "validate_profileless_agent", None)
            if callable(known) and known(context, uow):
                return
        if registered is None or registered["status"] != "active":
            raise DomainError("inactive_agent", "Agent profile is missing or inactive")
        found = global_profile(connection, agent)
        if found is None:
            _forbid("Only active global agents may invoke operations")
        if registered["revision"] != context.profile_revision:
            raise DomainError("context_refresh_required", "Agent configuration changed", retryable=True,
                              current_revision=registered["revision"])
        if not context.allowed_project_ids <= effective_project_ids(connection, agent):
            _forbid("Invocation scope is not granted by the current profile")
        if not context.global_capabilities <= set(found["profile"]["scope"].get("global_capabilities", ())):
            _forbid("Invocation global capabilities are not granted by the current profile")

    @staticmethod
    def _options_context(context, options, namespace=None):
        """``context`` with the projects that the options select, or with none in Global."""
        context = context.select_project(options.project_id)
        review = options.review_project_id or context.review_project_id or context.project_id
        if review is not None and review not in context.allowed_project_ids:
            _forbid("Review project is outside the principal's scope")
        if namespace == "global":
            return replace(context, project_id=None, review_project_id=None)
        return replace(context, review_project_id=review)

    @staticmethod
    def _input_hash(descriptor, arguments, options, project_id, review_project_id):
        given = {**plain(options), "project_id": project_id, "review_project_id": review_project_id, "idempotency_key": None}
        del given["reason"]  # the same call in other words
        if options.not_before is None:
            del given["not_before"]  # as in receipts from before there was a send time
        if options.about_tasks is None:
            del given["about_tasks"]  # likewise from before a call could name Tasks
        return canonical_hash({"operation": descriptor.name, "version": descriptor.version, "arguments": arguments, "options": given})

    def _locate(self, context, descriptor, arguments, options, uow):
        """Completes a call that leaves out where its records are, so that from here on it is the explicit call in every respect:
        its policy, its input hash and its plan. Workers always state their place."""
        if descriptor.complete_references is not None:
            completed = descriptor.complete_references(self, context, arguments, uow)
            if completed is not arguments:
                arguments = plain(completed)
        locate = descriptor.locate_scope
        if locate is None or context.source == "worker":
            return context, arguments, options
        if (attach := getattr(locate, "attach", None)) is not None:
            attach(self)
        arguments, namespace = locate(context, arguments, uow)
        arguments = plain(arguments)
        if namespace is None:
            return context, arguments, options
        if context.project_id is not None:
            _invalid_plan("A located record cannot replace the selected project")
        if descriptor.effect_kind != "read" and options.idempotency_key is not None:
            namespace = self._receipt_namespace(context, descriptor, arguments, options, uow) or namespace
        if namespace != "global":
            if (project := _project_of(namespace)) is None:
                _invalid_plan("Unknown located namespace")
            options = replace(options, project_id=project)
            context = self._options_context(context, options)
        return context, arguments, options

    def _receipt_namespace(self, context, descriptor, arguments, options, uow):
        """Where this very call already ran under its key; the record may have moved since."""
        reachable = ["global", *(f"project:{project}" for project in context.allowed_project_ids)]
        for namespace, input_hash in uow.connection.execute(
                "SELECT target_namespace, input_hash FROM idempotency_receipts WHERE principal_id=? AND operation_name=? "
                f"AND idempotency_key=? AND target_namespace IN ({','.join('?' * len(reachable))}) ORDER BY target_namespace",
                (context.principal_id, descriptor.name, options.idempotency_key, *reachable)):
            project = _project_of(namespace)
            if self._input_hash(descriptor, arguments, replace(options, project_id=project), project, project) == input_hash:
                return namespace
        return None

    def namespace(self, context, descriptor, arguments):
        kinds, project, agent = descriptor.scope_kinds, context.project_id, context.agent_id
        if descriptor.resolve_namespace:
            namespace = descriptor.resolve_namespace(context, arguments)
        elif kinds == {"global"}:
            namespace = "global"
        elif project and "project" in kinds:
            namespace = f"project:{project}"
        elif agent and "agent_workspace" in kinds:
            namespace = f"agent:{agent}"
        else:
            raise DomainError("scope_required", "Operation requires a selected project")
        target = _project_of(namespace)
        if namespace == "global":
            if "global" not in kinds or not descriptor.global_capability:
                _forbid("Operation has no registered global capability")
            if descriptor.global_capability_selected(context.global_capabilities) is None:
                _forbid("Global capability is not granted")
        elif target is not None:
            if "project" not in kinds or project and target != project:
                _forbid("Operation target differs from the selected project")
            if not project and not (descriptor.resolve_namespace and target in context.allowed_project_ids):
                raise DomainError("scope_required", "Operation requires a selected project")
        elif not namespace.startswith("agent:"):
            _invalid_plan("Unknown target namespace")
        elif "agent_workspace" not in kinds or namespace != f"agent:{agent or ''}":
            _forbid("Agent workspace is outside the principal's scope")
        return namespace

    def authorize(self, context, descriptor, targets, uow, *, namespace=None, arguments=None):
        project, person = context.project_id, context.principal_kind == "human"
        by_owner_session = context.owner_session_project_id is not None and getattr(descriptor, "owner_session", False)
        if by_owner_session and project != context.owner_session_project_id:
            _forbid("Owner-only route is outside the owner-session project")
        if not by_owner_session and context.source not in descriptor.exposure:
            _forbid("Operation is not exposed to this caller")
        if descriptor.owner_only:
            if not person or not (namespace == "global" and is_installation_owner(uow.connection, context.principal_id)
                                  or owner_may_act(uow.connection, context.principal_id, project)):
                _forbid("This operation requires the owning human")
            return PolicyDecision("allow", "owner")
        if project and person and not owner_may_act(uow.connection, context.principal_id, project):
            _forbid("Principal may not act in this project")
        plugin = descriptor.plugin_requirement
        if plugin and context.principal_kind == "agent" and namespace != "global" and not _has_plugin(context, plugin):
            raise NotInEffect("forbidden", "Required plugin is not enabled")
        if self.policy is None:
            raise DomainError("policy_denied", "No authority policy is installed")
        decision = self.policy.resolve(
            context, descriptor if namespace in (None, "global") else descriptor.project_policy, tuple(targets), uow)
        if not isinstance(decision, PolicyDecision):
            raise DomainError("invalid_policy", "Policy resolver returned an invalid decision")
        if decision.mode == "deny":
            advice = decision.binding.get("refusal")
            kind = NotInEffect if decision.provenance in ("not_in_effect", "plugin_unavailable") else DomainError
            raise kind("policy_denied", advice if advice and isinstance(advice, str) else "Operation is denied by the active policy")
        if decision.mode == "signoff" and not descriptor.supports_signoff:
            raise DomainError("invalid_policy", "Operation cannot stage its exact effects")
        # Also for callers that authorize a composed effect and carry it out themselves.
        self.authority.guard(context, descriptor, uow)
        return decision

    @staticmethod
    def ensure_writes_open(uow):
        state = uow.repository("maintenance_state").get("service")
        if state and state["state"] != "open":
            raise DomainError("maintenance", state["message"] or "Writes are unavailable during maintenance", retryable=True)

    def current_decisions(self, context, plan, uow):
        return self._decisions(context, self.registry.get(plan.operation_name), plan.expected_targets, plan.changes, uow,
                               namespace=plan.target_namespace)

    def _decisions(self, context, descriptor, targets, changes, uow, *, namespace=None):
        decisions = {}
        for name in sorted({descriptor.name, *descriptor.derived_effects, *(change.operation_name for change in changes)} - {None}):
            effect = self.registry.get(name)
            if namespace == "global" and effect.global_capability and effect.global_capability not in context.global_capabilities:
                _forbid("Composed effect requires an ungranted global capability")
            decisions[effect.name] = self.authorize(context, effect, targets, uow, namespace=namespace)
        return decisions

    @staticmethod
    def _binding(context, decisions):
        job = {} if context.job_id is None else {"job_id": context.job_id}
        return {**job, "profile_revision": context.profile_revision, "policy_revision": context.policy_revision,
                "operations": {name: plain(decision) for name, decision in decisions.items()}}

    def _review_scope(self, context, plan):
        return review_scope(context, plan, self.review_exceptions)

    def _bound(self, context, plan, decisions, project):
        return replace(plan, review_scope=self._review_scope(context, plan), review_project_id=project,
                       encoding_version=2, policy_binding=self._binding(context, decisions),
                       proposer_agent_id=context.agent_id, initiated_by_principal_id=context.initiated_by_principal_id)

    def _compose(self, context, name, arguments, uow, *, only_records, needs_approval):
        """Runs another operation inside the caller's transaction, under its own schema, authority and policy, and returns its data.
        The keywords are the refusals of a plan that does more than write records and of one that the owner has to approve."""
        descriptor = self.registry.get(name)
        if descriptor.external is not None or descriptor.effect_kind == "read" or descriptor.transport_only:
            raise DomainError("operation_unavailable", "A local Task record adapter is required")
        arguments = self.registry.bind_arguments(name, arguments)
        self.authorize(context, descriptor, (), uow, namespace=self.namespace(context, descriptor, arguments), arguments=arguments)
        plan = descriptor.prepare(context, arguments, InvocationOptions(), uow)
        if any(change.kind != "record" for change in plan.changes):
            _forbid(only_records)
        decisions = self.current_decisions(context, plan, uow)
        if descriptor.signoff_category == "platform_action" or any(decision.mode != "allow" for decision in decisions.values()):
            raise DomainError("approval_required", needs_approval)
        return plain(self.apply_prepared(context, self._bound(context, plan, decisions, context.project_id), uow).data)

    def _asks_owner(self, context, descriptor, decisions, uow):
        return (descriptor.signoff_category == "platform_action" or any(decision.mode == "signoff" for decision in decisions.values())
                or self.authority.needs_owner_signoff(context, descriptor, uow))

    def _check_policy(self, context, descriptor, plan, uow):
        if hasattr(self.policy, "validate_plan"):
            self.policy.validate_plan(context, descriptor, plan, uow)

    def _check_scope(self, context, descriptor, plan, uow):
        targets, written = [target.resource for target in plan.expected_targets], {change.resource for change in plan.changes}
        files = [change.resource for change in plan.changes if change.kind == "file"]
        if len(set(targets)) != len(targets):
            _invalid_plan("Prepared targets must be unique")
        if not written <= set(targets):
            _invalid_plan("Every effect must have an expected target")
        if len(set(files)) != len(files):
            _invalid_plan("A file can have only one exact prepared effect")
        tables, in_global = self.database.assembly.tables, plan.target_namespace == "global"
        for resource in targets:
            project, namespace, writes = resource.project_id, resource.namespace, resource in written
            if project is not None:
                if (project not in context.allowed_project_ids and not self._owner_reaches(context, descriptor, project, uow)
                        or writes and not in_global and project != context.project_id):
                    _forbid("Prepared target is outside the selected project")
                if namespace not in (None, project, f"project:{project}"):
                    _invalid_plan("Conflicting resource namespace")
            elif namespace == "global":
                if writes and not in_global:
                    _forbid("Project operations cannot mutate global resources")
            elif namespace == "ecosystem" and (in_global or not writes):
                pass  # A project plan may depend on such a record, for example the profile of a Global assignee, but not write it.
            elif namespace and namespace != plan.target_namespace:
                _forbid("Prepared resource namespace differs from operation scope")
            elif (resource.resource_type in tables and tables[resource.resource_type].scope_column
                  and _project_of(plan.target_namespace) is not None):
                _invalid_plan("Project resource references require an explicit project ID")

    @staticmethod
    def _owner_reaches(context, descriptor, project, uow):
        """Archived projects are out of reach for all but the operations that declare it, and then for the owner alone."""
        return (descriptor.owner_reaches_archived and context.principal_kind == "human"
                and is_installation_owner(uow.connection, context.principal_id) and is_archived_project(uow.connection, project))

    def resolve_target(self, context, resource, uow):
        kind = resource.resource_type
        if resolver := self._target_resolvers.get(kind):
            row = resolver(context, resource, uow)
            return None if row is None else dict(row)
        tables = self.database.assembly.tables
        if kind not in tables:
            raise NotInEffect("invalid_plan", "Prepared resource type has no registered resolver")
        key, names = resource.resource_id, own_keys(kind, tables)
        if len(names) != 1:
            try:
                key = json.loads(key)
            except (ValueError, TypeError) as exc:
                raise DomainError("invalid_plan", "Composite resource references require a canonical JSON key") from exc
            if not isinstance(key, dict) or key.keys() != set(names):
                _invalid_plan("Invalid composite resource key")
        return uow.repository(kind, project_id=resource.project_id).get(key)

    def _written_files(self, plan, uow, receipt_id, allow_unverified):
        """The files that the receipt proves to be written, and the values of the others by resource."""
        if not receipt_id:
            if allow_unverified:
                _invalid_plan("File recovery requires an exact durable application receipt")
            return set(), {}
        receipt = ApplyReceipts(uow).get(receipt_id)
        if (receipt["payload_hash"], receipt["change_set"]) != (plan.payload_hash, plan.canonical):
            _invalid_plan("Application receipt does not bind this change set")
        verified, unfinished = set(), {}
        for change in plan.changes:
            if change.kind != "file":
                continue
            progress = receipt["progress_json"].get(ApplyReceipts.progress_key(change.resource), {})
            if not progress.get("verified") or progress.get("after_hash") != change.values.get("after_hash"):
                if not allow_unverified:
                    raise DomainError("apply_incomplete", "Prepared file effects are not verified")
                unfinished[change.resource] = change.values
                continue
            verified.add(change.resource)
            if change.action == DIRECTORY_ACTION:
                # Its hash alone proves nothing: the recorded identity is checked each time.
                applier = getattr(self.file_executor, "file_applier", None) or getattr(self.signoffs, "file_applier", None)
                if not hasattr(applier, "verify_directory"):
                    raise DomainError("operation_unavailable", "Directory effects need the installed file applier")
                applier.verify_directory(change, progress)
        return verified, unfinished

    def check_targets(self, context, plan, uow, *, receipt_id=None, allow_unverified_files=False):
        """The plan to apply: ``plan`` itself, or its effects on records that changed without a conflict."""
        verified, unfinished = self._written_files(plan, uow, receipt_id, allow_unverified_files)
        descriptor, tables, moved = self.registry.get(plan.operation_name), self.database.assembly.tables, {}
        written = {change.resource for change in plan.changes}
        for target in plan.expected_targets:
            resource, conflict = target.resource, None
            claim = uow.repository("resource_claims").get(ApplyReceipts.resource_key(plan, resource))
            if claim and claim["apply_id"] != receipt_id:
                raise DomainError("busy", "Resource has an unfinished application", retryable=True)
            current, column = self.resolve_target(context, resource, uow), revision_column(resource.resource_type, tables)
            revision = current.get(column) if current and column else None
            content = _digest(current.get("content_hash")) if current else None
            if resource in unfinished:
                if content not in (unfinished[resource].get("before_hash"), unfinished[resource].get("after_hash")):
                    conflict = "Recoverable file target has unexpected content"
            elif resource not in verified:
                if (current is not None) != target.exists:
                    conflict = "Prepared target existence changed"
                elif target.content_hash is not None and content != _digest(target.content_hash):
                    conflict = "Prepared target content changed"
            if conflict:
                raise DomainError("revision_conflict", conflict, current_revision=revision)
            # The operation derives a row of ``rederived_basis`` again, so its revision may move unless the plan writes it.
            if target.revision not in (None, revision) and (resource in written
                                                            or resource.resource_type not in descriptor.rederived_basis):
                moved[resource] = current
        if not moved:
            return plan
        # What was already done outside, or in a file, was done for the records as they were.
        fixed = descriptor.external or descriptor.deliver or any(change.kind == "file" for change in plan.changes)
        return on_current_records(plan, moved, fixed=bool(fixed))

    @staticmethod
    def _check_approval(plan, approval, uow):
        if not isinstance(approval, ApprovalBinding) or approval.payload_hash != plan.payload_hash:
            raise DomainError("approval_required", "Exact owner approval is required")
        row = uow.repository("signoffs", project_id=plan.review_project_id).get(approval.signoff_id)
        bound = {"state": "approved", "payload_hash": plan.payload_hash, "change_set": plan.canonical,
                 "proposer_principal_id": plan.principal_id}
        if row is None or any(row[name] != value for name, value in bound.items()):
            raise DomainError("approval_required", "No active approval binds this exact prepared change")

    def validate_prepared(self, context, plan, uow, *, approval=None, receipt_id=None, allow_unverified_files=False,
                          require_approval=True):
        """The current context and the descriptor of a stored plan that could be applied now. Runs no handler that writes."""
        self.ensure_writes_open(uow)
        return self._validated(context, plan, uow, approval=approval, receipt_id=receipt_id,
                               allow_unverified_files=allow_unverified_files, require_approval=require_approval)[:2]

    def refusal(self, context, plan, uow):
        """The refusal that an approval of this stored plan would meet now, or None. An operation's own check that may ask a
        provider is left out."""
        actor = uow.actor_id
        try:
            self._validated(context, plan, uow, require_approval=False, own_check=False)
        except DomainError as error:
            return error
        finally:
            uow.actor_id = actor
        return None

    def _validated(self, context, plan, uow, *, approval=None, receipt_id=None, allow_unverified_files=False,
                   require_approval=True, own_check=True):
        context, descriptor = self.current_context(context, uow), self.registry.get(plan.operation_name)
        if ((plan.principal_id, plan.operation_version) != (context.principal_id, descriptor.version)
                or self.namespace(context, descriptor, plan.arguments) != plan.target_namespace):
            _invalid_plan("Prepared change is not bound to this caller and operation version")
        self._check_scope(context, descriptor, plan, uow)
        if plan.encoding_version == 2 and plan.review_scope != self._review_scope(context, plan):
            _invalid_plan("Prepared review destination differs from target ownership")
        descriptor.validate(plan.arguments)
        self.authority.guard(context, descriptor, uow, plan=plan)
        self._check_policy(context, descriptor, plan, uow)
        decisions = self.current_decisions(context, plan, uow)
        _require_same_authority(self._binding(context, decisions), self.authority.check_proposal(context, descriptor, plan, uow))
        if require_approval:
            if self._asks_owner(context, descriptor, decisions, uow):
                self._check_approval(plan, approval, uow)
            if not receipt_id and any(change.kind == "file" for change in plan.changes):
                raise DomainError("apply_incomplete", "File effects require a verified durable application receipt")
        current = self.check_targets(context, plan, uow, receipt_id=receipt_id, allow_unverified_files=allow_unverified_files)
        if descriptor.validate_targets and (own_check or descriptor.local_check):
            descriptor.validate_targets(context, current, uow)
        return context, descriptor, current

    def apply_prepared(self, context, plan, uow, *, approval=None, receipt_id=None, _writes_checked=False):
        """Applies the plan in the caller's transaction, which must be opened under the writer admission: taking that here would
        reverse the lock order of a recovery."""
        uow.require_write()
        if not _writes_checked:
            self.ensure_writes_open(uow)
        context, descriptor, current = self._validated(context, plan, uow, approval=approval, receipt_id=receipt_id)
        effect_id = self.authority.admit_plan(
            context, descriptor, plan, uow, signoff_id=approval.signoff_id if isinstance(approval, ApprovalBinding) else None)
        result = self.result(context, descriptor.apply(context, current, uow))
        if result.status in ("error", "signoff_required"):
            raise DomainError("invalid_result", "An apply handler must complete or enqueue its exact prepared effects")
        descriptor.validate_output(result)
        if effect_id is not None:
            AuthorityLedger.finish(uow, effect_id, claim=worker_claim(context), state="succeeded", receipt={
                "kind": "transaction_committed", "operation": descriptor.name, "apply_receipt_id": receipt_id,
                "payload_hash": plan.payload_hash})
        voided = self.signoffs.void_outdated_by(plan, uow) if self.signoffs is not None else ()
        return replace(result, warnings=(*result.warnings, *voided)) if voided else result

    def invoke_or_raise(self, context, operation_name, arguments=None, options=None):
        descriptor = self.registry.get(operation_name)
        admitted = descriptor.effect_kind != "read" and self.writer_admission is not None
        with self.writer_admission.writer() if admitted else nullcontext():
            for left in range(descriptor.server_retries, -1, -1):
                try:
                    result = self._attempt(context, operation_name, descriptor, arguments, options)
                    break
                except DomainError as error:
                    if descriptor.server_retries and error.code in ("busy", "revision_conflict"):
                        if left:
                            continue
                        error.retryable = True
                    raise
            return descriptor.project_result(result) if descriptor.project_result else result

    def _open(self, context, name, descriptor, arguments, options, uow):
        arguments = self.registry.bind_arguments(
            name, {} if arguments is None else arguments,
            translate=lambda values: public_inputs.translate(uow.connection, descriptor.input_schema, values,
                                                             references=descriptor.complete_references))
        if descriptor.effect_kind != "read" and options.idempotency_key is None:
            raise DomainError("validation_error", "Mutations require an idempotency_key")
        context = self._options_context(self.current_context(context, uow), options)
        plugin = self.registry.required_plugin_for(name)
        if plugin and context.principal_kind == "agent" and not _has_plugin(context, plugin):
            _forbid("Requested tool alias requires an enabled plugin")
        context, arguments, options = self._locate(context, descriptor, arguments, options, uow)
        namespace = self.namespace(context, descriptor, arguments)
        if context.project_id is None and _project_of(namespace) is not None:
            options = replace(options, project_id=_project_of(namespace))
        context = self._options_context(context, options, namespace)
        self.authorize(context, descriptor, (), uow, namespace=namespace)
        self.authority.guard(context, descriptor, uow, arguments=arguments)
        return _Call(context, descriptor, arguments, options, namespace)

    def open_read(self, context, operation_name, arguments, uow):
        """The checks ``invoke`` makes for a read, in a unit the caller has open: the call as it may run there."""
        descriptor = self.registry.get(operation_name)
        if descriptor.effect_kind != "read" or descriptor.read_outside is not None or descriptor.transport_only:
            raise ValueError(f"{operation_name} cannot run in the unit of its caller")
        return self._open(context, operation_name, descriptor, arguments, InvocationOptions(), uow)

    def read_within(self, context, operation_name, arguments, uow):
        """What ``invoke`` answers for a read, from a unit the caller has open: several reads then share one snapshot."""
        try:
            call = self.open_read(context, operation_name, arguments, uow)
            descriptor = call.descriptor
            result = descriptor.validate_output(self.result(
                call.context, descriptor.read(call.context, call.arguments, call.options, uow)))
            return descriptor.project_result(result) if descriptor.project_result else result
        except DomainError as exc:
            return self.result(context, OperationResult.failure(exc))

    def _replayed(self, call, uow):
        saved = IdempotencyReceipts(uow).lookup(*call.key, call.input_hash)
        if saved is None:
            return None
        if uow.writable:  # it was authorized in an earlier unit
            self.authorize(call.context, call.descriptor, (), uow, namespace=call.namespace)
        if call.descriptor.replay_validator is not None and saved.status != "error":
            call.descriptor.replay_validator(call.context, call.arguments, saved, uow)
        return self._shown(call, self.result(call.context, saved), uow)

    def _prepare(self, call, uow):
        context, descriptor, options, project = call.context, call.descriptor, call.options, _project_of(call.namespace)
        if options.not_before is not None and options.not_before <= utc_now():
            raise DomainError("validation_error", "not_before has passed; leave it out to send as soon as the owner approves")
        if options.about_tasks and self.signoffs is not None:
            self.signoffs.about.tasks(context, options.about_tasks, uow)  # refused before anything is prepared
        plan = descriptor.prepare(context, call.arguments, options, uow)
        if (not isinstance(plan, ChangeSet) or (plan.operation_name, plan.operation_version, plan.principal_id, plan.target_namespace)
                != (descriptor.name, descriptor.version, context.principal_id, call.namespace)
                or canonical_hash(plan.arguments) != canonical_hash(call.arguments)):
            _invalid_plan("Prepare handler returned an incorrectly bound change set")
        if options.not_before is not None:
            plan = held_until(plan, options.not_before)
        self._check_scope(context, descriptor, plan, uow)
        self.authority.guard(context, descriptor, uow, plan=plan)
        decisions = self.current_decisions(context, plan, uow)
        asks_owner = self._asks_owner(context, descriptor, decisions, uow)
        if options.supersedes_signoff_id and not asks_owner:
            raise DomainError("validation_error", "Replacing a signoff requires the current policy to stage a new proposal; "
                              "policy now permits immediate execution")
        if options.review_project_id and options.review_project_id != project:
            raise DomainError("validation_error", "Review destination is determined by resource ownership")
        plan = self._bound(context, plan, decisions, project)
        if asks_owner:
            plan = replace(plan, preview=_explained(descriptor, plan, options.reason))
        self._check_policy(context, descriptor, plan, uow)
        self.check_targets(context, plan, uow)
        if descriptor.validate_targets:
            descriptor.validate_targets(context, plan, uow)
        return plan, asks_owner

    def _attempt(self, context, name, descriptor, arguments, options):
        if not isinstance(context, InvocationContext):
            raise DomainError("invalid_principal", "An authenticated invocation context is required")
        if not isinstance(options, InvocationOptions):
            options = InvocationOptions.from_mapping(options)
        if descriptor.transport_only:
            raise DomainError("operation_unavailable", "This tool requires its authenticated MCP dispatcher")
        if options.not_before is not None and not descriptor.sends:
            raise DomainError("validation_error", "not_before is only for tools that send a message or an email")
        reads, pending = descriptor.effect_kind == "read", None
        with self.database.read() as uow:
            call = self._open(context, name, descriptor, arguments, options, uow)
            context, arguments, options = call.context, call.arguments, call.options
            if not reads:
                call.input_hash = self._input_hash(descriptor, arguments, options, context.project_id, context.review_project_id)
                if answer := self._replayed(call, uow):
                    return answer
                if hasattr(self.file_executor, "pending"):
                    pending = self.file_executor.pending(context, descriptor, options, call.input_hash, uow, namespace=call.namespace)
                plan, asks_owner = self._prepare(call, uow) if pending is None else (pending, False)
            elif descriptor.read_outside is None:
                return descriptor.validate_output(self.result(context, descriptor.read(context, arguments, options, uow)))
        if reads:
            return descriptor.validate_output(self.result(context, descriptor.read_outside(context, arguments, options)))
        if pending is not None or not asks_owner and any(change.kind == "file" for change in plan.changes):
            if self.file_executor is None:
                raise DomainError("operation_unavailable", "Durable file execution is not installed")
            answer = self.file_executor.execute(self, context, descriptor, plan, options, call.input_hash)
            return self._shown(call, self.result(context, answer))
        for phase in () if asks_owner else (descriptor.external, descriptor.deliver):
            if phase is not None:
                phase(context, plan)
        with self.database.transaction() as uow:
            self.ensure_writes_open(uow)
            call.context = context = self._options_context(self.current_context(context, uow), options, call.namespace)
            if answer := self._replayed(call, uow):
                return answer
            if asks_owner:
                _require_same_authority(self._binding(context, self.current_decisions(context, plan, uow)), plan.policy_binding)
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
                result = self.apply_prepared(context, plan, uow, _writes_checked=True)
            if options.about_tasks and self.signoffs is not None:
                self.signoffs.about.link_card(context, descriptor.name, result, options.about_tasks, uow)
            IdempotencyReceipts(uow).save(*call.key, call.input_hash, result)
            receipt_ids.register_receipt_id(uow.connection, self.registry, descriptor.name, result, receipt_ids.direct_target(*call.key))
            return self._shown(call, result, uow)

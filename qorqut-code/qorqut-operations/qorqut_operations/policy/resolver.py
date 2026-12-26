"""The host's ports:

* ``agent_resolver``: ``refresh_invocation_context(context, uow) -> InvocationContext``, ``policy_basis(context, uow) ->
  AgentPolicyBasis``, ``plugin_declares(context, basis, descriptor, uow)``, True only when the profile holds the required plugin
  and that plugin declares this tool, and optionally ``operation_available`` with the same arguments, for a tool that an agent
  has only part of the time.
* ``worker_profiles``: a mapping or ``(principal_id, uow)`` that gives a ``WorkerProfile``.
* ``human_global_capabilities``: a mapping or ``(principal_id, uow)`` that gives their names.
* ``job_consequence_verifier(context, descriptor, targets, uow)``: the proof ``{"job_id", "definition_digest"}`` that a declared
  job output causes the call, or None. ``job_plan_validator(context, descriptor, plan, uow)`` refuses any other plan of a job."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import re
from typing import Any

from qorqut_operations.contracts import DomainError, InvocationContext, PolicyDecision, Principal, _check, _convert, freeze
from qorqut_operations.errors import NotInEffect
from qorqut_operations.project_lifecycle import active_project_ids, owner_may_act, owner_project_ids, require_active_project
from .rules import PolicyRules, resolve_operation_policy, validate_modes


@dataclass(frozen=True)
class AgentPolicyBasis:
    defaults: Mapping[str, str]  # tool modes of the pinned role
    overrides: Mapping[str, str]  # tool modes of the agent's own profile
    role: Mapping[str, Any]  # the profile's reference to its role, with "id"
    revision: int  # of the profile


@dataclass(frozen=True)
class WorkerProfile:
    operations: Mapping[str, str]
    project_ids: frozenset[str] = field(default_factory=frozenset)
    global_capabilities: frozenset[str] = field(default_factory=frozenset)
    revision: int = 1

    def __post_init__(self):
        _check(type(self.revision) is int and self.revision > 0, "Worker policy revision must be positive")
        _convert(self, freeze, "operations")
        _convert(self, frozenset, "project_ids", "global_capabilities")


def _ask(provider, principal_id, uow, default=None):
    return provider(principal_id, uow) if callable(provider) else provider.get(principal_id, default)


def _once(uow, key, compute):
    """``compute()``, once in a read unit, which sees one snapshot; a unit that writes asks again each time."""
    memo = getattr(uow, "memo", None)
    if memo is None or getattr(uow, "writable", True):
        return compute()
    if key not in memo:
        memo[key] = compute()
    return memo[key]


class PolicyResolver:
    def __init__(self, registry, agent_resolver=None, *, rules: PolicyRules, worker_profiles=None,
                 job_consequence_verifier=None, human_global_capabilities=None, job_plan_validator=None):
        if not isinstance(rules, PolicyRules):
            raise TypeError("A policy resolver needs the trusted PolicyRules of the composed domains")
        self.registry, self.rules, self.agent_resolver = registry, rules, agent_resolver
        self.worker_profiles = {} if worker_profiles is None else worker_profiles
        self.job_consequence_verifier, self.job_plan_validator = job_consequence_verifier, job_plan_validator
        self.human_global_capabilities = human_global_capabilities

    def validate_plan(self, context, descriptor, plan, uow):
        if context.job_id is not None:
            if self.job_plan_validator is None:
                raise DomainError("policy_denied", "Exact job output validation is not installed")
            self.job_plan_validator(context, descriptor, plan, uow)

    def worker_profile(self, principal_id, uow):
        profile = _ask(self.worker_profiles, principal_id, uow)
        if not isinstance(profile, WorkerProfile):
            raise NotInEffect("policy_denied", "No registered worker policy grants this operation")
        validate_modes(profile.operations, self.registry)
        return profile

    @staticmethod
    def _principal(principal_id, uow):
        row = uow.repository("principals").get(principal_id)
        if row and row["active"]:
            return Principal(row["id"], row["kind"], row["display_name"])
        # The worker of a program is switched off and on with its extension, an agent for good.
        kind = NotInEffect if row and row["kind"] == "system" else DomainError
        raise kind("invalid_principal", "Principal is missing or inactive")

    def refresh_context(self, context, uow):
        return _once(uow, ("refreshed_context", id(self), context), lambda: self._refreshed(context, uow))

    def _refreshed(self, context, uow):
        principal = self._principal(context.principal_id, uow)
        if principal.kind != context.principal_kind:
            raise DomainError("invalid_principal", "Principal kind changed")
        require_active_project(uow.connection, context.project_id)
        context = replace(context, principal=principal)
        if principal.kind == "agent":
            if self.agent_resolver is None:
                raise DomainError("policy_denied", "Agent profile resolver is not installed")
            return self.agent_resolver.refresh_invocation_context(context, uow)
        projects, capabilities, revisions = context.allowed_project_ids, context.global_capabilities, {}
        if principal.kind == "human":
            projects &= owner_project_ids(uow.connection, principal.id)
            if self.human_global_capabilities is not None:
                capabilities = _ask(self.human_global_capabilities, principal.id, uow, ())
        else:
            if principal.kind == "system":
                profile = self.worker_profile(principal.id, uow)
                if context.source != "worker":
                    raise DomainError("forbidden", "Worker principals require the internal worker interface")
                projects, capabilities = profile.project_ids, profile.global_capabilities
                revisions = dict.fromkeys(("profile_revision", "policy_revision"), profile.revision)
            projects &= active_project_ids(uow.connection)
        context = replace(context, allowed_project_ids=projects, global_capabilities=capabilities, **revisions)
        if context.review_project_id and context.review_project_id not in projects:
            raise DomainError("forbidden", "Review project is no longer authorized")
        return context.select_project(context.project_id)

    def context_for(self, principal_id, *, project_id, review_project_id, uow, initiated_by_principal_id=None,
                    request_id=None, job_id=None, source=None):
        """The context of a principal that is not calling now, such as the proposer of a stored plan."""
        actor, values = self._principal(principal_id, uow), {}
        if request_id is not None:
            values["request_id"] = request_id
        if actor.kind == "human":
            project_id = project_id or review_project_id
            values["allowed_project_ids"] = owner_project_ids(uow.connection, actor.id)
        return self.refresh_context(InvocationContext(
            actor, source=source or {"agent": "mcp", "system": "worker", "human": "dashboard"}[actor.kind], project_id=project_id,
            review_project_id=review_project_id, initiated_by_principal_id=initiated_by_principal_id, job_id=job_id, **values), uow)

    def _agent_basis(self, context, uow):
        basis = self.agent_resolver.policy_basis(context, uow)
        if not isinstance(basis, AgentPolicyBasis):
            raise DomainError("invalid_policy", "Agent resolver returned an invalid policy basis")
        return basis

    def _agent_decision(self, context, descriptor, evidence, uow):
        host = self.agent_resolver
        if host is None:
            return PolicyDecision("deny", "fallback")
        basis = _once(uow, ("agent_policy_basis", context.principal_id), lambda: self._agent_basis(context, uow))
        in_global = descriptor.global_capability and context.project_id is None
        decision = resolve_operation_policy(descriptor.name, basis.defaults, basis.overrides, self.registry, rules=self.rules,
                                            role_id=basis.role["id"], scope="global" if in_global else "project")
        if descriptor.plugin_requirement and not host.plugin_declares(context, basis, descriptor, uow):
            return PolicyDecision("deny", "plugin_unavailable")
        available = getattr(host, "operation_available", None)
        if available is not None and not available(context, basis, descriptor, uow):
            return PolicyDecision("deny", "not_in_effect")
        binding = {"profile_revision": basis.revision, "role": basis.role, **evidence, "plugin_requirement": descriptor.plugin_requirement}
        if decision.mode == "deny" and "refusal" in decision.binding:
            binding["refusal"] = decision.binding["refusal"]
        return replace(decision, binding=binding)

    @staticmethod
    def _human_decision(context, descriptor, evidence, uow):
        installation = uow.repository("installation").get("service")
        owns = installation and installation["owner_principal_id"] == context.principal_id
        if descriptor.name == "project_archive":
            return PolicyDecision("signoff" if owns else "deny", "project_archive_owner_approval")
        if descriptor.global_capability and context.project_id is None:
            if owns:
                return PolicyDecision("allow", "installation_owner", {"installation_revision": installation["revision"], **evidence})
            return PolicyDecision("deny", "installation_owner_required")
        if owner_may_act(uow.connection, context.principal_id, context.project_id):
            return PolicyDecision("allow", "owner", evidence)
        return PolicyDecision("deny", "owner_required")

    def resolve(self, context, descriptor, targets, uow):
        context = self.refresh_context(context, uow)
        for target in targets:
            project = getattr(target, "resource", target).project_id
            if project and project not in context.allowed_project_ids:
                raise DomainError("forbidden", "Prepared resource is outside current scope")
        if descriptor.global_capability and descriptor.global_capability_selected(context.global_capabilities) is None:
            raise DomainError("forbidden", "Global capability is not granted")
        if descriptor.owner_only:
            return PolicyDecision("deny", "owner_only")
        evidence = descriptor.global_capability_evidence(context.global_capabilities)
        if context.principal_kind == "human":
            return self._human_decision(context, descriptor, evidence, uow)
        if context.principal_kind == "agent":
            return self._agent_decision(context, descriptor, evidence, uow)
        return self._worker_decision(context, descriptor, evidence, targets, uow)

    def _worker_decision(self, context, descriptor, evidence, targets, uow):
        profile, initiator_id = self.worker_profile(context.principal_id, uow), context.initiated_by_principal_id
        mode = resolve_operation_policy(descriptor.name, profile.operations, {}, self.registry, rules=self.rules).mode
        binding, proof = {"worker_revision": profile.revision, **evidence}, None
        if self.job_consequence_verifier is not None and (context.job_id or initiator_id):
            proof = self.job_consequence_verifier(context, descriptor, targets, uow)
        if proof is not None:
            digest = proof.get("definition_digest") if isinstance(proof, Mapping) else None
            if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) or not context.job_id
                    or proof.get("job_id") != context.job_id):
                raise DomainError("invalid_policy", "Job consequence proof must bind this trusted job and its definition")
            binding["job_consequence"] = proof
        elif initiator_id:
            initiator = uow.repository("principals").get(initiator_id)
            if initiator is None:
                raise DomainError("invalid_principal", "Initiating principal is missing")
            if initiator["kind"] == "agent":
                # Without proof the worker may do no more than the agent that asked for the work.
                original = self.context_for(initiator_id, project_id=context.project_id, review_project_id=context.review_project_id, uow=uow)
                other = self.resolve(original, descriptor, targets, uow)
                binding["initiator"] = {"principal_id": initiator_id, "mode": other.mode, "binding": other.binding}
                mode = next(strictest for strictest in ("deny", "signoff", "allow") if strictest in (mode, other.mode))
        return PolicyDecision(mode, "worker_and_initiator" if "initiator" in binding else "worker_profile", binding)

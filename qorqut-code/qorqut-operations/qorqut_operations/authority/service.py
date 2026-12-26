"""Owner grants: one exact instruction of the installation owner lets one executor carry out one exact effect once.

Off until ``AuthorityLedger.enable``. From then on every write of a governed principal is held unless the host gave the gate an
adapter for its operation and a grant matches the plan. These are host calls: no tool reaches them, and neither an answer nor an
interpretation of what the owner said is a grant."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json

from qorqut_operations.contracts import ChangeSet, DomainError, canonical_bytes, canonical_hash, plain, utc_now
from qorqut_operations.global_agents import global_profile
from .schema import TABLES

EPOCH = 1
TASK_TITLE_BINDING = "owner_authority_task_title"


def _json(value):
    return canonical_bytes(value).decode()


def _require(valid, code, message, **more):
    if not valid:
        raise DomainError(code, message, **more)


def _nonblank(**values):
    for name, value in values.items():
        _require(isinstance(value, str) and value.strip(), "validation_error", f"{name} must be nonblank")


def _by_id(uow, table, identity):
    return uow.connection.execute(f"SELECT * FROM {table} WHERE id=?", (identity,)).fetchone()


def worker_claim(context):
    """Who executes, as stored with a grant and compared byte for byte: another session or profile revision does not match."""
    claim = {name: getattr(context, name) for name in ("principal_id", "profile_revision", "session_registration_id")}
    # Always null; grants of an earlier version hold these names.
    return claim | dict.fromkeys(("delegation_binding_id", "delegation_assignment_id", "delegation_generation"))


def manifest_for_plan(plan):
    return {"operation": plan.operation_name, "version": plan.operation_version, "namespace": plan.target_namespace,
            **{name: plain(getattr(plan, name)) for name in ("arguments", "expected_targets", "changes")}}


class AuthorityLedger:
    @staticmethod
    def owner(context, uow):
        uow.require_write()
        installation, principal = _by_id(uow, "installation", "service"), _by_id(uow, "principals", context.principal_id)
        _require(context.principal_kind == "human" and installation and installation["owner_principal_id"] == context.principal_id
                 and principal and principal["kind"] == "human" and principal["active"], "owner_authority_required",
                 "Only the authenticated installation owner may grant or revise authority")

    @classmethod
    def enable(cls, context, uow, *, mode="hold"):
        """There is no way back to off."""
        cls.owner(context, uow)
        _require(mode in ("enforce", "hold"), "validation_error", "An enabled lane is enforce or hold, never permissive off")
        uow.connection.execute("INSERT INTO owner_authority_rollout VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET mode=excluded.mode",
                               ("service", mode, EPOCH, context.principal_id, utc_now()))

    @classmethod
    def revise_scope(cls, context, uow, *, scope_id, expected_revision, source_ref, held=True):
        """The new revision, which ends every earlier grant of the scope."""
        cls.owner(context, uow)
        _nonblank(scope_id=scope_id, source_ref=source_ref)
        _require(type(expected_revision) is int and expected_revision >= 0 and type(held) is bool,
                 "validation_error", "Scope revisions and hold state must be explicit")
        _require(AuthorityGate.scope_revision(scope_id, uow) == expected_revision,
                 "authority_conflict", "The owner authority revision changed")
        revision = expected_revision + 1
        uow.connection.execute(
            "INSERT INTO owner_authority_scopes VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,"
            "held=excluded.held,owner_principal_id=excluded.owner_principal_id,source_ref=excluded.source_ref,updated_at=excluded.updated_at",
            (scope_id, revision, int(held), context.principal_id, source_ref, utc_now()))
        return revision

    @classmethod
    def grant(cls, context, uow, *, grant_id, scope_id, expected_revision, effect_id, executor_id,
              operation_name, target_namespace, manifest, claim, source_ref, instruction):
        cls.owner(context, uow)
        _nonblank(grant_id=grant_id, scope_id=scope_id, effect_id=effect_id, executor_id=executor_id, source_ref=source_ref)
        text = instruction.get("text") if isinstance(instruction, dict) else None
        _require(isinstance(text, str) and text.strip() and instruction.get("kind") == "explicit_owner_instruction",
                 "owner_authority_required", "A resolved explicit owner instruction is required")
        _require(isinstance(manifest, dict) and isinstance(claim, dict) and claim.get("principal_id") == executor_id
                 and (manifest.get("operation"), manifest.get("namespace")) == (operation_name, target_namespace),
                 "validation_error", "Grant must bind its exact manifest and authenticated executor claim")
        scope = _by_id(uow, "owner_authority_scopes", scope_id)
        _require(scope and scope["revision"] == expected_revision and not scope["held"],
                 "authority_held", "Current owner scope is held or superseded")
        values = {"id": grant_id, "scope_id": scope_id, "authority_revision": expected_revision, "effect_id": effect_id,
                  "executor_id": executor_id, "operation_name": operation_name, "target_namespace": target_namespace,
                  "manifest_digest": canonical_hash(manifest), "manifest_json": _json(manifest), "worker_claim_json": _json(claim),
                  "epoch": EPOCH, "owner_principal_id": context.principal_id, "source_ref": source_ref,
                  "instruction_json": _json(instruction)}
        if earlier := _by_id(uow, "owner_authority_grants", grant_id):
            _require(all(earlier[name] == value for name, value in values.items()),
                     "idempotency_conflict", "A grant ID cannot authorize different work")
            return dict(earlier)
        taken = uow.connection.execute("SELECT 1 FROM owner_authority_grants WHERE effect_id=?", (effect_id,)).fetchone()
        _require(not taken, "idempotency_conflict", "An effect already has its one authorization")
        values["created_at"] = utc_now()
        uow.connection.execute(f"INSERT INTO owner_authority_grants ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                               tuple(values.values()))
        return values

    @staticmethod
    def valid(uow, grant, *, manifest, claim, epoch=EPOCH):
        owner = uow.connection.execute(
            "SELECT 1 FROM installation i JOIN principals p ON p.id=i.owner_principal_id "
            "WHERE i.id='service' AND p.active=1 AND p.kind='human' AND p.id=?", (grant["owner_principal_id"],)).fetchone()
        executor = global_profile(uow.connection, grant["executor_id"])
        _require(owner and executor and executor["revision"] == claim.get("profile_revision"),
                 "authority_conflict", "Owner or executor authority is no longer current")
        scope = _by_id(uow, "owner_authority_scopes", grant["scope_id"])
        _require(scope and not scope["held"] and scope["revision"] == grant["authority_revision"],
                 "authority_held", "Owner scope was held or superseded")
        _require((grant["epoch"], grant["manifest_digest"], grant["worker_claim_json"])
                 == (epoch, canonical_hash(manifest), _json(claim)),
                 "authority_conflict", "Effect manifest or authenticated worker claim changed")

    @classmethod
    def admit(cls, uow, grant_id, *, manifest, claim, epoch=EPOCH):
        """Spends the grant and returns its effect id. An effect is admitted once, whatever became of it."""
        uow.require_write()
        grant = _by_id(uow, "owner_authority_grants", grant_id)
        _require(grant, "owner_authority_required", "No exact owner grant exists")
        cls.valid(uow, grant, manifest=manifest, claim=claim, epoch=epoch)
        effect_id, now = grant["effect_id"], utc_now()
        if earlier := _by_id(uow, "owner_authority_effects", effect_id):
            raise DomainError("effect_already_admitted", "Effect already admitted; reconcile its existing receipt",
                              details={"effect_state": earlier["state"], "effect_id": effect_id})
        uow.connection.execute(
            "INSERT INTO owner_authority_effects VALUES(?,?,?,?,?,'in_flight',NULL,?,?)",
            (effect_id, grant_id, grant["authority_revision"], grant["manifest_digest"], grant["worker_claim_json"], now, now))
        return effect_id

    @classmethod
    def finish(cls, uow, effect_id, *, claim, state, receipt):
        """Settles an admitted effect; ``unknown`` can still be settled later."""
        uow.require_write()
        _require(state in ("succeeded", "failed", "unknown"), "validation_error", "Effect result must be succeeded, failed or unknown")
        effect = _by_id(uow, "owner_authority_effects", effect_id)
        _require(effect and effect["state"] in ("in_flight", "unknown"), "authority_conflict", "Effect is missing or already settled")
        grant = _by_id(uow, "owner_authority_grants", effect["grant_id"])
        cls.valid(uow, grant, manifest=json.loads(grant["manifest_json"]), claim=claim)
        _require(receipt or state != "succeeded", "validation_error", "Successful effects require evidence")
        uow.connection.execute("UPDATE owner_authority_effects SET state=?,receipt_json=?,updated_at=? WHERE id=?",
                               (state, None if receipt is None else _json(receipt), utc_now(), effect_id))


@dataclass(frozen=True)
class TransactionalAdapter:
    """The host's statement that the records of this operation may be written under a grant. Never for I/O or a queued job."""

    operation_name: str
    epoch: int = EPOCH


class TaskTitleAdapter(TransactionalAdapter):
    """Admits the change of one Global Task's title, granted by the owner's approval of its Signoff."""

    def __init__(self):
        super().__init__("tasks_update")

    @staticmethod
    def supports_context(context):
        # No session is asked for: an approved change is applied by the Signoff worker in the agent's name.
        return context.principal_kind == "agent" and context.project_id is context.job_id is context.initiated_by_principal_id is None

    @staticmethod
    def supports_arguments(arguments):
        arguments = plain(arguments)
        changes = arguments.get("changes")
        return (arguments.keys() <= {"scope", "task_id", "changes"} and arguments.get("scope", "global") == "global"
                and isinstance(changes, dict) and changes.keys() == {"title"})

    @classmethod
    def supports(cls, plan):
        arguments = plain(plan.arguments)
        if ((plan.operation_name, plan.target_namespace, len(plan.changes)) != ("tasks_update", "global", 1)
                or not cls.supports_arguments(arguments)):
            return False
        effect, = plan.changes
        resource, values = effect.resource, effect.values
        return ((effect.kind, effect.action, effect.operation_name) == ("record", "update", None)
                and (resource.resource_type, resource.resource_id, resource.project_id) == ("tasks", arguments.get("task_id"), None)
                and values.keys() == {"title", "updated_at"} and values["title"] == arguments["changes"]["title"]
                and any(target.resource == resource and target.exists and target.revision is not None
                        for target in plan.expected_targets))

    @staticmethod
    def scope(plan):
        return f"task:global:{plan.arguments['task_id']}:title"


def _title_binding(plan, executor_id):
    """What ``stamp_proposal`` recorded in the plan, unless it does not fit the plan and its executor."""
    binding = plain(plan.policy_binding.get(TASK_TITLE_BINDING))
    fits = (isinstance(binding, dict) and type(binding.get("scope_revision")) is int and binding["scope_revision"] >= 0
            and (binding.get("epoch"), binding.get("scope"), binding.get("executor_id"))
            == (EPOCH, TaskTitleAdapter.scope(plan), executor_id))
    return binding if fits else None


class AuthorityGate:
    def __init__(self, database, adapters=()):
        self.database, adapters = database, tuple(adapters)
        if any(type(adapter) not in (TransactionalAdapter, TaskTitleAdapter) for adapter in adapters):
            raise TypeError("Authority adapters are trusted typed host contributions")
        self.adapters = {adapter.operation_name: adapter for adapter in adapters}
        if len(self.adapters) != len(adapters):
            raise ValueError("Duplicate authority adapter")

    def rollout(self, uow):
        return _by_id(uow, TABLES[0], "service") if TABLES[0] in self.database.assembly.tables else None

    def governed(self, context, uow):
        if context.principal_kind not in ("system", "agent") or self.rollout(uow) is None:
            return False
        if context.principal_kind == "system":
            return True
        found = global_profile(uow.connection, context.principal_id)
        return found is not None and found["profile"]["role"]["id"] in ("ordubashy", "session")

    def guard_job(self, uow):
        """Holds every queued job once the lane is enabled: who queued one is no grant for what it does."""
        _require(self.rollout(uow) is None, "authority_held",
                 "Queued effect has no compatible owner-authority adapter; preserve and reconcile its current intent")

    def guard(self, context, descriptor, uow, *, plan=None, arguments=None):
        """Whether the write is governed; a governed one that no adapter covers is refused."""
        if descriptor.effect_kind == "read" or not self.governed(context, uow):
            return False
        rollout, adapter = self.rollout(uow), self.adapters.get(descriptor.name)
        _require((rollout["mode"], rollout["epoch"]) == ("enforce", EPOCH) and adapter and adapter.epoch == EPOCH
                 and descriptor.effect_kind == "records" and descriptor.external is None and not descriptor.transport_only
                 and descriptor.signoff_category != "platform_action", "authority_held",
                 "This governed mutation has no enabled, compatible enforcement adapter")
        _require(type(adapter) is not TaskTitleAdapter or adapter.supports_context(context)
                 and (arguments is None or adapter.supports_arguments(arguments)) and (plan is None or adapter.supports(plan)),
                 "authority_held", "This adapter permits only an exact global Task title change by a non-delegated agent")
        _require(plan is None or all(change.kind == "record" for change in plan.changes),
                 "authority_held", "This adapter cannot authorize file, job or provider effects")
        return True

    def needs_owner_signoff(self, context, descriptor, uow):
        return type(self.adapters.get(descriptor.name)) is TaskTitleAdapter and self.governed(context, uow)

    @staticmethod
    def scope_revision(scope, uow):
        row = _by_id(uow, "owner_authority_scopes", scope)
        return row["revision"] if row else 0

    def stamp_proposal(self, context, descriptor, plan, uow):
        """The plan with the state of its owner scope, to which an approval will be held."""
        if not self.needs_owner_signoff(context, descriptor, uow):
            return plan
        self.guard(context, descriptor, uow, plan=plan)
        scope = TaskTitleAdapter.scope(plan)
        return replace(plan, policy_binding={**plan.policy_binding, TASK_TITLE_BINDING: {
            "epoch": EPOCH, "scope": scope, "scope_revision": self.scope_revision(scope, uow),
            "executor_id": context.principal_id, "profile_revision": context.profile_revision}})

    def check_proposal(self, context, descriptor, plan, uow):
        """The plan's policy binding without the owner-authority part."""
        if self.needs_owner_signoff(context, descriptor, uow):
            binding = _title_binding(plan, context.principal_id)
            _require(binding and binding.get("profile_revision") == context.profile_revision,
                     "authority_held", "The proposal needs a fresh Task-title authority binding")
        else:
            # Another role or adapter does not turn a governed proposal into an ordinary one.
            _require(plan.policy_binding.get(TASK_TITLE_BINDING) is None,
                     "authority_held", "The proposal is outside its original owner-authority lane")
        return {name: value for name, value in plan.policy_binding.items() if name != TASK_TITLE_BINDING}

    def proposal_binding(self, row, uow, *, for_hold=False):
        """The plan and authority binding of a waiting ``signoffs`` row that is a governed title change, else None. Works without
        the adapter, so that a hold can always be written; ``for_hold`` also takes a replaced proposal."""
        waits = row["state"] in ("pending", "approved") and not row["superseded_by_id"] or for_hold and row["superseded_by_id"]
        if (not waits or (row["category"], row["operation_name"]) != ("internal_change", "tasks_update") or not row["change_set"]
                or TASK_TITLE_BINDING not in (row["policy_binding_json"] or {}) or self.rollout(uow) is None):
            return None
        plan = ChangeSet.from_bytes(row["change_set"], expected_hash=row["payload_hash"])
        binding = _title_binding(plan, row["proposer_principal_id"]) if TaskTitleAdapter.supports(plan) else None
        return (plan, binding) if binding and plan.principal_id == row["proposer_principal_id"] else None

    def hold_private_comment(self, owner, source, message_id, uow):
        """Holds the scope of the proposal that a private owner message is about, without reading the message."""
        if self.rollout(uow) is None:
            return
        row = uow.repository("signoffs", project_id=source["project_id"]).get(source["id"], required=True)
        if bound := self.proposal_binding(row, uow, for_hold=True):
            # The scope of this very proposal, never that of its replacement, which may name another Task.
            scope = TaskTitleAdapter.scope(bound[0])
            AuthorityLedger.revise_scope(owner, uow, scope_id=scope, expected_revision=self.scope_revision(scope, uow),
                                         source_ref=f"private_owner_message:{message_id}")

    def resolve_submission(self, owner, row, decision, uow, *, executor=None, plan_conflicted=False):
        """``decision`` with what the owner's submission did to the scope of a governed proposal: only a bare approval of the
        current card grants, and any other input holds the scope."""
        bound = self.proposal_binding(row, uow)
        if bound is None:
            return decision
        (plan, binding), ledger = bound, AuthorityLedger
        ledger.owner(owner, uow)
        submission = _by_id(uow, "signoff_submissions", decision.get("submission_id"))
        expected = {"principal_id": owner.principal_id, "principal_kind": "human", "principal_role": "owner", "channel": owner.source,
                    "request_id": owner.request_id, "signoff_id": row["id"], "proposal_revision": row["proposal_revision"],
                    "status_revision": row["status_revision"], "payload_hash": plan.payload_hash, "draft_revision": None}
        _require(submission and all(submission[name] == value for name, value in expected.items()),
                 "owner_authority_required", "Canonical owner submission does not match this exact proposal")
        payload = json.loads(submission["payload_json"])
        words = payload.get("feedback")
        approves = (submission["input_kind"] == "decision" and payload == {"decision": "approve", "feedback": words}
                    and (words is None or isinstance(words, str) and not words.strip()))
        scope, source = TaskTitleAdapter.scope(plan), f"signoff_submission:{submission['id']}"
        revision, rollout = self.scope_revision(scope, uow), self.rollout(uow)
        revise = {"scope_id": scope, "expected_revision": revision, "source_ref": source}
        resolution = {"state": "held"}
        if approves and plan_conflicted:
            # The click was on an outdated card: it neither grants nor holds.
            resolution["reason"] = "The prepared Task or its authority changed; prepare a fresh review"
        elif (not approves or plan_conflicted or executor is None or owner.source not in ("dashboard", "worker")
              or type(self.adapters.get(plan.operation_name)) is not TaskTitleAdapter
              or (rollout["mode"], rollout["epoch"]) != ("enforce", EPOCH)):
            revision = ledger.revise_scope(owner, uow, **revise)
            resolution["reason"] = "This owner input needs exact clarification before the Task can be renamed"
        elif revision != binding["scope_revision"]:
            resolution["reason"] = "Owner scope changed after this proposal; prepare a fresh review"
        else:
            _require(TaskTitleAdapter.supports_context(executor) and (binding["executor_id"], binding["profile_revision"])
                     == (executor.principal_id, executor.profile_revision),
                     "authority_held", "The proposal executor changed; prepare a fresh Task-title review")
            revision = ledger.revise_scope(owner, uow, **revise, held=False)
            grant = ledger.grant(
                owner, uow, grant_id=f"submission:{submission['id']}", scope_id=scope, expected_revision=revision,
                effect_id=f"signoff:{row['id']}", executor_id=executor.principal_id, operation_name=plan.operation_name,
                target_namespace=plan.target_namespace, manifest=manifest_for_plan(plan), claim=worker_claim(executor),
                source_ref=source, instruction={
                    "kind": "explicit_owner_instruction", "text": "Approve this exact Task title change",
                    "submission_id": submission["id"], "proposal_revision": row["proposal_revision"], "payload_hash": plan.payload_hash})
            resolution = {"state": "granted", "grant_id": grant["id"]}
        return {**decision, "authority_resolution": {**resolution, "authority_revision": revision, "scope_id": scope}}

    def admit_plan(self, context, descriptor, plan, uow, *, signoff_id=None):
        if not self.guard(context, descriptor, uow, plan=plan):
            return None
        manifest, claim = manifest_for_plan(plan), worker_claim(context)
        if self.needs_owner_signoff(context, descriptor, uow):
            grant = self._signoff_grant(plan, signoff_id, uow)
            _require(grant, "owner_authority_required", "This exact Signoff has no canonical owner-authority grant")
        else:
            current = []
            for row in uow.connection.execute(
                    "SELECT * FROM owner_authority_grants WHERE executor_id=? AND operation_name=? AND target_namespace=? "
                    "AND manifest_digest=? ORDER BY created_at DESC,id",
                    (context.principal_id, descriptor.name, plan.target_namespace, canonical_hash(manifest))).fetchall():
                try:
                    AuthorityLedger.valid(uow, row, manifest=manifest, claim=claim)
                    current.append(row)
                except DomainError:
                    pass
            _require(len(current) == 1, "owner_authority_required",
                     "One current exact owner grant is required; answers and manager assent are not authority")
            grant, = current
        return AuthorityLedger.admit(uow, grant["id"], manifest=manifest, claim=claim)

    @staticmethod
    def _signoff_grant(plan, signoff_id, uow):
        """The grant that the owner's approval of this very Signoff made, never one of a proposal that looks the same."""
        row = uow.repository("signoffs", project_id=plan.review_project_id).get(signoff_id) if signoff_id else None
        decision = row and row["decision_json"] or {}
        resolution = decision.get("authority_resolution") or {}
        if not row or row["state"] != "approved" or resolution.get("state") != "granted":
            return None
        return uow.connection.execute(
            "SELECT g.* FROM owner_authority_grants g JOIN signoff_submissions s "
            "ON g.source_ref='signoff_submission:' || s.id AND s.principal_id=g.owner_principal_id "
            "WHERE g.id=? AND g.effect_id=? AND g.scope_id=? AND s.id=? AND s.signoff_id=? AND s.proposal_revision=? "
            "AND s.payload_hash=? AND s.principal_kind='human' AND s.principal_role='owner' AND s.input_kind='decision'",
            (resolution.get("grant_id"), f"signoff:{signoff_id}", TaskTitleAdapter.scope(plan), decision.get("submission_id"),
             signoff_id, row["proposal_revision"], plan.payload_hash)).fetchone()

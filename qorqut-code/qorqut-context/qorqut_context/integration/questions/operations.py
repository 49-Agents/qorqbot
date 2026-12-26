from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
import hashlib
import sqlite3
import threading

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, PreviewResource, plain

from .store import (ACTIONS, KINDS, MAX_LIMIT, QuestionConflict, QuestionError, QuestionNotFound, QuestionStore,
                    QuestionStoreError, normalize_mutation)

READ = "context_questions"
EDIT = "context_question_edit"
AUTHORITY = "context_edit"
_EXPOSURE = frozenset({"mcp", "worker"})
ENTRIES = (CatalogEntry(READ, False, "read", _EXPOSURE), CatalogEntry(EDIT, False, "compound", _EXPOSURE))
OUTCOME_LIMIT = 256

_ACTION = {"enum": list(ACTIONS)}
_KIND = {"enum": list(KINDS)}
_QUESTION_ID = {"type": "string", "minLength": 1, "maxLength": 64}
_CONTEXT_ID = {"type": "string", "pattern": "^[a-z0-9]{5}$"}


def _links(identifier, **bounds):
    return {"type": "array", "items": schema({"kind": _KIND, "id": identifier}, ("kind", "id")), **bounds}


READ_INPUT = schema({
    "action": {"enum": ["list", "get"]}, "question_id": _QUESTION_ID, "related_kind": _KIND, "related_id": _CONTEXT_ID,
    "offset": {"type": "integer", "minimum": 0, "maximum": 1_000_000},
    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT}}, ("action",))
READ_OUTPUT = schema({"items": {"type": "array"}, "question": {"type": "object"},
                      "next_offset": {"type": ["integer", "null"]}})
EDIT_INPUT = schema({
    "action": _ACTION, "question_id": _QUESTION_ID, "text": {"type": "string", "minLength": 1, "maxLength": 20000},
    "related": _links(_CONTEXT_ID, maxItems=20)}, ("action",))
_EDITED = {"action": _ACTION, "question_id": _QUESTION_ID, "applied": {"type": "boolean"}, "replayed": {"type": "boolean"},
           "related": _links({"type": "string", "minLength": 1})}
EDIT_OUTPUT = schema(_EDITED, tuple(_EDITED))


def _unusable(error):
    return DomainError("operation_unavailable", "The question store cannot be used now; retry the same request",
                       retryable=True, details={"reason": type(error).__name__})


@contextmanager
def _store_errors():
    try:
        yield
    except (sqlite3.Error, OSError, QuestionStoreError) as error:
        raise _unusable(error) from error
    except QuestionError as error:
        code = {QuestionNotFound: "not_found", QuestionConflict: "conflict"}.get(type(error), "validation_error")
        raise DomainError(code, str(error)) from error


class QuestionAuthority:
    """The questions follow the policy of ``context_edit``: whoever is denied that cannot use them either."""

    def __init__(self, application, learning_applier_role):
        if not isinstance(learning_applier_role, str) or not learning_applier_role:
            raise ValueError("The question authority needs the host's Learning Applier role ID")
        self.application, self.learning_applier_role = application, learning_applier_role

    @property
    def descriptor(self):
        return self.application.registry.get(AUTHORITY)

    def current(self, ctx, uow):
        return self.application.policy.refresh_context(ctx, uow)

    def check(self, ctx, uow):
        current = self.current(ctx, uow)
        if current.project_id:
            refusal = "Context questions are Global; no project can be selected"
        elif current.principal_kind == "human":
            owner = (uow.repository("installation").get("service") or {}).get("owner_principal_id")
            refusal = owner != current.principal_id and "Only the installation owner may use Context questions"
        elif current.principal_kind == "agent":
            role = getattr(current.role_artifact_ref, "id", None)
            refusal = role != self.learning_applier_role and "Only the Learning Applier may use Context questions"
        else:
            refusal = "Only the owner or the Learning Applier may use Context questions"
        if refusal:
            raise DomainError("forbidden", refusal)
        self.application.authorize(current, self.descriptor, (), uow, namespace="global")
        return current


class ContextQuestionOperations:
    def __init__(self, application, open_store: Callable[[], QuestionStore], *, learning_applier_role: str):
        self.application, self.open_store = application, open_store
        self.authority = QuestionAuthority(application, learning_applier_role)
        # Results between ``external`` and ``apply``, by the payload hash of the plan.
        self.outcomes = OrderedDict()
        self.lock = threading.Lock()
        self._store = None

    @property
    def store(self) -> QuestionStore:
        if self._store is None:
            try:
                self._store = self.open_store()
            except ValueError as error:
                raise _unusable(error) from error
        return self._store

    def register(self, registry):
        def add(entry, given, returned, description, **handlers):
            registry.register(OperationDescriptor(
                entry.name, given, returned, effect_kind=entry.effect_kind, description=instruction_text(description),
                supports_signoff=False, scope_kinds={"global"}, exposure=entry.exposure,
                global_capability="read_global_context", resolve_namespace=lambda ctx, args: "global", **handlers))

        reads, edits = ENTRIES
        add(reads, READ_INPUT, READ_OUTPUT, "operations-learning-applier-and-owner-only-list-open-context",
            read=lambda ctx, args, options, uow: self.read(ctx, args, uow))
        add(edits, EDIT_INPUT, EDIT_OUTPUT, "operations-learning-applier-and-owner-only-create-update-or",
            prepare=self.prepare, external=self.external, apply=self.apply,
            validate_targets=lambda ctx, plan, uow: self.authority.check(ctx, uow),
            replay_validator=lambda ctx, args, result, uow: self.authority.check(ctx, uow))
        return self

    def read(self, ctx, args, uow):
        self.authority.check(ctx, uow)
        given = plain(args)
        if given.pop("action") == "list":
            if "question_id" in given:
                raise DomainError("validation_error", "list does not take a question_id")
            with _store_errors():
                return self.store.list(**given)
        if set(given) != {"question_id"}:
            raise DomainError("validation_error", "get takes exactly a question_id")
        with _store_errors():
            question = self.store.read(given["question_id"])
        if question is None:
            raise DomainError("not_found", "No such open question")
        return {"question": question}

    @staticmethod
    def change(arguments):
        given = plain(arguments)
        with _store_errors():
            return normalize_mutation(given["action"], *map(given.get, ("question_id", "text", "related")))

    def prepare(self, ctx, args, options, uow):
        self.authority.check(ctx, uow)
        self.change(args)
        plan = PlanBuilder(ctx, EDIT, args, "Context question change", namespace="global", affected_scope={"kind": "global"})
        request = hashlib.sha256(f"{ctx.principal_id}:{options.idempotency_key}".encode()).hexdigest()
        plan.resources.append(PreviewResource("context_question_request", request, "Question store request identity"))
        plan.effects.append("Changes the external question store only; the published Context, its graph and notes are not changed.")
        return plan.build()

    def external(self, ctx, plan):
        change = self.change(plan.arguments)
        with self.application.database.read() as uow:
            self.authority.check(ctx, uow)
        with _store_errors():
            outcome = self.store.mutate(plan.preview["resources"][0]["resource_id"], change.pop("action"), **change)
        with self.lock:
            self.outcomes[plan.payload_hash] = outcome
            while len(self.outcomes) > OUTCOME_LIMIT:
                self.outcomes.popitem(last=False)

    def apply(self, ctx, plan, uow):
        self.authority.check(ctx, uow)
        with self.lock:
            outcome = self.outcomes.pop(plan.payload_hash, None)
        if outcome is None:
            raise DomainError("operation_unavailable", "The question change was not performed; retry it with the same "
                              "idempotency key", retryable=True)
        return outcome

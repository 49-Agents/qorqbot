from collections.abc import Mapping
from dataclasses import dataclass, field

from qorqut_operations.application.registry import check_schema_cached, schema_errors
from qorqut_operations.contracts import DomainError, _check, _convert, canonical_hash, freeze, new_id, plain


@dataclass(frozen=True)
class Program:
    """``run`` and ``recover`` are called with the ``JobControl`` and the job's arguments, and return a ``ProgramResult`` or
    ``ProgramPending``. ``recover`` takes the place of ``run`` when an ``external`` program is attempted again."""

    id: str
    version: int
    input_schema: Mapping
    run: object
    permissions: Mapping = field(default_factory=dict)  # operation -> policy mode of its worker
    outputs: tuple = ()  # operations that its results may name
    resource_types: tuple = ()  # what these outputs may touch
    discretionary: tuple = ()  # operations it may invoke itself while it runs
    global_capabilities: tuple = ()
    unavailable_reason: str | None = None
    timeout_seconds: int = 900
    scope_kinds: tuple = ("project",)
    external: bool = False
    recover: object = None
    # These two are left out of ``definition``, whose digest stored jobs hold. False: only a domain operation may queue it.
    routine_allowed: bool = True
    background_queue: str = "general"

    def __post_init__(self):
        queue = self.background_queue
        _check(isinstance(queue, str) and queue.isascii() and queue.isidentifier(), "Background queue must be an ASCII identifier")
        _check(self.id and type(self.version) is int and self.version > 0, "Programs require a stable ID and positive definition version")
        _check(self.run is not None or self.unavailable_reason, "Unavailable programs require an explicit reason")
        _check(not self.external or callable(self.recover), "External programs require an explicit recovery implementation")
        check_schema_cached(self.input_schema)
        _convert(self, freeze, "input_schema", "permissions")

    @property
    def definition(self):
        value = {name: plain(getattr(self, name)) for name in (
            "id", "version", "input_schema", "permissions", "outputs", "resource_types", "discretionary", "global_capabilities",
            "timeout_seconds", "scope_kinds", "external", "unavailable_reason")}
        return {**value, "digest": canonical_hash(value)}

    def validate(self, arguments):
        errors = sorted(schema_errors(self.input_schema, plain(arguments)), key=lambda error: str(error.path))
        if errors:
            raise DomainError("validation_error", errors[0].message)
        if self.unavailable_reason:
            raise DomainError("operation_unavailable", self.unavailable_reason)


class ProgramRegistry:
    def __init__(self):
        self._programs, self._authority, self._frozen = {}, None, False

    @property
    def frozen(self) -> bool:
        return self._frozen

    def freeze(self) -> "ProgramRegistry":
        self._frozen = True
        return self

    @property
    def authority(self):
        return self._authority

    def bind_authority(self, authority):
        """Once, also after ``freeze``: the ``BackgroundAuthority`` that knows the workers of these programs."""
        _check(self._authority in (None, authority), "Programs are already bound to a background authority")
        self._authority = authority

    def register(self, program):
        _check(not self._frozen, "Program registry is frozen; registration belongs to trusted assembly")
        _check(isinstance(program, Program) and program.id not in self._programs, "Program registration must be unique")
        self._programs[program.id] = program
        return program

    def __iter__(self):
        return iter(self._programs.values())

    def get(self, kind):
        program = self._programs.get(kind)
        return program and {**program.definition, "validate": program.validate}

    def require(self, kind, *, available=True):
        program = self._programs.get(kind)
        reason = program.unavailable_reason if program else "Named background program is not installed"
        if not program or available and reason:
            raise DomainError("operation_unavailable", reason)
        return program

    def job_values(self, context, kind, arguments, uow, *, job_id=None, definition_extra=None):
        program, project = self.require(kind), context.project_id
        program.validate(arguments)
        if ("project" if project else "global") not in program.scope_kinds:
            raise DomainError("forbidden", "Registered program does not support this target scope")
        if self.authority is None:
            raise DomainError("operation_unavailable", "Background authority is not installed")
        worker = self.authority.worker_id(kind, uow)
        self.authority.require_worker(worker, project, uow)
        definition, extra, job_id = program.definition, definition_extra or {}, job_id or new_id()
        if definition.keys() & extra.keys():
            raise DomainError("invalid_plan", "Job attribution cannot replace a registered definition")
        return {"id": job_id, "project_id": project, "target_namespace": f"project:{project}" if project else "global",
                "kind": kind, "principal_id": worker,
                "initiated_by_principal_id": (context.initiated_by_principal_id if context.principal_kind == "system"
                                              else context.principal_id),
                "arguments_json": plain(arguments), "definition_ref_json": definition | extra,
                "dedupe_key": job_id, "state": "queued"}

    def prepare_job(self, builder, uow, kind, arguments, *, definition_extra=None):
        values = self.job_values(builder.ctx, kind, arguments, uow, definition_extra=definition_extra)
        builder.record("jobs", values["id"], None, values)
        builder.effects.append("Queues a registered background program; never launches an agent.")
        return values["id"]


@dataclass(frozen=True)
class ProgramResult:
    """``outputs`` are ``{"operation", "arguments", "options"?}``, invoked in order; a ``completion_error`` fails the job after them."""

    outputs: tuple = ()
    data: Mapping = field(default_factory=dict)
    usage: Mapping = field(default_factory=dict)
    cost_usd: float = 0.0
    completion_error: Mapping | None = None

    def to_dict(self):
        result = plain(self)
        if self.completion_error is None:
            del result["completion_error"]
        return result


@dataclass(frozen=True)
class ProgramPending:
    retry_after: int = 30

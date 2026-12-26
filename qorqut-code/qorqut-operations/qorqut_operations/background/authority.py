from uuid import UUID, uuid5

from qorqut_operations.contracts import DomainError, canonical_hash
from qorqut_operations.policy.resolver import WorkerProfile
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.storage.assembly import StorageContribution

MANDATORY_DOCUMENTS = frozenset({"pillar", "shared_instruction", "shared_instructions", "mandatory_brief", "agent_instructions"})


def storage_contribution() -> StorageContribution:
    return StorageContribution("background", required_tables=frozenset({"documents"}))


class BackgroundAuthority:
    """Each program works as its own ``system`` principal, whose id follows from the installation and the program."""

    def __init__(self, database, programs):
        self.database, self.programs = database, programs
        programs.bind_authority(self)

    @staticmethod
    def installation(uow):
        row = uow.repository("installation").get("service")
        if row is None:
            raise DomainError("operation_unavailable", "Installation identity has not been migrated")
        return row["installation_id"]

    def worker_id(self, program_id, uow):
        self.programs.require(program_id, available=False)
        return str(uuid5(UUID(self.installation(uow)), "program:" + program_id))

    def register_workers(self, uow, *, reactivate=()):
        return [self.register_worker(program.id, uow, reactivate=program.id in reactivate) for program in self.programs]

    def register_worker(self, program_id, uow, *, reactivate=False):
        """Adds the missing worker of a program. One that was retired stays so unless ``reactivate``."""
        uow.require_write()
        identity, principals = self.worker_id(program_id, uow), uow.repository("principals")
        actor = principals.get(identity)
        if actor is None:
            principals.insert({"id": identity, "kind": "system", "display_name": program_id + " worker"})
        elif actor["kind"] != "system":
            raise DomainError("invalid_principal", "Program principal identity is occupied")
        elif reactivate and not actor["active"]:
            principals.update(identity, {"active": 1}, expected_revision=actor["revision"])
        return identity

    def retire_worker(self, program_id, uow):
        """Whether the worker was active until now. The principal stays: jobs and approvals refer to it."""
        uow.require_write()
        identity, principals = self.worker_id(program_id, uow), uow.repository("principals")
        actor = principals.get(identity)
        active = bool(actor and actor["kind"] == "system" and actor["active"])
        if active:
            principals.update(identity, {"active": 0}, expected_revision=actor["revision"])
        return active

    @staticmethod
    def require_worker(principal_id, project_id, uow):
        actor = uow.repository("principals").get(principal_id)
        if not actor or actor["kind"] != "system" or not actor["active"]:
            raise DomainError("invalid_principal", "Registered program worker is missing or inactive")
        if project_id and project_id not in active_project_ids(uow.connection):
            raise DomainError("forbidden", "Worker cannot act in a project that is missing or archived")

    def worker_profiles(self, principal_id, uow):
        program = next((program for program in self.programs if self.worker_id(program.id, uow) == principal_id), None)
        if program is None:
            return None
        self.require_worker(principal_id, None, uow)
        return WorkerProfile(program.permissions, active_project_ids(uow.connection), program.global_capabilities,
                             int(program.definition["digest"][:15], 16) + 1)

    def _job(self, context, uow):
        """The job, program and frozen outputs that a worker's context truly stands for."""
        if (context.principal_kind, context.source) != ("system", "worker") or context.job_id is None:
            raise DomainError("forbidden", "Declared outputs require an internal job context")
        row = uow.repository("jobs", project_id=context.project_id).get(context.job_id, required=True)
        program = self.programs.require(row["kind"])
        self.require_worker(context.principal_id, context.project_id, uow)
        if (not row["principal_id"] == context.principal_id == self.worker_id(program.id, uow)
                or row["initiated_by_principal_id"] != context.initiated_by_principal_id
                or row["definition_ref_json"].get("digest") != program.definition["digest"]):
            raise DomainError("policy_denied", "Job identity or frozen program definition changed")
        if row["state"] not in ("running", "applying", "waiting_signoff", "succeeded", "failed"):
            raise DomainError("policy_denied", "Job is not authorized to apply outputs")
        result = row["result_json"] or {}
        outputs = result.get("outputs", [])
        if outputs and result.get("outputs_hash") != canonical_hash(outputs):
            raise DomainError("invalid_plan", "Stored job output binding is invalid")
        return row, program, outputs

    def verify_consequence(self, context, descriptor, targets, uow):
        if context.job_id is None:
            return None
        row, program, outputs = self._job(context, uow)
        if (descriptor.name in program.discretionary or descriptor.name not in program.permissions
                or not any(output["operation"] in program.outputs for output in outputs)):
            return None
        for target in targets:
            resource = getattr(target, "resource", target)
            # Tags belong to the whole installation, and an Action's projects to the Action itself. Neither can be added to the
            # definitions, whose digests are frozen in stored jobs.
            shared = resource.resource_type == "tags" and resource.project_id is None
            declared = "action_logs" if resource.resource_type == "action_projects" else resource.resource_type
            if (not {declared, resource.resource_type} & {*program.resource_types}
                    or resource.project_id != row["project_id"] and not shared):
                raise DomainError("forbidden", "Job output exceeds its declared resource kinds or project")
        return {"job_id": row["id"], "definition_digest": program.definition["digest"]}

    def validate_plan(self, context, descriptor, plan, uow):
        if context.job_id is None:
            return
        _, program, outputs = self._job(context, uow)
        if descriptor.name in program.discretionary:
            return
        if descriptor.name not in program.outputs:
            raise DomainError("forbidden", "Program cannot originate this project operation")
        digest = canonical_hash(plan.arguments)
        options = [output.get("options", {}) for output in outputs
                   if output["operation"] == descriptor.name and canonical_hash(output["arguments"]) == digest]
        if not options:
            raise DomainError("invalid_plan", "Prepared arguments differ from the exact frozen job output")
        if any("expected_revision" in given for given in options):
            source = plan.arguments.get("document_id", plan.arguments.get("upload_id"))
            revisions = {target.revision for target in plan.expected_targets
                         if (target.resource.resource_type, target.resource.resource_id) == ("documents", source)}
            if not any(given.get("expected_revision") in revisions for given in options):
                raise DomainError("invalid_plan", "Prepared source revision differs from the frozen job output")
        self.verify_consequence(context, descriptor, plan.expected_targets, uow)
        for resource in (change.resource for change in plan.changes if change.resource.resource_type == "documents"):
            document = uow.repository("documents", project_id=resource.project_id).get(resource.resource_id)
            if document and document["kind"] in MANDATORY_DOCUMENTS:
                raise DomainError("forbidden", "Automatic context work cannot change mandatory instructions")

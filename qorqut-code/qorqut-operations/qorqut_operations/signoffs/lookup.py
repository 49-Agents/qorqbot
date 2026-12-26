"""Finds where a Signoff is reviewed, in a project or in Global, by its id alone. A caller finds only what it could read by selecting
that scope itself."""

from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import namespace
from qorqut_operations.records.references import KINDS

# Ends the description of every operation that has ``SignoffLookup`` as its ``locate_scope``.
LOCATED = instruction_text("lookup-pass-signoff-id-alone-its-review-scope-is-found")


class SignoffLookup:
    def __init__(self, service):
        self.service = service

    def __call__(self, ctx, arguments, uow):
        """Runs a call that selects no scope where the Signoff is, and refuses one that selects another project."""
        signoff_id, answers_itself = arguments.get("signoff_id"), "review_project_id" in arguments or arguments.get("scope") == "global"
        if answers_itself or not isinstance(signoff_id, str) or ctx.owner_session_project_id is not None:
            return arguments, None
        if ctx.project_id is not None:
            return self.selected(ctx, arguments, signoff_id, uow), None
        if ctx.review_project_id is not None or "scope" in arguments:
            return arguments, None
        found, project_id = self.place(signoff_id, uow)
        if found and self.view(ctx, signoff_id, project_id, uow):
            return self.located(arguments, project_id)
        raise DomainError("not_found", "Proposal does not exist in any review scope you can reach")

    @staticmethod
    def located(arguments, project_id):
        # The operations read their Global selection from the arguments.
        return arguments if project_id else {**arguments, "scope": "global"}, namespace(project_id)

    @staticmethod
    def place(signoff_id, uow):
        """Whether the Signoff exists, and the project that reviews it (None for Global)."""
        row = uow.connection.execute("SELECT review_project_id FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
        return row is not None, row and row[0]

    def view(self, ctx, signoff_id, project_id, uow):
        """What a caller may know of the Signoff in ``project_id``, its own scope, or None."""
        if project_id is not None and project_id not in ctx.allowed_project_ids:
            return None
        titles = self.service.sources.readable(ctx, [{"signoff_id": signoff_id, "review_project_id": project_id}], uow)
        if signoff_id not in titles:
            return None
        project = uow.repository("projects").get(project_id) if project_id else {"name": "Global"}
        return {"id": signoff_id, "review_project_id": project_id, "project_name": project["name"] or project["slug"],
                "title": titles[signoff_id]}

    def selected(self, ctx, arguments, signoff_id, uow):
        found, project_id = self.place(signoff_id, uow)
        if found and project_id != ctx.project_id and ctx.review_project_id in (None, ctx.project_id):
            if view := self.view(ctx, signoff_id, project_id, uow):
                raise DomainError(
                    "not_found", f"Proposal is not in the selected review scope; it is in {view['project_name']}. "
                    "Call again with signoff_id alone, without project_id or scope", details={"signoff": view})
        return arguments


def reference_kind(service):
    """The kind ``signoff`` of ``records.references`` for the Signoffs that the caller may read; none without a service."""
    lookup = SignoffLookup(service)
    return replace(KINDS["signoff"], visible=lambda ctx, uow, signoff_id, project_id: (
        service is not None and lookup.view(ctx, signoff_id, project_id, uow) is not None))

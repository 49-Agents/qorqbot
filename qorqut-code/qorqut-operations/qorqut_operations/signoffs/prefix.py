"""Completes the beginning of a Signoff id before an operation is routed or hashed. A stored id counts as it is written, and most are
UUIDs; an imported one can be a word."""

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.records.locate import namespace
from qorqut_operations.records.public_ids import is_internal
from qorqut_operations.records.references import _bound

SIGNOFF_ID = {"type": "string", "minLength": 1, "maxLength": 200}
SHORTEST, LISTED = 6, 10
BLANK = "00000000-0000-0000-0000-000000000000"
# These ask for the right to ``signoffs_get`` too: the first always, the others when the call selects no scope.
READERS = {"signoffs_notes_list", "signoffs_comment", "signoffs_source_link", "signoffs_source_unlink", "signoffs_input_answer_delegated"}
LOCATED_READERS = {"signoffs_get", "signoffs_attention_set", "signoffs_input_cancel", "signoffs_reject"}
OWN_QUESTION = "s.proposer_principal_id=? AND s.category='input_request' AND json_extract(s.preview_json,'$.input.kind')='question'"


def _begins_id(text):
    return len(text) >= SHORTEST and text[-1] != "-" and is_internal(text + BLANK[len(text):])


def _unknown(options, ambiguous=False):
    code, message = (("ambiguous_id", "Signoff id is ambiguous. Matching Signoffs:") if ambiguous else
                     ("not_found", "Signoff does not exist in a scope you can reach. Recent Signoffs:"))
    return DomainError(code, "\n".join([message, *options]), details={"options": options})


def complete_signoff_id(operation, previous=None, *, timeline_filer=None):
    """A ``complete_references`` that runs ``previous`` first. ``timeline_filer(ctx, uow)`` admits a caller, or raises, who may name each
    of its own questions in any scope from Global."""
    def complete(app, ctx, arguments, uow):
        if previous is not None:
            arguments = previous(app, ctx, arguments, uow)
        value, execute = arguments.get("signoff_id"), uow.connection.execute
        if not isinstance(value, str):
            return arguments
        prefix = value.lower()
        if is_internal(prefix):
            return arguments if prefix == value else {**arguments, "signoff_id": prefix}
        # The next page of a brief must not come from another one that a mistyped name happens to begin.
        if ("brief_cursor" in arguments or execute("SELECT 1 FROM signoffs WHERE id=?", (value,)).fetchone()
                or not _begins_id(prefix)):
            return arguments
        if timeline_filer is not None:
            timeline_filer(ctx, uow)
        descriptor, scope = app.registry.get(operation), arguments.get("scope")
        reachable = {*active_project_ids(uow.connection) & ctx.allowed_project_ids}
        if "read_global_context" in ctx.global_capabilities:
            reachable.add(None)
        bound, only = _bound(app, ctx, uow)
        selected = only if bound else ctx.project_id or arguments.get("review_project_id") or ctx.review_project_id
        if not bound and selected is None and timeline_filer is None and scope == "project":
            raise _unknown([])
        if bound or selected is not None or timeline_filer is None and scope == "global":
            reachable &= {selected}
        unlocated = (ctx.project_id is None and ctx.review_project_id is None
                     and not arguments.keys() & {"scope", "review_project_id"})
        reads = operation in READERS or unlocated and operation in LOCATED_READERS

        def shown(project):
            """The SQL of the Signoffs that the caller may name in this scope, or None."""
            place, scoped = namespace(project), replace(ctx, project_id=project, review_project_id=project)
            if place.partition(":")[0] not in descriptor.scope_kinds:
                return None
            try:
                app.authorize(scoped, descriptor, (), uow, namespace=place)
                if timeline_filer is not None:
                    return OWN_QUESTION, [ctx.principal_id]
                scoped = app.signoffs._context(scoped, uow)
                if reads:
                    app.authorize(scoped, app.registry.get("signoffs_get"), (), uow, namespace=place)
                return app.signoffs._visibility(scoped, uow)
            except DomainError:
                return None

        scopes = {}

        def newest(condition="", *values):
            """``(id, title)`` of the newest ones that the caller may name."""
            found = []
            for identity, project, title in execute(
                    "SELECT id, review_project_id, json_extract(preview_json, '$.title') FROM signoffs "
                    f"{condition} ORDER BY updated_at DESC, id DESC", values):
                if project not in reachable:
                    continue
                run_in = project if timeline_filer is None else None
                if run_in not in scopes:
                    scopes[run_in] = shown(run_in)
                if scopes[run_in] is None:
                    continue
                where, parameters = scopes[run_in]
                if execute(f"SELECT 1 FROM signoffs s WHERE {where} AND s.id=? AND s.review_project_id IS ?",
                           [*parameters, identity, project]).fetchone():
                    found.append((identity, " ".join(str(title or "Untitled").splitlines())))
                    if len(found) == LISTED:
                        break
            return found

        matches = newest("WHERE lower(id) LIKE ?", prefix + "%")
        if len(matches) == 1:
            return {**arguments, "signoff_id": matches[0][0]}
        raise _unknown([f"{identity} — {title}" for identity, title in matches or newest()], ambiguous=bool(matches))
    return complete

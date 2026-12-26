"""The conversation on a Signoff. It never changes the proposal."""

import json

from qorqut_operations.application.plans import IDENTITY, PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.conversations import SUMMARY, author, normalize_summary, participants
from qorqut_operations.discussion.threads import RELAY, attribution, read_attribution, save_attribution
from qorqut_operations.errors import require
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.tasks.links import place
from qorqut_operations.team_channel import reject_owner_team_write
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id
from .sources import COMMON, SCOPE, in_scope

COMMENT = "signoffs_comment"
LONGEST = 20000
NEWEST = 2 ** 63 - 1


def eligible(uow, signoff_id):
    """Whether the owner or the configured coordinator has written on the Signoff."""
    return uow.connection.execute(
        "SELECT 1 FROM signoff_notes n JOIN installation i ON i.id='service' AND n.created_by IN "
        "(i.owner_principal_id,i.management_coordinator_id) WHERE n.signoff_id=? AND trim(n.body)<>'' LIMIT 1",
        (signoff_id,)).fetchone() is not None


def note_required(app, uow, row):
    """Whether a rejection still has to say why. The operation may lift that, else one note of the owner or the coordinator does."""
    operation = row["operation_name"] if "operation_name" in row.keys() else None
    lifted = operation and app.registry.known(operation) and getattr(app.registry.get(operation), "rejection_note_optional", False)
    return not lifted and not eligible(uow, row["id"])


def note_refs_schema(targets):
    return {"type": "array", "maxItems": 10, "items": schema({"type": {"enum": [*targets]}, "id": IDENTITY}, ("type", "id"))}


class SignoffNotes:
    def __init__(self, service):
        self.service = service

    @property
    def app(self):
        return self.service.app

    def descriptors(self):
        def operation(name, properties, required, **options):
            return OperationDescriptor(name, schema({**SCOPE, "signoff_id": SIGNOFF_ID, **properties}, ("signoff_id", *required)), **COMMON,
                                       locate_scope=self.service.lookup, description=LOCATED,
                                       complete_references=complete_signoff_id(name), **options)

        return (
            operation("signoffs_notes_list", {
                "before": {"type": "integer", "minimum": 1}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, (),
                      effect_kind="read", read=lambda ctx, args, options, uow: self.read(ctx, args, uow)),
            operation(COMMENT, {
                "text": {"type": "string", "minLength": 1, "maxLength": LONGEST},
                "refs": note_refs_schema(self.service.ports.references.targets), "summary": SUMMARY, "relay": RELAY}, ("text",),
                      prepare=self.prepare, apply=self.apply, replay_validator=self.service.sources.validate_brief_replay))

    def context(self, ctx, args, uow):
        """The caller in the review scope of the Signoff that it may read, and the row."""
        ctx = self.service._context(in_scope(ctx, args), uow)
        self.app.authorize(ctx, self.app.registry.get("signoffs_get"), (), uow, namespace=namespace(ctx.project_id))
        row = self.service._row(ctx, args["signoff_id"], uow)
        require(row["review_project_id"] == ctx.project_id, "Select this signoff’s owning review scope", "not_found")
        return ctx, row

    def read(self, ctx, args, uow):
        ctx, row = self.context(ctx, args, uow)
        limit = args.get("limit", 20)
        found = [dict(note) for note in uow.connection.execute(
            "SELECT * FROM signoff_notes WHERE signoff_id=? AND sequence<? ORDER BY sequence DESC LIMIT ?",
            (row["id"], args.get("before", NEWEST), limit + 1))]
        notes = found[:limit]
        for note in notes:
            note["refs"] = self.references(ctx, json.loads(note.pop("refs_json")), uow, strict=False)
            note.update(read_attribution(uow, "signoff", note["id"], note["created_by"]))
            author(note, uow)
        installation = uow.repository("installation").get("service")
        people = {row["proposer_principal_id"], installation and installation["owner_principal_id"]}
        people.update(note[name] for note in notes for name in ("created_by", "author_id"))
        return {"participants": participants(uow, people), "notes": notes[::-1],
                "next_before": notes[-1]["sequence"] if len(found) > limit else None,
                "rejection_requires_message": note_required(self.app, uow, row)}

    def prepare(self, ctx, args, options, uow):
        ctx, _ = self.context(ctx, args, uow)
        # Only here: what the owner writes with a decision belongs on the Signoff.
        reject_owner_team_write(ctx, uow, COMMENT)
        self.validate(args["text"])
        normalize_summary(args.get("summary"))
        self.references(ctx, args.get("refs", ()), uow)
        attribution(ctx, uow, args.get("relay"))
        return PlanBuilder(ctx, COMMENT, args, "Comment on signoff").build()

    def apply(self, ctx, plan, uow):
        args, submissions = plain(plan.arguments), self.service.submissions
        ctx, row = self.context(ctx, args, uow)
        reject_owner_team_write(ctx, uow, COMMENT)
        text, refs = args["text"], args.get("refs", [])
        note = self.append(ctx, row, text, uow, refs=refs, summary=args.get("summary"), relay=args.get("relay"))
        if submissions.owner_role(ctx, row, uow) is None:
            return {"note": note}
        kept = submissions.capture(ctx, row, {"text": text, "refs": refs}, {"kind": "comment", "message_id": note["id"]}, uow, kind="comment")
        return {"note": note, "submission_id": kept["submission_id"]}

    @staticmethod
    def validate(text):
        require(isinstance(text, str) and text.strip() and len(text) <= LONGEST,
                "A message must contain 1–20000 characters and cannot be blank")

    def references(self, ctx, refs, uow, *, strict=True):
        """The references that the caller may read. With ``strict`` any other is refused; without it, for display, it is
        ``unavailable``, and one to a Task names the place of the Task."""
        registry, found = self.app.registry, []
        for reference in refs:
            try:
                target = self.service.ports.references.targets[reference["type"]]
                descriptor = registry.get(target.operation)
                self.app.authorize(ctx, descriptor, (), uow, namespace=namespace(ctx.project_id))
                descriptor.read(ctx, {target.argument: reference["id"]}, None, uow)
                at = place(uow, ctx.project_id) if reference["type"] == "task" and not strict else {}
            except DomainError as error:
                if strict:
                    raise
                at = self.moved(reference, error, uow) or {"unavailable": True}
            found.append({**reference, **at})
        return found

    @staticmethod
    def moved(reference, error, uow):
        """Where a Task is now. Its read says that only to a caller who may read it there."""
        if error.code != "record_moved" or reference["type"] != "task":
            return None
        project_id = ((error.details or {}).get("task") or {}).get("project_id")
        return project_id and uow.repository("projects").get(project_id) and place(uow, project_id)

    def append(self, ctx, row, text, uow, *, refs=(), summary=None, relay=None):
        self.validate(text)
        refs, summary = self.references(ctx, refs, uow), normalize_summary(summary)
        note = {"id": new_id(), "signoff_id": row["id"], "body": text, "created_by": ctx.principal_id, "created_at": self.service.clock(),
                "summary": summary}
        stored = {**note, "refs_json": json.dumps(refs)}
        note["sequence"] = uow.connection.execute(
            f"INSERT INTO signoff_notes({','.join(stored)}) VALUES{marks(stored)}", [*stored.values()]).lastrowid
        save_attribution(ctx, uow, "signoff", note["id"], relay)
        note |= read_attribution(uow, "signoff", note["id"], ctx.principal_id)
        uow.connection.execute(
            "INSERT INTO inbox_changes(source_type,action,before_json,after_json,actor_id) VALUES('signoff_notes','insert',NULL,?,?)",
            (json.dumps({**note, "project_id": row["review_project_id"]}), ctx.principal_id))
        return note

    def decision_message(self, ctx, row, text, uow, *, rejecting=False, summary=None):
        """The id of the note with what a decision says, or None when it says nothing."""
        summary, said = normalize_summary(summary), bool(text and text.strip())
        require(said or not summary, "A summary requires its full message")
        if rejecting and note_required(self.app, uow, row):
            installation = uow.repository("installation").get("service") or {}
            require(said and ctx.principal_id in (installation.get("owner_principal_id"), installation.get("management_coordinator_id")),
                    "Reject requires a message from the owner or configured Ordubashy on this signoff", "message_required")
        return self.append(ctx, row, text, uow, summary=summary)["id"] if said else None

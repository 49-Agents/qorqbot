import json
from dataclasses import replace

from qorqut.composition import public_ids as host_public_ids
from qorqut.domains import stale_check
from qorqut.domains.projects.access import project_participant
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, ref, schema, timestamp
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, plain
from qorqut_operations.records.references import Ref, References
from qorqut_operations.signoffs.prefix import SIGNOFF_ID, complete_signoff_id
from qorqut_operations.signoffs.sources import BRIEF_SUBMIT, hidden_briefs
from qorqut_operations.tasks.scope import task_namespace
from qorqut_operations.timeline import filing, state as timeline_state
from qorqut_operations.timeline.schema import ENTRIES, ITEM_TYPES, KINDS, QUESTIONS

GET_DESCRIPTION = (
    "Reads the timeline of a Task or a Project: what holds now, or its whole history. item names it: type (task or project) "
    "and id (the Task id or the Project id); the item's project is found from its id. Global has no timeline. By default it "
    "returns the state with the ids of its entries and questions "
    "(the ids timeline_file removes, answers and drops by): the latest goal, every decision and fact added and not removed, the "
    "latest progress note and the open questions for the owner, plus the same as text and the item's revision. With history true it "
    "pages every entry oldest first (limit, cursor), removed ones marked, with the owner's quoted words and their links, and the "
    "first page lists the questions already answered or dropped and the item's subtasks, approvals and reports as one-line links "
    "(approval and report titles are shown to the coordinator and the owner only). You may read a Task's timeline when you may "
    "read the Task and a Project's when you take part in the Project. If two things on the same item, or on a Task and its "
    "Project, contradict each other (decisions, facts, the Task's title or next step), follow the one filed or changed later; "
    "every timeline entry shows its date. Changes nothing.")
FILE_DESCRIPTION = (
    "Coordinator write. Changes the timeline of a Task or a Project, which every agent that opens the item is then told. "
    "item names it as in timeline_get. Global has no timeline. A preference for all work goes through preference_set. changes is 1 to 10 of: {action: add, kind: goal|decision|fact|progress, text, refs?} "
    "(text 1 to 400 characters, one or two sentences; a goal and a progress note replace the previous one, a decision and a fact "
    "hold until removed; an add that repeats what already stands is skipped and listed under filed.skipped); {action: remove, "
    "entry_id, reason?} (takes out an entry that no longer holds, and removing the current goal or progress note leaves none; read the ids with "
    "timeline_get). An open question filed earlier is closed with {action: answer, question_id, kind: decision|fact, text} (files "
    "the answer) or {action: drop, question_id} (no answer needed). Ask the owner a new question with a Signoff "
    "(signoffs_input_create, its source the item), never on the timeline, and file the owner's answer with timeline_file_answer. "
    "sources is up to ten {quote, ref}: the owner's own words behind the change (at most 1000 "
    "characters each) and a link to the message. The entries are never edited or deleted, so file at the most general level that "
    "fits and keep what you file true. The result is a receipt: the ids it wrote (an add that repeated what already stands is "
    "listed under filed.skipped with the entry it stands as), the item's new revision and how much now stands. Read what holds "
    "now, with the entry ids, with timeline_get; response_detail=full returns the whole state and text. When the standing state "
    "passes about 3,000 characters the receipt asks you to remove what no longer holds. After a decision or a new goal, "
    "the receipt's check_stale lists what it touches, when there is any: standing decisions above the Task, cards waiting "
    "for the owner and open work below. Remove, change or close what no longer holds. The filing is applied at once, "
    "without the owner's review.")
ANSWER_DESCRIPTION = (
    "Coordinator write. Files the owner's answer to one of your question Signoffs on a timeline, at once and without review, "
    "since the words are the owner's: signoff_id is the answered question (signoffs_input_create, now answered), kind is "
    "decision or fact, text is the answer as it should hold (1 to 400 characters, one or two sentences). item names where it "
    "holds as in timeline_get; without it, the Task or Project the question was asked about, else the Signoff's Project. A "
    "question asked about no Task or Project needs item, since Global has no timeline. The owner's own answer is quoted on "
    "the entry and linked to the Signoff. Each answer is filed once. The result is the same receipt as timeline_file: the ids "
    "it wrote, the item's new revision and how much now stands; timeline_get reads what holds now, with the entry ids, and "
    "response_detail=full returns the whole state and text. When the answer is a decision, the receipt's check_stale lists what "
    "it touches, as timeline_file's does. File only "
    "an answer that settles a decision or fact; when the owner says the question is not needed or was settled already, file "
    "nothing. If unclear, please ask the user.")
NO_GLOBAL = ("Global has no timeline. Why should this hold at Global? A preference about how agents work everywhere goes through preference_set. What "
             "holds for one Project or Task is filed on that Project or Task.")
NO_GLOBAL_READ = ("Global has no timeline. What holds for all work is in your instructions and preferences; read the timeline of a "
                  "Project or a Task.")
NO_GLOBAL_ANSWER = ("This question was asked about no Task or Project, and Global has no timeline. Name the Task or Project "
                    "the answer holds on with item. A preference about how agents work everywhere goes through preference_set. "
                    "Otherwise file nothing: the answered Signoff is the record.")
REVIEW_NOTICE = ("Submitted for the owner's review. It is filed by itself when the owner approves it; do not file it again. "
                 "timeline_get lists the filings still waiting.")


def _text(maximum, **more):
    return {"type": "string", "minLength": 1, "maxLength": maximum, **more}


def _list(items, maximum, **more):
    return {"type": "array", **more, "maxItems": maximum, "items": items}


PROJECT_ID = {"type": ["string", "null"], "minLength": 1, "maxLength": 200}
# ``global`` is accepted here only so that a call naming it is answered with the NO_GLOBAL advice instead of a schema refusal.
ITEM = {"type": "object", "additionalProperties": False, "required": ["type", "id"],
        "properties": {"type": {"enum": list(ITEM_TYPES)}, "id": _text(300), "project_id": PROJECT_ID}}
TEXT, IDENTITY, ANSWER_KIND = _text(filing.MAX_TEXT), _text(100), {"enum": ["decision", "fact"]}
REFS = _list(schema({"type": {"type": "string", "pattern": "^[a-z][a-z_]{0,39}$"}, "id": _text(300), "project_id": PROJECT_ID},
                    ("type", "id")), 10)
CHANGE = {"oneOf": [
    schema({"action": {"const": "add"}, "kind": {"enum": list(KINDS)}, "text": TEXT, "refs": REFS}, ("action", "kind", "text")),
    schema({"action": {"const": "remove"}, "entry_id": IDENTITY, "reason": {"type": "string", "maxLength": filing.MAX_TEXT}},
           ("action", "entry_id")),
    schema({"action": {"const": "answer"}, "question_id": IDENTITY, "kind": ANSWER_KIND, "text": TEXT},
           ("action", "question_id", "kind", "text")),
    schema({"action": {"const": "drop"}, "question_id": IDENTITY}, ("action", "question_id"))]}
SOURCES = _list(schema({"quote": _text(filing.MAX_QUOTE), "ref": _text(500)}, ("quote", "ref")), filing.MAX_SOURCES)
GLOBAL_SCOPE = {"scope": {"const": "global"}}
GET_SCHEMA = schema({"scope": {"enum": ["project", "global"]}, "item": ITEM, "history": {"type": "boolean"},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                     "cursor": {"type": "string", "pattern": "^[0-9]{1,18}$"}}, ("item",))
FILE_SCHEMA = schema({**GLOBAL_SCOPE, "item": ITEM, "changes": _list(CHANGE, filing.MAX_CHANGES, minItems=1), "sources": SOURCES,
                      "rationale": {"type": "string", "maxLength": 2000}}, ("item", "changes"))
ANSWER_SCHEMA = schema({**GLOBAL_SCOPE, "signoff_id": SIGNOFF_ID, "kind": ANSWER_KIND, "text": TEXT, "item": ITEM},
                       ("signoff_id", "kind", "text"))
ANSWER_REF = "signoff:"
# Binds BRIEF_SUBMIT and the JSON list of the brief ids the caller may read; every other approval is shown to all.
VISIBLE_APPROVAL = "(s.operation_name<>? OR s.id IN (SELECT value FROM json_each(?)))"
# The cards of a Task: those it waits on and those that are about it. Its parameters: project, Task id, Task id.
TASK_CARDS = ("SELECT signoff_id FROM signoff_source_links WHERE source_project_id IS ? AND source_type='task' AND source_id=? "
              "UNION SELECT signoff_id FROM signoff_about_tasks WHERE task_id=?")
_APPROVALS = f"FROM signoffs s WHERE s.id IN ({TASK_CARDS}) AND {VISIBLE_APPROVAL}"
LINKS_LIMIT = 50


def _unreadable():
    return DomainError("not_found", "This item does not exist or you may not read it")


def _brief_id(source):
    reference = source.get("ref") if isinstance(source, dict) else None
    return reference[len(ANSWER_REF):] if isinstance(reference, str) and reference.startswith(ANSWER_REF) else None


class Timeline:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application

    def register(self):
        references = References(Ref(("item",)))

        def add(name, schema_, description, *, scopes=("global",), namespace=lambda ctx, args: "global", complete=references, **more):
            self.runtime.registry.register(OperationDescriptor(
                name, schema_, description=description, scope_kinds=frozenset(scopes), resolve_namespace=namespace,
                global_capability="read_global_context", exposure=frozenset({"mcp"}), complete_references=complete, **more))

        add("timeline_get", GET_SCHEMA, GET_DESCRIPTION, effect_kind="read", read=self.get, supports_signoff=False,
            scopes=("project", "global"), namespace=task_namespace)
        add("timeline_file", FILE_SCHEMA, FILE_DESCRIPTION, effect_kind="records", prepare=self.prepare, apply=self.apply,
            supports_signoff=True, default_mode="allow", project_result=self.project)
        add("timeline_file_answer", ANSWER_SCHEMA, ANSWER_DESCRIPTION, effect_kind="records", prepare=self.prepare_answer,
            apply=self.apply_answer, supports_signoff=False, default_mode="allow",
            complete=complete_signoff_id("timeline_file_answer", references, timeline_filer=self.filer))
        self.app.register_target_resolver(ENTRIES, self.entry_snapshot)
        self.runtime.timeline = self
        return self

    @staticmethod
    def grounded(item, message=NO_GLOBAL):
        if item["type"] == "global":
            raise DomainError("validation_error", message)

    @staticmethod
    def exists(item, uow):
        """The item's title without any check of authority; None when there is no such item, as for Global."""
        kind, project = item["type"], item["project_id"]
        if kind == "global" or kind == "project" and project != item["id"]:
            return None
        sql, params = ("SELECT name FROM projects WHERE id=?", (project,)) if kind == "project" else (
            "SELECT title FROM tasks WHERE project_id IS ? AND id=?", (project, item["id"]))
        row = uow.connection.execute(sql, params).fetchone()
        return row[0] if row else None

    def readable(self, ctx, item, uow):
        """The item's title when the caller may read it; not_found otherwise."""
        current, project = self.app.current_context(ctx, uow), item["project_id"]
        title = self.exists(item, uow)
        if title is None:
            raise _unreadable()
        if item["type"] == "project":
            if not project_participant(current, project, uow):
                raise _unreadable()
            return title
        read_task = self.app.registry.get("tasks_get")
        # The engine checked only the call's own scope, and the Task may lie outside it.
        if project:
            reachable = project == current.project_id or project in current.allowed_project_ids
        else:
            reachable = read_task.global_capability_selected(current.global_capabilities) is not None
        if not reachable:
            raise _unreadable()
        scoped = replace(current, project_id=project, review_project_id=project)
        args = {"task_id": item["id"], "scope": "project" if project else "global", "notes_limit": 0}
        try:
            self.app.authorize(scoped, read_task, (), uow, namespace=f"project:{project}" if project else "global")
            return read_task.read(scoped, args, None, uow)["task"]["title"]
        except DomainError as error:
            if error.code in ("forbidden", "policy_denied", "not_found", "invalid_principal", "record_moved"):
                raise _unreadable() from None
            raise

    def visible_briefs(self, ctx, item, uow):
        """The ids of the brief Signoffs linked to the item, for a Task also those about it, that the caller may read."""
        if item["type"] == "task":
            linked, parameters = TASK_CARDS, (item["project_id"], item["id"], item["id"])
        else:
            linked = "SELECT signoff_id FROM signoff_source_links WHERE source_type=? AND source_id=? AND source_project_id IS ?"
            parameters = item["type"], item["id"], item["project_id"]
        rows = uow.connection.execute(f"SELECT id AS signoff_id,review_project_id FROM signoffs WHERE id IN ({linked}) "
                                      "AND operation_name=?", (*parameters, BRIEF_SUBMIT)).fetchall()
        return list(self.app.signoffs.sources.readable(ctx, rows, uow)) if rows and self.app.signoffs is not None else []

    def history(self, ctx, item, uow, limit, cursor, newest=False):
        """A page of entries without the sources that quote a brief the caller may not read, and the next cursor."""
        entries, after = timeline_state.history(uow.connection, item, limit, cursor, newest)
        briefs = {_brief_id(source) for entry in entries for source in entry["sources"]} - {None, ""}
        if hidden := hidden_briefs(self.app.signoffs, ctx, briefs, uow):
            for entry in entries:
                entry["sources"] = [source for source in entry["sources"] if _brief_id(source) not in hidden]
        return entries, after

    def history_page(self, ctx, item, uow, args, briefs):
        """The ``history`` fields of timeline_get and timeline_view; closed questions and links come with the first page only."""
        cursor = int(args.get("cursor") or 0)
        newest = args.get("newest", False)
        entries, after = self.history(ctx, item, uow, args.get("limit", 50), cursor, newest)
        page = {"entries": entries, "next_cursor": str(after) if after else None, **({"newest": True} if newest else {})}
        if not cursor:
            page["closed_questions"] = timeline_state.closed_questions(uow.connection, item, LINKS_LIMIT)
            page["links"] = self.links(item, uow, self.trusted(ctx, uow), briefs=briefs)
        return page

    @staticmethod
    def further_reading(item, uow, *, briefs=()):
        if item["type"] != "task":
            return {}
        task = item["project_id"], item["id"]
        return {name: uow.connection.execute(f"SELECT COUNT(*) {rows}", (*task, *params)).fetchone()[0] for name, rows, params in (
            ("subtasks", "FROM tasks WHERE project_id IS ? AND parent_id=?", ()),
            ("approvals", _APPROVALS, (item["id"], BRIEF_SUBMIT, json.dumps(briefs))),
            ("reports", "FROM signoff_report_tasks WHERE task_project_id IS ? AND task_id=?", ()))}

    def _current(self, ctx, uow):
        return self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)

    def trusted(self, ctx, uow):
        """Whether the caller is the installation owner or the coordinator in person."""
        current = self._current(ctx, uow)
        return current.principal_id == (installation_owner if current.principal_kind == "human" else configured_ordubashy)(uow)

    @staticmethod
    def links(item, uow, titles=True, *, briefs=()):
        """``titles`` False leaves out the titles of approvals and reports, which may say what their own read would hide."""
        if item["type"] != "task":
            return {}
        project = item["project_id"]

        def rows(sql, order="s.created_at", params=()):
            return uow.connection.execute(f"SELECT {sql} ORDER BY {order} LIMIT ?",
                                          (project, item["id"], *params, LINKS_LIMIT)).fetchall()

        def signoffs(found):
            return [{"type": "signoff", "id": row["id"], **({"title": row["title"]} if titles else {}), "state": row["state"]}
                    for row in found]

        signoff = "s.id, json_extract(s.preview_json,'$.title') AS title, s.state"
        return {
            "subtasks": [{"type": "task", "id": row["id"], "project_id": project, "title": row["title"], "status": row["status"]}
                         for row in rows("id, title, status FROM tasks WHERE project_id IS ? AND parent_id=?", "created_at, id")],
            "approvals": signoffs(rows(f"{signoff} {_APPROVALS}", params=(item["id"], BRIEF_SUBMIT, json.dumps(briefs)))),
            "reports": signoffs(rows(f"{signoff} FROM signoff_report_tasks r JOIN signoffs s ON s.id=r.signoff_id "
                                     "WHERE r.task_project_id IS ? AND r.task_id=?"))}

    @staticmethod
    def state_names(uow, held, waiting=()):
        """The public ids the state text shows for its standing entries, open questions and waiting filings."""
        standing = [("timeline", row["id"]) for part in ("decisions", "facts", "questions") for row in held[part]]
        return host_public_ids.names(uow, standing + [("record", row["id"]) for row in waiting])

    def get(self, ctx, args, options, uow):
        item, history = args["item"], args.get("history")
        self.grounded(item, NO_GLOBAL_READ)
        title = self.readable(ctx, item, uow)
        held = timeline_state.state(uow.connection, item)
        result, first = {"item": held["item"], "revision": held["revision"]}, not int(args.get("cursor") or 0)
        waiting = self.waiting(ctx, item, uow) if first else []
        if waiting:
            result["waiting_for_review"] = waiting
        briefs = self.visible_briefs(ctx, item, uow) if item["type"] == "task" and (first or not history) else []
        if history:
            return result | self.history_page(ctx, item, uow, args, briefs)
        names = self.state_names(uow, held, waiting)
        text = timeline_state.render(held, title, self.further_reading(item, uow, briefs=briefs), names)
        if waiting:
            text += "\nFilings waiting for the owner's review (already submitted; do not file them again):" + "".join(
                f"\n- [{names.get(row['id'], row['id'])}] {'; '.join(map(self.sentence, row['changes']))}" for row in waiting)
        return {**result, "state": held, "text": text}

    @staticmethod
    def permit(principal_id, uow):
        coordinator = configured_ordubashy(uow)
        if not coordinator or principal_id != coordinator:
            raise DomainError("forbidden", "Only the configured coordinator files on a timeline")

    def filer(self, ctx, uow):
        current = self._current(ctx, uow)
        if current.principal_kind != "agent":
            raise DomainError("forbidden", "Only the configured coordinator in person files on a timeline")
        self.permit(current.principal_id, uow)
        return current

    @staticmethod
    def current(item, uow):
        project = item["project_id"]
        if project and uow.connection.execute("SELECT 1 FROM projects WHERE id=? AND archived_at IS NOT NULL", (project,)).fetchone():
            raise DomainError("project_archived", "This project is archived; nothing is filed on its timelines")

    def check(self, ctx, args, uow):
        """``(title, pins)`` of a filing the caller may make; ``pins`` holds the stored rows its changes close."""
        item = args["item"]
        self.filer(ctx, uow)
        self.grounded(item)
        title = self.readable(ctx, item, uow)
        self.current(item, uow)
        return title, filing.check(uow.connection, item, args["changes"])

    @staticmethod
    def pin(builder, item, pins):
        for table, part in ((ENTRIES, "entries"), (QUESTIONS, "questions")):
            for row in pins[part]:
                builder.expect(ref(table, row["id"], item["project_id"], tables=builder.tables), row)

    @staticmethod
    def entry_snapshot(ctx, resource, uow):
        """An entry as a pin compares it: None once another filing removed it."""
        row = uow.connection.execute(
            f"SELECT * FROM {ENTRIES} WHERE id=? AND project_id IS ? AND action='add' AND NOT EXISTS "
            f"(SELECT 1 FROM {ENTRIES} r WHERE r.removes_id={ENTRIES}.id)", (resource.resource_id, resource.project_id)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def lines(changes, pins):
        """The changes as the owner reads them: a removal, answer or drop carries the text of the row it names."""
        rows, lines = {row["id"]: row for part in ("entries", "questions") for row in pins[part]}, []
        for change in changes:
            action = change["action"]
            shown = {"add": ("kind", "text"), "answer": ("kind", "text"), "ask": ("text", "blocking")}.get(action, ())
            line = {"action": action, **{key: change[key] for key in shown}}
            if action == "remove":
                entry = rows[change["entry_id"]]
                line |= {"kind": entry["kind"], "text": entry["text"], "reason": change.get("reason", "")}
            elif action in ("answer", "drop"):
                line["question"] = rows[change["question_id"]]["text"]
            lines.append(line)
        return lines

    def prepare(self, ctx, args, options, uow):
        title, pins = self.check(ctx, args, uow)
        item, lines = args["item"], plain(self.lines(args["changes"], pins))
        builder = PlanBuilder(ctx, "timeline_file", args, f"File on the timeline of {item['type']} \"{title}\"")
        self.pin(builder, item, pins)
        if any(row["changes"] == lines for row in self.waiting(ctx, item, uow)):
            raise DomainError("validation_error", "These changes already wait for the owner's review; do not file them again")
        # ``waiting`` reads these fields back from the stored preview.
        resource = PreviewResource("timeline_filing", "filing", "Timeline filing")
        builder.previews.append(StructuredPreview(resource, tuple(FieldChange(path, None, value) for path, value in (
            ("item_type", item["type"]), ("item_id", item["id"]), ("item_project_id", item["project_id"]),
            ("item_title", title or ""), ("changes", lines), ("sources", args.get("sources", []))))))
        builder.resources.append(resource)
        return builder.build()

    @staticmethod
    def project(result):
        return replace(result, warnings=(*result.warnings, REVIEW_NOTICE)) if result.status == "signoff_required" else result

    def waiting(self, ctx, item, uow):
        """The filings on the item held for the owner's review and not applied yet; empty for a caller who is not ``trusted``."""
        if not self.trusted(ctx, uow):
            return []
        found = []
        for row in uow.connection.execute(
                "SELECT id, state, preview_json, created_at FROM signoffs WHERE operation_name='timeline_file' "
                "AND state IN ('pending','approved') AND superseded_by_id IS NULL ORDER BY created_at, id").fetchall():
            fields = {field["path"]: field["after"] for change in json.loads(row["preview_json"]).get("changes", [])
                      for field in change.get("fields", [])}
            if all(fields.get(f"item_{key}") == item[key] for key in ("type", "id", "project_id")):
                found.append({"id": row["id"], "state": row["state"], "filed_at": row["created_at"],
                              "changes": fields.get("changes", [])})
        return found

    @staticmethod
    def sentence(line):
        action, text = line["action"], line.get("text", "")
        if action in ("add", "remove"):
            return f"{action.title()} {line['kind']}: {text}"
        if action == "ask":
            return f"Ask ({'blocking' if line['blocking'] else 'not blocking'}): {text}"
        if action == "answer":
            return f"Answer \"{line['question']}\" with a {line['kind']}: {text}"
        return f"Drop question: {line['question']}"

    def apply(self, ctx, plan, uow):
        return self.file(plan.principal_id, plan.arguments, uow, ctx=ctx)

    def file(self, principal_id, args, uow, *, ctx=None):
        """Append the changes as ``principal_id`` and return the item's new state; a held filing arrives here once approved."""
        self.permit(principal_id, uow)
        args, connection = plain(args), uow.connection
        item, changes = args["item"], args["changes"]
        self.grounded(item)
        title = self.exists(item, uow)
        if title is None:
            raise DomainError("not_found", "The item no longer exists")
        self.current(item, uow)
        filed = filing.write(connection, item, changes, args.get("sources", []), created_by=principal_id, at=timestamp())
        held = timeline_state.state(connection, item)
        briefs = self.visible_briefs(ctx, item, uow) if ctx and item["type"] == "task" else []
        result = {"item": held["item"], "revision": held["revision"], "filed": filed, "state": held, "text": timeline_state.render(
            held, title, self.further_reading(item, uow, briefs=briefs), self.state_names(uow, held))}
        # The receipt of a decision or a new goal names what that touches: what it may override or make stale.
        what = stale_check.filed_what(changes, filed)
        if ctx and what and (touched := stale_check.filed_line(self, ctx, item, title, what, uow)):
            result["check_stale"] = touched
        size, limit = timeline_state.standing_size(held, title), timeline_state.WARNING_CHARACTERS
        if size > limit:
            result["warning"] = (f"This item's standing state is now {size} characters; about {limit} is the most worth carrying. "
                                 "Remove the entries that no longer hold.")
        return result

    @staticmethod
    def owner_words(row, uow):
        """The owner's answer as one quote: the chosen labels and written words of each question answered."""
        form, decision = json.loads(row["preview_json"]).get("input") or {}, json.loads(row["decision_json"] or "{}")

        def said(question, answer):
            if answer.get("status") in ("skipped", "not_now") or answer.get("talk_first"):
                return ""
            labels = {choice["id"]: choice["label"] for choice in question.get("choices", [])}
            words = answer.get("notes")
            if "notes" not in answer and answer.get("message_id"):
                note = uow.connection.execute("SELECT body FROM signoff_notes WHERE id=? AND signoff_id=?",
                                              (answer["message_id"], row["id"])).fetchone()
                words = note and note["body"]
            chosen = ", ".join(labels.get(choice, choice) for choice in answer.get("selected_choices") or [])
            return "; ".join(filter(None, (chosen, (words or "").strip())))

        if isinstance(decision.get("answers"), list):
            questions, parts = {question["id"]: question for question in form.get("questions", [])}, []
            for answer in decision["answers"]:
                question = questions.get(answer.get("question_id"), {})
                if words := said(question, answer):
                    parts.append(f"{question.get('prompt', '')}: {words}")
        else:
            parts = [said(form, decision)]
        quote = "\n".join(part for part in parts if part.strip(": ").strip())
        if not quote:
            raise DomainError("validation_error", "This answer has no words or choices to file")
        return quote[:filing.MAX_QUOTE]

    @staticmethod
    def asked_about(row, uow):
        """The Task or Project a question Signoff names as its source, else the one Task it is about, else its own Project; None
        for a Global one, which has no timeline to hold its answer."""
        link = uow.connection.execute(
            "SELECT source_type AS type, source_id AS id, source_project_id AS project_id FROM signoff_source_links WHERE signoff_id=? "
            "AND source_type IN ('task','project') ORDER BY source_type DESC, created_at, signoff_source_links.id",
            (row["id"],)).fetchone()
        if link:
            return dict(link)
        about = uow.connection.execute("SELECT t.id, t.project_id FROM signoff_about_tasks a JOIN tasks t ON t.id=a.task_id "
                                       "WHERE a.signoff_id=? LIMIT 2", (row["id"],)).fetchall()
        if len(about) == 1:
            return {"type": "task", "id": about[0]["id"], "project_id": about[0]["project_id"]}
        project = row["review_project_id"]
        return {"type": "project", "id": project, "project_id": project} if project else None

    def answered(self, ctx, args, uow):
        """``(row, item, title, quote)`` of the caller's own question, answered by the owner and on no timeline yet."""
        def need(ok, message, code="validation_error"):
            if not ok:
                raise DomainError(code, message)

        caller, connection = self.filer(ctx, uow).principal_id, uow.connection
        row = connection.execute("SELECT * FROM signoffs WHERE id=?", (args["signoff_id"],)).fetchone()
        need(row is not None and row["proposer_principal_id"] == caller and row["category"] == "input_request",
             "No question of yours has this id", "not_found")
        need(row["state"] == "answered", "The owner has not answered this question")
        need(json.loads(row["decision_json"] or "{}").get("by") == installation_owner(uow),
             "This answer was not given by the owner; file it with timeline_file")
        need(not connection.execute(f"SELECT 1 FROM {ENTRIES} WHERE sources_json LIKE ? LIMIT 1",
                                    (f'%"{ANSWER_REF}{row["id"]}"%',)).fetchone(), "This answer is already on a timeline")
        item = args.get("item") or self.asked_about(row, uow)
        need(item is not None, NO_GLOBAL_ANSWER)
        self.grounded(item)
        title = self.readable(ctx, item, uow)
        self.current(item, uow)
        return row, item, title, self.owner_words(row, uow)

    def prepare_answer(self, ctx, args, options, uow):
        _, item, title, _ = self.answered(ctx, args, uow)
        return PlanBuilder(ctx, "timeline_file_answer", args,
                           f"File the owner's answer on the timeline of {item['type']} \"{title}\"").build()

    def apply_answer(self, ctx, plan, uow):
        args = plain(plan.arguments)
        row, item, _, quote = self.answered(ctx, args, uow)
        return self.file(plan.principal_id, {
            "item": item, "changes": [{"action": "add", "kind": args["kind"], "text": args["text"]}],
            "sources": [{"quote": quote, "ref": ANSWER_REF + row["id"]}]}, uow, ctx=ctx)

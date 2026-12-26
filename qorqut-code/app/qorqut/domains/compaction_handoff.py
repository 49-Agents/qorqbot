"""An agent's own compaction: the handoff it files when its conversation is nearly full, and what the next
conversation starts with.

A conversation that nears its limit is closed and a fresh one opened. The fresh one gets the agent's instructions as
always, and nothing of the old conversation is summarised for it. The agent files a handoff first
(``compaction_handoff_file``): for every message the owner sent it, a status (done, partly, remaining, on_tasks), a short
note, the Task or Tasks that hold the work and their next steps; for any other Task it worked on, a note and next step; a fixed form
on where it stopped; and a paragraph on its workers. Filing writes the records: each note and next step goes onto the
Task named, through the Task service's own write and in the same transaction. What the next conversation is pointed at
is therefore a record that was written, never one typed from memory. Every agent files its own; the coordinator also
gives the paragraph on its workers, which any other agent may leave out.

``opening`` is what the fresh conversation starts with after its instructions: the owner's messages in their exact
words, each with the filed status and the Task to read; where the agent stopped; the other Tasks it wrote on; its
workers (the coordinator's); and a reminder of the boundary between current work and preferences. A
message left partly or remaining is listed again until one marks it done or on_tasks.

One row of ``compactions`` per compaction is the log. The row waiting to be opened is the one a filing fills, so filing
again before the fresh conversation starts replaces the earlier filing. Each agent reads and files its own row, in person.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import re

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, ref, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.tasks.schema import CLOSED_STATES
from qorqut_operations.tasks.types import LINE_LIMIT
from qorqut_operations.tasks.workers import People

from qorqut.composition.compactions import BLOCK_EXIT, TABLE, block_of
from qorqut.composition import public_ids as host_public_ids
from qorqut.domains.owner_inputs import reads_own_messages
from qorqut.management.identity import configured_ordubashy
from qorqut.native_chat import store

NAME = "compaction_handoff_file"
STATUSES = ("done", "partly", "remaining", "on_tasks")
OPEN = ("partly", "remaining")
STOPPED = (("doing", "Step in progress"), ("last_action", "Last action and its result"), ("next_action", "Next action"),
           ("waiting_on", "Waiting on"))
FIRST_PERIOD = timedelta(hours=24)      # what a first handoff, with none before it, answers for
MAX_MESSAGES = 100                      # per channel and period; the opening counts the older ones it leaves out
MESSAGE_CAP = 3000                      # characters of one owner message in the opening; the rest is read by its id
OWNER_SECTION_CAP = 120_000             # characters of both owner-message sections of an opening, headings and all
OWNER_WHOLE_ROOM = OWNER_SECTION_CAP // 2      # of those, kept for the newest messages in their exact words
FOLDED_IDS = 4 * MAX_MESSAGES           # ids of open folded messages a worker's counted line names; a filing has no more
STEP_PREVIEW = 80                       # characters of the next step on a shortened message's line
PREVIEW = 200
WORKER_LINES = 40
# Where the owner writes a note, as the opening names the record: a Signoff is the owner's card.
NOTE_PLACES = {"signoff": "card", "task": "Task", "table": "table", "focus_card": "focus card"}


HANDLE = {"type": "string", "pattern": "^m[1-9][0-9]{0,3}$"}
TASK = {"type": "string", "minLength": 1, "maxLength": 100}
NOTE = {"type": "string", "minLength": 1, "maxLength": 2000}
LINE = {"type": "string", "minLength": 1, "maxLength": 600}
STEP = {"type": "string", "maxLength": LINE_LIMIT}
GET_SCHEMA = schema({"scope": {"const": "global"}})
FILE_SCHEMA = schema({
    "scope": {"const": "global"},
    "messages": {"type": "array", "maxItems": 4 * MAX_MESSAGES, "items": schema(
        {"id": HANDLE, "status": {"enum": list(STATUSES)}, "note": NOTE, "task_id": TASK, "next_step": STEP,
         "parts": {"type": "array", "maxItems": 8, "items": schema(
             {"task_id": TASK, "part": LINE, "next_step": STEP}, ("task_id", "part"))}},
        ("id", "status", "note"))},
    "tasks": {"type": "array", "maxItems": 20, "items": schema({"task_id": TASK, "note": NOTE, "next_step": STEP},
                                                               ("task_id", "note"))},
    "stopped": schema({"task_id": TASK, **{key: LINE for key, _ in STOPPED},
                       "also_open": {"type": "array", "maxItems": 5, "items": schema({"task_id": TASK, "pending": LINE},
                                                                                     ("task_id", "pending"))}},
                      tuple(key for key, _ in STOPPED)),
    "workers": {"type": "string", "maxLength": 3000},
    "not_recorded": {"type": "string", "maxLength": 2000},
}, ("messages", "stopped"))

GET_DESCRIPTION = (
    "The form of your next handoff: the owner's messages it must give a status, oldest first, each with its "
    "id (m1, m2, ...), time, where it was written, the start of its text and, where your last handoff left it partly or "
    "remaining or gave it no status, what that handoff said. Messages marked done or on_tasks are not listed again. Changes nothing.")
FILE_DESCRIPTION = (
    "File your handoff when you are asked to because this conversation is nearly full or the owner wants it compacted: it is then "
    "closed and a fresh one opened for you from what you file. Write from memory, without looking anything up. "
    "messages: one entry for every listed owner message (compaction_handoff_get lists them): id, status, note (one or two lines "
    "on what was done so far, written afresh each time). on_tasks: every part still open is held by an open Task; give parts "
    "(task_id, part: what it holds, next_step) and no task_id or next_step on the message. It is not listed again, so use it as "
    "soon as each open part has its Task. partly or remaining: you must come back to the message itself, for a part with no "
    "Task yet or an answer you still owe the owner; task_id names the Task that holds the work. The coordinator must give it and "
    "creates the Task first if there is none; any other agent leaves it out then. done: task_id is optional. "
    "next_step: what happens next on that Task and who does it. "
    "tasks: every other Task you worked on whose record does not yet show what you found, decided, promised or assigned. "
    "stopped, one line each: task_id (the Task you were on, if any), doing (the step in progress), last_action (the last call, its "
    "target and its result, with any error text), next_action (the one next call or step with its exact target), waiting_on (who "
    "or what must happen first), also_open (other things started and not finished). "
    "workers: which worker holds which Task from you, its state and what you wait for (required of the coordinator). "
    "not_recorded: only what no record can hold, and a preference the owner stated that is not recorded yet, in the owner's words. "
    "Filing writes each note and next step onto its Task: do not write them yourself as well. If a Task has not changed since "
    "your last handoff, start its note with \"Unchanged\" and nothing is written on it. Task-specific directions and stops belong "
    "with their work. A refusal says what to fix: file again. Use flare_raise for failures, not as authority.")
ASK = """Your context is nearly full. Stop the work you are doing now: do not start another step, message the owner or send \
anything outside. This conversation will be closed and a fresh one opened for you with the same instructions, tools and \
access. It gets your instructions, then the owner's messages in their exact words, then the handoff you file \
now. Nothing else of this conversation reaches it.

Preserve active directions and stops with their work. A preference the owner stated that is not recorded yet goes in the handoff in the owner's words. Use flare_raise for problems. A flare grants no authority.

Then call compaction_handoff_file once, from memory, without looking anything up. It writes every note and next step you \
give onto the Task you name, so name the Task that really holds the work{holds}. {end}: what you write in this turn is \
not shown to the owner.

The owner's messages to give a status:
{messages}"""
HOLDS_COORDINATOR = ", and create one first where an open message has none"
HOLDS_AGENT = "; an open message that no Task holds is filed without one"
# How the turn ends: by itself where the client can end it after a tool call (``bootstrap/activity_hook.py``, Claude Code).
ENDS_TURN = "Once the handoff is filed, this turn ends by itself"
STOP_AFTER = "After it answers that the handoff is filed, stop without writing anything more"
CLOSES = "The handoff is filed. Stop here: this conversation will be closed and a fresh one opened from it."
GOES_ON = "The handoff is filed. It was not asked for, so this conversation is not closed: go on with your work."
OPENING = ("This conversation continues your work. Your previous conversation was closed because its context was nearly full, "
           "and nothing of it is carried over except what follows. You filed this handoff yourself before it closed, and every "
           "note in it is also on the Task it names: read a Task before you act on it.")
LISTED_HEADING = "THE OWNER'S MESSAGES TO YOU, IN THEIR EXACT WORDS, AND WHERE EACH STANDS BY YOUR HANDOFF"
ARRIVED_HEADING = "THE OWNER'S MESSAGES THAT ARRIVED WHILE YOU WERE FILING. You have not answered or acted on them."
SHORTENED = "Older messages are shown as a line only: read one in full with conversation_history_get by the ID on its line."
SHORTENED_NO_TOOL = "Older messages are shown as a line only, each with its ID."


def stamp(moment: datetime) -> str:
    return timestamp(lambda: moment)


def when(at):
    return f"{at[:10]} {at[11:16]} UTC"


# Who wrote a message to a session that is not the owner's (``OwnerInputs.addressed``, ``by``).
SENDERS = {"ordubashy": "Ordubashy", "schedule": "a schedule", "service": "the service"}


def where(message):
    """The place a message was written in, and its sender when that is not the owner."""
    sender = SENDERS.get(message.get("by"))
    return f"{place_of(message)}, from {sender}" if sender else place_of(message)


def whose(message):
    sender = SENDERS.get(message.get("by"))
    return f"the message from {sender}" if sender else "the owner's message"


def place_of(message):
    place = message["place"]
    if message["channel"] == "chat" or not place:
        return message["channel"]
    title = place.get("title")
    if message["channel"] == "note":
        # A note says which record the owner wrote it on, in the words the owner reads there.
        on = NOTE_PLACES.get(place["type"])
        return f"note on {on} \"{title}\"" if on and title else "note"
    return f"thread on {place['type'].replace('_', ' ')} \"{title}\"" if title else "thread"


def cut(text, limit=PREVIEW):
    if text is None:
        return "(text not readable now)"
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def after(at):
    """The ``until`` that takes in a message written ``at``: the end of a period is not part of it."""
    return stamp(datetime.fromisoformat(at.replace("Z", "+00:00")) + timedelta(microseconds=1))


def named(task, public=None):
    """One Task as the opening names it: its title and the public id it is read by."""
    return f"\"{task['title']}\" ({(public or {}).get(task['id'], task['id'])})"


def task_ids(filing):
    """The ``(kind, id)`` pairs of every Task a filed handoff names: where it stopped, the other Tasks it wrote on, and the
    Tasks that hold each owner message (or one part of it)."""
    found = []

    def add(task):
        if isinstance(task, dict) and task.get("id"):
            found.append(("task", task["id"]))

    stopped = filing.get("stopped") or {}
    add(stopped.get("task"))
    for item in stopped.get("also_open") or ():
        add(item.get("task"))
    for item in filing.get("tasks") or ():
        add(item.get("task"))
    for entry in filing.get("messages") or ():
        add(entry.get("task"))
        for part in entry.get("parts") or ():
            add(part.get("task"))
    return found


class CompactionHandoff:
    def __init__(self, runtime, *, clock=utc_clock):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock

    def register(self):
        common = dict(scope_kinds=frozenset({"global"}), global_capability="read_global_context", supports_signoff=False,
                      exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global", default_mode="allow")
        self.runtime.registry.register(OperationDescriptor(
            "compaction_handoff_get", GET_SCHEMA, description=GET_DESCRIPTION, effect_kind="read", read=self.get, **common))
        self.runtime.registry.register(OperationDescriptor(
            NAME, FILE_SCHEMA, description=FILE_DESCRIPTION, effect_kind="records", prepare=self.prepare, apply=self.apply,
            takes_revision=False, **common))
        self.runtime.compaction_handoff = self
        return self

    # ----- who and what ----------------------------------------------------------------------------------------------

    def agent(self, ctx, uow):
        """The agent in person, at Global: never a delegated identity or the owner. What it reads and files is its own."""
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "A compaction handoff is filed by the agent in person")
        return ctx

    @staticmethod
    def is_coordinator(uow, agent_id):
        return configured_ordubashy(uow) == agent_id

    @staticmethod
    def rows(uow, agent_id):
        """``(the row waiting to be opened or None, the last one opened or None)``."""
        def newest(condition, order):
            found = uow.connection.execute(f"SELECT id FROM {TABLE} WHERE agent_id=? AND opened_at IS {condition} "
                                           f"ORDER BY {order} DESC, requested_at DESC, rowid DESC LIMIT 1", (agent_id,)).fetchone()
            return uow.repository(TABLE).get(found["id"]) if found else None
        return newest("NULL", "requested_at"), newest("NOT NULL", "opened_at")

    def form(self, ctx, uow):
        """What a handoff filed now answers for: the row it fills (``waiting``, None for a new one), the period, and the
        owner's messages, oldest first, each with its handle and what the last opened handoff left of it (``open``)."""
        waiting, before = self.rows(uow, ctx.principal_id)
        now = stamp(self.clock())
        since = waiting["listed_from"] if waiting else before["listed_until"] if before else stamp(self.clock() - FIRST_PERIOD)
        # A period is fixed when the handoff was asked for; one the agent files unasked runs up to what it answers.
        asked = bool(waiting) and waiting["reason"] != "agent"
        until = waiting["listed_until"] if asked else now
        carried = {}
        if before:
            for entry in (before["filing_json"] or {}).get("messages", ()):
                if entry["status"] in OPEN:
                    carried[entry["message_id"]] = {key: entry.get(key) for key in ("status", "note", "task", "next_step")}
            for identity in (before["opened_json"] or {}).get("unanswered", ()):
                carried[identity] = {"status": "remaining", "note": "(your last handoff gave this message no status)",
                                     "task": None, "next_step": ""}
        found = self.runtime.owner_inputs.addressed(ctx, uow, since=since, until=until, ids=tuple(carried), limit=MAX_MESSAGES)
        messages = [{**message, "handle": f"m{number}", "open": carried.get(message["id"])}
                    for number, message in enumerate(found, 1)]
        return {"waiting": waiting, "asked": asked, "since": since, "until": until, "messages": messages}

    @staticmethod
    def line(message, public=None):
        """One listed message as the agent is shown it when asked for a status."""
        text = f"{message['handle']} [{when(message['at'])}, {where(message)}] {cut(message['text'])}"
        left = message["open"]
        if left:
            text += f"\n    your last handoff: {left['status']}. {left['note']}" + (
                f" Task {named(left['task'], public)}." if left.get("task") else "")
        return text

    def get(self, ctx, args, options, uow):
        form = self.form(self.agent(ctx, uow), uow)
        return {"asked": form["asked"], "messages": [
            {"id": message["handle"], "at": message["at"], "where": where(message), "text": cut(message["text"]),
             "chars": len(message["text"] or ""), "open": message["open"]} for message in form["messages"]]}

    # ----- filing ----------------------------------------------------------------------------------------------------

    def prepare(self, ctx, args, options, uow):
        ctx = self.agent(ctx, uow)
        form = self.form(ctx, uow)
        listed, problems, given = form["messages"], [], {}
        handles = {message["handle"] for message in listed}
        coordinator = self.is_coordinator(uow, ctx.principal_id)
        if "workers" not in args and coordinator:
            problems.append("workers is required of the coordinator: one paragraph on which worker holds which Task from you.")
        for entry in args["messages"]:
            if entry["id"] not in handles:
                problems.append(f"{entry['id']} is not a listed message.")
            elif entry["id"] in given:
                problems.append(f"{entry['id']} has two entries.")
            else:
                given[entry["id"]] = entry
                if entry["status"] in OPEN and not entry.get("task_id") and coordinator:
                    problems.append(f"{entry['id']} is {entry['status']} and names no Task: give task_id, and create the Task "
                                    "first if none holds this work.")
                if entry["status"] == "on_tasks":
                    if not entry.get("parts"):
                        problems.append(f"{entry['id']} is on_tasks and names no parts: give parts with an open Task for each part.")
                    if "task_id" in entry or "next_step" in entry:
                        problems.append(f"{entry['id']} is on_tasks: give parts instead of task_id and next_step.")
                    seen = set()
                    for part in entry.get("parts", ()):
                        identity = part["task_id"].strip()
                        if identity in seen:
                            problems.append(f"{entry['id']} names Task {part['task_id'].strip()} twice.")
                        seen.add(identity)
                elif "parts" in entry:
                    problems.append(f"{entry['id']} is {entry['status']} but gives parts: use parts only for on_tasks.")
        answered = [message for message in listed if message["handle"] in given]
        # A handoff that was asked for answers its whole fixed list. One filed unasked answers up to the newest message it
        # gives a status; anything the owner wrote after that reaches the next conversation as a new message.
        last = None if form["asked"] or not answered else max(message["at"] for message in answered)
        missing = [message for message in listed if message["handle"] not in given and (last is None or message["at"] <= last)]
        if missing:
            problems.append("No entry for: " + "; ".join(
                f"{message['handle']} ({when(message['at'])}, {where(message)}: {cut(message['text'], 80)})" for message in missing) + ".")

        builder = PlanBuilder(ctx, NAME, args, "File the compaction handoff", clock=self.clock, namespace="global",
                              affected_scope={"kind": "global"})
        answered = [(message, given[message["handle"]]) for message in answered]
        part_handles = {}
        for message, entry in answered:
            if entry["status"] == "on_tasks":
                for part in entry.get("parts", ()):
                    part_handles.setdefault(part["task_id"].strip(), set()).add(entry["id"])
        writes = self.writes(args, answered)
        _, before = self.rows(uow, ctx.principal_id)

        def failed(key, error):
            handles = part_handles.get(key, ())
            if not handles:
                problems.append(f"Task {key}: {error.message}")
                return
            for handle in sorted(handles):
                if error.details and error.details.get("closed_on_tasks"):
                    problems.append(f"{handle} is on_tasks but {error.message}")
                else:
                    problems.append(f"{handle}: Task {key}: {error.message}")
        tasks = {}
        for key, write in writes.items():
            handles = part_handles.get(key, ())
            try:
                check = PlanBuilder(ctx, NAME, args, "File the compaction handoff", clock=self.clock, namespace="global",
                                    affected_scope={"kind": "global"})
                tasks[key] = self.compose(ctx, check, key, write, options, uow, guard=not coordinator or bool(handles),
                                          require_open=bool(handles))
                self.app.current_decisions(ctx, check.build(), uow)
            except DomainError as error:
                if error.code not in {"not_found", "validation_error", "record_moved", "forbidden"}:
                    raise
                failed(key, error)
        if not problems:
            actual = self.writes(args, answered, before=(before["filing_json"] or {}) if before else {}, resolved=tasks)
            for key, write in actual.items():
                if not write["notes"]:
                    continue
                handles = part_handles.get(key, ())
                try:
                    self.compose(ctx, builder, key, write, options, uow, guard=not coordinator or bool(handles),
                                 require_open=bool(handles))
                    self.app.current_decisions(ctx, builder.build(), uow)
                except DomainError as error:
                    if error.code not in {"not_found", "validation_error", "record_moved", "forbidden", "policy_denied"}:
                        raise
                    failed(key, error)
        if problems:
            raise DomainError("validation_error", "The handoff was not filed. " + " ".join(problems), details={"problems": problems})

        def task(identity):
            return tasks[identity.strip()] if identity else None

        stopped = args["stopped"]
        filing = {
            "messages": [{"handle": message["handle"], "message_id": message["id"], "at": message["at"],
                          "status": entry["status"], "note": entry["note"], "task": task(entry.get("task_id")),
                          "next_step": entry.get("next_step", ""),
                          **({"parts": [{"task": task(part["task_id"]), "part": part["part"],
                                         "next_step": part.get("next_step", "")} for part in entry["parts"]]}
                             if entry["status"] == "on_tasks" else {})}
                         for message, entry in answered],
            "tasks": [{"task": task(item["task_id"]), "note": item["note"], "next_step": item.get("next_step", "")}
                      for item in args.get("tasks", ())],
            "stopped": {"task": task(stopped.get("task_id")), **{key: stopped[key] for key, _ in STOPPED},
                        "also_open": [{"task": task(item["task_id"]), "pending": item["pending"]}
                                      for item in stopped.get("also_open", ())]},
            "workers": args.get("workers", ""), "not_recorded": args.get("not_recorded", ""),
        }
        until = form["until"] if last is None else min(form["until"], stamp(datetime.fromisoformat(last.replace("Z", "+00:00"))
                                                                              + timedelta(microseconds=1)))
        waiting = form["waiting"]
        if waiting:
            builder.record(TABLE, waiting["id"], waiting, {"filed_at": builder.at, "filing_json": filing, "listed_until": until},
                           label="Compaction handoff")
        else:
            identity = new_id()
            builder.record(TABLE, identity, None, {
                "id": identity, "agent_id": ctx.principal_id, "reason": "agent", "requested_at": builder.at, "request_json": {},
                "listed_from": form["since"], "listed_until": until, "filed_at": builder.at, "filing_json": filing,
                "opened_at": None, "opened_json": None}, label="Compaction handoff")
        return builder.build()

    @staticmethod
    def writes(args, answered, *, before=None, resolved=None):
        """What the filing puts on each Task it names: ``{task id: {notes, next_step}}`` in the order first named. A Task
        named more than once gets one note; the last next step given for it stands."""
        found = {}

        def add(task_id, note, step="", unchanged=False):
            slot = found.setdefault(task_id.strip(), {"notes": [], "next_step": ""})
            if not unchanged:
                slot["notes"].append(note)
                slot["next_step"] = step or slot["next_step"]

        def same(entry, previous, *, message=False):
            def clean(value):
                return " ".join((value or "").split())
            identity = resolved[entry["task_id"].strip()]["id"]
            if (previous.get("task") or {}).get("id") != identity:
                return False
            note, step = clean(entry["note"]), clean(entry.get("next_step"))
            old_note, old_step = clean(previous.get("note")), clean(previous.get("next_step"))
            equal = note == old_note and step == old_step
            unchanged = (not step or step == old_step) and re.match(r"unchanged\b", entry["note"].lstrip(), re.I)
            return bool(equal or (unchanged and (not message or entry["status"] == previous.get("status"))))

        for message, entry in answered:
            if entry.get("task_id"):
                # The owner's words stay where they were written: a Task note is read by the Task's workers.
                previous = [item for item in (before or {}).get("messages", ()) if item.get("message_id") == message["id"]]
                add(entry["task_id"], f"Handoff: {whose(message)} of {when(message['at'])} is {entry['status']}. {entry['note']}",
                    entry.get("next_step", ""), unchanged=before is not None and any(same(entry, item, message=True) for item in previous))
            if entry["status"] == "on_tasks":
                for part in entry.get("parts", ()):
                    add(part["task_id"], f"Handoff: this Task holds a part of {whose(message)} of {when(message['at'])} "
                        f"({message['id']}): {part['part']}. {entry['note']}",
                        part.get("next_step", ""))
        for item in args.get("tasks", ()):
            previous = (before or {}).get("tasks", ())
            add(item["task_id"], "Handoff: " + item["note"], item.get("next_step", ""),
                unchanged=before is not None and any(same(item, old) for old in previous))
        stopped = args["stopped"]
        if stopped.get("task_id"):
            add(stopped["task_id"], "Handoff: the conversation stopped here. " + " ".join(
                f"{label}: {stopped[key].rstrip('.')}." for key, label in STOPPED))
        for item in stopped.get("also_open", ()):
            add(item["task_id"], "Handoff: started and not finished: " + item["pending"])
        return found

    def compose(self, ctx, builder, task_id, write, options, uow, *, guard=False, require_open=False):
        """Prepare one Task's note and next step with the Task service's own validation and adopt its effects into the
        filing's plan. The Task is found by its id in whatever scope it is. A closed Task gets the note only. With ``guard``,
        a write the caller's policy denies is a reason the filing is refused for, not a bare denial of the whole call."""
        tasks = self.runtime.domains.tasks
        located, namespace = tasks.lookup(ctx, {"task_id": task_id}, uow)
        if namespace is None:
            raise DomainError("not_found", "no Task has this id")
        project = None if namespace == "global" else namespace.removeprefix("project:")
        identity, scope = located["task_id"], ({} if project else {"scope": "global"})
        row = uow.repository("tasks", project_id=project).get(identity, required=True)
        if require_open and (row["status"] in CLOSED_STATES or row["archived"]):
            raise DomainError("validation_error", f"Task {task_id} is closed: mark the message done if nothing of it is open, "
                              "or name the open Task that holds the rest.", details={"closed_on_tasks": True})
        note = "\n".join(write["notes"])
        if write["next_step"] and row["status"] not in CLOSED_STATES:
            operation, arguments = "tasks_update", {"task_id": identity, "changes": {"next_step": write["next_step"]}, "note": note, **scope}
        else:
            operation, arguments = "tasks_comment", {"task_id": identity, "text": note, **scope}
        prepared = tasks.prepare(operation, ctx.select_project(project) if project else ctx, arguments,
                                 replace(options, expected_revision=None), uow)
        if guard:
            effect = self.app.registry.get(operation)
            try:
                # The two checks the engine makes of a composed effect when the filing's plan is prepared.
                if effect.global_capability and effect.global_capability not in ctx.global_capabilities:
                    raise DomainError("policy_denied", "The write needs a global capability this agent does not hold")
                self.app.authorize(ctx, effect, prepared.expected_targets, uow, namespace="global")
            except DomainError as error:
                if error.code != "policy_denied":
                    raise
                raise DomainError("forbidden", "you may not write on this Task; leave its task_id out and say what matters in "
                                               "the note.") from None
        for target in prepared.expected_targets:
            if builder.targets.get(target.resource, target) != target:
                raise DomainError("invalid_plan", "Prepared snapshots disagree")
            builder.targets[target.resource] = target
        builder.changes.extend(prepared.changes)
        preview = plain(prepared.preview)
        builder.resources.extend(preview["resources"])
        builder.previews.extend(preview["changes"])
        builder.effects.extend(preview["effects"])
        # The Task write is judged by the Task service's own policy too, and this marker ends the Task's effects in the plan.
        builder.policy_effect(builder.expect(ref("tasks", identity, project), row), operation, "Writes the handoff note on the Task")
        return {"id": identity, "project_id": project, "title": row["title"]}

    def apply(self, ctx, plan, uow):
        if plan.principal_id != self.agent(ctx, uow).principal_id:
            raise DomainError("forbidden", "A compaction handoff is filed by the agent in person")
        tasks, group, own, written = self.runtime.domains.tasks, [], [], []
        parts = {part["task"]["id"] for change in plan.changes if change.resource.resource_type == TABLE
                 for entry in plain(change.values)["filing_json"]["messages"] for part in entry.get("parts", ())}
        for change in plan.changes:
            if change.resource.resource_type == TABLE:
                own.append(change)
            elif change.action == "policy_effect" and change.operation_name in {"tasks_update", "tasks_comment"}:
                # One Task's effects, applied by the Task service: its write, follows and thread entry.
                project, identity = change.resource.project_id, change.resource.resource_id
                row = uow.repository("tasks", project_id=project).get(identity, required=True)
                closed = row["status"] in CLOSED_STATES
                # ``compose`` judged it open: a part needs an open Task, and a closed one gets no next step.
                if closed and change.operation_name == "tasks_update" or identity in parts and (closed or row["archived"]):
                    raise DomainError("revision_conflict", f"\"{row['title']}\" was closed after this was prepared",
                                      current_revision=row["revision"])
                arguments = {"task_id": identity, **({} if project else {"scope": "global"})}
                tasks.apply(ctx.select_project(project) if project else replace(ctx, project_id=None),
                            replace(plan, operation_name=change.operation_name, arguments=arguments, changes=tuple(group)), uow,
                            announce=False)
                written.append({"task_id": identity, "set": "note and next step" if change.operation_name == "tasks_update" else "note"})
                group = []
            else:
                group.append(change)
        if group or len(own) != 1:
            raise DomainError("invalid_plan", "The handoff plan does not match its Task writes")
        apply_records(ctx, replace(plan, changes=tuple(own)), uow)
        filing = plain(own[0].values)["filing_json"]
        by_id = {item["task_id"]: item for item in written}
        all_tasks = [task for entry in filing["messages"]
                     for task in (entry.get("task"), *(part.get("task") for part in entry.get("parts", ())))]
        all_tasks += [item["task"] for item in filing["tasks"]]
        all_tasks += [filing["stopped"].get("task")] + [item["task"] for item in filing["stopped"]["also_open"]]
        named = dict.fromkeys(task["id"] for task in all_tasks if task)
        results = [by_id.get(identity, {"task_id": identity, "set": "nothing: unchanged since your last handoff"}) for identity in named]
        identity = own[0].resource.resource_id
        closes = self.closes(uow, uow.repository(TABLE).get(identity))
        return {"filed": True, "closes_conversation": closes, "compaction_id": identity, "messages": len(filing["messages"]),
                "tasks": results, "next": CLOSES if closes else GOES_ON}

    @staticmethod
    def closes(uow, row):
        """Whether the conversation that filed ``row`` is closed for it: the handoff was asked for, and in this conversation.
        Nothing closes one that filed unasked, or that filled the row an earlier conversation left waiting."""
        live = store.live_session(uow.connection, row["agent_id"])
        return row["reason"] != "agent" and (live is None or live["conversation_id"] == (row["request_json"] or {}).get("session_id"))

    # ----- the host's side: asking for a handoff and opening the next conversation -----------------------------------

    def ask(self, ctx, uow, *, reason="context", context=None, ends_turn=False):
        """Ask for a handoff for context or at the owner's request: fix the period it answers for and return
        ``(row id, the request to send the agent)``. The row waiting to be opened is reused, so asking again asks for the same
        handoff. ``request_json`` keeps the time of the first ask in this conversation (``first_asked_at``); ``requested_at`` is
        the latest one. ``ends_turn``: the agent's client ends the turn when the handoff is filed. The caller owns the write
        transaction."""
        ctx = self.agent(ctx, uow)
        waiting, _ = self.rows(uow, ctx.principal_id)
        now = stamp(self.clock())
        first = now
        held = (waiting["request_json"] or {}) if waiting else {}
        # A row left over from another conversation, or one the agent filed unasked, starts a new recovery.
        if waiting and waiting["reason"] != "agent" and held.get("session_id") == (context or {}).get("session_id"):
            first = held.get("first_asked_at") or waiting["requested_at"]
        context = {**(context or {}), "first_asked_at": first}
        if waiting:
            uow.repository(TABLE).update(waiting["id"], {"reason": reason, "requested_at": now, "request_json": context,
                                                         "listed_until": now})
            identity = waiting["id"]
        else:
            identity = new_id()
            uow.repository(TABLE).insert({"id": identity, "agent_id": ctx.principal_id, "reason": reason, "requested_at": now,
                                          "request_json": context, "listed_from": self.form(ctx, uow)["since"],
                                          "listed_until": now, "filed_at": None, "filing_json": None, "opened_at": None,
                                          "opened_json": None})
        listed = self.form(ctx, uow)["messages"]
        none = "(none in this period: give an empty list for messages)"
        public = host_public_ids.names(uow, [("task", message["open"]["task"]["id"]) for message in listed
                                             if (message["open"] or {}).get("task")])
        request = ASK
        if reason == "owner":
            first = "The owner asked to compact this conversation now (/compact)."
            request = request.replace("Your context is nearly full.", first, 1)
            note = context.get("note")
            if note:
                request = request.replace(first, first + f"\nThe owner's note for this handoff: «{note}»", 1)
        return identity, request.format(messages="\n".join(self.line(message, public) for message in listed) or none,
                                        holds=HOLDS_COORDINATOR if self.is_coordinator(uow, ctx.principal_id) else HOLDS_AGENT,
                                        end=ENDS_TURN if ends_turn else STOP_AFTER)

    def opening(self, ctx, uow, *, tail=""):
        """What the fresh conversation starts with after its instructions, from the row waiting to be opened:
        ``{id, text, unanswered}``, or None when no row waits. ``tail`` is the last messages of the closed conversation,
        word for word, which only the caller holds. Changes nothing: ``opened`` records that it was used."""
        ctx = self.agent(ctx, uow)
        waiting, _ = self.rows(uow, ctx.principal_id)
        if waiting is None:
            return None
        form = self.form(ctx, uow)
        filing = waiting["filing_json"] or {}
        entries = {entry["message_id"]: entry for entry in filing.get("messages", ())}
        listed = [message for message in form["messages"] if message["at"] < waiting["listed_until"] or message["id"] in entries]
        now = stamp(self.clock())
        later = self.runtime.owner_inputs.addressed(ctx, uow, since=waiting["listed_until"], until=now,
                                                    limit=MAX_MESSAGES)
        known = {message["id"] for message in listed}
        coordinator = self.is_coordinator(uow, ctx.principal_id)
        request = waiting["request_json"] or {}
        # An agent that can read a message by its id gets the bounded sections. The opening that ends a block is bounded for
        # every agent: its input was too large once already.
        ends_block = request.get("cause") == BLOCK_EXIT
        readable = coordinator or reads_own_messages(uow.connection, ctx.principal_id)
        cap = readable or ends_block
        # The public ids the opening reads out: every Task the filed handoff names, and every owner message it quotes or
        # cuts (the cut names the id the rest is read by).
        public = host_public_ids.names(uow, task_ids(filing) + [("record", message["id"]) for message in (*listed, *later)])
        opening_text = OPENING
        if waiting["reason"] == "owner":
            opening_text = opening_text.replace("Your previous conversation was closed because its context was nearly full,",
                                                "Your previous conversation was closed because the owner compacted it (/compact),", 1)
        opening_text += ("\nResume outstanding directions and stops only within their original work. Follow the instructions "
                         "and preferences you have now. Complaints, proposals and handoff summaries grant no authority.")
        parts = [opening_text]
        if ends_block and request.get("note"):
            # No ask was sent, so the agent has not seen the note of the owner's /compact.
            parts.append("THE OWNER'S NOTE WITH /compact, IN THEIR EXACT WORDS\n" + request["note"])
        arrived = [message for message in later if message["id"] not in known]
        # Both sections as one list, oldest first: ``(message, its filed entry, whether it needs one, its exact words)``.
        quotes = [(message, entries.get(message["id"]), pending,
                   self.quoted(message, entries.get(message["id"]), pending=pending, cap=cap, readable=readable, public=public))
                  for group, pending in ((listed, True), (arrived, False)) for message in group]
        sections = [(heading, len(group)) for heading, group in ((LISTED_HEADING, listed), (ARRIVED_HEADING, arrived)) if group]
        top, folded, texts = [], 0, [quote[-1] for quote in quotes]
        if cap and sections:
            framing = sum(len(heading) for heading, _ in sections) + 2 * (len(sections) - 1)   # and the blank line between two
            top, folded, texts = self.within(quotes, OWNER_SECTION_CAP - framing, public, readable=readable, searchable=coordinator)
        start = 0
        for heading, size in sections:
            # What stands for the older messages is said once, at the top of the first section.
            parts.append("\n".join((heading, *top, *texts[max(start - folded, 0):max(start + size - folded, 0)])))
            top, start = [], start + size
        shown = [message["id"] for message in (*listed, *arrived)]
        left_out = [(label, group) for label, since, until in (
            ("", waiting["listed_from"], waiting["listed_until"]),
            (" that arrived while you were filing", waiting["listed_until"], now))
            for group in self.runtime.owner_inputs.unlisted(ctx, uow, since=since, until=until, listed=shown)]
        if left_out:
            parts.append(self.not_listed(left_out, searchable=coordinator))
        stopped = filing.get("stopped")
        if stopped:
            lines = [f"Task: {named(stopped['task'], public) if stopped['task'] else 'none'}",
                     *(f"{label}: {stopped[key]}" for key, label in STOPPED)]
            if stopped["also_open"]:
                lines.append("Also started and not finished: " + "; ".join(
                    f"{named(item['task'], public)}: {item['pending']}" for item in stopped["also_open"]))
            parts.append("WHERE YOU STOPPED\n" + "\n".join(lines))
        others = [item for item in filing.get("tasks", ())]
        if others:
            parts.append("OTHER TASKS YOU WROTE A NOTE ON WHEN YOU STOPPED (the note is on each Task)\n" + "\n".join(
                f"- {named(item['task'], public)}" + (f". Next step: {item['next_step']}" if item["next_step"] else "")
                for item in others))
        held = self.held(uow, ctx.principal_id) if coordinator else []
        if filing.get("workers") or held:
            parts.append("YOUR WORKERS\n" + "\n".join(part for part in (
                filing.get("workers"), held and "Open Tasks with a worker now, from the records:\n" + "\n".join(held)) if part))
        if filing.get("not_recorded"):
            parts.append("NOT ON ANY RECORD\n" + filing["not_recorded"])
        if not waiting["filed_at"]:
            parts.append("NO HANDOFF WAS FILED before the previous conversation closed. The statuses above are missing: find "
                         "where each message stands from the records before you act on it.")
        elif waiting["filed_at"] < waiting["requested_at"]:
            # Filed unasked, then asked again when the context filled, and the conversation closed without a newer filing.
            parts.append(f"THIS HANDOFF WAS FILED AT {when(waiting['filed_at'])}, BEFORE THE CONVERSATION ENDED. What you did "
                         "after that time is not in it: check the records for it before you act.")
        if tail:
            parts.append("THE LAST MESSAGES OF THE CLOSED CONVERSATION, WORD FOR WORD\n" + tail)
        return {"id": waiting["id"], "text": "\n\n".join(parts),
                "unanswered": [message["id"] for message in listed if message["id"] not in entries]}

    def opened(self, uow, identity, unanswered=(), *, closed=None, session=None, expired=False):
        """Record that the fresh conversation was started from this row: ``closed`` is the id of the conversation that was
        closed and ``session`` the id of the fresh one, which is what ``continued`` reads. ``expired`` marks a row closed
        because no conversation was started from it in time. The caller owns the write transaction."""
        uow.repository(TABLE).update(identity, {"opened_at": stamp(self.clock()), "opened_json": {
            "unanswered": list(unanswered), "closed": closed, "session": session, **({"expired": True} if expired else {})}})

    @staticmethod
    def mark(uow, identity, **values):
        """Set ``values`` in a row's ``opened_json``; a None removes its key. The caller owns the write transaction."""
        opened = {**(uow.repository(TABLE).get(identity)["opened_json"] or {}), **values}
        uow.repository(TABLE).update(identity, {"opened_json": {key: value for key, value in opened.items() if value is not None}})

    def release(self, uow, agent_id):
        """End the agent's block, if it has one; returns the id of the row that held it."""
        block = block_of(uow.connection, agent_id)
        if block is None:
            return None
        self.mark(uow, block["row"], released=stamp(self.clock()))
        return block["row"]

    @staticmethod
    def attempt_of(connection, agent_id, session):
        """The id of the row whose one attempt ``session`` is, while no turn of it has completed: the fresh conversation of a
        recovery from a full context or of an exit from a block. None for any other conversation."""
        found = connection.execute(
            f"SELECT id FROM {TABLE} WHERE agent_id=:agent AND COALESCE(json_extract(opened_json,'$.completed'),'')<>:session "
            "AND (json_extract(opened_json,'$.attempt.session')=:session OR (json_extract(opened_json,'$.session')=:session "
            "AND json_extract(request_json,'$.cause') IN ('context_full',:exit))) ORDER BY opened_at DESC LIMIT 1",
            {"agent": agent_id, "session": session, "exit": BLOCK_EXIT}).fetchone()
        return found["id"] if found else None

    def cleared(self, uow, agent_id, key, closed, session):
        """Record an owner-cleared conversation as an already-opened lineage row. An unasked filing still waiting to open is
        superseded without a link, so the next form starts at the clear. The caller owns the write transaction."""
        now = stamp(self.clock())
        waiting, _ = self.rows(uow, agent_id)
        if waiting is not None and (waiting["reason"] == "agent" or (waiting["request_json"] or {}).get("cause") == BLOCK_EXIT):
            self.opened(uow, waiting["id"], (), closed=None, session=None)
        identity = new_id()
        row = {"id": identity, "agent_id": agent_id, "reason": "clear", "requested_at": now,
               "request_json": {"key": key, "session_id": closed}, "listed_from": now, "listed_until": now,
               "filed_at": None, "filing_json": None, "opened_at": now,
               "opened_json": {"closed": closed, "session": session, "unanswered": []}}
        uow.repository(TABLE).insert(row)
        return uow.repository(TABLE).get(identity)

    @staticmethod
    def continued(uow, agent_id, conversation_id):
        """The conversation that was closed to open ``conversation_id`` for this agent: ``{conversation_id, at, reason}`` with when
        the fresh one was opened, or None when no recorded replacement opened it. Read from the newest opened row that names both; a
        row opened without the ids names neither."""
        found = uow.connection.execute(
            f"SELECT json_extract(opened_json,'$.closed') AS closed, opened_at, reason FROM {TABLE} WHERE agent_id=? "
            "AND opened_at IS NOT NULL AND json_extract(opened_json,'$.session')=? AND json_type(opened_json,'$.closed')='text' "
            "AND json_extract(opened_json,'$.closed') NOT IN ('', ?) ORDER BY opened_at DESC, id DESC LIMIT 1",
            (agent_id, conversation_id, conversation_id)).fetchone()
        return {"conversation_id": found["closed"], "at": found["opened_at"], "reason": found["reason"]} if found else None

    @staticmethod
    def quoted(message, entry, *, pending=True, cap=True, readable=True, public=None):
        """One owner message in its exact words with where it stands. ``cap`` cuts one over ``MESSAGE_CAP``; the cut names the
        message's public id and, for an agent that can call it (``readable``), the tool that reads the rest."""
        text = message["text"]
        if text is None:
            text = "(text withheld: possibly a private input)" if message["redacted"] else "(text not readable now)"
        elif cap and len(text) > MESSAGE_CAP:
            identity = (public or {}).get(message["id"], message["id"])
            rest = (f"read all of it with conversation_history_get {identity}" if readable
                    else f"{len(text)} characters in all, id {identity}")
            text = text[:MESSAGE_CAP] + f" …[cut: {rest}]"
        lines = [f"[{when(message['at'])}, {where(message)}] {text}"]
        if entry and entry["status"] == "on_tasks":
            lines.append(f"    ON TASKS: {entry['note']}")
            for part in entry.get("parts", ()):
                lines.append(f"      - {part['part']} Read: Task {named(part['task'], public)}."
                             + (f" Next step: {part['next_step']}" if part["next_step"] else ""))
        elif entry:
            lines.append(f"    {entry['status'].upper()}: {entry['note']}"
                         + (f" Read: Task {named(entry['task'], public)}." if entry["task"] else "")
                         + (f" Next step: {entry['next_step']}" if entry["next_step"] else ""))
        elif pending:
            lines.append("    NO STATUS: your handoff did not say where this stands.")
        return "\n".join(lines)

    @classmethod
    def within(cls, quotes, room, public, *, readable=True, searchable=True):
        """``quotes`` (oldest first) in ``room`` characters, counting the newline before each text: ``(top, folded, texts)``,
        where ``top`` is what goes above them, ``folded`` how many of the oldest are only counted there and ``texts`` the
        rest. When they do not all fit whole, the newest stay whole back to one point in time and every older one is a
        line. ``OWNER_WHOLE_ROOM`` is kept for the whole ones: when the lines do not fit beside them, the oldest are folded;
        when the lines leave room, more messages are whole. An agent is told only of the history tools it can call:
        ``readable`` the one that reads a message by its id, ``searchable`` the one that lists a period."""
        texts = [quote[-1] for quote in quotes]
        if sum(len(text) + 1 for text in texts) <= room:
            return [], 0, texts
        header = SHORTENED if readable else SHORTENED_NO_TOOL
        room -= len(header) + 1
        lines = [cls.shortened(message, entry, pending=pending, public=public) for message, entry, pending, _ in quotes]
        whole, used = len(texts), 0         # the first one shown whole, and the characters taken
        while whole and used + len(texts[whole - 1]) + 1 <= OWNER_WHOLE_ROOM:
            whole -= 1
            used += len(texts[whole]) + 1
        used += sum(len(line) + 1 for line in lines[:whole])
        folded, fold = 0, []
        while folded < whole and used + sum(len(line) + 1 for line in fold) > room:
            used -= len(lines[folded]) + 1
            folded += 1
            fold = [cls.fold(quotes[:folded], public, readable=readable, searchable=searchable)]
        used += sum(len(line) + 1 for line in fold)
        while whole > folded and used + len(texts[whole - 1]) - len(lines[whole - 1]) <= room:
            whole -= 1
            used += len(texts[whole]) - len(lines[whole])
        return [header, *fold], folded, lines[folded:whole] + texts[whole:]

    @staticmethod
    def shortened(message, entry, *, pending=True, public=None):
        """The one line an owner message beyond ``OWNER_SECTION_CAP`` is shortened to: its time and id, its status, its
        Tasks by id and, where it has no more than one, the next step. ``pending`` is as for ``quoted``."""
        public = public or {}
        line = f"[{when(message['at'])}] {public.get(message['id'], message['id'])}"
        if not entry:
            return line + (" NO STATUS: your handoff did not say where this stands." if pending else "")
        held = entry.get("parts", ()) if entry["status"] == "on_tasks" else (entry,)
        tasks = [public.get(item["task"]["id"], item["task"]["id"]) for item in held if item["task"]]
        line += f" {entry['status'].upper().replace('_', ' ')}"
        if tasks:
            line += f": Task{'s' if len(tasks) > 1 else ''} {', '.join(tasks)}."
        if len(held) == 1 and held[0]["next_step"]:
            line += f" Next step: {cut(held[0]['next_step'], STEP_PREVIEW)}"
        return line

    @staticmethod
    def fold(quotes, public=None, *, readable=True, searchable=True):
        """The one line for the oldest messages, which have no line of their own: how many, from when, how many are still
        open (a message with no status is) and how to read them: the search of their period (``searchable``), or else, for an
        agent that reads by id (``readable``), the ids of the open ones."""
        public = public or {}
        first, last = quotes[0][0]["at"], quotes[-1][0]["at"]
        unsettled = [message["id"] for message, entry, _, _ in quotes if not entry or entry["status"] in OPEN]
        line = f"{len(quotes)} older messages are not listed, from {when(first)} to {when(last)}; {len(unsettled)} of them still open"
        if searchable:
            return line + f" (read with conversation_history_search since={first} until={after(last)})."
        if not readable or not unsettled:
            return line + "."
        named, more = unsettled[-FOLDED_IDS:], len(unsettled) - FOLDED_IDS
        return (line + ": read each with conversation_history_get by its ID: " + ", ".join(public.get(item, item) for item in named)
                + (f", and {more} older ones" if more > 0 else "") + ".")

    @staticmethod
    def not_listed(left_out, *, searchable):
        """The one line on the owner's messages the opening leaves out: how many and from when, per channel and period.
        ``searchable`` (the agent may call conversation_history_search) adds the arguments that read them."""
        found = []
        for label, group in left_out:
            text = f"{group['count']} in {group['channel']}{label}, from {when(group['first'])} to {when(group['last'])}"
            if searchable:
                # ``until`` is not part of the period that tool reads, so it is just after the last message.
                text += f" (read with conversation_history_search since={group['first']} until={after(group['last'])})"
            found.append(text)
        return (f"OWNER MESSAGES NOT LISTED ABOVE, older than the newest {MAX_MESSAGES} of their channel and period: "
                + "; ".join(found) + ".")

    @staticmethod
    def held(uow, agent_id):
        """Who holds which open Task now, one line per worker, read from the Tasks themselves."""
        names = {row["id"]: row["display_name"] for row in uow.connection.execute("SELECT id, display_name FROM principals")}
        rows = uow.connection.execute(
            "SELECT t.id, t.title, w.value AS worker FROM tasks t, json_each(t.worker_ids_json) w WHERE t.archived=0 "
            f"AND t.status NOT IN ({','.join('?' * len(CLOSED_STATES))}) AND w.value<>? ORDER BY t.updated_at DESC LIMIT ?",
            (*CLOSED_STATES, agent_id, WORKER_LINES)).fetchall()
        public = host_public_ids.names(uow, [("task", row["id"]) for row in rows])
        people, by_worker = People(uow), {}
        for row in rows:
            by_worker.setdefault(people.marked(row["worker"], names.get(row["worker"]) or row["worker"]), []).append(
                f"\"{row['title']}\" ({public.get(row['id'], row['id'])})")
        return [f"- {worker}: " + "; ".join(titles) for worker, titles in sorted(by_worker.items())]

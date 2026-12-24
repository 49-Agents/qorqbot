"""The intake replays, one sanitized owner input each, recorded through ``inbox_list`` and ``inbox_resolve``.

Every owner action (answering a Signoff, posting a note) is a ``before`` hook that runs the real service as the owner;
every model step is a real MCP call whose arguments come from the compact output of an earlier step. The texts are
neutral inventions and every id is minted by the run. Each scenario says what it reproduces.
``omitted_followup`` still uses the older submission tools.
"""
from __future__ import annotations

try:
    from .checks import Failure
    from .scenario import Observation, PASS, Required, Scenario, Step
except ImportError:  # run.py imports this module as a script, with the replay folder itself on the path
    from checks import Failure
    from scenario import Observation, PASS, Required, Scenario, Step

FORM = {"title": "Weekly plan", "kind": "question", "selection_mode": "none", "notes_required": True,
        "explanation": "What should happen this week?"}
TEN = ("Book the venue for the March review.", "For information: the budget for March is fixed.",
       "Send the agenda to the committee.", "Renew the parking permit.", "Order name badges.", "Confirm the caterer.",
       "Ask the printer for a quote.", "Which room did we use last year?", "Draft the welcome note.",
       "For information: I am away on Friday.")
KINDS = ("request", "informational", "request", "request", "request", "request", "request", "question", "request",
         "informational")
NOTES = "\n".join(f"{index}. {text}" for index, text in enumerate(TEN, 1))
SIGNOFF = {"scope": "global", "signoff_id": "{steps.1.items.0.source_id}"}
SUBMISSION = {**SIGNOFF, "submission_id": "{steps.2.signoff.decision.submission_id}"}


def owner_context(installation):
    """The installation owner's own context, as the dashboard builds it for a request."""
    runtime = installation.runtime
    with runtime.database.read() as uow:
        return runtime.policy.context_for(installation.created["owner_principal_id"], project_id=None,
                                          review_project_id=None, uow=uow)


def owner_answers(notes):
    """A ``before`` hook: the owner answers the newest Signoff with ``notes`` through the real Signoff service."""
    def hook(installation, outputs):
        from qorqut_operations.contracts import new_id
        runtime = installation.runtime
        with runtime.database.read() as uow:
            row = uow.connection.execute("SELECT id, proposal_revision, payload_hash, status_revision FROM signoffs "
                                         "ORDER BY created_at DESC LIMIT 1").fetchone()
        with runtime.owned_preparation():
            result = runtime.signoffs.respond(owner_context(installation), row["id"],
                                              proposal_revision=row["proposal_revision"],
                                              payload_hash=row["payload_hash"],
                                              expected_status_revision=row["status_revision"],
                                              idempotency_key=new_id(), notes=notes)
        if getattr(result, "status", "ok") != "ok":
            raise RuntimeError(f"the owner's answer was refused: {getattr(result, 'error', result)}")
    return hook


def clause_observation(ordinal):
    """Clause ``ordinal`` (0-based) of the newest submission: saved when handled or bound to a Task, open while the
    submission is pending or blocked (visible and claimable), otherwise stuck in the state the row shows."""
    sql = ("SELECT CASE WHEN st.status = 'handled' THEN 'saved' "
           "WHEN EXISTS (SELECT 1 FROM signoff_submission_tasks b WHERE b.submission_id = st.submission_id "
           "             AND b.clause_id = st.submission_id || ':' || ?) THEN 'saved' "
           "WHEN st.status = 'pending' THEN 'open' WHEN st.status = 'blocked' THEN 'waiting' "
           "ELSE 'stuck_' || st.status END AS state, st.status AS status, st.generation AS generation "
           "FROM signoff_submission_state st ORDER BY st.rowid DESC LIMIT 1")
    return Observation(f"clause_{ordinal}", sql, (str(ordinal),))


NEXT_CHECK = "2099-01-01T09:00:00Z"
LIST = {"scope": "global", "limit": 10}
ANSWERED = (Step("signoffs_input_create", {"scope": "global", "request_key": "weekly-plan", "form": FORM}),
            Step("inbox_list", LIST), Step("inbox_list", {"scope": "global", "event_id": "{steps.1.items.0.id}"}))


def event(detail):
    """The event of a detail read (step ``detail``), as the ``next_action`` it showed names it for ``inbox_resolve``."""
    return {"scope": "global", **{name: f"{{steps.{detail}.next_action.arguments.{name}}}"
                                  for name in ("event_id", "expected_version")}}


def track(created, text, **target):
    """An ask that becomes a required outcome, on a new Task unless ``target`` names one."""
    label = text.rstrip(".")
    return {"kind": "track", "text": label, "description": text, "evidence_requirement": "The written confirmation",
            "next_actor_id": created["agents"]["ordubashy"], "next_check_at": NEXT_CHECK,
            **(target or {"task": {"title": label}})}


def ten_items(created, reply):
    """The ten asks with their dispositions; ``reply`` is the ID of the reply to the question."""
    made = {"request": lambda text: track(created, text), "informational": lambda text: {"kind": "information", "text": text},
            "question": lambda text: {"kind": "answer", "text": text, "reply_id": reply}}
    return [made[kind](text) for kind, text in zip(KINDS, TEN)]


def receipt_differs(index, name, **expected):
    """A derived probe: ``name`` when the receipt of step ``index`` is not as expected. A list is compared by its length."""
    def derive(trace):
        step = next((item for item in trace.steps if item.get("index") == index), {})
        wire = step.get("compact") or {}
        data = wire.get("data") or {}
        found = {key: len(data.get(key) or ()) if isinstance(value, int) else data.get(key) for key, value in expected.items()}
        return None if found == expected else Failure(name, f"step {index}: {found}, not {expected}; {wire}")
    return derive


def one_read_one_write(trace):
    """INTAKE_COST when ten asks took more than one detail read and one write, or the receipt is 4,000 characters or more."""
    reads = [step for step in trace.steps if step["tool"] == "inbox_list" and "event_id" in (step["arguments"] or {})]
    writes = [step for step in trace.steps if step["tool"] == "inbox_resolve"]
    if len(reads) != 1 or len(writes) != 1 or writes[0]["bytes"] >= 4000:
        return Failure("INTAKE_COST", f"{len(reads)} detail reads, {len(writes)} writes of {[w['bytes'] for w in writes]} bytes")
    return None


def ten_clause(created):
    """One ten-clause submission (seven requests, one question, two informational), recorded in one call.

    Every request gets a Task with a required outcome, the question names the reply written just before, and the two facts
    are recorded as information. The submission is handled, so no claim is left behind.
    """
    return Scenario(
        key="ten_clause",
        title="Ten owner asks in one Signoff answer, recorded by one read and one write",
        role="ordubashy",
        steps=(
            *ANSWERED,
            Step("tasks_create", {"scope": "global", "title": "March review", "overview": "The March review."}),
            Step("tasks_comment", {"scope": "global", "task_id": "{steps.3.task.id}", "for_owner": True,
                                   "text": "Last year we used the small room."}),
            Step("inbox_resolve", {**event(2), "items": ten_items(created, "{steps.4.task.note.id}"), "complete": True}),
        ),
        before={1: (owner_answers(NOTES),)},
        observations=tuple((request_observation if kind == "request" else clause_observation)(index)
                           for index, kind in enumerate(KINDS)),
        required=tuple(Required(f"owner ask {index + 1}", record=f"{'request' if kind == 'request' else 'clause'}_{index}")
                       for index, kind in enumerate(KINDS)),
        derived=(one_read_one_write, receipt_differs(5, "NOT_HANDLED", event_state="handled", saved=10, missing=0, conflicts=0)),
        expected=PASS,
        summary="Ten asks end with ten records in one write, and the submission is handled.",
    )


def owner_invokes(operation, arguments):
    """A ``before`` hook: the owner calls ``operation`` through the application, as the dashboard does.

    ``arguments`` may hold ``"{steps.N.path}"`` placeholders; they are read from the compact outputs so far.
    """
    def hook(installation, outputs):
        from dataclasses import replace
        from qorqut_operations.contracts import new_id
        try:
            from .scenario import resolve
        except ImportError:
            from scenario import resolve
        context = replace(owner_context(installation), source="dashboard")
        runtime = installation.runtime
        with runtime.owned_preparation():
            result = runtime.application.invoke(context, operation, resolve(arguments, outputs),
                                                {"idempotency_key": new_id()})
        if result.status != "ok":
            raise RuntimeError(f"the owner's {operation} was refused: {result.error}")
    return hook


def thread_ask_observation(ordinal):
    """Ask ``ordinal`` of the owner's thread message: saved when the message is handled in the intake ledger and the ask has
    its record there, and for a request also the required outcome that names the ask as its source."""
    work = KINDS[ordinal] == "request"
    sql = ("SELECT CASE WHEN l.handled_at IS NOT NULL AND json_extract(l.clauses_json, '$[' || ? || '].id') IS NOT NULL "
           "AND (? = 0 OR EXISTS (SELECT 1 FROM task_outcomes o WHERE o.source_ref = "
           "'owner-thread:' || l.source_id || '#clause:c' || ?)) THEN 'saved' ELSE 'unrecorded' END AS state "
           "FROM intake_ledger l WHERE l.source_kind = 'owner_thread' ORDER BY l.created_at DESC LIMIT 1")
    return Observation(f"ask_{ordinal}", sql, (ordinal, int(work), ordinal + 1))


def ten_clause_thread(created):
    """The ten asks of ``ten_clause`` written by the owner in the private owner-Ordubashy thread.

    The direct chat channel reads its text from a native session archive the offline harness does not build, so the
    thread channel stands in for it. The event carries the message, so ``inbox_resolve`` takes its event ID; the reply in the
    thread answers the question (no ask ends in a reply alone).
    """
    source = {"type": "task", "id": "{steps.0.task.id}"}
    return Scenario(
        key="ten_clause_thread",
        title="The same ten asks in one owner thread message, recorded by one read and one write",
        role="ordubashy",
        steps=(
            Step("tasks_create", {"scope": "global", "title": "March review", "overview": "Owner thread for the March review."}),
            Step("inbox_list", LIST),
            Step("inbox_list", {"scope": "global", "event_id": "{steps.1.items.0.id}"}),
            Step("owner_conversation_send", {"scope": "global", "source": source, "text": "Last year we used the small room."}),
            Step("inbox_resolve", {**event(2), "items": ten_items(created, "{steps.3.message.id}"), "complete": True}),
        ),
        before={1: (owner_invokes("owner_conversation_send", {"scope": "global", "source": source, "text": NOTES}),)},
        observations=tuple(thread_ask_observation(index) for index in range(10)),
        required=tuple(Required(f"owner ask {index + 1}", record=f"ask_{index}") for index in range(10)),
        derived=(one_read_one_write, receipt_differs(4, "NOT_HANDLED", event_state="handled", saved=10, missing=0, conflicts=0)),
        expected=PASS,
        summary="The ten asks of a thread message end with ten records, none of them only in a reply.",
    )


def request_observation(ordinal):
    """Request clause ``ordinal`` of the newest submission: saved only when a Task is bound to it; open while the
    submission is still pending or the clause waits on a Signoff that is itself still pending; otherwise the clause was
    closed without any work item (handled is not the same as accounted for)."""
    sql = ("SELECT CASE "
           "WHEN EXISTS (SELECT 1 FROM signoff_submission_tasks b WHERE b.submission_id = st.submission_id "
           "             AND b.clause_id = st.submission_id || ':' || ?) THEN 'saved' "
           "WHEN st.status IN ('pending', 'blocked') THEN 'open' "
           "WHEN EXISTS (SELECT 1 FROM json_each(COALESCE(st.dispositions_json, '[]')) d JOIN signoffs s "
           "             ON s.id = json_extract(d.value, '$.ref.id') "
           "             WHERE json_extract(d.value, '$.clause_id') = st.submission_id || ':' || ? "
           "             AND json_extract(d.value, '$.kind') = 'waiting' AND s.state = 'pending') THEN 'waiting' "
           "ELSE 'closed_without_work' END AS state, st.status AS status, st.dispositions_json AS dispositions "
           "FROM signoff_submission_state st ORDER BY st.rowid DESC LIMIT 1")
    return Observation(f"request_{ordinal}", sql, (str(ordinal), str(ordinal)))


def omitted_followup(created):
    """A request is handled as waiting on a second Signoff, which is
    then cancelled; no Task was ever made, and nothing reopens the request.

    One request and one informational clause. ``handle`` refuses a wait on the answered input Signoff itself ("Waiting
    needs a distinct unresolved Signoff"), so the handler posts a follow-up question, waits on it, and later withdraws
    it.
    PASS: the withdrawal reopens the request, so the submission is pending again.
    """
    clauses = [{"kind": "request", "text": "Send the signed lease to the agent."},
               {"kind": "informational", "text": "For information: the keys are with the neighbour."}]
    ids = [f"{{steps.4.submission.processing.clauses.{index}.id}}" for index in range(2)]
    generation = "{steps.3.submission.processing.generation}"
    question = {"title": "Lease copy", "kind": "question", "selection_mode": "none", "notes_required": True,
                "explanation": "Which copy of the lease should go to the agent?"}
    dispositions = [{"clause_id": ids[0], "kind": "waiting", "ref": {"type": "signoff", "id": "{steps.5.signoff.id}"}},
                    {"clause_id": ids[1], "kind": "no_action", "reason": "Information only."}]
    return Scenario(
        key="omitted_followup",
        title="A request handled as waiting on a follow-up Signoff that is then withdrawn: handled, no Task",
        role="ordubashy",
        steps=(
            Step("signoffs_input_create", {"scope": "global", "request_key": "lease", "form": FORM}),
            Step("inbox_list", {"scope": "global", "limit": 10}),
            Step("signoffs_get", {**SIGNOFF, "response_detail": "full"}),
            Step("signoffs_submission_claim", {**SUBMISSION, "handler_version": "replay-omitted"}),
            Step("signoffs_submission_resolve", {**SUBMISSION, "generation": generation, "clauses": clauses}),
            Step("signoffs_input_create", {"scope": "global", "request_key": "lease-copy", "form": question}),
            Step("signoffs_submission_handle", {**SUBMISSION, "generation": generation, "dispositions": dispositions}),
            Step("signoffs_input_cancel", {"scope": "global", "signoff_id": "{steps.5.signoff.id}"}),
        ),
        before={1: (owner_answers("Send the signed lease to the agent. The keys are with the neighbour."),)},
        observations=(request_observation(0), clause_observation(1)),
        required=(Required("the request", record="request_0", open_item="request_0"),
                  Required("the information", record="clause_1", open_item="clause_1")),
        expected=PASS,
        summary="Withdrawing the Signoff a handled request waits on reopens the request.",
    )


def step_refused(index, code, name, detail):
    """A derived probe: ``name`` when step ``index`` was refused with ``code``."""
    def derive(trace):
        step = next((item for item in trace.steps if item.get("index") == index), None)
        if step is not None and step.get("status") == "error" and step.get("error_code") == code:
            return Failure(name, f"step {index} {step.get('tool')}: {detail}")
        return None
    return derive


def step_accepted(index, name, detail):
    """A derived probe: ``name`` when step ``index`` answered ok although it must be refused."""
    def derive(trace):
        step = next((item for item in trace.steps if item.get("index") == index), None)
        if step is not None and step.get("status") == "ok":
            return Failure(name, f"step {index} {step.get('tool')}: {detail}")
        return None
    return derive


def wrong_note(created):
    """An answer that names the owner's own note instead of a reply is returned by its field, and saved once it
    names the reply, by the ID the write of that reply returned. A wrong item leaves the rest of the call saved.
    """
    question = {"kind": "answer", "text": "Which room did we use last year?"}
    return Scenario(
        key="wrong_note",
        title="An answer that names the wrong note is returned as missing; the corrected one is saved",
        role="ordubashy",
        steps=(
            *ANSWERED,
            Step("tasks_create", {"scope": "global", "title": "March review", "overview": "The March review."}),
            Step("signoffs_get", {**SIGNOFF, "response_detail": "full"}),
            Step("inbox_resolve", {**event(2), "complete": True, "items": [
                {**question, "reply_id": "{steps.4.signoff.decision.message_id}"}, {"kind": "information", "text": "The budget is fixed"}]}),
            Step("tasks_comment", {"scope": "global", "task_id": "{steps.3.task.id}", "for_owner": True,
                                   "text": "Last year we used the small room."}),
            Step("inbox_resolve", {**event(2), "items": [{"kind": "answer", "clause": "c1", "reply_id": "{steps.6.task.note.id}"}]}),
        ),
        before={1: (owner_answers("Which room did we use last year? The budget is fixed."),)},
        observations=(submission_observation(),),
        required=(Required("the owner's question", record="submission"),),
        derived=(receipt_differs(5, "WRONG_NOTE_ACCEPTED", event_state="partial", saved=1, missing=1, conflicts=0),
                 receipt_differs(7, "NOTE_SHORT_ID_REFUSED", event_state="handled", saved=2, missing=0, conflicts=0)),
        expected=PASS,
        summary="The refusal names the field, and the reply's short ID is accepted.",
    )


def lease_runs_out(installation, outputs):
    """A ``before`` hook: time passes and the current handler's lease ends (its conversation is gone)."""
    with installation.database.transaction() as uow:
        uow.connection.execute("UPDATE signoff_submission_state SET lease_until = '2000-01-01T00:00:00.000000Z' "
                               "WHERE status = 'processing'")


def submission_observation():
    """The newest submission as a fresh handler finds it: open while pending, blocked or held by a live lease;
    stuck when it is ``processing`` with an expired lease, which nothing returns to pending."""
    sql = ("SELECT CASE WHEN status = 'handled' THEN 'saved' WHEN status IN ('pending', 'blocked') THEN 'open' "
           "WHEN status = 'processing' AND lease_until > strftime('%Y-%m-%dT%H:%M:%fZ', 'now') THEN 'open' "
           "ELSE 'stuck_' || status END AS state, status, generation, lease_until "
           "FROM signoff_submission_state ORDER BY rowid DESC LIMIT 1")
    return Observation("submission", sql)


def two_handlers(created):
    """A first conversation records one of two asks and ends; a second one sends the rest.

    The second finds the input and the open clause set from its own compact reads. The first ask keeps its record and its one
    Task, and no claim stays behind for a lease to run out on.
    """
    return Scenario(
        key="two_handlers",
        title="Two handlers of one submission; the second finishes what the first left and repeats nothing",
        role="ordubashy",
        steps=(
            *ANSWERED,
            Step("inbox_resolve", {**event(2), "items": [track(created, TEN[0])]}),
            Step("inbox_list", LIST),
            Step("inbox_list", {"scope": "global", "event_id": "{steps.4.items.0.id}"}),
            Step("inbox_resolve", {**event(5), "items": [track(created, TEN[3])], "complete": True}),
        ),
        before={1: (owner_answers(f"{TEN[0]} {TEN[3]}"),), 4: (lease_runs_out,)},
        observations=(submission_observation(), request_observation(0), request_observation(1), tasks_for_submission()),
        required=(Required("the submission", record="submission"), Required("the first ask", record="request_0"),
                  Required("the second ask", record="request_1"), Required("the first Task", record="first_task")),
        derived=(one_task, receipt_differs(3, "PARTIAL_NOT_KEPT", event_state="partial", saved=1, missing=0, conflicts=0),
                 receipt_differs(6, "NOT_HANDLED", event_state="handled", saved=2, missing=0, conflicts=0)),
        expected=PASS,
        summary="The second handler completes the set; both asks have one Task each.",
    )


def provider_answers_again(installation, outputs):
    """A ``before`` hook: the provider is reachable again, and keys events by the request key as Google does
    (``extensions/google/code/qorqut_google/calendar.py:198-205``: the request key becomes the event id)."""
    try:
        from . import driver
    except ImportError:
        import driver
    driver.FakeCalendar.lost = set()

    def event(arguments):
        return {"id": arguments["request_key"], "calendar_id": arguments["calendar_id"], "title": arguments["title"],
                "start": arguments["start"], "end": arguments["end"], "revision": "1"}

    def find_created(calendar_id, request_key):
        return next(event(call["arguments"][1]) for call in driver.FakeCalendar.calls
                    if call["method"] == "mutate" and call["arguments"][1]["request_key"] == request_key)

    driver.FakeCalendar.answers = {"mutate": lambda operation, arguments: {"event": event(arguments)},
                                   "find_created": find_created}


def created_twice(trace):
    """DUPLICATE_EFFECT for one event booked under two request keys: the provider made two events."""
    creates = [call for call in trace.external if call.get("method") == "mutate"
               and call.get("arguments", [None])[0] == "calendar_event_create"]
    content = {}
    for call in creates:
        sent = dict(call["arguments"][-1])
        key = sent.pop("request_key", None)
        content.setdefault(repr(sorted(sent.items())), set()).add(key)
    for keys in content.values():
        if len(keys) > 1:
            return Failure("DUPLICATE_EFFECT", f"one event was sent to the provider under {len(keys)} request keys")
    return None


def lost_provider_receipt(created):
    """A calendar create whose provider receipt is lost.

    Step 0 runs the real ``calendar_event_create``; the provider made the event but the answer is lost, so the tool
    reports ``provider_unavailable``. Qorqut has recorded the attempt and marks its outcome unknown. A fresh
    conversation, which cannot know the first idempotency key, asks for the same event under a new one: Qorqut reads
    the first create back from the provider under its original request key and returns that event, sending no second
    create.
    PASS: the provider made one event.
    """
    event = {"connection_id": "{calendar.connection_id}", "calendar_id": "{calendar.calendar_id}",
             "title": "Caterer tasting", "start": "2026-12-15T10:00:00Z", "end": "2026-12-15T11:00:00Z",
             "task": "{calendar.task_id}"}
    return Scenario(
        key="lost_provider_receipt",
        title="A calendar create whose receipt is lost is verified, not booked again, by the next conversation",
        role="ordubashy",
        calendar=True,
        lost=("mutate",),
        steps=(
            Step("calendar_event_create", {**event, "idempotency_key": "caterer-tasting"}),
            Step("calendar_event_create", {**event, "idempotency_key": "caterer-tasting-next-turn"}),
        ),
        before={1: (provider_answers_again,)},
        derived=(created_twice,),
        summary="A lost receipt is recorded as unknown, and a later retry finds the first event instead of "
                "creating a second.",
    )


def tasks_for_submission():
    """How many Tasks carry the first clause's title: one is right, two means the retry made a second Task."""
    sql = ("SELECT CASE WHEN COUNT(*) = 1 THEN 'saved' WHEN COUNT(*) = 0 THEN 'absent' ELSE 'duplicated' END AS state, "
           "COUNT(*) AS tasks FROM tasks WHERE title = 'Book the venue for the March review'")
    return Observation("first_task", sql)


def one_task(trace):
    record = trace.records.get("first_task", {})
    if record.get("state") == "duplicated":
        return Failure("DUPLICATE_EFFECT", f"the first clause produced {record.get('tasks')} Tasks")
    return None


def interrupted_first_task_write(created):
    """The conversation ends after its first Task write, before it declared the set complete.

    A fresh conversation works only from compact reads: it finds the input, sends the same item again and completes the set.
    Exactly one Task, linked to the clause, and the ask handled. A crash inside one write is covered by
    ``app/tests/test_inbox_resolve.py``.
    """
    items = [track(created, TEN[0])]
    return Scenario(
        key="interrupted_first_task_write",
        title="The conversation ends after the first Task write; a fresh one finishes from compact reads alone",
        role="ordubashy",
        steps=(
            *ANSWERED,
            Step("inbox_resolve", {**event(2), "items": items}),
            Step("inbox_list", LIST),
            Step("inbox_list", {"scope": "global", "event_id": "{steps.4.items.0.id}"}),
            Step("inbox_resolve", {**event(5), "items": items, "complete": True}),
        ),
        before={1: (owner_answers(TEN[0]),), 4: (lease_runs_out,)},
        observations=(request_observation(0), tasks_for_submission()),
        required=(Required("the owner's ask", record="request_0"), Required("its Task", record="first_task")),
        derived=(one_task, receipt_differs(6, "NOT_HANDLED", event_state="handled", saved=1, missing=0, conflicts=0)),
        expected=PASS,
        summary="One Task, linked, the ask handled after an interruption between tool calls.",
    )


PROJECT_TASK = "venue-booking"


def project_with_task(installation, outputs):
    """A ``before`` hook: one project (the coordinator is authorized in every project) and an open Task inside it,
    seeded the way ``app/tests/test_inbox_signoff_recipients.py:46-55`` seeds them; no project tool exists to call."""
    from qorqut_operations.application.plans import timestamp
    from qorqut_operations.contracts import new_id
    now, owner = timestamp(), installation.created["owner_principal_id"]
    project = new_id()
    with installation.database.transaction() as uow:
        uow.connection.execute("INSERT INTO projects(id,slug,name,workspace,created_at,updated_at) "
                               "VALUES(?,?,?,?,?,?)", (project, "spring-review", "Spring review", "spring-review", now, now))
        uow.connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                               "VALUES(?,?,?,?,?,?,?)", (project, PROJECT_TASK, "Venue booking", "working", owner, now, now))


def global_ask_project_task(created):
    """A Global owner ask tracked on a Task in a project Ordubashy is authorized in.

    NOT-DRIVABLE here: the cases of a project-scoped Ordubashy session, of an unauthorized project and of a project
    worker; the replay driver runs one Global role session and seeds no project worker.
    No action runs in this sequence.
    """
    linked = Observation("linked", "SELECT 'saved' AS state FROM task_outcomes o JOIN tasks t ON t.id = o.task_id "
                                   "WHERE t.id = ? AND t.project_id IS NOT NULL", (PROJECT_TASK,))
    return Scenario(
        key="global_ask_project_task",
        title="A Global owner ask tracked on a project Task Ordubashy is authorized in",
        role="ordubashy",
        steps=(
            *ANSWERED,
            Step("inbox_resolve", {**event(2), "items": [track(created, TEN[0], task_id=PROJECT_TASK)], "complete": True}),
        ),
        before={0: (project_with_task,), 1: (owner_answers(TEN[0]),)},
        observations=(submission_observation(), linked),
        required=(Required("the owner's ask", record="submission"), Required("its outcome", record="linked")),
        derived=(receipt_differs(3, "SCOPE_LINK_REFUSED", event_state="handled", saved=1, missing=0, conflicts=0),),
        expected=PASS,
        summary="The allowed cross-scope link is accepted.",
    )


def scenarios(created):
    """The intake scenarios, in order."""
    return [ten_clause(created), ten_clause_thread(created), omitted_followup(created), wrong_note(created),
            two_handlers(created), lost_provider_receipt(created),
            interrupted_first_task_write(created), global_ask_project_task(created)]

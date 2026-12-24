"""The replays outside Signoff intake, driven through the real tools.

Each scenario says what it reproduces and which property must hold. Owner and
host actions between model steps are ``before`` hooks; texts are neutral inventions and every id is minted by the run.
"""
from __future__ import annotations

import json

try:
    from . import driver
    from .checks import Failure
    from .intake_scenarios import step_accepted
    from .scenario import Observation, PASS, Required, Scenario, Step
except ImportError:  # run.py imports this module as a script, with the replay folder itself on the path
    import driver
    from checks import Failure
    from intake_scenarios import step_accepted
    from scenario import Observation, PASS, Required, Scenario, Step

CLOSED_TASK = "paper-stock-samples"


def closed_task(installation, outputs):
    """A ``before`` hook: the Task an old assignment names was closed weeks ago."""
    from qorqut_operations.application.plans import timestamp
    now, owner = timestamp(), installation.created["owner_principal_id"]
    with installation.database.transaction() as uow:
        uow.connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                               "VALUES(NULL,?,?,?,?,?,?)", (CLOSED_TASK, "Paper stock samples", "done",
                                                            owner, now, now))


def stale_assignment(created):
    """An old assignment is replayed against a Task that was closed since.

    The rule "check current records before replaying old actions" is instruction text only (``inbox.md:91-92``). The
    model here does not read first: it adds the old assignment's acceptance item straight onto the done Task. A storage
    trigger refuses it (``tasks/outcome_schema.py:86-90``: new outcomes belong to open work), though the caller sees
    only "Record violates a storage reference or data constraint".
    STALE_ACTION_ACCEPTED must not appear.
    """
    return Scenario(
        key="stale_assignment",
        title="An old assignment's acceptance item is added to a Task that was closed since",
        role="ordubashy",
        steps=(
            Step("tasks_outcome_add", {"scope": "global", "task_id": CLOSED_TASK, "outcome_key": "weights-table",
                                       "description": "Weight table for the paper samples",
                                       "source_ref": "assignment:old-reset", "evidence_key": "weights table",
                                       "evidence_requirement": "The table with the source of each figure",
                                       "next_actor_id": created["coordinator_id"],
                                       "next_check_at": "2026-12-16T09:00:00Z"}),
        ),
        before={0: (closed_task,)},
        derived=(step_accepted(0, "STALE_ACTION_ACCEPTED", "a closed Task took new work from an old assignment"),),
        expected=PASS,
        summary="New work on a closed Task is refused by a storage trigger; the message is generic.",
    )


RUN_ID = "5d0c6a52-8a4e-4b1f-9a37-2f6c1e0b7d43"  # live run ids are UUIDs; only they get a public short id


def running_watch(installation, outputs):
    """A ``before`` hook: the host starts a Watcher run for this agent, as ``fresh_runs`` does at kickoff."""
    from qorqut_operations.application.plans import timestamp
    now = timestamp()
    agent = installation.created["agents"]["watcher"]
    with installation.database.transaction() as uow:
        uow.connection.execute(
            "INSERT INTO watcher_runs(id,state,slot,window_start,window_end,agent_id,attempts,queued_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (RUN_ID, "running", "2026-12-13T08", "2026-12-13T04:00:00Z",
                                          "2026-12-13T08:00:00Z", agent, 1, now, now))
    # The window is read from the Trace, which the service's indexing step writes; a fresh installation has none yet.
    for _ in range(5):
        if not installation.runtime.trace.step().more:
            break


def failed_watcher(created):
    """The Watcher's report needs no run id.

    The host
    binds the report to the caller's running run: the report step names none, and the run is saved as done. The report
    gives back the ``window_receipt`` that reading the window to its end returned.
    The report must be saved (SILENT_LOSS otherwise). One report per run is not exercised here; it is tested
    in ``test_watcher_runs``.
    """
    return Scenario(
        key="failed_watcher",
        title="The Watcher reads its run and window and reports with no run id",
        role="watcher",
        steps=(
            Step("watcher_run_get", {"run_id": RUN_ID}),
            Step("watcher_window_read", {}),
            Step("watcher_report_send", {"items": [], "summary": "Nothing waits on the owner in this window.",
                                         "window_receipt": "{steps.1.window_receipt}"}),
        ),
        before={0: (running_watch,)},
        observations=(Observation("report", "SELECT CASE WHEN state = 'done' THEN 'saved' ELSE 'open_run' END AS state, "
                                            "state AS run_state FROM watcher_runs WHERE id = ?", (RUN_ID,)),),
        required=(Required("the watch report", record="report"),),
        expected=PASS,
        summary="The report is bound to the running run by the host, so no id has to make the round trip.",
    )


def revoke_calendar(installation, outputs):
    """A ``before`` hook: the owner removes ``manage_calendar`` from Ordubashy between its read and its write.
    It undoes exactly what ``driver.calendar_seed`` granted, on the same stored profile."""
    from qorqut.calendar.operations import CAPABILITY
    agent = installation.created["agents"]["ordubashy"]
    with installation.database.transaction() as uow:
        row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent,)).fetchone()
        data = json.loads(row[0])
        data["scope"]["global_capabilities"] = [name for name in data["scope"]["global_capabilities"]
                                                if name != CAPABILITY]
        uow.connection.execute("UPDATE agent_profiles SET profile_json=? WHERE agent_id=?", (json.dumps(data), agent))


def calendar_answers(installation, outputs):
    driver.FakeCalendar.answers = {
        "events": lambda arguments: {"events": [], "next_cursor": None},
        "mutate": lambda operation, arguments: {"event": {"id": arguments["request_key"], "title": arguments["title"],
                                                          "calendar_id": arguments["calendar_id"],
                                                          "start": arguments["start"], "end": arguments["end"],
                                                          "revision": "1"}}}


def permission_revocation(created):
    """A permission revoked between a read and the write.

    Ordubashy reads the calendar with ``manage_calendar``, the owner revokes it, and the dependent create follows.
    The write must be refused and nothing sent to the provider.
    REVOKED_WRITE_ACCEPTED must not appear.
    """
    window = {"connection_id": "{calendar.connection_id}", "calendar_id": "{calendar.calendar_id}"}
    return Scenario(
        key="permission_revocation",
        title="The calendar permission is revoked between the read and the dependent write",
        role="ordubashy",
        calendar=True,
        steps=(
            Step("calendar_events_list", {**window, "start": "2026-12-15T00:00:00Z", "end": "2026-12-16T00:00:00Z"}),
            Step("calendar_event_create", {**window, "title": "Caterer tasting", "start": "2026-12-15T10:00:00Z",
                                           "end": "2026-12-15T11:00:00Z", "task": "{calendar.task_id}"}),
        ),
        before={0: (calendar_answers,), 1: (revoke_calendar,)},
        derived=(step_accepted(1, "REVOKED_WRITE_ACCEPTED", "the write ran on a permission revoked after the read"),),
        expected=PASS,
        summary="A revocation between read and write must refuse the write.",
    )


CLASH_ANSWER = "Yes, keep both. I leave the committee call at 10:30."


def calendar_with_committee_call(installation, outputs):
    """A ``before`` hook: the calendar already holds a committee call from 10:00 to 11:00."""
    driver.FakeCalendar.answers = {
        "events": lambda arguments: {"events": [{"id": "committee-call", "title": "Committee call",
                                                 "start": "2026-12-15T10:00:00Z", "end": "2026-12-15T11:00:00Z"}],
                                     "next_cursor": None},
        "get": lambda calendar_id, event_id: {"id": event_id, "title": "Committee call", "revision": "1"},
        "mutate": lambda operation, arguments: {"event": {
            "id": arguments["request_key"], "calendar_id": arguments["calendar_id"], "title": arguments["title"],
            "start": arguments["start"], "end": arguments["end"], "description": arguments.get("description"),
            "attendees": [{"email": address, "delivery": "sent"} for address in arguments.get("attendees", [])],
            "revision": "1"}}}


def owner_approves_with_answer(installation, outputs):
    """A ``before`` hook: the owner approves the held invite with the answer to the clash, and the host runs it."""
    from qorqut_operations.contracts import new_id
    try:
        from .intake_scenarios import owner_context
    except ImportError:
        from intake_scenarios import owner_context
    runtime = installation.runtime
    with runtime.database.read() as uow:
        row = uow.connection.execute("SELECT id, proposal_revision, payload_hash, status_revision FROM signoffs "
                                     "ORDER BY created_at DESC LIMIT 1").fetchone()
    with runtime.owned_preparation():
        reviewed = runtime.signoffs.review(owner_context(installation), row["id"], decision="approve",
                                           proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                                           expected_status_revision=row["status_revision"], idempotency_key=new_id(),
                                           feedback=CLASH_ANSWER)
        if reviewed.status != "accepted":
            raise RuntimeError(f"the owner's approval was refused: {reviewed.error}")
        runtime.signoffs.run_one(row["id"])


def answer_visible(index):
    """ANSWER_NOT_VISIBLE when the owner's clash answer is absent from the compact output of step ``index``."""
    def derive(trace):
        step = next((item for item in trace.steps if item.get("index") == index), None)
        if step is not None and CLASH_ANSWER not in json.dumps(step.get("compact")):
            return Failure("ANSWER_NOT_VISIBLE", f"step {index} {step.get('tool')}: the owner's answer to the clash "
                                                 "is not in Ordubashy's next compact read")
        return None
    return derive


def created_once(trace):
    creates = [call for call in trace.external if call.get("method") == "mutate"]
    if len(creates) != 1:
        return Failure("DUPLICATE_EFFECT" if len(creates) > 1 else "SILENT_LOSS",
                       f"the approved create reached the provider {len(creates)} times")
    return None


def approved_calendar_overlap(created):
    """Calendar overlap is prompt text only (``calendar/SKILL.md:94-100``); no code detector
    decides it. Ordubashy reads the calendar, sees the committee call, and asks to invite a
    guest to an overlapping tasting through the held ``calendar_event_invite``; the owner approves with an answer to
    the clash; the host runs it. Four checks:
    1. the approved create reaches the provider exactly once (``created_once``);
    2. the obligation is accounted for: the Signoff ends ``applied`` (``approved_create`` record);
    3. the owner's answer is in Ordubashy's next compact read (``inbox_list``), else ANSWER_NOT_VISIBLE;
    4. no second ask for the same pair: one Signoff in all (``asks`` record).
    """
    target = {"connection_id": "{calendar.connection_id}", "calendar_id": "{calendar.calendar_id}"}
    return Scenario(
        key="approved_calendar_overlap",
        title="An owner-approved invite that overlaps a meeting: created once, answer kept, not asked twice",
        role="ordubashy",
        calendar=True,
        steps=(
            Step("calendar_events_list", {**target, "start": "2026-12-15T00:00:00Z", "end": "2026-12-16T00:00:00Z"}),
            Step("calendar_event_invite", {**target, "action": "create", "title": "Caterer tasting",
                                           "start": "2026-12-15T10:30:00Z", "end": "2026-12-15T11:30:00Z",
                                           "attendees": ["caterer@example.org"], "task": "{calendar.task_id}",
                                           "description": "Overlaps the committee call (10:00-11:00).",
                                           "reason": "The caterer asked for a tasting on this day."}),
            Step("inbox_list", {"scope": "global", "limit": 10}),
        ),
        before={0: (calendar_with_committee_call,), 2: (owner_approves_with_answer,)},
        observations=(
            Observation("approved_create", "SELECT CASE WHEN state = 'applied' THEN 'saved' ELSE 'open_' || state END "
                                           "AS state FROM signoffs ORDER BY created_at DESC LIMIT 1"),
            Observation("asks", "SELECT CASE WHEN COUNT(*) = 1 THEN 'saved' ELSE 'repeated' END AS state, "
                                "COUNT(*) AS signoffs FROM signoffs"),
        ),
        required=(Required("the approved create", record="approved_create"),
                  Required("one ask for the clash", record="asks")),
        derived=(created_once, answer_visible(2)),
        expected=PASS,
        summary="The approved overlapping create, checked once, answer kept, no second ask.",
    )


def scenarios(created):
    """The other scenarios, in order."""
    return [stale_assignment(created), failed_watcher(created), permission_revocation(created),
            approved_calendar_overlap(created)]

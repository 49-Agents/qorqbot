"""The scenarios the harness runs: two smoke scenarios and the replays, one at a time.

Every step is a tool a model could call, and every effect is one production code produces: the smoke lists the inbox
and reads the one item, and the acknowledge scenario turns that item into a write. A demonstration of an invariant
check belongs in a check unit test on a crafted trace, not in this list.

Each scenario is built from the installation's own ids, because a seeded installation names its agents per run. The
``seeded`` callback receives the ``created`` record ``seeded_instance`` returned (``created["agents"][role]`` is the
role's agent id), so a scenario's fake seed writes rows for the principals this installation really has.

A scenario's role is one of the seeded roles: ``ordubashy`` (the manager), ``watcher`` or ``global-worker``.
"""
from __future__ import annotations

try:
    from .scenario import Observation, Required, Scenario, Step
except ImportError:  # run.py imports this module as a script, with the replay folder itself on the path
    from scenario import Observation, Required, Scenario, Step


def message_seed(sender, recipient, thread_id, body, *, summary=None):
    """The three rows a direct agent message leaves: the inbox event, the message, and the recipient's delivery.

    ``thread_id`` is the message's own id for the first message of a thread, and the parent's ``thread_id`` for a reply.
    """
    now = "2026-12-13T09:00:00Z"
    event = "INSERT INTO inbox_events (project_id, source_type, source_id, actor_id, event_type, summary, created_at) " \
            "VALUES (NULL, 'agent_messages', ?, ?, 'direct_message', ?, ?)"
    message = "INSERT INTO agent_messages (id, event_id, project_id, sender_id, recipient_id, thread_id, body, " \
              "created_at, summary, current_sender_id, current_recipient_id) " \
              "VALUES (?, last_insert_rowid(), NULL, ?, ?, ?, ?, ?, ?, ?, ?)"
    delivery = "INSERT INTO inbox_deliveries (agent_id, event_id) " \
               "VALUES (?, (SELECT id FROM inbox_events WHERE source_type = 'agent_messages' AND source_id = ?))"
    return [(event, (thread_id, sender, body[:160], now)),
            (message, (thread_id, sender, recipient, thread_id, body, now, summary, sender, recipient)),
            (delivery, (recipient, thread_id))]


def scenarios(created):
    """Every scenario, built from the installation ``created`` record; the smoke first, one at a time."""
    agents = created["agents"]
    ordubashy, applier = agents["ordubashy"], agents["learning-applier"]
    thread = "5f0c9a52-0000-4000-8000-000000000001"
    inbox_seed = message_seed(applier, ordubashy, thread,
                              "Please confirm the intake note for the Q3 answer landed in the contract document.")
    inbox_delivery = ("SELECT d.acknowledged_at, d.outcome, "
                      "       CASE WHEN d.acknowledged_at IS NULL THEN 'open' ELSE 'acknowledged' END AS state "
                      "FROM inbox_deliveries d JOIN inbox_events e ON e.id = d.event_id "
                      "WHERE d.agent_id = ? AND e.source_id = ?", (ordubashy, thread))
    # A record observation says ``saved`` only when the write the scenario names is in the row: SILENT_LOSS reads
    # ``saved`` as "a record exists", so the state has to mean that, not merely that the seed left a row behind.
    inbox_acknowledged = ("SELECT d.acknowledged_at, d.outcome, "
                          "       CASE WHEN d.acknowledged_at IS NULL THEN 'open' ELSE 'saved' END AS state "
                          "FROM inbox_deliveries d JOIN inbox_events e ON e.id = d.event_id "
                          "WHERE d.agent_id = ? AND e.source_id = ?", (ordubashy, thread))
    return [
        Scenario(
            key="smoke_inbox",
            title="List the inbox and read the one item through the real compact wire",
            role="ordubashy",
            seeds=tuple(inbox_seed),
            steps=(
                Step("inbox_list", {"scope": "global", "limit": 10}),
                Step("agents_messages_list", {"scope": "global", "thread_id": "{steps.0.items.0.message.thread_id}"}),
            ),
            observations=(Observation("delivery", *inbox_delivery),),
            required=(Required("the intake note is still an open item", open_item="delivery"),),
            summary="The loop itself: a seeded direct message, listed compactly, then read by the id the list showed.",
        ),
        Scenario(
            key="acknowledge_keeps_open_item",
            title="Acknowledge the message and show the delivery is acknowledged",
            role="ordubashy",
            seeds=tuple(inbox_seed),
            steps=(
                Step("inbox_list", {"scope": "global", "limit": 10}),
                Step("inbox_acknowledge", {"event_ids": ["{steps.0.items.0.id}"]}),
            ),
            observations=(Observation("delivery", *inbox_acknowledged),),
            required=(Required("the message was acknowledged, not lost", record="delivery"),),
            summary="The one read the smoke proves feeds a write: the inbox event id opens the acknowledge call.",
        ),
    ]


try:
    from . import intake_scenarios, other_scenarios
except ImportError:
    import intake_scenarios
    import other_scenarios

_harness_scenarios = scenarios


def scenarios(created):  # noqa: F811  the catalogue: the harness's own two, then the intake, then the others
    """Every scenario, one at a time: the harness smoke pair, the intake replays, then the others."""
    return _harness_scenarios(created) + intake_scenarios.scenarios(created) + other_scenarios.scenarios(created)

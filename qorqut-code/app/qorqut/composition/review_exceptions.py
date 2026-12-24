"""Reviewed exceptions for operations that stage effects outside their own scope."""

from qorqut_operations.application.review import BoundResource, ReviewScopeException


HOST_REVIEW_EXCEPTIONS = (
    # Execution records of a global routine definition (a script schedule).
    ReviewScopeException(frozenset({"schedules_run_now", "schedules_script_stop"}), frozenset({"jobs", "routine_runs"})),
    # The owner keeps or releases the one schedule he names, from Global, when its project is archived (it is in no allowed set).
    ReviewScopeException(frozenset({"schedules_remove", "schedules_pause"}),
                         bound_resources={"schedules": BoundResource("schedule_id")},
                         principal_kinds=frozenset({"human"})),
    # One owner-selected document in the unified journal, by a human principal only.
    ReviewScopeException(frozenset({"notes_update", "notes_delete"}),
                         bound_resources={"documents": BoundResource("document_id"),
                                          "managed_document_files": BoundResource("document_id", "document_id")},
                         principal_kinds=frozenset({"human"})),
    # An agent's compaction handoff: the note and next step it puts on each project Task it names.
    ReviewScopeException(frozenset({"compaction_handoff_file"}), frozenset({"tasks", "thread_messages"}),
                         principal_kinds=frozenset({"agent"})),
)

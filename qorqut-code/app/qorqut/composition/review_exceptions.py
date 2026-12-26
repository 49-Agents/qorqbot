from qorqut_operations.application.review import BoundResource, ReviewScopeException

_HUMAN = frozenset({"human"})

HOST_REVIEW_EXCEPTIONS = (
    ReviewScopeException(frozenset({"schedules_run_now", "schedules_script_stop"}), frozenset({"jobs", "routine_runs"})),
    # The owner decides about a schedule of an archived project from Global.
    ReviewScopeException(frozenset({"schedules_remove", "schedules_pause"}), principal_kinds=_HUMAN,
                         bound_resources={"schedules": BoundResource("schedule_id")}),
    ReviewScopeException(frozenset({"notes_update", "notes_delete"}), principal_kinds=_HUMAN,
                         bound_resources={"documents": BoundResource("document_id"),
                                          "managed_document_files": BoundResource("document_id", "document_id")}),
    ReviewScopeException(frozenset({"compaction_handoff_file"}), frozenset({"tasks", "thread_messages"}),
                         principal_kinds=frozenset({"agent"})),
)

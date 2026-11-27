"""What a scheduled proposal's run time has come to, in one word a reader can act on.

``waiting`` means the work has not run yet: the owner still has to approve it, it was approved for later, or its apply
filed a background job that has not finished. Every other word is a finished schedule."""
SCHEDULE_WAITING = "waiting"
SCHEDULE_STATES = ("waiting", "ran", "failed", "not_confirmed", "expired", "cancelled", "too_late", "conflicted")
# The endings the owner is told about at once, in the app: never run (expired), things changed, failed, not confirmed.
SCHEDULE_URGENT = ("expired", "failed", "not_confirmed", "conflicted")


def schedule_view(row):
    """``{state, at, needs_approval, approved_by_policy}`` for a proposal that carries a run time, else None.

    ``needs_approval`` and ``approved_by_policy`` say how it reached its time. ``expired`` means it never ran because
    its window passed, ``too_late`` that its time passed before anyone approved it, and ``conflicted`` that things
    changed at its time."""
    if row["run_at"] is None:
        return None
    decision = row["decision_json"] or {}
    error = row["error_json"] or {}
    execution = row["execution_json"] or {}
    state = row["state"]
    if state in ("pending", "approved"):
        outcome = SCHEDULE_WAITING
    elif state == "applied":
        outcome = {"queued": SCHEDULE_WAITING, "completed": "ran", "failed": "failed",
                   "reconciliation_required": "not_confirmed",
                   "canceled": "expired" if execution.get("reason") == "run_window_missed" else "cancelled"}.get(
                       execution.get("state"), "ran")
    elif state == "failed":
        outcome = "expired" if error.get("code") == "run_window_missed" else "failed"
    elif state == "cancelled":
        outcome = "too_late" if error.get("code") == "approval_too_late" else "cancelled"
    elif state == "conflicted":
        outcome = "conflicted"
    else:
        return None
    return {"state": outcome, "at": row["run_at"], "needs_approval": state == "pending",
            # A call policy allows files an approved proposal without the owner: the queue says "Scheduled", not
            # "Approved in advance".
            "approved_by_policy": bool(decision.get("allowed_by_policy"))}

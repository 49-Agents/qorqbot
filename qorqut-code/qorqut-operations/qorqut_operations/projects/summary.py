"""Counts for the progress views of the host. ``count(name, instant)`` is called once for each Task that was completed; ``series`` maps
the days of the view to their counts."""


def _completions(uow, count, condition, *values):
    for completed_at, in uow.connection.execute(f"SELECT completed_at FROM task_completions WHERE project_id {condition}", values):
        count("tasks_done", completed_at)


def project_task_completions(uow, project_id, count):
    _completions(uow, count, "=?", project_id)


def global_task_completions(uow, count):
    _completions(uow, count, "IS NULL")


def project_action_counts(uow, project_id, totals, undated, series):
    for day, in uow.connection.execute("SELECT a.occurred_date FROM action_logs a JOIN action_projects m ON m.action_id=a.id "
                                       "WHERE m.project_id=?", (project_id,)):
        totals["actions"] += 1
        if not day:
            undated["actions"] += 1
        elif day in series:
            series[day]["actions"] += 1


def global_action_counts(uow, series):
    """Counts an Action once, whatever the number of its projects."""
    for day, in uow.connection.execute("SELECT occurred_date FROM action_logs WHERE occurred_date>=?", (min(series),)):
        if day in series:
            series[day]["actions"] += 1

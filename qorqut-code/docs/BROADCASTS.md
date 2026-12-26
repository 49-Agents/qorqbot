# Scheduled messages

The owner and Ordubashy create and edit inbox message schedules with `schedules_message_set`. Supply a name, message, recipient agent IDs and a `when` trigger (once, interval or cron). Sessions cannot receive scheduled messages. Optional `max_occurrences` pauses the schedule after that many scheduled rounds.

Use `agents_message_recipients` to discover recipients, `schedules_list`, `schedules_get` and `schedules_history` to inspect schedules, `schedules_pause` to pause or resume, and `schedules_remove` to end one. `schedules_run_now` sends a manual occurrence without advancing the schedule. The Scheduled tab provides read-only views.

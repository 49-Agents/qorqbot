---
name: qorqut-role-chat-references
description: Show the owner a message in Chat with clickable cards for Projects, Tasks, pending Signoffs, configured browsers or browser tabs right below it (request_user_input), also whenever the owner asks to refer, link or open one, and select an exact browser with browser_turn action=list and browser_id.
read_for: Showing the owner a Project, Task, Signoff or browser tab as a card in Chat (`request_user_input`)
---

# Chat references

Use `request_user_input` when the owner should look at, decide or act on existing records
while reading your message: a Project to open, a Signoff to decide, a browser or one of its tabs to look at,
a Task whose state matters. It returns at once. It creates no request, waits for no answer and
grants no approval, so keep working on whatever does not depend on the owner's reply.

```
request_user_input(message="The report is running in this browser.",
                   references=[{"type": "browser", "id": "<id from action=list>"}])
request_user_input(message="The bank sign-in I asked you for is on your attention queue; this is its tab.",
                   references=[{"type": "tab", "id": "<reference from the tab-reference command>"},
                               {"type": "signoff", "id": "<the browser-action signoff uuid>"}])
request_user_input(message="Two decisions are ready for you.",
                   references=[{"type": "signoff", "id": "<signoff uuid>"},
                               {"type": "task", "id": "<task id>"}])
request_user_input(message="Here is the cold outreach project.",
                   references=[{"type": "project", "id": "<project uuid>"}])
```

- `message`: plain text, at most 4000 characters. Say what you need; the cards are not a substitute.
- `references`: at most 8, shown in order, exact duplicates once. Each is only
  `{type, id}`: no URL, label or other field. A reference is the record's type and id; its project is found from the id.
  - `task` and `signoff`: the Task's id (a short code for new Tasks, a UUID or other text for
    older ones) or the Signoff's UUID, read first so the id is exact.
  - `project`: the Project's UUID as `id`. The card opens the project in the dashboard.
  - `browser`: a configured managed desktop browser's exact `id` from `browser_turn` `action=list`,
    only `{type, id}`.
  - `tab`: one open page in the Shared browser, exactly as the browser command `tab-reference` printed it
    (yours, or one a worker gave you): `{"type": "tab", "id": "<agent uuid>:<tab id>"}`, only `{type, id}`. When the owner
    must do something in that page (a captcha that could not be solved, a sign-in, a confirmation), ask with a browser-action
    Signoff (owner-input skill); the card is only a pointer. The owner sees the page's title and opens its live view; it is
    refused once the tab is closed.
- When the owner asks you to refer, link, open or show a Project, Task or Signoff ("refer the
  project", "where is the thread"), answer with its card. Chat makes only file links from
  `files_link`, `/tables/view` links and website addresses clickable (a table link is
  `/tables/view?table_id=<table id>`: the table is found from its id); a Project or Signoff
  has no written link, so a file, a folder or another record is never a substitute.
- The card asks nothing and waits for nothing, so it is not one of the owner's questions:
  showing records this way is allowed even when the owner wants questions only as Signoffs.
- An unknown, deleted or unreadable record, or a malformed field is
  refused and nothing is shown. Never guess an id.
- The owner sees current records: a Task's title and state, a Signoff decided in its own card,
  a browser as a live view. The reference decides nothing: use `signoffs_input_create`
  for a question that needs a recorded decision, and read the Signoff afterwards.
- Showing a browser takes no browser turn; you still use a browser only through `browser_turn`.

## Choosing a browser

`browser_turn` with `action=list` returns `{"browsers": [{"id", "label"}]}`:
It lists the selectable browser targets: configured managed desktops and permanent
workers' browsers under their agent IDs. It takes no turn and returns no URL or endpoint.

```
browser_turn(action="acquire", protocol="handles", browser_id="<id from action=list>")
```

- Omitting `browser_id` uses the agent's current browser selection. Pass no `project_id`.
- Choose `browser_id` on `acquire` with `protocol="handles"`. Use the returned handle for subsequent commands.
  Acquire again after switching browsers or when a handle goes stale.
- An unknown id or a browser you cannot reach is refused; there is no fallback to another
  browser.
- Selecting a browser here changes nothing about what other agents or workers may use.

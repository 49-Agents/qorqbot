import base64
import json
import re
import secrets
import threading
import time
from bisect import bisect_left
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import replace

from qorqut.composition import public_ids as host_public_ids
from qorqut.signoffs.execution import shown_state
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, canonical_hash

UNAVAILABLE_SCOPES = {"forbidden", "policy_denied", "not_found", "scope_required", "operation_unavailable", "project_archived"}
TASK_FIELDS = ("id", "title", "status", "revision", "due", "snoozed_until", "snoozed", "project_name")
SIGNOFF_FIELDS = ("id", "title", "state", "decision_state", "execution_state", "status_revision", "proposal_revision",
                  "updated_sequence", "updated_at", "actionable", "superseded_by_id")
INBOX_FIELDS = ("id", "project_id", "source_type", "source_id", "source_revision", "event_type", "summary", "actor_id",
                "actor_name", "created_at")
INVENTORY_GUIDANCE = ('Own unfinished tasks include snoozed work; Signoffs include current requested outcomes, not a since-last-session claim. '
    'Inbox entries are pending change summaries, not full messages or approval evidence. Read sources before acting or acknowledging. '
    'Follow next_cursor with agent_context_get(inventory=true, inventory_after=...) before claiming the queues are loaded. '
    'Continuation handles are process-local and expire; if one is unavailable, restart the inventory from its first page.')
# The coordinator's opening lists its Tasks and cards as lines under these.
TASK_LIST_HEADING = ('Open Tasks you hold: {total}. One line each: id, status, flags, until (deferred, returns then) or returned '
                     '(deferral over), due, title. Current includes blocked work. Respect every deferral. Read a Task before '
                     'acting on it.')
CARD_LIST_HEADING = ('Your pending cards: {total}, oldest first. One line each: id, project, execution state, attention flags, '
                     'title. Read the live card with signoffs_get before acting on it.')
NOT_ALL_READ = ' Not all could be read; see "unavailable" above.'


class InventoryCursors:
    """Short handles for inventory positions, held in this process only: they last 15 minutes from their issue, survive reuse,
    and the least recently used go first beyond 4096."""

    def __init__(self):
        self._entries, self._lock = OrderedDict(), threading.Lock()  # handle -> (expiry, JSON of what it stands for)

    @contextmanager
    def _live(self):
        with self._lock:
            now = time.monotonic()
            for handle in [handle for handle, (expires, _) in self._entries.items() if expires <= now]:
                del self._entries[handle]
            yield now
            while len(self._entries) > 4096:
                self._entries.popitem(last=False)

    def issue(self, binding, positions, scopes):
        state = json.dumps([binding, positions, scopes], sort_keys=True)
        with self._live() as now:
            handle = next((handle for handle, (_, held) in self._entries.items() if held == state), None)
            if handle is None:
                handle = "i" + secrets.token_urlsafe(12)[:15]
                self._entries[handle] = now + 15 * 60, state
            self._entries.move_to_end(handle)
        return handle

    def resolve(self, handle, binding):
        with self._live():
            if handle not in self._entries:
                raise DomainError("inventory_cursor_expired", "Inventory continuation expired or is unavailable; restart with "
                                                              "inventory=true and no inventory_after")
            held, positions, scopes = json.loads(self._entries[handle][1])
            if held != binding:
                raise DomainError("validation_error", "Inventory cursor does not match this agent or scope")
            self._entries.move_to_end(handle)
        return positions, scopes


inventory_cursors = InventoryCursors()


def compact(row, fields):
    value = {key: row[key] for key in fields if key in row}
    for key in ("title", "summary"):
        if len(value.get(key, "")) > 200:
            value |= {key: value[key][:200], f"{key}_shortened": True}
    return value


def _task_item(row, project_id):
    return {**compact(row, TASK_FIELDS), "project_id": project_id, "blocked": bool(row.get("unresolved_blockers"))}


def _signoff_item(row, project_id):
    return {**compact(row, SIGNOFF_FIELDS), "state": shown_state(row), "project_id": project_id,
            "attention": compact(row.get("attention", {}), ("urgent", "blocking", "notify"))}


def _quoted(text):
    """``text`` in quotes on one line, so that a title or a name can never pass for a heading, a flag or a line of its own."""
    # JSON leaves these three line breaks as they are.
    return json.dumps(text, ensure_ascii=False).replace('\x85', '\\u0085').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')


def _moment(value):
    return value.replace(':00.000000Z', 'Z')


def _project_labels(rows, public):
    """By project id, what a line calls it: its quoted name, followed by the id (the ``public`` one, where it has one) only where
    two listed projects share a name."""
    named = {}
    for row in rows:
        if row['project_id']:
            named.setdefault(row['project_name'], set()).add(row['project_id'])
    return {None: 'Global', **{project: _quoted(name) + (f' [{public.get(project, project)}]' if len(projects) > 1 else '')
                               for name, projects in named.items() for project in projects}}


def _task_line(row):
    words = [row['id'], row['status'], *['blocked'] * row['blocked'], *['clipped'] * ('title_shortened' in row)]
    if row.get('snoozed_until'):
        words += ['until' if row['snoozed'] else 'returned', _moment(row['snoozed_until'])]
    if row.get('due'):
        words += ['due', _moment(row['due'])]
    return ' '.join([*words, _quoted(row['title'])])


def _card_line(row, identity, project):
    return ' '.join([identity, project, row['execution_state'],
                     *(name for name in ('urgent', 'blocking', 'notify') if row['attention'].get(name)),
                     *['not actionable'] * (not row['actionable']), *['clipped'] * ('title_shortened' in row),
                     _quoted(row['title'])])


class StartupInventory:
    def __init__(self, agent_context, ctx, identity, uow):
        self.agent_context, self.app, self.uow, self.identity = agent_context, agent_context.app, uow, identity
        own = ctx.principal_kind == "agent" and ctx.principal_id == identity
        self.ctx = self.app.current_context(ctx if own else agent_context.resolver.invocation_context(
            Principal(identity, "agent"), project_id=ctx.project_id), uow)
        self.scopes = [ctx.project_id, *(sorted(self.ctx.allowed_project_ids) if ctx.project_id is None else ())]
        self.legacy_binding = canonical_hash({"agent": identity, "scopes": self.scopes})
        self.binding = canonical_hash({"agent": identity})

    def read(self, ctx, name, args):
        descriptor = self.app.registry.get(name)
        assert descriptor.effect_kind == "read"
        args = self.app.registry.bind_arguments(name, args)
        self.app.authorize(ctx, descriptor, (), self.uow, namespace=self.app.namespace(ctx, descriptor, args))
        return descriptor.read(ctx, args, InvocationOptions(), self.uow)

    def position(self, after):
        """``(positions, scopes)`` to read from. A handle brings the scopes it was issued for, whatever the caller selects now;
        the older base64 cursors hold for the current scopes only."""
        if after is None:
            return {"tasks": [0, None], "signoffs": [0, None], "inbox": 0}, self.scopes
        if isinstance(after, str) and re.fullmatch(r"i[A-Za-z0-9_-]{15}", after):
            return inventory_cursors.resolve(after, self.binding)

        def place(value):
            index, cursor = value if isinstance(value, list) and len(value) == 2 else (None, None)
            return type(index) is int and 0 <= index <= len(self.scopes) and (cursor is None or isinstance(cursor, str))

        try:
            value = json.loads(base64.b64decode(after + "=" * (-len(after) % 4), altchars=b"-_", validate=True))
            positions = value["positions"]
            inbox = positions["inbox"]
            valid = (value == {"binding": self.legacy_binding, "positions": positions} and len(positions) == 3
                     and place(positions["tasks"]) and place(positions["signoffs"])
                     and (inbox is None or type(inbox) is int and inbox >= 0))
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            raise DomainError("validation_error", "Inventory cursor does not match this agent and current scope")
        return positions, self.scopes

    @contextmanager
    def _reporting(self, unavailable, codes=UNAVAILABLE_SCOPES, **queue):
        """Turns a refusal with one of ``codes`` into an entry of ``unavailable``."""
        try:
            yield
        except DomainError as error:
            if error.code not in codes:
                raise
            unavailable.append({**queue, "reason": error.code})

    def _scoped(self, project):
        """The agent's context in one scope; ``project`` None is Global."""
        # Global is selected explicitly: selecting no project would keep the caller's current selection.
        return self.app.current_context(replace(self.ctx, project_id=None, review_project_id=None) if project is None
                                        else self.ctx.select_project(project), self.uow)

    def _list(self, kind, project, limit, cursor=None, **filters):
        """``(rows, next cursor)`` of the agent's own open tasks or its signoffs in one scope; ``project`` None is Global."""
        ctx = self._scoped(project)
        args = {"limit": limit, **({"scope": "global"} if project is None else {}), **({} if cursor is None else {"cursor": cursor}),
                **({"assignee_id": self.identity, "include_closed": False, "snooze_filter": "all"} if kind == "tasks"
                   else {"proposer_principal_id": self.identity}), **filters}
        data = self.read(ctx, f"{kind}_list", args)
        return data["tasks" if kind == "tasks" else "items"], data.get("next_cursor")

    def _finish(self, tasks, signoffs, positions, limit, unavailable):
        """The page once the inbox is read from ``positions['inbox']``; reading it claims and acknowledges nothing."""
        items, after = [], positions["inbox"]
        positions["inbox"] = None
        if after is not None:
            with self._reporting(unavailable, {"forbidden", "policy_denied", "operation_unavailable"}, queue="inbox"):
                self.agent_context.authorize(self.ctx, "inbox_list", self.uow)
                inbox = self.app.inbox
                data = inbox.pending(inbox.context(self.ctx, self.uow), self.uow, after=after, limit=limit)
                items, positions["inbox"] = [compact(row, INBOX_FIELDS) for row in data["items"]], data["next_cursor"]
        complete = positions["inbox"] is None and all(positions[kind][0] == len(self.scopes) for kind in ("tasks", "signoffs"))
        return {"agent_id": self.identity, "tasks": tasks, "signoffs": signoffs, "inbox": items, "unavailable": unavailable,
                "read_only": True, "complete": complete,
                "next_cursor": None if complete else inventory_cursors.issue(self.binding, positions, self.scopes),
                "guidance": INVENTORY_GUIDANCE}

    def page(self, after=None, *, limit=25):
        positions, self.scopes = self.position(after)
        found, unavailable = {"tasks": [], "signoffs": []}, []
        for kind, items in found.items():
            index, cursor = positions[kind]
            exclude = set(positions.get(f"{kind}_exclude") or ())
            while index < len(self.scopes) and len(items) < limit:
                project, following = self.scopes[index], None
                with self._reporting(unavailable, queue=kind, project_id=project):
                    rows, following = self._list(kind, project, limit - len(items), cursor)
                    if kind == "tasks":
                        items += [_task_item(row, project) for row in rows if row["id"] not in exclude]
                    else:  # A Global read also lists project reviews; those come with their own project.
                        items += [_signoff_item(row, project) for row in rows
                                  if row["id"] not in exclude and row.get("review_project_id") == project]
                index, cursor = index + (following is None), following
            positions[kind] = [index, cursor]
            if index == len(self.scopes):
                positions.pop(f"{kind}_exclude", None)
        return self._finish(found["tasks"], found["signoffs"], positions, limit, unavailable)

    def coordinator_page(self, *, inbox_limit=5):
        """``(page, inbox position after it)``: every open task of all scopes, newest first, every pending card the agent raised,
        oldest first, and 5 inbox items. ``coordinator_listing`` shortens it."""
        unavailable, held, signoffs = [], [], []
        for project in self.scopes:
            with self._reporting(unavailable, queue="tasks", project_id=project):
                cursor, more = None, True
                while more:
                    rows, cursor = self._list("tasks", project, 200, cursor)
                    held += [(project, row) for row in rows]
                    more = cursor is not None
        held.sort(key=lambda pair: (pair[1].get("created_at", ""), pair[1]["id"]), reverse=True)
        with self._reporting(unavailable, queue="signoffs", project_id=None):
            signoffs = self._pending_cards(self._scoped(None))
        positions = {"tasks": [len(self.scopes), None], "signoffs": [len(self.scopes), None], "inbox": 0}
        page = self._finish([_task_item(row, project) for project, row in held], signoffs, positions, inbox_limit, unavailable)
        return page, positions["inbox"]

    def _pending_cards(self, ctx):
        """Every pending card the agent raised, in all scopes the list shows it: with the list's own permission check."""
        self.agent_context.authorize(ctx, "signoffs_list", self.uow)
        names = {row["id"]: row["name"] for row in self.uow.connection.execute("SELECT id,name FROM projects")}
        return [{**compact(row, ("id", "title", "execution_state", "attention", "actionable")),
                 "project_id": row["review_project_id"], "project_name": names.get(row["review_project_id"], "Global")}
                for row in self.app.signoffs.pending_index(ctx, self.identity, self.uow)]

    def coordinator_listing(self, page, inbox_next, fits):
        """The Tasks and cards of the coordinator's page as one short line each: ``(page, text)``, holding as many of them as
        ``fits(page, text)`` allows. Left out first are the deferred Tasks, the ones returning last before the others, then the
        oldest cards, then the oldest of the other Tasks. The text counts what is missing and names the call that reads it."""
        tasks, cards = page['tasks'], page['signoffs']
        # Cards and projects are stored under long ids; a line shows the public one, as the tools do. The page keeps the stored
        # ids, which is what leaving rows out and continuing compare.
        public = host_public_ids.names(self.uow, [('record', identity) for identity in (
            *(row['id'] for row in cards), *(row['project_id'] for row in (*tasks, *cards)))])
        labels = _project_labels([*tasks, *cards], public)
        grouped = sorted(tasks, key=lambda row: (row['snoozed'], row['project_name'], row['project_id'] or '',
                                                 row.get('snoozed_until') or ''))
        leave = [*sorted((row for row in reversed(tasks) if row['snoozed']), key=lambda row: row['snoozed_until'], reverse=True),
                 *cards, *(row for row in reversed(tasks) if not row['snoozed'])]
        unread = {entry['queue'] for entry in page['unavailable']}

        def listing(count, issue=False):
            """Without the first ``count`` of ``leave``. Only the listing that is used gets a continuation handle."""
            gone = {row['id'] for row in leave[:count]}
            kept = {kind: [row for row in page[kind] if row['id'] not in gone] for kind in ('tasks', 'signoffs')}
            result, cursor = {**page, **kept}, None
            if gone:
                positions = {'inbox': inbox_next}
                for kind, rows in kept.items():
                    if len(rows) == len(page[kind]):
                        positions[kind] = [len(self.scopes), None]
                    else:
                        positions[kind], positions[kind + '_exclude'] = [0, None], [row['id'] for row in rows]
                # Any handle has the length of this stand-in.
                cursor = inventory_cursors.issue(self.binding, positions, self.scopes) if issue else 'i' * 16
                result |= {'complete': False, 'next_cursor': cursor}

            lines = [TASK_LIST_HEADING.format(total=len(tasks)) + NOT_ALL_READ * ('tasks' in unread)]
            if len(kept['tasks']) < len(tasks):
                lines.append(f"Tasks: showing {len(kept['tasks'])} of {len(tasks)} open tasks you hold; read the rest with "
                             f'agent_context_get(inventory=true, inventory_after="{cursor}", inventory_limit=50).')
            group = None
            for row in grouped:
                if row['id'] not in gone:
                    if group != (row['snoozed'], row['project_id']):
                        group = row['snoozed'], row['project_id']
                        lines.append(f"{'Deferred' if row['snoozed'] else 'Current'} / {labels[row['project_id']]}")
                    lines.append(_task_line(row))
            lines += ['', CARD_LIST_HEADING.format(total=len(cards)) + NOT_ALL_READ * ('signoffs' in unread)]
            if len(kept['signoffs']) < len(cards):
                lines.append(f"Cards: showing {len(kept['signoffs'])} of {len(cards)} pending cards you raised, the oldest left "
                             f'out; read them with signoffs_list(scope="global", proposer_principal_id="{self.identity}", '
                             'states=["pending"], limit=50).')
            lines += [_card_line(row, public.get(row['id'], row['id']), labels[row['project_id']]) for row in kept['signoffs']]
            return result, '\n'.join(lines)

        count = 0
        if leave and not fits(*listing(0)):
            count = 1 + bisect_left(range(1, len(leave)), True, key=lambda count: fits(*listing(count)))
        return listing(count, issue=True)

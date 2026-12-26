"""The Trace's read tools, for the Learning Applier and the Watcher: ``trace_overview``, ``trace_read``, ``trace_open``,
``trace_search``.

Each is a read-only operation on the Global scope (docs/TRACE.md section 5). Which roles may call them is the host's policy
(``composition.policy.TRACE_READS``); each handler proves the exact identity again, as the experience tools do. The
Trace is not the Timeline of a Task or Project: nothing here reads or writes one.

Arguments that name an agent take its name or its id. A time is ISO; a form with no offset is read in the owner's time zone
(the one the Learning Applier's workflow messages call the owner's: ``experience.runs.zone_name``), and results are shown in
that zone with the offset.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from zoneinfo import ZoneInfo

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError

from qorqut.experience import runs
from qorqut.experience.access import trace_reader

from . import read

NAMES = ('trace_overview', 'trace_read', 'trace_open', 'trace_search')

WHEN = ('Times are ISO (2026-12-03T14:30:00+01:00, or ...Z). A date (2026-12-03) is the start of that day, and a time (14:30 or '
        '14:30:15) is that time today; a form with no offset is read in the owner\'s time zone. Results are shown in that zone '
        'with the offset.')
KINDS = ('owner_message, owner_interrupt, session_cut, assistant_text, thinking, tool_call, agent_message_sent, signoff_raised, email_read, '
         'browser_action, nudge, bootstrap_recovery, wake, handoff_request, session_start, system_notice, signoff_answered, '
         'signoff_note, signoff_draft_edit, signoff_outcome, owner_action, agent_message, thread_comment, telegram_in, '
         'inbox_event, process_start, process_end, compaction; "inbox" stands for nudge and inbox_event')

DESCRIPTIONS = {
    'trace_overview': (
        'Learning Applier and Watcher only. The Trace in numbers for a period: events per agent, per kind and per hour (per day, with a '
        'profile of the hours of the day, when the period is over 48 hours), the busiest hours, the failed tool calls per tool '
        'and error code, and the conversations started and the restarts per agent. ' + WHEN + ' to is not part of the period. '
        'agent is an agent\'s name or id and narrows the numbers to the events that agent was part of. The whole result stays '
        'under 30,000 characters: a long list is cut to its largest entries, and the report says which lists and how many. '
        'Changes nothing.'),
    'trace_read': (
        'Learning Applier and Watcher only. One page of the Trace in time order, the ordered record of what every agent saw and did, one '
        'line per event: "HH:MM:SS ±hh:mm  actor → target  kind  text-or-summary  [id]", with a heading when the day changes. '
        'An owner_message is from the owner unless another actor stands before the arrow: the manager of the session it was sent '
        'to. The owner\'s messages, the agents\' messages and replies and the owner\'s Signoff answers carry their whole text; '
        'thinking, tool calls, emails read, browser actions, inbox, sessions and notices show a summary line with their id. '
        'expand is a list of kinds, or "all", whose bodies are included in full on this page, for example '
        '["thinking","tool_call"]: a tool call\'s input and result, the thinking text, the email, the start or handoff text of a '
        'conversation; "inbox" lists what each inbox loop holds. An inbox loop (a nudge, the agent\'s inbox_* calls and the '
        'inbox items they handled) is one line "inbox · n items · cleared in s"; an owner Telegram message and its copy in the '
        'agent\'s session are one line with both times; a Signoff answer names the card it answers. A page stops before 30,000 '
        'characters. A body larger than a page is cut and the line says how to read the rest with trace_open. While more '
        'events remain the result has next_cursor: pass it back unchanged, with the same other arguments, for the next page. '
        'from and to are required; to is not part of the period. ' + WHEN + ' agent is an agent\'s name or id and keeps the '
        'events that agent was part of. kinds keeps only these kinds: ' + KINDS + '. Changes nothing.'),
    'trace_open': (
        'Learning Applier and Watcher only. One Trace event by its id (the id in [brackets] in trace_read and trace_search) with its whole '
        'body, paged by character: cursor is the character to start at and next_cursor is where the next page starts. part picks '
        'input or result (a tool call), text (a message or a thinking text) or handoff (the start or handoff text of a '
        'conversation); without it you get everything the event has. Says so when the body cannot be read now. Changes nothing.'),
    'trace_search': (
        'Learning Applier and Watcher only. Find events by words: every word of text must appear, as a whole word and in any order (put '
        'the text in double quotes for that exact phrase), in a message, a summary, a tool input or the start of a tool result. '
        'Newest first, one line per event with a short excerpt around the match, paged by size: while more remain the result '
        'has next_cursor, which you pass back unchanged with the same other arguments. from, to, agent and kinds narrow the '
        'search; without from and to the whole Trace is searched. ' + WHEN + ' kinds keeps only these kinds: ' + KINDS +
        '. When the text index cannot be used the summary lines are searched instead, and the result says so. Changes nothing.'),
}

TIME = {'type': 'string', 'minLength': 1, 'maxLength': 40}
AGENT = {'type': 'string', 'minLength': 1, 'maxLength': 100}
LIST = {'type': 'array', 'items': {'type': 'string', 'minLength': 1, 'maxLength': 40}, 'maxItems': 40, 'uniqueItems': True}
CURSOR = {'type': 'string', 'minLength': 1, 'maxLength': 400}
EVENT_ID = {'type': 'string', 'minLength': 8, 'maxLength': 64, 'pattern': '^[0-9a-f]+$'}
GLOBAL = {'scope': {'const': 'global'}}


def utc_now():
    return datetime.now(timezone.utc)


class Trace:
    """``Trace(runtime).register()`` before the registry freezes. ``root`` is the instance root (by default the runtime's own),
    ``open`` and ``body`` are the store interface of ``read`` (``open_trace``, ``read_body``), ``zone`` an IANA name that
    replaces the owner's zone, ``clock`` the time ``now`` means."""

    def __init__(self, runtime, *, root=None, open=read.open_trace, body=read.read_body, event_body=None, zone=None, clock=utc_now):
        self.runtime, self.app = runtime, runtime.application
        self._root, self._open, self._body, self._zone, self.clock = root, open, body, zone, clock
        # The host reads an event's body from the archived transcript or the events_text row; a caller that injects its own
        # ``body`` (a test with a synthetic store) keeps it.
        self._event_body = event_body if event_body is not None else (read.read_event_body if body is read.read_body else None)

    # ----- registration ---------------------------------------------------------------------------------------------

    def register(self):
        base = dict(scope_kinds=frozenset({'global'}), global_capability='read_global_context', supports_signoff=False,
                    resolve_namespace=lambda ctx, args: 'global', effect_kind='read', exposure=frozenset({'mcp'}))
        window = {'from': TIME, 'to': TIME, 'agent': AGENT}
        for name, properties, required, handler in (
                ('trace_overview', window, ('from', 'to'), self.overview),
                ('trace_read', {**window, 'kinds': LIST, 'expand': LIST, 'cursor': CURSOR}, ('from', 'to'), self.page),
                ('trace_open', {'event_id': EVENT_ID, 'part': {'enum': ['input', 'result', 'text', 'handoff']}, 'cursor': {
                    'type': 'string', 'pattern': '^[0-9]{1,9}$'}}, ('event_id',), self.open_one),
                ('trace_search', {'text': {'type': 'string', 'minLength': 1, 'maxLength': 300}, **window, 'kinds': LIST,
                                  'cursor': CURSOR}, ('text',), self.search)):
            self.runtime.registry.register(OperationDescriptor(
                name, schema({**GLOBAL, **properties}, required), description=DESCRIPTIONS[name], read=handler, **base))
        return self

    # ----- what a call needs ----------------------------------------------------------------------------------------

    @property
    def root(self):
        return self._root if self._root is not None else self.runtime.paths.instance_root

    def zone(self) -> ZoneInfo:
        name = self._zone or runs.zone_name()
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError, OSError):
            return ZoneInfo('UTC')

    @contextmanager
    def store(self):
        connection = self._open(self.root)
        try:
            yield connection
        finally:
            connection.close()

    def agents(self, uow):
        """``{agent id: display name}`` of every agent the installation knows."""
        found = {}
        for row in uow.connection.execute("SELECT pr.id, pr.display_name, ap.profile_json FROM principals pr "
                                          "LEFT JOIN agent_profiles ap ON ap.agent_id = pr.id WHERE pr.kind = 'agent'"):
            name = row['display_name']
            try:
                profile = json.loads(row['profile_json']) if row['profile_json'] else {}
                name = (profile.get('display_name') if isinstance(profile, dict) else None) or name
            except ValueError:
                pass
            found[row['id']] = name or row['id']
        return found

    def context(self, uow, agents=None):
        agents = self.agents(uow) if agents is None else agents
        root, body, event_body = self.root, self._body, self._event_body
        return read.Ctx(self.zone(), lambda agent_id: agents.get(agent_id, agent_id), lambda source: body(root, source),
                        (lambda event, trace: event_body(root, event, trace)) if event_body is not None else None,
                        sender=lambda event: read.message_sender(uow.connection, event))

    def agent_id(self, text, agents, trace):
        """The id an agent argument names: an id, or a name (case does not matter). An id the Trace holds events of is accepted
        even when the agent is no longer registered."""
        if text is None:
            return None
        value = text.strip()
        if value in agents:
            return value
        named = [identity for identity, name in agents.items() if name.casefold() == value.casefold()]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise DomainError('validation_error', f'More than one agent is named "{text}": use the id of one of ' + ', '.join(sorted(named)))
        if trace.execute('SELECT 1 FROM event_agents WHERE agent_id = ? LIMIT 1', (value,)).fetchone():
            return value
        known = ', '.join(sorted(agents.values(), key=str.casefold)[:20])
        raise DomainError('not_found', f'No agent is named or has the id "{text}". Agents: {known}')

    def period(self, args, zone, *, required):
        now = self.clock()
        lo = read.parse_when(args['from'], zone, now) if args.get('from') else None
        hi = read.parse_when(args['to'], zone, now) if args.get('to') else None
        if required and (lo is None or hi is None):
            raise DomainError('validation_error', 'from and to are both required')
        if lo is not None and hi is not None and not lo < hi:
            raise DomainError('validation_error', 'from must be before to')
        return lo, hi

    def query(self, args, uow, trace, ctx, agents, *, required=True):
        lo, hi = self.period(args, ctx.zone, required=required)
        agent_id = self.agent_id(args.get('agent'), agents, trace)
        query = read.Query(read.utc_ts(lo) if lo else None, read.utc_ts(hi) if hi else None, agent_id, read.kinds_of(args.get('kinds')))
        return query, lo, hi, agent_id

    @staticmethod
    def shown(ctx, lo, hi, agent_id, agents):
        """The period as asked, in the owner's zone, and the agent by name."""
        found = {'period': {'from': read.date_and_time(lo, ctx.zone) if lo else None, 'to': read.date_and_time(hi, ctx.zone) if hi else None},
                 'time_zone': ctx.zone.key}
        if agent_id:
            found['agent'] = agents.get(agent_id, agent_id)
        return found

    # ----- the four tools -------------------------------------------------------------------------------------------

    def overview(self, ctx, args, options, uow):
        trace_reader(self.app, ctx, uow)
        agents = self.agents(uow)
        view = self.context(uow, agents)
        with self.store() as trace:
            query, lo, hi, agent_id = self.query(args, uow, trace, view, agents)
            result = read.overview(trace, query, view, label=agents.get(agent_id, agent_id) if agent_id else 'all agents')
        return {**self.shown(view, lo, hi, agent_id, agents), **result}

    def page(self, ctx, args, options, uow):
        trace_reader(self.app, ctx, uow)
        agents = self.agents(uow)
        view = self.context(uow, agents)
        with self.store() as trace:
            view = view.bound(trace)
            query, lo, hi, agent_id = self.query(args, uow, trace, view, agents)
            result = read.read_page(trace, query, view, cursor=args.get('cursor'), expand=args.get('expand') or ())
        return {**self.shown(view, lo, hi, agent_id, agents), **result}

    def open_one(self, ctx, args, options, uow):
        trace_reader(self.app, ctx, uow)
        view = self.context(uow)
        with self.store() as trace:
            return read.open_event(trace, view.bound(trace), args['event_id'], part=args.get('part'), cursor=args.get('cursor'))

    def search(self, ctx, args, options, uow):
        trace_reader(self.app, ctx, uow)
        agents = self.agents(uow)
        view = self.context(uow, agents)
        with self.store() as trace:
            view = view.bound(trace)
            query, lo, hi, agent_id = self.query(args, uow, trace, view, agents, required=False)
            result = read.search_page(trace, query, args['text'], view, cursor=args.get('cursor'))
        return {**self.shown(view, lo, hi, agent_id, agents), **result}

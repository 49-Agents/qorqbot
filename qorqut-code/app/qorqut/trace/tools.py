from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError

from qorqut.experience import runs
from qorqut.experience.access import trace_reader

from . import read
from .store import loads

NAMES = ('trace_overview', 'trace_read', 'trace_open', 'trace_search')

# The descriptions and schemas are sent to a model: their text stays as it is.
WHO = 'Learning Applier and Watcher only. '
WHEN = ('Times are ISO (2026-12-03T14:30:00+01:00, or ...Z). A date (2026-12-03) is the start of that day, and a time (14:30 or '
        '14:30:15) is that time today; a form with no offset is read in the owner\'s time zone. Results are shown in that zone '
        'with the offset.')
KINDS = (' kinds keeps only these kinds: owner_message, owner_interrupt, session_cut, assistant_text, thinking, tool_call, '
         'agent_message_sent, signoff_raised, email_read, browser_action, nudge, bootstrap_recovery, wake, handoff_request, '
         'session_start, system_notice, signoff_answered, signoff_note, signoff_draft_edit, signoff_outcome, owner_action, '
         'agent_message, thread_comment, telegram_in, inbox_event, process_start, process_end, compaction; "inbox" stands for '
         'nudge and inbox_event. ')
END = 'Changes nothing.'
DESCRIPTIONS = {
    'trace_overview': (
        'The Trace in numbers for a period: events per agent, per kind and per hour (per day, with a profile of the hours of the '
        'day, when the period is over 48 hours), the busiest hours, the failed tool calls per tool and error code, and the '
        'conversations started and the restarts per agent. ' + WHEN + ' to is not part of the period. agent is an agent\'s name '
        'or id and narrows the numbers to the events that agent was part of. The whole result stays under 30,000 characters: a '
        'long list is cut to its largest entries, and the report says which lists and how many. '),
    'trace_read': (
        'One page of the Trace in time order, the ordered record of what every agent saw and did, one line per event: "HH:MM:SS '
        '±hh:mm  actor → target  kind  text-or-summary  [id]", with a heading when the day changes. An owner_message is from the '
        'owner unless another actor stands before the arrow: the manager of the session it was sent to. The owner\'s messages, the '
        'agents\' messages and replies and the owner\'s Signoff answers carry their whole text; thinking, tool calls, emails '
        'read, browser actions, inbox, sessions and notices show a summary line with their id. expand is a list of kinds, or '
        '"all", whose bodies are included in full on this page, for example ["thinking","tool_call"]: a tool call\'s input and '
        'result, the thinking text, the email, the start or handoff text of a conversation; "inbox" lists what each inbox loop '
        'holds. An inbox loop (a nudge, the agent\'s inbox_* calls and the inbox items they handled) is one line "inbox · n '
        'items · cleared in s"; an owner Telegram message and its copy in the agent\'s session are one line with both times; a '
        'Signoff answer names the card it answers. A page stops before 30,000 characters. A body larger than a page is cut and '
        'the line says how to read the rest with trace_open. While more events remain the result has next_cursor: pass it back '
        'unchanged, with the same other arguments, for the next page. from and to are required; to is not part of the period. '
        + WHEN + ' agent is an agent\'s name or id and keeps the events that agent was part of.' + KINDS),
    'trace_open': (
        'One Trace event by its id (the id in [brackets] in trace_read and trace_search) with its whole body, paged by '
        'character: cursor is the character to start at and next_cursor is where the next page starts. part picks input or '
        'result (a tool call), text (a message or a thinking text) or handoff (the start or handoff text of a conversation); '
        'without it you get everything the event has. Says so when the body cannot be read now. '),
    'trace_search': (
        'Find events by words: every word of text must appear, as a whole word and in any order (put the text in double quotes '
        'for that exact phrase), in a message, a summary, a tool input or the start of a tool result. Newest first, one line per '
        'event with a short excerpt around the match, paged by size: while more remain the result has next_cursor, which you '
        'pass back unchanged with the same other arguments. from, to, agent and kinds narrow the search; without from and to the '
        'whole Trace is searched. ' + WHEN + KINDS +
        'When the text index cannot be used the summary lines are searched instead, and the result says so. '),
}


def text(longest, shortest=1, **more):
    return {'type': 'string', 'minLength': shortest, 'maxLength': longest, **more}


def utc_now():
    return datetime.now(timezone.utc)


class Trace:
    """``root``, ``zone`` and ``clock`` stand in for the runtime's instance root, the owner's zone (an IANA name) and the time;
    ``body`` replaces the reader of an event's body (``read.read_event_body``)."""

    def __init__(self, runtime, *, root=None, open=read.open_trace, body=None, zone=None, clock=utc_now):
        self.runtime, self.app = runtime, runtime.application
        self._root, self._open, self._body, self._zone, self.clock = root, open, body, zone, clock

    def register(self):
        window = {'from': text(40), 'to': text(40), 'agent': text(100)}
        kinds = {'type': 'array', 'items': text(40), 'maxItems': 40, 'uniqueItems': True}
        cursor = {'cursor': text(400)}
        for name, handler, required, properties in (
                ('trace_overview', self.overview, ('from', 'to'), window),
                ('trace_read', self.page, ('from', 'to'), {**window, 'kinds': kinds, 'expand': kinds, **cursor}),
                ('trace_open', self.open_one, ('event_id',), {
                    'event_id': text(64, 8, pattern='^[0-9a-f]+$'), 'part': {'enum': ['input', 'result', 'text', 'handoff']},
                    'cursor': {'type': 'string', 'pattern': '^[0-9]{1,9}$'}}),
                ('trace_search', self.search, ('text',), {'text': text(300), **window, 'kinds': kinds, **cursor})):
            self.runtime.registry.register(OperationDescriptor(
                name, schema({'scope': {'const': 'global'}, **properties}, required), description=WHO + DESCRIPTIONS[name] + END,
                read=handler, scope_kinds=frozenset({'global'}), global_capability='read_global_context', supports_signoff=False,
                resolve_namespace=lambda ctx, args: 'global', effect_kind='read', exposure=frozenset({'mcp'})))
        return self

    @property
    def root(self):
        return self.runtime.paths.instance_root if self._root is None else self._root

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
        """Agent id -> the name in its profile, else its principal's, else the id."""
        found = {}
        for row in uow.connection.execute("SELECT pr.id, pr.display_name, ap.profile_json FROM principals pr "
                                          "LEFT JOIN agent_profiles ap ON ap.agent_id = pr.id WHERE pr.kind = 'agent'"):
            profile = loads(row['profile_json'])
            name = profile.get('display_name') if isinstance(profile, dict) else None
            found[row['id']] = name or row['display_name'] or row['id']
        return found

    def context(self, uow, agents=None):
        agents = self.agents(uow) if agents is None else agents
        root, body = self.root, self._body
        # The host reads an event's body from the archived transcript or the events_text row; a caller that injects its own
        # ``body`` (a test with a synthetic store) keeps it.
        return read.Ctx(self.zone(), lambda agent_id: agents.get(agent_id, agent_id), lambda source: body(root, source),
                        None if body is not None else lambda event, trace: read.read_event_body(root, event, trace),
                        sender=lambda event: read.message_sender(uow.connection, event))

    def agent_id(self, text, agents, trace):
        if text is None:
            return None
        value = text.strip()
        if value in agents:  # before the names, which a profile may give as something else than text
            return value
        named = [ident for ident, name in agents.items() if name.casefold() == value.casefold()]
        if len(named) == 1:
            return named[0]
        if named:
            raise DomainError('validation_error', f'More than one agent is named "{text}": use the id of one of ' + ', '.join(sorted(named)))
        if trace.execute('SELECT 1 FROM event_agents WHERE agent_id = ? LIMIT 1', (value,)).fetchone():
            return value  # an agent that is gone, whose events are still here
        known = ', '.join(sorted(agents.values(), key=str.casefold)[:20])
        raise DomainError('not_found', f'No agent is named or has the id "{text}". Agents: {known}')

    def period(self, args, zone, *, required):
        now = self.clock()
        lo, hi = (read.parse_when(args[name], zone, now) if args.get(name) else None for name in ('from', 'to'))
        if required and (lo is None or hi is None):
            raise DomainError('validation_error', 'from and to are both required')
        if lo is not None and hi is not None and not lo < hi:
            raise DomainError('validation_error', 'from must be before to')
        return lo, hi

    def query(self, args, uow, trace, ctx, agents, *, required=True):
        lo, hi = self.period(args, ctx.zone, required=required)
        agent_id = self.agent_id(args.get('agent'), agents, trace)
        return read.Query(lo and read.utc_ts(lo), hi and read.utc_ts(hi), agent_id, read.kinds_of(args.get('kinds'))), lo, hi, agent_id

    @staticmethod
    def shown(ctx, lo, hi, agent_id, agents):
        found = {'period': {name: at and read.date_and_time(at, ctx.zone) for name, at in (('from', lo), ('to', hi))},
                 'time_zone': ctx.zone.key}
        if agent_id:
            found['agent'] = agents.get(agent_id, agent_id)
        return found

    def _answer(self, ctx, args, uow, result, required=True):
        """The period and agent as asked, then ``result(trace, query, view)``."""
        trace_reader(self.app, ctx, uow)
        agents = self.agents(uow)
        view = self.context(uow, agents)
        with self.store() as trace:
            view = view.bound(trace)
            query, lo, hi, agent_id = self.query(args, uow, trace, view, agents, required=required)
            return {**self.shown(view, lo, hi, agent_id, agents), **result(trace, query, view)}

    def overview(self, ctx, args, options, uow):
        return self._answer(ctx, args, uow, lambda trace, query, view: read.overview(
            trace, query, view, label=view.name(query.agent_id) if query.agent_id else 'all agents'))

    def page(self, ctx, args, options, uow):
        return self._answer(ctx, args, uow, lambda trace, query, view: read.read_page(
            trace, query, view, cursor=args.get('cursor'), expand=args.get('expand') or ()))

    def open_one(self, ctx, args, options, uow):
        trace_reader(self.app, ctx, uow)
        view = self.context(uow)
        with self.store() as trace:
            return read.open_event(trace, view.bound(trace), args['event_id'], part=args.get('part'), cursor=args.get('cursor'))

    def search(self, ctx, args, options, uow):
        return self._answer(ctx, args, uow, lambda trace, query, view: read.search_page(
            trace, query, args['text'], view, cursor=args.get('cursor')), required=False)

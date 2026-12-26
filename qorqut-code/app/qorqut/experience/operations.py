"""Tools of the Learning Applier's extraction and review runs; each handler proves the caller's identity itself."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from functools import cache
import logging
import re

from qorqut_operations.application.plans import PlanBuilder, apply_records, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from qorqut.native_archive import CaptureError
from qorqut.native_chat import store
from qorqut.trace import instructions as trace_instructions

from . import instructions, tool_calls
from .access import applier, declare, display_name, is_applier, reader
from .runs import EXTRACTION, REVIEW, TITLES, Runs, first_run, new_run
from .schema import (APPROVED, CLASSES, CLUSTERS, CORE, EXTENSION, LINKS,
                     OBSERVATION_KINDS, OBSERVATIONS, PLUGIN, PROPOSALS, PROPOSAL_STATES, REJECTED, RUNS,
                     TARGET_KINDS, WAITING)

LOG = logging.getLogger(__name__)

REQUEST_PREFIX = 'agentic-delta-proposal:'
INTERN = ('The clusterings were made of observations by an inexperienced intern. You should trust the observations, but the '
          'clustering you see here should act more like a hint rather than a limiting constraint. You do not have to abide '
          'by it: you can merge and disintegrate observations from different clusters. The agentic layer delta proposal '
          'should link to the observations and clusters you think it applies to, fixes, addresses or adjusts.')
# The standing cluster of what agents file themselves states no one problem, so a proposal never links it.
AGENTS_CLUSTER = 'filed-by-agents'
AGENTS_CLUSTER_LABEL = 'Filed by agents'
RULE_CHECK = 'experience_rule_check'
RETIRED_FILE = ('Retired: raise a flare with flare_raise instead. A flare needs no text; tag the Signoff or Task the owner reacted to in items.')
EXPLANATION_LIMIT = 8000
RECENT = timedelta(days=30)
LAST_WEEK = timedelta(days=7)
MAX_CONVERSATIONS = 500
GROUP_LIMIT = REPEAT_LIMIT = PATTERN_LIMIT = 40


def _text_schema(minimum, maximum, **more):
    return {'type': 'string', 'minLength': minimum, 'maxLength': maximum, **more}


def _array_schema(items, minimum, maximum, **more):
    return {'type': 'array', 'items': items, **({'minItems': minimum} if minimum else {}), 'maxItems': maximum, **more}


GLOBAL = {'scope': {'const': 'global'}}
IDENTITY = _text_schema(1, 100)
LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': 200}
CURSOR = {'type': 'string', 'pattern': '^[0-9]{1,7}$'}
IDS = _array_schema(IDENTITY, 0, 200, uniqueItems=True)
EVENT_ID = {'type': 'string', 'pattern': '^[0-9a-f]{32}$'}
EVENTS_TEXT = ('The Trace events that show it: their ids, as printed on the lines of trace_read, trace_search and trace_open.')
CLASS_SLUG = _text_schema(1, 100, pattern=r'\S', description=(
    'The slug of the class that fits this observation, one of the existing classes. An unknown slug is refused, with the '
    'existing ones listed.'))
EVENTS_REQUIRED = _array_schema(EVENT_ID, 1, 200, uniqueItems=True, description=EVENTS_TEXT + ' At least one.')
NEW_CLASS = {'label': _text_schema(3, 200, pattern=r'\S'), 'definition': _text_schema(10, 1000, pattern=r'\S')}
EVIDENCE = schema({'ref': _text_schema(1, 300), 'quote': _text_schema(1, 600)}, ('ref',))
NEW_CLUSTER = schema({'label': _text_schema(3, 200, pattern=r'\S'),
                      'description': {'type': 'string', 'maxLength': 1000}}, ('label',))
OBSERVATION = schema({
    'text': _text_schema(10, 2000),
    'kind': {'enum': list(OBSERVATION_KINDS)},
    'subject': _text_schema(1, 200, pattern=r'\S'),
    'occurred_at': _text_schema(10, 40),
    'evidence': _array_schema(EVIDENCE, 1, 12),
    'class': CLASS_SLUG, 'events': EVENTS_REQUIRED,
    'cluster_id': IDENTITY, 'new_cluster': NEW_CLUSTER}, ('text', 'kind', 'subject', 'evidence', 'class', 'events'))
TITLE = _text_schema(3, 150, pattern=r'\S')
PROBLEM = _text_schema(10, 2000)
CHANGE = _text_schema(10, 4000)
TARGET_KIND = {'enum': list(TARGET_KINDS), 'description': (
    'Where the change lands, one target per proposal. core: Qorqbot itself, the app\'s code and its built-in agentic layer '
    '(shared instructions, built-in roles and briefs, built-in skills, built-in tools: names, descriptions, logic). plugin: an '
    'agent plugin listed on agent profiles (for example email-management): its skills, tools or '
    'guidance. extension: an installed extension (for example whatsapp, telegram, google, slack, treg or '
    'openrouter): its tools, skills, code or settings.')}
TARGET_NAME = _text_schema(1, 100, pattern=r'\S', description=(
    'The id of the plugin (plugins_list) or the extension (extensions_list) the change lands in. Required for plugin and '
    'extension, refused for core.'))

CLASS_MEANING = ('A class says what kind of problem an observation is, for example an owner complaint, an agent failure or a tool '
                 'problem, so that the kinds can be counted and compared from week to week. It is not a cluster: a cluster '
                 'groups the observations of one same problem, a class groups the observations of one kind of problem.')

DESCRIPTIONS = {
    'experience_run_get': (
        'The Learning Applier\'s scheduled workflow runs: the one running now with its period and what it has filed so far, '
        'the ones waiting, the last ones finished, and the schedule. Call it first in a workflow conversation. Changes nothing.'),
    'experience_run_request': (
        'Queue one run of a workflow now, outside its schedule: kind is extraction (experience extraction) or review (review '
        'and application). It starts in a fresh conversation of the Learning Applier once no other run is running and the '
        'agent is idle. A run of that kind that is already waiting is moved to now instead of a second one being queued.'),
    'experience_run_finish': (
        'Learning Applier only. End the running workflow run: run_id, and summary (a few plain lines on what was read and what '
        'was filed). Call it once, as the last step; the next run starts in a fresh conversation.'),
    'experience_tool_problems': (
        'Learning Applier only. The tool calls that failed in one extraction run\'s period, read from every agent\'s '
        'conversations: the failures grouped by what the error says, most frequent first, each with its count, the agents it '
        'happened to, how many were recovered by a later call, and examples; and the same call repeated back to back. The '
        'code only counts and groups; what a group means is yours to judge.'),
    'experience_tool_patterns': (
        'Learning Applier only. The pattern analyzer: sequences of tool calls that repeat in one extraction run\'s period, by '
        'tool name and by the shape of the call, with how often each occurred, in how many conversations, for which agents, '
        'and examples. A long sequence repeated many times is work an agent does by hand each time.'),
    'experience_clusters_list': (
        'The clusters of filed observations, ranked: by default the cluster with the most observations first (order: count, '
        'unaddressed or recent). Each has its id, label, description, the number of observations, how many were filed in the '
        'last 30 days, how many no waiting or approved delta proposal addresses yet, and the delta proposals linked to it. '
        'Read it before filing observations, to file under an existing cluster where one states the same problem.'),
    'experience_cluster_get': (
        'One cluster with its observations, newest first: each observation\'s id, kind, class (the slug of its class; none on an '
        'observation filed before classes existed whose kind gave none), subject, text, evidence, events (the ids of the Trace '
        'events that show it) and the delta proposals that address it. A rule an agent filed from the owner\'s words also has '
        'owner_check: approved (the owner checked the wording on a card and approved it; the text is the owner\'s if the owner '
        'edited it), unchecked (the owner has not answered the card) or rejected (the owner rejected it after a delta proposal '
        'had named it). Pages with cursor.'),
    'experience_observations_submit': (
        'Learning Applier only, in a running experience extraction. File observations: issues, complaints and problems seen in '
        'the period, one each. An observation says what went wrong, to whom or by whom, in plain words, for example "Ordubashy '
        'forgets to get something done" or "Ordubashy offloads work on the owner while he has the tooling to do it himself". '
        'It never says what to change: no file, instruction, tool or wording to edit, and no proposed fix. Each has text, kind '
        '(owner_complaint: the owner said it; agent_failure: an agent did wrong or did not do; tool_problem: a tool failed or '
        'misled; tool_pattern: repeated manual work; other), subject (who or what it is about: an agent\'s name or a tool), '
        'evidence (where it was seen: ref is an entry id of the report or a tool-call group, quote the exact words where '
        'there are any), optionally occurred_at, and its cluster: cluster_id of an existing cluster that states the same '
        'problem (experience_clusters_list), or new_cluster with a label that states the problem in one line and a short '
        'description. File the same problem seen twice as two observations under one cluster: the count is the rank. Each also '
        'has class, the slug of the class that fits it (experience_classes_list; ' + CLASS_MEANING + ' An unknown slug is refused '
        'with the existing slugs listed; when none fits, add a class with experience_class_add and file again), and events, the '
        'ids of the Trace events that show it (the ids on the lines of trace_read, trace_search and trace_open), at least one. '
        'class and events are in addition to kind: kind works as before.'),
    'experience_classes_list': (
        'Learning Applier only. The classes an observation can have, each with its slug, label and definition, how many observations '
        'have it, how many of those were filed in the last 7 days and in the last 30 days, and who made it; also how many '
        'observations have no class (those filed before classes existed whose kind gave none). ' + CLASS_MEANING + ' Read it '
        'before filing observations, to file each under the class that fits. Pages with cursor. Changes nothing.'),
    'experience_class_add': (
        'Learning Applier only. Add a class: label (a short name for the kind of problem, for example "Owner not asked first") and '
        'definition (one or two plain sentences that say what an observation of this class is, so that anyone can tell whether an '
        'observation belongs to it). ' + CLASS_MEANING + ' The slug is made from the label, in lowercase with underscores, and is '
        'what observations name in class. Add a class only when none of the existing ones fits: read experience_classes_list '
        'first. A label that exists already, or differs from an existing one only in capitals and spacing, or a label that gives '
        'an existing slug, is refused. Returns the new class.'),
    'experience_observation_file': 'Retired. Raise a flare with flare_raise instead.',
    RULE_CHECK: 'Retired. Historical owner rule checks remain readable.',
    'agentic_delta_proposal_submit': (
        'Learning Applier only, in a running review and application. File one agentic layer delta proposal: a solution '
        'proposal for the owner to approve or reject. title; problem (what goes wrong, from the observations); change (what to '
        'change at the target: which instruction, skill, tool, tool name or description, and how); target_kind and target_name '
        '(where the change lands: core is Qorqbot itself, the app\'s code and its built-in agentic layer, meaning shared '
        'instructions, built-in roles and briefs, built-in skills and built-in tools with their names, descriptions and logic, '
        'and takes no target_name; plugin is an agent plugin listed on agent profiles, for example email-management, '
        'with its skills, tools or guidance, and target_name is its id from plugins_list; extension is '
        'an installed extension, for example whatsapp, telegram, google, slack, treg or openrouter, with its '
        'tools, skills, code or settings, and target_name is its id from extensions_list; one target per proposal, so a change '
        'that touches two places is two proposals); observation_ids and cluster_ids (everything this proposal applies to, '
        'fixes, addresses or adjusts; at least one); optionally replaces_id (an earlier proposal this one replaces after it '
        'was rejected). ' + INTERN + ' Filing creates the approval request the owner decides; the proposal is '
        'waiting_for_approval until then.'),
    'agentic_delta_proposal_revise': (
        'Learning Applier only. Change a delta proposal that is still waiting_for_approval, after the owner asked for a change '
        'in its thread or answered its request in words without choosing: any of title, problem, change, target_kind and '
        'target_name (as when filing: giving target_kind names the whole target again, giving only target_name changes the '
        'name within the kind the proposal has; a proposal filed before targets existed has none, so its revision names one), '
        'observation_ids, cluster_ids (a list given replaces the links of that kind), and note (what changed and why, shown to '
        'the owner). The open approval request is withdrawn and a new one filed. An approved or rejected proposal is not '
        'revised.'),
    'agentic_delta_proposals_list': (
        'The agentic layer delta proposals, newest first, optionally of one state (waiting_for_approval, approved, rejected): '
        'number, title, state, target_kind and target_name (where its change lands: core, plugin or extension, and which one; '
        'none on a proposal filed before targets existed), what each addresses in counts, and whether its approval request '
        'is open.'),
    'agentic_delta_proposal_get': (
        'One agentic layer delta proposal in full: its target_kind and target_name, its problem and change, the observations '
        'and clusters it addresses, its state, and what the owner said about it: the decision, the notes on its approval '
        'requests and the messages of their threads.'),
}


def fold(text: str) -> str:
    """The key two cluster labels share: SQLite's ``lower()``, which folds ASCII letters only."""
    return ''.join(character.lower() if character.isascii() else character for character in ' '.join(text.split()))


def slug_of(label: str) -> str:
    return '_'.join(re.findall(r'[^\W_]+', label.lower()))


def _squeeze(text):
    return ' '.join(text.split())


def _rows(uow, sql, params=()):
    return [dict(row) for row in uow.connection.execute(sql, params)]


def _value(uow, sql, params=()):
    return uow.connection.execute(sql, params).fetchone()[0]


def _page(args, default):
    return args.get('limit', default), int(args.get('cursor') or 0)


def _next(rows, offset, limit):
    """``rows`` holds one more than ``limit`` when another page follows."""
    return {'next_cursor': str(offset + limit)} if len(rows) > limit else {}


def _ranked(rows, offset, limit):
    return [{**row, 'rank': offset + number} for number, row in enumerate(rows[:limit], 1)]


def _refuse(lead, problems):
    if problems:
        raise DomainError('validation_error', lead + ' '.join(problems), details={'problems': problems})


def _target_label(kind, name):
    return None if kind is None else kind if name is None else f'{kind} · {name}'


def _run_view(run):
    return {'id': run['id'], 'kind': run['kind'], 'workflow': TITLES[run['kind']], 'state': run['state'],
            'scheduled_for': run['slot'], 'period': {'start': run['window_start'], 'end': run['window_end']},
            'attempts': run['attempts'], 'started_at': run['started_at'], 'finished_at': run['finished_at'],
            'result': run['result_json']}


def _moment(text):
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        return None


def _archived_calls(runtime, connection, capture):
    profile = store.active_profile(connection, capture['agent_id'], any_status=True)
    if profile is None:
        return None
    try:
        archive = runtime.native_chat.indexer.archive(profile)
        with archive.iter_records(archive.load_receipt(capture['receipt_id'])) as records:
            return tool_calls.calls((record.value for record in records if record.kind == 'json'),
                                    provider=capture['provider'])
    except (CaptureError, ValueError, OSError):
        return None


def _read_period(runtime, connection, run):
    """Every conversation active in the run's period, read whole (retries and recoveries depend on the calls around), the
    head and gaps of a report, and the test of whether a call's time is in the period."""
    start, end = _moment(run['window_start']), _moment(run['window_end'])

    def inside(at, fresh):
        # A call with no readable time belongs only to a conversation that began inside the period.
        when = _moment(at)
        return fresh if when is None or when.tzinfo is None else start <= when < end

    @cache
    def name(agent_id):
        return (store.agent_identity(connection, agent_id) or {}).get('display_name') or agent_id

    captures = connection.execute(
        'SELECT agent_id, provider, conversation_id, receipt_id, created_at FROM native_captures '
        'WHERE updated_at>=? AND created_at<? AND receipt_id IS NOT NULL ORDER BY updated_at DESC LIMIT ?',
        (run['window_start'], run['window_end'], MAX_CONVERSATIONS + 1)).fetchall()
    sessions, gaps, unread = [], [], Counter()
    if len(captures) > MAX_CONVERSATIONS:
        gaps.append({'code': 'too_many_conversations',
                     'message': f'More than {MAX_CONVERSATIONS} conversations were active; the most recent are read.'})
    for capture in captures[:MAX_CONVERSATIONS]:
        found = _archived_calls(runtime, connection, capture)
        agent = name(capture['agent_id'])
        if found is None:
            unread[agent] += 1
            continue
        created = _moment(capture['created_at'])
        fresh = created is not None and created >= start
        sessions.append({'key': capture['conversation_id'], 'agent': agent, 'all': found,
                         'calls': [call for call in found if inside(call['at'], fresh)], 'fresh': fresh})
    gaps += [{'code': 'conversation_unreadable', 'agent': agent, 'count': count,
              'message': 'These conversations could not be read now and are not in this report.'}
             for agent, count in sorted(unread.items())]
    head = {'run_id': run['id'], 'period': {'start': run['window_start'], 'end': run['window_end']},
            'conversations_read': len(sessions), 'calls': sum(len(session['calls']) for session in sessions)}
    return sessions, head, gaps, inside


class Experience:
    # Over alias ``o``: a waiting or approved delta proposal names this observation, or named its cluster after it was filed.
    ADDRESSED = (f"EXISTS (SELECT 1 FROM {LINKS} l JOIN {PROPOSALS} p ON p.id=l.proposal_id "
                 f"WHERE p.state IN ('{WAITING}','{APPROVED}') AND ((l.target_type='observation' AND l.target_id=o.id) OR "
                 "(l.target_type='cluster' AND l.target_id=o.cluster_id AND p.created_at>=o.created_at)))")

    def __init__(self, runtime, *, clock=utc_clock, runs=None):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self.runs = runs or Runs(runtime, clock=clock)

    def register(self):
        def operation(name, properties, required=(), **options):
            declare(self.runtime.registry, name, schema({**GLOBAL, **properties}, required),
                    description=DESCRIPTIONS[name], **options)

        shared = frozenset({'mcp', 'dashboard'})
        operation('experience_run_get', {}, read=self.run_get, exposure=shared)
        operation('experience_run_request', {'kind': {'enum': [EXTRACTION, REVIEW]}}, ('kind',),
                  prepare=self.request_prepare, apply=self.request_apply, exposure=shared)
        operation('experience_run_finish', {'run_id': IDENTITY, 'summary': _text_schema(1, 4000)}, ('run_id', 'summary'),
                  prepare=self.finish_prepare, apply=self.finish_apply)
        operation('experience_tool_problems', {'run_id': IDENTITY, 'limit': LIMIT}, ('run_id',), read=self.tool_problems)
        operation('experience_tool_patterns', {'run_id': IDENTITY, 'limit': LIMIT}, ('run_id',), read=self.tool_patterns)
        operation('experience_clusters_list',
                  {'order': {'enum': ['count', 'unaddressed', 'recent']}, 'limit': LIMIT, 'cursor': CURSOR},
                  read=self.clusters_list, exposure=shared)
        operation('experience_cluster_get', {'cluster_id': IDENTITY, 'limit': LIMIT, 'cursor': CURSOR}, ('cluster_id',),
                  read=self.cluster_get, exposure=shared)
        operation('experience_classes_list', {'limit': LIMIT, 'cursor': CURSOR}, read=self.classes_list)
        operation('experience_class_add', NEW_CLASS, ('label', 'definition'),
                  prepare=self.class_prepare, apply=self.class_apply)
        operation('experience_observations_submit',
                  {'run_id': IDENTITY, 'observations': _array_schema(OBSERVATION, 1, 50)}, ('run_id', 'observations'),
                  prepare=self.observations_prepare, apply=self.observations_apply)
        retired = ('kind', 'subject', 'text', 'class', 'events', 'evidence', 'occurred_at')
        declare(self.runtime.registry, 'experience_observation_file', schema({**GLOBAL, **{name: {} for name in retired}}),
                description=DESCRIPTIONS['experience_observation_file'], prepare=self.file_prepare, apply=apply_records)
        proposed = {'title': TITLE, 'problem': PROBLEM, 'change': CHANGE, 'target_kind': TARGET_KIND,
                    'target_name': TARGET_NAME, 'observation_ids': IDS, 'cluster_ids': IDS}
        operation('agentic_delta_proposal_submit', {'run_id': IDENTITY, **proposed, 'replaces_id': IDENTITY},
                  ('run_id', 'title', 'problem', 'change', 'target_kind'),
                  prepare=self.proposal_prepare, apply=self.proposal_apply)
        operation('agentic_delta_proposal_revise', {'proposal_id': IDENTITY, **proposed, 'note': _text_schema(1, 1000)},
                  ('proposal_id',), prepare=self.revise_prepare, apply=self.revise_apply)
        # Kept for the display of historical Signoffs, including their optional rejection note.
        operation(RULE_CHECK, {'observation_id': IDENTITY, 'text': {'type': 'string'}}, ('observation_id', 'text'),
                  supports_signoff=True, prepare=self.file_prepare, apply=apply_records, rejection_note_optional=True)
        operation('agentic_delta_proposals_list',
                  {'state': {'enum': list(PROPOSAL_STATES)}, 'limit': LIMIT, 'cursor': CURSOR},
                  read=self.proposals_list, exposure=shared)
        operation('agentic_delta_proposal_get', {'proposal_id': IDENTITY}, ('proposal_id',),
                  read=self.proposal_get, exposure=shared)
        from .flares import Flares
        Flares(self).register()
        self.instructions = instructions.Instructions(self)
        trace_instructions.register(self)
        self.runtime.experience = self
        return self

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global', affected_scope={'kind': 'global'})

    @staticmethod
    def run(uow, identity):
        found = uow.repository(RUNS).get(identity)
        if found is None:
            raise DomainError('not_found', 'No workflow run has this id; experience_run_get names the running one')
        return found

    def own_run(self, ctx, uow, identity, kind):
        found = self.run(uow, identity)
        if found['kind'] != kind:
            raise DomainError('validation_error', f'This tool belongs to the {TITLES[kind]}; run {identity} is the '
                                                  f'{TITLES[found["kind"]]}')
        if found['state'] != 'running' or found['agent_id'] != ctx.principal_id:
            raise DomainError('invalid_transition', f'This run is {found["state"]}, not running: nothing more is filed in it')
        return found

    def _own_of_any_kind(self, ctx, uow, identity):
        return self.own_run(ctx, uow, identity, self.run(uow, identity)['kind'])

    def extraction(self, uow, identity):
        found = self.run(uow, identity)
        if found['kind'] != EXTRACTION:
            raise DomainError('validation_error', 'This report belongs to an experience extraction run')
        return found

    @staticmethod
    def progress(uow, run):
        def count(table):
            return _value(uow, f'SELECT COUNT(*) FROM {table} WHERE run_id=?', (run['id'],))
        if run['kind'] == EXTRACTION:
            return {'observations_filed': count(OBSERVATIONS), 'clusters_created': count(CLUSTERS)}
        return {'delta_proposals_filed': count(PROPOSALS)}

    def run_get(self, ctx, args, options, uow):
        reader(self.app, ctx, uow)
        repository = uow.repository(RUNS)

        def listed(where, order):
            return [_run_view(repository.get(row['id'])) for row in uow.connection.execute(
                f'SELECT id FROM {RUNS} WHERE {where} ORDER BY {order} LIMIT 10')]

        running = Runs.running(uow)
        return {'running': {**_run_view(running), 'filed_so_far': self.progress(uow, running)} if running else None,
                'waiting': listed("state='queued'", 'slot, id'),
                'finished': listed("state IN ('done','abandoned')", 'finished_at DESC, id'),
                'schedule': {kind: {'workflow': TITLES[kind], 'cron': cron} for kind, cron in self.runs.schedules().items()},
                'time_zone': str(self.runs.zone)}

    def request_prepare(self, ctx, args, options, uow):
        ctx = reader(self.app, ctx, uow)
        builder = self.builder(ctx, 'experience_run_request', args, 'Queue a workflow run')
        kind, now = args['kind'], builder.at
        before = first_run(uow, RUNS, "kind=? AND state='queued'", (kind,))
        window = self.runs.window_start(uow, kind, now, before and before['window_start'])
        if before:
            identity, values = before['id'], {'slot': now, 'window_end': now, 'window_start': window}
        else:
            identity = new_id()
            values = new_run(identity, now, window, now, kind=kind)
        builder.record(RUNS, identity, before, values, label='Workflow run')
        return builder.build()

    def request_apply(self, ctx, plan, uow):
        reader(self.app, ctx, uow)
        change = plan.changes[0]
        if change.action == 'update' and (uow.repository(RUNS).get(change.resource.resource_id) or {}).get('state') != 'queued':
            raise DomainError('revision_conflict', 'That run started meanwhile; ask again to queue another', retryable=True)
        row = apply_records(ctx, plan, uow)[0]
        return {'run': _run_view(row), 'running': bool(Runs.running(uow))}

    def finish_prepare(self, ctx, args, options, uow):
        ctx = applier(self.app, ctx, uow)
        run = self._own_of_any_kind(ctx, uow, args['run_id'])
        builder = self.builder(ctx, 'experience_run_finish', args, 'Finish the workflow run')
        builder.record(RUNS, run['id'], run, {'state': 'done', 'finished_at': builder.at,
                                              'result_json': {'summary': args['summary'], **self.progress(uow, run)}},
                       label='Workflow run')
        return builder.build()

    def finish_apply(self, ctx, plan, uow):
        ctx = applier(self.app, ctx, uow)
        self._own_of_any_kind(ctx, uow, plain(plan.arguments)['run_id'])
        row = apply_records(ctx, plan, uow)[0]
        return {'run': _run_view(row), 'waiting': _value(uow, f"SELECT COUNT(*) FROM {RUNS} WHERE state='queued'")}

    def tool_problems(self, ctx, args, options, uow):
        applier(self.app, ctx, uow)
        run = self.extraction(uow, args['run_id'])
        limit = args.get('limit', GROUP_LIMIT)
        sessions, head, gaps, inside = _read_period(self.runtime, uow.connection, run)
        failed, repeated, by_agent = [], [], Counter()
        for session in sessions:
            agent, fresh = session['agent'], session['fresh']
            mine = [item for item in tool_calls.problems(session['all']) if inside(item['at'], fresh)]
            failed.append({'key': session['key'], 'agent': agent, 'problems': mine})
            by_agent[agent] += len(mine)
            repeated += [{'agent': agent, 'conversation': session['key'], **item}
                         for item in tool_calls.repeats(session['all']) if inside(item['at'], fresh)]
        groups = tool_calls.group_problems(failed)
        repeated.sort(key=lambda item: (-item['count'], item['agent'], item['at'] or ''))
        return {**head, 'failed_calls': sum(by_agent.values()),
                'failed_calls_by_agent': dict(sorted(by_agent.items(), key=lambda item: (-item[1], item[0]))),
                'groups_total': len(groups), 'groups': groups[:limit],
                'repeated_calls_total': len(repeated), 'repeated_calls': repeated[:REPEAT_LIMIT], 'gaps': gaps}

    def tool_patterns(self, ctx, args, options, uow):
        applier(self.app, ctx, uow)
        run = self.extraction(uow, args['run_id'])
        sessions, head, gaps, _ = _read_period(self.runtime, uow.connection, run)
        return {**head, 'patterns': tool_calls.patterns(sessions, limit=args.get('limit', PATTERN_LIMIT)), 'gaps': gaps}

    def cluster_rows(self, uow, where='', params=(), order='observations DESC, last_filed_at DESC, c.id', limit=None, offset=0):
        recent = timestamp(lambda: self.clock() - RECENT)
        sql = (f"SELECT c.id, c.label, c.description, c.created_at, COUNT(o.id) AS observations, "
               f"COALESCE(SUM(o.created_at>=?),0) AS observations_last_30_days, "
               f"COALESCE(SUM(o.id IS NOT NULL AND NOT {self.ADDRESSED}),0) AS unaddressed, "
               f"MIN(o.created_at) AS first_filed_at, MAX(o.created_at) AS last_filed_at "
               f"FROM {CLUSTERS} c LEFT JOIN {OBSERVATIONS} o ON o.cluster_id=c.id {where} GROUP BY c.id ORDER BY {order}")
        values = [recent, *params]
        if limit is not None:
            sql += ' LIMIT ? OFFSET ?'
            values += [limit + 1, offset]
        return _rows(uow, sql, values)

    def _cluster(self, uow, identity):
        found = self.cluster_rows(uow, where='WHERE c.id=?', params=(identity,))
        return found[0] if found else None

    def cluster_proposals(self, uow, cluster_id):
        return _rows(uow,
                     f"SELECT DISTINCT p.id, p.number, p.title, p.state FROM {PROPOSALS} p JOIN {LINKS} l ON l.proposal_id=p.id "
                     f"WHERE (l.target_type='cluster' AND l.target_id=?) OR (l.target_type='observation' AND l.target_id IN "
                     f"(SELECT id FROM {OBSERVATIONS} WHERE cluster_id=?)) ORDER BY p.number", (cluster_id, cluster_id))

    def clusters_list(self, ctx, args, options, uow):
        reader(self.app, ctx, uow)
        limit, offset = _page(args, 100)
        order = {'count': 'observations DESC, last_filed_at DESC, c.id', 'unaddressed': 'unaddressed DESC, observations DESC, c.id',
                 'recent': 'last_filed_at DESC, c.id'}[args.get('order', 'count')]
        rows = self.cluster_rows(uow, order=order, limit=limit, offset=offset)
        total = uow.connection.execute(f'SELECT (SELECT COUNT(*) FROM {CLUSTERS}), (SELECT COUNT(*) FROM {OBSERVATIONS})').fetchone()
        return {'clusters': [{**row, 'delta_proposals': self.cluster_proposals(uow, row['id'])}
                             for row in _ranked(rows, offset, limit)],
                'clusters_total': total[0], 'observations_total': total[1], **_next(rows, offset, limit)}

    @staticmethod
    def class_slug(uow, class_id):
        found = uow.connection.execute(f'SELECT slug FROM {CLASSES} WHERE id=?', (class_id,)).fetchone() if class_id else None
        return found['slug'] if found else None

    @staticmethod
    def class_named(uow, slug):
        found = uow.connection.execute(f'SELECT id, slug, label, definition FROM {CLASSES} WHERE slug=?', (slug.strip(),)).fetchone()
        return dict(found) if found else None

    @staticmethod
    def class_choices(uow, ctx):
        existing = ', '.join(row['slug'] for row in uow.connection.execute(f'SELECT slug FROM {CLASSES} ORDER BY created_at, slug'))
        how = ('If none of them fits, add a class with experience_class_add (label and definition), then file again.'
               if is_applier(uow, ctx) else
               'Choose the one that fits best. Only the Learning Applier adds a class, with experience_class_add.')
        return f'The existing classes: {existing}. {how}'

    def class_rows(self, uow, where='', params=(), limit=None, offset=0):
        week, month = timestamp(lambda: self.clock() - LAST_WEEK), timestamp(lambda: self.clock() - RECENT)
        sql = (f"SELECT k.id, k.slug, k.label, k.definition, k.created_by, k.created_at, COUNT(o.id) AS observations, "
               f"COALESCE(SUM(o.created_at>=?),0) AS observations_last_7_days, "
               f"COALESCE(SUM(o.created_at>=?),0) AS observations_last_30_days "
               f"FROM {CLASSES} k LEFT JOIN {OBSERVATIONS} o ON o.class_id=k.id {where} GROUP BY k.id "
               f"ORDER BY observations DESC, k.created_at, k.slug")
        values = [week, month, *params]
        if limit is not None:
            sql += ' LIMIT ? OFFSET ?'
            values += [limit + 1, offset]
        return [{**row, 'created_by': display_name(uow, row['created_by']) or row['created_by']}
                for row in _rows(uow, sql, values)]

    def classes_list(self, ctx, args, options, uow):
        applier(self.app, ctx, uow)
        limit, offset = _page(args, 100)
        rows = self.class_rows(uow, limit=limit, offset=offset)
        total = uow.connection.execute(
            f'SELECT (SELECT COUNT(*) FROM {CLASSES}), (SELECT COUNT(*) FROM {OBSERVATIONS}), '
            f'(SELECT COUNT(*) FROM {OBSERVATIONS} WHERE class_id IS NULL)').fetchone()
        return {'classes': _ranked(rows, offset, limit), 'classes_total': total[0], 'observations_total': total[1],
                'observations_without_class': total[2], **_next(rows, offset, limit)}

    @staticmethod
    def check_class(uow, label):
        slug, key = slug_of(label), fold(label)
        if not slug:
            raise DomainError('validation_error', 'The class was not added. The label needs at least one letter or digit.')
        for row in uow.connection.execute(f'SELECT slug, label FROM {CLASSES} ORDER BY created_at, slug'):
            if row['slug'] == slug or fold(row['label']) == key:
                raise DomainError('validation_error', f'The class was not added. The class "{row["label"]}" (slug {row["slug"]}) '
                                  f'exists already{"" if fold(row["label"]) == key else " and has the slug this label gives"}: '
                                  'file under it, or choose a label that differs from it in more than capitals and spacing.')
        return slug

    def class_prepare(self, ctx, args, options, uow):
        ctx = applier(self.app, ctx, uow)
        label, definition = _squeeze(args['label']), args['definition'].strip()
        slug = self.check_class(uow, label)
        builder = self.builder(ctx, 'experience_class_add', args, 'Add an observation class')
        identity = new_id()
        builder.record(CLASSES, identity, None, {
            'id': identity, 'slug': slug, 'label': label, 'definition': definition, 'created_by': ctx.principal_id,
            'created_at': builder.at}, label=label)
        return builder.build()

    def class_apply(self, ctx, plan, uow):
        ctx = applier(self.app, ctx, uow)
        self.check_class(uow, _squeeze(plain(plan.arguments)['label']))
        row = apply_records(ctx, plan, uow)[0]
        return {'class': self.class_rows(uow, where='WHERE k.id=?', params=(row['id'],))[0]}

    def observation_view(self, uow, row):
        addressed = _rows(
            uow, f"SELECT DISTINCT p.id, p.number, p.state FROM {PROPOSALS} p JOIN {LINKS} l ON l.proposal_id=p.id "
            f"WHERE (l.target_type='observation' AND l.target_id=?) OR (l.target_type='cluster' AND l.target_id=? "
            f"AND p.created_at>=?) ORDER BY p.number", (row['id'], row['cluster_id'], row['created_at']))
        # run_id is null for what an agent filed itself; filed_by names that agent.
        view = {'id': row['id'], 'cluster_id': row['cluster_id'], 'kind': row['kind'], 'class': self.class_slug(uow, row['class_id']),
                'subject': row['subject'], 'text': row['text'], 'evidence': row['evidence_json'], 'events': row['events_json'],
                'occurred_at': row['occurred_at'], 'filed_at': row['created_at'],
                'filed_by': display_name(uow, row['created_by']) or row['created_by'],
                'run_id': row['run_id'], 'delta_proposals': addressed}
        if row.get('owner_check'):
            view.update({name: row[name] for name in ('owner_check', 'checked_at', 'check_signoff_id')})
        return view

    def cluster_get(self, ctx, args, options, uow):
        reader(self.app, ctx, uow)
        cluster = self._cluster(uow, args['cluster_id'])
        if not cluster:
            raise DomainError('not_found', 'No cluster has this id')
        limit, offset = _page(args, 50)
        rows = uow.connection.execute(f'SELECT id FROM {OBSERVATIONS} WHERE cluster_id=? ORDER BY created_at DESC, id LIMIT ? OFFSET ?',
                                      (args['cluster_id'], limit + 1, offset)).fetchall()
        repository = uow.repository(OBSERVATIONS)
        return {'cluster': {**cluster, 'delta_proposals': self.cluster_proposals(uow, args['cluster_id'])},
                'observations': [self.observation_view(uow, repository.get(row['id'])) for row in rows[:limit]],
                **_next(rows, offset, limit)}

    def observations_prepare(self, ctx, args, options, uow):
        ctx = applier(self.app, ctx, uow)
        run = self.own_run(ctx, uow, args['run_id'], EXTRACTION)
        builder = self.builder(ctx, 'experience_observations_submit', args, 'File observations')
        problems, created, unknown_class = [], {}, False
        for number, item in enumerate(args['observations'], 1):
            found = self.class_named(uow, item['class'])
            if found is None:
                unknown_class = True
                problems.append(f'Observation {number}: no class has the slug "{item["class"].strip()}".')
                continue
            if ('cluster_id' in item) == ('new_cluster' in item):
                problems.append(f'Observation {number} names either cluster_id or new_cluster, exactly one of them.')
                continue
            if item.get('occurred_at'):
                try:
                    datetime.fromisoformat(item['occurred_at'].replace('Z', '+00:00'))
                except ValueError:
                    problems.append(f'Observation {number}: occurred_at is not an ISO-8601 date or time.')
                    continue
            if 'cluster_id' in item:
                cluster = item['cluster_id']
                if uow.repository(CLUSTERS).get(cluster) is None:
                    problems.append(f'Observation {number}: no cluster has the id {cluster}.')
                    continue
            else:
                label = _squeeze(item['new_cluster']['label'])
                key = fold(label)
                same = uow.connection.execute(f'SELECT id FROM {CLUSTERS} WHERE lower(label)=lower(?)', (label,)).fetchone()
                cluster = same['id'] if same else created.get(key)
                if cluster is None:
                    cluster = created[key] = new_id()
                    builder.record(CLUSTERS, cluster, None, {
                        'id': cluster, 'label': label, 'description': item['new_cluster'].get('description', '').strip(),
                        'run_id': run['id'], 'created_by': ctx.principal_id, 'created_at': builder.at}, label=label)
            identity = new_id()
            builder.record(OBSERVATIONS, identity, None, {
                'id': identity, 'run_id': run['id'], 'cluster_id': cluster, 'kind': item['kind'],
                'subject': _squeeze(item['subject']), 'text': item['text'].strip(), 'evidence_json': item['evidence'],
                'occurred_at': item.get('occurred_at'), 'created_by': ctx.principal_id, 'created_at': builder.at,
                'class_id': found['id'], 'events_json': item['events']}, label=item['subject'])
        if unknown_class:
            problems.append(self.class_choices(uow, ctx))
        _refuse('Nothing was filed. ', problems)
        return builder.build()

    def observations_apply(self, ctx, plan, uow):
        ctx = applier(self.app, ctx, uow)
        self.own_run(ctx, uow, plain(plan.arguments)['run_id'], EXTRACTION)
        rows = apply_records(ctx, plan, uow)
        made = [(change.resource.resource_type, row) for change, row in zip(plan.changes, rows)]
        filed = [row for kind, row in made if kind == OBSERVATIONS]
        clusters = {}
        for identity in dict.fromkeys(row['cluster_id'] for row in filed):
            found = self._cluster(uow, identity)
            clusters[identity] = {name: found[name] for name in ('id', 'label', 'observations')}
        return {'filed': len(filed),
                'observations': [{'id': row['id'], 'subject': row['subject'], 'class': self.class_slug(uow, row['class_id']),
                                  'cluster': clusters[row['cluster_id']]} for row in filed],
                'new_clusters': [{'id': row['id'], 'label': row['label']} for kind, row in made if kind == CLUSTERS]}

    @staticmethod
    def agents_cluster(uow):
        found = uow.connection.execute(
            f'SELECT id FROM {CLUSTERS} WHERE id=? OR lower(label)=lower(?) ORDER BY id=? DESC LIMIT 1',
            (AGENTS_CLUSTER, AGENTS_CLUSTER_LABEL, AGENTS_CLUSTER)).fetchone()
        return found['id'] if found else None

    def file_prepare(self, ctx, args, options, uow):
        raise DomainError('operation_unavailable', RETIRED_FILE)

    def retire_checks(self, uow):
        rows = uow.connection.execute(
            "SELECT id, review_project_id FROM signoffs WHERE operation_name=? "
            "AND state='pending' AND superseded_by_id IS NULL", (RULE_CHECK,)).fetchall()
        for row in rows:
            signoff = uow.repository('signoffs', project_id=row['review_project_id']).get(row['id'], required=True)
            self.runtime.signoffs._update(signoff, {'state': 'cancelled'}, uow)
        return [row['id'] for row in rows]

    @staticmethod
    def links_of(uow, proposal_id):
        found = {'observation': [], 'cluster': []}
        for row in uow.connection.execute(f'SELECT target_type, target_id FROM {LINKS} WHERE proposal_id=? ORDER BY target_type, target_id',
                                          (proposal_id,)):
            found[row['target_type']].append(row['target_id'])
        return found

    @staticmethod
    def check_links(uow, observations, clusters):
        problems = [f'No observation has the id {identity}.' for identity in observations
                    if uow.repository(OBSERVATIONS).get(identity) is None]
        problems += [f'No cluster has the id {identity}.' for identity in clusters if uow.repository(CLUSTERS).get(identity) is None]
        if Experience.agents_cluster(uow) in clusters:
            problems.append(f'The cluster "{AGENTS_CLUSTER_LABEL}" holds what agents filed themselves and states no one problem: '
                            'name the observations in it that this proposal addresses, not the cluster.')
        if not observations and not clusters:
            problems.append('A delta proposal names at least one observation or cluster it addresses.')
        _refuse('The proposal was not filed. ', problems)

    def known_plugins(self, uow):
        return {row['artifact_id'] for row in uow.connection.execute("SELECT artifact_id FROM artifacts WHERE kind='plugin'")}

    def known_extensions(self, uow):
        found = set(getattr(getattr(self.runtime, 'selection', None), 'ids', ()) or ())
        registry = getattr(self.runtime, 'extension_registry', None)
        if registry is not None:
            found |= {item.id for item in registry.list(connection=uow.connection) if item.folder is not None}
        return found

    def check_target(self, uow, kind, name):
        problem = None
        if kind not in TARGET_KINDS:
            problem = 'A delta proposal names where its change lands: target_kind is core, plugin or extension.'
        elif kind == CORE:
            if name is not None:
                problem = ('The target core is Qorqbot itself and takes no target_name: leave target_name out. A change in '
                           'a plugin or an extension is a proposal of its own.')
        elif name is None:
            problem = f'The target {kind} needs target_name, the id of the {kind}.'
        else:
            extensions = self.known_extensions(uow)
            # An extension's own plugin part is listed with the plugins; it belongs to the extension, so it is not a plugin.
            plugins = self.known_plugins(uow) - extensions
            known, other = (plugins, extensions) if kind == PLUGIN else (extensions, plugins)
            if name not in known:
                listed = (f'The {kind}s of this installation: {", ".join(sorted(known))}.' if known
                          else f'This installation has no {kind}s.')
                elsewhere = ''
                if name in other:
                    wrong, right = ('an extension', EXTENSION) if kind == PLUGIN else ('a plugin', PLUGIN)
                    elsewhere = f' "{name}" is {wrong}: use target_kind {right}.'
                problem = f'No {kind} has the id "{name}". {listed}{elsewhere}'
        _refuse('The proposal was not filed. ', [problem] if problem else [])

    def request_of(self, uow, proposal):
        return uow.repository('signoffs', project_id=None).get(proposal['signoff_id']) if proposal['signoff_id'] else None

    def addresses(self, uow, links, budget):
        """Lines for the owner, cut to ``budget`` characters with the number left out."""
        lines = []
        for identity in links['cluster']:
            row = self._cluster(uow, identity)
            lines.append(f'- Cluster "{row["label"]}" ({row["observations"]} observations)')
        for identity in links['observation']:
            row = uow.repository(OBSERVATIONS).get(identity)
            text = _squeeze(row['text'])
            lines.append(f'- Observation on {row["subject"]}: {text if len(text) <= 240 else text[:240] + "…"}')
        kept, used = [], 0
        for line in lines:
            if used + len(line) + 1 > budget - 80:
                kept.append(f'- and {len(lines) - len(kept)} more (the full list is in the proposal)')
                break
            kept.append(line)
            used += len(line) + 1
        return '\n'.join(kept)

    def form(self, uow, proposal, links, note=None):
        head = (f'The Learning Applier proposes this change to the agentic layer (delta proposal {proposal["number"]}). Approve '
                'or reject it here. To ask for a change, write in this request\'s thread instead: the proposal stays waiting, and '
                'the Learning Applier revises it in its next review.')
        if proposal['target_kind'] == 'plugin':
            head += ' Approve without notes to queue this change. Approval with notes requests clarification.'
        # Plain headings: a Signoff's explanation is shown as written, not as Markdown.
        target = _target_label(proposal['target_kind'], proposal['target_name'])
        parts = [*([f'Target: {target}'] if target else []), head, *([f'What changed in this revision\n{note}'] if note else []),
                 f'Problem\n{proposal["problem"]}', f'Proposed change\n{proposal["change"]}', 'Addresses\n']
        text = '\n\n'.join(parts)
        text += self.addresses(uow, links, EXPLANATION_LIMIT - len(text))
        return {'title': f'Delta proposal {proposal["number"]}: {proposal["title"]}'[:200], 'explanation': text[:EXPLANATION_LIMIT],
                'kind': 'request', 'selection_mode': 'single', 'response_policy': 'owner_only', 'selection_required': True,
                'notes_required': False, 'choices': [
                    {'id': 'approve', 'label': 'Approve', 'explanation': 'The delta proposal becomes approved.'},
                    {'id': 'reject', 'label': 'Reject', 'explanation': 'The delta proposal becomes rejected. Say why in the note, if you like.'}]}

    def file_request(self, ctx, proposal, links, uow, note=None):
        return self.owner_question(ctx, f'{REQUEST_PREFIX}{proposal["id"]}:{proposal["requests"] + 1}',
                                   self.form(uow, proposal, links, note), uow)

    def owner_question(self, ctx, request_key, form, uow):
        """The caller's own ``signoffs_input_create`` inside this transaction, with the engine's authorization, policy binding
        and validation; returns the Signoff's id."""
        descriptor = self.app.registry.get('signoffs_input_create')
        arguments = self.app.registry.bind_arguments('signoffs_input_create', {
            'scope': 'global', 'request_key': request_key, 'form': form, 'attention': {'notify': True}})
        self.app.authorize(ctx, descriptor, (), uow, namespace='global')
        plan = descriptor.prepare(ctx, arguments, InvocationOptions(), uow)
        decisions = self.app._decisions(ctx, descriptor, plan.expected_targets, plan.changes, uow, namespace=plan.target_namespace)
        if any(decision.mode == 'signoff' for decision in decisions.values()):
            raise DomainError('operation_unavailable', 'The caller cannot create the owner approval request')
        plan = replace(plan, policy_binding=self.app._binding(ctx, decisions), review_project_id=None,
                       review_scope=self.app._review_scope(ctx, plan), encoding_version=2, proposer_agent_id=ctx.agent_id,
                       initiated_by_principal_id=ctx.initiated_by_principal_id)
        return self.app.apply_prepared(ctx, plan, uow).data['signoff']['id']

    def proposal_prepare(self, ctx, args, options, uow):
        ctx = applier(self.app, ctx, uow)
        run = self.own_run(ctx, uow, args['run_id'], REVIEW)
        self.check_links(uow, args.get('observation_ids', []), args.get('cluster_ids', []))
        self.check_target(uow, args['target_kind'], args.get('target_name'))
        if args.get('replaces_id'):
            replaced = uow.repository(PROPOSALS).get(args['replaces_id'])
            if replaced is None:
                raise DomainError('validation_error', 'replaces_id names no delta proposal')
            if replaced['state'] == WAITING:
                raise DomainError('validation_error', 'That proposal is still waiting for approval: revise it with '
                                                      'agentic_delta_proposal_revise instead of replacing it')
        builder = self.builder(ctx, 'agentic_delta_proposal_submit', args, 'File an agentic layer delta proposal')
        identity = new_id()
        number = _value(uow, f'SELECT COALESCE(MAX(number),0)+1 FROM {PROPOSALS}')
        builder.record(PROPOSALS, identity, None, {
            'id': identity, 'number': number, 'run_id': run['id'], 'replaces_id': args.get('replaces_id'),
            'title': _squeeze(args['title']), 'problem': args['problem'].strip(), 'change': args['change'].strip(),
            'target_kind': args['target_kind'], 'target_name': args.get('target_name'),
            'state': WAITING, 'signoff_id': None, 'requests': 0, 'decided_at': None, 'decided_by': None,
            'created_by': ctx.principal_id, 'created_at': builder.at, 'updated_at': builder.at},
            label=f'Delta proposal {number}')
        return builder.build()

    def proposal_apply(self, ctx, plan, uow):
        ctx = applier(self.app, ctx, uow)
        args = plain(plan.arguments)
        self.own_run(ctx, uow, args['run_id'], REVIEW)
        links = {'observation': args.get('observation_ids', []), 'cluster': args.get('cluster_ids', [])}
        self.check_links(uow, links['observation'], links['cluster'])
        proposal = apply_records(ctx, plan, uow)[0]
        self.write_links(uow, proposal['id'], links)
        proposal = self.issue(ctx, proposal, links, uow)
        return {'proposal': self.proposal_view(uow, proposal, detail=True)}

    @staticmethod
    def write_links(uow, proposal_id, links):
        repository = uow.repository(LINKS)
        for kind, identities in links.items():
            for identity in identities:
                repository.insert({'proposal_id': proposal_id, 'target_type': kind, 'target_id': identity})

    def issue(self, ctx, proposal, links, uow, note=None):
        signoff = self.file_request(ctx, proposal, links, uow, note)
        return uow.repository(PROPOSALS).update(proposal['id'], {'signoff_id': signoff, 'requests': proposal['requests'] + 1})

    def revise_prepare(self, ctx, args, options, uow):
        ctx = applier(self.app, ctx, uow)
        proposal = uow.repository(PROPOSALS).get(args['proposal_id'])
        if proposal is None:
            raise DomainError('not_found', 'No delta proposal has this id')
        if proposal['state'] != WAITING:
            raise DomainError('invalid_transition', f'This proposal is {proposal["state"]}: only one waiting for approval is '
                                                    'revised. File a new proposal that names it as replaces_id.')
        links = self.links_of(uow, proposal['id'])
        wanted = {'observation': args.get('observation_ids', links['observation']), 'cluster': args.get('cluster_ids', links['cluster'])}
        self.check_links(uow, wanted['observation'], wanted['cluster'])
        # Naming the kind names the whole target; naming only the name keeps the kind the proposal has.
        kind = args['target_kind'] if 'target_kind' in args else proposal['target_kind']
        name = args.get('target_name') if 'target_kind' in args else args.get('target_name', proposal['target_name'])
        self.check_target(uow, kind, name)
        given = {'title': _squeeze(args['title']) if 'title' in args else None,
                 'problem': args.get('problem', '').strip() or None, 'change': args.get('change', '').strip() or None}
        changes = {key: value for key, value in given.items() if value is not None and value != proposal[key]}
        changes.update({key: value for key, value in (('target_kind', kind), ('target_name', name)) if value != proposal[key]})
        same_links = all(sorted(wanted[kind]) == links[kind] for kind in links)
        request = self.request_of(uow, proposal)
        if not changes and same_links and request is not None and request['state'] == 'pending':
            raise DomainError('validation_error', 'Nothing changes, and the approval request is still open')
        builder = self.builder(ctx, 'agentic_delta_proposal_revise', args, 'Revise an agentic layer delta proposal')
        builder.record(PROPOSALS, proposal['id'], proposal, {**changes, 'updated_at': builder.at},
                       label=f'Delta proposal {proposal["number"]}')
        return builder.build()

    def revise_apply(self, ctx, plan, uow):
        ctx = applier(self.app, ctx, uow)
        args = plain(plan.arguments)
        before = uow.repository(PROPOSALS).get(args['proposal_id'])
        if before is None or before['state'] != WAITING:
            raise DomainError('invalid_transition', 'This proposal was decided meanwhile and is not revised')
        proposal = apply_records(ctx, plan, uow)[0]
        links = self.links_of(uow, proposal['id'])
        wanted = {'observation': sorted(args.get('observation_ids', links['observation'])),
                  'cluster': sorted(args.get('cluster_ids', links['cluster']))}
        self.check_links(uow, wanted['observation'], wanted['cluster'])
        if wanted != links:
            uow.connection.execute(f'DELETE FROM {LINKS} WHERE proposal_id=?', (proposal['id'],))
            self.write_links(uow, proposal['id'], wanted)
        request = self.request_of(uow, proposal)
        if request is not None and request['state'] == 'pending' and not request['superseded_by_id']:
            self.runtime.signoffs._update(request, {'state': 'cancelled'}, uow)
        proposal = self.issue(ctx, proposal, wanted, uow, args.get('note'))
        return {'proposal': self.proposal_view(uow, proposal, detail=True)}

    def signoff_updated(self, before, after, uow):
        """Runs inside every Signoff status update and never raises: the owner's decision is never refused because of this
        record, and ``settle`` makes up for a miss."""
        if (after.get('category') != 'input_request' or after.get('state') != 'answered'
                or not str(after.get('request_key') or '').startswith(REQUEST_PREFIX)):
            return
        try:
            self.settle(uow, signoff_id=after['id'])
        except Exception:
            LOG.warning('A delta proposal did not follow the decision on Signoff %s', after.get('id'), exc_info=True)

    def settle(self, uow, *, signoff_id=None):
        where, params = ('AND p.signoff_id=?', (signoff_id,)) if signoff_id else ('', ())
        rows = uow.connection.execute(
            f"SELECT p.id, p.signoff_id, p.target_kind FROM {PROPOSALS} p JOIN signoffs s ON s.id=p.signoff_id "
            f"WHERE p.state='{WAITING}' AND s.state='answered' {where}", params).fetchall()
        changed = []
        for row in rows:
            decision = (uow.repository('signoffs', project_id=None).get(row['signoff_id']) or {}).get('decision_json') or {}
            state = {('approve',): APPROVED, ('reject',): REJECTED}.get(tuple(decision.get('selected_choices') or ()))
            if state is None or (state == APPROVED and row['target_kind'] == 'plugin' and decision.get('message_id')):
                continue  # Conditional plugin approvals stay open for clarification and revision.
            now = timestamp(self.clock)
            uow.repository(PROPOSALS).update(row['id'], {'state': state, 'decided_at': decision.get('at') or now,
                                                         'decided_by': decision.get('by'), 'updated_at': now})
            changed.append(row['id'])
        if signoff_id is None:
            self.instructions.settle(uow)
        return changed

    def proposal_view(self, uow, row, *, detail=False):
        request = self.request_of(uow, row)
        open_request = bool(request and request['state'] == 'pending' and not request['superseded_by_id'])
        links = self.links_of(uow, row['id'])
        view = {name: row[name] for name in ('id', 'number', 'title', 'state', 'created_at', 'updated_at', 'decided_at',
                                             'replaces_id', 'run_id', 'target_kind', 'target_name')}
        view.update(
            implementation=instructions.progress(uow, row),
            addresses={'observations': len(links['observation']), 'clusters': len(links['cluster'])},
            approval_request={'signoff_id': row['signoff_id'], 'state': request['state'] if request else None,
                              'open': open_request, 'requests_filed': row['requests']},
            # Waiting with no open request: the owner answered in words, or the request was withdrawn.
            needs_revision=row['state'] == WAITING and not open_request)
        if not detail:
            return view
        repository = uow.repository(OBSERVATIONS)
        observations = [repository.get(identity) for identity in links['observation']]
        clusters = [self._cluster(uow, identity) for identity in links['cluster']]
        view.update(problem=row['problem'], change=row['change'],
                    observations=[self.observation_view(uow, found) for found in observations if found],
                    clusters=[found for found in clusters if found], owner=self.owner_words(uow, row))
        return view

    @staticmethod
    def owner_words(uow, proposal):
        found = []
        for signoff in uow.connection.execute(
                "SELECT id FROM signoffs WHERE proposer_principal_id=? AND request_key LIKE ? ORDER BY created_at, id",
                (proposal['created_by'], f'{REQUEST_PREFIX}{proposal["id"]}:%')).fetchall():
            row = uow.repository('signoffs', project_id=None).get(signoff['id'])
            decision = row['decision_json'] or {}
            notes = _rows(uow, "SELECT n.id, n.body, n.created_at, (SELECT display_name FROM principals WHERE id=n.created_by) "
                               "AS by FROM signoff_notes n WHERE n.signoff_id=? ORDER BY n.created_at, n.id", (row['id'],))
            thread = _rows(uow, "SELECT m.author_role AS by, m.body, m.created_at FROM owner_conversation_messages m "
                                "JOIN owner_conversations c ON c.id=m.conversation_id WHERE c.source_type='signoff' "
                                "AND c.source_id=? AND c.peer_agent_id IS NULL ORDER BY m.sequence", (row['id'],))
            note = next((note['body'] for note in notes if note['id'] == decision.get('message_id')), None)
            found.append({'signoff_id': row['id'], 'state': row['state'], 'filed_at': row['created_at'],
                          'decision': ({'choices': decision.get('selected_choices') or [], 'at': decision.get('at'),
                                        'note': note} if decision else None),
                          'notes': notes, 'thread': thread})
        return found

    def proposals_list(self, ctx, args, options, uow):
        reader(self.app, ctx, uow)
        limit, offset = _page(args, 50)
        where, params = ('WHERE state=?', [args['state']]) if args.get('state') else ('', [])
        rows = uow.connection.execute(f'SELECT id FROM {PROPOSALS} {where} ORDER BY number DESC LIMIT ? OFFSET ?',
                                      [*params, limit + 1, offset]).fetchall()
        counts = dict.fromkeys(PROPOSAL_STATES, 0)
        counts.update({row['state']: row['n'] for row in uow.connection.execute(
            f'SELECT state, COUNT(*) AS n FROM {PROPOSALS} GROUP BY state')})
        repository = uow.repository(PROPOSALS)
        return {'proposals': [self.proposal_view(uow, repository.get(row['id'])) for row in rows[:limit]], 'counts': counts,
                **_next(rows, offset, limit)}

    def proposal_get(self, ctx, args, options, uow):
        reader(self.app, ctx, uow)
        row = uow.repository(PROPOSALS).get(args['proposal_id'])
        if row is None:
            raise DomainError('not_found', 'No delta proposal has this id')
        return {'proposal': self.proposal_view(uow, row, detail=True)}

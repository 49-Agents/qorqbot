"""Text of a Todo board reminder: a fixed instruction followed by a bounded snapshot rendered as labelled data.

The snapshot is built by ``AttentionRuntime`` from authorized, lifecycle-only reads. This module only bounds and
formats it. Values from records are JSON-quoted on one line, and every list and string has a fixed limit.
"""

import json

TITLE, WORKER_NAME, WORKERS, CANDIDATES = 120, 30, 3, 5
AVAILABLE, STALLED = 12, 10


def clip(value, limit):
    value = '' if value is None else str(value)
    return value if len(value) <= limit else value[:limit - 1] + '…'


def quote(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def describe(ref, task, projection):
    """Scoped identity, title, status and workers of one Task."""
    shown = [{'id': worker['id'], 'name': clip(worker.get('name') or worker.get('display_name'), WORKER_NAME),
              **({'ended': True} if worker.get('ended') else {})}
             for worker in projection['workers'][:WORKERS]]
    return {'id': ref['id'], 'project_id': ref['project_id'], 'title': clip(task['title'], TITLE),
            'status': task['status'], 'workers': shown, 'workers_omitted': len(projection['worker_ids']) - len(shown),
            'user_needed': bool(projection['user_needed'])}


def listed(task):
    """One delegated Task of the team data, with its title and worker names bounded."""
    return {**task, 'title': clip(task['title'], TITLE), 'workers': [clip(name, WORKER_NAME) for name in task['workers'][:WORKERS]]}


def render(kind, snapshot, *, instructions):
    """Render one board reminder and its bounded candidate list."""
    team = snapshot.get('team') if snapshot is not None else None
    lead = instructions.render('attention-oversight') if team is not None else instructions.render('attention-board')
    if snapshot is None:
        return lead + instructions.render('attention-unavailable')
    lines = [lead, '', instructions.render('attention-data')]
    if team is not None:
        lines.append(instructions.render('attention-team-available')
                     + (quote([clip(name, WORKER_NAME) for name in team['available'][:AVAILABLE]]) if team['available'] else 'none')
                     + ('; more exist' if len(team['available']) > AVAILABLE else ''))
        lines.append(instructions.render('attention-team-stalled', COUNT=str(STALLED), MINUTES='10')
                     + ('' if team['stalled'] else ' none'))
        lines.extend('- ' + quote(listed(task)) for task in team['stalled'][:STALLED])
        if team['stalled_count'] > len(team['stalled'][:STALLED]):
            lines.append('- more stalled Tasks exist')
        held = team.get('blocked') or []
        lines.append(instructions.render('attention-team-blocked', COUNT=str(STALLED)) + ('' if held else ' none'))
        lines.extend('- ' + quote(listed(task)) for task in held[:STALLED])
        if team.get('blocked_count', 0) > len(held[:STALLED]):
            lines.append('- more blocked Tasks exist')
    if snapshot['candidates'] is None:
        lines.append('Other board candidates: unavailable')
    else:
        header = instructions.render('attention-handover' if team is not None else 'attention-candidates', COUNT='10' if kind.startswith('board_') else str(CANDIDATES))
        if not snapshot['candidates']:
            header += instructions.render('attention-empty')
        lines.append(header)
        lines.extend('- ' + quote(candidate) for candidate in snapshot['candidates'])
        if snapshot.get('parked'):
            lines.append('Parked with nothing set to bring it back (set a snooze, a due time or a dependency, or resume it):')
            lines.extend('- ' + quote(task) for task in snapshot['parked'])
        if snapshot.get('board_more'):
            lines.append('- and %d more' % snapshot['board_more'])
        elif snapshot.get('more'):
            lines.append('- more candidates exist')
    lines.append(instructions.render('attention-more'))
    return '\n'.join(lines)

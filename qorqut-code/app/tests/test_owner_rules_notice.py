"""Owner rule notices follow the skills delivered to each conversation."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut.agentic import skill_rules
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.bootstrap.activity_hook import skill_gate_record_path
from qorqut.bootstrap.claude_session import run
from qorqut.catalog.packages import content_hash
from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS, from_catalog, render_skills_from_files
from qorqut_operations.contracts import Principal

from test_extension_runtime import REPOSITORY, _commit, remove_tree, stop_runtime

CALENDAR = 'qorqut-role-calendar'
OWNER_INPUT = 'qorqut-role-owner-input'
MAIL = 'qorqut-role-mail'
EXTENSION = 'qorqut-plugin-video_studio.v2'
CHANGED = "The owner's preferences changed."
KEY = 'role/imported-role-skills/owner-input'
BLOCK = '## Complete preferences for '
# Two made-up preference lines.
LINES = '- Answer in one short line.\n- Write dates as day and month.'


def rule(body):
    return content_hash(body.encode())


def skill_text(name):
    """A skill with a preferences heading of its own, which a split on the heading would trip over."""
    return f'---\nname: {name}\ndescription: Test.\n---\n# {name}\n\n## Owner preferences\nOwn section.\n\nSteps.\n'


def block(preferences, name=OWNER_INPUT, key=KEY):
    return (f'{BLOCK}{name}\nFrom user-preferences/scoped/skills/{key}.md\n'
            "Replace this skill's earlier preferences. Keep every required step, permission and Signoff in the skill. "
            f'If a preference conflicts with a step, ask the owner.\n\n{preferences}\n\nEnd of preferences for {name}.')


class BrokenOnce(io.StringIO):
    """A stream whose first write fails, as an unconfirmed hook output does."""

    def __init__(self):
        super().__init__()
        self.failed = False

    def write(self, text):
        if not self.failed:
            self.failed = True
            raise OSError('Cannot confirm the hook output')
        return super().write(text)


class OwnerRulesNoticeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / '.qorqut/registration.json'
        self.path.parent.mkdir()
        source = Path(__file__).resolve().parents[3] / 'qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/runtime-instructions'
        instructions = from_catalog(lambda name: (source / name).read_text(encoding='utf-8'))
        self.path.with_name('runtime-instructions.json').write_bytes(instructions.bytes())
        self.registration = {'registration_id': 'reg', 'workspace': str(self.root)}
        self.response = {'ready': True, 'effective_config_id': 'config', 'mandatory_context': {'rendered': 'Context.'},
                         'owner_rules': {}}
        for target, value in (('qorqut.bootstrap.claude_session.load_registration', self.registration),
                              ('qorqut.bootstrap.native_binding.attest', None),
                              ('qorqut.bootstrap.handoff.request', None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def deliver(self, event, session='one', runtime='claude-code', source='startup', *, stream=None):
        output = io.StringIO() if stream is None else stream
        client = SimpleNamespace(post=lambda *args: self.response)
        hook = {'hook_event_name': event, 'session_id': session, 'source': source}
        with mock.patch('qorqut.bootstrap.claude_session.snapshot_transcript'):
            run(hook, self.path, runtime=runtime, stream=output, diagnostics=io.StringIO(), client_factory=lambda _: client)
        return json.loads(output.getvalue()).get('hookSpecificOutput', {}).get('additionalContext', '')

    def record_path(self, session='one'):
        return self.root / '.qorqut/owner-rules' / (hashlib.sha256(session.encode()).hexdigest() + '.json')

    def seed_record(self, session, value):
        path = self.record_path(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def seed_gate(self, session, value):
        path = skill_gate_record_path(self.root, session)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def start_file(self, text):
        (self.root / 'AGENTS.md').write_text(
            f'## User Preferences\n[source=user-preferences/preferences; revision=r; hash={rule(text)}]\n{text}\n')

    def preferences(self, text):
        self.response['preferences'] = {'hash': rule(text), **({'text': text} if len(text) <= 3000 else {})}

    def test_a_running_conversation_gets_changed_preferences_once(self):
        whole = CHANGED + ' They now read:\n\n'
        for runtime in ('codex', 'claude-code'):
            with self.subTest(runtime):
                self.start_file('Old.')
                self.preferences('Old.')
                self.assertNotIn(CHANGED, self.deliver('SessionStart', runtime, runtime))
                self.assertNotIn(CHANGED, self.deliver('UserPromptSubmit', runtime, runtime))
                self.preferences('New.')
                self.assertIn(whole + 'New.', self.deliver('UserPromptSubmit', runtime, runtime))
                self.assertNotIn(CHANGED, self.deliver('UserPromptSubmit', runtime, runtime))
                # The start file is written again while the conversation runs: it still holds only what it was told.
                self.start_file('Later.')
                self.preferences('Later.')
                self.assertIn(whole + 'Later.', self.deliver('UserPromptSubmit', runtime, runtime))

    def test_a_started_or_resumed_conversation_has_the_current_preferences_once(self):
        self.preferences('New.')
        self.start_file('New.')
        for source in ('startup', 'resume', 'clear', 'compact', 'fork'):
            self.assertNotIn(CHANGED, self.deliver('SessionStart', source, source=source))
            self.assertNotIn(CHANGED, self.deliver('UserPromptSubmit', source))
        self.start_file('Old.')  # not written again yet
        self.assertEqual(self.deliver('SessionStart', 'stale').count('New.'), 1)
        self.assertNotIn(CHANGED, self.deliver('UserPromptSubmit', 'stale'))
        self.assertNotIn(CHANGED, self.deliver('SessionStart', 'stale', source='resume'))
        # A compaction loads the old start file again without what a hook had said.
        self.assertIn('New.', self.deliver('SessionStart', 'stale', source='compact'))
        self.assertIn('New.', self.deliver('SessionStart', 'never-told', source='resume'))

    def test_after_a_compaction_codex_gets_the_preferences_again_and_claude_code_reads_its_start_file(self):
        self.start_file('Old.')
        self.preferences('Old.')
        for runtime in ('codex', 'claude-code'):
            self.deliver('SessionStart', runtime, runtime)
        self.start_file('New.')
        self.preferences('New.')
        self.assertIn(CHANGED + ' They now read:\n\nNew.', self.deliver('SessionStart', 'codex', 'codex', 'compact'))
        self.assertNotIn(CHANGED, self.deliver('SessionStart', 'claude-code', 'claude-code', 'compact'))

    def test_long_preferences_are_named_and_an_undelivered_change_is_retried(self):
        self.start_file('Old.')
        self.preferences('Old.')
        self.deliver('SessionStart')
        self.preferences('x' * 3001)
        self.deliver('UserPromptSubmit', stream=BrokenOnce())
        output = self.deliver('UserPromptSubmit')
        self.assertIn(CHANGED + ' Read them before acting: send {"operation":"catalog.read_entry",'
                      '"arguments":{"ref":"user-preferences/preferences"}} on stdin to ', output)
        self.assertIn(str(self.root / '.qorqut/agentic'), output)
        self.assertNotIn('xxx', output)
        self.assertNotIn(CHANGED, self.deliver('UserPromptSubmit'))
        # Without room even for the line at a compaction, the next prompt tells it.
        self.preferences('y' * 3001)
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', 20):
            self.assertNotIn(CHANGED, self.deliver('SessionStart', source='compact'))
        self.assertIn(CHANGED, self.deliver('UserPromptSubmit'))

    def test_resolver_reports_projected_names_and_hashes_for_each_event(self):
        calendar, reminders = rule('calendar rule'), rule('reminders rule')
        data = {'preparation': {'ready': True}, 'context_refresh_required': False, 'tools': [],
                'agentic_catalog_revision': 'r', 'mandatory_context': {'rendered': 'Context.'},
                'skills': [{'name': 'qorqut-role-reminders', 'owner_rules': {'key': 'role/a/reminders', 'hash': reminders}},
                           {'name': 'qorqut-role-calendar', 'owner_rules': {'key': 'role/a/calendar', 'hash': calendar}},
                           {'name': 'qorqut-role-plain'}]}
        config = SimpleNamespace(effective_config_id='config', to_dict=lambda: data)
        resolver = SimpleNamespace(resolve_agent_config=lambda *a, **k: config, database=None)
        with (mock.patch('qorqut.bootstrap.skill_refresh.refresh', return_value=False),
              mock.patch('qorqut.bootstrap.tool_permissions.refresh', return_value=False),
              mock.patch('qorqut.native_chat.compaction.resume_cut_note', return_value=None),
              mock.patch('qorqut.agents.resolver.start_briefing', return_value={})):
            for runtime in ('codex', 'claude-code'):
                for event in ('startup', 'resume', 'clear', 'compact', 'fork', 'prompt'):
                    # Codex needs an explicit runtime preparation status.
                    data['preparation']['runtimes'] = {runtime: {'ready': True}}
                    result = AgentConfigResolver._bootstrap(resolver, Principal('11111111-1111-4111-8111-111111111111', 'agent'), registration_id='reg',
                        session_id='one', event=event, last_effective_config_id='config', runtime=runtime)
                    self.assertEqual(result['owner_rules'], {'qorqut-role-calendar': calendar, 'qorqut-role-reminders': reminders})
                    self.assertNotIn('owner_rules_start', result)
            data['skills'] = []
            result = AgentConfigResolver._bootstrap(resolver, Principal('11111111-1111-4111-8111-111111111111', 'agent'), registration_id='reg',
                session_id='one', event='startup', last_effective_config_id='config', runtime='claude-code')
            self.assertNotIn('owner_rules_start', result)

    def test_fresh_start_delivers_current_rules_in_both_runtimes(self):
        calendar, input_rule = rule('calendar'), rule('owner input')
        for runtime in ('codex', 'claude-code'):
            for source in ('startup', 'resume', 'clear', 'compact', 'fork'):
                session = runtime + source
                self.response['owner_rules'] = {CALENDAR: calendar, OWNER_INPUT: input_rule}
                start = self.deliver('SessionStart', session, runtime, source)
                self.assertIn('Preferences apply in these skills: qorqut-role-owner-input, qorqut-role-calendar. '
                              'Open the skill before working in its area.', start)
                prompt = self.deliver('UserPromptSubmit', session, runtime)
                self.assertNotIn('Preferences changed', prompt)
                self.assertEqual(json.loads(self.record_path(session).read_text()),
                                 {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
                self.assertFalse(skill_gate_record_path(self.root, session).exists())

    def test_resume_and_compact_start_deliver_the_change_and_reset_changed_gate_entries(self):
        calendar, changed, input_rule = rule('calendar'), rule('changed calendar'), rule('owner input')
        for runtime in ('codex', 'claude-code'):
            for source in ('resume', 'compact'):
                with self.subTest(runtime=runtime, source=source):
                    session = runtime + '-' + source
                    self.response['owner_rules'] = {CALENDAR: calendar, OWNER_INPUT: input_rule}
                    self.assertIn('Preferences apply in these skills: qorqut-role-owner-input, qorqut-role-calendar.',
                                  self.deliver('SessionStart', session, runtime, 'startup'))
                    self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', session, runtime))
                    # The skill is read and has a released refusal; a control skill is also read and refused.
                    gate = skill_gate_record_path(self.root, session)
                    self.assertFalse(gate.exists())
                    if runtime == 'claude-code':
                        self.seed_gate(session, {'read': [CALENDAR, MAIL], 'other': 1,
                                                 'refusals': {CALENDAR: {'released_at': 1, 'rounds': 2},
                                                              MAIL: {'rounds': 1}}})
                    # An edit to calendar only names calendar and clears only its gate entries.
                    self.response['owner_rules'] = {CALENDAR: changed, OWNER_INPUT: input_rule}
                    start = self.deliver('SessionStart', session, runtime, source)
                    self.assertIn('Preferences changed in: qorqut-role-calendar. '
                                  'Open that skill again before acting in its area.', start)
                    self.assertNotIn('qorqut-role-owner-input', start)
                    if runtime == 'claude-code':
                        self.assertEqual(json.loads(gate.read_text()),
                                         {'read': [MAIL], 'other': 1, 'refusals': {MAIL: {'rounds': 1}}})
                    else:
                        self.assertFalse(gate.exists())
                    # Start plus the next prompt delivered the whole change; the unchanged prompt stays quiet.
                    self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', session, runtime))
                    self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', session, runtime))
                    self.assertEqual(json.loads(self.record_path(session).read_text()),
                                     {'rules': {CALENDAR: changed, OWNER_INPUT: input_rule}})
                    # Removing calendar before the other start names only calendar; owner-input still survives.
                    if runtime == 'claude-code':
                        self.seed_gate(session, {'read': [CALENDAR, MAIL], 'other': 1,
                                                 'refusals': {CALENDAR: {'released_at': 2},
                                                              MAIL: {'rounds': 1}}})
                    self.response['owner_rules'] = {OWNER_INPUT: input_rule}
                    other = 'compact' if source == 'resume' else 'resume'
                    start = self.deliver('SessionStart', session, runtime, other)
                    self.assertIn('Preferences changed in: qorqut-role-calendar.', start)
                    self.assertNotIn('qorqut-role-owner-input', start)
                    self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', session, runtime))
                    if runtime == 'claude-code':
                        self.assertEqual(json.loads(gate.read_text()),
                                         {'read': [MAIL], 'other': 1, 'refusals': {MAIL: {'rounds': 1}}})
                    self.assertEqual(json.loads(self.record_path(session).read_text()),
                                     {'rules': {OWNER_INPUT: input_rule}})

    def test_the_first_rule_before_a_resume_resets_the_earlier_read(self):
        for source in ('resume', 'compact'):
            with self.subTest(source):
                self.response['owner_rules'] = {}
                self.assertNotIn('Preferences ', self.deliver('SessionStart', source, 'claude-code', 'startup'))
                self.assertFalse(self.record_path(source).exists())
                gate = self.seed_gate(source, {'read': [CALENDAR, MAIL], 'refusals': {CALENDAR: {'released_at': 1}}})
                self.response['owner_rules'] = {CALENDAR: rule('calendar')}
                self.assertIn('Preferences apply in these skills: qorqut-role-calendar.',
                              self.deliver('SessionStart', source, 'claude-code', source))
                self.assertEqual(json.loads(gate.read_text()), {'read': [MAIL], 'refusals': {}})
                self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', source, 'claude-code'))

    def test_a_start_with_room_for_no_name_leaves_the_rules_for_the_prompt(self):
        from qorqut.bootstrap.owner_rules import notice
        shortest = len(notice([OWNER_INPUT], start=True))
        self.assertEqual(notice([OWNER_INPUT], start=True, limit=shortest - 1), '')
        self.assertEqual(notice([OWNER_INPUT, CALENDAR], start=True, limit=shortest - 1), '')

    def test_a_start_without_room_leaves_the_change_for_the_prompt(self):
        calendar, changed, input_rule = rule('calendar'), rule('changed calendar'), rule('owner input')
        self.response['owner_rules'] = {CALENDAR: calendar, OWNER_INPUT: input_rule}
        self.deliver('SessionStart', 'room', 'claude-code', 'startup')
        gate = self.seed_gate('room', {'read': [CALENDAR, MAIL], 'refusals': {CALENDAR: {'released_at': 1}}})
        self.response['owner_rules'] = {CALENDAR: changed, OWNER_INPUT: input_rule}
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', 20):
            start = self.deliver('SessionStart', 'room', 'claude-code', 'resume')
        self.assertNotIn('Preferences ', start)
        self.assertEqual(json.loads(self.record_path('room').read_text()),
                         {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
        self.assertEqual(json.loads(gate.read_text()), {'read': [CALENDAR, MAIL], 'refusals': {CALENDAR: {'released_at': 1}}})
        # The prompt retries the change and clears the gate entries with it.
        prompt = self.deliver('UserPromptSubmit', 'room', 'claude-code')
        self.assertIn('Preferences changed in: qorqut-role-calendar.', prompt)
        self.assertEqual(json.loads(gate.read_text()), {'read': [MAIL], 'refusals': {}})
        self.assertEqual(json.loads(self.record_path('room').read_text()),
                         {'rules': {CALENDAR: changed, OWNER_INPUT: input_rule}})
        self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', 'room', 'claude-code'))

    def test_failed_output_leaves_the_change_to_retry(self):
        calendar, changed, input_rule = rule('calendar'), rule('changed calendar'), rule('owner input')
        self.response['owner_rules'] = {CALENDAR: calendar, OWNER_INPUT: input_rule}
        self.deliver('SessionStart', 'failed', 'claude-code', 'startup')
        self.response['owner_rules'] = {CALENDAR: changed, OWNER_INPUT: input_rule}
        self.deliver('UserPromptSubmit', 'failed', 'claude-code', stream=BrokenOnce())
        # The failed write saved nothing: the next prompt delivers the change.
        self.assertEqual(json.loads(self.record_path('failed').read_text()),
                         {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
        prompt = self.deliver('UserPromptSubmit', 'failed', 'claude-code')
        self.assertIn('Preferences changed in: qorqut-role-calendar.', prompt)
        self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', 'failed', 'claude-code'))

    def test_a_start_that_only_lists_current_rules_does_not_retire_the_change(self):
        calendar, changed, input_rule = rule('calendar'), rule('changed calendar'), rule('owner input')
        self.seed_record('stale', {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
        self.response['owner_rules'] = {CALENDAR: changed, OWNER_INPUT: input_rule}
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', 20):
            self.assertNotIn('Preferences ', self.deliver('SessionStart', 'stale', 'claude-code', 'resume'))
        # A start whose line does not fit leaves the record as it was; the next prompt still names the change.
        self.assertEqual(json.loads(self.record_path('stale').read_text()),
                         {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
        prompt = self.deliver('UserPromptSubmit', 'stale', 'claude-code')
        self.assertIn('Preferences changed in: qorqut-role-calendar.', prompt)
        self.assertEqual(json.loads(self.record_path('stale').read_text()),
                         {'rules': {CALENDAR: changed, OWNER_INPUT: input_rule}})

    def test_empty_start_and_conversation_isolation_and_gate_reset(self):
        calendar, mail = rule('calendar'), rule('mail')
        self.response['owner_rules'] = {}
        self.assertNotIn('Preferences ', self.deliver('SessionStart'))
        self.response['owner_rules'] = {CALENDAR: calendar}
        self.assertIn('Preferences apply in these skills: qorqut-role-calendar.', self.deliver('SessionStart', 'two'))
        gate = self.seed_gate('one', {'read': [CALENDAR, MAIL], 'refusals': {CALENDAR: {'released_at': 1},
                                                                              MAIL: {'rounds': 1}}, 'other': 1})
        self.assertIn('Preferences changed in: qorqut-role-calendar.', self.deliver('UserPromptSubmit'))
        self.assertEqual(json.loads(gate.read_text()),
                         {'read': [MAIL], 'refusals': {MAIL: {'rounds': 1}}, 'other': 1})
        self.response['owner_rules'] = {CALENDAR: calendar, MAIL: mail}
        self.assertIn('Preferences changed in: qorqut-role-mail.', self.deliver('UserPromptSubmit', 'two'))

    def test_long_lists_are_bounded_and_an_undelivered_line_is_retried(self):
        rules = {f'qorqut-role-skill-{n:03d}': rule(f'body-{n}') for n in range(100)}
        self.response['owner_rules'] = rules
        start = self.deliver('SessionStart')
        line = next(line for line in start.splitlines() if line.startswith('Preferences apply'))
        self.assertLessEqual(len(line), 400)
        self.assertIn('qorqut-role-skill-000', start)
        self.assertIn('more. Open the skill', start)
        self.response['owner_rules'] = {name: rule(f'changed-{n}') for n, name in enumerate(rules)}
        changed = self.deliver('UserPromptSubmit')
        line = next(line for line in changed.splitlines() if line.startswith('Preferences changed'))
        self.assertLessEqual(len(line), 400)
        self.assertIn('more. Open that skill', line)
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', 20):
            self.assertNotIn('Preferences ', self.deliver('SessionStart', 'small'))
        self.assertIn('Preferences changed', self.deliver('UserPromptSubmit', 'small'))

    def test_always_loaded_skills_are_named_before_a_long_list_is_cut(self):
        from qorqut.bootstrap.owner_rules import notice
        from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS
        others = [f'qorqut-plugin-a-long-skill-name-{number:02}' for number in range(40)]
        for start in (True, False):
            line = notice([*others, *ALWAYS_SKILLS], start=start)
            self.assertLessEqual(len(line), 400)
            self.assertIn(' more', line)
            for name in ALWAYS_SKILLS:
                self.assertIn(name, line)

    def test_large_rule_maps_are_recorded_without_repeating_the_notice(self):
        self.response['owner_rules'] = {f'qorqut-role-skill-{n:04d}': content_hash(f'body-{n}'.encode()) for n in range(1000)}
        self.deliver('SessionStart')
        self.assertNotIn('Preferences changed', self.deliver('UserPromptSubmit'))

    def test_no_rules_never_create_a_record_and_unchanged_rules_are_not_rewritten(self):
        calendar = rule('calendar')
        self.response['owner_rules'] = {}
        self.deliver('SessionStart')
        self.deliver('UserPromptSubmit')
        self.assertFalse((self.root / '.qorqut/owner-rules').exists())
        self.response['owner_rules'] = {CALENDAR: calendar}
        self.deliver('UserPromptSubmit')
        with mock.patch('qorqut.bootstrap.activity_hook.write_state', side_effect=AssertionError('unexpected write')):
            self.deliver('UserPromptSubmit')
            self.deliver('SessionStart')
        self.response['owner_rules'] = {}
        self.assertIn('Preferences changed in: qorqut-role-calendar.', self.deliver('UserPromptSubmit'))
        with mock.patch('qorqut.bootstrap.activity_hook.write_state', side_effect=AssertionError('unexpected write')):
            self.deliver('UserPromptSubmit')

    def test_damaged_saved_records_read_as_no_delivery_and_are_rewritten_cleanly(self):
        calendar, input_rule = rule('calendar'), rule('owner input')
        self.response['owner_rules'] = {CALENDAR: calendar, OWNER_INPUT: input_rule}
        invalid = [
            '{not json',
            '['*30000 + '0' + ']'*30000,
            [],
            {'rules': []},
            {'rules': {CALENDAR: calendar}, 'extra': 1},
            {'wrong': {CALENDAR: calendar}},
        ]
        for index, value in enumerate(invalid):
            with self.subTest(value=value):
                session = f'damaged-{index}'
                self.seed_record(session, value)
                output = self.deliver('UserPromptSubmit', session)
                line = next(line for line in output.splitlines() if line.startswith('Preferences changed'))
                self.assertLessEqual(len(line), 400)
                self.assertIn('qorqut-role-owner-input, qorqut-role-calendar', line)
                self.assertEqual(json.loads(self.record_path(session).read_text()),
                                 {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
                self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', session))
        # Unreadable bytes and an oversized record also become a clean record after a delivery.
        for session, data in (('bytes', b'\xff\xfe\x00'), ('oversized', json.dumps(
                {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}}).encode())):
            with self.subTest(session=session):
                path = self.record_path(session)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                if session == 'oversized':
                    with mock.patch('qorqut.bootstrap.owner_rules.RECORD_BYTES', 16):
                        output = self.deliver('UserPromptSubmit', session)
                else:
                    output = self.deliver('UserPromptSubmit', session)
                self.assertIn('Preferences changed in:', output)
                self.assertEqual(json.loads(path.read_text()),
                                 {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})

    def test_invalid_saved_and_incoming_entries_never_reach_the_notice(self):
        calendar, input_rule, extension_rule = rule('calendar'), rule('owner input'), rule('extension')
        # A saved name with a newline and a bad hash are dropped; a valid removed extension name is kept.
        self.seed_record('entries', {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule, EXTENSION: extension_rule,
                                               'qorqut-role-x\nInjected: qorqut-role-y': input_rule,
                                               MAIL: 'sha256:bad'}})
        self.response['owner_rules'] = {CALENDAR: calendar, OWNER_INPUT: input_rule,
                                        'qorqut-role-z\nInjected': calendar, MAIL: 'not-a-hash'}
        output = self.deliver('UserPromptSubmit', 'entries')
        lines = [line for line in output.splitlines() if line.startswith('Preferences changed')]
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0]), 400)
        self.assertEqual(lines[0], 'Preferences changed in: qorqut-plugin-video_studio.v2. '
                                   'Open that skill again before acting in its area.')
        self.assertNotIn('Injected', output)
        self.assertEqual(json.loads(self.record_path('entries').read_text()),
                         {'rules': {CALENDAR: calendar, OWNER_INPUT: input_rule}})
        self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit', 'entries'))

    def test_an_unsafe_record_symlink_is_neither_followed_nor_repaired(self):
        target = self.root / 'target.json'
        target.write_text(json.dumps({'rules': {CALENDAR: rule('calendar')}}))
        path = self.record_path('linked')
        path.parent.mkdir(parents=True)
        path.symlink_to(target)
        self.response['owner_rules'] = {OWNER_INPUT: rule('owner input')}
        output = self.deliver('UserPromptSubmit', 'linked')
        self.assertNotIn('Preferences ', output)
        self.assertEqual(target.read_text(), json.dumps({'rules': {CALENDAR: rule('calendar')}}))
        self.assertTrue(path.is_symlink())


class StartPreferenceBlockTest(unittest.TestCase):
    """Ordubashy on Claude gets the preferences of a skill its start file holds as their text, when a conversation starts."""

    deliver = OwnerRulesNoticeTests.deliver
    record_path = OwnerRulesNoticeTests.record_path

    def setUp(self):
        OwnerRulesNoticeTests.setUp(self)
        self.registration['operational_intake_enabled'] = True
        files = {f'.claude/skills/{name}/SKILL.md': skill_text(name).encode() for name in ALWAYS_SKILLS}
        source = Path(__file__).resolve().parents[3] / 'qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/runtime-instructions'
        instructions = from_catalog(lambda name: (source / name).read_text(encoding='utf-8'))
        (self.root / 'AGENTS.md').write_text(
            '# Agent\n\n' + render_skills_from_files(instructions, files) + '\n\n# Work loop\n')
        for name in ALWAYS_SKILLS:
            self.write_skill(name, skill_text(name).encode())
        self.response['owner_rules'] = {OWNER_INPUT: self.install(LINES), CALENDAR: rule('calendar')}

    def write_skill(self, name, body):
        path = self.root / '.claude/skills' / name / 'SKILL.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    def install(self, preferences, name=OWNER_INPUT, key=KEY, own=None):
        """The installed skill as preparation writes it with these preferences; returns the applied hash."""
        files, applied, problem = skill_rules.insert({'SKILL.md': (own or skill_text(name)).encode()}, key,
                                                     preferences.encode())
        self.assertIsNone(problem)
        self.write_skill(name, files['SKILL.md'])
        return applied['hash']

    def pending_start(self, session):
        ready, self.response = self.response, {'ready': False, 'error': {
            'code': 'bootstrap_pending', 'message': 'Refreshing', 'retryable': True}}
        self.assertIn('bootstrap_pending', self.deliver('SessionStart', session))
        self.response = ready

    def assert_todays_notice(self, output, prefix='Preferences apply in these skills: '):
        self.assertIn(prefix + 'qorqut-role-owner-input, qorqut-role-calendar.', output)
        self.assertNotIn(BLOCK, output)
        self.assertNotIn('Answer in one short line', output)

    def test_a_session_start_gives_the_lines_whole_and_no_longer_asks_to_open_that_skill(self):
        gate = skill_gate_record_path(self.root, 'one')
        gate.parent.mkdir(parents=True, exist_ok=True)
        gate.write_text(json.dumps({'read': [OWNER_INPUT, CALENDAR, MAIL]}))
        output = self.deliver('SessionStart')
        self.assertIn('Preferences apply in these skills: qorqut-role-calendar. Open the skill before working in its '
                      'area.\n\n' + block(LINES), output)
        self.assertEqual(json.loads(self.record_path().read_text()), {'rules': self.response['owner_rules']})
        self.assertEqual(json.loads(gate.read_text())['read'], [MAIL])
        self.assertNotIn(BLOCK, self.deliver('UserPromptSubmit'))
        # No preference text is kept in the records, receipts or recovery state.
        for path in (self.root / '.qorqut').rglob('*'):
            if path.is_file():
                self.assertNotIn(b'Answer in one short line', path.read_bytes(), path)
        # Alone, the block is the whole notice, and its delivery is recorded and resets the gate all the same.
        self.response['owner_rules'] = {OWNER_INPUT: self.response['owner_rules'][OWNER_INPUT]}
        gate = skill_gate_record_path(self.root, 'alone')
        gate.write_text(json.dumps({'read': [OWNER_INPUT]}))
        output = self.deliver('SessionStart', 'alone')
        self.assertIn(block(LINES), output)
        self.assertNotIn('Preferences apply', output)
        self.assertEqual(json.loads(self.record_path('alone').read_text()), {'rules': self.response['owner_rules']})
        self.assertEqual(json.loads(gate.read_text())['read'], [])

    def test_the_first_prompt_after_a_pending_start_gives_them_too(self):
        self.pending_start('one')
        output = self.deliver('UserPromptSubmit')
        self.assertIn('Preferences changed in: qorqut-role-calendar. Open that skill again before acting in its area.'
                      '\n\n' + block(LINES), output)
        self.assertIn('Preparation has succeeded.', output)
        self.assertEqual(json.loads(self.record_path().read_text()), {'rules': self.response['owner_rules']})
        self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit'))
        # An output that did not go out records nothing: the next prompt still gives the lines.
        self.deliver('SessionStart', 'broken', stream=BrokenOnce())
        self.assertFalse(self.record_path('broken').exists())
        self.assertIn(block(LINES), self.deliver('UserPromptSubmit', 'broken'))
        # A prompt without a record, but with no start that was pending, is an ordinary one.
        self.assert_todays_notice(self.deliver('UserPromptSubmit', 'two'), 'Preferences changed in: ')

    def test_ordinary_prompts_resumes_other_agents_and_codex_keep_the_line(self):
        self.assert_todays_notice(self.deliver('SessionStart', 'resumed', source='resume'))
        self.assert_todays_notice(self.deliver('SessionStart', 'codex', 'codex'))
        self.registration['operational_intake_enabled'] = False
        self.assert_todays_notice(self.deliver('SessionStart', 'worker'))
        self.pending_start('other')
        self.assert_todays_notice(self.deliver('UserPromptSubmit', 'other'), 'Preferences changed in: ')
        self.registration['operational_intake_enabled'] = True
        self.deliver('SessionStart', 'running')
        self.response['owner_rules'][OWNER_INPUT] = self.install('- Answer in two short lines.')
        changed = self.deliver('UserPromptSubmit', 'running')
        self.assertIn('Preferences changed in: qorqut-role-owner-input.', changed)
        self.assertNotIn(BLOCK, changed)
        # A later failed prompt opens a recovery; a conversation that has its record stays an ordinary one.
        self.response['owner_rules'][OWNER_INPUT] = self.install(LINES)
        ready, self.response = self.response, {'ready': False, 'error': {'code': 'busy', 'message': 'Busy.'}}
        self.deliver('UserPromptSubmit', 'running')
        self.response = ready
        self.assertNotIn(BLOCK, self.deliver('UserPromptSubmit', 'running'))

    def test_anything_not_provably_whole_keeps_todays_notice(self):
        own = skill_text(OWNER_INPUT)
        applied = self.response['owner_rules'][OWNER_INPUT]
        installed = (self.root / '.claude/skills' / OWNER_INPUT / 'SKILL.md').read_bytes()
        start_file = (self.root / 'AGENTS.md').read_text()

        def check(session):
            with self.subTest(session):
                self.assert_todays_notice(self.deliver('SessionStart', session))

        # The same preference in a skill whose own text changed since preparation, longer or shorter.
        for session, changed in (('longer', own + 'More.\n'), ('shorter', own.replace('\n\nSteps.\n', '\n'))):
            self.install(LINES, own=changed)
            check(session)
        # Text after the preferences, or other preferences than the applied ones.
        self.write_skill(OWNER_INPUT, installed + b'- Another line.\n')
        check('appended')
        self.write_skill(OWNER_INPUT, installed)
        self.response['owner_rules'][OWNER_INPUT] = rule('other preferences')
        check('other-hash')
        self.response['owner_rules'][OWNER_INPUT] = applied
        # The start file does not hold the skill, holds only its beginning, or holds it twice.
        for session, text in (('omitted', start_file.replace(f'<skill name="{OWNER_INPUT}"', '<skill name="x"')),
                              ('cut', start_file.replace(own.strip(), own.strip()[:-3])),
                              ('twice', start_file + start_file)):
            (self.root / 'AGENTS.md').write_text(text)
            check(session)
        (self.root / 'AGENTS.md').write_text(start_file)
        (self.root / '.claude/skills' / OWNER_INPUT / 'SKILL.md').unlink()
        check('missing')
        self.write_skill(OWNER_INPUT, installed)
        self.assertIn(block(LINES), self.deliver('SessionStart', 'whole-again'))

    def test_a_rule_file_with_a_final_newline_counts_as_applied(self):
        self.response['owner_rules'][OWNER_INPUT] = self.install(LINES + '\n')
        self.assertIn(block(LINES), self.deliver('SessionStart'))

    def test_a_block_is_given_whole_or_not_at_all_to_the_last_character(self):
        self.response['extension_hooks'] = {'start': [
            {'extension_id': 'notes', 'entry_id': 'n', 'name': 'Notes', 'text': 'A note of an extension.'}]}
        # The general preferences follow the notice: they stay whole, so the block is what gives way.
        general = 'Call meetings short.'
        self.response['preferences'] = {'hash': rule(general), 'text': general}
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', 90_000):
            whole = self.deliver('SessionStart', 'measure')
            self.pending_start('measure-prompt')
            prompt = self.deliver('UserPromptSubmit', 'measure-prompt')
        self.assertIn(block(LINES), whole)
        self.assertIn('Preparation has succeeded.', prompt)
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', len(whole)):
            self.assertEqual(self.deliver('SessionStart', 'exact'), whole)
        with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', len(whole) - 1):
            output = self.deliver('SessionStart', 'short')
            self.assert_todays_notice(output)
            self.assertIn(general, output)
            self.assertIn('A note of an extension.', output)  # The note is not moved to its file for a block.
        # The line that ends a recovery is added after the start texts and counts as well.
        for session, limit in (('prompt-exact', len(prompt)), ('prompt-short', len(prompt) - 1)):
            self.pending_start(session)
            with mock.patch('qorqut.bootstrap.claude_session.CLAUDE_HOOK_LIMIT', limit):
                output = self.deliver('UserPromptSubmit', session)
            if limit == len(prompt):
                self.assertEqual(output, prompt)
            else:
                self.assert_todays_notice(output, 'Preferences changed in: ')

    def test_a_removed_preference_is_named_and_a_compaction_gives_the_lines_again(self):
        self.deliver('SessionStart')
        again = self.deliver('SessionStart', source='compact')
        self.assertIn(block(LINES), again)
        self.assertNotIn('qorqut-role-calendar', again)
        self.assertNotIn('Preferences ', self.deliver('UserPromptSubmit'))
        self.write_skill(OWNER_INPUT, skill_text(OWNER_INPUT).encode())
        del self.response['owner_rules'][OWNER_INPUT]
        removed = self.deliver('SessionStart', source='compact')
        self.assertIn('Preferences changed in: qorqut-role-owner-input. Open that skill again before acting in its area.',
                      removed)
        self.assertNotIn(BLOCK, removed)


class ChangedPreferencesInstallationTest(unittest.TestCase):
    """One real installation from this checkout's last commit: the prepared agent, the real editor and bootstrap."""

    def test_a_change_keeps_the_prepared_agent_ready_and_reaches_it(self):
        commit = _commit()
        if commit is None:
            self.skipTest('needs a Git checkout of the repository')
        from instance_template import seeded_instance
        from qorqut.agentic import browse_http
        from qorqut.background.integration import attach_background
        from qorqut.bootstrap.claude_session import preferences_read_with
        from qorqut_agentic.cli import dispatch
        from qorqut.bootstrap.owner_rules import start_file_preferences
        from qorqut.bootstrap.preparation import prepare_agent
        from qorqut.service.runtime import build_runtime
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(remove_tree, root)
        paths, created = seeded_instance(
            root / 'instance', root / 'export', repository=REPOSITORY, commit=commit,
            removed=('openrouter', 'slack', 'whatsapp', 'imessage', 'google', 'mail', 'fastmail', 'telegram'))
        runtime = build_runtime(root / 'export', paths=paths, make_tables=True)
        attach_background(runtime, runtime.programs).start = lambda: None
        runtime.context_services.start = runtime.signoffs.start = lambda: None
        runtime.start()
        self.addCleanup(stop_runtime, runtime)
        principal = Principal(created['coordinator_id'], 'agent')
        prepared = prepare_agent(runtime.resolver, principal, endpoint='http://127.0.0.1:1096',
                                 versions={'claude-code': '99.0.0'})
        workspace = Path(prepared['workspace'])
        before = start_file_preferences(workspace)
        self.assertIsNotNone(before)

        layer, path = runtime.agentic_layer, 'user-preferences/SKILL.md'
        current = browse_http.read_file(layer, path)
        browse_http.save_file(layer, created['owner_principal_id'], {
            'path': path, 'expected_sha256': current['sha256'],
            'content': current['content'] + '\nOffer mornings first.\n'}, runtime.agentic_view)

        def answer(event):
            return runtime.resolver.bootstrap(principal, registration_id=prepared['registration_id'], session_id='one',
                event=event, last_effective_config_id=prepared['effective_config_id'], runtime='claude-code')

        for event in ('prompt', 'startup', 'resume'):
            result = answer(event)
            # Changed preferences are no projection drift: nothing asks for the agent to be prepared again.
            self.assertTrue(result['ready'], result)
            self.assertEqual(result['preparation']['projection_drift'], [])
            self.assertIn('Offer mornings first.', result['preferences']['text'])
            self.assertNotEqual(result['preferences']['hash'], before)
        self.assertEqual(start_file_preferences(workspace), before)
        # The request a long text's line names reads the current text.
        line = preferences_read_with(workspace)
        request = json.loads(line[line.index('{'):line.rindex('}') + 1])
        self.assertIn('Offer mornings first.', dispatch(layer, request)['body'])
        prepare_agent(runtime.resolver, principal, endpoint='http://127.0.0.1:1096', versions={'claude-code': '99.0.0'})
        self.assertEqual(start_file_preferences(workspace), answer('prompt')['preferences']['hash'])

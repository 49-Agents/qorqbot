"""A system notice prepares again only when something the agent must know changed.

One real installation from this checkout's last commit: the prepared coordinator, the real hook, the real agent routes. Only
the native process is stood in for, on both sides."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

import no_real_clients  # noqa: F401 - before every product import
from qorqut.bootstrap import notice_check, recovery
from qorqut.bootstrap.claude_session import run
from qorqut.bootstrap.client import BootstrapClient, auth_headers, load_registration, write_json_private
from qorqut_operations.contracts import Principal
from qorqut_operations.errors import DomainError

from test_extension_runtime import REPOSITORY, _commit, remove_tree, stop_runtime

SESSION = str(uuid.uuid4())
OWNER = '123:456'
ADDRESS = 'http://127.0.0.1:1096'


def notice(text='New inbox rows.'):
    return f'<qorqut-system-input id="inbox-00000001" type="inbox_nudge">\n{text}\n</qorqut-system-input>'


class SystemNoticeTest(unittest.TestCase):
    def test_a_system_notice_prepares_again_only_when_something_changed(self):
        commit = _commit()
        if commit is None:
            self.skipTest('needs a Git checkout of the repository')
        from starlette.testclient import TestClient
        from instance_template import seeded_instance
        from qorqut.agentic import browse_http
        from qorqut.background.integration import attach_background
        from qorqut.bootstrap.preparation import prepare_agent
        from qorqut.service.runtime import build_runtime
        from qorqut.service.web import create_app
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(remove_tree, root)
        paths, created = seeded_instance(
            root / 'instance', root / 'export', repository=REPOSITORY, commit=commit,
            removed=('openrouter', 'slack', 'whatsapp', 'google', 'mail', 'fastmail', 'telegram'))
        runtime = build_runtime(root / 'export', paths=paths, make_tables=True)
        attach_background(runtime, runtime.programs).start = lambda: None
        runtime.context_services.start = runtime.signoffs.start = lambda: None
        runtime.start()
        self.addCleanup(stop_runtime, runtime)
        agent = Principal(created['coordinator_id'], 'agent')
        prepared = prepare_agent(runtime.resolver, agent, endpoint=ADDRESS, versions={'claude-code': '99.0.0'})
        workspace = Path(prepared['workspace'])
        registration_path = workspace / '.qorqut/registration.json'
        registration = load_registration(registration_path)

        def verify(agent_id, registration_id, session_id, *, previous=None):
            return {'agent_id': agent_id, 'registration_id': registration_id, 'session_id': session_id, 'owner': OWNER,
                    'workspace': str(workspace), 'execution_target': 'local'}, 'unknown'
        runtime.native_binding_adapter = mock.Mock(verify=verify)

        def attest(hook, path, kind):
            native = {'registration_id': registration['registration_id'], 'session_id': hook['session_id'],
                      'owner': OWNER, 'runtime': kind}
            write_json_private(workspace / '.qorqut/native-binding.json', native)
            return native
        patcher = mock.patch('qorqut.bootstrap.native_binding.attest', attest)
        patcher.start()
        self.addCleanup(patcher.stop)

        service = TestClient(create_app(runtime, origins=[ADDRESS], dashboard_root=root, agent_only=True),
                             base_url=ADDRESS)
        asked = []

        class Client(BootstrapClient):
            def post(client, route, data):
                asked.append(route.removeprefix('/api/agent/'))
                value = service.post(route, json=data, headers=auth_headers(client.registration)).json()
                if value.get('status') == 'error':
                    raise DomainError(value['error']['code'], value['error']['message'])
                return value.get('data', value)

        def submit(prompt=None, event='UserPromptSubmit'):
            asked.clear()
            hook = {'hook_event_name': event, 'session_id': SESSION, 'cwd': str(workspace)}
            hook.update({'source': 'startup'} if event == 'SessionStart' else {'prompt': prompt})
            stream = io.StringIO()
            run(hook, registration_path, stream=stream, diagnostics=io.StringIO(), client_factory=Client)
            result = json.loads(stream.getvalue())
            return result.get('hookSpecificOutput', {}).get('additionalContext', '')

        def prepared_again():
            return 'bootstrap' in asked

        submit(event='SessionStart')
        self.assertTrue(prepared_again())
        short = submit(notice())
        self.assertEqual(asked, ['bootstrap/check'])
        submit('<qorqut-wake>\nInput is waiting for you.\n</qorqut-wake>')
        self.assertEqual(asked, ['bootstrap/check'])
        # The same words as a preparation that changed nothing would have given.
        notice_check.keep(registration, SESSION, None)
        self.assertEqual(submit(notice()), short)
        self.assertTrue(prepared_again())

        # The owner's own words keep the full preparation, also beside a notice.
        for words in ('Book the table.', notice() + '\nBook the table.'):
            submit(words)
            self.assertNotIn('bootstrap/check', asked)
            self.assertTrue(prepared_again())

        # A changed preference arrives with the next notice, once.
        layer, path = runtime.agentic_layer, 'user-preferences/SKILL.md'
        current = browse_http.read_file(layer, path)
        browse_http.save_file(layer, created['owner_principal_id'], {
            'path': path, 'expected_sha256': current['sha256'],
            'content': current['content'] + '\nOffer mornings first.\n'}, runtime.agentic_view)
        self.assertIn('Offer mornings first.', submit(notice()))
        self.assertEqual(asked[:2], ['bootstrap/check', 'bootstrap'])
        self.assertNotIn('Offer mornings first.', submit(notice()))
        self.assertEqual(asked, ['bootstrap/check'])

        # A lost binding record is written again: only a preparation does that.
        record = workspace / '.qorqut/session-binding.json'
        record.unlink()
        submit(notice())
        self.assertTrue(prepared_again())
        self.assertTrue(record.is_file())
        submit(notice())
        self.assertEqual(asked, ['bootstrap/check'])

        # A check that fails is never an answer.
        with mock.patch.object(notice_check, 'ROUTE', '/api/agent/bootstrap/unknown'):
            submit(notice())
        self.assertTrue(prepared_again())

        # A conversation that no longer owns the inbox is never answered from what it holds.
        def owner_is(consumer):
            with runtime.database.transaction() as uow:
                uow.connection.execute('UPDATE native_session_owners SET consumer_id=? WHERE agent_id=?',
                                       (consumer, agent.id))
        owner_is(str(uuid.uuid4()))
        submit(notice())
        self.assertTrue(prepared_again())
        owner_is(SESSION)
        submit(notice())

        # An edited prepared file: the full preparation reports it, and its end is told once.
        settings = workspace / '.claude/settings.json'
        original = settings.read_bytes()
        settings.write_bytes(original + b'\n')
        self.assertIn('reprepare_required', submit(notice()))
        settings.write_bytes(original)
        over = 'Preparation has succeeded'
        self.assertIn(over, submit(notice()))
        self.assertTrue(prepared_again())
        self.assertNotIn(over, submit(notice()))
        self.assertEqual(asked, ['bootstrap/check'])

        # A failure the conversation never saw (the helper's own, in the background) is closed without a word.
        recovery.record(registration, SESSION, 'claude-code', 'busy', owner=OWNER)
        self.assertNotIn(over, submit(notice()))
        self.assertTrue(prepared_again())
        self.assertIsNone(recovery.read(registration, SESSION))


if __name__ == '__main__':
    unittest.main()

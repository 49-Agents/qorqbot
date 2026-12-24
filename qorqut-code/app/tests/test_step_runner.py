"""The host's step runner: notice formatting and local tool runtime isolation.

Workflow run integration tests live in ``test_workflow_run_steps.py``."""
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

from qorqut.agents.step_runner import StepRunner, sent_back
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.layer import AgenticLayer

LOOKUP = 'step-tools/lookup'
MANIFEST = """schema_version: 1
id: step-tools
name: Step tools
description: Synthetic package for the step runner tests.
entries:
  - {id: lookup, kind: tool, description: Answers., when_to_use: Never., path: tools/lookup.yaml}
"""
TOOL = """schema_version: 1
description: A tool.
runtime: python
code: tools/lookup.py
input_schema: {type: object}
output_schema: {type: object}
"""
CODE = (
    "import json, sys\np = json.load(sys.stdin)\n"
    "print(json.dumps({'answer': 'found', 'step': p['step_id'], 'purpose': p['purpose'], 'event': p.get('event')}))\n"
)
FILES = {'agentic.yaml': MANIFEST, 'tools/lookup.py': CODE, 'tools/lookup.yaml': TOOL}


class SentBackWordsTests(unittest.TestCase):
    LEAD, ENDING = 'Step s1 of "T" was sent back', 'Fix it.'

    def test_a_feedback_that_just_fits_is_told_whole_and_one_more_character_is_cut_with_where_it_is_in_full(self):
        room = 500 - len(f'{self.LEAD}. Feedback: . {self.ENDING}')
        whole = sent_back(self.LEAD, 'x' * room, 'tasks_get', self.ENDING)
        self.assertEqual((len(whole), 'cut short' in whole), (500, False))
        cut = sent_back(self.LEAD, 'x' * (room + 1), 'tasks_get', self.ENDING)
        self.assertLessEqual(len(cut), 500)
        self.assertTrue(cut.endswith('… Fix it. The feedback is cut short; tasks_get shows it in full.'), cut)
        # However long the feedback, and whichever tool the home names, the notice ends with that tool.
        self.assertTrue(sent_back(self.LEAD, 'y' * 5000, 'workflow_run_get').endswith('workflow_run_get shows it in full.'))

    def test_the_feedback_is_one_line_with_its_full_stop_once_and_no_feedback_leaves_no_label(self):
        self.assertEqual(sent_back(self.LEAD, 'Get  it\nin writing.', 'tasks_get'), f'{self.LEAD}. Feedback: Get it in writing.')
        self.assertEqual(sent_back(self.LEAD, '', 'tasks_get', self.ENDING), f'{self.LEAD}. Fix it.')


class RunnerLayerTests(unittest.TestCase):
    def test_the_plain_service_layer_still_has_no_tool_runtime(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            layer = AgenticLayer.initialize(base / 'tree', base / 'state')
            layer.authoring.import_package(
                {'actor_id': 'tests', 'actor_kind': 'host', 'reason': 'step runner tests'},
                'step-tools', {'files': [{'path': path, 'content': content} for path, content in FILES.items()]})
            runner = StepRunner(NS(application=object(), agentic_layer=layer))
            with self.assertRaises(AgenticError) as refused:
                layer.tools.invoke(LOOKUP, {}, 'plain-layer-call', {'actor_id': 'lead', 'actor_kind': 'agent'})
            self.assertEqual(refused.exception.code, 'runtime_unavailable')
            # The runner's own layer is another layer on the same store, and has one.
            self.assertIsNot(runner.workflows(), layer.workflows)
            self.assertEqual(runner.layer.tools.invoke(
                LOOKUP, {'step_id': 's1', 'purpose': 'context'}, 'runner-layer-call',
                {'actor_id': 'lead', 'actor_kind': 'agent'}
            )['receipt']['output']['answer'], 'found')


if __name__ == '__main__':
    unittest.main()

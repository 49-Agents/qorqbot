"""Schema refusals point to a useful nested field without echoing a full object."""
import unittest

from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs.inputs import FORM


class OperationValidationFields(unittest.TestCase):
    def descriptor(self, properties):
        return OperationDescriptor('test_fields', schema(properties), effect_kind='read', supports_signoff=False,
                                   read=lambda *args: {})

    def error(self, descriptor, arguments):
        with self.assertRaises(DomainError) as error:
            descriptor.validate(arguments)
        return error.exception.field_errors

    def test_nested_oneof_reports_the_failing_choice_explanation(self):
        descriptor = self.descriptor({'form': FORM})
        form = {'schema_version': 2, 'kind': 'question', 'title': 'Topic', 'explanation': 'Context',
                'questions': [{'id': 'q', 'prompt': 'Pick one', 'selection_mode': 'single', 'choices': [
                    {'id': 'one', 'label': 'One', 'explanation': 'First'},
                    {'id': 'two', 'label': 'Two', 'explanation': ''}]}]}
        fields = self.error(descriptor, {'form': form})
        self.assertEqual(list(fields), ['form.questions.0.choices.1.explanation'])
        self.assertIn('non-empty', fields['form.questions.0.choices.1.explanation'])
        self.assertNotIn("'questions':", str(fields))

    def test_container_instances_are_not_echoed_and_messages_are_bounded(self):
        descriptor = self.descriptor({'value': {'type': 'string'}, 'long': {'type': 'string', 'maxLength': 1}})
        fields = self.error(descriptor, {'value': {'private': 'secret'}, 'long': 'a' * 1000})
        self.assertNotIn('secret', str(fields))
        self.assertLessEqual(len(fields['long']), 300)
        self.assertIn('string', fields['value'])

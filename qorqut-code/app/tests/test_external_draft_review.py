"""An external draft review is read outside Qorqbot, so its fields carry no links into the app."""
import unittest

from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs.inputs import validate_form


def draft(value, **extra):
    return {'kind': 'draft_review', 'title': 'Brief', 'explanation': 'Edit it.', 'selection_mode': 'none',
            'draft_fields': [{'id': 'brief', 'label': 'Brief', 'value': value}], **extra}


class ExternalDraftReviewTest(unittest.TestCase):
    def test_external_refuses_app_links_and_internal_keeps_them(self):
        linked = 'See /?open_task=42#/global/agents'
        with self.assertRaises(DomainError):
            validate_form(draft(linked, audience='external'))
        self.assertEqual(validate_form(draft('Plain words, example.com', audience='external'))['audience'], 'external')
        self.assertNotIn('audience', validate_form(draft(linked)))
        with self.assertRaises(DomainError):
            validate_form({'kind': 'question', 'title': 'Q', 'explanation': 'Q?', 'selection_mode': 'none', 'audience': 'external'})

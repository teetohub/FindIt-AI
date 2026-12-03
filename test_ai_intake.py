import io
import json
import unittest
from datetime import date
from unittest.mock import patch

import ai_intake


class IntakeTests(unittest.TestCase):
    def test_only_valid_report_fields_are_kept(self):
        draft = {
            'kind': 'Found', 'name': '  Blue bag  ', 'category': 'Unexpected',
            'color': ['blue'], 'location': 'x' * 501, 'day': '2026-02-30',
            'language': 'hi', 'email': 'ignored@example.test',
        }
        self.assertEqual(
            ai_intake.validate_suggestions(draft, ('Bag', 'Other')),
            {'kind': 'Found', 'name': 'Blue bag', 'language': 'hi'},
        )

    def test_model_uses_structured_output_and_returns_a_draft(self):
        response = {
            'status': 'completed',
            'output': [{'type': 'message', 'content': [{
                'type': 'output_text',
                'text': json.dumps({'kind': 'Lost', 'category': 'Bag', 'day': '2026-11-29'}),
            }]}],
        }
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-only', 'FINDIT_AI_MODEL': 'test-model'}):
            with patch.object(ai_intake, 'urlopen', return_value=io.BytesIO(json.dumps(response).encode())) as send:
                draft = ai_intake.extract('Left my bag yesterday', date(2026, 11, 30), ('Bag',))

        self.assertEqual(draft, {'kind': 'Lost', 'category': 'Bag', 'day': '2026-11-29'})
        request = send.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(request.full_url, 'https://api.openai.com/v1/responses')
        self.assertEqual(payload['model'], 'test-model')
        self.assertIs(payload['store'], False)
        self.assertIs(payload['text']['format']['strict'], True)
        self.assertEqual(json.loads(payload['input'])['student_message'], 'Left my bag yesterday')

    def test_refusal_does_not_create_suggestions(self):
        response = {
            'status': 'completed',
            'output': [{'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'Unavailable'}]}],
        }
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-only'}):
            with patch.object(ai_intake, 'urlopen', return_value=io.BytesIO(json.dumps(response).encode())):
                with self.assertRaises(ValueError):
                    ai_intake.extract('A test message', date(2026, 11, 30), ('Bag',))

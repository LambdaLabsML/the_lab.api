"""Narrow untrusted API records without changing supported provider content."""
from unittest import TestCase

from fastapi import HTTPException

from the_lab.deps import with_run_pct
from the_lab.routes.operational import _chat_message_params


class RouteBoundaryTests(TestCase):
    def test_chat_accepts_text_and_rich_content_with_explicit_provider_roles(self):
        blocks = [{'type': 'text', 'text': 'synthetic content'}]
        messages = [{'role': 'user', 'content': 'question'}, {'role': 'assistant', 'content': blocks}]
        result = _chat_message_params(messages)
        self.assertEqual(result, messages)
        self.assertIs(result[1]['content'], blocks)

    def test_chat_rejects_invalid_required_fields_before_provider_dispatch(self):
        for message in (
            {'role': 'system', 'content': 'unexpected'},
            {'role': ['user'], 'content': 'unexpected'},
            {'content': 'missing role'},
            {'role': 'user'},
            {'role': 'user', 'content': None},
        ):
            with self.subTest(message=message):
                with self.assertRaises(HTTPException) as raised:
                    _chat_message_params([message])
                self.assertEqual(raised.exception.status_code, 422)

    def test_missing_run_budget_keeps_the_original_progress_payload(self):
        progress = {'step': 1}
        self.assertIs(with_run_pct(progress, {'MAX_WALL_SECONDS': 10}), progress)
        progress = {'budget_remaining_s': 5}
        self.assertIs(with_run_pct(progress, {}), progress)
        self.assertEqual(with_run_pct(progress, {'MAX_WALL_SECONDS': 10})['run_pct'], 50.0)

"""Message excerpts redact complete sources before cutting credential delimiters."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from the_lab import messages
from the_lab.client_views import client_data
from the_lab.message_branches import contexts, page


class MessagePublicationTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        messages.flush()
        messages._cache = messages._cache_path = None
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.reset)

    def reset(self):
        messages.flush()
        messages._cache = messages._cache_path = None

    def source(self):
        return 'https://user:' + 'fixture-private-value-' * 100 + '@example.test/result'

    def assert_safe(self, value):
        encoded = json.dumps(client_data(value))
        self.assertNotIn('fixture-private', encoded)
        self.assertIn('[REDACTED]', encoded)

    def test_main_read_excerpts_and_events_preserve_full_stored_messages(self):
        source = self.source()
        with patch('the_lab.ws.broadcaster.broadcast_soon') as broadcast:
            root = messages.add_message(self.repo, from_agent='alpha', from_role='worker', to='all', text=source)
        self.assert_safe(broadcast.call_args.args[0])
        self.assert_safe(messages._compact_entry(root))
        self.assert_safe(messages.dashboard_notifications(self.repo, viewer=None, aliases=[], sent_ids=set()))
        self.assert_safe(messages.dashboard_inbox(self.repo, viewer=None, aliases=[], sent_ids=set(),
            read_ids=set(), saved_threads=set(), view='all'))
        found, total = messages.search_messages(self.repo, agent_id=None, role=None, operator=True)
        self.assertEqual(total, 1)
        self.assert_safe(found)
        compact = messages.get_thread(self.repo, root['id'], agent_id=None, role=None, operator=True, fields='tldr')
        self.assert_safe(compact)
        stored = messages.get_message(self.repo, root['id'])
        self.assertEqual(stored['text'], source)
        self.assertEqual(stored['read_by'], [])
        self.assertEqual(stored['delivered_by'], [])

    def test_long_summaries_are_safe_before_persisted_clamping(self):
        for source in (self.source(), 'api_key="' + 'fixture-private-value-' * 100 + '"; complete'):
            with self.subTest(source_kind=source[:8]):
                posted = messages.add_message(self.repo, from_agent='alpha', from_role=None, to='all',
                    text=source, tldr=source)
                self.assert_safe(posted['tldr'])
                self.assertEqual(posted['text'], source)
                self.assertLessEqual(len(posted['tldr']), messages.TLDR_MAX_LENGTH)

    def test_private_message_excerpts_keep_existing_visibility(self):
        meta, root = messages.create_thread(self.repo, from_agent='alpha', from_role='worker',
            title='Private result', text=self.source(), visibility='private')
        with self.assertRaises(PermissionError):
            messages.get_thread(self.repo, meta['id'], agent_id='other', role='worker', fields='tldr')
        self.assertEqual(messages.search_messages(self.repo, agent_id='other', role='worker'), ([], 0))
        visible = messages.get_thread(self.repo, meta['id'], agent_id='alpha', role='worker', fields='tldr')
        self.assert_safe(visible)
        self.assertEqual(messages.get_message(self.repo, root['id'])['text'], self.source())

    def test_branch_context_and_latest_redact_before_flattening_and_cutting(self):
        source = 'api_key="' + 'fixture-private-value-\n' * 100 + '"; ordinary result'
        root = {'id': 1, 'from_agent': 'alpha', 'text': source}
        reply = {'id': 2, 'in_reply_to': 1, 'from_agent': 'beta', 'text': self.source()}
        self.assert_safe(contexts([reply], [root, reply]))
        result = page([root, reply], [root, reply], limit=20)
        self.assert_safe(result['reply_groups']['1']['latest'])
        self.assert_safe(result['reply_contexts'])
        self.assertEqual(root['text'], source)
        self.assertEqual(reply['text'], self.source())

    def test_short_summary_ignores_unused_body_and_ordinary_previews_stay_identical(self):
        unused = self.source() * 100
        with patch.object(messages, 'redacted_excerpt', wraps=messages.redacted_excerpt) as excerpt:
            self.assertEqual(messages._preview({'tldr': 'Ready', 'text': unused}), 'Ready')
        excerpt.assert_called_once_with('Ready', 161)
        self.assertEqual(messages._preview({'text': '  First line\nSecond line  '}), 'First line')
        self.assertEqual(messages._preview({'text': 'abcdef'}, 5), 'abcd…')
        self.assertEqual(contexts([{'id': 2, 'in_reply_to': 1}],
            [{'id': 1, 'text': '  loss = 0.25\n token_count=64  '}])['1']['preview'],
            'loss = 0.25 token_count=64')

    def test_notification_feed_preserves_both_preview_lengths_and_whitespace(self):
        for source in ('a' * 300, 'Ready  \nFull body'):
            posted = messages.add_message(self.repo, from_agent='alpha', from_role=None, to='all', text=source)
            feed = messages.dashboard_notifications(self.repo, viewer=None, aliases=[], sent_ids=set())
            entry = next(row for row in feed['messages'] if row['id'] == posted['id'])
            self.assertEqual(entry['preview'], messages._preview(posted, 160))
            self.assertEqual(entry['text'], messages._preview(posted, 240))

    def test_inbox_redacts_each_distinct_displayed_body_once(self):
        source = 'Ordinary result ' * 100
        messages.add_message(self.repo, from_agent='alpha', from_role=None, to='all', text=source)
        with patch.object(messages, 'redact_text', wraps=messages.redact_text) as redact:
            result = messages.dashboard_inbox(self.repo, viewer=None, aliases=[], sent_ids=set(),
                read_ids=set(), saved_threads=set(), view='all')
        redact.assert_called_once_with(source.strip())
        row = result['threads'][0]
        self.assertEqual(row['focus'], row['latest'])
        self.assertIsNot(row['focus'], row['latest'])

    def test_inbox_only_derives_safe_titles_for_returned_threads_without_search(self):
        for ident in range(1, 31):
            messages.add_message(self.repo, from_agent='alpha', from_role=None,
                to='user:david', text=f'Result {ident}')
        for view in ('all', 'replies'):
            with self.subTest(view=view), patch.object(messages, '_preview', wraps=messages._preview) as preview:
                result = messages.dashboard_inbox(self.repo, viewer='user:david', aliases=[], sent_ids=set(),
                    read_ids=set(), saved_threads=set(), view=view, limit=2)
            self.assertLessEqual(preview.call_count, 2)
            self.assertTrue(all(call.args[0]['id'] in {29, 30} for call in preview.call_args_list),
                            'off-page roots must not be scanned; returned titles may already be cached')
            rows = result['threads'] if view == 'all' else result['replies']
            key = 'title' if view == 'all' else 'thread_title'
            self.assertEqual([row[key] for row in rows], ['Result 30', 'Result 29'])

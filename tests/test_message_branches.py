"""Collapsible reply presentation stays bounded and respects existing identity/access."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from the_lab import messages
from the_lab.message_branches import page


def message(ident, parent=None, sender='alpha', text='A reply'):
    return {'id': ident, 'in_reply_to': parent, 'from_agent': sender, 'thread_id': 1,
            'to': 'thread:1', 'text': text, 'created_at': str(ident)}


class MessageBranchTests(TestCase):
    def test_descendants_group_under_original_message_with_complete_counts(self):
        rows = [message(1, sender='user:david'), message(2, 1), message(3), message(4, 2), message(5, 3)]
        result = page(rows, rows, limit=30, addressed=lambda row: row['id'] in (2, 4), read_ids={2})
        self.assertEqual([row['id'] for row in result['messages']], [1, 3])
        self.assertEqual(result['reply_groups']['1']['total'], 2)
        self.assertEqual(result['reply_groups']['1']['unread_ids'], [4])
        self.assertEqual(result['reply_groups']['1']['latest']['id'], 4)
        branch = page(rows, rows, limit=1, parent_id=2)
        self.assertEqual(branch['parent_id'], 1)
        self.assertEqual([row['id'] for row in branch['messages']], [4])
        older = page(rows, rows, limit=1, parent_id=1, before_id=branch['next_before_id'])
        self.assertEqual([row['id'] for row in older['messages']], [2])
        self.assertEqual(branch['reply_contexts']['2']['preview'], 'A reply')

    def test_deep_links_find_root_and_branch_windows_without_fetching_all_bodies(self):
        rows = [message(1), *[message(i, 1, text='x' * 10000) for i in range(2, 1002)], message(1002)]
        roots = page(rows, rows, limit=2, around_id=700, addressed=lambda row: True)
        self.assertEqual(roots['focus_parent_id'], 1)
        self.assertEqual([row['id'] for row in roots['messages']], [1, 1002])
        self.assertEqual(roots['reply_groups']['1']['total'], 1000)
        self.assertLess(len(json.dumps(roots)), 20_000)
        self.assertTrue(roots['reply_groups']['1']['latest']['body_truncated'])
        self.assertLessEqual(len(roots['reply_groups']['1']['latest']['text']), 1200)
        branch = page(rows, rows, parent_id=1, around_id=700, limit=6)
        self.assertEqual([row['id'] for row in branch['messages']], list(range(697, 703)))
        self.assertEqual(branch['next_after_id'], 702)

    def test_audience_filter_keeps_parent_context_and_dangling_links_do_not_hide_messages(self):
        rows = [message(1), message(2, 1), message(3, 2), message(4, 99), message(5, 6), message(6, 5)]
        result = page(rows, [rows[2]], limit=30)
        self.assertEqual([row['id'] for row in result['messages']], [1])
        self.assertEqual(result['reply_groups']['1']['total'], 1)
        all_rows = page(rows, rows, limit=30)
        self.assertEqual([row['id'] for row in all_rows['messages']], [1, 4, 5])
        with self.assertRaises(ValueError):
            page(rows, rows, limit=30, parent_id=99)
        with self.assertRaises(ValueError):
            page(rows, rows, limit=30, parent_id=4, around_id=3)

    def test_explicit_answer_links_also_group_when_a_parent_reply_is_absent(self):
        answer = {**message(2), 'answers': 1}
        result = page([message(1), answer], [message(1), answer], limit=30)
        self.assertEqual([row['id'] for row in result['messages']], [1])
        self.assertEqual(result['reply_groups']['1']['total'], 1)

    def test_dashboard_grouping_preserves_access_and_never_persists_personal_annotations(self):
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            messages.flush(); messages._cache = messages._cache_path = None
            try:
                meta, root = messages.create_thread(repo, from_agent='user:david', from_role='user:david',
                    title='A question', text='Please review', members=['alpha'], visibility='private')
                reply = messages.add_message(repo, from_agent='alpha', from_role='worker', to=f"thread:{root['id']}",
                    thread_id=root['id'], in_reply_to=root['id'], text='Here is the answer')
                result = messages.get_thread(repo, root['id'], agent_id=None, role=None, operator=True,
                    viewer='user:david', layout='replies')
                self.assertEqual(result['reply_groups'][str(root['id'])]['unread_ids'], [reply['id']])
                branch = messages.get_thread(repo, root['id'], agent_id=None, role=None, operator=True,
                    viewer='user:david', layout='replies', parent_id=root['id'])
                self.assertTrue(branch['messages'][0]['addressed_to_me'])
                self.assertNotIn('addressed_to_me', messages.get_message(repo, reply['id']))
                self.assertEqual(messages.get_message(repo, reply['id'])['read_by'], [])
                with self.assertRaises(PermissionError):
                    messages.get_thread(repo, root['id'], agent_id='other', role='worker', layout='replies')
            finally:
                messages.flush(); messages._cache = messages._cache_path = None

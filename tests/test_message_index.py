"""Message indexing preserves live authorization, paging and receipt state."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from the_lab import messages


class MessageIndexTests(TestCase):
    def setUp(self):
        self.repo = Path("/synthetic-message-fixture")
        self.data = {"next_id": 1, "messages": [], "threads": {}}
        patches = (
            patch.object(messages, "_message_index", None),
            patch.object(messages, "_cache", self.data),
            patch.object(messages, "_read", side_effect=lambda repo: self.data),
            patch.object(messages, "_write", side_effect=self.adopt),
            patch.object(messages, "_after_add"),
            patch.object(messages, "_thread_changed"),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def adopt(self, repo, data):
        self.data = data
        messages._cache = data

    def thread(self, visibility="public"):
        return messages.create_thread(self.repo, from_agent="alice", from_role="worker",
            title="Fixture discussion", text="Root", visibility=visibility, members=["bob"])[0]["id"]

    def reply(self, tid, **fields):
        return messages.add_message(self.repo, from_agent="alice", from_role="worker",
            to=f"thread:{tid}", text="Reply", thread_id=tid, **fields)

    def read(self, tid, agent="alice", **fields):
        return messages.get_thread(self.repo, tid, agent_id=agent, role="worker", **fields)

    def test_append_and_delete_update_groups_and_id_lookup(self):
        tid = self.thread()
        self.assertEqual(self.read(tid)["total"], 1)
        first = self.reply(tid)
        self.assertEqual(self.read(tid)["total"], 2)
        self.assertEqual(messages.get_message(self.repo, first["id"]), first)
        self.assertTrue(messages.delete_message(self.repo, first["id"]))
        self.assertEqual(self.read(tid)["total"], 1)
        self.assertIsNone(messages.get_message(self.repo, first["id"]))
        messages.clear_all(self.repo)
        fresh = self.thread()
        self.assertEqual(fresh, tid)  # reset IDs never reuse the old index
        self.assertEqual(self.read(fresh)["total"], 1)

    def test_receipts_and_claims_remain_live_without_regrouping(self):
        tid = self.thread(visibility="private")
        row = self.reply(tid)
        self.read(tid, agent="bob")
        index = messages._message_index
        messages.claim_unread_for(self.repo, agent_id="bob", role="worker")
        result = self.read(tid, agent="bob")
        self.assertIs(messages._message_index, index)
        self.assertIn("bob", result["messages"][-1]["delivered_by"])
        messages.mark_all_read(self.repo, "bob", "worker")
        result = self.read(tid, agent="bob")
        self.assertIs(messages._message_index, index)
        self.assertIn("bob", messages.get_message(self.repo, row["id"])["read_by"])

    def test_repeated_reads_recheck_requester_visibility_and_audience(self):
        tid = self.thread(visibility="private")
        self.reply(tid)
        self.assertEqual(self.read(tid, agent="bob")["total"], 2)
        with self.assertRaises(PermissionError):
            self.read(tid, agent="outsider")
        rows, count = messages.list_threads(self.repo, agent_id="outsider", role="worker", status="all")
        self.assertEqual((rows, count), ([], 0))
        messages.leave_thread(self.repo, tid, agent_id="bob")
        with self.assertRaises(PermissionError):
            self.read(tid, agent="bob")
        self.assertEqual(self.read(tid, audience="users")["messages"], [])

    def test_window_cursors_and_reply_groups_use_the_current_archive(self):
        tid = self.thread()
        first = self.reply(tid, in_reply_to=tid)
        second = self.reply(tid, in_reply_to=first["id"])
        page = self.read(tid, limit=1)
        self.assertEqual(page["messages"][0]["id"], second["id"])
        previous = self.read(tid, limit=1, before_id=page["next_before_id"])
        self.assertEqual(previous["messages"][0]["id"], first["id"])
        grouped = self.read(tid, layout="replies", limit=10)
        self.assertEqual(grouped["reply_groups"][str(tid)]["total"], 2)
        latest = self.reply(tid, in_reply_to=first["id"], notify=["bob"])
        grouped = self.read(tid, layout="replies", limit=10)
        self.assertEqual(grouped["reply_groups"][str(tid)]["total"], 3)
        unread = self.read(tid, layout="replies", viewer="bob", read_ids=[])
        self.assertIn(latest["id"], unread["reply_groups"][str(tid)]["unread_ids"])
        read = self.read(tid, layout="replies", viewer="bob", read_ids=[latest["id"]])
        self.assertEqual(read["reply_groups"][str(tid)]["unread_ids"], [])

    def test_replaced_archive_of_equal_size_rebuilds_the_index(self):
        tid = self.thread()
        self.read(tid)
        replacement = {**self.data["messages"][0], "id": 50, "text": "Replacement"}
        self.data = {"next_id": 51, "messages": [replacement], "threads": {}}
        self.assertIsNone(messages.get_message(self.repo, tid))
        self.assertEqual(messages.get_message(self.repo, 50)["text"], "Replacement")

    def test_standalone_lookup_ignores_unrelated_legacy_missing_or_unexpected_ids(self):
        self.data["messages"] = [{"text": "Missing ID"}, {"id": [1, 2]},
                                 {"id": "7"}, {"id": 7, "text": "Canonical ID"}]
        with messages._lock:
            self.assertEqual(messages._find_locked(self.data, 7)["text"], "Canonical ID")
            self.assertIsNone(messages._find_locked(self.data, 8))
        # A later valid archive must also discard any partial legacy index.
        self.data["messages"] = [{"id": 1, "text": "Valid record"}]
        with messages._lock:
            self.assertEqual(messages._find_locked(self.data, 1)["text"], "Valid record")

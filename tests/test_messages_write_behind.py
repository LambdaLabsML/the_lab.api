"""Write-behind message persistence (coalesced, compact writes)."""
import json
import shutil
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from the_lab import messages


class MessageWriteBehindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "lab-a"
        self.other = Path(self.tmp.name) / "lab-b"
        self.repo.mkdir()
        self.other.mkdir()
        messages.flush()
        delay = patch.object(messages, "_WRITE_DELAY", 3600)
        delay.start()
        self.addCleanup(delay.stop)
        messages._cache = messages._cache_path = None
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        messages.flush()
        messages._cache = messages._cache_path = None

    def test_flush_persists_compact_latest_state(self):
        m = messages.add_message(self.repo, from_agent="b", from_role=None, to="agent:a", text="hi")
        messages.claim_unread_for(self.repo, agent_id="a", role=None)
        messages.flush()
        path = self.repo / ".the_lab" / "messages.json"
        raw = path.read_text()
        self.assertNotIn("\n  ", raw)  # compact, C-encoder output
        saved = json.loads(raw)["messages"][0]
        self.assertEqual(saved["id"], m["id"])
        self.assertEqual(saved["delivered_by"], ["a"])

    def test_stale_snapshot_never_overwrites_newer(self):
        messages.add_message(self.repo, from_agent="b", from_role=None, to="all", text="one")
        with messages._lock:
            old = messages._snapshot_locked()
        messages.add_message(self.repo, from_agent="b", from_role=None, to="all", text="two")
        messages.flush()
        messages._persist(old)
        saved = json.loads((self.repo / ".the_lab" / "messages.json").read_text())
        self.assertEqual(len(saved["messages"]), 2)

    def saved(self, repo):
        return json.loads((repo / ".the_lab" / "messages.json").read_text())

    def add(self, repo, text):
        return messages.add_message(repo, from_agent="sender", from_role=None,
                                    to="agent:reader", text=text)

    def test_read_handoff_preserves_latest_adjacent_lab_state(self):
        with patch.object(messages.jsonio, "write_text_atomic",
                          wraps=messages.jsonio.write_text_atomic) as write:
            first = self.add(self.repo, "lab a")
            messages.claim_unread_for(self.repo, agent_id="reader", role=None)
            messages.list_messages(self.repo)
            self.assertEqual(write.call_count, 0, "same-lab mutations remain coalesced")
            second = self.add(self.other, "lab b")
            self.assertEqual(write.call_count, 1)
            self.assertEqual(self.saved(self.repo)["messages"][0]["delivered_by"], ["reader"])
            messages.list_messages(self.repo)
            self.assertEqual(write.call_count, 2)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual([m["text"] for m in self.saved(self.repo)["messages"]], ["lab a"])
        self.assertEqual([m["text"] for m in self.saved(self.other)["messages"]], ["lab b"])

    def test_direct_write_handoff_flushes_previous_slot(self):
        self.add(self.repo, "keep a")
        with messages._lock:
            messages._write(self.other, {"next_id": 1, "messages": [], "threads": {}})
        self.assertEqual(self.saved(self.repo)["messages"][0]["text"], "keep a")
        messages.flush()
        self.assertEqual(self.saved(self.other)["messages"], [])

    def test_clear_then_handoff_cannot_restore_an_older_snapshot(self):
        self.add(self.repo, "clear a")
        with messages._lock:
            stale = messages._snapshot_locked()
        self.add(self.other, "keep b")
        self.assertEqual(messages.clear_all(self.repo), 1)
        messages.list_messages(self.other)
        messages._persist(stale)
        self.assertEqual(self.saved(self.repo)["messages"], [])
        self.assertEqual(self.saved(self.repo)["next_id"], 1)
        self.assertEqual(self.saved(self.other)["messages"][0]["text"], "keep b")

    def test_canceled_timer_cannot_consume_new_workspace_timer(self):
        self.add(self.repo, "lab a")
        old_timer = messages._flush_timer
        self.assertIsNotNone(old_timer)
        messages.flush()
        self.add(self.other, "lab b")
        new_timer = messages._flush_timer
        self.assertIsNotNone(new_timer)
        old_timer.function(*old_timer.args, **old_timer.kwargs)
        self.assertIs(messages._flush_timer, new_timer)
        self.assertFalse((self.other / ".the_lab" / "messages.json").exists())
        new_timer.cancel()
        new_timer.function(*new_timer.args, **new_timer.kwargs)
        self.assertIsNone(messages._flush_timer)
        self.assertEqual(self.saved(self.other)["messages"][0]["text"], "lab b")

    def test_timer_snapshot_in_flight_does_not_overwrite_newer_handoff(self):
        self.add(self.repo, "first a")
        timer = messages._flush_timer
        timer.cancel()
        snapshot_ready = threading.Event()
        release = threading.Event()
        errors = []
        persist = messages._persist

        def delayed(snapshot, **kwargs):
            if threading.current_thread() is worker:
                snapshot_ready.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release timer snapshot")
            persist(snapshot, **kwargs)

        def run_timer():
            try:
                timer.function(*timer.args, **timer.kwargs)
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=run_timer)
        with patch.object(messages, "_persist", side_effect=delayed):
            worker.start()
            try:
                self.assertTrue(snapshot_ready.wait(5))
                self.add(self.repo, "second a")
                self.add(self.other, "lab b")
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive(), "timer and handoff must not deadlock")
        self.assertEqual(errors, [])
        messages.flush()
        self.assertEqual([m["text"] for m in self.saved(self.repo)["messages"]],
                         ["first a", "second a"])
        self.assertEqual(self.saved(self.other)["messages"][0]["text"], "lab b")

    def test_removed_workspace_is_not_recreated_by_handoff_or_timer(self):
        self.add(self.repo, "abandoned")
        timer = messages._flush_timer
        shutil.rmtree(self.repo)
        self.add(self.other, "keep b")
        self.assertFalse(self.repo.exists())
        timer.cancel()
        timer.function(*timer.args, **timer.kwargs)
        self.assertFalse(self.repo.exists())
        self.assertEqual(self.saved(self.other)["messages"][0]["text"], "keep b")
        self.add(self.other, "removed before explicit flush")
        shutil.rmtree(self.other)
        messages.flush()
        self.assertFalse(self.other.exists())

    def test_handoff_write_failure_keeps_old_workspace_authoritative(self):
        self.add(self.repo, "retry a")
        with patch.object(messages.jsonio, "write_text_atomic", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                self.add(self.other, "must not replace a")
        self.assertEqual(messages._cache_path, self.repo / ".the_lab" / "messages.json")
        self.assertGreater(messages._dirty_gen, messages._flushed_gen)
        self.add(self.other, "now b")
        messages.flush()
        self.assertEqual(self.saved(self.repo)["messages"][0]["text"], "retry a")
        self.assertEqual(self.saved(self.other)["messages"][0]["text"], "now b")

    def test_write_through_still_persists_each_active_workspace(self):
        with patch.object(messages, "_WRITE_DELAY", 0):
            self.add(self.repo, "synchronous a")
            self.assertEqual(self.saved(self.repo)["messages"][0]["text"], "synchronous a")
            self.add(self.other, "synchronous b")
            self.assertEqual(self.saved(self.other)["messages"][0]["text"], "synchronous b")
        self.assertIsNone(messages._flush_timer)


if __name__ == "__main__":
    unittest.main()

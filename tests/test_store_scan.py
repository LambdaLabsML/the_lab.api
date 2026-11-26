"""Storage layout and atomic reload contracts for complete metadata scans."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from the_lab.store import Store


class StoreScanTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        self.store = Store(self.repo)

    def write(self, relative, data):
        path = self.store.lab_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def test_mixed_layout_prefers_subfolder_without_reading_shadowed_flat_file(self):
        self.write("3/idea.json", {"id": 3, "description": "fixture"})
        self.write("3/notes.json", [{"text": "fixture note"}])
        flat = self.write("3/1.json", {"status": "failed"})
        self.write("3/2.json", {"status": "completed"})
        self.write("3/1/experiment.json", {"status": "running", "label": "wrong"})
        flat.write_text("{invalid shadowed legacy record")
        self.store._load_all()
        self.assertEqual(list(self.store._experiments), ["3.1", "3.2"])
        self.assertEqual(self.store._experiments["3.1"]["status"], "running")
        self.assertEqual(self.store._experiments["3.1"]["label"], "3.1")
        self.assertEqual(self.store._experiments["3.1"]["script"], ".the_lab/experiments/3/1/script.sh")
        self.assertEqual(self.store._experiments["3.2"]["script"], ".the_lab/experiments/3/2.sh")
        self.assertEqual(self.store.get_notes(3), [{"text": "fixture note"}])

    def test_incomplete_folder_uses_legacy_file_and_empty_ideas_preserve_next_id(self):
        self.write("2/1.json", {"status": "completed"})
        (self.store.lab_dir / "2/1").mkdir()
        (self.store.lab_dir / "8").mkdir()
        (self.store.lab_dir / "ignored").mkdir()
        self.store._load_all()
        self.assertEqual(set(self.store._experiments), {"2.1"})
        self.assertEqual(self.store._exp_by_idea, {2: {"2.1"}, 8: set()})
        self.assertEqual(self.store._next_idea_id, 9)

    def test_corrupt_records_leave_reload_state_and_version_unchanged(self):
        path = self.write("1/1/experiment.json", {"status": "completed"})
        notes = self.write("1/notes.json", [])
        self.store._load_all()
        original = self.store._experiments
        for target, text in ((path, "{"), (path, "[]"), (notes, "{")):
            with self.subTest(record=target.name, invalid=text):
                saved = target.read_text()
                target.write_text(text)
                with self.assertRaises(ValueError):
                    self.store.reload_all()
                self.assertIs(self.store._experiments, original)
                self.assertEqual(self.store.version, 0)
                target.write_text(saved)

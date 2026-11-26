import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from the_lab import sandbox


class SandboxPolicyTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = sandbox.sandbox_config_path(self.root)
        self.policy = {"enabled": True, "allowlist": ["example.test"]}

    def test_policy_changes_preserve_verifier_and_require_current_password(self):
        sandbox.save_sandbox_config(self.root, self.policy, password="first fixture")
        original = self.path.read_bytes()
        for password in ("", "different"):
            with self.assertRaises(PermissionError):
                sandbox.save_sandbox_config(self.root, {"enabled": False}, password=password,
                                            new_password="next fixture")
            self.assertEqual(self.path.read_bytes(), original)
        result = sandbox.save_sandbox_config(self.root, {"enabled": False}, password="first fixture")
        self.assertFalse(result["enabled"])
        self.assertTrue(result["has_disable_password"])
        self.assertNotIn("disable_password_hash", result)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_legacy_policy_rotates_atomically_and_salts_each_password(self):
        self.path.write_text(json.dumps({**self.policy,
            "disable_password_hash": hashlib.sha256(b"legacy").hexdigest()}))
        sandbox.save_sandbox_config(self.root, self.policy, password="legacy")
        first = json.loads(self.path.read_bytes())["disable_password_hash"]
        self.assertTrue(first.startswith("pbkdf2-sha256$"))
        sandbox.save_sandbox_config(self.root, self.policy, password="legacy", new_password="legacy")
        self.assertNotEqual(json.loads(self.path.read_bytes())["disable_password_hash"], first)
        sandbox.save_sandbox_config(self.root, self.policy, password="legacy", new_password="replacement")
        with self.assertRaises(PermissionError):
            sandbox.save_sandbox_config(self.root, self.policy, password="legacy")
        sandbox.save_sandbox_config(self.root, self.policy, password="replacement")

    def test_unreadable_policy_is_not_reset(self):
        self.path.write_text("{")
        with self.assertRaises(ValueError):
            sandbox.save_sandbox_config(self.root, self.policy)
        self.assertEqual(self.path.read_text(), "{")

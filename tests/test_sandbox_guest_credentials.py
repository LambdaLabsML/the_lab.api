"""The sandbox shares the operator's login with agent CLIs instead of copying it.

A refresh spends the stored refresh token; if it landed in a private copy the
operator and every other agent were logged out.  These tests use made-up
credential files only.
"""

import asyncio
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from the_lab import sandbox_guest

FAKE_CLAUDE = {"claudeAiOauth": {"accessToken": "fake-access-0", "refreshToken": "fake-refresh-0"}}
FAKE_CODEX = {"tokens": {"access_token": "fake-access-0", "refresh_token": "fake-refresh-0"}}


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class _Homes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.real_home = root / "real-home"
        self.real_claude = self.real_home / ".claude" / ".credentials.json"
        self.real_codex = self.real_home / ".codex" / "auth.json"
        _write_private(self.real_claude, FAKE_CLAUDE)
        _write_private(self.real_codex, FAKE_CODEX)
        (self.real_home / ".claude" / "settings.json").write_text("{}")
        (self.real_home / ".codex" / "config.toml").write_text('model = "gpt-test"\n')
        self.agent_home = root / "agent-home"
        self.agent_home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def prepare(self, extra_env=None):
        env = {
            "HOME": str(self.real_home),
            "THE_LAB_SANDBOX_TARGET_UID": str(os.getuid()),
            "THE_LAB_SANDBOX_TARGET_GID": str(os.getgid()),
        }
        env.update(extra_env or {})
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR")}
        clean.update(env)
        with patch.dict(os.environ, clean, clear=True), patch(
            "tempfile.mkdtemp", return_value=str(self.agent_home)
        ):
            home = sandbox_guest._prepare_agent_home()
            cred_env, links = sandbox_guest._share_credentials(home)
        return home, cred_env, links


class ShareCredentialsTests(_Homes):
    def test_copied_logins_become_links_to_the_real_files(self):
        home, cred_env, links = self.prepare()
        agent_claude = self.agent_home / ".claude" / ".credentials.json"
        agent_codex = self.agent_home / ".codex" / "auth.json"
        self.assertTrue(agent_claude.is_symlink())
        self.assertTrue(agent_codex.is_symlink())
        self.assertEqual(os.readlink(agent_claude), str(self.real_claude))
        self.assertEqual(os.readlink(agent_codex), str(self.real_codex))
        self.assertEqual(sorted(links), sorted([(str(agent_claude), str(self.real_claude)),
                                                (str(agent_codex), str(self.real_codex))]))
        self.assertEqual(cred_env, {"CLAUDE_SECURESTORAGE_CONFIG_DIR": str(self.real_home / ".claude")})
        # The rest of the home is still a private copy.
        self.assertFalse((self.agent_home / ".claude" / "settings.json").is_symlink())
        self.assertFalse((self.agent_home / ".codex" / "config.toml").is_symlink())

    def test_real_files_keep_mode_600(self):
        # The home's chmod 644 pass follows symlinks; the links must come after it.
        self.prepare()
        self.assertEqual(_mode(self.real_claude), 0o600)
        self.assertEqual(_mode(self.real_codex), 0o600)

    def test_operator_choice_of_claude_dirs_is_respected(self):
        for var in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
            with self.subTest(var=var):
                for p in self.agent_home.iterdir():
                    import shutil
                    shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
                _home, cred_env, _links = self.prepare({var: "/somewhere/else"})
                self.assertNotIn("CLAUDE_SECURESTORAGE_CONFIG_DIR", cred_env)

    def test_no_link_without_a_real_login(self):
        self.real_codex.unlink()
        _home, _env, links = self.prepare()
        self.assertEqual([real for _agent, real in links], [str(self.real_claude)])
        self.assertFalse((self.agent_home / ".codex" / "auth.json").exists())

    @unittest.skipIf(os.getuid() == 0, "root ignores directory permissions")
    def test_no_link_when_the_real_dir_is_not_writable(self):
        os.chmod(self.real_codex.parent, 0o500)
        try:
            _home, _env, links = self.prepare()
        finally:
            os.chmod(self.real_codex.parent, 0o700)
        self.assertNotIn(str(self.real_codex), [real for _agent, real in links])
        self.assertFalse((self.agent_home / ".codex" / "auth.json").is_symlink())

    def test_both_write_styles_land_in_the_real_file(self):
        self.prepare()
        agent_codex = self.agent_home / ".codex" / "auth.json"
        inode = os.stat(self.real_codex).st_ino
        # In place, through the link: same inode, mode untouched.
        with open(agent_codex, "w") as fh:
            fh.write(json.dumps({"tokens": {"refresh_token": "fake-refresh-1"}}))
        self.assertEqual(os.stat(self.real_codex).st_ino, inode)
        self.assertIn("fake-refresh-1", self.real_codex.read_text())
        self.assertEqual(_mode(self.real_codex), 0o600)
        # Codex 0.174 style: resolve the link, temp file beside the target, rename.
        target = Path(os.path.realpath(agent_codex))
        tmp = target.parent / ".auth-test"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps({"tokens": {"refresh_token": "fake-refresh-2"}}))
        os.replace(tmp, target)
        self.assertTrue(agent_codex.is_symlink())
        self.assertIn("fake-refresh-2", agent_codex.read_text())
        self.assertEqual(_mode(self.real_codex), 0o600)


class CredentialGuardTests(_Homes):
    def _naive_save(self, path: Path, data: dict) -> None:
        """Temp file beside the link, renamed over the link (replaces it)."""
        tmp = path.with_name(path.name + ".tmp.test")
        tmp.write_text(json.dumps(data))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def test_replaced_link_is_published_and_restored(self):
        _home, _env, links = self.prepare()
        log = Path(self._tmp.name) / "guard.log"
        guard = sandbox_guest._CredentialGuard(links, str(log))
        agent_claude = self.agent_home / ".claude" / ".credentials.json"
        self._naive_save(agent_claude, {"claudeAiOauth": {"refreshToken": "fake-refresh-9"}})
        self.assertFalse(agent_claude.is_symlink())

        self.assertEqual(guard.check(), 1)
        self.assertTrue(agent_claude.is_symlink())
        self.assertIn("fake-refresh-9", self.real_claude.read_text())
        self.assertEqual(_mode(self.real_claude), 0o600)
        self.assertEqual(guard.check(), 0)
        text = log.read_text()
        self.assertIn("published", text)
        self.assertNotIn("fake-refresh", text)  # never logs contents
        self.assertEqual([p.name for p in self.real_claude.parent.iterdir()
                          if ".lab-" in p.name], [])  # no temp files left

    def test_same_content_only_relinks(self):
        _home, _env, links = self.prepare()
        guard = sandbox_guest._CredentialGuard(links)
        agent_codex = self.agent_home / ".codex" / "auth.json"
        inode = os.stat(self.real_codex).st_ino
        self._naive_save(agent_codex, FAKE_CODEX)
        self.assertEqual(guard.check(), 1)
        self.assertTrue(agent_codex.is_symlink())
        self.assertEqual(os.stat(self.real_codex).st_ino, inode)

    def test_removed_link_is_restored(self):
        _home, _env, links = self.prepare()
        guard = sandbox_guest._CredentialGuard(links)
        agent_codex = self.agent_home / ".codex" / "auth.json"
        agent_codex.unlink()  # e.g. a logout inside the sandbox removes the link only
        self.assertEqual(guard.check(), 1)
        self.assertTrue(agent_codex.is_symlink())
        self.assertTrue(self.real_codex.exists())

    def test_run_makes_a_last_pass_after_stop(self):
        _home, _env, links = self.prepare()
        guard = sandbox_guest._CredentialGuard(links)
        agent_codex = self.agent_home / ".codex" / "auth.json"
        self._naive_save(agent_codex, {"tokens": {"refresh_token": "fake-refresh-last"}})
        stop = threading.Event()
        stop.set()
        guard.run(stop, interval=60)
        self.assertIn("fake-refresh-last", self.real_codex.read_text())
        self.assertTrue(agent_codex.is_symlink())

    def test_run_target_publishes_a_save_made_right_before_exit(self):
        _home, _env, links = self.prepare()
        agent_codex = self.agent_home / ".codex" / "auth.json"
        script = (
            "import os,sys; p=sys.argv[1]; t=p+'.tmp'; "
            "open(t,'w').write('{\"tokens\": {\"refresh_token\": \"fake-refresh-exit\"}}'); "
            "os.replace(t,p)"
        )
        env = dict(os.environ, THE_LAB_SANDBOX_KEEP_ROOT="1")
        guard = sandbox_guest._CredentialGuard(links)
        rc = asyncio.run(sandbox_guest._run_target(
            [sys.executable, "-c", script, str(agent_codex)], env, guard))
        self.assertEqual(rc, 0)
        self.assertIn("fake-refresh-exit", self.real_codex.read_text())
        self.assertEqual(_mode(self.real_codex), 0o600)
        self.assertTrue(agent_codex.is_symlink())


if __name__ == "__main__":
    unittest.main()

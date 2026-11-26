"""Synthetic contracts for the intentionally small public serving surface."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from the_lab.public_demo import create_public_demo
from the_lab import public_demo


class PublicDemoTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"THE_LAB_USER": "", "THE_LAB_PASSWORD": "",
                                          "THE_LAB_PUBLIC_METRICS": "score",
                                          "THE_LAB_CORS_ORIGINS": "",
                                          "THE_LAB_HTTPS_ONLY": "", "THE_LAB_HSTS": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def record(self, relative, data):
        path = self.repo / ".the_lab" / "experiments" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def snapshot(self):
        return {str(path.relative_to(self.repo)): (path.stat().st_mtime_ns,
                path.read_bytes() if path.is_file() else None) for path in self.repo.rglob("*")}

    def test_only_numeric_reviewed_projection_leaves_the_repository(self):
        secret = "synthetic-private-content"
        self.record("1/idea.json", {"title": secret, "notes": [secret], "status": secret})
        self.record("1/1/experiment.json", {"status": "completed", "description": secret,
                    "metrics": {"score": 0.75, "private_metric": 999}, "meta": {"token": secret},
                    "error": secret, "result": secret, "log": secret})
        self.record("1/2.json", {"status": "running", "metrics": {"score": 0.5}})
        self.record("1/3/experiment.json", {"status": secret, "metrics": {"score": secret}})
        before = self.snapshot()
        with TestClient(create_public_demo(self.repo)) as client:
            response = client.get("/api/v1/public/summary", headers={"X-Agent-Id": secret})
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["ideas"], 1)
            self.assertEqual(data["experiments"], 3)
            self.assertEqual(data["statuses"]["completed"], 1)
            self.assertEqual(data["statuses"]["running"], 1)
            self.assertEqual(data["statuses"]["other"], 1)
            self.assertEqual(data["metrics"], [{"number": 1, "count": 2, "points": [0.5, 0.75], "min": 0.5, "max": 0.75}])
            for private in (secret, "private_metric", '"score"', "_notifications", "999"):
                self.assertNotIn(private, response.text)
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Experiment overview", page.text)
            self.assertIn("/api/v1/public/summary", page.text)
            self.assertNotIn("__CSP_NONCE__", page.text)
            self.assertIn("script-src 'nonce-", page.headers["content-security-policy"])
            self.assertEqual(client.head("/").content, b"")
        self.assertEqual(self.snapshot(), before)

    def test_every_unreviewed_route_method_and_socket_is_closed(self):
        with TestClient(create_public_demo(self.repo)) as client:
            for path in ("/docs", "/openapi.json", "/redoc", "/api/v1/docs", "/api/v1/config",
                         "/api/v1/files/anything", "/api/v1/ideas", "/api/v1/experiments",
                         "/api/v1/messages", "/api/v1/wait", "/api/v1/agents", "/assets/example.js",
                         "/future-private-route", "/.git/config"):
                with self.subTest(path=path):
                    self.assertEqual(client.get(path).status_code, 404)
            for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                for path in ("/", "/api/v1/public/summary", "/api/v1/ideas"):
                    with self.subTest(method=method, path=path):
                        self.assertEqual(client.request(method, path).status_code, 405)
            for path in ("/api/v1/ws", "/api/v1/events", "/api/v1/messages/ws", "/future-socket"):
                with self.subTest(socket=path), self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(path):
                        pass
            self.assertNotIn("access-control-allow-origin", client.get("/", headers={"Origin": "https://elsewhere.invalid"}).headers)
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_authentication_does_not_change_public_route_set(self):
        with patch.dict(os.environ, {"THE_LAB_USER": "viewer", "THE_LAB_PASSWORD": "synthetic-pass"}):
            with TestClient(create_public_demo(self.repo)) as client:
                self.assertEqual(client.get("/").status_code, 401)
                auth = ("viewer", "synthetic-pass")
                self.assertEqual(client.get("/", auth=auth).status_code, 200)
                self.assertEqual(client.get("/api/v1/config", auth=auth).status_code, 404)
                self.assertEqual(client.post("/api/v1/ideas", auth=auth).status_code, 405)
        with patch.dict(os.environ, {"THE_LAB_USER": "viewer"}):
            with TestClient(create_public_demo(self.repo)) as client:
                self.assertEqual(client.get("/").status_code, 503)

    def test_unselected_invalid_and_symlinked_records_cannot_expand_projection(self):
        self.record("1/idea.json", {})
        for seq, score in enumerate((True, "0.8", [1], {"value": 1}, float("inf"), float("nan")), 1):
            self.record(f"1/{seq}/experiment.json", {"status": ["completed"], "metrics": {"score": score}})
        path = self.record("1/7/experiment.json", {"status": "completed", "metrics": {"score": 42}})
        (path.parent.parent / "8").symlink_to(path.parent, target_is_directory=True)
        (path.parent.parent / "9.json").symlink_to(path)
        with TestClient(create_public_demo(self.repo)) as client:
            data = client.get("/api/v1/public/summary").json()
            self.assertEqual(data["experiments"], 7)
            self.assertEqual(data["metrics"][0]["points"], [42])
        with patch.dict(os.environ, {"THE_LAB_PUBLIC_METRICS": ""}):
            with TestClient(create_public_demo(self.repo)) as client:
                self.assertEqual(client.get("/api/v1/public/summary").json()["metrics"], [])

    def test_canonical_import_selects_demo_before_any_private_initialization(self):
        self.record("1/idea.json", {"title": "synthetic-private-content"})
        before = self.snapshot()
        code = """
import os, sys
# CLI helpers may import shared dependencies before the demo flag is selected.
from the_lab import deps
os.environ['THE_LAB_DEMO'] = '1'
from the_lab.app import app
from starlette.testclient import TestClient
assert 'the_lab.private_app' not in sys.modules
with TestClient(app) as client:
    assert client.get('/api/v1/public/summary').status_code == 200
    assert client.get('/api/v1/config').status_code == 404
assert deps.bindings.optional_store is None
"""
        env = {**os.environ, "THE_LAB_REPO": str(self.repo), "THE_LAB_DEMO": "0",
               "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.repo / ".git").exists())

    def test_source_and_response_sizes_are_bounded(self):
        self.record("1/idea.json", {})
        for seq in range(1, 7):
            self.record(f"1/{seq}/experiment.json", {"status": "completed", "metrics": {"score": seq}})
        with patch.object(public_demo, "_MAX_RECORDS", 3), patch.object(public_demo, "_MAX_POINTS", 2):
            with TestClient(create_public_demo(self.repo)) as client:
                data = client.get("/api/v1/public/summary").json()
                self.assertEqual(data["experiments"], 3)
                self.assertTrue(data["truncated"])
                self.assertEqual(len(data["metrics"][0]["points"]), 2)
        with patch.object(public_demo, "_MAX_SOURCE_BYTES", 1):
            with TestClient(create_public_demo(self.repo)) as client:
                data = client.get("/api/v1/public/summary").json()
                self.assertTrue(data["truncated"])
                self.assertEqual(data["experiments"], 0)

    def test_cli_demo_startup_preserves_legacy_repository_files_and_directories(self):
        (self.repo / ".git").mkdir()
        (self.repo / ".gitignore").write_text(".the_lab/\n")
        before = self.snapshot()
        code = """
import os, sys
from unittest.mock import patch
from starlette.testclient import TestClient
from the_lab import cli, deps

def serve(target, **kwargs):
    assert target == 'the_lab.app:app'
    from the_lab.app import app
    assert 'the_lab.private_app' not in sys.modules
    with TestClient(app) as client:
        assert client.get('/').status_code == 200
        assert client.get('/api/v1/public/summary').json()['experiments'] == 0
        assert client.get('/api/v1/config').status_code == 404

with patch('uvicorn.run', side_effect=serve) as run, patch.object(cli, '_build_dashboard', side_effect=AssertionError('demo build')), patch.object(cli, 'cmd_init', side_effect=AssertionError('demo init')):
    cli.main(['serve', '--repo', os.environ['THE_LAB_REPO'], '--no-input'] + sys.argv[1:])
    run.assert_called_once()
assert deps.bindings.optional_store is None
"""
        for flag in (True, False):
            with self.subTest(explicit_demo_flag=flag):
                env = {**os.environ, "THE_LAB_REPO": str(self.repo), "THE_LAB_DEMO": "0" if flag else "1",
                       "PYTHONDONTWRITEBYTECODE": "1", "XDG_CONFIG_HOME": str(self.repo / "absent-config")}
                result = subprocess.run([sys.executable, "-c", code] + (["--demo"] if flag else []),
                                        env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.snapshot(), before)

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from the_lab.local_access import is_local_operator


class OperatorSecurityTests(TestCase):
    def test_only_direct_loopback_is_trusted_without_login(self):
        scope = {"scheme": "http", "client": ("127.0.0.1", 12345),
                 "headers": [(b"host", b"localhost:8000")]}
        self.assertTrue(is_local_operator(scope))
        for peer, headers in [
            ("203.0.113.1", [(b"host", b"localhost:8000")]),
            ("127.0.0.1", [(b"host", b"lab.example")]),
            ("127.0.0.1", [*scope["headers"], (b"x-forwarded-for", b"127.0.0.1")]),
            ("127.0.0.1", [*scope["headers"], (b"origin", b"https://lab.example")]),
        ]:
            with self.subTest(peer=peer, headers=headers):
                self.assertFalse(is_local_operator(dict(scope, client=(peer, 1), headers=headers)))

    def test_private_operator_routes_gate_remote_requests_before_body_and_agent_lookup(self):
        from the_lab import private_app
        client = TestClient(private_app.app, client=("203.0.113.10", 1), base_url="https://lab.example")
        self.addCleanup(client.close)
        with patch.multiple(private_app, _AUTH_ENABLED=False, _AUTH_USER="", _AUTH_PASSWORD=""), \
             patch("the_lab.agents.lookup_agent", side_effect=AssertionError("premature lookup")):
            for path in ("/openapi.json", "/api/v1/prompts", "/api/v1/sandbox"):
                self.assertEqual(client.get(path, headers={"X-Agent-Id":"fixture"}).status_code, 403)
            self.assertEqual(client.put("/api/v1/sandbox", json={}).status_code, 403)

    def test_credentials_scope_operational_routes_and_docs(self):
        from base64 import b64encode
        from the_lab import private_app
        expected = b64encode(b"test:operator fixture").decode()
        client = TestClient(private_app.app, base_url="https://lab.example")
        self.addCleanup(client.close)
        with patch.multiple(private_app, _AUTH_ENABLED=True, _AUTH_USER="test",
                            _AUTH_PASSWORD="operator fixture", _AUTH_EXPECTED=expected, create=True), \
             patch.object(private_app._token_registry, "is_valid", return_value=True):
            with patch("the_lab.agents.lookup_agent", side_effect=AssertionError("premature lookup")):
                self.assertEqual(client.get("/api/v1/health", headers={"X-Agent-Id": "fixture"}).json(),
                                 {"status": "ok"})
                self.assertEqual(client.get("/assets/missing.js", headers={"X-Agent-Id": "fixture"}).status_code, 401)
            for path in ("/openapi.json", "/docs", "/redoc"):
                self.assertEqual(client.get(path).status_code, 401)
                self.assertEqual(client.get(path, headers={"Authorization":"Bearer fixture"}).status_code, 403)
                self.assertEqual(client.get(path, auth=("test", "operator fixture")).status_code, 200)
            for path in ("/api/v1/prompts/worker", "/api/v1/sandbox"):
                self.assertEqual(client.put(path, json={}).status_code, 401)
                self.assertEqual(client.put(path, json={}, headers={"Authorization":"Bearer fixture"}).status_code, 403)

    def test_telemetry_only_retains_route_templates_and_numeric_paging(self):
        from fastapi import FastAPI
        from the_lab.api_telemetry import ApiTelemetryMiddleware
        from the_lab.stats import ApiStats

        with TemporaryDirectory() as folder:
            stats = ApiStats(Path(folder) / "stats.json")
            app = FastAPI()
            app.add_middleware(ApiTelemetryMiddleware, stats=stats)

            @app.post("/api/v1/records/{label}")
            def record(label: str):
                return {"ok": True}

            with TestClient(app) as client:
                response = client.post("/api/v1/records/private-label", params={"limit": "4", "text": "private-query"},
                                       json={"text": "private-content"})
                self.assertEqual(response.status_code, 200)
                client.get("/api/v1/unknown-private-path")
            missing, known = stats.get_history()
            self.assertEqual((known["path"], known["query"], known["body"]), ("/api/v1/records/{id}", "limit=4", ""))
            self.assertEqual(missing["path"], "/api/v1/{unmatched}")
            stats.flush()
            self.assertNotIn("private-", (Path(folder) / "stats.json").read_text())

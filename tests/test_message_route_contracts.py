"""Request-boundary checks for message references and disappearing threads."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from the_lab.app_services import bindings
from the_lab.routes import messages as routes


class MessageRouteContractTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        app = FastAPI()

        @app.middleware("http")
        async def isolated_repo(request, call_next):
            with bindings.override(repo_dir=self.repo):
                return await call_next(request)

        app.include_router(routes.router)
        self.client = TestClient(app)

    def test_non_scalar_message_references_keep_client_error_status(self):
        for value in (None, [], {}, 1.5):
            with self.subTest(value=value):
                response = self.client.post("/api/v1/messages", json={
                    "to": "all", "text": "A reference",
                    "references": [{"kind": "message", "id": value}],
                })
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn("message ID", response.json()["detail"])

    def test_thread_disappearing_after_visibility_check_returns_not_found(self):
        with patch.object(routes.messages_mod, "thread_visible", return_value=True), \
                patch.object(routes.messages_mod, "thread_meta", return_value=None):
            response = self.client.get("/api/v1/threads/1/state")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "Thread not found")

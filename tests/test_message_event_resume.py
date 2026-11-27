"""Exercise HTTP cursor contracts used by reconnecting MCP listeners."""
import unittest
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from the_lab.routes import operational
from the_lab.routes.operational import router
from the_lab.ws import Broadcaster


class EventResumeTests(unittest.TestCase):
    def setUp(self):
        self.events = Broadcaster()
        self.events.broadcast({"type": "message_received", "id": 1})
        self.events.broadcast({"type": "experiment_finished", "label": "1.1"})
        self.events.broadcast({"type": "message_received", "id": 2})
        self.patch = patch("the_lab.ws.broadcaster", self.events)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def test_explicit_resume_and_header(self):
        for url, headers in [
            ("?after_seq=1&timeout=0", {}),
            ("?timeout=0", {"Last-Event-ID": "1"}),
        ]:
            result = self.client.get("/api/v1/events" + url, headers=headers).json()
            self.assertEqual([e["seq"] for e in result["events"]], [2, 3])
            self.assertEqual(result["seq"], 3)

    def test_tail_does_not_replay_old_messages(self):
        result = self.client.get("/api/v1/events?tail=true&timeout=0").json()
        self.assertEqual(result["events"], [])
        self.assertEqual(result["seq"], 3)

    def test_filtered_empty_response_advances_cursor(self):
        result = self.client.get(
            "/api/v1/events?since=0&types=never&timeout=0.01").json()
        self.assertEqual(result["events"], [])
        self.assertEqual(result["seq"], 3)

    def test_explicit_cursor_wins_over_header(self):
        result = self.client.get("/api/v1/events?after_seq=3&timeout=0",
                                 headers={"Last-Event-ID": "0"}).json()
        self.assertEqual(result["events"], [])

    def test_bad_header_is_rejected(self):
        result = self.client.get("/api/v1/events?timeout=0",
                                 headers={"Last-Event-ID": "broken"})
        self.assertEqual(result.status_code, 422)

    def test_recent_bootstrap_matches_socket_ring_and_explicit_zero_keeps_journal(self):
        with TemporaryDirectory() as tmp:
            journal = Path(tmp) / 'events.jsonl'
            journal.write_text(''.join(json.dumps({'type': 'message_received', 'seq': seq,
                                                  'text': 'api_key=private-fixture'}) + '\n'
                                       for seq in range(1, 701)))
            self.events.attach_journal(journal, read_only=True)
            with patch.object(self.events, 'replay_with_journal', side_effect=AssertionError('journal bootstrap')):
                result = self.client.get('/api/v1/events?recent=true&timeout=0').json()
            self.assertEqual([event['seq'] for event in result['events']], list(range(201, 701)))
            self.assertEqual((result['seq'], result['oldest']), (700, 201))
            self.assertNotIn('private-fixture', json.dumps(result))
            for cursor in ('since=0', 'after_seq=0'):
                explicit = self.client.get('/api/v1/events?' + cursor + '&timeout=0').json()
                self.assertEqual([event['seq'] for event in explicit['events']], list(range(1, 701)))

    def test_recent_bootstrap_anchors_even_without_retained_events(self):
        self.events._ring.clear()
        result = self.client.get('/api/v1/events?recent=true&timeout=0').json()
        self.assertEqual((result['events'], result['seq']), ([], 3))

    def test_event_during_bootstrap_publication_is_available_to_next_resume(self):
        encode = operational.json_bytes

        def during_encoding(value):
            self.events.broadcast_soon({'type': 'probe', 'value': 'during-publication'})
            return encode(value)

        with patch.object(operational, 'json_bytes', side_effect=during_encoding):
            result = self.client.get('/api/v1/events?recent=true&timeout=0').json()
        resumed = self.client.get(f"/api/v1/events?since={result['seq']}&timeout=0").json()
        self.assertEqual([event['value'] for event in resumed['events']], ['during-publication'])


class EventPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_historical_redaction_and_encoding_leave_other_requests_runnable(self):
        import httpx
        events = Broadcaster()
        events.broadcast({'type': 'probe', 'text': 'Bearer private-fixture'})
        entered, release = threading.Event(), threading.Event()
        original = operational.client_data

        def slow_projection(value):
            entered.set()
            if not release.wait(3):
                raise AssertionError('publication blocked the event loop')
            return original(value)

        app = FastAPI()
        app.include_router(router)

        @app.get('/probe')
        async def probe():
            return {'ok': True}

        with patch('the_lab.ws.broadcaster', events), patch.object(operational, 'client_data', slow_projection):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
                replay = asyncio.create_task(client.get('/api/v1/events?after_seq=0&timeout=0'))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    response = await asyncio.wait_for(client.get('/probe'), 1)
                    self.assertEqual(response.json(), {'ok': True})
                    self.assertFalse(replay.done())
                finally:
                    release.set()
                response = await replay
                self.assertNotIn('private-fixture', response.text)

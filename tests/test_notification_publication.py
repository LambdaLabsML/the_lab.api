"""Notification publication redacts complete sources and preserves delivery state."""
import subprocess
import sys


def test_notification_http_and_socket_publication_use_the_same_safe_preview():
    script = r'''
import asyncio
import hashlib
import json
import os
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

with TemporaryDirectory() as tmp:
    os.environ['THE_LAB_REPO'] = tmp
    os.environ['THE_LAB_STATE_DIR'] = tmp + '/state'
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from starlette.responses import JSONResponse
    from the_lab import app as server, messages
    from the_lab.client_views import ClientViewRoute, send_client_json
    from the_lab.response_views import conditional_json

    server._DEMO = False
    server._notif_seen_cache = {agent: set() for agent in ('http', 'append', 'socket', 'conditional')}
    url = 'https://user:' + 'synthetic-private-credential-' * 12 + '@example.test/resource'
    suggested = [{'id': 1, 'description': url, 'priority': 'normal'}]
    originals = {}
    for agent in ('http', 'append', 'socket', 'conditional'):
        originals[agent] = messages.add_message(server.REPO_DIR, from_agent=url,
            from_role=None, to='agent:' + agent, text=url)

    app = FastAPI()
    app.router.route_class = ClientViewRoute
    app.middleware('http')(server.inject_notifications)

    @app.middleware('http')
    async def identify(request, call_next):
        request.state.agent_id = request.headers.get('X-Agent-Id')
        return await call_next(request)

    app.add_api_route('/api/v1/notifications', server.get_notifications)

    @app.get('/api/v1/entity')
    def entity():
        return JSONResponse({'ok': True}, headers={
            'ETag': '"original"', 'Last-Modified': 'Mon, 01 Jan 2024 00:00:00 GMT',
            'Content-MD5': 'original', 'Digest': 'original', 'Content-Digest': 'original',
            'Repr-Digest': 'original', 'Cache-Control': 'private, no-cache',
            'Vary': 'Authorization, X-Agent-Id',
        })

    @app.get('/api/v1/conditional')
    def conditional(request: Request):
        return conditional_json(request, {'ok': True})

    with patch.object(server.store, 'list_ideas', return_value=suggested), \
         patch.object(server.store, 'list_experiments_by_status', return_value=[]), \
         patch('the_lab.agents.list_agents', return_value=[]), \
         patch('the_lab.agents.list_past_agents', return_value=[]), \
         patch('the_lab.agents.lookup_agent', return_value={'role': 'worker'}), \
         patch.object(server, '_should_emit_api_call', return_value=False):
        with TestClient(app) as client:
            explicit = client.get('/api/v1/notifications', headers={'X-Agent-Id': 'http'})
            assert explicit.status_code == 200, explicit.text
            direct_notifications = explicit.json()['notifications']
            assert len(direct_notifications) == 2, direct_notifications
            assert 'synthetic-private' not in explicit.text, explicit.text
            assert '[REDACTED]' in explicit.text
            assert client.get('/api/v1/notifications', headers={'X-Agent-Id': 'http'}).json() == {'notifications': []}

            appended = client.get('/api/v1/entity', headers={'X-Agent-Id': 'append'})
            appended_notifications = appended.json()['_notifications']
            assert len(appended_notifications) == 2, appended.text
            assert 'synthetic-private' not in appended.text, appended.text
            assert appended.headers['content-length'] == str(len(appended.content))
            assert appended.headers['cache-control'] == 'private, no-cache'
            assert appended.headers['vary'] == 'Authorization, X-Agent-Id'
            for header in ('etag', 'last-modified', 'content-md5', 'digest', 'content-digest', 'repr-digest'):
                assert header not in appended.headers, (header, appended.headers)
            untouched = client.get('/api/v1/entity', headers={'X-Agent-Id': 'append'})
            assert untouched.json() == {'ok': True}
            assert untouched.headers['etag'] == '"original"'

            first = client.get('/api/v1/conditional')
            expected = 'W/"' + hashlib.blake2b(first.content, digest_size=16).hexdigest() + '"'
            assert first.headers['etag'] == expected
            unchanged = client.get('/api/v1/conditional', headers={'If-None-Match': expected, 'X-Agent-Id': 'conditional'})
            assert unchanged.status_code == 200, unchanged.text
            assert unchanged.json()['unchanged'] is True
            assert len(unchanged.json()['_notifications']) == 2
            assert 'synthetic-private' not in unchanged.text
            assert 'etag' not in unchanged.headers
            assert client.get('/api/v1/conditional', headers={'If-None-Match': expected}).status_code == 304

        req = Request({'type': 'http', 'headers': []})
        req.state.agent_id = 'socket'
        socket_notifications = server.build_notifications(req)
        frame = Mock()
        frame.send_json = AsyncMock()
        asyncio.run(send_client_json(frame, {'notifications': socket_notifications}))
        socket_payload = frame.send_json.call_args.args[0]
        assert len(socket_payload['notifications']) == 2
        assert 'synthetic-private' not in json.dumps(socket_payload)
        # Per-agent ids differ, but both publishers use identical safe text.
        assert [n['message'] for n in direct_notifications] == [n['message'] for n in socket_notifications]

        for agent, original in originals.items():
            stored = messages.get_message(server.REPO_DIR, original['id'])
            assert stored['text'] == url
            assert agent not in stored.get('read_by', [])
            assert agent not in stored.get('delivered_by', [])
            assert agent in stored.get('notified_by', [])
'''
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr

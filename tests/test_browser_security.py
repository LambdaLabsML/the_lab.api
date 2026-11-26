"""Browser boundaries using in-process ASGI fixtures, never live services."""
import base64
import os
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
from starlette.responses import HTMLResponse, Response
from starlette.websockets import WebSocketDisconnect

from the_lab.browser_security import (
    BrowserSessions, DEFAULT_CSP, FILE_CSP, canonical_origin, configured_origins,
    wrap_browser_security,
)


class BrowserSecurityTests(unittest.TestCase):
    def fixture(self, *, origins='', https_only=False, hsts=False):
        app = FastAPI()

        @app.get('/')
        def index():
            return HTMLResponse('<h1>Fixture</h1>')

        @app.post('/')
        def mutate():
            return {'saved': True}

        @app.get('/api/v1/files/artifacts/figure.svg')
        def svg():
            return Response('<svg/>', media_type='image/svg+xml')

        with patch.dict(os.environ, {
            'THE_LAB_CORS_ORIGINS': origins,
            'THE_LAB_HTTPS_ONLY': str(int(https_only)),
            'THE_LAB_HSTS': str(int(hsts)),
        }):
            return TestClient(wrap_browser_security(app), base_url='http://localhost', client=('127.0.0.1', 50001))

    def test_malformed_authorities_never_enter_origin_policy_or_csp(self):
        for host in ('localhost;script-src', 'localhost,foreign.example',
                     "localhost'", 'localhost%3Bunsafe', '[::1%zone;unsafe]'):
            self.assertIsNone(canonical_origin('http://' + host))
            response = self.fixture().get('/', headers={'Host': host})
            self.assertEqual(response.headers['content-security-policy'], DEFAULT_CSP)
            self.assertEqual(self.fixture().post('/', headers={'Host': host, 'Origin': 'http://' + host}).status_code, 403)
        self.assertEqual(canonical_origin('https://[::1]:443'), 'https://[::1]')
        self.assertEqual(canonical_origin('http://localhost:0'), 'http://localhost:0')

    def test_cors_default_denies_reads_and_preflight_credentials(self):
        client = self.fixture()
        response = client.get('/', headers={'Origin': 'https://foreign.example'})
        self.assertNotIn('access-control-allow-origin', response.headers)
        self.assertNotIn('access-control-allow-credentials', response.headers)
        response = client.options('/', headers={'Origin': 'https://foreign.example', 'Access-Control-Request-Method': 'GET'})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('access-control-allow-origin', response.headers)

    def test_explicit_cors_is_read_only_without_ambient_credentials(self):
        client = self.fixture(origins='https://viewer.example')
        self.assertEqual(client.get('/', headers={'Origin': 'https://viewer.example'}).headers['access-control-allow-origin'], 'https://viewer.example')
        preflight = client.options('/', headers={'Origin': 'https://viewer.example', 'Access-Control-Request-Method': 'PUT'})
        self.assertEqual(preflight.status_code, 400)
        self.assertNotIn('access-control-allow-credentials', preflight.headers)
        for origin in ('*', 'https://*', 'https://*.example.org'):
            with self.subTest(origin=origin), patch.dict(os.environ, {'THE_LAB_CORS_ORIGINS': origin}):
                with self.assertRaises(ValueError):
                    configured_origins()

    def test_foreign_simple_browser_mutations_are_denied(self):
        client = self.fixture()
        self.assertEqual(client.post('/', headers={'Origin': 'https://foreign.example'}, content='simple').status_code, 403)
        self.assertEqual(client.post('/', headers={'Origin': 'null'}).status_code, 403)
        self.assertEqual(client.post('/', headers={'Origin': 'http://localhost:0'}).status_code, 403)
        self.assertEqual(client.post('/', headers={'Origin': 'http://localhost'}).status_code, 200)
        self.assertEqual(client.post('/').status_code, 200)

    def test_headers_cover_pages_errors_and_inline_files(self):
        client = self.fixture()
        for path in ('/', '/absent'):
            response = client.get(path)
            self.assertEqual(response.headers['content-security-policy'], DEFAULT_CSP.replace("connect-src 'self'", "connect-src 'self' ws://localhost"))
            self.assertEqual(response.headers['x-frame-options'], 'SAMEORIGIN')
            self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
            self.assertEqual(response.headers['referrer-policy'], 'no-referrer')
            self.assertIn('camera=()', response.headers['permissions-policy'])
            self.assertNotIn('strict-transport-security', response.headers)
        self.assertEqual(client.get('/api/v1/files/artifacts/figure.svg').headers['content-security-policy'], FILE_CSP)
        self.assertIn("script-src 'none'", FILE_CSP)

    def test_https_only_refuses_insecure_websocket_handshakes(self):
        app = FastAPI()

        @app.websocket('/socket')
        async def socket(websocket: WebSocket):
            await websocket.accept()
            await websocket.send_text('connected')
            await websocket.close()

        with patch.dict(os.environ, {'THE_LAB_HTTPS_ONLY': '1', 'THE_LAB_CORS_ORIGINS': ''}):
            client = TestClient(wrap_browser_security(app))
        with self.assertRaises(WebSocketDisconnect):
            with client.websocket_connect('ws://localhost/socket'):
                pass
        with client.websocket_connect('wss://localhost/socket') as websocket:
            self.assertEqual(websocket.receive_text(), 'connected')

    def test_redirect_and_hsts_require_secure_scheme(self):
        client = self.fixture(https_only=True, hsts=True)
        response = client.get('/?view=chart', follow_redirects=False)
        self.assertEqual(response.status_code, 308)
        self.assertEqual(response.headers['location'], 'https://localhost/?view=chart')
        self.assertNotIn('strict-transport-security', response.headers)
        response = client.get('https://localhost/')
        self.assertEqual(response.headers['strict-transport-security'], 'max-age=15552000')
        self.assertIn("connect-src 'self' wss://localhost", response.headers['content-security-policy'])

    def test_documentation_templates_use_fresh_script_nonces(self):
        from fastapi.openapi.docs import get_swagger_ui_html, get_redoc_html, get_swagger_ui_oauth2_redirect_html
        from the_lab.browser_security import documentation_response
        import re
        templates = [
            get_swagger_ui_html(openapi_url='/openapi.json', title='Fixture'),
            get_redoc_html(openapi_url='/openapi.json', title='Fixture', with_google_fonts=False),
            get_swagger_ui_oauth2_redirect_html(),
        ]
        nonces = set()
        for template in templates:
            response = documentation_response(template)
            html = response.body.decode()
            nonce = re.search(r'<script nonce="([^"]+)"', html).group(1)
            self.assertIn(f"script-src 'nonce-{nonce}'", response.headers['content-security-policy'])
            self.assertNotIn("script-src 'unsafe-inline'", response.headers['content-security-policy'])
            self.assertNotRegex(html, r'<script(?! nonce=)')
            self.assertEqual(response.headers['cache-control'], 'no-store')
            nonces.add(nonce)
        self.assertEqual(len(nonces), 3)


class BrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.sessions = BrowserSessions()
        self.basic = base64.b64encode(b'fixture-user:fixture-password').decode()
        app = FastAPI()

        @app.post('/session')
        def session(request: Request):
            if request.headers.get('authorization') != f'Basic {self.basic}':
                return Response(status_code=401)
            response = Response(status_code=204)
            self.sessions.set_cookie(response, request)
            return response

        @app.websocket('/api/v1/ws')
        async def socket(websocket: WebSocket):
            if not self.sessions.websocket_allowed(websocket, auth_enabled=True, expected=self.basic):
                await websocket.close(code=1008)
                return
            await websocket.accept()
            await websocket.send_json({'connected': True})
            await websocket.close()

        self.client = TestClient(app, base_url='http://localhost', client=('127.0.0.1', 50001))

    def denied(self, path='/api/v1/ws', **kwargs):
        with self.assertRaises(WebSocketDisconnect) as error:
            with self.client.websocket_connect('ws://localhost' + path, **kwargs):
                pass
        self.assertEqual(error.exception.code, 1008)

    def test_browser_cookie_http_only_and_same_origin(self):
        response = self.client.post('/session', headers={'Authorization': f'Basic {self.basic}'})
        cookie = response.headers['set-cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=strict', cookie)
        self.assertIn('Path=/api/v1', cookie)
        self.assertNotIn(self.basic, cookie)
        with self.client.websocket_connect('ws://localhost/api/v1/ws', headers={'Origin': 'http://localhost'}) as ws:
            self.assertEqual(ws.receive_json(), {'connected': True})
        self.denied(headers={'Origin': 'https://foreign.example'})
        self.denied()  # browser cookies alone never authorize native clients
        response = self.client.post('https://localhost/session', headers={'Authorization': f'Basic {self.basic}'})
        self.assertIn('Secure', response.headers['set-cookie'])

    def test_native_header_works_but_credential_query_does_not(self):
        self.denied('/api/v1/ws?token=' + self.basic)
        headers = {'Authorization': f'Basic {self.basic}'}
        with self.client.websocket_connect('ws://localhost/api/v1/ws', headers=headers) as ws:
            self.assertTrue(ws.receive_json()['connected'])
        self.denied(headers={**headers, 'Origin': 'null'})
        self.denied(headers={**headers, 'Origin': 'https://foreign.example'})

    def test_sessions_expire_and_do_not_survive_restart_or_tampering(self):
        token = self.sessions.issue()
        self.assertTrue(self.sessions.valid(token))
        self.assertFalse(BrowserSessions().valid(token))
        self.assertFalse(self.sessions.valid(token[:-1] + ('a' if token[-1] != 'a' else 'b')))
        with patch('the_lab.browser_security.time.time', return_value=time.time() + 3601):
            self.assertFalse(self.sessions.valid(token))
        for malformed in ('', '.', 'a.b.c', 'x' * 257):
            self.assertFalse(self.sessions.valid(malformed))


class PrivateSocketConfigurationTests(unittest.TestCase):
    def test_partial_login_configuration_refuses_every_private_socket(self):
        from the_lab import private_app
        app = FastAPI()
        app.websocket('/api/v1/ws')(private_app.ws_endpoint)
        app.websocket('/api/v1/artifacts/collab')(private_app.artifacts_collab_endpoint)
        app.websocket('/api/v1/messages/ws')(private_app.messages_ws_endpoint)
        client = TestClient(app, client=('127.0.0.1', 50001))
        for username, password in (('fixture-user', ''), ('', 'fixture-password')):
            with patch.object(private_app, '_AUTH_ENABLED', False), \
                 patch.object(private_app, '_AUTH_USER', username), \
                 patch.object(private_app, '_AUTH_PASSWORD', password), \
                 patch.object(private_app, '_DEMO', False):
                for path in ('/api/v1/ws', '/api/v1/artifacts/collab', '/api/v1/messages/ws?agent_id=fixture'):
                    with self.assertRaises(WebSocketDisconnect) as error:
                        with client.websocket_connect('ws://localhost' + path):
                            pass
                    self.assertEqual(error.exception.code, 1008)


if __name__ == '__main__':
    unittest.main()

"""Real CLI transport checks using only disposable demo repositories."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest


_ROOT = Path(__file__).resolve().parents[1]
_LAUNCH = """
import os, sys
from pathlib import Path
from the_lab import public_demo
original = public_demo.create_public_demo
def observed_demo(*args, **kwargs):
    app = original(*args, **kwargs)
    async def observe(scope, receive, send):
        if scope['type'] == 'http':
            with Path(os.environ['TRANSPORT_CALLS']).open('a') as calls:
                calls.write(scope['method'] + ' ' + scope['path'] + '\\n')
        await app(scope, receive, send)
    return observe
public_demo.create_public_demo = observed_demo
from the_lab.cli import main
main(sys.argv[1:])
"""


@unittest.skipUnless(shutil.which('openssl'), 'openssl is required for the temporary TLS certificate')
class TLSRedirectCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix='the-lab-transport-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        (self.repo / '.git').mkdir(parents=True)
        self.calls = self.root / 'application-calls'
        self.cert, self.key = self.root / 'cert.pem', self.root / 'key.pem'
        subprocess.run([
            'openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
            '-nodes', '-keyout', str(self.key), '-out', str(self.cert), '-days', '1',
            '-subj', '/CN=localhost',
        ], check=True, capture_output=True, timeout=15)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.check_hostname = False
        self.tls.verify_mode = ssl.CERT_NONE

    def unused_port(self, *, sibling=False):
        for _ in range(30):
            with socket.socket() as candidate:
                candidate.bind(('127.0.0.1', 0))
                port = candidate.getsockname()[1]
                if not sibling:
                    return port
                if port == 65535:
                    continue
                try:
                    with socket.socket() as adjacent:
                        adjacent.bind(('127.0.0.1', port + 1))
                    return port
                except OSError:
                    continue
        self.fail('Could not reserve temporary transport test ports')

    def https_get(self, port, path='/api/v1/public/summary'):
        connection = http.client.HTTPSConnection('127.0.0.1', port, context=self.tls, timeout=2)
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    @contextlib.contextmanager
    def server(self, port, *flags):
        env = {key: value for key, value in os.environ.items() if not key.startswith('THE_LAB_')}
        env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / 'config'),
                   PYTHONDONTWRITEBYTECODE='1', TRANSPORT_CALLS=str(self.calls),
                   PYTHONPATH=str(_ROOT))
        with (self.root / 'server.log').open('w+') as log:
            process = subprocess.Popen([
                sys.executable, '-u', '-c', _LAUNCH, 'serve', '--demo', '--no-input',
                '--repo', str(self.repo), '--host', '127.0.0.1', '--port', str(port),
                '--tls-cert', str(self.cert), '--tls-key', str(self.key), *flags,
            ], cwd=self.root, env=env, stdout=log, stderr=subprocess.STDOUT)
            started = False
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if self.https_get(port)[0] == 200:
                            break
                    except (OSError, http.client.HTTPException):
                        time.sleep(0.03)
                else:
                    log.seek(0)
                    self.fail('Demo server did not start:\n' + log.read())
                self.calls.write_text('')
                started = True
                yield
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    returncode = process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
                    self.fail('Demo server did not shut down promptly')
                if started:
                    self.assertIn(returncode, (0, -signal.SIGTERM))

    def plaintext(self, port, request, *, fragmented=False):
        with socket.create_connection(('127.0.0.1', port), timeout=2) as connection:
            connection.settimeout(2)
            if fragmented:
                for fragment in (request[:1], request[1:12], request[12:-2], request[-2:]):
                    connection.sendall(fragment)
                    time.sleep(0.02)
            else:
                connection.sendall(request)
            with http.client.HTTPResponse(connection) as response:
                response.begin()
                return response.status, dict(response.getheaders()), response.read()

    def assert_sibling_available(self, port):
        with socket.socket() as sibling:
            sibling.bind(('127.0.0.1', port + 1))

    def test_default_port_redirects_plaintext_and_serves_tls(self):
        port = self.unused_port(sibling=True)
        with self.server(port):
            self.assert_sibling_available(port)
            status, headers, body = self.plaintext(
                port, f'GET /?view=chart&n=2 HTTP/1.1\r\nHost: localhost:{port}\r\n\r\n'.encode(),
                fragmented=True)
            self.assertEqual(status, 308)
            self.assertEqual(headers['Location'], f'https://localhost:{port}/?view=chart&n=2')
            self.assertEqual(body, b'')
            status, _, _ = self.plaintext(
                port, b'POST /api/v1/public/summary HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4\r\n\r\nbody')
            self.assertEqual(status, 308)
            for request in (b'GET / HTTP/1.1\r\nHost: user@localhost\r\n\r\n',
                            b'GET //elsewhere.invalid/ HTTP/1.1\r\nHost: localhost\r\n\r\n'):
                with self.subTest(request=request):
                    status, headers, _ = self.plaintext(port, request)
                    self.assertEqual(status, 400)
                    self.assertNotIn('Location', headers)
            self.assertEqual(self.calls.read_text(), '')
            status, headers, body = self.https_get(port)
            self.assertEqual(status, 200)
            self.assertIn('strict-transport-security', {key.lower(): value for key, value in headers.items()})
            self.assertEqual(json.loads(body)['experiments'], 0)
            self.assertEqual(self.calls.read_text(), 'GET /api/v1/public/summary\n')
            # A real TLS WebSocket upgrade reaches the demo's intentional
            # rejection, exercising Uvicorn's ordinary upgrade transport.
            from websockets.exceptions import InvalidStatus
            from websockets.sync.client import connect
            with self.assertRaises(InvalidStatus) as rejected:
                with connect(f'wss://127.0.0.1:{port}/api/v1/ws', ssl=self.tls, open_timeout=2):
                    self.fail('The public demo must reject WebSockets')
            self.assertEqual(rejected.exception.response.status_code, 403)
        self.assertEqual(list(self.repo.iterdir()), [self.repo / '.git'])
        self.assertEqual(list((self.repo / '.git').iterdir()), [])

    def test_explicit_zero_keeps_tls_only(self):
        port = self.unused_port(sibling=True)
        with self.server(port, '--http-redirect-port', '0'):
            self.assert_sibling_available(port)
            self.assertEqual(self.https_get(port)[0], 200)
            with socket.create_connection(('127.0.0.1', port), timeout=2) as connection:
                connection.settimeout(2)
                connection.sendall(b'GET / HTTP/1.1\r\nHost: localhost\r\n\r\n')
                try:
                    response = connection.recv(1024)
                except ConnectionResetError:
                    response = b''
                self.assertNotIn(b'Location:', response)
                self.assertNotIn(b'308', response)
            self.assertEqual(self.calls.read_text(), 'GET /api/v1/public/summary\n')

    def test_explicit_alternate_port_redirects_to_tls_port(self):
        port, redirect_port = self.unused_port(), self.unused_port()
        while redirect_port == port:
            redirect_port = self.unused_port()
        with self.server(port, '--http-redirect-port', str(redirect_port)):
            status, headers, _ = self.plaintext(
                redirect_port, b'GET /?from=alternate HTTP/1.1\r\nHost: localhost\r\n\r\n')
            self.assertEqual(status, 308)
            self.assertEqual(headers['Location'], f'https://localhost:{port}/?from=alternate')
            self.assertEqual(self.calls.read_text(), '')
            self.assertEqual(self.https_get(port)[0], 200)


if __name__ == '__main__':
    unittest.main()

"""TLS CLI checks with temporary repositories and mocked server startup."""
import contextlib
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from the_lab import cli
from the_lab.tls_redirect import https_redirect_target


class TransportSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        (self.repo / '.git').mkdir(parents=True)
        env = patch.dict(os.environ, {
            'XDG_CONFIG_HOME': str(Path(self.tmp.name) / 'settings'),
            'THE_LAB_USER': 'fixture-user', 'THE_LAB_PASSWORD': 'fixture-password',
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *arguments):
        cli.main(['serve', '--repo', str(self.repo), '--no-input', *arguments])

    def rejected(self, *arguments):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as error:
            self.run_cli(*arguments)
        self.assertEqual(error.exception.code, 2)
        return errors.getvalue()

    def test_bridge_inherited_local_tls_setting_cannot_weaken_public_tls(self):
        import importlib.util
        import ssl
        path = Path(__file__).parents[1] / 'the_lab/agent_skills/skills/lab_api_mcp.py'
        spec = importlib.util.spec_from_file_location('transport_fixture_mcp', path)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        with patch.dict(os.environ, {'THE_LAB_API_INSECURE': '1'}):
            for url in ('https://lab.example/api/v1', 'http://localhost:8000/api/v1'):
                with patch.object(bridge, 'API_BASE', url):
                    self.assertIsNone(bridge._build_ssl_ctx())
            with patch.object(bridge, 'API_BASE', 'https://localhost:8443/api/v1'):
                self.assertEqual(bridge._build_ssl_ctx().verify_mode, ssl.CERT_NONE)
        with patch.dict(os.environ, {'THE_LAB_USER': 'fixture-user', 'THE_LAB_PASSWORD': 'fixture-secret'}):
            self.assertEqual(bridge._ws_path_qs(17), '/api/v1/ws?since=17')
            self.assertTrue(bridge._event_headers()['Authorization'].startswith('Basic '))

    def test_redirect_authority_and_path_validation(self):
        self.assertEqual(https_redirect_target('lab.example:8080', '/?view=chart', 443), 'https://lab.example/?view=chart')
        self.assertEqual(https_redirect_target('[::1]:8080', '/docs', 8443), 'https://[::1]:8443/docs')
        for host, path in (('user@lab.example', '/'), ('lab.example/path', '/'),
                           ('lab.example', '//foreign.example'), ('lab.example', '/\r\nInjected: value')):
            with self.assertRaises(ValueError):
                https_redirect_target(host, path, 443)

    def test_public_http_and_generated_certificate_are_refused(self):
        for flags in ([], ['--https'], ['--demo'], ['--insecure-public']):
            with patch.object(cli, '_ensure_self_signed_cert') as generate:
                self.assertIn('Public binds require --tls-cert', self.rejected('--host', '0.0.0.0', *flags))
                generate.assert_not_called()

    def test_certificate_flags_are_paired_and_conflicts_rejected(self):
        self.assertIn('provided together', self.rejected('--tls-cert', 'chain.pem'))
        self.assertIn('provided together', self.rejected('--tls-key', 'key.pem'))
        self.assertIn('cannot be combined', self.rejected('--tls-cert', 'chain.pem', '--tls-key', 'key.pem', '--no-https'))
        self.assertIn('Cannot load TLS', self.rejected('--host', '0.0.0.0', '--tls-cert', str(self.repo / 'absent.pem'), '--tls-key', str(self.repo / 'absent.key')))

    def test_provided_tls_is_used_and_enables_hsts(self):
        cert, key = self.repo.parent / 'chain.pem', self.repo.parent / 'key.pem'
        with patch('ssl.SSLContext.load_cert_chain') as load_chain, \
             patch('uvicorn.run') as run, \
             patch.object(cli, '_start_http_redirect', return_value=object()) as redirect, \
             patch.object(cli, '_ensure_self_signed_cert') as generate, \
             contextlib.redirect_stdout(io.StringIO()):
            self.run_cli('--host', '0.0.0.0', '--demo', '--port', '8443',
                         '--tls-cert', str(cert), '--tls-key', str(key), '--http-redirect-port', '8080')
        load_chain.assert_called_once_with(str(cert), str(key))
        self.assertEqual(run.call_args.kwargs['ssl_certfile'], str(cert))
        self.assertEqual(run.call_args.kwargs['ssl_keyfile'], str(key))
        self.assertEqual(os.environ['THE_LAB_HSTS'], '1')
        redirect.assert_called_once_with('0.0.0.0', 8080, 8443)
        generate.assert_not_called()

    def test_tls_defaults_to_same_port_redirect_listener(self):
        cert, key = self.repo.parent / 'chain.pem', self.repo.parent / 'key.pem'
        with patch('ssl.SSLContext.load_cert_chain'), \
             patch('uvicorn.run') as run, \
             patch('the_lab.tls_redirect.RedirectingTLSServer') as server, \
             patch.object(cli, '_start_http_redirect') as redirect, \
             contextlib.redirect_stdout(io.StringIO()):
            self.run_cli('--demo', '--port', '8443', '--tls-cert', str(cert), '--tls-key', str(key))
        config = server.call_args.args[0]
        self.assertEqual(config.app, 'the_lab.app:app')
        self.assertEqual(config.port, 8443)
        self.assertEqual(config.ssl_certfile, str(cert))
        self.assertEqual(config.ssl_keyfile, str(key))
        server.return_value.run.assert_called_once_with()
        redirect.assert_not_called()
        run.assert_not_called()

    def test_explicit_zero_uses_tls_without_a_redirect_listener(self):
        cert, key = self.repo.parent / 'chain.pem', self.repo.parent / 'key.pem'
        with patch('ssl.SSLContext.load_cert_chain'), \
             patch('uvicorn.run') as run, \
             patch('the_lab.tls_redirect.RedirectingTLSServer') as server, \
             patch.object(cli, '_start_http_redirect') as redirect, \
             contextlib.redirect_stdout(io.StringIO()):
            self.run_cli('--demo', '--port', '8443', '--tls-cert', str(cert), '--tls-key', str(key),
                         '--http-redirect-port', '0')
        self.assertEqual(run.call_args.kwargs['ssl_certfile'], str(cert))
        server.assert_not_called()
        redirect.assert_not_called()

    def test_loopback_proxy_can_enable_https_redirect_and_hsts(self):
        with patch('uvicorn.run') as run, contextlib.redirect_stdout(io.StringIO()):
            self.run_cli('--host', '127.0.0.1', '--demo', '--https-only', '--hsts')
        self.assertNotIn('ssl_certfile', run.call_args.kwargs)
        self.assertEqual(os.environ['THE_LAB_HTTPS_ONLY'], '1')
        self.assertEqual(os.environ['THE_LAB_HSTS'], '1')


if __name__ == '__main__':
    unittest.main()

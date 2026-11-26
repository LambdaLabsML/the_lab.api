"""ASGI lifecycle ordering and cleanup remain explicit without on_event hooks."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from the_lab import private_app as server
from the_lab import agents, messages
from the_lab.app_services import ApplicationServices, bind_services, bindings


class LifespanContextTests(IsolatedAsyncioTestCase):
    async def test_startup_body_shutdown_order_and_exception_cleanup(self):
        events = []
        async def start():
            events.append('startup')
        async def stop():
            events.append('shutdown')
        with patch.object(server, 'startup', start), patch.object(server, 'shutdown', stop):
            with self.assertRaisesRegex(RuntimeError, 'body failure'):
                async with server.lifespan(server.app):
                    events.append('body')
                    raise RuntimeError('body failure')
        self.assertEqual(events, ['startup', 'body', 'shutdown'])

    async def test_failed_startup_does_not_run_shutdown_before_startup_completes(self):
        start = AsyncMock(side_effect=RuntimeError('startup failure'))
        stop = AsyncMock()
        with patch.object(server, 'startup', start), patch.object(server, 'shutdown', stop):
            with self.assertRaisesRegex(RuntimeError, 'startup failure'):
                async with server.lifespan(server.app):
                    self.fail('lifespan body must not run after failed startup')
        start.assert_awaited_once()
        stop.assert_not_awaited()

    async def test_named_hooks_preserve_existing_work_and_flush_order(self):
        events = []
        async def reattach():
            events.append('reattach')
        runner = Mock()
        runner.reattach_running = reattach
        stats = Mock()
        stats.flush.side_effect = lambda: events.append('stats flush')
        broadcaster = Mock()
        broadcaster.capture_loop.side_effect = lambda: events.append('capture loop')
        broadcaster.attach_journal.side_effect = lambda *args, **kwargs: events.append('attach journal')
        cleanup = Mock()
        cleanup.start.side_effect = lambda: events.append('cleanup thread')
        with TemporaryDirectory() as temporary:
            repo = Path(temporary)
            with bindings.override(runner=runner, stats=stats, repo_dir=repo), \
                    patch.object(server, '_DEMO', False), \
                    patch.object(server._ws_mod, 'broadcaster', broadcaster), \
                    patch.object(agents, 'prune_dead_agents', side_effect=lambda root: events.append('prune agents') or []), \
                    patch.object(server.threading, 'Thread', return_value=cleanup) as thread, \
                    patch.object(messages, 'flush', side_effect=lambda: events.append('messages flush')):
                async with server.lifespan(server.app):
                    events.append('body')
                self.assertEqual(thread.call_args.kwargs['args'], (repo,))
        self.assertEqual(events, ['capture loop', 'attach journal', 'reattach', 'prune agents',
                                  'cleanup thread', 'body', 'stats flush', 'messages flush'])


class ScopedASGILifespanTests(TestCase):
    def test_testclient_lifespan_uses_the_bound_app_services_once(self):
        events = []
        with TemporaryDirectory() as temporary:
            repo = Path(temporary)
            services = ApplicationServices(Mock(), Mock(), Mock(), repo)
            app = FastAPI(lifespan=server.lifespan)
            bind_services(app, services)
            async def start():
                events.append(('startup', bindings.repo_dir))
            async def stop():
                events.append(('shutdown', bindings.repo_dir))
            with patch.object(server, 'startup', start), patch.object(server, 'shutdown', stop):
                with TestClient(app):
                    self.assertEqual(events, [('startup', repo)])
            self.assertEqual(events, [('startup', repo), ('shutdown', repo)])
        self.assertEqual(server.app.router.on_startup, [])
        self.assertEqual(server.app.router.on_shutdown, [])

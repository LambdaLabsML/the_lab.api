"""Typed dependency ownership, early imports, concurrent scopes and lab caches."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from the_lab import deps
from the_lab.app_services import ApplicationServices, ServiceBindings, bind_services, bindings
from the_lab.routes import experiments, filters, overview
from the_lab.runner import ExperimentRunner
from the_lab.stats import ApiStats
from the_lab.store import Store


class ApplicationServiceTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def services(self, name, score=1):
        root = self.root / name
        store = Store(root)
        idea = store.create_idea(name, [], 'main'); store.save_idea(idea)
        exp = store.create_experiment(idea['id'], name, meta={'safe': {'value': score}})
        store.update_experiment(exp['id'], status='completed', metrics={'score': score}, finished_at='2026-01-01T00:00:00Z')
        return ApplicationServices(store, Mock(spec=ExperimentRunner), ApiStats(root / '.the_lab/api_stats.json'), root)

    def test_uninitialized_access_is_explicit_and_partial_overrides_restore(self):
        local = ServiceBindings()
        with self.assertRaisesRegex(RuntimeError, 'Store dependency is not initialized'):
            _ = local.store
        first, second = self.services('first'), self.services('second')
        local.configure(first)
        with local.override(store=second.store):
            self.assertIs(local.store, second.store)
            self.assertIs(local.runner, first.runner)
            self.assertIs(local.stats, first.stats)
            self.assertEqual(local.repo_dir, first.repo_dir)
        self.assertIs(local.store, first.store)

    def test_concurrent_overrides_are_isolated_and_survive_reconfiguration(self):
        local = ServiceBindings()
        first, second, third = self.services('first'), self.services('second'), self.services('third')
        local.configure(first)

        async def run():
            entered, release = asyncio.Event(), asyncio.Event()
            async def scoped():
                with local.override(store=second.store, repo_dir=second.repo_dir):
                    entered.set(); await release.wait()
                    self.assertIs(local.store, second.store)
                    self.assertEqual(local.repo_dir, second.repo_dir)
            task = asyncio.create_task(scoped())
            await entered.wait()
            self.assertIs(local.store, first.store)
            local.configure(third)
            release.set(); await task
            self.assertIs(local.store, third.store)
        asyncio.run(run())

    def test_nested_app_scopes_use_their_own_services_and_explicit_override_wins(self):
        local = ServiceBindings()
        first, second, replacement = self.services('first'), self.services('second'), self.services('replacement')
        with local.scope(first):
            self.assertIs(local.store, first.store)
            with local.scope(second):
                self.assertIs(local.store, second.store)
            self.assertIs(local.store, first.store)
            with local.override(store=replacement.store):
                with local.scope(second):
                    self.assertIs(local.store, replacement.store)
        self.assertIsNone(local.optional_store)

    def client(self, services):
        app = FastAPI()
        bind_services(app, services)
        app.include_router(overview.router)
        app.include_router(experiments.router)
        app.include_router(filters.router)
        return TestClient(app)

    def test_real_routes_and_etags_separate_same_version_labs(self):
        first, second = self.services('first', 11), self.services('second', 22)
        self.assertEqual(first.store.version, second.store.version)
        a, b = self.client(first), self.client(second)
        for path in ('/api/v1/graph', '/api/v1/chart-data', '/api/v1/dashboard/research-data'):
            one = a.get(path)
            two = b.get(path, headers={'If-None-Match': one.headers.get('etag', '')})
            self.assertEqual((one.status_code, two.status_code), (200, 200))
            self.assertIn('\"first\"', one.text); self.assertNotIn('\"second\"', one.text)
            self.assertIn('\"second\"', two.text); self.assertNotIn('\"first\"', two.text)
            if 'etag' in one.headers:
                self.assertNotEqual(one.headers['etag'], two.headers['etag'])
                self.assertEqual(a.get(path, headers={'If-None-Match': one.headers['etag']}).status_code, 304)
        # Synchronous endpoint workers must see the ASGI app's own binding.
        self.assertEqual(a.get('/api/v1/experiments').json()['experiments'][0]['metrics']['score'], 11)
        self.assertEqual(b.get('/api/v1/experiments').json()['experiments'][0]['metrics']['score'], 22)

    def test_concurrent_vocabulary_publication_never_returns_another_labs_values(self):
        first, second = self.services('alpha', 11), self.services('beta', 22)
        first.store.update_experiment('1.1', tags=['alpha-only'])
        second.store.update_experiment('1.1', tags=['beta-only'])
        a, b = self.client(first), self.client(second)
        first_published, second_published = Event(), Event()

        class InterleavedCache(dict):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                if key == 'entry':
                    if not first_published.is_set():
                        first_published.set()
                        if not second_published.wait(3):
                            raise TimeoutError('second lab did not publish')
                    else:
                        second_published.set()

        with patch.object(filters, '_vocab_cache', InterleavedCache()):
            with ThreadPoolExecutor(max_workers=2) as pool:
                one = pool.submit(a.get, '/api/v1/filters/vocabulary')
                self.assertTrue(first_published.wait(3))
                two = pool.submit(b.get, '/api/v1/filters/vocabulary')
                first_response, second_response = one.result(5), two.result(5)
        self.assertIn('alpha-only', first_response.text)
        self.assertNotIn('beta-only', first_response.text)
        self.assertIn('beta-only', second_response.text)
        self.assertNotIn('alpha-only', second_response.text)

    def test_live_baselines_do_not_cross_lab_or_store_revision(self):
        first, second = self.services('first'), self.services('second')
        first.store.update_experiment('1.1', meta={'scorecard': {'environments': [
            {'id': str(index), 'runs': [{'level_baseline_actions': [index + 1]}]} for index in range(25)]}})
        with bindings.override(store=first.store, repo_dir=first.repo_dir):
            self.assertEqual(len(deps.live_baselines()), 25)
            first.store.update_experiment_if('1.1', expected_status='completed', meta={})
            self.assertEqual(deps.live_baselines(), {})
        with bindings.override(store=second.store, repo_dir=second.repo_dir):
            self.assertEqual(deps.live_baselines(), {})

    def test_idea_paging_restores_opt_in_compaction_without_changing_legacy_shape(self):
        services = self.services('paging')
        services.store.create_experiment(1, 'later', meta={'nested': [1, 2]})
        services.store.update_experiment('1.2', status='completed', metrics={'score': 2}, finished_at='2026-02-01T00:00:00Z')
        client = self.client(services)
        raw = client.get('/api/v1/ideas/1/experiments').json()
        self.assertIsInstance(raw, list)
        self.assertEqual(raw[0]['metrics'], {'score': 1})
        page = client.get('/api/v1/ideas/1/experiments', params={'page': 1, 'page_size': 1}).json()
        self.assertEqual((page['total'], page['total_pages']), (2, 2))
        self.assertEqual(page['experiments'][0]['label'], '1.2')
        self.assertEqual(page['experiments'][0]['metrics'], {'_collapsed': True, '_keys': 1, '_via': 'GET /api/v1/experiments/1.2'})
        clamped = client.get('/api/v1/ideas/1/experiments', params={'page': 0, 'page_size': 0}).json()
        self.assertEqual((clamped['page'], clamped['page_size']), (1, 1))
        self.assertEqual(client.get('/api/v1/ideas/1/experiments', params={'page': 3, 'page_size': 1}).json()['experiments'], [])
        empty = client.get('/api/v1/ideas/999/experiments', params={'page': 1}).json()
        self.assertEqual((empty['total'], empty['total_pages'], empty['experiments']), (0, 0, []))

    def test_collaboration_separates_same_name_documents_and_preserves_flush_ownership(self):
        from the_lab import collab
        self.addCleanup(collab.docs.clear)
        first, second = self.services('first'), self.services('second')
        first_file = first.repo_dir / '.the_lab/artifacts/shared.md'
        second_file = second.repo_dir / '.the_lab/artifacts/shared.md'
        first_file.write_text('alpha'); second_file.write_text('beta')

        async def run():
            with bindings.override(repo_dir=first.repo_dir):
                a = await collab.get_doc('shared.md', first_file)
            with bindings.override(repo_dir=second.repo_dir):
                b = await collab.get_doc('shared.md', second_file)
                self.assertIsNot(a, b)
                self.assertEqual(collab.from_u16(a.text), 'alpha')
                self.assertEqual(collab.from_u16(b.text), 'beta')
                collab.submit_op(a, 'fixture', 'fixture', '#58a6ff', a.version, [{'p': 5, 'i': '-edited'}])
                # A delayed old document must not flush into the current lab.
                await collab.flush_doc(a)
                self.assertEqual(first_file.read_text(), 'alpha-edited')
                self.assertEqual(second_file.read_text(), 'beta')
                self.assertTrue((first.repo_dir / '.the_lab/artifact_edits.jsonl').exists())
                self.assertFalse((second.repo_dir / '.the_lab/artifact_edits.jsonl').exists())
                collab._forget_doc(a)
                self.assertIs(collab.docs[second_file.resolve()], b)
        asyncio.run(run())

    def test_private_app_preserves_module_identity_after_route_preimport(self):
        code = '''
import importlib
from the_lab.routes import experiments, operational, overview
from the_lab import deps
from the_lab.app_services import bindings
assert bindings.optional_store is None
app = importlib.import_module('the_lab.app')
private = importlib.import_module('the_lab.private_app')
assert app is private
assert experiments.bindings is bindings
assert experiments.bindings.store is app.store is deps.application_services().store
assert operational.bindings.stats is app.api_stats
assert overview.bindings.repo_dir is app.REPO_DIR
assert app.app.user_middleware[0].cls.__name__ == 'ServiceScopeMiddleware'
from pathlib import Path
from threading import Thread
owner = app.REPO_DIR / 'owned'
other = app.REPO_DIR / 'other'
owned_staging = owner / '.the_lab/experiments/1/.thelab-pull-stale'
other_staging = other / '.the_lab/experiments/1/.thelab-pull-stale'
owned_staging.mkdir(parents=True)
other_staging.mkdir(parents=True)
worker = Thread(target=app._remove_orphan_pull_staging, args=(owner,))
worker.start(); worker.join(3)
assert not worker.is_alive()
assert not owned_staging.exists()
assert other_staging.exists()
'''
        environment = {**os.environ, 'THE_LAB_REPO': str(self.root / 'startup'), 'THE_LAB_DEMO': '0', 'THE_LAB_USER': '', 'THE_LAB_PASSWORD': ''}
        result = subprocess.run([sys.executable, '-c', code], env=environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

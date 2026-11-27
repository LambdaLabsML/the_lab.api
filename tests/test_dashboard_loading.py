"""Small initial entity index and safe caching for immutable assets."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from the_lab.app_services import bindings
from the_lab.static_assets import DashboardAssets
from the_lab.routes import overview


class DashboardLoadingTests(TestCase):
    def test_reference_index_excludes_metrics_and_caps_idea_previews(self):
        store=Mock()
        store.list_ideas.return_value=[{'id':1,'status':'active','description':'x'*10000,'parent_ids':[]}]
        store.list_all_experiments.return_value=[{'id':2,'label':'1.1','metrics':{'huge':'y'*1000000}}]
        with bindings.override(store=store):
            result=overview.get_reference_index.__wrapped__()
        self.assertEqual(result['labels'],['1.1'])
        self.assertEqual(len(result['nodes'][0]['description']),160)
        self.assertLess(len(json.dumps(result)),500)

    def test_hashed_assets_cache_privately_and_unhashed_assets_do_not_get_immutable(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name in ['index-12345678.js','index.js']:(root/name).write_text('console.log(1)')
            app=FastAPI();app.mount('/assets',DashboardAssets(directory=root))
            with TestClient(app) as client:
                response=client.get('/assets/index-12345678.js')
                self.assertEqual(response.headers['cache-control'],'private, max-age=31536000, immutable')
                unchanged=client.get('/assets/index-12345678.js',headers={'If-None-Match':response.headers['etag']})
                self.assertEqual(unchanged.status_code,304)
                self.assertIn('immutable',unchanged.headers['cache-control'])
                self.assertNotIn('immutable',client.get('/assets/index.js').headers.get('cache-control',''))


class ResearchSnapshotTests(TestCase):
    def setUp(self):
        from the_lab import cache
        from the_lab.store import Store
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root)
        idea = self.store.create_idea('Full searchable description ' * 200, [], 'idea/1')
        self.store.save_idea(idea)
        self.idea_id = idea['id']
        self.label = self.store.create_experiment(self.idea_id, 'Experiment details ' * 200)['label']
        self.store.update_experiment(self.label, status='completed', metrics={'accuracy': 0.8, 'nested': {'score': 0.7}})
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(bindings.override(store=self.store, repo_dir=self.root))
        cache.clear()
        overview._research_data_last = None
        app = FastAPI()
        app.include_router(overview.router)
        self.client = TestClient(app)

    def test_snapshot_shares_full_text_and_preserves_every_chart_field(self):
        response = self.client.get('/api/v1/dashboard/research-data')
        data = response.json()
        self.assertEqual(data['nodes']['description'], [self.store.get_idea(self.idea_id)['description']])
        self.assertNotIn('idea_description', data['experiments'])
        self.assertNotIn('idea_status', data['experiments'])
        legacy = overview._build_chart_data()['experiments'][0]
        restored = {key: values[0] for key, values in data['experiments'].items()}
        self.assertEqual(restored, {k: v for k, v in legacy.items() if k not in ('idea_description', 'idea_status')})
        self.assertEqual(data['running'], {})
        self.assertEqual(response.headers['cache-control'], 'private, no-cache')
        self.assertEqual(response.headers['vary'], 'Accept-Encoding')

    def test_cached_gzip_identity_304_and_store_changes(self):
        with patch.object(overview, '_build_chart_data', wraps=overview._build_chart_data) as build:
            first = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(first.headers['content-encoding'], 'gzip')
            identity = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': 'gzip;q=0'})
            self.assertNotIn('content-encoding', identity.headers)
            self.assertEqual(first.json(), identity.json())
            cached = self.client.get('/api/v1/dashboard/research-data', headers={'If-None-Match': first.headers['etag']})
            self.assertEqual((cached.status_code, cached.content), (304, b''))
            self.assertEqual(build.call_count, 1)
            self.store.update_experiment(self.label, metrics={'accuracy': 0.9})
            changed = self.client.get('/api/v1/dashboard/research-data', headers={'If-None-Match': first.headers['etag']})
            self.assertEqual(changed.status_code, 200)
            self.assertNotEqual(changed.headers['etag'], first.headers['etag'])
            self.assertEqual(changed.json()['experiments']['metrics'][0]['accuracy'], 0.9)

    def test_column_snapshot_redacts_text_and_metric_keys_without_changing_source(self):
        idea_description = 'Full idea password="private-idea"'
        experiment_description = 'Experiment Bearer private-experiment'
        self.store.update_idea(self.idea_id, description=idea_description)
        metrics = {'accuracy': 0.8, 'api_key': 123456789,
                   'context': {'auth_token': 987654321, 'peak': 42}, 'token_count': 17}
        self.store.update_experiment(self.label, description=experiment_description, metrics=metrics)
        expected = None
        for encoding in ('gzip', 'identity', 'gzip'):
            response = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': encoding})
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['nodes']['description'], ['Full idea password="[REDACTED]"'])
            self.assertEqual(data['experiments']['description'], ['Experiment Bearer [REDACTED]'])
            self.assertEqual(data['experiments']['metrics'], [{'accuracy': 0.8, 'context.peak': 42, 'token_count': 17}])
            for secret in ('private-idea', 'private-experiment', '123456789', '987654321'):
                self.assertNotIn(secret, response.text)
            if expected is not None:
                self.assertEqual(data, expected)
            expected = data
        self.assertEqual(self.store.get_idea(self.idea_id)['description'], idea_description)
        self.assertEqual(self.store.get_experiment(self.label)['description'], experiment_description)
        self.assertEqual(self.store.get_experiment(self.label)['metrics'], metrics)

    def test_progress_and_metric_directions_invalidate_snapshot(self):
        self.store.update_experiment(self.label, status='running')
        script = self.store.get_experiment(self.label)['script']
        progress = self.root / script.replace('.sh', '.progress')
        progress.parent.mkdir(parents=True, exist_ok=True)
        progress.write_text('{"accuracy": 0.5}')
        first = self.client.get('/api/v1/dashboard/research-data')
        progress.write_text('{"accuracy": 0.75}')
        changed = self.client.get('/api/v1/dashboard/research-data', headers={'If-None-Match': first.headers['etag']})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()['running']['metrics'][0]['accuracy'], 0.75)
        directions = self.root / '.the_lab' / 'metric_directions.json'
        directions.parent.mkdir(exist_ok=True)
        directions.write_text('{"accuracy": "minimize"}')
        updated = self.client.get('/api/v1/dashboard/research-data', headers={'If-None-Match': changed.headers['etag']})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['metric_directions'], {'accuracy': 'minimize'})

"""Small initial entity index and safe caching for immutable assets."""
from contextlib import ExitStack
import asyncio
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import brotli
from fastapi import FastAPI
from fastapi.testclient import TestClient
from the_lab.app_services import bindings
from the_lab.static_assets import DashboardAssets
from the_lab.routes import overview


class DashboardLoadingTests(TestCase):
    def test_projected_idea_list_revalidates_without_rebuilding_or_sending_descriptions(self):
        from the_lab.routes.ideas import router
        from the_lab.store import Store

        app = FastAPI()
        app.include_router(router)
        headers = {"X-The-Lab-Source": "dashboard"}
        path = "/api/v1/ideas?fields=id,status,description"
        with TemporaryDirectory() as tmp, TestClient(app) as client:
            store = Store(Path(tmp))
            idea = store.create_idea("First description", [], "idea/1")
            store.save_idea(idea)
            with bindings.override(store=store, repo_dir=Path(tmp)):
                first = client.get(path, headers=headers)
                self.assertEqual(first.json()[0]["description"], "First description")
                tag = first.headers["etag"]
                conditional = {**headers, "If-None-Match": '"other", ' + tag.removeprefix("W/")}
                with patch.object(store, "list_ideas", side_effect=AssertionError("list rebuilt")):
                    cached = client.get(path, headers=conditional)
                self.assertEqual((cached.status_code, cached.content, cached.headers["etag"]), (304, b"", tag))
                self.assertIn("private", cached.headers["cache-control"])
                other_fields = client.get("/api/v1/ideas?fields=id,status", headers=conditional)
                self.assertEqual(other_fields.status_code, 200)
                self.assertNotEqual(other_fields.headers["etag"], tag)
                for url, extra in [(path + "&status=active", {}), (path, {"X-Agent-Id": "test"})]:
                    self.assertEqual(client.get(url, headers={**conditional, **extra}).status_code, 200)
                store.update_idea(idea["id"], description="Edited description")
                changed = client.get(path, headers=conditional)
                self.assertNotEqual(changed.headers["etag"], tag)
                self.assertEqual(changed.json()[0]["description"], "Edited description")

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
        overview._research_preview_last = None
        overview._research_display_last = None
        overview._research_display_suffix_last = None
        overview._research_known_suffix_last = None
        overview._research_display_known_suffix_last = None
        overview._research_text_last = None
        overview._research_text_suffix_last = None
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

    def test_preview_and_complementary_text_restore_the_lossless_snapshot(self):
        full = self.client.get('/api/v1/dashboard/research-data')
        preview = self.client.get('/api/v1/dashboard/research-data?view=preview')
        data = preview.json()
        self.assertFalse(data['text_complete'])
        self.assertTrue(full.json()['text_complete'])
        self.assertEqual(preview.headers['x-the-lab-full-etag'], full.headers['etag'])
        self.assertNotEqual(preview.headers['etag'], full.headers['etag'])
        for section in ('nodes', 'experiments', 'running'):
            self.assertTrue(all(len(description) <= 160 for description in data[section].get('description', [])))
            self.assertEqual({key: values for key, values in data[section].items() if key != 'description'},
                             {key: values for key, values in full.json()[section].items() if key != 'description'})
        text = self.client.get('/api/v1/dashboard/research-data', params={'view': 'text', 'version': data['text_version']})
        self.assertEqual(text.status_code, 200)
        self.assertEqual(text.json()['text_version'], data['text_version'])
        for section in ('nodes', 'experiments', 'running'):
            self.assertEqual(text.json()[section].get('description'), full.json()[section].get('description'))
            self.assertLessEqual(set(text.json()[section]), {'id', 'description'})
        self.assertLess(len(preview.content), len(full.content) / 2)
        for view in ('preview', 'text'):
            first = self.client.get('/api/v1/dashboard/research-data', params={'view': view})
            self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params={'view': view},
                             headers={'If-None-Match': first.headers['etag']}).status_code, 304)
            # A partial representation never validates a full one.
            self.assertEqual(self.client.get('/api/v1/dashboard/research-data',
                             headers={'If-None-Match': first.headers['etag']}).status_code, 200)

    def test_preview_redacts_credentials_before_clipping_and_keeps_store_unchanged(self):
        description = 'a' * 125 + ' password="' + 'sensitive-' * 100 + '" searchable tail'
        self.store.update_idea(self.idea_id, description=description)
        self.store.update_experiment(self.label, description=description)
        for encoding in ('identity', 'br', 'gzip'):
            result = self.client.get('/api/v1/dashboard/research-data?view=preview', headers={'Accept-Encoding': encoding})
            self.assertNotIn('sensitive-', result.text)
            self.assertIn('[REDACTED]', result.text)
        self.assertEqual(self.store.get_idea(self.idea_id)['description'], description)
        self.assertEqual(self.store.get_experiment(self.label)['description'], description)

    def test_text_rejects_changed_store_and_racing_writes_but_ignores_progress_mtimes(self):
        preview = self.client.get('/api/v1/dashboard/research-data?view=preview').json()
        self.store.update_idea(self.idea_id, description='new text')
        with patch.object(overview, '_build_chart_data', side_effect=AssertionError('built stale text')):
            result = self.client.get('/api/v1/dashboard/research-data', params={'view': 'text', 'version': preview['text_version']})
            self.assertEqual(result.status_code, 409)
        version = overview._research_text_version()
        original = overview._build_chart_data
        def racing_build():
            result = original()
            self.store.update_idea(self.idea_id, description='writer during text build')
            return result
        with patch.object(overview, '_build_chart_data', side_effect=racing_build):
            result = self.client.get('/api/v1/dashboard/research-data', params={'view': 'text', 'version': version})
            self.assertEqual(result.status_code, 409)
        self.store.update_experiment(self.label, status='running')
        script = self.store.get_experiment(self.label)['script']
        progress = self.root / script.replace('.sh', '.progress')
        progress.parent.mkdir(parents=True, exist_ok=True)
        progress.write_text('{"accuracy": 0.5}')
        preview = self.client.get('/api/v1/dashboard/research-data?view=preview')
        progress.write_text('{"accuracy": 0.75}')
        result = self.client.get('/api/v1/dashboard/research-data', params={'view': 'text', 'version': preview.json()['text_version']})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['text_version'], preview.json()['text_version'])
        full = self.client.get('/api/v1/dashboard/research-data', headers={'If-None-Match': preview.headers['x-the-lab-full-etag']})
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.json()['running']['metrics'][0]['accuracy'], 0.75)

    def test_suffix_companion_is_exact_for_unicode_redaction_null_and_empty_descriptions(self):
        cases = [None, '', 'short emoji 😀 text', '😀é漢e\u0301' * 80,
                 'ordinary long description ' * 30,
                 'x' * 140 + ' password="' + 'private-value-' * 100 + '" searchable tail',
                 'x' * 146 + ' password="secret" after',
                 'x' * 152 + ' Bearer private-credential tail']
        for description in cases:
            with self.subTest(description_kind=type(description).__name__, length=len(description or '')):
                self.store.update_experiment(self.label, description=description)
                if isinstance(description, str):
                    self.store.update_idea(self.idea_id, description=description)
                full = self.client.get('/api/v1/dashboard/research-data').json()
                preview = self.client.get('/api/v1/dashboard/research-data?view=preview').json()
                params = {'view': 'text', 'text_format': 'suffix-v1', 'version': preview['text_version']}
                first = None
                for encoding in ('identity', 'br', 'gzip'):
                    response = self.client.get('/api/v1/dashboard/research-data', params=params, headers={'Accept-Encoding': encoding})
                    self.assertEqual(response.status_code, 200)
                    text = response.json()
                    self.assertEqual(text['text_format'], 'suffix-v1')
                    for key in ('nodes', 'experiments', 'running'):
                        prefixes = dict(zip(preview[key].get('id', []), preview[key].get('description', [])))
                        restored = []
                        for row_id, value in zip(text[key].get('id', []), text[key].get('description', [])):
                            restored.append(prefixes[row_id][:value[0]] + value[1] if isinstance(value, list) else value)
                        self.assertEqual(restored, full[key].get('description', []))
                    for secret in ('private-value-', 'private-credential', '"secret"'):
                        self.assertNotIn(secret, response.text)
                    if first is not None:
                        self.assertEqual(text, first.json())
                        self.assertEqual(response.headers['etag'], first.headers['etag'])
                    first = response
                legacy = self.client.get('/api/v1/dashboard/research-data?view=text')
                self.assertNotIn('text_format', legacy.json())
                self.assertEqual(legacy.json()['experiments']['description'], full['experiments']['description'])
                self.assertNotEqual(first.headers['etag'], legacy.headers['etag'])
                self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params=params,
                                 headers={'If-None-Match': first.headers['etag']}).status_code, 304)
                self.assertEqual(self.client.get('/api/v1/dashboard/research-data?view=text',
                                 headers={'If-None-Match': first.headers['etag']}).status_code, 200)
        self.store.update_idea(self.idea_id, description='new generation')
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params=params).status_code, 409)

    def test_suffix_preserves_a_missing_legacy_description_as_the_full_api_null(self):
        experiment = self.store.get_experiment(self.label)
        path = self.store._exp_json_path(self.idea_id, experiment['seq'])
        record = json.loads(path.read_text())
        record.pop('description')
        path.write_text(json.dumps(record))
        self.store.reload_experiment(self.label)
        full = self.client.get('/api/v1/dashboard/research-data').json()
        preview = self.client.get('/api/v1/dashboard/research-data?view=preview').json()
        suffix = self.client.get('/api/v1/dashboard/research-data', params={
            'view': 'text', 'text_format': 'suffix-v1', 'version': preview['text_version']}).json()
        self.assertEqual(full['experiments']['description'], [None])
        self.assertEqual(suffix['experiments']['description'], full['experiments']['description'])
        self.assertFalse(preview['text_complete'])

    def test_short_exact_preview_needs_no_companion(self):
        for description in ('', 'short 😀 description', 'password="private-value"'):
            self.store.update_idea(self.idea_id, description=description)
            self.store.update_experiment(self.label, description=description)
            full = self.client.get('/api/v1/dashboard/research-data')
            preview = self.client.get('/api/v1/dashboard/research-data?view=preview')
            self.assertTrue(preview.json()['text_complete'])
            self.assertEqual(preview.json(), full.json())
            self.assertEqual(preview.headers['x-the-lab-full-etag'], full.headers['etag'])

    def test_display_preview_retains_nodes_and_every_sparse_metric_then_hydrates_exact_text(self):
        self.store.update_experiment(self.label, metrics={
            'accuracy': 0.12345678901234568, 'zero': 0, 'enabled': False,
            'nested': {'loss': -2.5}, 'api_key': 987654321, '__proto__': 7})
        first = self.client.get('/api/v1/dashboard/research-data?view=preview')
        full = self.client.get('/api/v1/dashboard/research-data')
        params = {'view': 'preview', 'preview_format': 'display-v1'}
        result = None
        for encoding in ('br', 'gzip', 'identity'):
            response = self.client.get('/api/v1/dashboard/research-data', params=params, headers={'Accept-Encoding': encoding})
            data = response.json()
            self.assertEqual(data['nodes'], first.json()['nodes'])
            self.assertEqual(data['edges'], first.json()['edges'])
            self.assertEqual(data['preview_format'], 'display-v1')
            self.assertEqual(response.headers['x-the-lab-full-etag'], full.headers['etag'])
            self.assertNotEqual(response.headers['etag'], first.headers['etag'])
            for section in ('experiments', 'running'):
                expected = full.json()[section]
                self.assertNotIn('metrics', data[section])
                restored = [{} for _ in expected.get('id', [])]
                for key, (gaps, values) in data['metric_columns'][section].items():
                    index = 0
                    for gap, value in zip(gaps, values):
                        index += gap
                        restored[index][key] = value
                self.assertEqual(restored, expected.get('metrics', []))
                self.assertEqual(data[section].get('description', []), [''] * len(restored))
                self.assertEqual({key: value for key, value in data[section].items() if key != 'description'},
                                 {key: value for key, value in expected.items() if key not in ('description', 'metrics')})
            self.assertNotIn('987654321', response.text)
            if result is not None:
                self.assertEqual(data, result.json())
            result = response
        text = self.client.get('/api/v1/dashboard/research-data', params={
            'view': 'text', 'text_format': 'suffix-v1', 'preview_format': 'display-v1', 'version': result.json()['text_version']})
        self.assertEqual(text.status_code, 200)
        self.assertEqual(text.json()['experiments']['description'], [[0, full.json()['experiments']['description'][0]]])
        for section in ('nodes', 'experiments', 'running'):
            prefixes = dict(zip(result.json()[section].get('id', []), result.json()[section].get('description', [])))
            restored = [prefixes[row_id][:value[0]] + value[1] for row_id, value in zip(
                text.json()[section].get('id', []), text.json()[section].get('description', []))]
            self.assertEqual(restored, full.json()[section].get('description', []))
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params=params,
                         headers={'If-None-Match': result.headers['etag']}).status_code, 304)
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data?view=preview',
                         headers={'If-None-Match': result.headers['etag']}).status_code, 200)
        legacy_text = self.client.get('/api/v1/dashboard/research-data?view=text&text_format=suffix-v1')
        self.assertNotEqual(text.headers['etag'], legacy_text.headers['etag'])
        self.assertEqual(legacy_text.json()['experiments']['description'][0][0], 160)

    def test_display_preview_keeps_complete_short_labs_in_one_response(self):
        self.store.update_idea(self.idea_id, description='short visible idea')
        self.store.update_experiment(self.label, description='short experiment')
        response = self.client.get('/api/v1/dashboard/research-data?view=preview&preview_format=display-v1')
        data = response.json()
        self.assertTrue(data['text_complete'])
        self.assertEqual(data['experiments']['description'], ['short experiment'])
        self.assertEqual(data['metric_columns']['experiments'], {'accuracy': [[0], [0.8]], 'nested.score': [[0], [0.7]]})

    def test_focused_ideas_generation_matches_preview_and_omits_only_known_node_text(self):
        from the_lab.routes import ideas
        self.client.app.include_router(ideas.router)
        headers = {'X-The-Lab-Source': 'dashboard'}
        focused = self.client.get('/api/v1/ideas?fields=id,status,description', headers=headers)
        preview = self.client.get('/api/v1/dashboard/research-data?view=preview&preview_format=display-v1')
        self.assertEqual(focused.headers['x-the-lab-text-version'], preview.json()['text_version'])
        params = {'view': 'text', 'text_format': 'suffix-v1', 'preview_format': 'display-v1', 'version': preview.json()['text_version']}
        normal = self.client.get('/api/v1/dashboard/research-data', params=params)
        omitted = self.client.get('/api/v1/dashboard/research-data', params={**params, 'nodes': 'known'})
        self.assertTrue(omitted.json()['nodes_omitted'])
        self.assertEqual(omitted.json()['nodes'], {})
        self.assertEqual(omitted.json()['experiments'], normal.json()['experiments'])
        self.assertEqual(omitted.json()['running'], normal.json()['running'])
        self.assertNotEqual(omitted.headers['etag'], normal.headers['etag'])
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params={**params, 'nodes': 'known'},
                         headers={'If-None-Match': omitted.headers['etag']}).status_code, 304)
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params=params,
                         headers={'If-None-Match': omitted.headers['etag']}).status_code, 200)
        cached = self.client.get('/api/v1/ideas?fields=id,status,description', headers={**headers, 'If-None-Match': focused.headers['etag']})
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.headers['x-the-lab-text-version'], focused.headers['x-the-lab-text-version'])
        self.store.update_idea(self.idea_id, description='newer published idea')
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data', params={**params, 'nodes': 'known'}).status_code, 409)

    def test_focused_ideas_does_not_label_a_racing_list_with_the_old_generation(self):
        from the_lab.routes import ideas
        from the_lab import cache
        self.client.app.include_router(ideas.router)
        cache.clear()
        original = self.store.list_ideas
        def racing_list(*args, **kwargs):
            result = original(*args, **kwargs)
            self.store.update_idea(self.idea_id, description='writer during focused listing')
            return result
        with patch.object(self.store, 'list_ideas', side_effect=racing_list):
            response = self.client.get('/api/v1/ideas?fields=id,status,description', headers={'X-The-Lab-Source': 'dashboard'})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('x-the-lab-text-version', response.headers)
        stable = self.client.get('/api/v1/ideas?fields=id,status,description', headers={'X-The-Lab-Source': 'dashboard'})
        preview = self.client.get('/api/v1/dashboard/research-data?view=preview')
        self.assertEqual(stable.headers['x-the-lab-text-version'], preview.json()['text_version'])
        self.assertEqual(stable.json()[0]['description'], 'writer during focused listing')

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
        for encoding in ('gzip', 'br', 'identity', 'gzip'):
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

    def test_brotli_gzip_and_identity_roundtrip_and_compress_only_on_demand(self):
        from starlette.requests import Request
        def request(encoding, validator=''):
            return Request({'type': 'http', 'method': 'GET', 'path': '/api/v1/dashboard/research-data',
                            'headers': [(b'accept-encoding', encoding.encode()), (b'if-none-match', validator.encode())]})

        with patch.object(overview.brotli, 'compress', wraps=brotli.compress) as br, \
                patch.object(overview.gzip, 'compress', wraps=gzip.compress) as gz:
            raw = overview.get_research_data(request('identity'))
            self.assertGreater(len(raw.body), 1000)
            br.assert_not_called(); gz.assert_not_called()
            compressed = overview.get_research_data(request('gzip'))
            self.assertEqual(gzip.decompress(compressed.body), raw.body)
            self.assertEqual(gz.call_count, 1); br.assert_not_called()
            self.assertEqual(overview.get_research_data(request('gzip')).body, compressed.body)
            self.assertEqual(gz.call_count, 1)
            # Switching encodings with an unchanged validator needs no new
            # compressed representation and carries no response body.
            unchanged = overview.get_research_data(request('br', raw.headers['etag']))
            self.assertEqual((unchanged.status_code, unchanged.body), (304, b''))
            br.assert_not_called()
            compressed = overview.get_research_data(request('br'))
            self.assertEqual(brotli.decompress(compressed.body), raw.body)
            self.assertEqual(compressed.headers['content-encoding'], 'br')
            self.assertEqual(compressed.headers['etag'], raw.headers['etag'])
            self.assertEqual(compressed.headers['vary'], 'Accept-Encoding')
            self.assertEqual(int(compressed.headers['content-length']), len(compressed.body))
            br.assert_called_once_with(raw.body, quality=5)
            self.assertEqual(overview.get_research_data(request('br')).body, compressed.body)
            self.assertEqual(br.call_count, 1)

    def test_accept_encoding_weights_vetoes_wildcards_and_invalid_quality(self):
        cases = [
            ('', None), ('identity', None), ('br', 'br'), ('gzip', 'gzip'),
            ('gzip, br', 'br'), ('br;q=0.4, gzip;q=0.8', 'gzip'),
            ('br;q=0.8, gzip;q=0.4', 'br'), ('br;q=0, gzip', 'gzip'),
            ('br, gzip;q=0', 'br'), ('br;q=0,gzip;q=0', None),
            ('br;q=0, *;q=1', 'gzip'), ('gzip;q=0, *;q=1', 'br'),
            ('*;q=0, gzip;q=0.5', 'gzip'), ('*;q=0, identity;q=1', None),
            ('br;q=0.4, identity;q=0.8', None), ('gzip;q=1, identity;q=0.5', 'gzip'),
            ('BR ; Q = 0.8, GZIP ; q=0', 'br'), ('br;q=0,br;q=1,gzip', 'gzip'),
            ('br;q=NaN,gzip;q=0', None), ('br;q=1.1,gzip;q=0', None),
            ('br;q=-1,gzip;q=0', None), ('br;q=wrong,gzip;q=0', None),
            ('br;q=0.1234,gzip;q=0', None), ('br;q=1;q=0,gzip', 'gzip'),
        ]
        for value, encoding in cases:
            with self.subTest(accept_encoding=value):
                result = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': value})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.headers.get('content-encoding'), encoding)
                self.assertEqual(result.headers['vary'], 'Accept-Encoding')
                self.assertEqual(result.json()['experiments']['metrics'][0]['accuracy'], 0.8)
        for value in ('*;q=0', 'br;q=0,gzip;q=0,identity;q=0', 'deflate,identity;q=0'):
            with self.subTest(unacceptable=value):
                result = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': value})
                self.assertEqual((result.status_code, result.content), (406, b''))
                self.assertEqual(result.headers['vary'], 'Accept-Encoding')
        # Repeated field lines have the same meaning as one comma-separated field.
        result = self.client.get('/api/v1/dashboard/research-data', headers=[('Accept-Encoding', 'br;q=0'), ('Accept-Encoding', 'gzip')])
        self.assertEqual(result.headers['content-encoding'], 'gzip')

    def test_cross_encoding_validators_skip_all_serialization_and_compression(self):
        first = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': 'identity'})
        etag = first.headers['etag']
        overview._research_data_last = None
        with patch.object(overview, '_build_chart_data', side_effect=AssertionError('rebuilt snapshot')), \
                patch.object(overview.brotli, 'compress', side_effect=AssertionError('compressed 304')), \
                patch.object(overview.gzip, 'compress', side_effect=AssertionError('compressed 304')):
            for validator in (etag, etag.removeprefix('W/'), '"other", ' + etag, '*'):
                for encoding in ('br', 'gzip', 'identity'):
                    result = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': encoding, 'If-None-Match': validator})
                    self.assertEqual((result.status_code, result.content), (304, b''))
                    self.assertEqual(result.headers['etag'], etag)
                    self.assertEqual(result.headers['vary'], 'Accept-Encoding')
                    self.assertEqual(result.headers['cache-control'], 'private, no-cache')
                    self.assertNotIn('content-encoding', result.headers)

    def test_compression_runs_outside_the_event_loop_and_cached_identity_skips_resanitizing(self):
        compress = brotli.compress
        def worker_compress(*args, **kwargs):
            with self.assertRaises(RuntimeError):
                asyncio.get_running_loop()
            return compress(*args, **kwargs)
        with patch.object(overview.brotli, 'compress', side_effect=worker_compress):
            self.assertEqual(self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': 'br'}).status_code, 200)
        with patch('the_lab.client_views.client_data', side_effect=AssertionError('resanitized cached identity')):
            result = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': 'identity'})
            self.assertEqual(result.status_code, 200)

    def test_private_app_preserves_negotiated_identity_over_global_gzip_middleware(self):
        from the_lab import private_app
        client = TestClient(private_app.app, base_url='http://localhost', client=('127.0.0.1', 50001))
        for value in ('gzip;q=0', 'br;q=0,gzip;q=0', 'br;q=0,gzip;q=0,*;q=0,identity;q=1'):
            result = client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': value, 'X-The-Lab-Source': 'dashboard'})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertGreater(len(result.content), 1000)
            self.assertNotIn('content-encoding', result.headers)
            self.assertEqual(result.headers['vary'], 'Accept-Encoding')
        for encoding in ('br', 'gzip'):
            result = client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': encoding, 'X-The-Lab-Source': 'dashboard'})
            self.assertEqual(result.headers['content-encoding'], encoding)
            self.assertEqual(result.headers['vary'], 'Accept-Encoding')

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

"""Synthetic coverage for published files and credential-free client views."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, StreamingResponse

from the_lab import cache, deps, ws
from the_lab.client_views import ClientViewRoute, client_data, json_file_contains_credentials, redact_text, send_client_json
from the_lab.routes import agents, experiments, filters, ideas, operational, overview, queue
from the_lab.store import Store


class ClientBoundaryTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.store = Store(self.repo)
        idea = self.store.create_idea('synthetic research', [], 'main'); self.store.save_idea(idea)
        self.idea = idea['id']
        self.private = {'slurm_run_token': 'synthetic-run-credential', 'lr': .1,
                        'nested': {'apiKey': 'synthetic-api-credential', 'safe': 42},
                        'settings': [{'auth_token': 'synthetic-nested-credential', 'batch': 8}],
                        'input_tokens': 15, 'token_count': 12}
        self.exp = self.store.create_experiment(self.idea, 'synthetic experiment', meta=self.private)
        self.store.update_experiment(self.exp['id'], status='completed', metrics={'score': .9})
        self.folder = (self.repo / self.exp['script']).parent
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / 'script.sh').write_text('echo safe\n')
        self.label = self.exp['label']
        for module in (experiments, filters, ideas, operational, overview, queue, deps):
            for name, value in (('store', self.store), ('REPO_DIR', self.repo)):
                p = patch.object(module, name, value); p.start(); self.addCleanup(p.stop)
        p = patch.object(experiments, '_shared_job_roots', return_value=[]); p.start(); self.addCleanup(p.stop)
        self.runner = Mock()
        self.runner.get_log.return_value = 'CMD --api-key synthetic-cli-credential --model test\nTHE_LAB_TOKEN=synthetic-env-credential\naccuracy=.9'
        p = patch.object(experiments, 'runner', self.runner); p.start(); self.addCleanup(p.stop)
        cache.clear(); self.addCleanup(cache.clear)
        filters._vocab_cache.clear()
        app = FastAPI()
        for module in (agents, experiments, filters, ideas, operational, overview, queue):
            app.include_router(module.router)
        self.client = TestClient(app)

    def test_normal_and_legacy_views_remove_nested_credentials(self):
        for path, params in (
            (f'/api/v1/experiments/{self.label}', {}),
            (f'/api/v1/experiments/{self.label}/meta', {}),
            (f'/api/v1/ideas/{self.idea}/experiments/{self.label}', {}),
            ('/api/v1/experiments', {'fields': 'label,meta'}),
            ('/api/v1/leaderboard', {'metric': 'score', 'include_details': 'true'}),
        ):
            response = self.client.get(path, params=params)
            self.assertEqual(response.status_code, 200, (path, response.text))
            for credential in ('synthetic-run-credential', 'synthetic-api-credential', 'synthetic-nested-credential'):
                self.assertNotIn(credential, response.text, path)
        result = self.client.get(f'/api/v1/experiments/{self.label}/meta').json()['meta']
        self.assertEqual(result['nested'], {'safe': 42})
        self.assertEqual(result['settings'], [{'batch': 8}])
        self.assertEqual((result['input_tokens'], result['token_count']), (15, 12))
        self.assertEqual(self.store.get_experiment(self.label)['meta'], self.private)

    def test_vocabulary_and_discovery_do_not_publish_credentials(self):
        response = self.client.get('/api/v1/filters/vocabulary')
        self.assertEqual(response.status_code, 200)
        keys = {entry['key'] for entry in response.json()['meta']}
        self.assertIn('lr', keys); self.assertNotIn('slurm_run_token', keys)
        self.assertNotIn('synthetic-run-credential', response.text)
        catalog = self.client.get('/api/v1/experiments/list').json()['keys']
        self.assertIn('meta.nested.safe', catalog)
        self.assertNotIn('meta.nested.apiKey', catalog)
        projected = self.client.get(f'/api/v1/experiments/{self.label}', params={'fields': 'meta.nested.apiKey'}).json()
        self.assertEqual(projected['meta']['nested'], {})

    def test_logs_and_scripts_redact_before_filtering_and_serialization(self):
        for suffix in ('log?full=true', 'log?grep=synthetic-cli-credential', 'script'):
            (self.folder / 'script.sh').write_text('run --api-key synthetic-cli-credential\n')
            response = self.client.get(f'/api/v1/experiments/{self.label}/{suffix}')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn('synthetic-cli-credential', response.text)
            self.assertNotIn('synthetic-env-credential', response.text)
        self.store.update_experiment(self.label, status='failed')
        response = self.client.get('/api/v1/experiments/log')
        self.assertNotIn('synthetic-cli-credential', response.text)
        (self.folder / 'script.log').write_text(self.runner.get_log.return_value)
        raw = self.client.get('/api/v1/files/' + (self.folder / 'script.log').relative_to(self.repo).as_posix())
        self.assertIn('[REDACTED]', raw.text)
        self.assertNotIn('synthetic-cli-credential', raw.text)

    def test_only_published_roots_and_safe_symlink_targets_are_readable(self):
        for path in ('secret.key', 'source.py', '.git/logs/HEAD', '.claude/settings.json', '.the_lab/sandbox/config.json'):
            target = self.repo / path; target.parent.mkdir(parents=True, exist_ok=True); target.write_text('private')
            self.assertEqual(self.client.get('/api/v1/files/' + path).status_code, 403, path)
        (self.folder / 'result.txt').write_text('approved result')
        (self.folder / 'link.txt').symlink_to(self.repo / 'source.py')
        for name in ('link.txt', 'experiment.json'):
            self.assertEqual(self.client.get('/api/v1/files/' + (self.folder / name).relative_to(self.repo).as_posix()).status_code, 403)
        (self.folder / 'script.output.md').symlink_to(self.repo / 'source.py')
        self.assertEqual(self.client.get(f'/api/v1/experiments/{self.label}/output').status_code, 403)
        good = '/api/v1/files/' + (self.folder / 'result.txt').relative_to(self.repo).as_posix()
        response = self.client.get(good)
        self.assertEqual((response.status_code, response.text), (200, 'approved result'))
        self.assertEqual(self.client.get(good, headers={'If-None-Match': response.headers['etag']}).status_code, 304)

    def test_experiment_json_denies_credentials_and_artifacts_require_explicit_publication(self):
        target = self.folder / 'results.json'
        target.write_text(json.dumps({'nested': self.private}))
        url = '/api/v1/files/' + target.relative_to(self.repo).as_posix()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(f'/api/v1/experiments/{self.label}/file-preview', params={'path': 'results.json'}).status_code, 403)
        target.write_text(json.dumps({'score': .9, 'input_tokens': 15}))
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['input_tokens'], 15)
        published = self.repo / '.the_lab/artifacts/published.json'; published.parent.mkdir(parents=True, exist_ok=True)
        published.write_text('{"token": "intentional-public-fixture"}')
        self.assertEqual(self.client.get('/api/v1/files/.the_lab/artifacts/published.json').status_code, 200)

    def test_compressed_dashboard_sanitizes_before_column_conversion_and_caching(self):
        self.store.update_experiment(self.label, metrics={'score': .9, 'api_key': 987654321, 'nested': {'auth_token': 123456789}})
        for encoding in ('gzip', 'identity', 'gzip'):
            response = self.client.get('/api/v1/dashboard/research-data', headers={'Accept-Encoding': encoding})
            self.assertEqual(response.status_code, 200)
            for credential in ('api_key', 'auth_token', '987654321', '123456789'):
                self.assertNotIn(credential, response.text)
            self.assertIn('score', response.text)
        self.assertEqual(self.client.get('/api/v1/dashboard/research-data', headers={'If-None-Match': response.headers['etag']}).status_code, 304)

    def test_queue_priority_and_summary_context_do_not_publish_private_fields(self):
        with patch.object(queue, 'runner', self.runner):
            response = self.client.post(f'/api/v1/experiments/{self.label}/priority', json={'priority': 2})
        self.assertEqual(response.status_code, 200)
        for credential in ('synthetic-run-credential', 'synthetic-api-credential', 'synthetic-nested-credential'):
            self.assertNotIn(credential, response.text)
            self.assertNotIn(credential, operational._build_chat_context())
        self.assertEqual(self.store.get_experiment(self.label)['meta']['slurm_run_token'], 'synthetic-run-credential')

    def test_event_replay_http_and_websocket_frames_share_projection(self):
        event = {'type': 'experiment_finished', 'seq': 1, 'experiment': {'meta': self.private, 'metrics': {'score': .9}}}
        broadcaster = ws.Broadcaster()
        broadcaster.broadcast(event)
        with patch.object(ws, 'broadcaster', broadcaster):
            response = self.client.get('/api/v1/events', params={'since': 0, 'timeout': 0})
        self.assertEqual(response.status_code, 200)
        frame = Mock(); frame.send_json = AsyncMock()
        asyncio.run(send_client_json(frame, broadcaster.replay_since(0)[0]))
        sent = frame.send_json.call_args.args[0]
        self.assertEqual(response.json()['events'][0], sent)
        for credential in ('synthetic-run-credential', 'synthetic-api-credential', 'synthetic-nested-credential'):
            self.assertNotIn(credential, response.text)
            self.assertNotIn(credential, json.dumps(sent))
        self.assertEqual(broadcaster.replay_since(0)[0]['experiment']['meta'], self.private)
        self.assertEqual(sent['experiment']['meta']['input_tokens'], 15)

    def test_agent_output_redacts_and_refuses_escaping_symlinks(self):
        worktree = self.repo / 'worktree'
        output = worktree / '.the_lab/agents/calm_otter/output.log'
        output.parent.mkdir(parents=True)
        output.write_text('run --api-key synthetic-agent-credential\n')
        with patch.object(agents.agents_mod, 'lookup_agent', return_value={'worktree': str(worktree)}):
            response = self.client.get('/api/v1/agents/calm_otter/output')
            self.assertEqual(response.status_code, 200)
            self.assertIn('[REDACTED]', response.text)
            self.assertNotIn('synthetic-agent-credential', response.text)
            output.unlink(); output.symlink_to(self.repo / 'private.txt')
            (self.repo / 'private.txt').write_text('private-file-content')
            self.assertEqual(self.client.get('/api/v1/agents/calm_otter/output').status_code, 403)


class RepresentationTests(TestCase):
    def test_recursive_copy_and_text_forms(self):
        private = {'apiKey': 'fixture', 'nested': [{'PASSWORD': 'fixture', 'score': 1}], 'output_tokens': 23, 'token_count': 4}
        self.assertEqual(client_data(private), {'nested': [{'score': 1}], 'output_tokens': 23, 'token_count': 4})
        for text in ('AUTH=fixture', 'Cookie: fixture', '--api-key fixture', '--access-token=fixture', 'Authorization: Bearer fixture', 'THE_LAB_PASSWORD="fixture"', '{"apiKey":"fixture"}', 'https://user:fixture@example.test/'):
            self.assertNotIn('fixture', redact_text(text), text)

    def test_json_scan_handles_boundaries_escaped_keys_and_cache_changes(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'data.json'
            for text in ('{"api\\u005fkey":"fixture"}', '{"api_key"' + ' ' * 70_000 + ':"fixture"}', '{"safe":"' + 'x' * 65_520 + '","slurm_run_token":"fixture"}'):
                target.write_text(text)
                self.assertTrue(json_file_contains_credentials(target))
            target.write_text(json.dumps({'large': 'x' * 80_000, 'token_count': 20}))
            self.assertFalse(json_file_contains_credentials(target))

    def test_buffered_and_streaming_response_contracts(self):
        app = FastAPI()
        app.router.route_class = ClientViewRoute
        @app.get('/buffered')
        def buffered():
            return JSONResponse({'nested': {'api_key': 'fixture', 'id': 'agent-id'}, 'input_tokens': 50})
        @app.get('/stream')
        def stream():
            return StreamingResponse(iter([b'first', b'second']), media_type='application/octet-stream')
        client = TestClient(app)
        self.assertEqual(client.get('/buffered').json(), {'nested': {'id': 'agent-id'}, 'input_tokens': 50})
        self.assertEqual(client.get('/stream').content, b'firstsecond')

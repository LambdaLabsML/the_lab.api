"""Bounded experiment browsing, traversal boundaries, and local secret isolation."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from the_lab.app_services import bindings
from the_lab.routes import experiments


class ExperimentFileTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.folder = self.repo/'.the_lab/experiments/1/1'
        self.folder.mkdir(parents=True)
        (self.folder/'results').mkdir()
        (self.folder/'results/notes.md').write_text('# Results\nAll clear')
        (self.folder/'data.json').write_text('{"accuracy": 0.9}')
        (self.folder/'big.log').write_bytes(b'x'*600_000)
        (self.repo/'.the_lab/env').write_text('THE_LAB_PASSWORD=secret')
        (self.repo/'.env').write_text('THE_LAB_PASSWORD=secret')
        (self.folder/'credentials.txt').symlink_to(self.repo/'.the_lab/env')
        (self.folder/'other').symlink_to(self.repo)
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(bindings.override(repo_dir=self.repo))
        contexts.enter_context(patch.object(experiments, '_resolve_exp', return_value={
            'script': '.the_lab/experiments/1/1/script.sh',
        }))
        contexts.enter_context(patch.object(experiments, '_shared_job_roots', return_value=[]))
        app = FastAPI(); app.include_router(experiments.router); self.client = TestClient(app)

    def test_default_folder_and_nested_files(self):
        result = self.client.get('/api/v1/experiments/1.1/files').json()
        self.assertEqual(result['base'], '.the_lab/experiments/1/1')
        by_name = {entry['name']:entry for entry in result['entries']}
        self.assertEqual(by_name['results']['kind'],'dir')
        self.assertTrue(by_name['credentials.txt']['external'])
        self.assertTrue(by_name['other']['external'])
        nested = self.client.get('/api/v1/experiments/1.1/files?path=results').json()
        self.assertEqual(nested['entries'][0]['name'], 'notes.md')
        preview = self.client.get('/api/v1/experiments/1.1/file-preview?path=results/notes.md').json()
        self.assertEqual(preview, {'text':'# Results\nAll clear','truncated':False})

    def test_large_previews_are_bounded_and_traversal_or_secrets_are_denied(self):
        result = self.client.get('/api/v1/experiments/1.1/file-preview?path=big.log').json()
        self.assertTrue(result['truncated']); self.assertEqual(len(result['text']),512_000)
        for route in ('files','file-preview'):
            for path in ('../outside', '/etc/passwd', 'other/.env', 'credentials.txt'):
                response = self.client.get(f'/api/v1/experiments/1.1/{route}',params={'path':path})
                self.assertEqual(response.status_code,403,(route,path))
        for path in ('.env','.the_lab/env','.the_lab/experiments/1/1/credentials.txt'):
            self.assertEqual(self.client.get(f'/api/v1/files/{path}').status_code,403)

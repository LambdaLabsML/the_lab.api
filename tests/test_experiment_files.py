"""Bounded experiment browsing, traversal boundaries, and local secret isolation."""
from contextlib import ExitStack
import json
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

    def test_cutoff_omits_url_userinfo_in_text_and_json_values(self):
        marker = 'synthetic-preview-value'
        url = 'https://preview-user:' + marker + 'x' * 512_000 + '@example.invalid/result'
        for name, source, prefix in (
            ('partial.txt', 'Results\n' + url, 'Results\n'),
            ('partial.json', json.dumps({'note': url}), '{"note": "'),
        ):
            with self.subTest(name=name):
                (self.folder / name).write_text(source, encoding='utf-8')
                response = self.client.get('/api/v1/experiments/1.1/file-preview', params={'path': name})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'text': prefix, 'truncated': True})
                self.assertNotIn(marker, response.json()['text'])

    def test_cutoff_omits_unfinished_multiline_credential_values(self):
        for assignment in ('password=', 'api_key: ', '--access-token '):
            for quote in ('"', "'"):
                with self.subTest(assignment=assignment, quote=quote):
                    source = 'Results\n' + assignment + quote + 'synthetic-first-line\n' + 'x' * 512_000 + quote
                    (self.folder / 'partial.txt').write_text(source, encoding='utf-8')
                    result = self.client.get('/api/v1/experiments/1.1/file-preview?path=partial.txt').json()
                    self.assertEqual(result, {'text': 'Results\n', 'truncated': True})

    def test_complete_and_contained_values_keep_existing_redaction(self):
        source = 'Results\npassword="synthetic-first-line\nsynthetic-second-line"\nhttps://preview-user:synthetic-password@example.invalid/result\ntoken_count=42\n'
        safe = 'Results\npassword="[REDACTED]"\nhttps://[REDACTED]@example.invalid/result\ntoken_count=42\n'
        for padding in ('', 'x' * 512_000):
            with self.subTest(truncated=bool(padding)):
                (self.folder / 'contained.txt').write_text(source + padding, encoding='utf-8')
                result = self.client.get('/api/v1/experiments/1.1/file-preview?path=contained.txt').json()
                self.assertEqual(result, {'text': safe + padding[:512_000 - len(source)], 'truncated': bool(padding)})

    def test_same_size_ordinary_multiline_and_utf8_previews_keep_byte_limit(self):
        for source in ('Results\ntoken_count=42\n' + 'x' * 600_000, 'x' * 511_999 + 'é' + 'x' * 88_000):
            with self.subTest(prefix=source[:24]):
                raw = source.encode('utf-8')
                (self.folder / 'ordinary.txt').write_bytes(raw)
                result = self.client.get('/api/v1/experiments/1.1/file-preview?path=ordinary.txt').json()
                self.assertEqual(result, {'text': raw[:512_000].decode('utf-8', errors='replace'), 'truncated': True})

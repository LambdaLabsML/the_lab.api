"""Local launch credentials, readable agent ids, and summary transport."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from the_lab.app_services import bindings
from the_lab.agent_cli import _resolve_api
from the_lab.local_credentials import load_local_credentials, save_local_credentials
from the_lab.sandbox import save_runtime_info
from the_lab.agents import _generate_agent_id, _ADJECTIVES, _ANIMALS
from the_lab.schemas import MessageRequest, ThreadCreateRequest


class LocalAgentSetupTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        env = patch.dict(os.environ, {"HOME": str(self.repo / "home"),
                                      "XDG_CONFIG_HOME": str(self.repo / "config")}, clear=True)
        env.start(); self.addCleanup(env.stop)

    def test_private_credentials_round_trip_without_expansion_or_shell_execution(self):
        password = 'a$HOME ${HOME} "quote" \\ slash\nnext'
        os.environ.update(THE_LAB_USER='admin', THE_LAB_PASSWORD=password)
        save_local_credentials(self.repo, scheme='https', port=30033)
        self.assertEqual((self.repo/'.the_lab/env').stat().st_mode & 0o777, 0o600)
        os.environ.pop('THE_LAB_USER'); os.environ.pop('THE_LAB_PASSWORD')
        self.assertTrue(load_local_credentials(self.repo, 'https://127.0.0.1:30033/api/v1'))
        self.assertEqual(os.environ['THE_LAB_PASSWORD'], password)

    def test_credentials_do_not_cross_servers_or_override_explicit_environment(self):
        os.environ.update(THE_LAB_USER='admin', THE_LAB_PASSWORD='secret')
        save_local_credentials(self.repo, scheme='https', port=30033)
        for url in ('https://example.com:30033/api/v1', 'https://localhost:30034/api/v1', 'http://localhost:30033/api/v1'):
            with patch.dict(os.environ, {}, clear=True):
                self.assertFalse(load_local_credentials(self.repo, url))
                self.assertNotIn('THE_LAB_PASSWORD', os.environ)
        os.environ['THE_LAB_PASSWORD'] = 'explicit'
        self.assertFalse(load_local_credentials(self.repo, 'https://localhost:30033/api/v1'))
        self.assertEqual(os.environ['THE_LAB_PASSWORD'], 'explicit')

    def test_existing_project_dotenv_and_runtime_port_are_discovered(self):
        save_runtime_info(self.repo, {'api_scheme':'https','api_port':30033})
        (self.repo/'.env').write_text('THE_LAB_USER=admin\nTHE_LAB_PASSWORD="a${HOME}"\n')
        base, _, insecure = _resolve_api(SimpleNamespace(url=None, port=None, https=False), self.repo)
        self.assertEqual(base, 'https://localhost:30033/api/v1'); self.assertTrue(insecure)
        self.assertTrue(load_local_credentials(self.repo, base))
        self.assertEqual(os.environ['THE_LAB_PASSWORD'], 'a${HOME}')
        self.assertEqual(_resolve_api(SimpleNamespace(url=None, port=8123, https=False), self.repo)[0], 'https://localhost:8123/api/v1')

    def test_disabling_auth_removes_stale_saved_credentials(self):
        os.environ.update(THE_LAB_USER='admin', THE_LAB_PASSWORD='secret')
        save_local_credentials(self.repo, scheme='http', port=8000)
        os.environ.pop('THE_LAB_PASSWORD')
        save_local_credentials(self.repo, scheme='http', port=8000)
        self.assertFalse((self.repo/'.the_lab/env').exists())

    def test_agent_names_are_readable_unique_and_collision_safe(self):
        allocated = {'old12'}
        for _ in range(100):
            name = _generate_agent_id(allocated)
            self.assertRegex(name, r'^[a-z]+_[a-z]+$'); self.assertNotIn(name, allocated)
            allocated.add(name)
        first = f'{_ADJECTIVES[0]}_{_ANIMALS[0]}'
        with patch('the_lab.agents.secrets.choice', side_effect=lambda values: values[0]):
            self.assertNotEqual(_generate_agent_id({first}), first)

    def test_summary_word_arrays_join_before_length_clamping_and_keep_identifiers(self):
        words = [' Checked ', 'exp/12.3', '', 'and', 'thread', '42', '`H100`']
        expected = 'Checked exp/12.3 and thread 42 `H100`'
        for model, kwargs in ((MessageRequest, {'to':'all'}), (ThreadCreateRequest, {'title':'Test','text':'Body'})):
            self.assertEqual(model(tldr=words, **kwargs).tldr, expected)
            self.assertEqual(model(tldr='Keep GPT5 and sha256 intact', **kwargs).tldr, 'Keep GPT5 and sha256 intact')
            with self.assertRaises(ValueError): model(tldr=['a', 42], **kwargs)

    def test_body_words_preserve_markdown_code_and_literal_identifiers(self):
        words = ['Checked', 'thread', '42', 'and', '`H100`.', '\n\n', '-', 'Score:', '0.85',
                 '\n\n', '```python\nfor x in [1, 2]:\n    print(x)\n```']
        expected = 'Checked thread 42 and `H100`.\n\n- Score: 0.85\n\n```python\nfor x in [1, 2]:\n    print(x)\n```'
        for model, kwargs in ((MessageRequest, {'to':'all'}), (ThreadCreateRequest, {'title':'Test'})):
            self.assertEqual(model(text=words, **kwargs).text, expected)
            self.assertEqual(model(text='Keep GPT5, sha256, /run/12.3 and 2 × 4 GPUs.', **kwargs).text,
                             'Keep GPT5, sha256, /run/12.3 and 2 × 4 GPUs.')
            with self.assertRaises(ValueError): model(text=['word', 42], **kwargs)


class SummaryApiTests(TestCase):
    def test_word_arrays_round_trip_through_thread_and_reply_routes(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from the_lab import messages
        from the_lab.routes import messages as routes
        with TemporaryDirectory() as tmp, bindings.override(repo_dir=Path(tmp)):
            messages._cache = messages._cache_path = None
            self.addCleanup(lambda: setattr(messages, '_cache', None))
            self.addCleanup(lambda: setattr(messages, '_cache_path', None))
            app = FastAPI(); app.include_router(routes.router)
            client = TestClient(app)
            opened = client.post('/api/v1/threads', json={'title':'Summary spacing','text':['Body','for','thread','42'],'tldr':['Checked','thread','42']})
            self.assertEqual(opened.status_code, 201, opened.text)
            self.assertEqual(opened.json()['message']['tldr'], 'Checked thread 42')
            self.assertEqual(opened.json()['message']['text'], 'Body for thread 42')
            ident = opened.json()['thread']['id']
            reply = client.post('/api/v1/messages', json={'thread_id':ident, 'tldr':['Answer','for','thread','42']})
            self.assertEqual(reply.status_code, 201, reply.text)
            self.assertEqual(reply.json()['tldr'], 'Answer for thread 42')
            self.assertEqual(reply.json()['text'], 'Answer for thread 42')


class ReadableRegistrationTests(TestCase):
    def test_simultaneous_and_retired_agents_never_share_a_name(self):
        import subprocess
        from concurrent.futures import ThreadPoolExecutor
        from the_lab import agents
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            for args in (['init','-q','-b','main'], ['-c','user.name=Test','-c','user.email=test@example.com','commit','--allow-empty','-qm','init']):
                subprocess.run(['git',*args],cwd=repo,check=True,capture_output=True)
            store = SimpleNamespace(list_ideas=lambda **kwargs: [])
            with patch('the_lab.agents.secrets.choice',side_effect=lambda values:values[0]):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(agents.register_agent,repo,store) for _ in range(2)]
                    entries = [future.result(timeout=10) for future in futures]
                self.assertEqual(len({entry['agent_id'] for entry in entries}),2)
                retired = entries[0]['agent_id']
                agents.unregister_agent(repo,retired,keep_worktree=True)
                new = agents.register_agent(repo,store)
                self.assertNotIn(new['agent_id'],{entry['agent_id'] for entry in entries})

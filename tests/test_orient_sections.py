"""Orientation projections avoid work outside their declared sections."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from the_lab import cache, messages
from the_lab.app_services import bindings
from the_lab.routes import overview
from the_lab.store import Store


class OrientSectionTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.store = Store(self.repo)
        self.idea = self.store.create_idea('active', [], 'main')
        self.store.save_idea(self.idea)
        self.exp = self.store.create_experiment(self.idea['id'], 'completed')
        self.store.update_experiment(self.exp['id'], status='completed',
                                     tags=['Trial', 'trial'], metrics={'score': 1, 'convergence_gap': 2})
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(bindings.override(store=self.store, repo_dir=self.repo))
        self.branch = contexts.enter_context(patch.object(overview, 'get_current_branch', return_value='main'))
        cache.clear()
        self.addCleanup(cache.clear)
        app = FastAPI()

        @app.middleware('http')
        async def identity(request, call_next):
            request.state.agent_id = request.headers.get('X-Agent-Id')
            request.state.auth_tier = 'admin'
            return await call_next(request)

        app.include_router(overview.router)
        self.client = TestClient(app)

    def get(self, **params):
        return self.client.get('/api/v1/orient', params=params)

    def test_independent_branch_does_not_touch_store(self):
        with patch.object(self.store, 'list_ideas', side_effect=AssertionError('ideas read')), \
             patch.object(self.store, 'list_experiments', side_effect=AssertionError('experiments read')), \
             patch.object(self.store, 'list_all_experiments', side_effect=AssertionError('all experiments read')):
            self.assertEqual(self.get(fields='current_branch').json(), {'current_branch': 'main'})
            self.branch.return_value = 'idea/2'
            self.assertEqual(self.get(fields='current_branch').json(), {'current_branch': 'idea/2'})

    def test_unfiltered_active_count_needs_no_experiments_or_branch(self):
        with patch.object(self.store, 'list_experiments', side_effect=AssertionError('experiments read')), \
             patch.object(self.store, 'list_all_experiments', side_effect=AssertionError('all experiments read')):
            self.assertEqual(self.get(fields='ideas_active').json(), {'ideas_active': 1})
        self.branch.assert_not_called()

    def test_state_skips_independent_sections_and_tracks_mutations(self):
        with patch.object(self.store, 'list_all_experiments', side_effect=AssertionError('vocabulary read')):
            first = self.get(fields='status,experiments_completed')
            self.assertEqual(first.json(), {'experiments_completed': 1, 'status': 'ready'})
            self.store.update_experiment(self.exp['id'], status='running')
            second = self.client.get('/api/v1/orient', params={'fields': 'status,experiments_completed'},
                                     headers={'If-None-Match': first.headers['etag']})
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.json(), {'experiments_completed': 0, 'status': 'has_running'})
        self.branch.assert_not_called()

    def test_dotted_metric_and_tag_sections_skip_per_idea_reads(self):
        with patch.object(self.store, 'list_ideas', side_effect=AssertionError('ideas read')), \
             patch.object(self.store, 'list_experiments', side_effect=AssertionError('experiments read')):
            self.assertEqual(self.get(fields='known_metric_keys').json(), {'known_metric_keys': ['score', 'convergence_gap']})
            self.assertEqual(self.get(fields='tag_health.duplicates_detected').json(),
                             {'tag_health': {'duplicates_detected': 1}})
        self.branch.assert_not_called()

    def test_completed_filter_and_active_semantics_match_full(self):
        archived = self.store.create_idea('archived', [], 'main')
        self.store.save_idea(archived)
        self.store.update_idea(archived['id'], status='completed')
        other = self.store.create_experiment(archived['id'], 'failed')
        self.store.update_experiment(other['id'], status='failed')
        pending = self.store.create_experiment(self.idea['id'], 'pending')
        self.store.update_experiment(pending['id'], status='pending')
        roots = 'ideas_active,experiments_completed,experiments_running,experiments_failed,status,recommendation,next_step'
        for tags in (None, 'Trial', 'missing'):
            kwargs = {'tags': tags} if tags else {}
            full = self.get(**kwargs).json()
            selected = self.get(fields=roots, **kwargs).json()
            self.assertEqual(selected, {key: value for key, value in full.items() if key in roots.split(',')})
        self.assertEqual(self.get(fields='ideas_active', tags='missing').json(), {'ideas_active': 0})

    def test_summary_and_all_preserve_contract_and_validate_selection(self):
        full = self.get().json()
        self.assertEqual(self.get(fields='all').json(), full)
        self.assertEqual(self.get(fields='*', view='summary').json(), full)
        compact = self.get(view='summary').json()
        self.assertNotIn('known_metric_keys', compact)
        self.assertNotIn('tag_health', compact)
        self.assertIn('metric_hint', compact)
        for fields in ('current_branch', 'ideas_active', 'known_metric_keys'):
            self.assertEqual(self.get(fields=fields, where='not a valid expression !!').status_code, 400)

    def test_threads_remain_per_caller_and_are_not_read_for_other_sections(self):
        with patch('the_lab.agents.lookup_agent', return_value={'role': 'worker'}) as lookup, \
             patch.object(messages, 'threads_digest', side_effect=lambda repo, **kw: {
                 'active_threads': [{'id': 1, 'summary': kw['agent_id']}], 'active_threads_total': 1,
             }) as digest:
            for agent in ('one', 'two'):
                response = self.client.get('/api/v1/orient', params={'fields': 'active_threads.summary'},
                                           headers={'X-Agent-Id': agent})
                self.assertEqual(response.json(), {'active_threads': [{'summary': agent}]})
            self.assertEqual((lookup.call_count, digest.call_count), (2, 2))
            self.client.get('/api/v1/orient', params={'fields': 'status'}, headers={'X-Agent-Id': 'one'})
            self.assertEqual((lookup.call_count, digest.call_count), (2, 2))
        self.branch.assert_not_called()

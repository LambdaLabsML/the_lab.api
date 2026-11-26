"""HTTP previews redact complete credential patterns before shortening text."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from the_lab import cache, messages
from the_lab.app_services import bindings
from the_lab.client_views import redact_text
from the_lab.routes import experiments, ideas, overview
from the_lab.routes import messages as message_routes
from the_lab.store import Store


class ExcerptBoundaryTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.store = Store(self.repo)
        self.source = (
            'ordinary preview https://PREVIEW_USER_SENTINEL:PREVIEW_PASSWORD_SENTINEL'
            + 'x' * 600 + '@example.invalid/report ' + 'safe continuation ' * 40
        )
        self.idea = self.store.create_idea(self.source, [], 'main')
        self.store.save_idea(self.idea)
        self.exp = self.store.create_experiment(self.idea['id'], self.source)
        self.store.update_experiment(self.exp['id'], status='completed', metrics={'score': .9, 'msg': self.source})
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(bindings.override(store=self.store, repo_dir=self.repo))
        contexts.enter_context(patch.object(overview, 'get_current_branch', return_value='main'))
        cache.clear()
        self.addCleanup(cache.clear)
        app = FastAPI()

        @app.middleware('http')
        async def identity(request, call_next):
            request.state.auth_tier = 'admin'
            request.state.agent_id = request.headers.get('X-Agent-Id')
            return await call_next(request)

        for module in (overview, experiments, ideas, message_routes):
            app.include_router(module.router)
        self.client = TestClient(app)

    def safe_get(self, path, **kwargs):
        response = self.client.get(path, **kwargs)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('PREVIEW_USER_SENTINEL', response.text)
        self.assertNotIn('PREVIEW_PASSWORD_SENTINEL', response.text)
        self.assertIn('[REDACTED]', response.text)
        return response.json()

    def test_experiment_summary_and_progress_keep_their_existing_caps(self):
        path = '/api/v1/experiments/' + self.exp['label']
        detail = self.safe_get(path, params={'view': 'summary'})
        self.assertEqual(detail['description'], redact_text(self.source)[:240])
        self.assertIn('_more', detail)
        progress = self.safe_get(path + '/progress', params={'view': 'summary'})
        self.assertEqual(progress['progress']['msg'], redact_text(self.source)[:300])
        self.assertTrue(progress['progress']['_final'])
        self.assertEqual(self.store.get_experiment(self.exp['label'])['description'], self.source)
        self.assertEqual(self.store.get_experiment(self.exp['label'])['metrics']['msg'], self.source)

    def test_first_line_description_projections_and_soft_error_excerpts(self):
        self.store.update_experiment(self.exp['id'], error=self.source)
        rows = self.safe_get('/api/v1/experiments')['experiments']
        self.assertLessEqual(len(rows[0]['idea']), 80)
        self.assertLessEqual(len(rows[0]['description']), 120)
        self.assertLessEqual(len(rows[0]['error']), 242)
        self.assertTrue(rows[0]['error'].endswith(' …'))
        projected = self.safe_get('/api/v1/ideas', params={'fields': 'id,description_short'})
        self.assertLessEqual(len(projected[0]['description_short']), 120)
        self.assertEqual(self.store.get_idea(self.idea['id'])['description'], self.source)

    def test_insight_word_boundaries_preserve_truncation_links(self):
        self.store.add_note(self.idea['id'], self.source, level='insight')
        result = self.safe_get('/api/v1/leaderboard', params={'metric': 'score'})
        excerpts = [result['key_insights'][0], result['best_idea']['key_insights'][0]]
        for excerpt in excerpts:
            self.assertLessEqual(len(excerpt['text']), 201)
            self.assertTrue(excerpt['text'].endswith('…'))
            self.assertTrue(excerpt['truncated'])
            self.assertEqual(excerpt['full_text_via'], f"GET /api/v1/ideas/{self.idea['id']}/notes")
        self.assertEqual(self.store.get_notes(self.idea['id'], levels={'insight'})[0]['text'], self.source)

    def test_orientation_suggestions_threads_and_reference_index(self):
        suggested = self.store.create_idea(self.source, [], '', status='suggested')
        self.store.save_idea(suggested)
        with patch('the_lab.agents.lookup_agent', return_value={'role': 'worker'}), \
             patch.object(messages, 'threads_digest', return_value={
                 'active_threads': [{'id': 1, 'summary': self.source}], 'active_threads_total': 1,
             }):
            orient = self.safe_get('/api/v1/orient', params={'view': 'summary'}, headers={'X-Agent-Id': 'worker'})
        self.assertEqual(orient['suggested_ideas'][0]['description'], redact_text(self.source)[:200])
        self.assertEqual(orient['suggested_count'], 1)
        self.assertEqual(orient['active_threads'][0]['summary'], redact_text(self.source)[:200])
        reference = self.safe_get('/api/v1/reference-index')
        self.assertEqual(reference['nodes'][0]['description'], redact_text(self.source)[:160])

    def test_suggestion_thread_composes_its_title_from_redacted_text(self):
        response = self.client.post('/api/v1/ideas/suggest', json={'description': self.source})
        self.assertEqual(response.status_code, 201, response.text)
        suggestion = response.json()
        result = self.safe_get(f"/api/v1/threads/{suggestion['thread_id']}", params={'fields': 'tldr'})
        self.assertLessEqual(len(result['title']), len('Suggestion: ') + 180)
        self.assertEqual(self.store.get_idea(suggestion['id'])['description'], self.source)

    def test_first_line_is_chosen_after_complete_multiline_redaction(self):
        description = 'lead api_key="PREVIEW_PASSWORD_SENTINEL\nCONTINUED_SENTINEL" safe\nlast'
        self.store.update_idea(self.idea['id'], description=description)
        projected = self.safe_get('/api/v1/ideas', params={'fields': 'description_short'})
        self.assertEqual(projected[0]['description_short'], 'lead api_key="[REDACTED]" safe')
        self.assertEqual(self.store.get_idea(self.idea['id'])['description'], description)

    def test_ordinary_previews_keep_their_text_limits_and_flags(self):
        ordinary = 'ordinary first line\nsecond line'
        self.store.update_idea(self.idea['id'], description=ordinary)
        self.store.update_experiment(self.exp['id'], description=ordinary, error='ordinary error',
                                     metrics={'score': .9, 'msg': ordinary})
        self.store.add_note(self.idea['id'], ordinary, level='insight')
        detail = self.client.get('/api/v1/experiments/' + self.exp['label'], params={'view': 'summary'}).json()
        self.assertEqual(detail['description'], ordinary)
        rows = self.client.get('/api/v1/experiments').json()['experiments']
        self.assertEqual((rows[0]['idea'], rows[0]['description'], rows[0]['error']),
                         ('ordinary first line', 'ordinary first line', 'ordinary error'))
        result = self.client.get('/api/v1/leaderboard', params={'metric': 'score'}).json()
        self.assertEqual(result['best_idea']['key_insights'], [{'text': ordinary}])

"""Queue setup uses a validated proposal; these tests never run a model or jobs."""
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from the_lab import cli, cli_prompts, init_queue


def local_config(**changes):
    return {'resources': [{'name': 'local', 'kind': 'local', 'capacity': 1, 'unit_kind': 'none'}],
            'queue': {'paused': False, 'dispatch_interval_s': 2.0}, **changes}


class InitQueueTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        (self.repo / '.the_lab').mkdir()
        self.live = self.repo / '.the_lab/queue.json'
        self.candidate = self.repo / 'proposal.json'

    def test_question_offers_execution_choices_and_preserves_existing_by_default(self):
        self.live.write_text(json.dumps(local_config()))
        with patch.object(cli_prompts, 'choose', return_value='keep') as choose, patch.object(cli_prompts, 'text') as text:
            self.assertIsNone(init_queue.ask_preferences(self.repo))
        self.assertEqual({value for _, value in choose.call_args.args[1]}, {'local', 'slurm', 'custom', 'keep'})
        self.assertEqual(choose.call_args.kwargs['default'], 'keep')
        text.assert_not_called()

    def test_proposal_is_validated_before_atomic_publication(self):
        self.live.write_text(json.dumps(local_config()))
        original = self.live.read_bytes()
        proposed = local_config(resources=[{'name': 'cluster', 'kind': 'slurm', 'capacity': 4,
            'executor_config': {'ssh_host': 'research-login', 'partition': 'gpu'}}])
        self.candidate.write_text(json.dumps(proposed))
        pools, config = init_queue.apply_proposal(self.repo, self.candidate, original)
        self.assertEqual(pools, [('cluster', 'slurm', 4)])
        self.assertFalse(config['paused'])
        self.assertEqual(json.loads(self.live.read_text())['resources'][0]['name'], 'cluster')

    def test_invalid_and_unsupported_configs_leave_existing_queue_untouched(self):
        self.live.write_text(json.dumps(local_config()))
        original = self.live.read_bytes()
        invalid = [local_config(resources=[{'name': 'remote', 'kind': 'ssh'}]),
            local_config(resources=[{'name': 'remote', 'kind': 'local', 'executor_config': {'ssh_host': 'elsewhere'}}]),
            local_config(resources=[{'name': 'cluster', 'kind': 'slurm'}]),
            local_config(resources=[]), local_config(queue={'paused': 'false'}),
            local_config(queue={'dispatch_interval_s': float('nan')}),
            local_config(resources=[{'name': 'bad', 'capacity': True}]),
            local_config(resources=[{'name': 'bad', 'jobs_per_unit': float('inf')}])]
        for proposal in invalid:
            with self.subTest(proposal=proposal):
                self.candidate.write_text(json.dumps(proposal))
                with self.assertRaises((ValueError, TypeError)):
                    init_queue.apply_proposal(self.repo, self.candidate, original)
                self.assertEqual(self.live.read_bytes(), original)

    def test_incomplete_paused_config_is_valid_but_concurrent_changes_are_preserved(self):
        self.candidate.write_text(json.dumps({'resources': [], 'queue': {'paused': True}}))
        pools, config = init_queue.apply_proposal(self.repo, self.candidate, None)
        self.assertEqual(pools, [])
        self.assertTrue(config['paused'])
        changed = self.live.read_bytes()
        with self.assertRaisesRegex(ValueError, 'changed during setup'):
            init_queue.apply_proposal(self.repo, self.candidate, None)
        self.assertEqual(self.live.read_bytes(), changed)

    def test_agent_receives_execution_preferences_before_work_and_publishes_a_valid_proposal(self):
        order = []
        def goal(*args):
            order.append('goal')
            return 'Study the example'
        def preferences(repo):
            order.append('question')
            return {'mode': 'slurm', 'details': 'research-login, partition gpu, four jobs'}
        def agent(command, repo, label):
            order.append('agent')
            prompt = command[-1]
            self.assertIn('research-login, partition gpu, four jobs', prompt)
            self.assertLess(prompt.index('First configure'), prompt.index('Then edit'))
            path = Path(re.search(r'Write the proposed configuration ONLY to (.*?);', prompt)[1])
            path.write_text(json.dumps(local_config(resources=[{'name': 'cluster', 'kind': 'slurm',
                'capacity': 4, 'executor_config': {'ssh_host': 'research-login', 'partition': 'gpu'}}])))
            self.assertFalse(self.live.exists(), 'live queue must stay untouched while the agent works')
            return 0
        with patch.object(cli.shutil, 'which', return_value='/fake/claude'), \
             patch.object(cli_prompts, 'choose', return_value='claude'), \
             patch.object(init_queue, 'ask_preferences', side_effect=preferences), \
             patch.object(cli, '_ask_multiline', side_effect=goal), \
             patch('the_lab.init_progress.run_agent', side_effect=agent), \
             patch('sys.stdout', io.StringIO()):
            cli._assist_project_prompt(self.repo, self.repo / '.the_lab/PROMPT.md')
        self.assertEqual(order, ['goal', 'question', 'agent'])
        self.assertEqual(json.loads(self.live.read_text())['resources'][0]['name'], 'cluster')
        self.assertEqual(list((self.repo / '.the_lab').glob('queue-setup-*')), [])

    def test_failed_setup_agent_never_publishes_the_proposal(self):
        self.live.write_text(json.dumps(local_config()))
        original = self.live.read_bytes()
        with patch.object(cli.shutil, 'which', return_value='/fake/codex'), \
             patch.object(cli_prompts, 'choose', return_value='codex'), \
             patch.object(init_queue, 'ask_preferences', return_value={'mode': 'local', 'details': ''}), \
             patch.object(cli, '_ask_multiline', return_value=''), \
             patch('the_lab.init_progress.run_agent', return_value=1), \
             patch('sys.stdout', io.StringIO()):
            cli._assist_project_prompt(self.repo, self.repo / '.the_lab/PROMPT.md')
        self.assertEqual(self.live.read_bytes(), original)

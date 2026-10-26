"""Setup-agent progress stays live, readable, and bounded. No model calls."""
import io
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from the_lab import cli, cli_prompts
from the_lab.init_progress import AgentEvents, LiveTail, run_agent


class InitProgressTests(TestCase):
    def test_claude_partial_text_is_not_repeated_by_the_completed_message(self):
        events = AgentEvents()
        partial = {'type': 'stream_event', 'event': {'type': 'content_block_delta',
                   'delta': {'type': 'text_delta', 'text': 'Reading the project…'}}}
        self.assertEqual(events.parse(json.dumps(partial)), [('text', 'Reading the project…')])
        completed = {'type': 'assistant', 'message': {'content': [
            {'type': 'text', 'text': 'Reading the project…'},
            {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': 'README.md'}}]}}
        self.assertEqual(events.parse(json.dumps(completed)), [('line', 'Read: README.md')])
        completed['message']['content'] = [{'type': 'text', 'text': 'Updated the prompt.'}]
        self.assertEqual(events.parse(json.dumps(completed)), [('line', 'Updated the prompt.')])

    def test_codex_commands_files_and_failures_are_readable(self):
        events = AgentEvents()
        def parse(kind, item):
            return events.parse(json.dumps({'type': kind, 'item': item}))
        self.assertEqual(parse('item.started', {'type': 'command_execution', 'command': 'ls'}), [('line', '$ ls')])
        self.assertEqual(parse('item.completed', {'type': 'command_execution', 'aggregated_output': 'README.md\n', 'exit_code': 2}),
                         [('line', 'README.md\n'), ('line', 'Command exited with code 2')])
        self.assertEqual(parse('item.completed', {'type': 'file_change', 'changes': [{'kind': 'update', 'path': '.the_lab/PROMPT.md'}]}),
                         [('line', 'update: .the_lab/PROMPT.md')])
        self.assertEqual(events.parse('{"type":"turn.failed","error":{"message":"Not authenticated"}}'), [('line', 'Error: Not authenticated')])
        self.assertEqual(events.parse('{"type":"result","is_error":true,"errors":["Budget reached"]}'), [('line', 'Error: Budget reached')])
        self.assertEqual(events.parse('Connection failed'), [('line', 'Connection failed')])
        self.assertEqual(events.parse('{"type":"thread.started","thread_id":"secret-envelope"}'), [])

    def test_terminal_tail_is_bounded_and_strips_agent_terminal_controls(self):
        stream = io.StringIO()
        with patch.object(stream, 'isatty', return_value=True), patch.dict('os.environ', {'TERM': 'xterm'}):
            tail = LiveTail('Setup', stream=stream)
        for index in range(20):
            tail.add('line', f'activity {index}')
        tail.add('text', '\x1b[2Jlast \x1b]0;malicious-title\x07activity')
        tail.render(final='finished')
        output = stream.getvalue()
        self.assertNotIn('activity 13', output)
        self.assertIn('activity 19', output)
        self.assertIn('last activity', output)
        self.assertNotIn('\x1b[2J', output)
        self.assertNotIn('malicious-title', output)
        self.assertEqual(len(tail.lines), 6)

    def test_redirected_output_is_plain_and_partial_text_has_a_final_newline(self):
        stream = io.StringIO()
        tail = LiveTail('Setup', stream=stream)
        tail.render()
        tail.add('text', 'Preparing ')
        tail.add('text', 'the prompt')
        tail.render(final='finished')
        self.assertIn('Preparing the prompt\n  Setup', stream.getvalue())
        self.assertNotIn('\x1b', stream.getvalue())

    def test_runner_drains_large_combined_output_and_keeps_final_diagnostics(self):
        with TemporaryDirectory() as directory:
            script = Path(directory) / 'fake_agent.py'
            script.write_text('import sys,json\n'
                'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"Reading files"}}),flush=True)\n'
                'print("x" * (1024 * 1024 + 1),flush=True)\n'
                'print("Authentication failed",file=sys.stderr,flush=True)\n'
                'sys.exit(3)\n')
            stream = io.StringIO()
            with patch('sys.stderr', stream):
                code = run_agent([sys.executable, str(script)], Path(directory), 'Fixture')
        self.assertEqual(code, 3)
        self.assertIn('Reading files', stream.getvalue())
        self.assertIn('Large output event omitted', stream.getvalue())
        self.assertIn('Authentication failed', stream.getvalue())
        self.assertLess(len(stream.getvalue()), 1000)

    def test_single_installed_provider_still_requires_a_choice_and_can_be_skipped(self):
        with patch.object(cli.shutil, 'which', side_effect=lambda name: '/fake/codex' if name == 'codex' else None), \
             patch.object(cli_prompts, 'choose', return_value=None) as choose, \
             patch.object(cli, '_ask_multiline') as goal, \
             patch('the_lab.init_progress.run_agent') as run:
            cli._assist_project_prompt(Path('/tmp'), Path('/tmp/PROMPT.md'))
        self.assertIn(('Codex', 'codex'), choose.call_args.args[1])
        self.assertIn(('Skip agent assistance', None), choose.call_args.args[1])
        goal.assert_not_called()
        run.assert_not_called()

    def test_selected_provider_uses_streaming_output_flags(self):
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider), \
                 patch.object(cli.shutil, 'which', side_effect=lambda name: '/fake/' + name), \
                 patch.object(cli_prompts, 'choose', return_value=provider), \
                 patch('the_lab.init_queue.ask_preferences', return_value=None), \
                 patch.object(cli, '_ask_multiline', return_value='Study the example'), \
                 patch('the_lab.init_progress.run_agent', return_value=0) as run, \
                 patch('sys.stdout', io.StringIO()):
                cli._assist_project_prompt(Path('/tmp'), Path('/tmp/PROMPT.md'))
                command = run.call_args.args[0]
                self.assertEqual(command[0], '/fake/' + provider)
                self.assertIn('Study the example', command[-1])
                self.assertIn('--include-partial-messages' if provider == 'claude' else '--json', command)

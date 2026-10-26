"""Command design contracts: discoverability, aliases and clean machine output."""
import contextlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from the_lab import agent_cli, cli, cli_output as ui, launch_config
from the_lab.sandbox import save_runtime_info


class CliUxTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'project'
        self.repo.mkdir()
        self.env = patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.root / 'user')}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def capture(self, entrypoint, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            entrypoint(args)
        return out.getvalue(), err.getvalue()

    def help(self, entrypoint, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as done:
            entrypoint([*args, '--help'])
        self.assertEqual(done.exception.code, 0)
        self.assertFalse((self.repo / '.the_lab').exists())
        return out.getvalue()

    def test_root_help_is_a_command_directory_and_serve_help_has_server_options(self):
        root = self.help(cli.main, [])
        for command in ('init', 'config', 'serve', 'agent', 'messages', 'wait LABEL', 'whoami', 'fetch-dashboard'):
            self.assertIn(command, root)
        self.assertNotIn('--insecure-public', root)
        serve = self.help(cli.main, ['serve'])
        self.assertIn('usage: the-lab serve', serve)
        self.assertIn('--repo PATH', serve)
        self.assertIn('--port PORT', serve)
        self.assertIn('--insecure-public', serve)

    def test_agent_help_teaches_canonical_flags_and_provider_separator(self):
        text = self.help(agent_cli.main, [])
        for flag in ('--provider {claude,codex}', '--interval TIME', '--worktree', '--no-worktree', '--permissions {automatic,ask}', '-- PROVIDER_OPTIONS'):
            self.assertIn(flag, text)
        self.assertNotIn('--no-skip-permissions', text)
        self.assertNotIn('--no-isolated', text)
        self.assertNotIn('--duration', text)
        self.assertNotIn('--agent ', text)
        self.assertIn('usage: the-lab agent new', self.help(cli.main, ['agent', 'new']))

    def test_command_help_uses_the_right_command_and_has_no_side_effects(self):
        for entrypoint, commands in ((agent_cli.main, (['new'], ['resume'], ['roles'], ['list'], ['config'])),
                                    (cli.main, (['init'], ['config'], ['wait'], ['messages'], ['whoami'], ['fetch-dashboard']))):
            for command in commands:
                with self.subTest(command=command, entrypoint=entrypoint.__module__):
                    text = self.help(entrypoint, command)
                    expected = ('the-lab-agent' if entrypoint == agent_cli.main else 'the-lab') + ' ' + command[0]
                    self.assertIn(expected, text)

    def test_agent_aliases_and_both_executables_resolve_the_same_plan(self):
        base = ['new', '--repo', str(self.repo), '--no-input', '--dry-run']
        variants = [
            (agent_cli.main, base + ['--provider', 'codex', '--mode', 'loop', '--interval', '30s', '--no-worktree', '--permissions', 'ask']),
            (agent_cli.main, base + ['--agent', 'codex', '--mode', 'loop', '--duration', '30s', '--no-isolated', '--no-skip-permissions']),
            (cli.main, ['agent', *base, '--provider', 'codex', '--mode', 'loop', '-d', '30s', '--no-worktree', '--permissions', 'ask']),
        ]
        plans = []
        for entrypoint, args in variants:
            out, err = self.capture(entrypoint, args)
            self.assertEqual(err, '')
            self.assertNotIn('\x1b', out)
            plans.append(json.loads(out))
        self.assertEqual(plans[0], plans[1])
        self.assertEqual(plans[0], plans[2])
        self.assertEqual((plans[0]['interval'], plans[0]['isolated']), ('30s', False))
        self.assertFalse((self.repo / '.the_lab').exists())

    def test_positive_options_override_saved_false_values(self):
        launch_config.save(self.repo, {'agent': {'isolated': False, 'permissions': 'ask'}})
        for options in (['--worktree', '--permissions', 'automatic'], ['--isolated', '--skip-permissions']):
            out, _ = self.capture(agent_cli.main, ['new', '--repo', str(self.repo), '--no-input', '--dry-run', *options])
            self.assertTrue(json.loads(out)['isolated'])

    def test_server_project_option_matches_legacy_positional_path(self):
        left, _ = self.capture(cli.main, ['serve', '--repo', str(self.repo), '--port', '8123', '--dry-run'])
        right, _ = self.capture(cli.main, [str(self.repo), '--port', '8123', '--dry-run'])
        self.assertEqual(json.loads(left), json.loads(right))
        self.assertFalse((self.repo / '.the_lab').exists())

    def test_invalid_values_and_conflicting_projects_produce_short_actionable_errors(self):
        cases = [(cli.main, ['serve', '--port', '70000']),
                 (cli.main, ['serve', str(self.repo), '--repo', str(self.root)]),
                 (cli.main, ['init', str(self.repo), '--repo', str(self.root)]),
                 (agent_cli.main, ['new', '--permissions', 'mystery']),
                 (agent_cli.main, ['list', '--limit', '-1'])]
        for entrypoint, args in cases:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as done:
                    entrypoint(args)
                self.assertEqual(done.exception.code, 2)
                self.assertIn('--help', err.getvalue())
                self.assertLessEqual(len(err.getvalue().splitlines()), 3)
        self.assertFalse((self.repo / '.the_lab').exists())

    def test_no_https_really_overrides_discovered_https_for_clients(self):
        save_runtime_info(self.repo, {'api_scheme': 'https', 'api_port': 8123})
        from argparse import Namespace
        base, ctx = cli._client_api(Namespace(repo=str(self.repo), url=None, port=None, https=False))
        self.assertEqual(base, 'http://localhost:8123/api/v1')
        self.assertIsNone(ctx)

    def test_colors_are_opt_in_to_a_real_terminal_and_respect_no_color(self):
        for env, expected in (({}, True), ({'NO_COLOR': ''}, False), ({'TERM': 'dumb'}, False)):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                stream = io.StringIO()
                with patch.object(stream, 'isatty', return_value=True):
                    ui.summary('Server', [('URL', 'https://localhost:8123')], stream=stream)
                self.assertEqual('\x1b[' in stream.getvalue(), expected)
                plain = io.StringIO()
                ui.summary('Server', [('URL', 'https://localhost:8123')], stream=plain)
                self.assertNotIn('\x1b', plain.getvalue())

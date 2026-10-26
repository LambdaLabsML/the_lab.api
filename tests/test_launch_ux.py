"""Launch contracts: precedence, read-only planning, cancellation and resume ownership."""
import contextlib
import io
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from the_lab import agent_cli, cli, cli_prompts, launch_config, launch_ui
from the_lab.sandbox import save_runtime_info

SID = '01a0ae9d-4100-73b0-a862-8970975350d8'


class _LaunchFixture:
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.repo = self.root / 'project'; self.repo.mkdir()
        (self.repo / '.git').mkdir()
        self.env = patch.dict(os.environ, {'XDG_CONFIG_HOME':str(self.root / 'user')}, clear=True)
        self.env.start(); self.addCleanup(self.env.stop)


class LaunchConfigTests(_LaunchFixture, TestCase):
    def test_flags_env_project_user_and_explicit_false_have_distinct_precedence(self):
        launch_config.save(self.repo, {'agent':{'provider':'claude','role':'planner','isolated':False},
                                     'server':{'port':8001,'https':True}}, global_defaults=True)
        launch_config.save(self.repo, {'agent':{'provider':'codex','role':'worker'}, 'server':{'port':8002}})
        with patch.dict(os.environ, {'THE_LAB_ROLE':'reviewer','THE_LAB_PORT':'8003'}):
            agent = launch_config.apply(Namespace(role='human', no_isolated=False), 'agent', self.repo)
            server = launch_config.apply(Namespace(https=False), 'server', self.repo)
        self.assertEqual((agent.agent, agent.role, agent.no_isolated), ('codex','human',False))
        self.assertEqual((server.port, server.https), (8003,False))
        self.assertEqual(agent._launch_sources['agent'], 'project')
        self.assertEqual(agent._launch_sources['role'], 'flag')
        self.assertEqual(server._launch_sources['port'], 'environment')
        self.assertEqual(server._launch_sources['https'], 'flag')

    def test_models_are_selected_per_provider_and_can_mask_a_user_default(self):
        launch_config.save(self.repo, {'agent':{'provider':'claude','models':{'claude':'claude-model','codex':'codex-model'}}}, global_defaults=True)
        codex = launch_config.apply(Namespace(agent='codex'), 'agent', self.repo)
        self.assertEqual(codex.model, 'codex-model')
        launch_config.save(self.repo, {'agent':{'models':{'codex':None}}})
        codex = launch_config.apply(Namespace(agent='codex'), 'agent', self.repo)
        self.assertIsNone(codex.model)
        with patch.dict(os.environ, {'THE_LAB_MODEL':'env-model'}):
            self.assertEqual(launch_config.apply(Namespace(agent='codex'), 'agent', self.repo).model,'env-model')
            self.assertEqual(launch_config.apply(Namespace(agent='codex',model='flag-model'), 'agent', self.repo).model,'flag-model')

    def test_global_editor_does_not_read_or_copy_project_settings(self):
        launch_config.save(self.repo, {'agent':{'provider':'claude','role':'globalrole'}}, global_defaults=True)
        launch_config.save(self.repo, {'agent':{'provider':'codex','role':'projectrole'}})
        args = launch_config.apply(Namespace(),'agent',self.repo,include_project=False)
        self.assertEqual((args.agent,args.role),('claude','globalrole'))
        (self.repo/'.the_lab/launch.json').write_text('broken project JSON')
        self.assertEqual(launch_config.apply(Namespace(),'agent',self.repo,include_project=False).agent,'claude')

    def test_connection_discovery_is_shared_and_explicit_url_wins(self):
        save_runtime_info(self.repo, {'api_scheme':'https','api_port':30033})
        args = launch_config.apply(Namespace(), 'agent', self.repo)
        self.assertEqual(launch_config.api_base(args,self.repo), 'https://localhost:30033/api/v1')
        with patch.dict(os.environ, {'THE_LAB_API_URL':'https://lab.example/base'}):
            args = launch_config.apply(Namespace(port=9009), 'agent', self.repo)
            self.assertEqual(launch_config.api_base(args,self.repo), 'https://lab.example:9009/base/api/v1')
            args = launch_config.apply(Namespace(url='http://other.example:7',port=99,https=True), 'agent', self.repo)
            self.assertEqual(launch_config.api_base(args,self.repo),'http://other.example:7/api/v1')

    def test_server_defaults_connect_clients_before_first_server_start(self):
        launch_config.save(self.repo, {'server':{'port':8123,'https':True}})
        self.assertEqual(launch_config.api_base(Namespace(),self.repo),'https://localhost:8123/api/v1')

    def test_server_reuses_discovered_port_and_tls_unless_overridden(self):
        save_runtime_info(self.repo, {'api_scheme':'https','api_port':30033,'api_host':'0.0.0.0'})
        args=launch_config.apply(Namespace(),'server',self.repo)
        self.assertEqual((args.port,args.https,args.host),(30033,True,'127.0.0.1'))
        self.assertEqual(args._launch_sources['port'],'discovered')
        launch_config.save(self.repo,{'server':{'port':8123,'https':False}})
        args=launch_config.apply(Namespace(),'server',self.repo)
        self.assertEqual((args.port,args.https),(8123,False))

    def test_plain_prompt_validation_retries_without_losing_the_flow(self):
        with patch.object(cli_prompts,'interactive',return_value=True),patch('builtins.input',side_effect=['0m','15m']),contextlib.redirect_stderr(io.StringIO()):
            value=cli_prompts.text('Interval',validate=lambda value:launch_config.validate({'agent':{'duration':value}}))
        self.assertEqual(value,'15m')

    def test_worktree_and_nested_paths_resolve_to_owning_project(self):
        worktree = self.repo / '.the_lab/agents/calm_owl/src'
        worktree.mkdir(parents=True)
        launch_config.save(worktree, {'agent':{'provider':'codex'}})
        self.assertEqual(launch_config.project_root(worktree),self.repo)
        self.assertTrue((self.repo/'.the_lab/launch.json').exists())
        self.assertFalse((worktree/'.the_lab').exists())

    def test_read_only_resolution_does_not_initialize_a_project(self):
        before = set(self.repo.iterdir())
        args = launch_config.apply(Namespace(), 'agent', self.repo)
        self.assertFalse(launch_ui.sandbox_enabled(args,self.repo))
        self.assertEqual(launch_config.api_base(args,self.repo),'http://localhost:8000/api/v1')
        self.assertEqual(set(self.repo.iterdir()),before)
        self.assertFalse(launch_config.initialized(self.repo))

    def test_directory_alone_does_not_count_as_setup_but_named_roles_do(self):
        (self.repo/'.the_lab').mkdir()
        self.assertFalse(launch_config.initialized(self.repo))
        (self.repo/'.the_lab/PROMPT.worker.md').write_text('Worker prompt')
        self.assertTrue(launch_config.initialized(self.repo))

    def test_invalid_config_is_actionable_and_never_echoes_a_secret(self):
        for data in ({'agent':{'provider':['codex']}}, {'server':{'port':False}},
                     {'agent':{'sandbox':'maybe'}}, {'agent':{'duration':'0m'}},
                     {'connection':{'url':'https://alice:super-secret@host/api/v1'}},
                     {'agent':{'password':'super-secret'}}):
            with self.subTest(data=list(data)):
                with self.assertRaises(launch_config.LaunchConfigError) as caught:
                    launch_config.save(self.repo,data)
                self.assertNotIn('super-secret',str(caught.exception))
        self.assertFalse((self.repo/'.the_lab').exists())


class LauncherFlowTests(_LaunchFixture, TestCase):
    def _plan(self, **changes):
        args=Namespace(command=None, prompt_file='PROMPT.md',resume=None,no_input=False,
                       interactive=False,dry_run=False, **changes)
        return launch_config.apply(args,'agent',self.repo)

    def test_resume_picker_infers_provider_role_and_ownership(self):
        args=self._plan();args.command='resume'
        row={'agent_id':'calm_owl','provider':'codex','session_id':SID,'role':'worker','lab':str(self.repo),'running':False}
        with patch.object(cli_prompts,'interactive',return_value=True), patch.object(cli_prompts,'choose',return_value=0):
            self.assertTrue(launch_ui.prepare_agent(args,self.repo,__import__('argparse').ArgumentParser(),['resume'],
                sessions=lambda **kw:[row,dict(row,session_id='another-id')],resolve_session=lambda *a:None))
        self.assertEqual((args.agent,args.role,args.resume),('codex','worker',SID))
        self.assertEqual(args._launch_sources['agent'],'session')

    def test_resume_selector_reports_ambiguity_without_prompting_in_scripts(self):
        args=self._plan();args.command='resume';args.prompt_file='calm_owl';args.no_input=True
        rows=[{'agent_id':'calm_owl','provider':'codex','session_id':sid} for sid in (SID,'second')]
        with patch.object(cli_prompts,'choose') as choose, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                launch_ui.prepare_agent(args,self.repo,__import__('argparse').ArgumentParser(),['resume','calm_owl','--no-input'],sessions=lambda **kw:rows,resolve_session=lambda *a:None)
        self.assertEqual(stopped.exception.code,2);choose.assert_not_called()

    def test_cancel_from_first_menu_creates_no_files_or_agents(self):
        args=self._plan()
        with patch.object(cli_prompts,'interactive',return_value=True),patch.object(cli_prompts,'choose',return_value='exit'),patch.object(cli,'cmd_init') as setup:
            self.assertFalse(launch_ui.prepare_agent(args,self.repo,None,[],sessions=lambda **kw:[],resolve_session=lambda *a:None))
        setup.assert_not_called();self.assertFalse((self.repo/'.the_lab').exists())

    def test_back_returns_to_the_launcher_instead_of_launching(self):
        (self.repo/'.the_lab').mkdir();(self.repo/'.the_lab/PROMPT.md').write_text('Project')
        args=self._plan(agent='codex',role='default')
        with patch.object(cli_prompts,'interactive',return_value=True),patch.object(cli_prompts,'choose',side_effect=['new',cli_prompts.BACK,'exit']):
            self.assertFalse(launch_ui.prepare_agent(args,self.repo,None,[],sessions=lambda **kw:[],resolve_session=lambda *a:None))

    def test_ctrl_c_is_never_a_yes_during_setup(self):
        with patch.object(cli_prompts,'interactive',return_value=True),patch('builtins.input',side_effect=KeyboardInterrupt),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:cli._ask_yn('Initialize?',default=True)
        self.assertEqual(stopped.exception.code,130)

    def test_noninteractive_init_requires_explicit_defaults_and_is_idempotent(self):
        with patch.object(cli_prompts,'interactive',return_value=False),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:cli.cmd_init(str(self.repo),no_input=True)
        self.assertEqual(stopped.exception.code,2);self.assertFalse((self.repo/'.the_lab').exists())
        with patch.object(cli,'_ensure_dashboard'),contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cli.cmd_init(str(self.repo),no_input=True,yes=True))
            prompt=self.repo/'.the_lab/PROMPT.md';prompt.write_text('User-owned prompt')
            self.assertTrue(cli.cmd_init(str(self.repo),no_input=True,yes=True))
        self.assertEqual(prompt.read_text(),'User-owned prompt')
        self.assertFalse((self.repo/'.claude').exists())
        self.assertFalse((self.repo/'.mcp.json').exists())

    def test_dry_runs_do_not_create_prompt_credentials_or_worktrees(self):
        for entrypoint,argv in ((agent_cli.main,['new','--repo',str(self.repo),'--agent','codex','--dry-run','--no-input']),
                                (cli.main,[str(self.repo),'--port','9123','--dry-run'])):
            with self.subTest(entrypoint=entrypoint.__module__),contextlib.redirect_stdout(io.StringIO()) as output:
                entrypoint(argv)
            plan=json.loads(output.getvalue());self.assertEqual(plan['repo'],str(self.repo))
            self.assertFalse((self.repo/'.the_lab').exists())

    def test_bare_commands_in_a_pipe_fail_instead_of_launching(self):
        for entrypoint in (cli.main,agent_cli.main):
            with self.subTest(entrypoint=entrypoint.__module__),patch.object(cli_prompts,'interactive',return_value=False),contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stopped:entrypoint([])
                self.assertEqual(stopped.exception.code,2)

    def test_existing_server_menu_does_not_start_a_second_server(self):
        (self.repo/'.the_lab').mkdir();(self.repo/'.the_lab/PROMPT.md').write_text('Project')
        args=launch_config.apply(Namespace(),'server',self.repo)
        with patch.object(launch_ui,'reachable',return_value=True),patch.object(cli_prompts,'choose',return_value='exit') as menu:
            self.assertFalse(launch_ui.server_start(args,self.repo))
        labels=[title for title,value in menu.call_args.args[1]]
        self.assertNotIn('Start server',labels)

    def test_server_settings_stay_open_for_multiple_edits_and_refresh_values(self):
        with patch.object(cli_prompts, 'choose', side_effect=['port', 'https', cli_prompts.BACK]) as choose, \
             patch.object(cli_prompts, 'text', return_value='8123'), \
             patch.object(cli_prompts, 'confirm', return_value=True), \
             contextlib.redirect_stderr(io.StringIO()):
            launch_ui.configure(self.repo, section='server')
        self.assertEqual(launch_config.merged(self.repo)['server'], {'port':8123, 'https':True})
        self.assertEqual([call.args[0] for call in choose.call_args_list], ['Server defaults'] * 3)
        self.assertIn(('Port · 8123', 'port'), choose.call_args_list[1].args[1])
        self.assertIn(('HTTPS · on', 'https'), choose.call_args_list[2].args[1])

    def test_done_returns_to_settings_categories_until_explicit_exit(self):
        with patch.object(cli_prompts, 'choose', side_effect=[
                'server', cli_prompts.BACK, 'agent', cli_prompts.BACK,
                'connection', cli_prompts.BACK, cli_prompts.BACK]) as choose:
            launch_ui.configure(self.repo)
        self.assertEqual([call.args[0] for call in choose.call_args_list], [
            'Defaults', 'Server defaults', 'Defaults', 'Change launch settings',
            'Defaults', 'Connection defaults', 'Defaults'])
        self.assertFalse((self.repo/'.the_lab').exists())

    def test_login_is_private_confirmed_and_not_in_json_or_environment(self):
        from the_lab.local_credentials import read_local_credentials
        with patch.object(cli_prompts, 'text', side_effect=['alice', 'mismatch', 'different', 'new-secret', 'new-secret']) as text, \
             contextlib.redirect_stderr(io.StringIO()) as output:
            launch_ui.configure_login(self.repo)
        self.assertEqual(read_local_credentials(self.repo), ('alice', 'new-secret'))
        self.assertEqual((self.repo/'.the_lab/env').stat().st_mode & 0o777, 0o600)
        self.assertIn('/.the_lab/env', (self.repo/'.gitignore').read_text())
        self.assertNotIn('THE_LAB_PASSWORD', os.environ)
        self.assertFalse((self.repo/'.the_lab/launch.json').exists())
        self.assertIn('did not match', output.getvalue())
        self.assertNotIn('new-secret', output.getvalue())
        self.assertNotIn('mismatch', output.getvalue())
        self.assertTrue(all(call.kwargs.get('password') for call in text.call_args_list[1:]))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            launch_ui.config_command(['--json'], self.repo)
        self.assertNotIn('new-secret', output.getvalue())

    def test_login_can_keep_existing_password_and_cancellation_leaves_it_unchanged(self):
        from the_lab.local_credentials import read_local_credentials, save_local_credentials
        save_local_credentials(self.repo, scheme='http', port=8000, user='alice', password='old-secret')
        with patch.object(cli_prompts, 'text', side_effect=['bob', '']), contextlib.redirect_stderr(io.StringIO()):
            launch_ui.configure_login(self.repo)
        self.assertEqual(read_local_credentials(self.repo), ('bob', 'old-secret'))
        original=(self.repo/'.the_lab/env').read_bytes()
        with patch.object(cli_prompts, 'text', side_effect=['bob', 'new-secret', SystemExit(130)]):
            with self.assertRaises(SystemExit):
                launch_ui.configure_login(self.repo)
        self.assertEqual((self.repo/'.the_lab/env').read_bytes(), original)

    def test_global_defaults_never_offer_or_write_a_project_login(self):
        with patch.object(cli_prompts, 'choose', side_effect=['server', cli_prompts.BACK, cli_prompts.BACK]) as choose:
            launch_ui.configure(self.repo, global_defaults=True)
        for call in choose.call_args_list:
            self.assertNotIn('login', [value for title, value in call.args[1]])
        self.assertFalse((self.repo/'.the_lab').exists())

    def test_sandbox_preflight_fails_before_agent_registration(self):
        (self.repo/'.the_lab').mkdir();(self.repo/'.the_lab/PROMPT.md').write_text('Project')
        with patch.object(agent_cli,'_agent_binary',return_value=sys.executable),patch.object(agent_cli,'sandbox_capabilities',return_value={'available':False,'details':'Fixture sandbox is missing'}),patch('urllib.request.urlopen') as api,contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                agent_cli.main(['new','--repo',str(self.repo),'--agent','codex','--sandbox','on','--no-input'])
        self.assertEqual(stopped.exception.code,2);api.assert_not_called()
        self.assertFalse((self.repo/'.the_lab/agents').exists())

    def test_server_restores_matching_credentials_and_explicit_no_auth_disables_them(self):
        from the_lab.local_credentials import save_local_credentials
        for disable in (False,True):
            with self.subTest(no_auth=disable):
                os.environ.update(THE_LAB_USER='alice',THE_LAB_PASSWORD='fixture-private-password')
                save_local_credentials(self.repo,scheme='http',port=8123)
                os.environ.pop('THE_LAB_USER');os.environ.pop('THE_LAB_PASSWORD')
                with patch.object(cli,'_find_dashboard_dir',return_value=None),patch('uvicorn.run') as serve,contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                    cli.main(['serve',str(self.repo),'--port','8123','--no-input',*(['--no-auth'] if disable else [])])
                serve.assert_called_once()
                self.assertEqual(bool(os.environ.get('THE_LAB_PASSWORD')),not disable)
                self.assertEqual((self.repo/'.the_lab/env').exists(),not disable)

    def test_rejected_server_launch_does_not_replace_discovery_or_saved_credentials(self):
        from the_lab.local_credentials import save_local_credentials
        os.environ.update(THE_LAB_USER='alice',THE_LAB_PASSWORD='fixture-private-password')
        save_local_credentials(self.repo,scheme='http',port=8123)
        save_runtime_info(self.repo,{'api_scheme':'http','api_port':8123})
        original=(self.repo/'.the_lab/env').read_text()
        os.environ.pop('THE_LAB_USER');os.environ.pop('THE_LAB_PASSWORD')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                cli.main(['serve',str(self.repo),'--port','9000','--host','0.0.0.0','--no-auth','--no-input'])
        self.assertEqual(stopped.exception.code,2)
        self.assertEqual((self.repo/'.the_lab/env').read_text(),original)
        self.assertEqual(launch_config.runtime_defaults(self.repo)['api_port'],8123)

    def test_server_retains_project_login_when_changing_its_port(self):
        from the_lab.local_credentials import save_local_credentials, load_local_credentials
        save_local_credentials(self.repo, scheme='http', port=8000, user='alice', password='private-secret')
        with patch.object(cli,'_find_dashboard_dir',return_value=None),patch('uvicorn.run') as serve, \
             contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            cli.main(['serve',str(self.repo),'--port','8123','--no-input'])
        serve.assert_called_once()
        self.assertEqual(os.environ.get('THE_LAB_PASSWORD'), 'private-secret')
        os.environ.pop('THE_LAB_USER');os.environ.pop('THE_LAB_PASSWORD')
        self.assertFalse(load_local_credentials(self.repo, 'http://localhost:8000/api/v1'))
        self.assertTrue(load_local_credentials(self.repo, 'http://localhost:8123/api/v1'))

    def test_single_mode_flag_overrides_a_saved_loop_default(self):
        launch_config.save(self.repo,{'agent':{'mode':'loop'}})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            agent_cli.main(['new','--repo',str(self.repo),'--mode','single','--agent','codex','--dry-run','--no-input'])
        self.assertEqual(json.loads(out.getvalue())['mode'],'single')

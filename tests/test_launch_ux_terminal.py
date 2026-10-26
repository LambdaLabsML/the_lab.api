"""Real terminal menus and process handoff, using fake providers and a local API."""
import errno
import http.server
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

SID='01a0ae9d-4100-73b0-a862-8970975350d8'


class TerminalLaunchTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.repo=self.root/'project';self.repo.mkdir()
        (self.repo/'.git').mkdir();(self.repo/'.the_lab').mkdir()
        (self.repo/'.the_lab/PROMPT.md').write_text('Default fixture prompt')
        (self.repo/'.the_lab/PROMPT.worker.md').write_text('Worker fixture prompt')
        self.worktree=self.repo/'.the_lab/agents/calm_owl';self.worktree.mkdir(parents=True)
        self.requests=[];outer=self
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def reply(self,data):
                raw=json.dumps(data).encode();self.send_response(200)
                self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def do_GET(self):self.reply([] if self.path.endswith('/agents') else {'status':'ok'})
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
                outer.requests.append((self.path,data))
                self.reply({'agent_id':'calm_owl','worktree':str(outer.worktree),'branch':'agent_init_calm_owl','parent_branch':'main'} if self.path.endswith('/agents/register') else {})
            def do_DELETE(self):self.reply({'status':'ok'})
        self.server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
        self.base=f'http://127.0.0.1:{self.server.server_port}/api/v1'
        self.bin=self.root/'bin';self.bin.mkdir();self.record=self.root/'provider.json'
        for name in ('codex','claude'):
            path=self.bin/name
            path.write_text(f'#!{sys.executable}\nimport os,sys,json\nfrom pathlib import Path\nPath(os.environ["LAUNCH_TEST_RECORD"]).write_text(json.dumps({{"provider":Path(sys.argv[0]).name,"argv":sys.argv[1:],"cwd":os.getcwd(),"agent_id":os.environ.get("THE_LAB_AGENT_ID"),"summary_words":os.environ.get("THE_LAB_SUMMARY_WORDS"),"text_words":os.environ.get("THE_LAB_TEXT_WORDS")}}))\nprint("FAKE_PROVIDER_STARTED",flush=True)\n')
            path.chmod(0o755)
        self.home=self.root/'home';self.home.mkdir()
        self.env={k:v for k,v in os.environ.items() if not k.startswith(('THE_LAB_','LAB_MCP_','CODEX_','CLAUDE_'))}
        self.env.update(HOME=str(self.home),XDG_CONFIG_HOME=str(self.home/'.config'),CODEX_HOME=str(self.home/'.codex'),
            PATH=str(self.bin)+os.pathsep+os.defpath,PYTHONPATH=str(Path(__file__).parents[1]),
            THE_LAB_API_URL=self.base,LAUNCH_TEST_RECORD=str(self.record),TERM='xterm-256color',PROMPT_TOOLKIT_NO_CPR='1')

    def session(self):
        path=self.home/'.codex/sessions'/f'rollout-{SID}.jsonl';path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'type':'session_meta','timestamp':'2026-10-26T10:00:00Z','payload':{'id':SID,'cwd':str(self.worktree),'source':'cli'}})+'\n')
        (self.repo/'.the_lab/agents/history.json').write_text(json.dumps([{'agent_id':'calm_owl','role':'worker'}]))

    def terminal(self,args,*,module='the_lab.agent_cli',cwd=None):
        import fcntl,termios
        master,slave=pty.openpty();fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',40,130,0,0))
        process=subprocess.Popen([sys.executable,'-m',module,*args],cwd=cwd or self.repo,env=self.env,
            stdin=slave,stdout=slave,stderr=slave,start_new_session=True)
        os.close(slave);self.buffer=b'';self.transcript=b''
        def cleanup():
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGTERM);process.wait(timeout=5)
            os.close(master)
        self.addCleanup(cleanup)
        return process,master

    def expect(self,process,fd,text,timeout=12):
        deadline=time.monotonic()+timeout;wanted=text.encode()
        while time.monotonic()<deadline:
            if wanted in self.buffer:
                self.buffer=self.buffer[self.buffer.index(wanted)+len(wanted):];return
            ready,_,_=select.select([fd],[],[],.1)
            if ready:
                try:chunk=os.read(fd,65536)
                except OSError as error:
                    if error.errno==errno.EIO:break
                    raise
                self.buffer+=chunk
                self.transcript+=chunk
            if wanted in self.buffer:
                self.buffer=self.buffer[self.buffer.index(wanted)+len(wanted):];return
            if process.poll() is not None:break
        self.fail(f'Terminal did not show {text!r}: {self.buffer.decode(errors="replace")[-3000:]}')

    def test_arrow_menus_choose_provider_role_and_save_defaults_before_launch(self):
        process,fd=self.terminal([])
        self.expect(process,fd,'Choose an agent');os.write(fd,b'\r')
        self.expect(process,fd,'Agent');os.write(fd,b'\x1b[B\r')
        self.expect(process,fd,'Role');os.write(fd,b'\x1b[B\r')
        self.expect(process,fd,'Ready');os.write(fd,b'\x1b[B\x1b[B\r')
        self.expect(process,fd,'FAKE_PROVIDER_STARTED');process.wait(timeout=8)
        self.assertEqual(process.returncode,0)
        record=json.loads(self.record.read_text());self.assertEqual(record['provider'],'codex')
        self.assertEqual((record['agent_id'],record['cwd']),('calm_owl',str(self.worktree)))
        self.assertEqual((record['summary_words'],record['text_words']),('1','1'))
        saved=json.loads((self.repo/'.the_lab/launch.json').read_text())
        self.assertEqual((saved['agent']['provider'],saved['agent']['role']),('codex','worker'))
        self.assertEqual(self.requests[0][1]['role'],'worker')

    def test_no_argument_picker_resumes_codex_without_asking_provider_or_role_again(self):
        self.session();process,fd=self.terminal([])
        self.expect(process,fd,'Choose an agent');os.write(fd,b'\x1b[B\r')
        self.expect(process,fd,'FAKE_PROVIDER_STARTED');process.wait(timeout=8)
        self.assertEqual(process.returncode,0)
        record=json.loads(self.record.read_text())
        self.assertEqual(record['argv'][record['argv'].index('resume')+1],'--yolo')
        self.assertIn(SID,record['argv']);self.assertIn('--cd',record['argv'])
        self.assertEqual(self.requests[0][1]['resume_agent_id'],'calm_owl')
        self.assertEqual(self.requests[0][1]['role'],'worker')

    def test_agent_name_resume_in_a_pipe_infers_codex_and_reuses_the_worktree(self):
        self.session()
        result=subprocess.run([sys.executable,'-m','the_lab.agent_cli','resume','calm_owl','--no-input'],cwd=self.repo,env=self.env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        record=json.loads(self.record.read_text())
        self.assertEqual(record['provider'],'codex');self.assertIn(SID,record['argv'])
        self.assertEqual(record['cwd'],str(self.worktree))
        self.assertEqual(self.requests[0][1]['resume_agent_id'],'calm_owl')

    def test_ctrl_c_from_menu_does_not_register_or_launch(self):
        process,fd=self.terminal([])
        self.expect(process,fd,'Choose an agent');os.write(fd,b'\x03')
        process.wait(timeout=8)
        self.assertEqual(process.returncode,130)
        self.assertEqual(self.requests,[]);self.assertFalse(self.record.exists())
        self.assertFalse((self.repo/'.the_lab/launch.json').exists())

    def test_server_launcher_detects_a_running_server_and_exits_without_starting_another(self):
        process,fd=self.terminal([],module='the_lab.cli')
        self.expect(process,fd,'The Lab');os.write(fd,b'\x1b[B\x1b[B\x1b[B\r')
        process.wait(timeout=8)
        self.assertEqual(process.returncode,0)
        self.assertEqual(self.requests,[]);self.assertFalse(self.record.exists())
        self.assertFalse((self.repo/'.the_lab/sandbox/runtime.json').exists())

    def test_first_server_launch_enters_setup_and_ctrl_c_stops_before_git_init(self):
        fresh=self.root/'fresh';fresh.mkdir()
        process,fd=self.terminal([],module='the_lab.cli',cwd=fresh)
        # input() is in cooked mode. A real controlling terminal translates
        # Ctrl-C into SIGINT; this subprocess PTY has no foreground group.
        self.expect(process,fd,'Initialize one?');process.send_signal(signal.SIGINT)
        process.wait(timeout=8)
        self.assertEqual(process.returncode,130)
        self.assertFalse((fresh/'.git').exists());self.assertFalse((fresh/'.the_lab').exists())

    def test_server_serve_is_direct_and_honors_explicit_false_in_dry_run(self):
        (self.repo/'.the_lab/launch.json').write_text(json.dumps({'server':{'https':True,'port':9100,'serve_git':True}}))
        result=subprocess.run([sys.executable,'-m','the_lab.cli','serve','--no-input','--no-https','--no-serve-git','--port','9200','--dry-run'],cwd=self.repo,env=self.env,capture_output=True,text=True,timeout=8)
        self.assertEqual(result.returncode,0,result.stderr)
        plan=json.loads(result.stdout)
        self.assertEqual((plan['port'],plan['https'],plan['serve_git']),(9200,False,False))
        self.assertEqual(self.requests,[])

    def test_selected_role_is_not_replaced_by_a_legacy_default_prompt(self):
        (self.repo/'PROMPT.md').write_text('Legacy default must not replace the selected worker role')
        result=subprocess.run([sys.executable,'-m','the_lab.agent_cli','new','--agent','codex','--role','worker','--no-input'],cwd=self.repo,env=self.env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        record=json.loads(self.record.read_text())
        prompt=Path(record['argv'][-1]).read_text()
        self.addCleanup(lambda:Path(record['argv'][-1]).unlink(missing_ok=True))
        self.assertIn('Worker fixture prompt',prompt)
        self.assertNotIn('Legacy default must not replace',prompt)

    def test_custom_prompt_file_is_used_instead_of_a_sibling_default(self):
        (self.repo/'PROMPT.md').write_text('Sibling default must not replace the custom prompt')
        custom=self.repo/'custom.md';custom.write_text('Custom prompt takes precedence')
        result=subprocess.run([sys.executable,'-m','the_lab.agent_cli',str(custom),'--agent','codex','--no-input'],cwd=self.repo,env=self.env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        record=json.loads(self.record.read_text())
        prompt=Path(record['argv'][-1]).read_text()
        self.addCleanup(lambda:Path(record['argv'][-1]).unlink(missing_ok=True))
        self.assertIn('Custom prompt takes precedence',prompt)
        self.assertNotIn('Sibling default must not replace',prompt)

    def test_assisted_init_selects_provider_and_shows_activity_before_it_finishes(self):
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                (self.repo/'.the_lab/queue.json').unlink(missing_ok=True)
                gate = self.root / (provider + '-finish')
                event = ({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Read','input':{'file_path':'README.md'}}]}}
                         if provider == 'claude' else
                         {'type':'item.started','item':{'type':'command_execution','command':'cat README.md'}})
                script = self.bin / provider
                script.write_text(f'#!{sys.executable}\nimport json,time,sys,re\nfrom pathlib import Path\n'
                    f'Path({str(self.record)!r}).write_text(json.dumps({{"prompt":sys.argv[-1]}}))\n'
                    'proposal=re.search(r"Write the proposed configuration ONLY to (.*?);",sys.argv[-1])\n'
                    'if proposal:Path(proposal[1]).write_text(json.dumps({"resources":[{"name":"local","kind":"local","capacity":1}],"queue":{"paused":False}}))\n'
                    f'print({json.dumps(event)!r},flush=True)\n'
                    f'gate=Path({str(gate)!r})\n'
                    'for _ in range(160):\n'
                    '    if gate.exists():break\n'
                    '    time.sleep(.05)\n'
                    'print("Finished fixture setup",file=sys.stderr,flush=True)\n')
                process, fd = self.terminal(['init','--yes','--assist'], module='the_lab.cli')
                self.expect(process, fd, 'Which agent should help with setup?')
                os.write(fd, b'\r' if provider == 'claude' else b'\x1b[B\r')
                self.expect(process, fd, 'Describe the research goal')
                os.write(fd, b'A fixture research projeX\x08ctY\x7f\n\n\n')
                self.expect(process, fd, 'How should experiments run?')
                os.write(fd, b'\r')
                self.expect(process, fd, 'Concurrency, CPU/GPU limits')
                os.write(fd, b'Two local slotX\x08sY\x7f\n')
                self.expect(process, fd, 'Read: README.md' if provider == 'claude' else '$ cat README.md')
                self.assertIsNone(process.poll(), 'Activity must appear while the agent is still running')
                gate.touch()
                self.expect(process, fd, 'Finished fixture setup')
                self.expect(process, fd, 'Next steps:')
                process.wait(timeout=8)
                self.assertEqual(process.returncode, 0)
                prompt = json.loads(self.record.read_text())['prompt']
                self.assertIn('A fixture research project', prompt)
                self.assertIn('Two local slots', prompt)
                self.assertNotIn('\x08', prompt)
                self.assertNotIn('\x7f', prompt)
                self.assertEqual(json.loads((self.repo/'.the_lab/queue.json').read_text())['resources'][0]['name'], 'local')
                self.assertEqual(self.requests, [])

    def test_ctrl_c_during_assisted_init_stops_the_provider_and_its_command(self):
        script = self.bin / 'codex'
        script.write_text(f'#!{sys.executable}\nimport os,sys,json,time,subprocess\nfrom pathlib import Path\n'
            'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"])\n'
            'Path(os.environ["LAUNCH_TEST_RECORD"]).write_text(json.dumps({"pid":os.getpid(),"child":child.pid}))\n'
            'print("Fixture agent is working",flush=True)\n'
            'time.sleep(60)\n')
        process, fd = self.terminal(['init','--yes','--assist'], module='the_lab.cli')
        self.expect(process, fd, 'Which agent should help with setup?')
        os.write(fd, b'\x1b[B\r')
        self.expect(process, fd, 'Describe the research goal')
        os.write(fd, b'A fixture research project\n\n\n')
        self.expect(process, fd, 'How should experiments run?')
        os.write(fd, b'\r')
        self.expect(process, fd, 'Concurrency, CPU/GPU limits')
        os.write(fd, b'\n')
        self.expect(process, fd, 'Fixture agent is working')
        record = json.loads(self.record.read_text())
        def cleanup_provider():
            try:os.killpg(record['pid'], signal.SIGKILL)
            except ProcessLookupError:pass
        self.addCleanup(cleanup_provider)
        process.send_signal(signal.SIGINT)
        process.wait(timeout=8)
        self.assertEqual(process.returncode, 130)
        with self.assertRaises(ProcessLookupError):os.kill(record['pid'], 0)
        child_stat = Path(f'/proc/{record["child"]}/stat')
        if child_stat.exists():
            self.assertEqual(child_stat.read_text().split()[2], 'Z', 'Child command must no longer be running')
        self.assertEqual(self.requests, [])

    def test_init_offers_a_login_with_masked_password_and_confirmation(self):
        (self.repo/'.gitignore').write_text('.the_lab/\n.claude/\n.mcp.json\nPROMPT.md\n.the_lab.agentid\n.the_lab.link\n')
        process, fd = self.terminal(['init'], module='the_lab.cli')
        self.expect(process, fd, 'Have an agent help configure')
        os.write(fd, b'n\n')
        self.expect(process, fd, 'Set up or change the dashboard login')
        os.write(fd, b'y\n')
        self.expect(process, fd, 'Username')
        os.write(fd, b'alice\n')
        self.expect(process, fd, 'Password:')
        os.write(fd, b'fixture-private-password\n')
        self.expect(process, fd, 'Confirm password:')
        self.assertNotIn(b'fixture-private-password', self.transcript)
        os.write(fd, b'fixture-private-password\n')
        self.expect(process, fd, 'Login saved to .the_lab/env')
        self.assertNotIn(b'fixture-private-password', self.transcript)
        self.expect(process, fd, 'Next steps:')
        process.wait(timeout=8)
        self.assertEqual(process.returncode, 0)
        from dotenv import dotenv_values
        values=dotenv_values(self.repo/'.the_lab/env', interpolate=False)
        self.assertEqual((values['THE_LAB_USER'],values['THE_LAB_PASSWORD']), ('alice','fixture-private-password'))
        self.assertEqual((self.repo/'.the_lab/env').stat().st_mode & 0o777,0o600)
        self.assertFalse(self.record.exists())

    def test_settings_can_change_multiple_server_values_in_one_visit(self):
        self.env['TERM']='dumb'
        process, fd = self.terminal(['config'], module='the_lab.cli')
        self.expect(process, fd, 'Defaults')
        self.expect(process, fd, 'Choice (number or search text):')
        os.write(fd, b'2\n')  # Server.
        self.expect(process, fd, 'Server defaults')
        self.expect(process, fd, 'Choice (number or search text):')
        os.write(fd, b'1\n')  # Port.
        self.expect(process, fd, 'Port [8000]:')
        os.write(fd, b'8123\n')
        self.expect(process, fd, 'Port · 8123')
        self.expect(process, fd, 'Choice (number or search text):')
        os.write(fd, b'2\n')  # Host, without returning to Defaults.
        self.expect(process, fd, 'Host [127.0.0.1]:')
        os.write(fd, b'localhost\n')
        self.expect(process, fd, 'Host · localhost')
        self.expect(process, fd, 'Choice (number or search text):')
        os.write(fd, b'6\n')  # Done with Server.
        self.expect(process, fd, 'Defaults')
        self.expect(process, fd, 'Choice (number or search text):')
        os.write(fd, b'5\n')  # Done with settings.
        process.wait(timeout=8)
        self.assertEqual(process.returncode,0)
        config=json.loads((self.repo/'.the_lab/launch.json').read_text())
        self.assertEqual(config['server'], {'port':8123,'host':'localhost'})

    def test_native_options_after_separator_do_not_change_lab_launch_settings(self):
        result = subprocess.run([sys.executable, '-m', 'the_lab.cli', 'agent', 'new',
            '--provider', 'codex', '--role', 'worker', '--permissions', 'ask', '--no-input',
            '--', '--model', 'provider-only-model'],
            cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text())
        self.assertIn('--ask-for-approval', record['argv'])
        self.assertEqual(record['argv'][record['argv'].index('--model') + 1], 'provider-only-model')
        self.assertEqual(record['argv'][-3:-1], ['--model', 'provider-only-model'])
        self.assertEqual(self.requests[0][1]['role'], 'worker')
        self.assertIn('Start calm_owl', result.stderr)
        self.assertNotIn('Generated prompt', result.stderr)
        self.assertNotIn('MCP bridge:', result.stderr)

    def test_main_repository_mode_honors_repo_from_a_different_directory(self):
        result = subprocess.run([sys.executable, '-m', 'the_lab.agent_cli', 'new',
            '--provider', 'codex', '--repo', str(self.repo), '--role', 'worker',
            '--no-worktree', '--sandbox', 'off', '--no-input'],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['cwd'], str(self.repo))
        self.assertEqual(self.requests, [])

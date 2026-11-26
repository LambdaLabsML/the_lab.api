"""Codex attribution, incremental usage, explicit goal states and safe idleness."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import threading
from concurrent.futures import Future
import unittest
from unittest.mock import patch

from the_lab.app_services import bindings
from the_lab import codex_usage as usage, agent_presence as presence


class CodexTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.home = self.root / 'codex'; self.home.mkdir()
        self.worktree = self.root / 'agent'; self.worktree.mkdir()
        self.path = self.home / 'session.jsonl'
        self.env = patch.dict(os.environ, {'CODEX_HOME': str(self.home)})
        self.env.start(); self.addCleanup(self.env.stop)
        usage._files.clear(); usage._discovery.clear(); presence._tail_cache.clear()
        self.session = {'id': 'thread-1', 'path': str(self.path), 'model': 'gpt-6.1-sol'}
        with sqlite3.connect(self.home / 'state_5.sqlite') as db:
            db.execute('create table threads(id text,rollout_path text,model text,cwd text)')
            db.execute('insert into threads values(?,?,?,?)', ('thread-1',str(self.path),'gpt-6.1-sol',str(self.worktree)))
        with sqlite3.connect(self.home / 'goals_1.sqlite') as db:
            db.execute('create table thread_goals(thread_id text,status text,updated_at_ms integer)')

    def write(self, entries, mode='w'):
        with self.path.open(mode) as file:
            for entry in entries: file.write(json.dumps(entry) + '\n')

    def counter(self, inp=1000, cached=800, out=100):
        return {'input_tokens':inp,'cached_input_tokens':cached,'output_tokens':out,'reasoning_output_tokens':out//2}

    def native(self, rid='resp-1', counters=None, thread='thread-1'):
        return {'type':'token_usage_record','payload':{'thread_id':thread,'response_id':rid,'thread_token_usage':counters or self.counter()}}

    def token(self, counters=None):
        return {'type':'event_msg','payload':{'type':'token_count','info':{'total_token_usage':counters or self.counter()}}}

    def event(self, kind, at):
        return {'type':'event_msg','timestamp':datetime.fromtimestamp(at,timezone.utc).isoformat(),'payload':{'type':kind}}

    def test_native_and_legacy_events_count_once_with_cached_input_and_reasoning(self):
        self.write([self.native(),self.token(),self.native(),self.token()])
        result=usage._sample(str(self.worktree))
        self.assertEqual(result['input_tokens'],1000)
        self.assertEqual(result['cached_input_tokens'],800)
        self.assertEqual(result['output_tokens'],100)
        self.assertAlmostEqual(result['cost_usd'],.00148)
        second=usage._sample(str(self.worktree));self.assertEqual(second['input_tokens'],1000)

    def test_append_model_switch_and_partial_line(self):
        self.write([self.token()]);first=usage.parse_session(self.session)
        self.write([{'type':'turn_context','payload':{'model':'gpt-6-astra'}},self.native('resp-2',self.counter(2000,1600,200))],'a')
        with self.path.open('a') as file:file.write('{"type":')
        result=usage._sample(str(self.worktree))
        self.assertEqual(result['input_tokens'],2000)
        self.assertAlmostEqual(result['cost_usd'],.00928)
        offset=usage._files[str(self.path)]['offset'];self.assertLess(offset,self.path.stat().st_size)
        self.assertEqual(usage.parse_session(self.session)['offset'],offset)
        self.write([self.token(self.counter(3000,2400,300))])
        self.assertEqual(usage.parse_session(self.session)['totals']['input_tokens'],3000,'truncation resets parser')

    def test_unknown_model_is_unpriced_and_no_shared_project_attribution(self):
        self.write([{'type':'turn_context','payload':{'model':'future-model'}},self.token()])
        result=usage._sample(str(self.worktree))
        self.assertIsNone(result['cost_usd']);self.assertFalse(result['cost_complete'])
        self.assertEqual(usage.sessions_for(str(self.root / 'other-agent')),[])
        sibling=Path(str(self.worktree)+'_extra');self.assertEqual(usage.sessions_for(str(sibling)),[])

    def test_inherited_foreign_native_and_its_legacy_duplicate_are_ignored(self):
        self.write([self.native(thread='parent'),self.token(),self.native('own',self.counter(100,80,10))])
        self.assertEqual(usage._sample(str(self.worktree))['input_tokens'],100)

    def test_long_context_and_recorded_fast_tier_apply_to_the_request_once(self):
        counters=self.counter(300000,290000,100)
        native=self.native(counters=counters)
        native['payload']['usage']=counters
        self.write([{'type':'turn_context','payload':{'model':'gpt-6.1-sol','service_tier':'priority'}},native,self.token(counters)])
        result=usage._sample(str(self.worktree))
        self.assertAlmostEqual(result['cost_usd'],.199)

    def test_cold_usage_scan_is_background_and_concurrent_reads_share_it(self):
        self.write([self.token()])
        entered=threading.Event(); release=threading.Event()
        def scan(worktree):
            entered.set()
            release.wait(2)
            return {'cost_usd':1.25,'input_tokens':1000,'output_tokens':100}
        with patch.object(usage,'_sample',side_effect=scan) as sampler:
            start=time.monotonic()
            result=usage.usage_snapshot(str(self.worktree))
            self.assertEqual(result['cost_status'],'loading')
            self.assertLess(time.monotonic()-start,.5)
            self.assertTrue(entered.wait(2))
            usage.usage_snapshot(str(self.worktree))
            self.assertEqual(sampler.call_count,1)
            release.set()
            usage._samples[str(self.worktree.resolve())]['future'].result(timeout=2)
            self.assertEqual(usage.usage_snapshot(str(self.worktree))['cost_usd'],1.25)

    def test_goal_snapshot_includes_committed_wal_without_writing_source(self):
        source=self.home/'goals_1.sqlite'
        with sqlite3.connect(source) as writer:
            writer.execute('pragma journal_mode=wal')
            writer.execute('insert into thread_goals values(?,?,?)',('thread-1','paused',1000))
            writer.commit()
            wal=Path(str(source)+'-wal')
            before=(source.stat().st_mtime_ns,wal.stat().st_mtime_ns)
            self.assertEqual(usage.goal_states(['thread-1'])['thread-1']['status'],'paused')
            self.assertEqual(before,(source.stat().st_mtime_ns,wal.stat().st_mtime_ns))
            writer.execute('update thread_goals set status=?',('active',));writer.commit()
            self.assertEqual(usage.goal_states(['thread-1'])['thread-1']['status'],'active')

    def test_presence_requests_return_immediately_and_stale_samples_cannot_nudge(self):
        agent={'agent_id':'worker','worktree':str(self.worktree)}
        future=Future()
        with patch.object(presence._presence_pool,'submit',return_value=future) as submit:
            state=presence.snapshot(self.root,agent)
            self.assertEqual(state['state'],'unknown');self.assertFalse(state['idle_candidate'])
            presence.snapshot(self.root,agent)
            self.assertEqual(submit.call_count,1)
            future.set_result({'state':'idle','working':False,'idle_candidate':True,
                              'observed_at':datetime.fromtimestamp(time.time()-120,timezone.utc).isoformat()})
            state=presence.snapshot(self.root,agent)
            self.assertEqual(state['state'],'unknown');self.assertFalse(state['idle_candidate'])

    def test_turn_is_working_even_with_paused_goal_until_it_completes(self):
        now=time.time();self.write([self.event('task_started',now-30)])
        with sqlite3.connect(self.home / 'goals_1.sqlite') as db:db.execute('insert into thread_goals values(?,?,?)',('thread-1','paused',int((now-10)*1000)))
        agent={'agent_id':'worker','worktree':str(self.worktree),'pid':None}
        state=presence.observe(self.root,agent,now=now)
        self.assertEqual(state['state'],'working');self.assertFalse(state['idle_candidate'])
        self.write([self.event('task_complete',now-5)],'a')
        state=presence.observe(self.root,agent,now=now)
        self.assertEqual(state['state'],'paused');self.assertFalse(state['idle_candidate'])
        self.assertEqual(state['goal_status'],'paused')

    def test_idle_requires_completed_turn_and_unknown_or_remote_pid_never_proves_idle(self):
        now=time.time();agent={'agent_id':'worker','worktree':str(self.worktree),'pid':99999999,'host':'different-host'}
        self.write([self.event('task_started',now-1000)])
        state=presence.observe(self.root,agent,now=now)
        self.assertEqual(state['state'],'unknown');self.assertFalse(state['idle_candidate'])
        self.write([self.event('task_complete',now-500)],'a')
        state=presence.observe(self.root,agent,now=now)
        self.assertEqual(state['state'],'idle');self.assertTrue(state['idle_candidate'])
        self.assertGreaterEqual(state['idle_seconds'],499)
        state=presence.observe(self.root,{**agent,'listening':True},now=now)
        self.assertEqual(state['state'],'waiting');self.assertTrue(state['idle_candidate'])
        state=presence.observe(self.root,{**agent,'worktree':str(self.root/'missing')},now=now)
        self.assertEqual(state['state'],'unknown')

    def test_completed_turn_overrides_an_earlier_api_call_but_new_work_is_detected(self):
        now=time.time();agent={'agent_id':'worker','worktree':str(self.worktree)}
        self.write([self.event('task_started',now-30),self.event('task_complete',now-5)])
        presence.note_work(self.root,'worker',now-10)
        self.assertEqual(presence.observe(self.root,agent,now=now)['state'],'waiting')
        presence.note_work(self.root,'worker',now-2)
        self.assertEqual(presence.observe(self.root,agent,now=now)['state'],'working')


class AgentCostIntegrationTests(unittest.TestCase):
    def test_codex_cost_and_unknown_price_are_preserved_in_live_readings(self):
        from the_lab.routes import agents as routes
        with TemporaryDirectory() as tmp:
            repo=Path(tmp)
            agent={'agent_id':'test','worktree':str(repo/'agent'),'created_at':'2026-10-22T00:00:00Z'}
            sample={'input_tokens':1000,'cached_input_tokens':800,'output_tokens':100,'cost_usd':.00148,'cost_complete':True,'models':['gpt-6.1-sol']}
            with bindings.override(repo_dir=repo), patch.object(routes.agents_mod,'list_agents',return_value=[agent]), patch.object(routes.agents_mod,'list_past_agents',return_value=[]), patch.object(routes,'_find_agent_project_dir',return_value=None), patch.object(routes.codex_usage,'usage_snapshot',return_value=sample) as snapshot:
                result=routes.get_agent_costs()['test']
                self.assertTrue(result['cost_estimated']);self.assertEqual(result['provider'],'codex')
                self.assertEqual(result['readings'][-1]['inTok'],1000)
                self.assertAlmostEqual(result['readings'][-1]['cost'],.00148)
                snapshot.return_value={**sample,'cost_usd':None,'cost_complete':False}
                result=routes.get_agent_costs()['test']
                self.assertIsNone(result['readings'][-1]['cost']);self.assertFalse(result['cost_complete'])


if __name__=='__main__':unittest.main()

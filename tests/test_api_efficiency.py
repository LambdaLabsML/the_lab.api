"""Field discovery/projections, small message contracts, and streaming telemetry."""
import asyncio
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.gzip import GZipMiddleware
from the_lab import cache, messages
from the_lab.api_telemetry import ApiBodySizeMiddleware, ApiTelemetryMiddleware
from the_lab.response_views import project
from the_lab.schema_cache import install_schema_cache
from the_lab.stats import ApiStats, normalize_path
from the_lab.store import Store
from the_lab.routes import experiments, overview, messages as message_routes, operational


class EfficiencyRouteTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name); self.store = Store(self.repo)
        idea = self.store.create_idea('description '*100, [], 'main'); self.store.save_idea(idea)
        self.idea_id = idea['id']
        exp = self.store.create_experiment(self.idea_id, 'experiment '*100, meta={'lr':.01,'slurm_run_token':'secret'})
        self.label = exp['label']
        self.store.update_experiment(self.label,status='completed',metrics={'score':.9,'context':{'peak':42},'literal.dot':17})
        suggested = self.store.create_idea('suggestion '*1000, [], 'suggested'); self.store.save_idea(suggested)
        self.store.update_idea(suggested['id'],status='suggested')
        for target in (experiments, overview, message_routes, operational):
            for name,value in (('REPO_DIR',self.repo),('store',self.store)):
                if hasattr(target,name):
                    p=patch.object(target,name,value);p.start();self.addCleanup(p.stop)
        for name,value in (('store',self.store),('REPO_DIR',self.repo)):
            p=patch('the_lab.deps.'+name,value);p.start();self.addCleanup(p.stop)
        p=patch.object(overview,'get_current_branch',return_value='main');p.start();self.addCleanup(p.stop)
        p=patch('the_lab.agents.lookup_agent',return_value={'role':'worker'});p.start();self.addCleanup(p.stop)
        cache.clear(); messages._cache=messages._cache_path=None
        self.addCleanup(cache.clear);self.addCleanup(self.reset_messages)
        app=FastAPI()
        @app.middleware('http')
        async def identity(request,call_next):
            request.state.auth_tier='admin';request.state.agent_id=request.headers.get('X-Agent-Id')
            return await call_next(request)
        for module in (experiments,overview,message_routes,operational):app.include_router(module.router)
        self.client=TestClient(app)

    def reset_messages(self):messages._cache=messages._cache_path=None

    def test_fields_discovery_nested_projection_and_legacy_full_shape(self):
        catalog=self.client.get('/api/v1/experiments/list').json()
        self.assertIn('metrics.context.peak',catalog['keys']);self.assertNotIn('meta.slurm_run_token',catalog['keys'])
        catalog2=self.client.get('/api/v1/experiments/'+self.label,params={'fields':'list'}).json()
        self.assertIn('metrics.literal.dot',catalog2['keys'])
        path='/api/v1/experiments/'+self.label
        data=self.client.get(path,params={'fields':' label, status,metrics.context.peak,metrics.literal.dot,meta.lr '}).json()
        self.assertEqual(data,{'label':self.label,'status':'completed','metrics':{'context':{'peak':42},'literal.dot':17},'meta':{'lr':.01}})
        full=self.client.get(path,params={'fields':'all'}).json()
        self.assertIn('description',full);self.assertIn('metrics',full);self.assertNotIn('slurm_run_token',full['meta'])
        rows=self.client.get('/api/v1/experiments',params={'fields':'label,status,metrics.score'}).json()
        self.assertIn('total_pages',rows);self.assertEqual(rows['experiments'],[{'label':self.label,'status':'completed','metrics':{'score':.9}}])
        self.assertEqual(self.client.get(path,params={'fields':'made_up'}).status_code,400)
        selected=project({'items':[{'a':1,'b':2,'c':3}]},['items.a','items.b'])
        self.assertEqual(selected,{'items':[{'a':1,'b':2}]})

    def test_status_summary_and_conditional_reads(self):
        path='/api/v1/experiments/'+self.label
        first=self.client.get(path,params={'view':'status'})
        self.assertNotIn('meta',first.json());self.assertNotIn('description',first.json())
        self.assertLess(len(first.content),400)
        same=self.client.get(path,params={'view':'status'},headers={'If-None-Match':first.headers['etag']})
        self.assertEqual((same.status_code,same.content),(304,b''))
        agent=self.client.get(path,params={'view':'status'},headers={'If-None-Match':first.headers['etag'],'X-Agent-Id':'agent-a'})
        self.assertEqual(agent.status_code,200);self.assertTrue(agent.json()['unchanged'])
        self.store.update_experiment(self.label,status='failed')
        changed=self.client.get(path,params={'view':'status'},headers={'If-None-Match':first.headers['etag']})
        self.assertEqual(changed.status_code,200);self.assertEqual(changed.json()['status'],'failed')
        summary=self.client.get(path,params={'view':'summary'}).json()
        self.assertLessEqual(len(summary['description']),240);self.assertNotIn('context',summary['metrics'])
        self.store.update_experiment(self.label,metrics={'score':float('nan')})
        self.assertIsNone(self.client.get(path,params={'fields':'metrics.score'}).json()['metrics']['score'])

    def test_orient_and_progress_use_the_same_field_contract(self):
        path='/api/v1/experiments/'+self.label+'/progress'
        catalog=self.client.get(path+'/list').json();self.assertIn('progress.context.peak',catalog['keys'])
        self.assertEqual(self.client.get(path,params={'fields':'score,context.peak'}).json(),{'progress':{'score':.9,'context':{'peak':42}}})
        self.assertEqual(self.client.get(path,params={'fields':'literal.dot'}).json(),{'progress':{'literal.dot':17}})
        small=self.client.get(path,params={'view':'summary'}).json();self.assertNotIn('context',small['progress'])
        full=self.client.get(path,params={'fields':'all'}).json();self.assertEqual(full['progress']['context'],{'peak':42})
        self.assertIn('known_metric_keys',self.client.get('/api/v1/orient/list').json()['keys'])
        self.assertIn('known_metric_keys',self.client.get('/api/v1/orient').json())
        compact=self.client.get('/api/v1/orient',params={'view':'summary'}).json()
        self.assertNotIn('known_metric_keys',compact);self.assertLessEqual(len(compact['suggested_ideas'][0]['description']),200)
        selected=self.client.get('/api/v1/orient',params={'fields':'status,experiments_completed'}).json()
        self.assertEqual(set(selected),{'status','experiments_completed'})

    def test_message_ack_previews_and_forward_cursor_do_not_skip_a_burst(self):
        for i in range(7):
            sent=self.client.post('/api/v1/messages?view=ack',json={'to':'all','text':'Long body '+str(i),'tldr':'Short summary'})
            self.assertEqual(sent.status_code,201);self.assertNotIn('text',sent.json());self.assertIn('thread_id',sent.json())
        ids=[];cursor=0
        while True:
            result=self.client.get('/api/v1/messages',params={'after_id':cursor,'limit':2,'fields':'tldr','peek':1}).json()
            self.assertTrue(all('text' not in row and 'preview' in row for row in result['messages']))
            ids.extend(row['id'] for row in result['messages']);cursor=result['next_after_id']
            if not result['has_more']:break
        self.assertEqual(ids,list(range(1,8)))
        hits=self.client.get('/api/v1/messages/search',params={'q':'Long body','fields':'tldr'}).json()
        self.assertIn('Long body',hits['results'][0]['preview'])
        self.assertEqual(self.client.get('/api/v1/messages',params={'since':1,'after_id':1}).status_code,400)

    def test_bulk_ack_validates_every_message_and_delivery_never_marks_read(self):
        one=messages.add_message(self.repo,from_agent='sender',from_role=None,to='agent:a',text='first')
        other=messages.add_message(self.repo,from_agent='sender',from_role=None,to='agent:b',text='private')
        headers={'X-Agent-Id':'a'}
        denied=self.client.post('/api/v1/messages/ack',headers=headers,json={'ids':[one['id'],other['id']],'read':True})
        self.assertEqual(denied.status_code,403)
        self.assertNotIn('a',messages.get_message(self.repo,one['id']).get('read_by',[]))
        delivered=self.client.post('/api/v1/messages/ack',headers=headers,json={'ids':[one['id']],'delivered':True}).json()
        self.assertEqual(delivered['delivered'],1);self.assertEqual(delivered['read'],0)
        self.assertNotIn('a',messages.get_message(self.repo,one['id']).get('read_by',[]))
        read=self.client.post('/api/v1/messages/ack',headers=headers,json={'ids':[one['id']],'read':True}).json()
        self.assertEqual(read['read'],1)

    def test_project_instructions_can_refresh_without_the_api_reference(self):
        (self.repo/'.the_lab/PROMPT.md').write_text('Project-only instructions')
        project=self.client.get('/api/v1/instructions?section=project').json()
        api=self.client.get('/api/v1/instructions?section=api').json()
        self.assertIn('Project-only instructions',project['content']);self.assertIn('api_reference',project)
        self.assertNotIn('Project-only instructions',api['content'])


class SchemaTelemetryTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.stats=ApiStats(Path(self.tmp.name)/'stats.json')
        app=FastAPI();install_schema_cache(app)
        @app.get('/api/v1/threads/{thread_id}')
        def thread(thread_id:int):return {'text':'x'*10000}
        @app.post('/api/v1/experiments/clone')
        def clone():return {'ok':True}
        app.add_middleware(ApiBodySizeMiddleware)
        app.add_middleware(GZipMiddleware,minimum_size=100)
        app.add_middleware(ApiTelemetryMiddleware,stats=self.stats)
        self.client=TestClient(app);self.app=app

    def test_schema_gzip_etag_304_and_head_are_accounted(self):
        first=self.client.get('/openapi.json',headers={'Accept-Encoding':'gzip','X-The-Lab-Source':'mcp-internal'})
        self.assertEqual(first.headers['content-encoding'],'gzip')
        same=self.client.get('/openapi.json',headers={'If-None-Match':first.headers['etag'],'X-The-Lab-Source':'mcp-internal'})
        self.assertEqual((same.status_code,same.content),(304,b''))
        head=self.client.head('/openapi.json',headers={'X-The-Lab-Source':'mcp-internal'})
        self.assertEqual(head.content,b'')
        traffic=self.stats.get_stats(since_hours=1)['traffic']
        self.assertEqual(traffic['source_counts']['internal'],3)
        row=traffic['endpoints'][0]
        self.assertEqual(row['response_bytes'],len(first.content));self.assertLess(row['wire_bytes'],row['response_bytes'])
        self.stats.flush();reloaded=ApiStats(Path(self.tmp.name)/'stats.json')
        self.assertEqual(reloaded.get_stats()['traffic']['source_counts']['internal'],3)

    def test_all_sources_errors_and_thread_sizes_are_measured(self):
        self.client.get('/api/v1/threads/123',headers={'X-MCP-Proxy':'true'})
        self.client.get('/api/v1/threads/123',headers={'X-The-Lab-Source':'dashboard'})
        self.client.get('/api/v1/missing',headers={'X-MCP-Proxy':'true'})
        self.client.post('/api/v1/experiments/clone',headers={'X-MCP-Proxy':'true'})
        result=self.stats.get_stats(since_hours=1)
        self.assertEqual(result['mcp_calls'],3);self.assertEqual(result['traffic']['source_counts']['dashboard'],1)
        self.assertEqual(result['traffic']['status_counts']['404'],1)
        self.assertTrue(any(row['endpoint']=='GET /api/v1/threads/{id}' for row in result['response_sizes']))
        self.assertIn('POST /api/v1/experiments/clone',[row['endpoint'] for row in result['calls']])
        self.assertEqual(normalize_path('/api/v1/agents/costs'),'/api/v1/agents/costs')
        self.assertEqual(self.stats.get_stats(source='dashboard')['traffic']['source_counts'],{'dashboard':1})


class StreamingTelemetryTests(IsolatedAsyncioTestCase):
    async def test_counting_does_not_buffer_a_stream_until_completion(self):
        with TemporaryDirectory() as tmp:
            stats=ApiStats(Path(tmp)/'stats.json');gate=asyncio.Event();first=asyncio.Event();sent=[]
            async def stream(scope,receive,send):
                scope['route']=SimpleNamespace(path='/api/v1/threads/{thread_id}')
                await send({'type':'http.response.start','status':200,'headers':[]})
                await send({'type':'http.response.body','body':b'first','more_body':True})
                await gate.wait()
                await send({'type':'http.response.body','body':b'last','more_body':False})
            async def receive():return {'type':'http.request','body':b''}
            async def send(message):
                sent.append(message)
                if message.get('body')==b'first':first.set()
            app=ApiTelemetryMiddleware(ApiBodySizeMiddleware(stream),stats=stats)
            scope={'type':'http','method':'GET','path':'/api/v1/threads/1','headers':[(b'x-mcp-proxy',b'true')],'query_string':b''}
            task=asyncio.create_task(app(scope,receive,send))
            await asyncio.wait_for(first.wait(),1)
            self.assertFalse(task.done());self.assertEqual(sent[-1]['body'],b'first')
            gate.set();await task
            self.assertEqual(stats.get_stats()['traffic']['endpoints'][0]['response_bytes'],9)


class BridgeEfficiencyTests(TestCase):
    def setUp(self):
        path=Path(__file__).parents[1]/'the_lab/agent_skills/skills/lab_api_mcp.py'
        spec=importlib.util.spec_from_file_location('efficiency_bridge_test',path)
        self.bridge=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.bridge)

    def response(self,body,headers=None):
        result=SimpleNamespace(read=lambda:body,headers=headers or {})
        return type('Response',(),{'__enter__':lambda self:result,'__exit__':lambda self,*args:False})()

    def test_compressed_http_errors_return_the_api_error_without_retrying_a_write(self):
        import gzip, io, urllib.error
        bridge = self.bridge
        meta = {'send_message': {'method':'POST', 'path_template':'/api/v1/messages',
                'path_params':set(), 'query_params':set(), 'body_params':{'to','text','tldr'}}}
        detail = json.dumps({'detail':'Parent message 30218 not found; use the current thread.'})
        for raw, headers in ((gzip.compress(detail.encode()), {'Content-Encoding':'gzip'}),
                             (detail.encode(), {})):
            with self.subTest(headers=headers):
                error = urllib.error.HTTPError('http://lab/messages', 404, 'Not Found', headers, io.BytesIO(raw))
                with patch.object(bridge.urllib.request, 'urlopen', side_effect=error) as fetch:
                    result = json.loads(bridge.proxy_call('send_message', {'to':'all','text':['Checked','thread','42.']}, meta))
                self.assertEqual(result, {'error':404, 'reason':'Not Found', 'detail':detail})
                fetch.assert_called_once()

    def test_malformed_error_bodies_still_preserve_http_status(self):
        import io, urllib.error
        bridge = self.bridge
        meta = {'orient': {'method':'GET', 'path_template':'/api/v1/orient',
                'path_params':set(), 'query_params':set(), 'body_params':set()}}
        for raw, headers in ((b'not a gzip stream', {'Content-Encoding':'gzip'}), (b'bad\xffbody', {})):
            with self.subTest(headers=headers):
                error = urllib.error.HTTPError('http://lab/orient', 502, 'Bad Gateway', headers, io.BytesIO(raw))
                with patch.object(bridge.urllib.request, 'urlopen', side_effect=error):
                    result = json.loads(bridge.proxy_call('orient', {}, meta))
                self.assertEqual(result['error'], 502)
                self.assertTrue(result['detail'])

    def test_schema_fetch_accepts_gzip_and_reuses_etag_304_without_a_health_probe(self):
        import gzip,urllib.error
        bridge=self.bridge
        spec={'paths':{'/api/v1/orient':{'get':{'parameters':[]}}}}
        response=self.response(gzip.compress(json.dumps(spec).encode()),{'Content-Encoding':'gzip','ETag':'W/"schema1"'})
        unchanged=urllib.error.HTTPError('http://lab/openapi.json',304,'Not modified',{},None)
        with patch.object(bridge.urllib.request,'urlopen',side_effect=[response,unchanged]) as fetch:
            first=bridge.fetch_openapi_spec();second=bridge.fetch_openapi_spec()
        self.assertIs(first,second)
        headers={k.lower():v for k,v in fetch.call_args_list[1].args[0].header_items()}
        self.assertEqual(headers['if-none-match'],'W/"schema1"');self.assertEqual(headers['accept-encoding'],'gzip')
        with patch.object(bridge,'fetch_openapi_spec',return_value=spec),patch.object(bridge,'probe_health') as health,patch.object(bridge,'build_tools',wraps=bridge.build_tools) as build:
            bridge._check_tool_refresh();bridge._check_tool_refresh()
            self.assertEqual(build.call_count,1);health.assert_not_called()

    def test_proxy_injects_supported_compact_defaults_and_handles_conditional_304(self):
        import urllib.error
        bridge=self.bridge
        meta={'get_experiment':{'method':'GET','path_template':'/api/v1/experiments/{exp_ref}','path_params':{'exp_ref'},'query_params':{'view','fields'},'body_params':set()}}
        with patch.object(bridge.urllib.request,'urlopen',side_effect=[self.response(b'{"status":"running"}',{'ETag':'"e1"'}),urllib.error.HTTPError('http://lab',304,'Not modified',{},None)]) as fetch:
            self.assertEqual(json.loads(bridge.proxy_call('get_experiment',{'exp_ref':'1.1'},meta))['status'],'running')
            self.assertTrue(json.loads(bridge.proxy_call('get_experiment',{'exp_ref':'1.1'},meta))['unchanged'])
            self.assertIn('view=summary',fetch.call_args_list[0].args[0].full_url)
            self.assertEqual(fetch.call_args_list[1].args[0].get_header('If-none-match'),'"e1"')
        with patch.object(bridge.urllib.request,'urlopen',return_value=self.response(b'{}')) as fetch:
            bridge.proxy_call('get_experiment',{'exp_ref':'1.1','fields':'all','view':'full'},meta)
            self.assertIn('view=full',fetch.call_args.args[0].full_url)
            self.assertIn('fields=all',fetch.call_args.args[0].full_url)

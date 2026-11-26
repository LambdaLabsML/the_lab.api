"""Team communication contracts, using isolated stores and no running Lab."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from the_lab.app_services import bindings
from the_lab import messages
from the_lab.routes import messages as routes


class ThreadCoordinationTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        messages.flush(); messages._cache = messages._cache_path = None
        self.addCleanup(self.reset)
        roster = [{'agent_id': name, 'role': 'worker'} for name in ('alpha', 'beta', 'gamma')]
        for name, value in (('list_agents',roster),('read_listening',{})):
            p=patch.object(routes.agents_mod,name,return_value=value);p.start();self.addCleanup(p.stop)
        p=patch.object(routes.agents_mod,'lookup_agent',side_effect=lambda repo,aid:next((a for a in roster if a['agent_id']==aid),None));p.start();self.addCleanup(p.stop)
        p=patch.object(messages,'_WRITE_DELAY',0);p.start();self.addCleanup(p.stop)
        app=FastAPI()
        @app.middleware('http')
        async def identity(request,call_next):
            request.state.agent_id=request.headers.get('X-Agent-Id')
            request.state.auth_tier='admin'
            with bindings.override(repo_dir=self.repo):
                return await call_next(request)
        app.include_router(routes.router)
        self.client=TestClient(app)

    def reset(self):
        messages.flush();messages._cache=messages._cache_path=None

    def post(self, path, data, actor=None):
        return self.client.post('/api/v1'+path,json=data,headers={'X-Agent-Id':actor} if actor else {'X-The-Lab-Source':'dashboard'})

    def get(self,path,actor=None):
        return self.client.get('/api/v1'+path,headers={'X-Agent-Id':actor} if actor else {'X-The-Lab-Source':'dashboard'})

    def thread(self, **values):
        response=self.post('/threads',{'title':'Coordination','text':'Opening','members':['alpha'],**values})
        self.assertEqual(response.status_code,201,response.text)
        return response.json()['thread']['id']

    def send(self, thread, text, actor=None, **values):
        response=self.post('/messages',{'thread_id':thread,'text':text,**values},actor)
        self.assertEqual(response.status_code,201,response.text)
        return response.json()

    def test_public_mentions_notify_without_joining_and_do_not_subscribe_future_messages(self):
        tid=self.thread()
        message=self.send(tid,'@beta please review; `@gamma` is an example')
        self.assertEqual(message['notify'],['beta'])
        self.assertIn('beta',message['audience'])
        self.assertTrue(messages.is_for(messages.get_message(self.repo,message['id']),agent_id='beta',role='worker'))
        self.assertNotIn('beta',messages.thread_meta(self.repo,tid)['members'])
        later=self.send(tid,'Ordinary discussion')
        self.assertFalse(messages.is_for(messages.get_message(self.repo,later['id']),agent_id='beta',role='worker'))

    def test_private_mentions_never_grant_access_and_explicit_bad_audience_is_rejected(self):
        tid=self.thread(visibility='private')
        message=self.send(tid,'@beta: not a private-thread member')
        self.assertFalse(message.get('notify'))
        self.assertEqual(self.get('/messages/'+str(message['id']),'beta').status_code,403)
        before=messages.list_messages(self.repo,limit=None)[1]
        denied=self.post('/messages',{'thread_id':tid,'text':'Secret','notify':['beta']},'alpha')
        self.assertEqual(denied.status_code,400)
        self.assertEqual(messages.list_messages(self.repo,limit=None)[1],before)

    def test_single_request_has_one_atomic_owner_and_discussion_remains_open(self):
        tid=self.thread()
        question=self.send(tid,'Who will produce the answer?',request={'policy':'single','responders':['alpha','beta']})
        def claim(actor): return self.post(f"/messages/{question['id']}/claim",{},actor).json()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(claim,['alpha','beta']))
        self.assertEqual(sum(result['acquired'] for result in results),1)
        owner=next(result['claim']['owner'] for result in results if result['acquired'])
        other='beta' if owner=='alpha' else 'alpha'
        self.send(tid,'Another viewpoint is still welcome',other,in_reply_to=question['id'])
        pending=self.get('/messages/requests',owner).json()['requests']
        self.assertEqual([m['id'] for m in pending],[question['id']])
        answer=self.send(tid,'Finished',owner,answers=f"msg/{tid}/{question['id']}")
        self.assertEqual(answer['answers'],question['id'])
        full=self.get('/messages/'+str(question['id']),owner).json()
        self.assertEqual(full['request']['status'],'answered')
        self.assertEqual(full['claim']['result_message_id'],answer['id'])
        self.assertEqual(self.get('/messages/requests',owner).json()['requests'],[])

    def test_each_responder_can_claim_and_answer_independently(self):
        tid=self.thread()
        question=self.send(tid,'Each give your view',request={'policy':'each','responders':['alpha','beta']})
        for actor in ('alpha','beta'):
            outcome=self.post(f"/messages/{question['id']}/claim",{},actor)
            self.assertTrue(outcome.json()['acquired'],outcome.text)
        self.send(tid,'Just a discussion reply','alpha',in_reply_to=f"msg/{question['id']}")
        self.assertEqual(self.get('/messages/'+str(question['id']),'alpha').json()['request']['responses'][0]['status'],'claimed')
        first=self.send(tid,'My answer','alpha',answers=question['id'])
        self.assertEqual(self.get('/messages/requests','alpha').json()['requests'],[])
        self.assertEqual(self.get('/messages/requests','beta').json()['requests'][0]['id'],question['id'])
        second=self.send(tid,'My separate answer','beta',answers=question['id'])
        result=self.get('/messages/'+str(question['id']),'beta').json()['request']
        self.assertEqual(result['status'],'answered')
        self.assertEqual([r['answer_id'] for r in result['responses']],[first['id'],second['id']])
        denied=self.post('/messages',{'thread_id':tid,'text':'Extra answer','answers':question['id']},'gamma')
        self.assertEqual(denied.status_code,403)

    def test_request_withdrawal_and_requester_queue_are_separate_from_read_state(self):
        tid=self.thread()
        question=self.send(tid,'Please answer',request={'responders':['alpha']})
        self.post('/messages/read',{'ids':[question['id']]},'alpha')
        self.assertEqual(self.get('/messages/requests','alpha').json()['total'],1)
        response=self.client.patch(f"/api/v1/messages/{question['id']}/request",json={'status':'withdrawn'},headers={'X-Agent-Id':'beta'})
        self.assertEqual(response.status_code,403)
        response=self.client.patch(f"/api/v1/messages/{question['id']}/request",json={'status':'withdrawn'},headers={'X-The-Lab-Source':'dashboard'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.get('/messages/requests','alpha').json()['total'],0)

    def test_typed_references_and_alias_paths_keep_ids_global_and_validate_context(self):
        tid=self.thread(); other=self.thread(title='Other')
        message=self.send(tid,'Original','alpha')
        text=f"Read msg/{message['id']} and [the proposal](msg/{tid}/{message['id']}), thread/{tid}. `msg/{other}/99999` stays code."
        reply=self.send(tid,text,'beta')
        self.assertEqual(reply['text'],text)
        self.assertEqual([r['kind'] for r in reply['references']],['message','thread'])
        for path in (f"/msg/{message['id']}",f"/msg/{tid}/{message['id']}",f"/messages/msg/{tid}/{message['id']}"):
            result=self.get(path,'beta');self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()['id'],message['id'])
        self.assertEqual(self.get(f"/msg/{other}/{message['id']}",'beta').status_code,400)
        self.assertEqual(self.post('/messages',{'thread_id':tid,'text':f"wrong msg/{other}/{message['id']}"},'beta').status_code,400)

    def test_bulk_reads_validate_all_handles_before_any_acknowledgement(self):
        tid=self.thread(); one=self.send(tid,'One');two=self.send(tid,'Two')
        bad=self.post('/messages/read',{'ids':[one['id'],'msg/999999']},'alpha')
        self.assertEqual(bad.status_code,404)
        self.assertNotIn('alpha',messages.get_message(self.repo,one['id'])['read_by'])
        wrong=self.post('/messages/read',{'ids':[one['id'],f"msg/999/{two['id']}"]},'alpha')
        self.assertEqual(wrong.status_code,400)
        self.assertNotIn('alpha',messages.get_message(self.repo,one['id'])['read_by'])
        ok=self.post('/messages/read',{'ids':[one['id'],f"msg/{tid}/{two['id']}",f"msg/{one['id']}"]},'alpha')
        self.assertEqual(ok.status_code,200,ok.text)
        self.assertEqual(ok.json()['read'],2)
        self.assertNotIn('alpha',messages.get_message(self.repo,one['id'])['delivered_by'])

    def test_board_edits_are_versioned_and_conflicts_preserve_both_writers(self):
        tid=self.thread()
        self.assertEqual(self.get(f'/threads/{tid}/state','alpha').json(),{'version':0,'entries':[]})
        body={'expected_version':0,'category':'item','text':'Review the source','owner':'beta','source_message_id':f'msg/{tid}'}
        first=self.client.patch(f'/api/v1/threads/{tid}/state',json=body,headers={'X-Agent-Id':'alpha'})
        self.assertEqual(first.status_code,200,first.text)
        stale=self.client.patch(f'/api/v1/threads/{tid}/state',json={**body,'text':'Conflicting edit'},headers={'X-Agent-Id':'alpha'})
        self.assertEqual(stale.status_code,409)
        self.assertEqual(stale.json()['detail']['state']['entries'][0]['text'],'Review the source')
        entry=first.json()['entries'][0]
        updated=self.client.patch(f'/api/v1/threads/{tid}/state',json={**body,'expected_version':1,'entry_id':entry['id'],'status':'done'},headers={'X-Agent-Id':'alpha'})
        self.assertEqual(updated.status_code,200,updated.text)
        history=self.get(f'/threads/{tid}/state?history=true','alpha').json()['history']
        self.assertEqual(len(history),2)
        self.assertEqual(history[1]['previous']['status'],'open')
        private=self.thread(visibility='private')
        self.assertEqual(self.get(f'/threads/{private}/state','beta').status_code,403)

    def test_agent_messages_omit_role_and_internal_marker_arrays_but_preserve_history(self):
        tid=self.thread()
        message=self.send(tid,'Role snapshot','alpha')
        self.assertNotIn('from_role',message)
        for path in (f"/messages/{message['id']}",f'/threads/{tid}?fields=full','/messages?fields=tldr'):
            data=self.get(path,'alpha').json()
            rows=data.get('messages',[data])
            for row in rows:
                for field in ('from_role','notified_by','delivered_by','read_by'):
                    self.assertNotIn(field,row)
                self.assertEqual(row['ref'],f"msg/{row['id']}")
        self.assertEqual(messages.get_message(self.repo,message['id'])['from_role'],'worker')
        for thread in self.get('/threads','alpha').json()['threads']:
            self.assertNotIn('from_role',thread['last_message'])
        digest=messages.threads_digest(self.repo,agent_id='alpha',role='worker')
        self.assertNotIn('from_role',digest['active_threads'][0]['last_message'])

    def test_typed_claim_and_single_read_handles_and_invalid_batch_inputs(self):
        tid=self.thread()
        question=self.send(tid,'One answer',request={'responders':['alpha']})
        handle=f"msg/{tid}/{question['id']}"
        result=self.post(f'/messages/{handle}/claim',{},'alpha')
        self.assertEqual(result.status_code,200,result.text)
        self.assertTrue(result.json()['acquired'])
        result=self.post(f'/messages/{handle}/read',{},'alpha')
        self.assertEqual(result.status_code,200,result.text)
        for value in (False, True, 0, -1, 'msg/0', 'thread/1'):
            response=self.post('/messages/read',{'ids':[value]},'alpha')
            self.assertEqual(response.status_code,422,(value,response.text))

    def test_board_race_has_one_winner_and_private_sources_are_rejected(self):
        from the_lab import thread_state
        tid=self.thread()
        def update(actor):
            try:
                return thread_state.update(self.repo,tid,expected_version=0,actor=actor,category='decision',text=actor)
            except thread_state.Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(update,['alpha','beta']))
        self.assertEqual(sum(result is not None for result in results),1)
        self.assertEqual(thread_state.read(self.repo,tid)['version'],1)
        other=self.thread(title='Other')
        response=self.client.patch(f'/api/v1/threads/{tid}/state',json={
            'expected_version':1,'category':'pin','text':'Wrong source','source_message_id':other},headers={'X-Agent-Id':'alpha'})
        self.assertEqual(response.status_code,400)

    def test_named_human_notify_is_visible_in_personal_notifications(self):
        tid=self.thread()
        message=self.send(tid,'A targeted human request','alpha',notify=['user:david'])
        result=messages.dashboard_notifications(self.repo,viewer='user:david',aliases=[],sent_ids=set())
        self.assertIn(message['id'],result['personal_ids'])

    def test_grouped_latest_reply_has_a_request_checklist_and_bounded_body(self):
        tid=self.thread()
        latest=self.send(tid,'Question body ' * 200,'alpha',in_reply_to=tid,
            request={'responders':['beta']})
        response=self.post(f'/dashboard/threads/{tid}',{'layout':'replies','as_user':'david'})
        self.assertEqual(response.status_code,200,response.text)
        preview=response.json()['reply_groups'][str(tid)]['latest']
        self.assertEqual(preview['id'],latest['id'])
        self.assertTrue(preview['body_truncated'])
        self.assertLessEqual(len(preview['text']),1200)
        self.assertEqual(preview['request']['responses'][0]['identity'],'beta')
        self.assertEqual(preview['request']['status'],'open')
        self.assertNotIn('read_by',preview)

    def test_named_human_can_answer_catch_all_human_request(self):
        tid=self.thread()
        question=self.send(tid,'Please review this','alpha',request={'responders':['user']})
        result=self.post('/messages',{'answers':f"msg/{question['id']}",'text':'Reviewed','as_user':'david'})
        self.assertEqual(result.status_code,201,result.text)
        view=self.get(f"/messages/{question['id']}").json()['request']
        self.assertEqual(view['status'],'answered')
        self.assertEqual(view['owner'],'user:david')

    def test_bulk_read_permission_failure_does_not_mark_visible_message(self):
        public=self.thread()
        visible=self.send(public,'Visible')
        private=self.thread(visibility='private',members=['beta'])
        hidden=self.send(private,'Private')
        result=self.post('/messages/read',{'ids':[visible['id'],hidden['id']]},'alpha')
        self.assertEqual(result.status_code,403,result.text)
        self.assertNotIn('alpha',messages.get_message(self.repo,visible['id'])['read_by'])

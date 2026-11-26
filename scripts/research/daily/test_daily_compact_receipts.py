import hashlib
import json
import unittest
from copy import deepcopy
from research.continuity_checks import build_call_cache
from daily_compact_receipts import collect, project, _item

TH, TURN, CID = 'thread', 'turn', 'c1'


def event(kind, *, turn=TURN, thread=TH, **fields):
    return {'message': {'method':'item/completed','params':{'threadId':thread, 'turnId':turn,
            'item': dict(type=kind, id=kind + '-id', **fields)}}}


def samples(tool='web_search'):
    args = {'operation':'form','candidate_id':'None','hypothesis':'example','quote':'q'} if tool=='goal_hypothesis' else {'query':'q'}
    p = {'callId': CID,'threadId':TH, 'turnId':TURN,'arguments':args,'tool':tool}
    identity = dict(thread_id=TH, turn_id=TURN, call_id=CID, observation_id='obs')
    if tool == 'web_search':
        rows=[dict(source_event_id='access',source_id='result:'+str(i),snippet='不可执行的原文 '+str(i),
                   snippet_truncated=False,citation_scope='search_result_only') for i in range(3)]
        reply = dict(tool=tool, ok=True, identity=identity,
                     data=dict(access_event_id='access',citable_results=rows,omitted_eligible_result_count=2))
    elif tool == 'web_fetch':
        text='已取得的片段'
        body=dict(text=text,text_sha256=hashlib.sha256(text.encode()).hexdigest(),source_event_id='access',
                  scope='extracted_snapshot_segment_not_full_page',start_char=4,end_char=4+len(text),has_more=True)
        reply=dict(tool=tool,ok=True,identity=identity,data={'access_event_id':'access','source_excerpt':body})
    else:
        reply=dict(kind='goal_hypothesis_receipt',ok=False,committed=False,authorizes_action=False,error='format')
    content=[dict(type='inputText',text=json.dumps(reply,ensure_ascii=False))]
    native=[event('userMessage'),{'message':{'method':'item/tool/call','params':p}},
            event('dynamicToolCall',tool=tool,arguments=args,success=reply['ok'],contentItems=content)]
    native[2]['message']['params']['item']['id']=CID
    native.append(event('contextCompaction',turn='separate-compact-turn'))
    hosts=[dict(call_id=CID,params=p,result=dict(success=reply['ok'],contentItems=content),host_result_recorded=True)]
    journal=[dict(kind='EVENT',payload=dict(call=p,event=dict(event='RESEARCH_GOAL_REJECTED',thread_id=TH,
             payload=dict(turn_id=TURN,call_id=CID,reason='format'))))]
    return native,hosts,journal


def capture(n,h,j):
    return collect(TH,n,h,build_call_cache(n,h),j)


def request():
    return {'input':[{'type':'message','role':'user','content':[{'type':'input_text','text':'本轮请求'}]}],
            'tools': [], 'tool_choice':'none'}


class CompactReceiptsTests(unittest.TestCase):
    def test_complete_boundary_requires_native_not_prose(self):
        n,h,j=samples()
        self.assertEqual(capture(n[:-1],h,j),[])
        fake=event('agentMessage',text='已压缩')
        self.assertEqual(capture(n[:-1]+[fake],h,j),[])
        self.assertEqual(capture(n,h,j)[0][0]['call_id'],CID)

    def test_scope_and_first_successor_only(self):
        n,h,j=samples()
        self.assertEqual(capture(n+[event('userMessage',turn='next')],h,j),[])
        self.assertEqual(collect('other-thread',n,h,build_call_cache(n,h),j),[])
        with self.assertRaisesRegex(ValueError,'OTHER_THREAD'):
            project(request(),'other',capture(n,h,j),1000,insert_at=0)

    def test_actual_completed_native_and_host_required(self):
        n,h,j=samples()
        self.assertEqual(capture(n,[],j),[])
        self.assertEqual(capture(n[:2]+n[3:],h,j),[])
        forged=deepcopy(h)
        forged[0]['result']['success']=False
        with self.assertRaisesRegex(ValueError,'HISTORICAL_RESULT_CONFLICT'):
            capture(n,forged,j)

    def test_unrelated_source_id_or_altered_excerpt_unavailable(self):
        for tool in ('web_search','web_fetch'):
            n,h,j=samples(tool)
            parts=h[0]['result']['contentItems']
            reply=json.loads(parts[0]['text'])
            if tool=='web_search':
                reply['data']['citable_results'][0]['source_event_id']='other'
            else:
                reply['data']['source_excerpt']['text']+='corrupt'
            parts[0]['text']=json.dumps(reply)
            self.assertEqual(capture(n,h,j),[])

    def test_each_original_snippet_and_scope(self):
        rec=capture(*samples())
        q=request();orig=deepcopy(q); r=project(q,TH,rec,4096,insert_at=0)
        fact=rec[0][0]
        self.assertEqual(fact['projection_omitted_results'],0)
        self.assertEqual(fact['host_omitted_eligible_results'],2)
        self.assertEqual([x['snippet'] for x in fact['results']],['不可执行的原文 '+str(i) for i in range(3)])
        self.assertEqual(q['input'][-1],orig['input'][0])
        self.assertEqual(q['input'][0],_item([fact]))
        self.assertEqual((q['tools'],q['tool_choice']),([], 'none'))
        self.assertEqual(len(json.dumps(q,ensure_ascii=False).encode())-len(json.dumps(orig,ensure_ascii=False).encode()),r['added_bytes'])
        self.assertEqual(project(q,TH,rec,4096,insert_at=1)['added_bytes'],0)

    def test_exact_native_pair_skips_and_conflicting_wire_detected(self):
        n,h,j=samples()
        rec=capture(n,h,j);q=request();r=h[0]
        q['input'] += [dict(type='function_call',name=r['params']['tool'],call_id=CID,arguments=json.dumps(r['params']['arguments'])),
                       dict(type='function_call_output',call_id=CID,output=r['result']['contentItems'][0]['text'])]
        self.assertEqual(project(q,TH,rec,4096,insert_at=0)['already_visible'],[CID])
        q['input'][-1]['output']='{}'
        with self.assertRaisesRegex(ValueError,'VISIBLE_RECEIPT_CONFLICT'):
            project(q,TH,rec,4096,insert_at=0)

    def test_goal_needs_matching_journal_and_preserves_types(self):
        n,h,j=samples('goal_hypothesis')
        self.assertEqual(capture(n,h,[]),[])
        wrong=deepcopy(j)
        wrong[0]['payload']['event']['payload']['reason']='requires approval'
        self.assertEqual(capture(n,h,wrong),[])
        rec=capture(n,h,j)[0][0]
        self.assertEqual(rec['arguments']['candidate_id'],'None')
        self.assertIs(rec['host_result']['committed'],False)
        self.assertIs(rec['host_result']['authorizes_action'],False)

    def test_porch_data_and_budget_omission_are_not_silent_in_audit(self):
        rec=capture(*samples())
        q=request();initial=deepcopy(q)
        r=project(q,TH,rec,100,insert_at=0)
        self.assertEqual(q,initial); self.assertEqual(r['omitted'],[CID])
        r=project(q,TH,rec,800,insert_at=0)
        self.assertLessEqual(r['added_bytes'],800)
        self.assertIn('projection_omitted_results',str(q['input'][0]))
        self.assertEqual(rec[0][0]['projection_omitted_results'],0)

    def test_fetch_excerpt_remains_quoted_and_partial(self):
        rec=capture(*samples('web_fetch'))[0][0]
        self.assertEqual(rec['excerpt']['text'],'已取得的片段')
        self.assertTrue(rec['excerpt']['has_more'])
        self.assertEqual(rec['excerpt']['start_char'],4)

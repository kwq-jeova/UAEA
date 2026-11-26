"""Regression for a verified search followed by an unsuccessful page fetch."""
import hashlib
import json
import unittest
from copy import deepcopy

from daily_compact_receipts import PREFIX, END, project
from test_daily_compact_receipts import TH, capture, event, request, samples

URL = 'https://example.test/a'
OTHER = 'https://example.test/b'


def operation(tool, cid, *, url=URL, failed=False, attempted=True):
    native, hosts, _ = samples(tool)
    call, completed = native[1], native[2]
    params = call['message']['params']
    item = completed['message']['params']['item']
    params['callId'] = item['id'] = cid
    args = {'query': 'equipment'} if tool == 'web_search' else {'url': url}
    params['arguments'] = item['arguments'] = args
    host = hosts[0]
    host['call_id'] = cid
    reply = json.loads(item['contentItems'][0]['text'])
    reply['identity'].update(call_id=cid, observation_id='obs:'+cid)
    data = reply['data']
    if tool == 'web_search':
        for index, row in enumerate(data['citable_results']):
            row.update(url=[OTHER, URL, OTHER][index], title='Same title')
    if failed:
        reply.update(ok=False, status='http_failure' if attempted else 'validation_failed')
        data.pop('source_excerpt')
        data.update(execution_succeeded=False, execution_status=reply['status'],
                    http_attempted=attempted, reason='http_error' if attempted else 'invalid_arguments')
        if attempted:
            data['http_status'] = 403
        else:
            data.pop('access_event_id')
    item['success'] = host['result']['success'] = reply['ok']
    item['contentItems'][0]['text'] = json.dumps(reply,ensure_ascii=False)
    return [call,completed],host


def archive(*operations):
    native = [event('userMessage')]
    hosts = []
    for call, host in operations:
        native.extend(call)
        hosts.append(host)
    native.append(event('contextCompaction', turn='compact-turn'))
    return native,hosts,[]


def view(recs, budget=4096):
    q = request()
    audit = project(q, TH, recs, budget, insert_at=0)
    if not audit['added_bytes']:
        return [], audit
    text = q['input'][0]['content'][0]['text']
    return json.loads(text.removeprefix(PREFIX).removesuffix(END))['records'], audit


class CompactWebFailureTests(unittest.TestCase):
    def setUp(self):
        self.search = operation('web_search','search')
        self.failed = operation('web_fetch','fetch',failed=True)
        self.archive = archive(self.search,self.failed)

    def test_search_and_failed_fetch_bind_to_distinct_native_and_host_facts(self):
        records,audit = view(capture(*self.archive))
        self.assertEqual(audit['supplied'],['search','fetch'])
        self.assertEqual(audit['shortened'],[])
        search,failed = records
        self.assertEqual(search['citation_scope'],'search_result_only')
        self.assertEqual(search['host_omitted_eligible_results'],2)
        self.assertEqual(failed['status'],'http_failure')
        self.assertIs(failed['ok'], False)
        self.assertIs(failed['page_excerpt_acquired_by_this_call'], False)
        self.assertEqual(failed['http_status'],403)
        self.assertEqual(failed['requested_url'], URL)
        self.assertEqual(failed['matching_prior_search_source_ids'],['result:1'])
        self.assertNotIn('excerpt',failed)

    def test_different_target_is_an_independent_failed_attempt(self):
        failed = operation('web_fetch','different',url='https://example.test/x',failed=True)
        records,_ = view(capture(*archive(self.search,failed)))
        self.assertEqual(records[1]['matching_prior_search_source_ids'],[])
        self.assertEqual(len(records[0]['results']),3)

    def test_read_page_then_failed_fetch_keeps_real_excerpt_for_same_or_other_url(self):
        for url in (URL, OTHER):
            with self.subTest(prior_url=url):
                ok = operation('web_fetch','earlier-page',url=url)
                records,_ = view(capture(*archive(self.search,ok,self.failed)))
                self.assertEqual([r['call_id'] for r in records],['search','earlier-page','fetch'])
                body=records[1]['excerpt']
                self.assertEqual(body['text_sha256'],hashlib.sha256(body['text'].encode()).hexdigest())
                self.assertTrue(body['has_more'])
                self.assertIs(records[2]['page_excerpt_acquired_by_this_call'],False)

    def test_newer_success_replaces_previous_failure(self):
        latest = operation('web_fetch','page-after-retry')
        records,_ = view(capture(*archive(self.search,self.failed,latest)))
        self.assertEqual([r['call_id'] for r in records],['page-after-retry'])
        self.assertIn('excerpt', records[0])

    def test_only_last_bound_failure_is_reported(self):
        last = operation('web_fetch','latest',url=OTHER,failed=True)
        records,_ = view(capture(*archive(self.search,self.failed,last)))
        self.assertEqual([r['call_id'] for r in records],['search','latest'])
        self.assertEqual(records[-1]['matching_prior_search_source_ids'],['result:0','result:2'])

    def test_failure_without_success_has_no_search_or_excerpt(self):
        records,_ = view(capture(*archive(self.failed)))
        self.assertEqual(len(records),1)
        self.assertIs(records[0]['ok'],False)
        self.assertNotIn('results',records[0])
        self.assertNotIn('excerpt',records[0])

    def test_no_network_preflight_failure_claims_no_http(self):
        failed = operation('web_fetch','blocked',failed=True,attempted=False)
        records,_ = view(capture(*archive(self.search,failed)))
        self.assertEqual(len(records),2)
        self.assertIs(records[1]['http_attempted'],False)
        self.assertNotIn('http_status',records[1])
        self.assertNotIn('source_event_id',records[1])
        self.assertNotIn('requested_url',records[1])

    def test_conflicting_scope_or_missing_access_event_does_not_supply_a_failure(self):
        for key in ('turn','access','success','body','status'):
            with self.subTest(key=key):
                n,h,j=deepcopy(self.archive)
                part=h[-1]['result']['contentItems'][0]
                reply=json.loads(part['text'])
                if key=='turn':reply['identity']['turn_id']='other'
                if key=='access':del reply['data']['access_event_id']
                if key=='success':reply['data']['execution_succeeded']=True
                if key=='body':reply['data']['source_excerpt']={'text':'forged'}
                if key=='status':reply['data']['execution_status']='success'
                part['text']=json.dumps(reply)
                self.assertEqual([x[0]['call_id'] for x in capture(n,h,j)],['search'])

    def test_both_completed_originals_required_and_boundary_respected(self):
        n,h,j=self.archive
        self.assertEqual([r[0]['call_id'] for r in capture(n,h[:1],j)],['search'])
        self.assertEqual([r[0]['call_id'] for r in capture(n[:-2]+n[-1:],h,j)],['search'])
        self.assertEqual(capture(n+[event('userMessage',turn='next')],h,j),[])

    def test_constrained_budget_reserves_failure_and_exact_url_match(self):
        recs = capture(*self.archive)
        # Every wire size below or above the cutoff obeys the same cap; find
        # the smallest complete-status block that also fits one search snippet.
        for budget in range(400,3000,8):
            items,audit = view(recs,budget)
            self.assertLessEqual(audit['added_bytes'],budget)
            if len(items)==2 and len(items[0]['results'])==1:
                break
        else:
            self.fail('no budget yielded the expected pair')
        self.assertEqual(items[0]['results'][0]['source_id'],'result:1')
        self.assertEqual(items[0]['projection_omitted_results'],2)
        self.assertEqual(items[1]['http_status'],403)
        self.assertIn('search',audit['shortened'])
        items,audit=view(recs,5)
        self.assertEqual(items,[])
        self.assertEqual(audit['omitted'],['search','fetch'])

    def test_repeated_native_completion_does_not_renew_old_evidence(self):
        n,h,j=self.archive
        # Last notice repeats the old successful search. The real last action
        # still belongs to the distinct failed page read.
        n.insert(-1,deepcopy(n[2]))
        facts,_=view(capture(n,h,j))
        self.assertEqual([r['call_id'] for r in facts],['search','fetch'])
        n[-2]['message']['params']['item']['success']=False
        with self.assertRaisesRegex(ValueError,'HISTORICAL_RESULT_CONFLICT'):
            capture(n,h,j)

    def test_visible_exact_failure_is_not_duplicated(self):
        n,h,j=self.archive
        recs=capture(n,h,j)
        host=h[-1]
        q=request()
        q['input'][:0] = [
            dict(type='function_call',name='web_fetch',call_id='fetch',
                 arguments=json.dumps(host['params']['arguments'])),
            dict(type='function_call_output',call_id='fetch',
                 output=host['result']['contentItems'][0]['text'])]
        audit=project(q,TH,recs,4096,insert_at=2)
        self.assertEqual(audit['already_visible'],['fetch'])
        self.assertEqual(audit['supplied'],['search'])

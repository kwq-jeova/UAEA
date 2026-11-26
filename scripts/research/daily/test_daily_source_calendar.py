import unittest
from daily_source_calendar import calendar_literals, supplied_years, unique_outputs

class CalendarProvenanceTests(unittest.TestCase):
    def test_missing_year_any_domain(self):
        self.assertEqual(supplied_years('会议日期为2025-03-08','','会议 3/8 08:00'.splitlines()),{'2025-03-08':'3/8'})
    def test_full_year_or_user_supplied_year(self):
        self.assertFalse(supplied_years('记录为2026-11-20','','2026-11-20 已提交'.splitlines()))
        self.assertFalse(supplied_years('2026年11月20日','假设在2026年',['登记处 11/20']))
    def test_invalid_or_different_date(self):
        self.assertFalse(supplied_years('2026-02-30、2026-11-20','',['02/30、11/21']))
    def test_do_not_reject_missing_fields_by_count(self):
        self.assertFalse(supplied_years('只记了11/20，没有年份，无法确认','','登记于11/20'.splitlines()))

    def test_only_visible_date_syntax(self):
        text='折扣 3/8，本表：11/20 16:00；归档于2026-11-20，开会11月21日'
        self.assertEqual(calendar_literals(text),[{'literal':'11/20','year_in_literal':False},{'literal':'2026-11-20','year_in_literal':True},{'literal':'11月21日','year_in_literal':False}])
    def test_embedded_year_is_not_a_partial_date(self):
        self.assertEqual(calendar_literals('2026/11/20 16:00 与 2026年11月20日'),[{'literal':'2026/11/20','year_in_literal':True},{'literal':'2026年11月20日','year_in_literal':True}])

    def test_duplicate_ids_cannot_change_a_visible_source(self):
        item={'type':'function_call_output','call_id':'q','output':'first'}
        self.assertEqual(unique_outputs([item,item]),{'q':'first'})
        self.assertEqual(unique_outputs([item,dict(item,output='second'),item]),{'q':None})

class DeliveryCalendarTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)
        self.answer = '该会议于2025-03-08举行。'
        self.delivery = dict(terminal_confirmed=True, upstream_status='completed', item_id='msg-1',
                             upstream_request_id='req-1', delivery_complete=True, answers=[self.answer])
        self.result = dict(thread='th', turn='tu', terminal='completed', classification='completed',
                           answers=[self.answer], delivery_validation=self.delivery,
                           new_calls=[dict(tool='web_fetch', success=True)])
        source = '3/8 08:00 会议开始'
        url = 'https://example.org/meeting'
        receipt = json.dumps(dict(ok=True, identity=dict(thread_id='th',turn_id='tu',call_id='call-1'),
                            data=dict(source_excerpt=dict(text=source, scope='extracted_snapshot_segment_not_full_page',
                                      text_sha256=hashlib.sha256(source.encode()).hexdigest()))))
        request = dict(tools=[dict(name='web_fetch',parameters=dict(properties=dict(url=dict(enum=[url]))))],
                       input=[dict(type='function_call_output',call_id='call-1',output=receipt)])
        self.host = dict(call_id='call-1',params=dict(tool='web_fetch', arguments=dict(url=url), threadId='th',
                         turnId='tu',callId='call-1'),result=dict(success=True,contentItems=[dict(text=receipt)]))
        self.write('host-rpc-results.jsonl', self.host)
        self.write('input.json', dict(text='只核查指定网页。'))
        self.write('actual-projected-request-3.json', request)
        self.write('model-http-audit.jsonl',
                   dict(event='request_prepared', request_id='req-1', sequence=3,
                        forwarded_bytes_sha256=hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()),
                   dict(event='transport_result', request_id='req-1',response_complete=True,http_status=200))

    def write(self, name, *values):
        import json
        (self.out/name).write_text('\n'.join(json.dumps(v) for v in values))

    def stage(self):
        from daily_delivery_check import STAGE
        self.delivery.update(answers=[],partial_answers=[self.answer],delivery_complete=False,
                             reason=STAGE,upstream_text_complete=True)
        self.result.update(answers=[],classification='stage_answer',reason=STAGE)

    def test_both_delivery_forms_check_same_bound_answer_without_changing_status(self):
        from copy import deepcopy
        from daily_source_calendar import calendar_notice
        normal = calendar_notice(self.out, self.result)
        self.assertEqual(normal['added_calendar_year'], {'2025-03-08':'3/8'})
        self.stage()
        original = deepcopy(self.result)
        self.assertEqual(calendar_notice(self.out, self.result), normal)
        self.assertEqual(self.result,original)

    def test_other_turn_or_request_not_used(self):
        from daily_source_calendar import calendar_notice
        self.stage()
        self.result['turn']='unrelated'
        self.assertIsNone(calendar_notice(self.out, self.result))
        self.result['turn']='tu'
        self.delivery['upstream_request_id']='unknown'
        self.assertIsNone(calendar_notice(self.out, self.result))

    def test_incomplete_or_unexecuted_tool_text_excluded(self):
        from copy import deepcopy
        from daily_source_calendar import calendar_notice
        self.stage()
        for key,value in [('upstream_status','incomplete'),('reason','unexecuted_web_call_text'),
                          ('terminal_confirmed',False), ('upstream_text_complete',False),
                          ('partial_answers',['']), ('partial_answers',[self.answer,self.answer])]:
            with self.subTest(key=key):
                result = deepcopy(self.result)
                result['delivery_validation'][key] = value
                self.assertIsNone(calendar_notice(self.out,result))

    def test_unverified_top_level_answer_not_checked(self):
        from daily_source_calendar import calendar_notice
        self.result['answers']=['非该请求验证的答复：2025-03-08。']
        self.assertIsNone(calendar_notice(self.out,self.result))

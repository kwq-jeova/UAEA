import json
import unittest
from copy import deepcopy
from daily_compact_receipts import OPTIONAL, project_with_priority
from test_daily_compact_receipts import TH, capture, samples, request

class CompactPriorityTests(unittest.TestCase):
    def make(self):
        q=request()
        q['input'][:0]=[{'role':'developer','content':[{'type':'input_text','text':key+': '+'x'*680}]} for key in OPTIONAL]
        q['input'].insert(0, {'role':'user','content':[{'type':'input_text','text':str(q['input'][0])}]})
        slots={key:(i+1,q['input'][i+1]) for i,key in enumerate(OPTIONAL)}
        return q,slots,capture(*samples())
    def runview(self,q,slots,records,budget):
        return project_with_priority(q,TH,records,host_limit=24000,host_bytes=24000-budget,
                      current_index=5,optional_slots=slots)
    def test_no_trim_when_full_record_fits(self):
        q,slots,recs=self.make();c=deepcopy(q)
        proof=self.runview(q,slots,recs,4096)
        self.assertEqual(proof['omitted_explanations'],[])
        self.assertEqual(q['input'][0:5]+q['input'][6:],c['input'])
    def test_frees_only_enough_and_preserves_foreign_and_current(self):
        q,slots,recs=self.make();c=deepcopy(q)
        proof=self.runview(q,slots,recs,550)
        self.assertEqual(proof['omitted_explanations'],[OPTIONAL[0]])
        self.assertEqual(proof['shortened'],[]); self.assertEqual(proof['omitted'],[])
        self.assertEqual(q['input'][0],c['input'][0])
        self.assertEqual(q['input'][-1],c['input'][-1])
        self.assertEqual(q['tools'],c['tools']);self.assertEqual(q['tool_choice'],c['tool_choice'])
        self.assertEqual(len(json.dumps(q,ensure_ascii=False).encode())-len(json.dumps(c,ensure_ascii=False).encode()),
                         proof['added_bytes']-proof['reclaimed_bytes'])
    def test_no_trim_if_complete_recovery_exceeds_cap(self):
        q,slots,recs=self.make();recs[0][0]['results'][0]['snippet']='x'*9000
        proof=self.runview(q,slots,recs,100)
        self.assertEqual(proof['omitted_explanations'],[]);self.assertEqual(proof['omitted'],['c1'])
    def test_preserve_if_eligible_explanations_insufficient(self):
        q,slots,recs=self.make();c=deepcopy(q)
        proof=self.runview(q,{},recs,100)
        self.assertEqual(proof['omitted_explanations'],[]);self.assertEqual(q,c)
    def test_fail_closed_on_ambiguous_or_forged_slot(self):
        q,slots,recs=self.make();c=deepcopy(q)
        slots[OPTIONAL[0]]=(0,slots[OPTIONAL[0]][1])
        with self.assertRaisesRegex(ValueError,'OPTIONAL_SLOT_CONFLICT'):
            self.runview(q,slots,recs,100)
        self.assertEqual(q,c)
    def test_no_trim_without_receipts(self):
        q,slots,recs=self.make();c=deepcopy(q)
        self.assertEqual(self.runview(q,slots,[],100)['reclaimed_bytes'],0)
        self.assertEqual(q,c)

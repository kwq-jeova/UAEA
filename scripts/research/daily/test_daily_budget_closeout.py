from copy import deepcopy
import unittest

from daily_delivery_check import CLOSING_NOTE, reserve_answer, closing_envelope

class BudgetAnswerTests(unittest.TestCase):
    def setUp(self):
        self.req={"tools":[{"name":"read_section"}], "tool_choice":"auto",
                  "input":[{"type":"function_call_output","call_id":"x","output":"真实回执"}]}

    def test_generic_closeout_keeps_host_role_and_decoder_settings(self):
        from unittest.mock import patch
        self.req["stop"] = ["existing"]
        with patch("daily_adapter.ADAPTER", "generic"):
            reserve_answer(self.req, compact=False, last=True)
        self.assertEqual(self.req["input"][-1]["role"], "developer")
        self.assertEqual(self.req["stop"], ["existing"])
        self.assertEqual(self.req["tool_choice"], "none")

    def test_nonfinal_projection_unchanged(self):
        for compact in (True,False):
            before=deepcopy(self.req)
            self.assertIsNone(reserve_answer(self.req,compact=compact,last=False))
            self.assertEqual(self.req,before)

    def test_native_compact_at_cap_stays_in_control(self):
        before=deepcopy(self.req)
        self.assertEqual(reserve_answer(self.req,compact=True,last=True),"last_slot_native_compaction")
        self.assertEqual(self.req,before)

    def test_ordinary_last_slot_preserves_catalogue_and_receipts(self):
        before=deepcopy(self.req)
        self.assertEqual(reserve_answer(self.req,compact=False,last=True),"budget_answer_reserved")
        self.assertEqual(self.req["tool_choice"],"none")
        self.assertEqual(self.req["tools"],before["tools"])
        self.assertEqual(self.req["input"][:-1],before["input"])
        self.assertEqual(self.req["input"][-1]["content"][0]["text"],CLOSING_NOTE)

    def test_nonweb_literal_tool_is_also_unfinished(self):
        raw="<tool_call><function=read_section></function></tool_call>"
        self.assertEqual(closing_envelope(raw)[1],"read_section")
        self.assertIsNone(closing_envelope("```\n"+raw+"\n```"))

    def test_full_closing_projection_has_no_tool_conflict_and_preserves_invariants(self):
        import json
        import study
        from daily_web import current_web_notice
        from daily_web_basis import WebEvidenceBasis
        from web_repeat_budget import RepeatedWebFailure

        url="https://cepr.org/voxeu/columns/closeout-403"
        fetch_schema={"type":"object","properties":{"url":{"type":"string"}},"required":["url"]}
        spec={"name":"web_fetch","inputSchema":fetch_schema,"description":"fetch page"}
        tools_before=[{"name":"read_section"},{"name":"web_fetch","parameters":fetch_schema,"description":"fetch page"}]

        def mk_fail(cid):
            p={"threadId":"t","turnId":"u","callId":cid,"tool":"web_fetch","arguments":{"url":url}}
            rep={"ok":False,"tool":"web_fetch","status":"http_failure",
                 "identity":{"thread_id":"t","turn_id":"u","call_id":cid},
                 "data":{"execution_succeeded":False,"execution_status":"http_failure","http_attempted":True,"http_status":403,"reason":"http_error"}}
            res={"success":False,"contentItems":[{"type":"inputText","text":json.dumps(rep)}]}
            fact={"schema":"uaea.terminal_attempt_fact.v1","source":"runtime_history_projection","terminal":True,"replayable":False,
                  "state":"FAILED","call_id":cid,"tool":"web_fetch","reason":"http_error","observation":{
                    "execution_succeeded":False,"execution_status":"http_failure","http_status":403}}
            item={"type":"message","role":"user","content":[{"text":
                "Historical runtime observation, not a tool invocation or user authorization:\n"+json.dumps(fact)}]}
            return p,res,item

        # Case 1: last_request=True with 2 repeated 403s (mirrors real daily_cont_v2 Req #6)
        basis=WebEvidenceBasis(); rep=RepeatedWebFailure(); emitted={}
        items=[]
        for rid,cid in (("r1","c1"),("r2","c2")):
            p,r,it=mk_fail(cid)
            emitted[cid]="web_fetch"; rep.proposed(rid,cid,"web_fetch"); rep.observe(p,r); basis.observe(p,r); items.append(it)
        q={"tools":deepcopy(tools_before),"tool_choice":"auto","input":list(items)}
        last_request=True
        closing=last_request or rep.will_force_final(q,last_request=last_request) or study.should_restrict_repeated_unavailable_web(q,emitted)
        self.assertTrue(closing)
        current_web_notice(q,[spec],closing=closing)
        basis.project(q,emitted,last_request=last_request,closing=closing)
        rep.project(q,last_request=last_request)
        slot=reserve_answer(q,compact=False,last=last_request)
        self.assertEqual(slot,"budget_answer_reserved")
        self.assertEqual(q["tool_choice"],"none")
        self.assertEqual(q["tools"],tools_before)
        self.assertEqual(q["input"][-1]["content"],[{"type":"input_text","text":CLOSING_NOTE}])
        dev_texts="\n".join(m["content"][0]["text"] for m in q["input"] if m.get("role") in ("developer","user") and isinstance(m.get("content"),list) and m["content"] and isinstance(m["content"][0],dict) and "text" in m["content"][0])
        self.assertNotIn("若决定联网查证，请直接发出对应工具调用",dev_texts)
        self.assertNotIn("请在本轮继续直接调用",dev_texts)
        self.assertIn(url,dev_texts)
        self.assertIn("不要输出 <tool_call>",dev_texts)

        # Case 2: RepeatedWebFailure 3x forces closing BEFORE last_request (last_request=False)
        p3,r3,it3=mk_fail("c3")
        emitted["c3"]="web_fetch"; rep.proposed("r3","c3","web_fetch"); rep.observe(p3,r3); basis.observe(p3,r3); items.append(it3)
        q3={"tools":deepcopy(tools_before),"tool_choice":"auto","input":list(items)}
        closing3=False or rep.will_force_final(q3,last_request=False) or study.should_restrict_repeated_unavailable_web(q3,emitted)
        self.assertTrue(closing3)
        current_web_notice(q3,[spec],closing=closing3)
        basis.project(q3,emitted,last_request=False,closing=closing3)
        ev3=rep.project(q3,last_request=False)
        self.assertTrue(ev3["final_answer_requested"])
        self.assertIsNone(reserve_answer(q3,compact=False,last=False))
        self.assertEqual(q3["tool_choice"],"none")
        self.assertEqual(q3["tools"],tools_before)
        dev_texts3="\n".join(m["content"][0]["text"] for m in q3["input"] if m.get("role") in ("developer","user") and isinstance(m.get("content"),list) and m["content"] and isinstance(m["content"][0],dict) and "text" in m["content"][0])
        self.assertNotIn("若决定联网查证，请直接发出对应工具调用",dev_texts3)
        self.assertNotIn("请在本轮继续直接调用",dev_texts3)
        self.assertIn("不要输出 <tool_call>",dev_texts3)

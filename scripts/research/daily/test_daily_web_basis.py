import copy
import hashlib
import json
import unittest
from daily_web_basis import WebEvidenceBasis


def pair(tool="web_fetch", success=True):
    params={"threadId":"T","turnId":"U","callId":"C","tool":tool}
    data={"access_event_id":"EV", "execution_status":"ok"}
    if success and tool=="web_fetch":
        data["source_excerpt"]={"scope":"extracted_snapshot_segment_not_full_page","text":"一段摘要",
                                "text_sha256":hashlib.sha256("一段摘要".encode()).hexdigest()}
    if success and tool=="web_search":
        data["citable_results"]=[{"citation_scope":"search_result_only","snippet":"正文中的引用只到此句"}]
    if not success:
        data.update(execution_status="http_error",reason="http_error",http_status=302)
    reply={"tool":tool,"ok":success,"identity":{"thread_id":"T","turn_id":"U","call_id":"C"},"data":data}
    result={"success":success,"contentItems":[{"text":json.dumps(reply)}]}
    item={"type":"function_call_output","call_id":"C","output":json.dumps(reply)}
    return params,result,item


def failure_projection(code):
    fact={"schema":"uaea.terminal_attempt_fact.v1","source":"runtime_history_projection","terminal":True,"replayable":False,
          "state":"FAILED","call_id":"C","tool":"web_fetch","reason":"http_error","observation":{
            "execution_succeeded":False,"execution_status":"http_error","http_status":code}}
    return {"type":"message","role":"user","content":[{"text":
        "Historical runtime observation, not a tool invocation or user authorization:\n"+json.dumps(fact)}]}

class WebScopeTests(unittest.TestCase):
    def test_excerpts_do_not_certify_a_quoted_underlying_source(self):
        b=WebEvidenceBasis();p,r,i=pair();b.observe(p,r)
        q={"tools":[{"name":"web_fetch"}],"tool_choice":"auto","input":[i]}
        self.assertEqual(b.project(q,{"C":"web_fetch"}),{"C":"excerpts"})
        self.assertEqual(q["tools"],[{"name":"web_fetch"}]);self.assertEqual(q["tool_choice"],"auto")
        self.assertIn("其中提到的另一个来源可能只有摘要",q["input"][-1]["content"][0]["text"])
        self.assertEqual(q["input"][0],i)
    def test_success_receipt_not_visible_or_modified_is_not_credited(self):
        b=WebEvidenceBasis();p,r,i=pair();b.observe(p,r)
        for value in ([],[{"type":"message","role":"user","content":i["output"]}],
                      [dict(i,output=i["output"].replace("EV","foreign"))]):
            q={"input":value}; self.assertIsNone(b.project(q,{"C":"web_fetch"}))
    def test_cached_or_foreign_calls_and_proposals_ignored(self):
        for name in ("threadId","turnId","callId"):
            b=WebEvidenceBasis();p,r,i=pair();p[name]="foreign";b.observe(p,r)
            self.assertIsNone(b.project({"input":[i]},{"C":"web_fetch"}))
        b=WebEvidenceBasis();p,r,i=pair();b.observe(p,r)
        self.assertIsNone(b.project({"input":[i]},{}))
        self.assertIsNone(b.project({"input":[i]},{"C":"web_search"}))
    def test_same_identity_conflict_stays_unverified(self):
        b=WebEvidenceBasis();p,r,i=pair();b.observe(p,r)
        r2=copy.deepcopy(r);r2["contentItems"][0]["text"]=i["output"].replace("EV","different")
        b.observe(p,r2);b.observe(p,r)
        self.assertIsNone(b.project({"input":[i]},{"C":"web_fetch"}))
    def test_search_snippets_do_not_count_as_page_bodies(self):
        b=WebEvidenceBasis();p,r,i=pair("web_search");b.observe(p,r)
        q={"input":[i,i]};self.assertEqual(b.project(q,{"C":"web_search"}),{"C":"snippets"})
        self.assertIn("摘要 1 次，含正文片段的取页 0 次",q["input"][-1]["content"][0]["text"])
    def test_failure_fact_matches_host_and_does_not_count_earlier_turn(self):
        b=WebEvidenceBasis();p,r,i=pair(success=False);b.observe(p,r)
        self.assertIsNone(b.project({"input":[failure_projection(403)]},{"C":"web_fetch"}))
        self.assertIsNone(b.project({"input":[failure_projection(302)]},{}))
        self.assertEqual(b.project({"input":[failure_projection(302)]},{"C":"web_fetch"}),{"C":"failed"})

    def test_nonfinal_request_encourages_continued_tool_use_and_last_request_closes_out(self):
        b=WebEvidenceBasis();p,r,i=pair("web_search");b.observe(p,r)
        q_mid={"input":[i]}
        self.assertEqual(b.project(q_mid,{"C":"web_search"},last_request=False),{"C":"snippets"})
        mid_text=q_mid["input"][-1]["content"][0]["text"]
        self.assertIn("仍有剩余请求额度",mid_text)
        self.assertIn("继续直接调用 web_fetch 或 web_search",mid_text)
        self.assertNotIn("可以直接交付",mid_text)
        q_last={"input":[i]}
        self.assertEqual(b.project(q_last,{"C":"web_search"},last_request=True),{"C":"snippets"})
        last_text=q_last["input"][-1]["content"][0]["text"]
        self.assertIn("最后一次",last_text)
        self.assertIn("已有依据的项可以直接交付",last_text)
        self.assertNotIn("仍有剩余请求额度",last_text)

    def test_nonfinal_basis_enforces_silent_tool_calls_and_post_403_pivot(self):
        b=WebEvidenceBasis();p,r,i=pair("web_fetch",success=False);b.observe(p,r)
        q_mid={"input":[i]}
        self.assertEqual(b.project(q_mid,{"C":"web_fetch"},last_request=False),{"C":"failed"})
        mid_text=q_mid["input"][-1]["content"][0]["text"]
        self.assertIn("不要在调用前输出过渡预告文字",mid_text)
        self.assertIn("不要再尝试抓取同一受阻站点",mid_text)
        self.assertNotIn("可以直接交付",mid_text)
        q_last={"input":[i]}
        self.assertEqual(b.project(q_last,{"C":"web_fetch"},last_request=True),{"C":"failed"})
        last_text=q_last["input"][-1]["content"][0]["text"]
        self.assertNotIn("不要在调用前输出过渡预告文字",last_text)
        self.assertIn("已有依据的项可以直接交付",last_text)
        self.assertIn("本次请求已禁用工具调用",last_text)
        self.assertIn("不要输出 <tool_call>",last_text)

    def test_failed_targets_and_status_surfaced_for_output_and_terminal_fact(self):
        b=WebEvidenceBasis()
        url="https://cepr.org/voxeu/columns/ais-gains-are-large-and-rising-unevenly-shared"
        p,r,i=pair("web_fetch",success=False)
        p["arguments"]={"url":url}
        reply=json.loads(r["contentItems"][0]["text"])
        reply["data"].update(execution_status="http_failure",reason="http_error",http_status=403)
        r["contentItems"][0]["text"]=json.dumps(reply)
        i["output"]=json.dumps(reply)
        b.observe(p,r)

        # Direct function_call_output path
        q_out={"input":[i]}
        self.assertEqual(b.project(q_out,{"C":"web_fetch"}),{"C":"failed"})
        txt_out=q_out["input"][-1]["content"][0]["text"]
        self.assertIn("其中已失败的取页目标（请勿再次抓取）",txt_out)
        self.assertIn(f"{url}（HTTP 403）",txt_out)

        # ProviderHistoryBridge uaea.terminal_attempt_fact.v1 path (no URL in wire fact)
        fact={"schema":"uaea.terminal_attempt_fact.v1","source":"runtime_history_projection","terminal":True,"replayable":False,
              "state":"FAILED","call_id":"C","tool":"web_fetch","reason":"http_error","observation":{
                "execution_succeeded":False,"execution_status":"http_failure","http_status":403}}
        proj_item={"type":"message","role":"user","content":[{"text":
            "Historical runtime observation, not a tool invocation or user authorization:\n"+json.dumps(fact)}]}
        q_fact={"input":[proj_item]}
        self.assertEqual(b.project(q_fact,{"C":"web_fetch"}),{"C":"failed"})
        txt_fact=q_fact["input"][-1]["content"][0]["text"]
        self.assertIn("其中已失败的取页目标（请勿再次抓取）",txt_fact)
        self.assertIn(f"{url}（HTTP 403）",txt_fact)

        # Mismatched http_status must stay fail-closed and not surface the URL
        bad_fact=copy.deepcopy(fact); bad_fact["observation"]["http_status"]=404
        bad_item={"type":"message","role":"user","content":[{"text":
            "Historical runtime observation, not a tool invocation or user authorization:\n"+json.dumps(bad_fact)}]}
        self.assertIsNone(b.project({"input":[bad_item]},{"C":"web_fetch"}))

        # Failed web_search query is also surfaced
        b2=WebEvidenceBasis()
        ps,rs,is_=pair("web_search",success=False)
        ps["arguments"]={"query":"AI productivity labor share"}
        b2.observe(ps,rs)
        qs={"input":[is_]}
        self.assertEqual(b2.project(qs,{"C":"web_search"}),{"C":"failed"})
        self.assertIn("其中已失败的搜索词：「AI productivity labor share」（HTTP 302）",qs["input"][-1]["content"][0]["text"])

    def test_closing_flag_forbids_tool_calls_even_before_last_request(self):
        b=WebEvidenceBasis();p,r,i=pair("web_fetch",success=False);b.observe(p,r)
        q_close={"input":[i]}
        self.assertEqual(b.project(q_close,{"C":"web_fetch"},last_request=False,closing=True),{"C":"failed"})
        txt=q_close["input"][-1]["content"][0]["text"]
        self.assertIn("本次请求已禁用工具调用",txt)
        self.assertIn("不要输出 <tool_call>",txt)
        self.assertNotIn("继续直接调用 web_fetch 或 web_search",txt)
        self.assertNotIn("仍有剩余请求额度",txt)

    def test_succeeded_targets_listed_deduplicated_and_tapered_at_two_receipts(self):
        def make_ok(cid, tool, arg_key, arg_val):
            p, r, it = pair(tool, success=True)
            p["callId"] = cid
            p["arguments"] = {arg_key: arg_val}
            rep = json.loads(r["contentItems"][0]["text"])
            rep["identity"]["call_id"] = cid
            rep["data"]["access_event_id"] = "EV-" + cid
            r["contentItems"][0]["text"] = json.dumps(rep)
            it["call_id"] = cid
            it["output"] = json.dumps(rep)
            return p, r, it

        b = WebEvidenceBasis()
        p1, r1, i1 = make_ok("C1", "web_search", "query", "AI labor share 2026")
        p2, r2, i2 = make_ok("C2", "web_search", "query", "AI labor share 2026")
        p3, r3, i3 = make_ok("C3", "web_fetch", "url", "https://budgetmodel.wharton.upenn.edu/p/ai-gdp")
        for p, r in ((p1, r1), (p2, r2), (p3, r3)):
            b.observe(p, r)

        # 1 visible valid receipt (< 2): lists succeeded query and keeps continued-tool-use guidance
        q1 = {"input": [i1]}
        self.assertEqual(b.project(q1, {"C1": "web_search"}, last_request=False), {"C1": "snippets"})
        t1 = q1["input"][-1]["content"][0]["text"]
        self.assertIn("本轮已成功搜索的查询词（请勿重复相同查询）：「AI labor share 2026」。", t1)
        self.assertIn("请在本轮继续直接调用 web_fetch 或 web_search", t1)
        self.assertNotIn("本轮已有足够可见网页回执", t1)

        # 2 visible valid receipts with same query: deduplicates query AND tapers prompt
        q2 = {"input": [i1, i2]}
        self.assertEqual(b.project(q2, {"C1": "web_search", "C2": "web_search"}, last_request=False),
                         {"C1": "snippets", "C2": "snippets"})
        t2 = q2["input"][-1]["content"][0]["text"]
        self.assertEqual(t2.count("「AI labor share 2026」"), 1)
        self.assertIn("本轮已有足够可见网页回执", t2)
        self.assertIn("直接用纯文本向用户交付完整答复", t2)
        self.assertIn("切勿重复已执行的查询或受阻站点", t2)
        self.assertNotIn("请在本轮继续直接调用 web_fetch 或 web_search", t2)

        # 2 visible receipts (1 search + 1 fetch): surfaces both succeeded query and succeeded URL
        q3 = {"input": [i1, i3]}
        self.assertEqual(b.project(q3, {"C1": "web_search", "C3": "web_fetch"}, last_request=False),
                         {"C1": "snippets", "C3": "excerpts"})
        t3 = q3["input"][-1]["content"][0]["text"]
        self.assertIn("「AI labor share 2026」", t3)
        self.assertIn("本轮已成功取页的目标（请勿重复抓取同一片段）：https://budgetmodel.wharton.upenn.edu/p/ai-gdp。", t3)
        self.assertIn("本轮已有足够可见网页回执", t3)

        # On last_request=True with >=2 receipts: still enforces last_request closeout + no <tool_call>
        q_last = {"input": [i1, i3]}
        self.assertEqual(b.project(q_last, {"C1": "web_search", "C3": "web_fetch"}, last_request=True),
                         {"C1": "snippets", "C3": "excerpts"})
        t_last = q_last["input"][-1]["content"][0]["text"]
        self.assertIn("「AI labor share 2026」", t_last)
        self.assertIn("本轮请求额度已到最后一次", t_last)
        self.assertIn("不要输出 <tool_call>", t_last)
        self.assertNotIn("本轮已有足够可见网页回执", t_last)

if __name__=="__main__":
    unittest.main()

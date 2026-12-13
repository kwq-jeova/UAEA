import json
import unittest
import study  # Load the same Harness dependencies as the Daily entry.
from daily_web import current_web_notice,web_activity

class DailyDeliveryTests(unittest.TestCase):
    def test_harmony_terminal_id_rebuild_requires_one_verified_stream(self):
        from copy import deepcopy
        from upstream_delivery import UpstreamDelivery

        native = dict(delivery_complete=True, item_id="stream", answers=["answer"])
        message = dict(id="stream", role="assistant", type="message", status="completed",
                       content=[{"type": "output_text", "text": "answer"}])
        start = dict(id="resp", model="gpt-oss-20b", status="in_progress")
        frames = [
            dict(type="response.created", sequence_number=0, response=start),
            dict(type="response.output_item.added", sequence_number=2, output_index=1,
                 item=dict(message, status="in_progress", content=[])),
            dict(type="response.output_item.done", sequence_number=8, output_index=1, item=message),
            dict(type="response.completed", sequence_number=9,
                 response=dict(start, status="completed", output=[
                     {"type": "reasoning", "id": "rs"}, dict(message, id="rebuilt")])),
        ]

        def check(events, harmony=True):
            gate = UpstreamDelivery(harmony=harmony)
            for frame in events:
                gate.observe("r", frame)
            return gate.classify(native, "r")

        self.assertFalse(check(frames, False)["delivery_complete"])
        self.assertEqual(check(frames)["harmony_id_binding"]["terminal_item_id"], "rebuilt")
        for name, mutate in {
            "wrong_response": lambda f: f[-1]["response"].update(id="other"),
            "wrong_index": lambda f: f[1].update(output_index=2),
            "different_body": lambda f: f[-1]["response"]["output"][1].update(content=[]),
            "duplicate": lambda f: f.insert(2, f[2]),
            "truncated": lambda f: f[-1]["response"].update(status="incomplete"),
            "not_native": lambda f: f[2]["item"].update(id="other"),
            "wrong_model": lambda f: f[0]["response"].update(model="other"),
        }.items():
            with self.subTest(name=name):
                changed = deepcopy(frames)
                mutate(changed)
                self.assertFalse(check(changed)["delivery_complete"])

    def test_current_turn_date_follows_history(self):
        q={"tools":[],"input":[{"role":"user","content":"旧窗口2024年"}]}
        current_web_notice(q,[],received_at="2026-11-21T00:02:00+08:00")
        self.assertEqual(q["input"][0]["content"],"旧窗口2024年")
        self.assertIn("2026-11-21",q["input"][-1]["content"][0]["text"])
        with self.assertRaises(ValueError):
            current_web_notice(q,[],received_at="2026-11-21T00:02:00")

    def test_only_real_current_http_reply_can_name_status(self):
        call={"tool":"web_fetch","id":"f","success":False,"contentItems":[{"text":json.dumps({
              "identity":{"call_id":"f","thread_id":"s","turn_id":"t"},
              "data":{"http_attempted":True,"http_status":404}})}]}
        self.assertIn("HTTP 404",web_activity(["web_fetch"],[call],thread="s",turn="t"))
        self.assertNotIn("HTTP 404",web_activity(["web_fetch"],[call],thread="s",turn="other"))
        self.assertNotIn("HTTP 404",web_activity(["web_fetch"],[call],thread="other",turn="t"))

    def test_degenerate_narration_stub_structural_guard(self):
        import tempfile
        from pathlib import Path
        from daily_delivery_check import DEGENERATE, classified_delivery, degenerate_narration_stub

        # Turn 6-style short reply with >=2 4-newline tool-suppression gaps is caught.
        turn6_stub = (
            "我已获取到历史研究的全部核心数据，现在需要获取具体细节。\n\n\n\n"
            "先获取半导体行业周期性历史数据：\n\n\n\n\n"
            "同时获取企业 AI 应用场景的具体细节：\n\n\n\n\n"
            "我现在开始全面分析。"
        )
        self.assertEqual(degenerate_narration_stub(turn6_stub, no_turn_tool_calls=False), "repeated_blank_gaps")

        # Turn 7-style >=3 near-duplicate repeated paragraphs is caught even without 4-newline gaps.
        turn7_loop = "\n\n".join([
            "我需要继续从 To-B 应用角度深入研究。我已获取 McKinsey 2026 企业 AI 状态报告和企业 AI 采用数据，现在需要获取更具体的垂直领域应用细节并验证 SOXX 的 EPS 增速。",
            "我需要继续深入研究。我已获取 McKinsey 2026 企业 AI 状态报告和企业 AI 采用数据，现在需要获取更具体的 To-B 应用场景和行业分布数据并验证 SOXX 的 EPS 增速。",
            "我需要继续从已有数据出发深入分析。我已获取 McKinsey 2026 企业 AI 状态报告和企业 AI 采用数据，现在需要获取更具体的 To-B 应用场景和行业分布数据并验证 SOXX 的 EPS 增速。",
        ])
        self.assertEqual(degenerate_narration_stub(turn7_loop, no_turn_tool_calls=True), "repeated_paragraphs")

        # Legitimate short replies, staged replies, and fenced code blocks with blank lines MUST pass cleanly.
        for legit in (
            "目前尚缺 NVDA 最新季报原文，如需我先获取该页面请告知。",
            "### 1. 结论\n\nSOXX FW P/E 为 20.2x，处于历史中上位。\n\n### 2. 风险\n\n若核心持仓 EPS 增速放缓，估值将承压。",
            "以下为原始格式示例：\n```text\nline1\n\n\n\nline2\n\n\n\nline3\n```\n以上仅为代码示例。",
        ):
            with self.subTest(legit=legit[:40]):
                self.assertIsNone(degenerate_narration_stub(legit, no_turn_tool_calls=True))
                self.assertIsNone(degenerate_narration_stub(legit, no_turn_tool_calls=False))

        # classified_delivery downgrades degenerate stub to task_incomplete (delivery_complete=False).
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "budget-events.jsonl").write_text("", encoding="utf-8")
            delivery = {"delivery_complete": True, "upstream_status": "completed", "answers": [turn6_stub]}
            res = classified_delivery(out, delivery, attempt=5)
            self.assertFalse(res["delivery_complete"])
            self.assertEqual(res["reason"], DEGENERATE)
            self.assertEqual(res["answers"], [])
            self.assertEqual(res["partial_answers"], [turn6_stub])


class ReasoningEffortDeliveryTests(unittest.TestCase):
    def test_reasoning_effort_config_and_sse_reasoning_items_compatible_with_delivery(self):
        import json as _json
        from pathlib import Path
        from scripts.research.budget_policy import BudgetConfig, BudgetPolicy
        from research.continuity_checks import SSEProgress, checked_delivery
        from upstream_delivery import UpstreamDelivery

        plan = _json.loads((Path(__file__).resolve().parent / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["limits"]["reasoning_effort"], "low")
        self.assertIn(plan["limits"]["reasoning_effort"], ("none", "low", "medium", "high"))
        self.assertEqual(plan["limits"]["output_tokens"], 12288)

        policy = BudgetPolicy(BudgetConfig(60, 600, 300, 6))
        policy.begin_request("provider-1")
        upstream = UpstreamDelivery()
        progress = SSEProgress(policy, upstream.observe)

        events = [
            {"type": "response.output_item.added", "sequence_number": 1,
             "item": {"id": "rs_1", "type": "reasoning", "status": "in_progress", "summary": []}},
            {"type": "response.reasoning_summary_text.delta", "sequence_number": 2,
             "item_id": "rs_1", "delta": "Checking evidence before calling tool..."},
            {"type": "response.output_item.done", "sequence_number": 3,
             "item": {"id": "rs_1", "type": "reasoning", "status": "completed",
                      "summary": [{"type": "summary_text", "text": "Checking evidence before calling tool..."}]}},
            {"type": "response.output_item.added", "sequence_number": 4,
             "item": {"id": "msg_1", "type": "message", "role": "assistant", "status": "in_progress", "content": []}},
            {"type": "response.output_text.delta", "sequence_number": 5,
             "item_id": "msg_1", "delta": "Verified final answer."},
            {"type": "response.output_item.done", "sequence_number": 6,
             "item": {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                      "content": [{"type": "output_text", "text": "Verified final answer."}]}},
            {"type": "response.completed", "sequence_number": 7,
             "response": {"id": "resp_1", "status": "completed", "incomplete_details": None, "output": [
                 {"id": "rs_1", "type": "reasoning", "status": "completed",
                  "summary": [{"type": "summary_text", "text": "Checking evidence before calling tool..."}]},
                 {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
                  "content": [{"type": "output_text", "text": "Verified final answer."}]},
             ]}},
        ]
        stream = b"".join(f"data: {_json.dumps(e)}\n\n".encode("utf-8") for e in events)
        progress.feed("req-1", stream)
        # Reasoning deltas advance progress_count so idle timer does not falsely trigger during thinking.
        self.assertGreaterEqual(policy.snapshot()["progress_count"], 4)

        native_msgs = [
            {"method": "item/completed", "params": {"threadId": "t1", "turnId": "u1",
             "item": {"id": "rs_1", "type": "reasoning", "text": "Checking evidence..."}}},
            {"method": "item/completed", "params": {"threadId": "t1", "turnId": "u1",
             "item": {"id": "msg_1", "type": "agentMessage", "text": "Verified final answer."}}},
            {"method": "turn/completed", "params": {"threadId": "t1",
             "turn": {"id": "u1", "status": "completed", "items": []}}},
        ]
        native = checked_delivery(native_msgs, "t1", "u1")
        self.assertTrue(native["delivery_complete"])
        self.assertEqual(native["answers"], ["Verified final answer."])
        classified = upstream.classify(native, "req-1")
        self.assertTrue(classified["delivery_complete"])
        self.assertEqual(classified["upstream_status"], "completed")
        self.assertEqual(classified["answers"], ["Verified final answer."])

        # Reasoning-only turn with no agentMessage must fail closed (never treated as user delivery).
        reasoning_only = [native_msgs[0], native_msgs[2]]
        ro = checked_delivery(reasoning_only, "t1", "u1")
        self.assertFalse(ro["delivery_complete"])
        self.assertEqual(ro["reason"], "current_turn_user_final_missing")

    def test_temperature_config_validation_and_noncompact_projection(self):
        import json as _json
        from pathlib import Path
        import study

        plan = _json.loads((Path(__file__).resolve().parent / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["limits"]["reasoning_effort"], "low")
        self.assertEqual(plan["limits"]["output_tokens"], 12288)
        self.assertEqual(plan["limits"]["temperature"], 0.6)

        self.assertIsNone(study.validated_temperature(None))
        self.assertEqual(study.validated_temperature(0), 0.0)
        self.assertEqual(study.validated_temperature(0.6), 0.6)
        self.assertEqual(study.validated_temperature(1.0), 1.0)
        self.assertEqual(study.validated_temperature(2.0), 2.0)

        for bad in (True, False, "0.6", -0.1, 2.01, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                study.validated_temperature(bad)

        q_normal = {}
        study.apply_sampling_limits(q_normal, compact=False)
        self.assertEqual(q_normal["max_output_tokens"], 12288)
        self.assertEqual(q_normal["temperature"], 0.6)
        if study.ADAPTER == "bolt-74b":
            self.assertEqual(q_normal["chat_template_kwargs"], {"enable_thinking": True, "medium_effort": True})
        else:
            self.assertNotIn("chat_template_kwargs", q_normal)

        q_compact = {}
        study.apply_sampling_limits(q_compact, compact=True)
        self.assertNotIn("max_output_tokens", q_compact)
        self.assertNotIn("temperature", q_compact)
        if study.ADAPTER == "bolt-74b":
            self.assertEqual(q_compact, {"chat_template_kwargs": {"enable_thinking": False}})
        else:
            self.assertEqual(q_compact, {})

        # Explicit generic limits (no chat_template_kwargs configured) stay 100% untouched on both paths.
        q_generic_compact = {}
        study.apply_sampling_limits(q_generic_compact, limits={"output_tokens": 6144, "temperature": 0.6}, compact=True)
        self.assertEqual(q_generic_compact, {})

        q_reverted = {}
        study.apply_sampling_limits(q_reverted, limits={"output_tokens": 3072}, compact=False)
        self.assertEqual(q_reverted, {"max_output_tokens": 3072})

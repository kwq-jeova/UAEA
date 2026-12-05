"""CPU regression for authorized tool loops and the interrupted daily recovery gate."""
import json
import unittest
from copy import deepcopy

from entry_helpers import verify_hard_time_limit, verify_request_limit
from web_repeat_budget import RepeatedWebFailure
from scripts.research.budget_policy import BudgetConfig, BudgetPolicy


def failed_call(cid, *, args=None, tool="web_search", thread="t", turn="n", status="validation_failed",
                **extra):
    params = dict(tool=tool, threadId=thread, turnId=turn, callId=cid,
                  arguments={"query": "Q", "allow_fallback": True} if args is None else args)
    data = dict(execution_succeeded=False, execution_status=status, **extra)
    receipt = dict(ok=False, tool=tool, status=status, data=data,
                   identity=dict(call_id=cid, thread_id=thread, turn_id=turn))
    return params, dict(success=False, contentItems=[dict(type="inputText", text=json.dumps(receipt))])


class RepeatedFailureTests(unittest.TestCase):
    def setUp(self):
        self.tracker = RepeatedWebFailure()
        self.fallback = dict(failure_stage="contract_validation", reason="authorization_unknown",
                             failure_scope="web.provider_fallback", effective_state_id="state-A")

    def add(self, cid, *, request_id=None, **kw):
        self.tracker.proposed(request_id or ("request-" + cid), cid, kw.get("tool","web_search"))
        self.tracker.observe(*failed_call(cid, **kw))

    def project(self, *, last=False, tools=("web_search", "web_fetch")):
        q = dict(input=[], tools=[{"name": t} for t in tools], tool_choice="auto")
        self.event = self.tracker.project(q, last_request=last)
        return q

    def test_repeat_allows_fix_then_bounds_exact_same_failure(self):
        self.add("a", **self.fallback)
        self.assertFalse(self.project()["input"])
        self.add("b", args={"allow_fallback": True, "query": "Q"}, **self.fallback)
        self.assertEqual(self.project()["tool_choice"], "auto")
        self.assertEqual(self.event["failure_kind"], "contract_validation")
        self.add("c", **self.fallback)
        self.assertEqual(self.project()["tool_choice"], "none")
        self.assertEqual(self.event["call_ids"], ["a", "b", "c"])

    def test_only_repeated_failure_reserves_last_slot(self):
        self.add("a", **self.fallback)
        self.assertEqual(self.project(last=True)["tool_choice"], "auto")
        self.add("b", **self.fallback)
        self.assertEqual(self.project(last=True)["tool_choice"], "none")
        self.assertFalse(self.project(last=True, tools=("read_section",))["input"])

    def test_parallel_calls_in_one_provider_response_are_one_opportunity_to_retry(self):
        for cid in ("a", "b", "c"):
            self.add(cid, request_id="one-response", **self.fallback)
        self.assertFalse(self.project(last=True)["input"])
        self.add("d", request_id="first-retry", **self.fallback)
        self.assertEqual(self.project()["tool_choice"], "auto")
        self.assertEqual(self.event["provider_request_ids"], ["one-response", "first-retry"])
        self.add("e", request_id="second-retry", **self.fallback)
        self.assertEqual(self.project()["tool_choice"], "none")

    def test_new_arguments_success_other_tool_and_authority_reset(self):
        for change in ("query", "success", "another_tool", "state", "turn", "reason"):
            with self.subTest(change=change):
                self.setUp()
                self.add("a", **self.fallback)
                if change == "success":
                    self.tracker.observe(dict(tool="web_search", callId="b"), dict(success=True))
                elif change == "another_tool":
                    self.tracker.observe(dict(tool="read_section", callId="b"), dict(success=False))
                else:
                    variants = {"query": dict(args={"query": "q", "allow_fallback": False}),
                                "state": dict(effective_state_id="state-B"), "turn": dict(turn="next"),
                                "reason": dict(reason="authorization_denied")}
                    self.add("b", **(self.fallback | variants[change]))
                self.add("c", **self.fallback)
                self.assertFalse(self.project(last=True)["input"])

    def test_http_failure_and_timeout_keep_own_scope_and_one_retry(self):
        url = {"url": "https://example.test/one"}
        for status, extra in (("http_failure", dict(http_status=302, reason="http_error")),
                              ("http_failure", dict(http_status=403, reason="http_error")),
                              ("network_failure", dict(transport_failure={"error_kind": "timeout"},
                                                       reason="connection_failed"))):
            with self.subTest(status=status):
                self.tracker = RepeatedWebFailure()
                opts = dict(tool="web_fetch", status=status, http_attempted=True, **extra)
                self.add("a", args=url, **opts)
                self.assertFalse(self.project()["input"])
                self.add("b", args=url, **opts)
                self.assertEqual(self.project()["tool_choice"], "auto")
                self.assertEqual(self.event["failure_kind"], status)
                self.add("c", args={"url": "https://example.test/two"}, **opts)
                self.assertFalse(self.project(last=True)["input"])
                self.add("d", args={"url": "https://example.test/two"}, **opts)
                changed = (dict(http_status=403 if extra.get("http_status")==302 else 429)
                           if status=="http_failure" else dict(transport_failure={"error_kind":"dns"}))
                self.add("e", args={"url": "https://example.test/two"}, **(opts | changed))
                self.assertFalse(self.project(last=True)["input"])

    def test_unbound_unknown_duplicate_or_historical_receipts_do_not_count(self):
        self.add("a", **self.fallback)
        self.add("a", **self.fallback)
        self.assertFalse(self.project(last=True)["input"])
        wrong, result = failed_call("b", **self.fallback)
        self.tracker.observe(wrong | {"turnId": "different"}, result)
        self.add("c", **self.fallback)
        self.assertFalse(self.project(last=True)["input"])
        self.add("d", status="failed")
        self.add("e", status="failed")
        self.assertFalse(self.project(last=True)["input"])
        q = dict(input=[dict(type="function_call_output", output=result["contentItems"][0]["text"])],
                 tools=[{"name":"web_search"}], tool_choice="auto")
        self.assertIsNone(RepeatedWebFailure().project(q,last_request=True))

    def test_parameter_failure_does_not_claim_network_attempt(self):
        opts = dict(failure_stage="capability_input", validation_source="capability_input",
                    http_attempted=False, reason="invalid_arguments")
        for cid in ("a", "b"):
            self.add(cid, **opts)
        self.assertEqual(self.project()["tool_choice"], "auto")
        self.assertEqual(self.event["failure_kind"], "capability_input")
        self.add("c", **(opts | {"http_attempted": True}))
        self.assertFalse(self.project(last=True)["input"])


    def test_source_unavailable_repeats_trigger_warning_then_final_answer(self):
        from web_repeat_budget import RepeatedWebFailure

        def make_receipt(call_id, source_event_id="WEB-LIVE-1", url="https://example.test/a",
                         *, http_attempted=False, reason="saved_source_unavailable"):
            params = {
                "threadId": "th-1", "turnId": "tu-1", "callId": call_id, "tool": "web_fetch",
                "arguments": {"url": url, "source_event_id": source_event_id, "start_char": 0, "max_chars": 1500},
            }
            payload = {
                "ok": False, "tool": "web_fetch", "status": "source_unavailable",
                "identity": {"thread_id": "th-1", "turn_id": "tu-1", "call_id": call_id},
                "data": {
                    "execution_status": "source_unavailable",
                    "execution_succeeded": False,
                    "http_attempted": http_attempted,
                    "reason": reason,
                    "error": "Saved page ID/URL mismatch or unavailable",
                    "source_event_id": source_event_id,
                    "url": url,
                },
            }
            result = {"success": False, "contentItems": [{"type": "inputText", "text": json.dumps(payload)}]}
            return params, result

        guard = RepeatedWebFailure()
        req = lambda: {"tools": [{"name": "web_fetch"}], "tool_choice": "auto", "input": []}

        # 1st attempt: below repeat threshold
        p1, r1 = make_receipt("c-1")
        guard.proposed("req-1", "c-1", "web_fetch")
        guard.observe(p1, r1)
        self.assertIsNone(guard.project(req(), last_request=False))

        # 2nd identical attempt: warning injected, tool_choice remains auto
        p2, r2 = make_receipt("c-2")
        guard.proposed("req-2", "c-2", "web_fetch")
        guard.observe(p2, r2)
        q2 = req()
        ev2 = guard.project(q2, last_request=False)
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2["failure_kind"], "source_unavailable")
        self.assertEqual(ev2["tool"], "web_fetch")
        self.assertFalse(ev2["final_answer_requested"])
        self.assertEqual(q2["tool_choice"], "auto")
        self.assertIn("快照", q2["input"][-1]["content"][0]["text"])

        # 3rd identical attempt: forces final answer (tool_choice="none")
        p3, r3 = make_receipt("c-3")
        guard.proposed("req-3", "c-3", "web_fetch")
        guard.observe(p3, r3)
        q3 = req()
        ev3 = guard.project(q3, last_request=False)
        self.assertIsNotNone(ev3)
        self.assertEqual(ev3["failure_kind"], "source_unavailable")
        self.assertTrue(ev3["final_answer_requested"])
        self.assertEqual(q3["tool_choice"], "none")

        # Changing source_event_id resets the streak cleanly
        p4, r4 = make_receipt("c-4", source_event_id="WEB-LIVE-2")
        guard.proposed("req-4", "c-4", "web_fetch")
        guard.observe(p4, r4)
        self.assertIsNone(guard.project(req(), last_request=False))

        # Malformed receipts (http_attempted=True or missing reason) are NOT misclassified
        for cid, kw in (("c-5", {"http_attempted": True}), ("c-6", {"reason": None})):
            pm, rm = make_receipt(cid, **kw)
            guard.proposed(f"req-{cid}", cid, "web_fetch")
            guard.observe(pm, rm)
            self.assertIsNone(guard.project(req(), last_request=True))

    def test_repeat_warning_and_final_surface_target_and_forbid_tool_call(self):
        url = "https://cepr.org/voxeu/columns/test-403"
        opts = dict(tool="web_fetch", status="http_failure", http_attempted=True, http_status=403, reason="http_error")
        self.add("f1", args={"url": url}, **opts)
        q_probe = dict(input=[], tools=[{"name": "web_fetch"}], tool_choice="auto")
        self.assertFalse(self.tracker.will_force_final(q_probe, last_request=False))
        self.assertFalse(self.tracker.will_force_final(q_probe, last_request=True))

        self.add("f2", args={"url": url}, **opts)
        self.assertFalse(self.tracker.will_force_final(q_probe, last_request=False))
        self.assertTrue(self.tracker.will_force_final(q_probe, last_request=True))
        q2 = self.project(last=False)
        msg2 = q2["input"][-1]["content"][0]["text"]
        self.assertEqual(q2["tool_choice"], "auto")
        self.assertIn(url, msg2)
        self.assertIn("HTTP 403", msg2)
        self.assertIn("请勿继续重复该失败调用", msg2)

        q2_last = self.project(last=True)
        msg2_last = q2_last["input"][-1]["content"][0]["text"]
        self.assertEqual(q2_last["tool_choice"], "none")
        self.assertEqual([t["name"] for t in q2_last["tools"]], ["web_search", "web_fetch"])
        self.assertIn(url, msg2_last)
        self.assertIn("HTTP 403", msg2_last)
        self.assertIn("本次请求已禁用工具调用", msg2_last)
        self.assertIn("不要输出 <tool_call>", msg2_last)

        self.add("f3", args={"url": url}, **opts)
        self.assertTrue(self.tracker.will_force_final(q_probe, last_request=False))
        q3 = self.project(last=False)
        self.assertEqual(q3["tool_choice"], "none")
        self.assertIn("不要输出 <tool_call>", q3["input"][-1]["content"][0]["text"])

        # Search query is also surfaced on repeated web_search failure
        self.setUp()
        for cid in ("s1", "s2"):
            self.add(cid, args={"query": "AI labor share", "allow_fallback": True}, **self.fallback)
        qs = self.project(last=False)
        self.assertIn("「AI labor share」", qs["input"][-1]["content"][0]["text"])


class RecoveryBudgetTests(unittest.TestCase):
    def setUp(self):
        policy = BudgetPolicy(BudgetConfig(60, 600, 300, 2))
        self.rows = [dict(event="request_admission", attempt=i,
                          decision=policy.begin_request(f"provider-{i}").to_dict()) for i in (1, 2, 3, 4)]
        self.budget = policy.snapshot()
        self.http = [dict(event="request_prepared", request_id=x) for x in ("wire-a", "wire-b")]

    def test_multiple_denied_projections_are_not_requests(self):
        verify_request_limit(self.budget, self.rows, self.http)

    def test_historical_snapshot_without_compaction_fields(self):
        del self.budget["compaction_request_ids"]
        verify_request_limit(self.budget, self.rows, self.http)
        del self.budget["config"]["max_compaction_requests"]
        verify_request_limit(self.budget, self.rows, self.http)

    def test_bridge_preserves_hard_and_inactivity_stop_reasons(self):
        from study import budget_stop_reason
        self.assertEqual(budget_stop_reason(self.budget["terminal"]), "REQUEST_BUDGET_NO_RETRY")
        for reason in ("hard_time_limit", "no_progress_limit"):
            self.assertEqual(budget_stop_reason({"reason": reason}), reason)

    def test_missing_extra_reused_outgoing_and_missing_refusal(self):
        for http in (self.http[:1], self.http + [self.http[0]], [self.http[0], self.http[0]]):
            with self.assertRaises(ValueError):
                verify_request_limit(self.budget, self.rows, http)
        with self.assertRaises(ValueError):
            verify_request_limit(self.budget, self.rows[:2], self.http)

    def test_relabelled_admissions_and_counters_are_refused(self):
        for i, change in ((0, {"request_count": 2}), (2, {"reason": "hard_time_limit"}),
                          (3, {"request_allowed": True})):
            rows = deepcopy(self.rows)
            rows[i]["decision"].update(change)
            with self.assertRaises(ValueError):
                verify_request_limit(self.budget, rows, self.http)
        self.budget["config"]["max_requests"] = 9
        with self.assertRaises(ValueError):
            verify_request_limit(self.budget, self.rows, self.http)


    def _make_hard_time_bundle(self, *, hard_seconds=600, stop_at=602.2, requests=2):
        clock = [0.0]
        policy = BudgetPolicy(BudgetConfig(60, hard_seconds, 300, 6), clock=lambda: clock[0])
        events = []
        for i in range(1, requests + 1):
            clock[0] = float(i * 100)
            events.append(dict(event="request_admission", attempt=i,
                               decision=policy.begin_request(f"provider-{i}").to_dict()))
            policy.note_progress("output_delta", f"p-{i}", {"n": i})
        clock[0] = stop_at
        stop_decision = policy.evaluate().to_dict()
        events.append(dict(event="wait_boundary", decision=stop_decision))
        clock[0] = stop_at + 0.3
        budget = policy.snapshot()
        http = [dict(event="request_prepared", request_id=f"wire-{i}") for i in range(1, requests + 1)]
        return budget, events, http

    def test_valid_hard_time_limit_uses_turn_recorded_config(self):
        # Historical 600s turn still validates cleanly even after plan.json hard_seconds is relaxed to 3600s.
        budget, events, http = self._make_hard_time_bundle(hard_seconds=600, stop_at=602.2, requests=2)
        verify_hard_time_limit(budget, events, http)

    def test_tampered_hard_time_limit_fails_closed(self):
        budget, events, http = self._make_hard_time_bundle(hard_seconds=600, stop_at=602.2, requests=2)

        # Premature elapsed (< recorded hard_seconds)
        premature = deepcopy(budget)
        premature["terminal"]["elapsed"] = 599.0
        premature["first_terminal"]["elapsed"] = 599.0
        with self.assertRaises(ValueError):
            verify_hard_time_limit(premature, events, http)

        # Snapshot elapsed smaller than terminal elapsed
        backwards = deepcopy(budget)
        backwards["elapsed"] = 601.0
        with self.assertRaises(ValueError):
            verify_hard_time_limit(backwards, events, http)

        # Wrong reason (no_progress_limit relabelled as hard_time_limit)
        wrong_reason = deepcopy(budget)
        wrong_reason["terminal"]["reason"] = "no_progress_limit"
        with self.assertRaises(ValueError):
            verify_hard_time_limit(wrong_reason, events, http)

        # Mismatched sealed HTTP request count
        with self.assertRaises(ValueError):
            verify_hard_time_limit(budget, events, http[:1])

        # Missing recorded stop event in budget-events.jsonl
        with self.assertRaises(ValueError):
            verify_hard_time_limit(budget, events[:-1], http)

        # Corrupted admission counter
        bad_events = deepcopy(events)
        bad_events[0]["decision"]["request_count"] = 2
        with self.assertRaises(ValueError):
            verify_hard_time_limit(budget, bad_events, http)

    def test_pilot_handles_sealed_hard_time_limit_without_crash(self):
        import io
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import pilot
        import study

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []

            def fake_run_from(source, out, text, guard, mode=None, *, terminal_web=False, session_web=None, on_finalizing=None):
                calls.append((source, text))
                out.mkdir(parents=True, exist_ok=True)
                study.dump(out / "web-access-policy.json", {"enabled": False, "basis": "offline", "session_web_grant": None, "tool_names": ["read_section"]})
                if len(calls) == 1:
                    result = {"thread": "t-1", "terminal": "interrupted", "classification": "budget_stop", "reason": "hard_time_limit", "answers": []}
                    study.dump(out / "result.json", result)
                    study.dump(out / "resume-manifest.json", {"resume_eligible": True, "stop_reason": "hard_time_limit"})
                    return result
                result = {"thread": "t-1", "turn": "u-2", "terminal": "completed", "classification": "completed",
                          "new_calls": [], "delivery_validation": {"delivery_complete": True, "terminal_confirmed": True}}
                study.dump(out / "result.json", result)
                study.dump(out / "resume-manifest.json", {"resume_eligible": True, "stop_reason": "completed"})
                return result

            stdout = io.StringIO()
            with (patch.object(pilot, "B", root),
                  patch.object(pilot, "owned_guard", lambda g: None),
                  patch.object(pilot, "auto_guard", lambda: root / "guard"),
                  patch.object(pilot, "inspect_checkpoint", lambda p: {}),
                  patch.object(pilot, "verify_native_origin", lambda p: None),
                  patch.object(pilot, "previous", lambda h, i: None),
                  patch.object(pilot, "calendar_notice", lambda o, r: None),
                  patch.object(pilot, "reviewed_budget_source", side_effect=lambda h, i: Path(json.loads((h / "needs-review.json").read_text())["attempt"])),
                  patch.object(pilot.study, "run_from", side_effect=fake_run_from),
                  patch.object(sys, "argv", ["pilot.py", "--profile", "htltest", "--cpu-fixture"]),
                  patch.object(sys, "stdin", io.StringIO("第一条超时任务\n第二条继续任务\n/quit\n")),
                  patch.object(sys, "stdout", stdout)):
                pilot.main()

            self.assertEqual(len(calls), 2)
            self.assertIsNone(calls[0][0])
            self.assertIsNotNone(calls[1][0])
            self.assertIn("上一轮达到单轮总时长上限", stdout.getvalue())
            home = root / "cpu-profiles" / "htltest"
            self.assertFalse((home / "needs-review.json").exists())
            self.assertTrue((home / "latest.json").exists())

    def test_plan_json_relaxed_testing_timeout_preserves_safety_guards(self):
        from pathlib import Path
        plan = json.loads((Path(__file__).resolve().parent / "plan.json").read_text(encoding="utf-8"))
        limits = plan["limits"]
        self.assertGreaterEqual(limits["hard_seconds"], 3600)
        self.assertEqual(limits["idle_seconds"], 300)
        self.assertEqual(plan["adapter_limits"]["bolt-74b"]["provider_requests_per_turn"], 8)
        self.assertEqual(limits["max_compaction_requests"], 1)
        self.assertLessEqual(limits["soft_seconds"], limits["hard_seconds"])


    def test_pilot_handles_sealed_task_incomplete_max_output_tokens_without_crash(self):
        import io
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import pilot
        import study

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "cpu-profiles" / "inc_max_out"
            runs = home / "runs"
            prior_dir = runs / "turn-prior-complete"
            prior_dir.mkdir(parents=True, exist_ok=True)
            old_latest = {
                "checkpoint": str(prior_dir),
                "thread": "t-inc",
                "state_recoverable": True,
                "delivery_complete": True,
            }
            (home / "latest.json").write_text(json.dumps(old_latest, ensure_ascii=False), encoding="utf-8")
            calls = []

            def fake_run_from(source, out, text, guard, mode=None, *, terminal_web=False, session_web=None, on_finalizing=None):
                calls.append((source, text))
                out.mkdir(parents=True, exist_ok=True)
                study.dump(out / "web-access-policy.json", {"enabled": False, "basis": "offline", "session_web_grant": None, "tool_names": ["read_section"]})
                result = {
                    "thread": "t-inc",
                    "turn": "u-inc-1",
                    "terminal": "completed",
                    "classification": "task_incomplete",
                    "answers": [],
                    "new_calls": [],
                    "delivery_validation": {
                        "terminal_confirmed": True,
                        "native_status": "completed",
                        "delivery_complete": False,
                        "answers": [],
                        "reason": "upstream_incomplete",
                        "upstream_request_id": "req-inc-1",
                        "upstream_status": "incomplete",
                        "upstream_incomplete_reason": "max_output_tokens",
                        "partial_answers": ["截断前的部分金融数学推导草稿"],
                    },
                }
                study.dump(out / "result.json", result)
                study.dump(out / "resume-manifest.json", {"terminal_confirmed": True, "resume_eligible": True, "stop_reason": "task_incomplete", "historical_call_cache_complete": True})
                return result

            stdout = io.StringIO()
            with (patch.object(pilot, "B", root),
                  patch.object(pilot, "owned_guard", lambda g: None),
                  patch.object(pilot, "auto_guard", lambda: root / "guard"),
                  patch.object(pilot, "inspect_checkpoint", lambda p: {}),
                  patch.object(pilot, "verify_native_origin", lambda p: None),
                  patch.object(pilot, "previous", lambda h, i: prior_dir),
                  patch.object(pilot, "calendar_notice", lambda o, r: None),
                  patch.object(pilot, "reviewed_budget_source", side_effect=lambda h, i: Path(json.loads((h / "needs-review.json").read_text())["attempt"])),
                  patch.object(pilot.study, "run_from", side_effect=fake_run_from),
                  patch.object(sys, "argv", ["pilot.py", "--profile", "inc_max_out", "--cpu-fixture"]),
                  patch.object(sys, "stdin", io.StringIO("请输出超长金融数学推导\n/quit\n")),
                  patch.object(sys, "stdout", stdout)):
                pilot.main()

            self.assertEqual(len(calls), 1)
            out_text = stdout.getvalue()
            self.assertIn("max_output_tokens", out_text)
            self.assertIn("未交付且未推进 latest", out_text)
            # Fail-closed artifacts preserved: needs-review.json written, delivery_complete=False, advance_allowed=False, old latest.json untouched!
            self.assertTrue((home / "needs-review.json").is_file())
            nr = json.loads((home / "needs-review.json").read_text(encoding="utf-8"))
            self.assertFalse(nr["delivery_complete"])
            self.assertFalse(nr["advance_allowed"])
            self.assertEqual(nr["classification"], "task_incomplete")
            self.assertEqual(nr["stop_reason"], "task_incomplete")
            attempt_dir = Path(nr["attempt"])
            eo = json.loads((attempt_dir / "entry-outcome.json").read_text(encoding="utf-8"))
            self.assertFalse(eo["delivery_complete"])
            self.assertFalse(eo["advance_allowed"])
            self.assertEqual(eo["classification"], "task_incomplete")
            # Old latest.json MUST remain untouched (never advanced on truncated output)!
            self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), old_latest)

if __name__ == "__main__":
    unittest.main()

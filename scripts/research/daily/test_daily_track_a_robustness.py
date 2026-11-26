"""Track A robustness CPU regression tests (Layer 1 role='user', Layer 2 stop guard,
Compaction-slot decoupling C_compact <= 1, Layer 3 rollout quarantine vs STAGE continuation).
"""
from copy import deepcopy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import daily_adapter
from scripts.research import budget_policy
import daily_delivery_check
import entry_helpers
import pilot
import study
from research.check_checkpoint import inspect as inspect_checkpoint


def setUpModule():
    active = patch.object(daily_adapter, "ADAPTER", "bolt-74b")
    active.start()
    unittest.addModuleCleanup(active.stop)


class TrackACloseoutWireTests(unittest.TestCase):
    def test_layer1_closing_note_uses_outbound_user_role_and_layer2_stop(self):
        req = {
            "tools": [{"name": "read_section"}, {"name": "web_search"}],
            "tool_choice": "auto",
            "input": [{"type": "function_call_output", "call_id": "c1", "output": "ok"}],
        }
        before_tools = deepcopy(req["tools"])
        before_input = deepcopy(req["input"])

        slot = daily_delivery_check.reserve_answer(req, compact=False, last=True)
        self.assertEqual(slot, "budget_answer_reserved")
        self.assertEqual(req["tool_choice"], "none")
        self.assertEqual(req["tools"], before_tools)
        self.assertEqual(req["input"][:-1], before_input)

        tail = req["input"][-1]
        self.assertEqual(tail["type"], "message")
        self.assertEqual(tail["role"], "user")
        self.assertEqual(tail["content"], [{"type": "input_text", "text": daily_delivery_check.CLOSING_NOTE}])

        self.assertEqual(req["stop"], list(daily_adapter.TOOL_CALL_STOP_SEQUENCES))
        self.assertLessEqual(len(req["stop"]), 4)
        self.assertNotIn("<tool_call>", req["stop"])  # must not false-stop on <think> citing the tag

    def test_layer2_stop_not_attached_on_auto_or_compact(self):
        req_auto = {"tools": [{"name": "web_search"}], "tool_choice": "auto", "input": []}
        self.assertFalse(daily_delivery_check.attach_no_tool_stop(req_auto))
        self.assertNotIn("stop", req_auto)

        req_compact = {"tools": [], "tool_choice": "auto", "input": []}
        self.assertEqual(daily_delivery_check.reserve_answer(req_compact, compact=True, last=True),
                         "last_slot_native_compaction")
        self.assertNotIn("stop", req_compact)

    def test_layer2_stop_preserves_existing_stop_without_duplicates_up_to_4(self):
        req = {"tool_choice": "none", "stop": "END_MARKER", "input": []}
        self.assertTrue(daily_delivery_check.attach_no_tool_stop(req))
        self.assertEqual(req["stop"], ["END_MARKER", *daily_adapter.TOOL_CALL_STOP_SEQUENCES])
        # Idempotent re-attach
        self.assertTrue(daily_delivery_check.attach_no_tool_stop(req))
        self.assertEqual(len(req["stop"]), 3)


class TrackACompactionDecouplingTests(unittest.TestCase):
    def test_single_compaction_does_not_consume_work_slot_or_starve_stage(self):
        cfg = budget_policy.BudgetConfig(60, 600, 300, max_requests=3, max_compaction_requests=1)
        policy = budget_policy.BudgetPolicy(cfg)

        # Attempt 1: Native compaction (decoupled)
        d1 = policy.begin_request("provider-1", compact=True)
        self.assertTrue(d1.request_allowed)
        self.assertEqual(d1.reason, "compaction_request_admitted")
        self.assertEqual(d1.request_count, 0)

        # Attempts 2, 3, 4: full 3 ordinary requests (2 work + 1 STAGE synthesis)
        admitted_ordinary = []
        for idx, expected_count in ((2, 1), (3, 2), (4, 3)):
            d = policy.begin_request(f"provider-{idx}", compact=False)
            self.assertTrue(d.request_allowed)
            self.assertEqual(d.reason, "request_admitted")
            self.assertEqual(d.request_count, expected_count)
            admitted_ordinary.append((idx, d))

        # Attempt 5: hard cap enforced
        d5 = policy.begin_request("provider-5", compact=False)
        self.assertFalse(d5.request_allowed)
        self.assertEqual(d5.action, "stop")
        self.assertEqual(d5.reason, "request_limit")

        snap = policy.snapshot()
        self.assertEqual(snap["compaction_request_ids"], ["provider-1"])
        self.assertEqual(snap["request_ids"], ["provider-2", "provider-3", "provider-4"])

        # verify_request_limit accepts decoupled compaction cleanly
        events = [{"event": "request_admission", "attempt": 1, "compact": True, "decision": d1.to_dict()}]
        for idx, d in admitted_ordinary:
            events.append({"event": "request_admission", "attempt": idx, "compact": False, "decision": d.to_dict()})
        events.append({"event": "request_admission", "attempt": 5, "compact": False, "decision": d5.to_dict()})
        http = [{"event": "request_prepared", "request_id": f"w-{i}"} for i in range(1, 5)]
        entry_helpers.verify_request_limit(snap, events, http)

        # Tampered extra compaction beyond max_compaction_requests fails closed
        bad_snap = deepcopy(snap)
        bad_snap["compaction_request_ids"] = ["provider-1", "provider-5"]
        with self.assertRaises(ValueError):
            entry_helpers.verify_request_limit(bad_snap, events, http)

    def test_mid_turn_compaction_before_final_slot_preserves_stage_synthesis(self):
        cfg = budget_policy.BudgetConfig(60, 600, 300, max_requests=2, max_compaction_requests=1)
        policy = budget_policy.BudgetPolicy(cfg)
        d1 = policy.begin_request("provider-1", compact=False)
        self.assertEqual(d1.request_count, 1)
        # Mid-turn compaction right before slot 2: decoupled!
        dc = policy.begin_request("provider-2", compact=True)
        self.assertTrue(dc.request_allowed)
        self.assertEqual(dc.reason, "compaction_request_admitted")
        self.assertEqual(dc.request_count, 1)
        # Ordinary slot 2 still gets budget_answer_reserved
        d2 = policy.begin_request("provider-3", compact=False)
        self.assertEqual(d2.request_count, 2)
        req = {"tools": [{"name": "web_search"}], "tool_choice": "auto", "input": []}
        self.assertEqual(
            daily_delivery_check.reserve_answer(req, compact=False, last=(d2.request_count == cfg.max_requests)),
            "budget_answer_reserved",
        )

    def test_second_compaction_in_same_turn_is_bounded_by_max_requests(self):
        cfg = budget_policy.BudgetConfig(60, 600, 300, max_requests=2, max_compaction_requests=1)
        policy = budget_policy.BudgetPolicy(cfg)
        d1 = policy.begin_request("provider-1", compact=True)
        self.assertEqual(d1.reason, "compaction_request_admitted")
        self.assertEqual(d1.request_count, 0)
        # Second compaction falls back to ordinary request_ids cap
        d2 = policy.begin_request("provider-2", compact=True)
        self.assertEqual(d2.reason, "request_admitted")
        self.assertEqual(d2.request_count, 1)

    def test_hard_time_limit_verification_accepts_decoupled_compaction(self):
        clock = [0.0]
        cfg = budget_policy.BudgetConfig(60, 600, 300, max_requests=8, max_compaction_requests=1)
        policy = budget_policy.BudgetPolicy(cfg, clock=lambda: clock[0])
        events = []
        clock[0] = 10.0
        events.append({"event": "request_admission", "attempt": 1, "compact": True,
                       "decision": policy.begin_request("provider-1", compact=True).to_dict()})
        policy.note_progress("compaction_completed", "c-1", {"ok": True})
        clock[0] = 120.0
        events.append({"event": "request_admission", "attempt": 2, "compact": False,
                       "decision": policy.begin_request("provider-2", compact=False).to_dict()})
        policy.note_progress("output_delta", "p-2", {"n": 1})
        clock[0] = 605.0
        stop_dec = policy.evaluate().to_dict()
        events.append({"event": "wait_boundary", "decision": stop_dec})
        clock[0] = 605.5
        snap = policy.snapshot()
        http = [{"event": "request_prepared", "request_id": "w-1"},
                {"event": "request_prepared", "request_id": "w-2"}]
        entry_helpers.verify_hard_time_limit(snap, events, http)


class TrackARolloutQuarantineTests(unittest.TestCase):
    def _run_cpu_turn_custom(self, iso_root: Path, profile_home: Path, source, text: str, turn_name: str,
                             *, max_requests: int = 2, answer_text: str | None = None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import uuid

        import shutil
        src_tool = Path(__file__).resolve().parent / "actual-prior-tool-definition.json"
        dst_tool = iso_root / "actual-prior-tool-definition.json"
        if not dst_tool.exists():
            shutil.copyfile(src_tool, dst_tool)
        workspace = profile_home / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "index.md").write_text("# CPU fixture\nTrack A quarantine test.\n", encoding="utf-8")
        out = profile_home / "runs" / turn_name
        limits = dict(study.P["limits"])
        limits["provider_requests_per_turn"] = max_requests

        def custom_server():
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_POST(self):
                    q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    m = q["metadata"]
                    tag = uuid.uuid4().hex
                    events = [{"type": "response.created", "response": {"id": "cpu-" + tag}}]
                    if m["attempt"] == 1:
                        call_args = {"path": str(workspace / "index.md"), "section_index": 1}
                        events.append({"type": "response.output_item.done", "output_index": 0,
                                       "item": {"type": "function_call", "id": "item-" + tag, "call_id": "cpu-" + tag,
                                                "name": "read_section", "arguments": json.dumps(call_args)}})
                    else:
                        reply = answer_text if answer_text is not None else "CPU clean stage/final reply."
                        events.append({"type": "response.output_item.done", "output_index": 0,
                                       "item": {"type": "message", "role": "assistant", "id": "msg-" + tag,
                                                "status": "completed", "content": [{"type": "output_text", "text": reply}]}})
                    events.append({"type": "response.completed", "response": {
                        "id": "cpu-" + tag, "status": "completed", "incomplete_details": None,
                        "usage": {"input_tokens": 1000, "output_tokens": 20, "total_tokens": 1020}}})
                    raw = "".join("data: " + json.dumps(x, ensure_ascii=False) + "\n\n" for x in events).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 18437), Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            return srv

        with patch.object(study, "B", iso_root), \
             patch.object(study, "CPU", True), \
             patch.object(study, "CPU_RUN_NAME", "pilot-cpu-tracka"), \
             patch.object(study, "INPUT_ORIGIN", "cpu_fixture"), \
             patch.object(study, "PHASE", "human-input"), \
             patch.object(study, "ARM", "on"), \
             patch.dict(study.P, {"source_root": str(workspace), "limits": limits}):
            srv = custom_server()
            try:
                res = study.run_from(source, out, text, None)
            finally:
                srv.shutdown()
                srv.server_close()
        resume = json.loads((out / "resume-manifest.json").read_text(encoding="utf-8"))
        outcome = pilot.record_outcome(out, profile_home / "needs-review.json", res, resume)
        if outcome["advance_allowed"]:
            (profile_home / "latest.json").write_text(json.dumps({
                "checkpoint": str(out), "thread": res["thread"],
                "state_recoverable": True, "delivery_complete": True,
            }, ensure_ascii=False), encoding="utf-8")
            if (profile_home / "needs-review.json").exists():
                (profile_home / "needs-review.json").unlink()
        return out, res, outcome

    def test_text_only_quarantined_to_latest_and_subsequent_clean_turn_succeeds(self):
        raw_leak = "<tool_call><function=web_search><parameter=query>leak</parameter></function></tool_call>"
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp)
            home = iso / "cpu-profiles" / "quarantine_test"

            # Turn 1: Clean completed (max_requests=4 -> completes on attempt 2, no closeout)
            t1, r1, o1 = self._run_cpu_turn_custom(iso, home, None, "Turn 1 clean baseline.", "turn-01", max_requests=4)
            self.assertTrue(o1["advance_allowed"], o1)
            self.assertEqual(Path(json.loads((home / "latest.json").read_text())["checkpoint"]).resolve(), t1.resolve())

            # Turn 2: Hits final slot (max_requests=2) and leaks raw <tool_call> -> unexecuted_web_call_text
            t2, r2, o2 = self._run_cpu_turn_custom(
                iso, home, t1, "Turn 2 triggers literal tool call leak.", "turn-02",
                max_requests=2, answer_text=raw_leak,
            )
            self.assertEqual(r2.get("reason"), daily_delivery_check.REASON, r2)
            self.assertFalse(o2["advance_allowed"])
            self.assertTrue(o2["state_recoverable"])

            # Verify outbound wire had Layer 1 role='user' CLOSING_NOTE & Layer 2 stop guard,
            # while Native registered_user_entry stayed untouched (verified by verify_input_bindings!).
            req2 = json.loads((t2 / "actual-projected-request-2.json").read_text(encoding="utf-8"))
            self.assertEqual(req2["input"][-1]["role"], "user")
            self.assertEqual(req2["input"][-1]["content"], [{"type": "input_text", "text": daily_delivery_check.CLOSING_NOTE}])
            self.assertEqual(req2["stop"], list(daily_adapter.TOOL_CALL_STOP_SEQUENCES))
            after2 = json.loads((t2 / "after-state.json").read_text(encoding="utf-8"))["snapshot"]
            inputs2 = after2["workflow_continuity"]["request_continuity"]["inputs"]
            self.assertTrue(all(x["metadata"]["text"] != daily_delivery_check.CLOSING_NOTE for x in inputs2))

            # Layer 3: reviewed_budget_source MUST quarantine t2 and re-bind back to clean t1 (latest.json)!
            recovered = entry_helpers.reviewed_budget_source(home, inspect_checkpoint)
            self.assertEqual(recovered.resolve(), t1.resolve())
            self.assertTrue(t2.is_dir())  # negative record retained permanently

            # Turn 3: Continues from clean t1 (NOT polluted t2) and completes cleanly!
            t3, r3, o3 = self._run_cpu_turn_custom(iso, home, recovered, "Turn 3 clean continuation.", "turn-03", max_requests=4)
            self.assertTrue(o3["advance_allowed"], o3)
            self.assertEqual(Path(json.loads((t3 / "restore-proof.json").read_text())["source"]).resolve(), t1.resolve())
            self.assertFalse((home / "needs-review.json").exists())

            # Turn 4 pre-check: previous() MUST accept t3 cleanly despite quarantined negative t2 in runs/!
            prev = entry_helpers.previous(home, inspect_checkpoint)
            self.assertEqual(prev.resolve(), t3.resolve())

            # Any genuinely unaccounted stray directory in runs/ MUST still fail closed!
            (home / "runs" / "turn-99-stray").mkdir()
            with self.assertRaisesRegex(ValueError, "Unaccounted"):
                entry_helpers.previous(home, inspect_checkpoint)

    def test_text_only_without_latest_fails_closed_no_silent_fallback(self):
        raw_leak = "<tool_call><function=web_search><parameter=query>leak</parameter></function></tool_call>"
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp)
            home = iso / "cpu-profiles" / "quarantine_no_latest"
            t1, r1, o1 = self._run_cpu_turn_custom(
                iso, home, None, "Turn 1 fails with literal tool call.", "turn-01",
                max_requests=2, answer_text=raw_leak,
            )
            self.assertEqual(r1.get("reason"), daily_delivery_check.REASON)
            self.assertFalse((home / "latest.json").exists())
            with self.assertRaisesRegex(ValueError, "Quarantined unexecuted_web_call_text"):
                entry_helpers.reviewed_budget_source(home, inspect_checkpoint)

    def test_stage_answer_continuation_remains_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp)
            home = iso / "cpu-profiles" / "stage_allowed"
            t1, r1, o1 = self._run_cpu_turn_custom(
                iso, home, None, "Turn 1 clean stage synthesis.", "turn-01",
                max_requests=2, answer_text="已核实本地目录，其余部分待下一轮继续。",
            )
            self.assertEqual(r1.get("reason"), daily_delivery_check.STAGE)
            recovered = entry_helpers.reviewed_budget_source(home, inspect_checkpoint)
            self.assertEqual(recovered.resolve(), t1.resolve())

    def test_real_daily_cont_v4_quarantines_fail_closed_readonly(self):
        v4 = study.B / "real-user" / "daily_cont_v4"
        if not v4.is_dir():
            self.skipTest("daily_cont_v4 not present")
        with self.assertRaises(ValueError) as ctx:
            entry_helpers.reviewed_budget_source(v4, inspect_checkpoint)
        msg = str(ctx.exception)
        self.assertIn("Quarantined unexecuted_web_call_text", msg)
        self.assertIn("turn-20261125T091101-ad6cc2ed", msg)



class TrackAFix123RegressionTests(unittest.TestCase):
    def _mk_eof_fetch(self, cid, *, start_char=3300, url="https://www.cboe.com/tradable-products/vix/term-structure/",
                      src_eid="WEB-LIVE-EOF-1", has_more=False, text="Cboe disclaimer tail."):
        import hashlib
        params = {
            "threadId": "th-eof", "turnId": "tu-eof", "callId": cid, "tool": "web_fetch",
            "arguments": {"url": url, "source_event_id": src_eid, "start_char": start_char, "max_chars": 3000},
        }
        reply = {
            "ok": True, "tool": "web_fetch", "status": "success",
            "message": ("End of saved extracted text; not a guarantee of full-page coverage or semantic support."
                        if not has_more else "Partial extracted text only."),
            "identity": {"thread_id": "th-eof", "turn_id": "tu-eof", "call_id": cid},
            "data": {
                "url": url, "access_event_id": src_eid, "execution_status": "success",
                "execution_succeeded": True,
                "source_excerpt": {
                    "source_event_id": src_eid, "scope": "extracted_snapshot_segment_not_full_page",
                    "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "start_char": start_char, "end_char": 4378, "extracted_text_chars": 4378,
                    "has_more": has_more, "next_start_char": None if not has_more else start_char + 3000,
                },
            },
        }
        result = {"success": True, "contentItems": [{"type": "inputText", "text": json.dumps(reply, ensure_ascii=False)}]}
        item = {"type": "function_call_output", "call_id": cid, "output": json.dumps(reply, ensure_ascii=False)}
        return params, result, item

    def test_fix1_eof_fetch_basis_marks_exhausted_and_repeat_warns_then_forces_stage_closeout(self):
        from daily_web_basis import WebEvidenceBasis
        from web_repeat_budget import RepeatedWebFailure

        basis = WebEvidenceBasis()
        rep = RepeatedWebFailure()
        emitted = {}
        items = []

        # 1st EOF fetch (Req #2 start_char=3300): valid excerpt, marks snapshot exhausted, no repeat warning yet
        p1, r1, it1 = self._mk_eof_fetch("c1", start_char=3300)
        emitted["c1"] = "web_fetch"
        rep.proposed("req-2", "c1", "web_fetch")
        rep.observe(p1, r1)
        basis.observe(p1, r1)
        items.append(it1)

        # Intervening unrelated non-EOF Wharton fetch (Req #3) must NOT erase Cboe EOF memory!
        pw, rw, itw = self._mk_eof_fetch("cw", start_char=3000, url="https://wharton.test/ai",
                                         src_eid="WEB-LIVE-WHARTON", has_more=True, text="Wharton body chunk.")
        emitted["cw"] = "web_fetch"
        rep.proposed("req-3", "cw", "web_fetch")
        rep.observe(pw, rw)
        basis.observe(pw, rw)
        items.append(itw)

        q_after1 = {"tools": [{"name": "web_fetch"}, {"name": "web_search"}], "tool_choice": "auto", "input": list(items)}
        seen1 = basis.project(q_after1, emitted, last_request=False, closing=False)
        self.assertEqual(seen1["c1"], "excerpts")
        self.assertEqual(seen1["cw"], "excerpts")
        basis_txt1 = q_after1["input"][-1]["content"][0]["text"]
        self.assertIn("已读至正文末尾", basis_txt1)
        self.assertIn("WEB-LIVE-EOF-1", basis_txt1)
        self.assertIsNone(rep.project(q_after1, last_request=False))

        # 2nd EOF fetch on same exhausted snapshot (Req #6 start_char=3600): NOT credited as new excerpt; warns!
        p2, r2, it2 = self._mk_eof_fetch("c2", start_char=3600)
        emitted["c2"] = "web_fetch"
        rep.proposed("req-6", "c2", "web_fetch")
        rep.observe(p2, r2)
        basis.observe(p2, r2)
        items.append(it2)

        q_after2 = {"tools": [{"name": "web_fetch"}, {"name": "web_search"}], "tool_choice": "auto", "input": list(items)}
        seen2 = basis.project(q_after2, emitted, last_request=False, closing=False)
        self.assertEqual(seen2["c2"], "other")  # NOT credited as a new excerpt!
        self.assertIn("含正文片段的取页 2 次", q_after2["input"][-1]["content"][0]["text"])  # c1 + cw only
        ev2 = rep.project(q_after2, last_request=False)
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2["failure_kind"], "exhausted_eof_fetch")
        self.assertFalse(ev2["final_answer_requested"])
        self.assertEqual(q_after2["tool_choice"], "auto")
        self.assertIn("停止对该快照继续翻页", q_after2["input"][-1]["content"][0]["text"])

        # 3rd EOF fetch on same exhausted snapshot (Req #7 start_char=3900): forces early STAGE closeout!
        p3, r3, it3 = self._mk_eof_fetch("c3", start_char=3900)
        emitted["c3"] = "web_fetch"
        rep.proposed("req-7", "c3", "web_fetch")
        rep.observe(p3, r3)
        basis.observe(p3, r3)
        items.append(it3)

        q_after3 = {"tools": [{"name": "web_fetch"}, {"name": "web_search"}], "tool_choice": "auto", "input": list(items)}
        self.assertTrue(rep.will_force_final(q_after3, last_request=False))
        ev3 = rep.project(q_after3, last_request=False)
        self.assertEqual(ev3["failure_kind"], "exhausted_eof_fetch")
        self.assertTrue(ev3["final_answer_requested"])
        # Unified with reserve_answer -> role='user' CLOSING_NOTE + TOOL_CALL_STOP_SEQUENCES
        slot = daily_delivery_check.reserve_answer(q_after3, compact=False, last=True)
        self.assertEqual(slot, "budget_answer_reserved")
        self.assertEqual(q_after3["tool_choice"], "none")
        self.assertEqual(q_after3["input"][-1]["role"], "user")
        self.assertEqual(q_after3["input"][-1]["content"], [{"type": "input_text", "text": daily_delivery_check.CLOSING_NOTE}])
        self.assertEqual(q_after3["stop"], list(daily_adapter.TOOL_CALL_STOP_SEQUENCES))

    def test_fix2_closeout_status_line_emitted_on_budget_answer_reserved(self):
        # Verify real CPU turn hitting max_requests=2 emits the closeout progress line to stdout.
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp)
            home = iso / "cpu-profiles" / "fix2_status"
            runner = TrackARolloutQuarantineTests()
            with patch.object(sys, "stdout", stdout):
                out, res, _ = runner._run_cpu_turn_custom(
                    iso, home, None, "Turn hits closeout.", "turn-01",
                    max_requests=2, answer_text="阶段答复完成。",
                )
            self.assertEqual(res.get("reason"), daily_delivery_check.STAGE)
            self.assertIn("[UAEA Host] 本轮进入收尾阶段（第 2 次请求，已关闭工具调用），正在生成阶段答复...", stdout.getvalue())

    def test_fix3_clean_external_interrupt_resumes_and_tampered_or_tool_call_fails_closed(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "prof"
            runs = home / "runs"
            node = runs / "turn-01"
            node.mkdir(parents=True)
            thread = "th-int"
            turn_id = "tu-int"
            user_text = "继续研究"
            (node / "input.json").write_text(json.dumps({"text": user_text}), encoding="utf-8")
            (node / "restore-proof.json").write_text(json.dumps({"fresh": True, "source": None, "thread": thread}), encoding="utf-8")
            reason = "Operator interrupted the active turn"
            res_obj = {"thread": thread, "terminal": "interrupted", "classification": "external_interrupt", "reason": reason, "answers": []}
            outcome_obj = {"state_recoverable": True, "delivery_complete": False, "advance_allowed": False,
                           "classification": "external_interrupt", "stop_reason": reason}
            manifest_obj = {"terminal_confirmed": True, "resume_eligible": True, "thread": thread,
                            "historical_call_cache_complete": True, "stop_reason": reason}
            (node / "result.json").write_text(json.dumps(res_obj), encoding="utf-8")
            (node / "entry-outcome.json").write_text(json.dumps(outcome_obj), encoding="utf-8")
            (node / "resume-manifest.json").write_text(json.dumps(manifest_obj), encoding="utf-8")
            (home / "needs-review.json").write_text(json.dumps({"attempt": str(node), **outcome_obj}), encoding="utf-8")
            (node / "budget-policy-final.json").write_text(json.dumps({
                "config": {"soft_seconds": 300, "hard_seconds": 3600, "no_progress_seconds": 300,
                           "max_requests": 8, "max_compaction_requests": 1},
                "request_ids": ["provider-2"], "compaction_request_ids": ["provider-1"],
                "terminal": None, "first_terminal": None,
            }), encoding="utf-8")
            (node / "budget-events.jsonl").write_text(
                json.dumps({"event": "interrupt_existing_turn", "reason": reason, "pending": {"turn_id": turn_id}}) + "\n",
                encoding="utf-8",
            )
            (node / "model-http-audit.jsonl").write_text(
                json.dumps({"event": "request_prepared", "request_id": "w-1"}) + "\n"
                + json.dumps({"event": "request_prepared", "request_id": "w-2"}) + "\n",
                encoding="utf-8",
            )
            import hashlib
            raw_hash = hashlib.sha256(user_text.encode()).hexdigest()
            (node / "after-state.json").write_text(json.dumps({
                "snapshot": {"workflow_continuity": {"request_continuity": {"inputs": [{
                    "object_id": "input:1",
                    "metadata": {
                        "input_id": "input:1", "text": user_text, "raw_text_sha256": raw_hash,
                        "host_input_origin": {"channel": "registered_user_entry", "input_id": "input:1", "raw_text_sha256": raw_hash},
                        "provenance": {"item_id": "um-1", "input_id": "input:1", "thread_id": thread, "turn_id": turn_id},
                    },
                }]}}}
            }), encoding="utf-8")
            base_events = [
                {"message": {"method": "item/completed", "params": {
                    "threadId": thread, "turnId": turn_id,
                    "item": {"id": "um-1", "type": "userMessage", "content": [{"type": "text", "text": user_text}]},
                }}},
                {"message": {"method": "item/completed", "params": {
                    "threadId": thread, "turnId": turn_id,
                    "item": {"id": "am-1", "type": "agentMessage", "text": "干净的中间说明文字。"},
                }}},
                {"message": {"method": "turn/completed", "params": {
                    "threadId": thread, "turn": {"id": turn_id, "status": "interrupted"},
                }}},
            ]
            (node / "app-server-events.jsonl").write_text("\n".join(json.dumps(e) for e in base_events) + "\n", encoding="utf-8")

            with patch.object(entry_helpers, "verify_native_origin", lambda n: None):
                # 1. Clean external_interrupt is admitted!
                got = entry_helpers.reviewed_budget_source(home, lambda n: {"thread": thread})
                self.assertEqual(got.resolve(), node.resolve())

                # 2. Unsealed/unrecoverable interrupt fails closed!
                bad_m = dict(manifest_obj, resume_eligible=False)
                (node / "resume-manifest.json").write_text(json.dumps(bad_m), encoding="utf-8")
                with self.assertRaises(ValueError):
                    entry_helpers.reviewed_budget_source(home, lambda n: {"thread": thread})
                (node / "resume-manifest.json").write_text(json.dumps(manifest_obj), encoding="utf-8")

                # 3. Interrupted turn containing a committed raw <tool_call> assistant tail MUST fail closed!
                poisoned = list(base_events)
                poisoned[1] = {"message": {"method": "item/completed", "params": {
                    "threadId": thread, "turnId": turn_id,
                    "item": {"id": "am-1", "type": "agentMessage",
                             "text": "<tool_call><function=web_search><parameter=query>x</parameter></function></tool_call>"},
                }}}
                (node / "app-server-events.jsonl").write_text("\n".join(json.dumps(e) for e in poisoned) + "\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "quarantined"):
                    entry_helpers.reviewed_budget_source(home, lambda n: {"thread": thread})

    def test_fix3_real_daily_cont_v5_t1_t8_t9_readonly(self):
        v5 = study.B / "real-user" / "daily_cont_v5"
        if not v5.is_dir():
            self.skipTest("daily_cont_v5 not present")
        # T8 (152503) is a verified clean branchable checkpoint and NOT an action preamble
        t8 = v5 / "runs" / "turn-20261125T152503-c9d9fb3b"
        if t8.is_dir():
            origin = entry_helpers.verify_branch_source(t8, inspect_checkpoint)
            self.assertEqual(origin["thread"], "01a1f780-02fe-7502-88f9-ca762234454f")
            t8_ans = json.loads((t8 / "result.json").read_text(encoding="utf-8"))["answers"][0]
            self.assertIsNone(daily_delivery_check.unexecuted_action_preamble(t8_ans))
        # T9 (152856) is the real 59-char premature-EOS stub -> classified_delivery MUST flag PREAMBLE!
        t9 = v5 / "runs" / "turn-20261125T152856-9b8e9c34"
        if t9.is_dir():
            t9_res = json.loads((t9 / "result.json").read_text(encoding="utf-8"))
            dv = deepcopy(t9_res["delivery_validation"])
            classified = daily_delivery_check.classified_delivery(t9, dv, t9_res["provider_requests"])
            self.assertFalse(classified["delivery_complete"])
            self.assertEqual(classified["reason"], daily_delivery_check.PREAMBLE)
            self.assertEqual(classified["answers"], [])
            self.assertEqual(len(classified["partial_answers"]), 1)


class Contract123WebStabilityTests(unittest.TestCase):
    def test_contract1_preamble_detection_and_non_false_positive(self):
        # Real observed stubs (T3R3, T4R1, T9R3 + </think> residue + trailing colon)
        stubs = [
            "基于已有框架，我将对AI生产力红利分配做更深入的研究。先尝试重新搜集具体数据。",
            "基于已有的框架和数据，我将对AI生产力红利分配做更深入的独立研究。先尝试搜集补充数据。",
            "我已从联网搜索获取到两个关键来源的内容。让我继续读取这两个页面的剩余部分，以获取更多宏观经济学家和政府官员的具体观点。",
            "内部思考尾巴。</think>让我继续搜索更多宏观数据。",
            "下面我将搜索美联储与斯坦福的最新观点：",
        ]
        for s in stubs:
            self.assertIsNotNone(daily_delivery_check.unexecuted_action_preamble(s), s)

        # Legitimate short/normal prose & structured answers MUST NOT trigger
        ok_texts = [
            "明白了。当我需要新的数据搜索时，我会先告知您。",
            "CPU protocol only; not cognitive evidence.",
            "已核实：当前没有新数据，等待您开启联网权限后继续。",
            "## 结论\n- 让我继续说明：目前数据已足够。",
            "基于已有数据，当前结论如下：\n1. 劳动份额下降；\n2. 企业利润扩张。",
            "这是一段超过二百四十字符的完整分析内容。" + "补充实证细节与推演。" * 25 + "让我继续读取。",
        ]
        for s in ok_texts:
            self.assertIsNone(daily_delivery_check.unexecuted_action_preamble(s), s)

    def test_contract1_preamble_quarantined_to_latest_and_clean_next_turn(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "prof"
            runs = home / "runs"
            t1 = runs / "turn-01"
            t2 = runs / "turn-02"
            t1.mkdir(parents=True)
            t2.mkdir(parents=True)
            thread = "th-pre"

            # Minimal verified completed T1 pointed to by latest.json
            (t1 / "restore-proof.json").write_text(json.dumps({"fresh": True, "source": None, "thread": thread}), encoding="utf-8")
            (t1 / "result.json").write_text(json.dumps({"thread": thread, "turn": "tu-1", "terminal": "completed", "classification": "completed", "answers": ["完整回答。"]}), encoding="utf-8")
            (home / "latest.json").write_text(json.dumps({"checkpoint": str(t1), "thread": thread, "state_recoverable": True, "delivery_complete": True}), encoding="utf-8")

            # T2: premature-EOS preamble on attempt 1 (< max_requests=8) with web_search exposed and SSE_CALLS=0
            user_text = "继续查宏观看法"
            stub_text = "我已从联网搜索获取到两个关键来源的内容。让我继续读取这两个页面的剩余部分。"
            rid = "rid-pre-1"
            (t2 / "input.json").write_text(json.dumps({"text": user_text}), encoding="utf-8")
            (t2 / "restore-proof.json").write_text(json.dumps({"fresh": False, "source": str(t1), "thread": thread}), encoding="utf-8")
            req1 = {"tools": [{"name": "web_search"}, {"name": "web_fetch"}], "tool_choice": "auto", "input": []}
            (t2 / "actual-projected-request-1.json").write_text(json.dumps(req1, ensure_ascii=False), encoding="utf-8")
            (t2 / "budget-policy-final.json").write_text(json.dumps({"config": {"max_requests": 8, "max_compaction_requests": 1}}), encoding="utf-8")
            (t2 / "budget-events.jsonl").write_text(
                json.dumps({"event": "request_admission", "attempt": 1, "compact": False, "decision": {"request_count": 1}}) + "\n",
                encoding="utf-8",
            )
            sse_dir = t2 / "streams" / rid
            sse_dir.mkdir(parents=True)
            sse_events = [
                {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant", "id": "m1", "status": "completed", "content": [{"type": "output_text", "text": stub_text}]}},
                {"type": "response.completed", "response": {"id": rid, "status": "completed", "incomplete_details": None}},
            ]
            (sse_dir / "upstream.sse").write_text("".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in sse_events), encoding="utf-8")
            raw_hash = hashlib.sha256(user_text.encode()).hexdigest()
            (t2 / "after-state.json").write_text(json.dumps({
                "snapshot": {"workflow_continuity": {"request_continuity": {"inputs": [{
                    "object_id": "input:2",
                    "metadata": {
                        "input_id": "input:2", "text": user_text, "raw_text_sha256": raw_hash,
                        "host_input_origin": {"channel": "registered_user_entry", "input_id": "input:2", "raw_text_sha256": raw_hash},
                        "provenance": {"item_id": "um-2", "input_id": "input:2", "thread_id": thread, "turn_id": "tu-2"},
                    },
                }]}}}
            }), encoding="utf-8")
            native_evs = [
                {"message": {"method": "item/completed", "params": {"threadId": thread, "turnId": "tu-2", "item": {"id": "um-2", "type": "userMessage", "content": [{"type": "text", "text": user_text}]}}}},
                {"message": {"method": "item/completed", "params": {"threadId": thread, "turnId": "tu-2", "item": {"id": "m1", "type": "agentMessage", "text": stub_text}}}},
                {"message": {"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": "tu-2", "status": "completed"}}}},
            ]
            (t2 / "app-server-events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in native_evs) + "\n", encoding="utf-8")
            from research.continuity_checks import checked_delivery
            from upstream_delivery import UpstreamDelivery
            nat = checked_delivery([e["message"] for e in native_evs], thread, "tu-2")
            up = UpstreamDelivery()
            for e in sse_events:
                up.observe(rid, e)
            dv = daily_delivery_check.classified_delivery(t2, up.classify(nat, rid), 1, max_requests=8, turn_id="tu-2")
            self.assertFalse(dv["delivery_complete"])
            self.assertEqual(dv["reason"], daily_delivery_check.PREAMBLE)
            res2 = {"thread": thread, "turn": "tu-2", "terminal": "completed", "classification": "task_incomplete",
                    "reason": daily_delivery_check.PREAMBLE, "answers": [], "delivery_validation": dv}
            (t2 / "result.json").write_text(json.dumps(res2, ensure_ascii=False), encoding="utf-8")
            rem2 = {"terminal_confirmed": True, "resume_eligible": True, "thread": thread,
                    "historical_call_cache_complete": True, "stop_reason": "task_incomplete"}
            (t2 / "resume-manifest.json").write_text(json.dumps(rem2), encoding="utf-8")
            outcome = pilot.record_outcome(t2, home / "needs-review.json", res2, rem2)
            self.assertFalse(outcome["advance_allowed"])
            marker = json.loads((home / "needs-review.json").read_text(encoding="utf-8"))
            self.assertTrue(marker["quarantined_to_latest"])

            def fake_inspect(p):
                if Path(p).resolve() == t1.resolve():
                    return {"thread": thread, "classification": "completed", "complete_response_recorded": True, "upstream_status": "completed"}
                return {"thread": thread, "classification": "task_incomplete", "complete_response_recorded": True, "upstream_status": "completed"}

            with patch.object(entry_helpers, "verify_native_origin", lambda n: None):
                rewound = entry_helpers.reviewed_budget_source(home, fake_inspect)
                self.assertEqual(rewound.resolve(), t1.resolve())
                # After clean T3 advances latest.json, previous() accepts quarantined T2 side-branch
                t3 = runs / "turn-03"
                t3.mkdir()
                (t3 / "restore-proof.json").write_text(json.dumps({"fresh": False, "source": str(t1), "thread": thread}), encoding="utf-8")
                (home / "latest.json").write_text(json.dumps({"checkpoint": str(t3), "thread": thread, "state_recoverable": True, "delivery_complete": True}), encoding="utf-8")
                prev = entry_helpers.previous(home, lambda p: {"thread": thread, "classification": "completed", "complete_response_recorded": True, "upstream_status": "completed"})
                self.assertEqual(prev.resolve(), t3.resolve())

    def test_contract2_outbound_user_role_web_fetch_window_and_retained_request_count(self):
        import hashlib
        from daily_web import current_web_notice, DailyToolRegistry, WEB_NOTICE_HEADER
        from daily_web_basis import WebEvidenceBasis

        # 2.1: Outbound work-phase guidance uses role='user' + explicit header
        schema = {"type": "object", "properties": {"provider": {"enum": ["google"]}, "allow_fallback": {"type": "boolean"}}, "required": ["query"]}
        spec = {"name": "web_search", "inputSchema": schema, "description": "search"}
        q = {"tools": [{"name": "web_search", "parameters": schema, "description": "search"}], "input": []}
        current_web_notice(q, [spec])
        self.assertEqual(q["input"][-1]["role"], "user")
        self.assertTrue(q["input"][-1]["content"][0]["text"].startswith(WEB_NOTICE_HEADER))

        # WebEvidenceBasis also emits role='user' + header
        basis = WebEvidenceBasis()
        p = {"threadId": "t", "turnId": "u", "callId": "c1", "tool": "web_search", "arguments": {"query": "test"}}
        rep = {"ok": True, "tool": "web_search", "identity": {"thread_id": "t", "turn_id": "u", "call_id": "c1"},
               "data": {"citable_results": [{"citation_scope": "search_result_only", "snippet": "ok"}]}}
        res = {"success": True, "contentItems": [{"type": "inputText", "text": json.dumps(rep)}]}
        basis.observe(p, res)
        qb = {"input": [{"type": "function_call_output", "call_id": "c1", "output": json.dumps(rep)}]}
        basis.project(qb, {"c1": "web_search"})
        self.assertEqual(qb["input"][-1]["role"], "user")
        self.assertTrue(qb["input"][-1]["content"][0]["text"].startswith(WEB_NOTICE_HEADER))

        # 2.2: DailyToolRegistry web_fetch absorbs 3,147-char micro-tail in 1 hop AND de-imperativizes has_more=True
        from types import SimpleNamespace
        from runtime.tools import ToolRegistry
        body_3147 = "A" * 3000 + "B" * 147
        body_10457 = "C" * 10457

        def fake_super_exec(self_reg, tool_name, arguments, objective):
            url = arguments["url"]
            body = body_3147 if "fed" in url else body_10457
            s = arguments.get("start_char", 0)
            m = arguments.get("max_chars", 3000)
            seg = body[s:s + m]
            e = s + len(seg)
            hm = e < len(body)
            return SimpleNamespace(
                ok=True,
                tool="web_fetch",
                status="success",
                message="Partial extracted text only. More saved text is available: call web_fetch...",
                data={
                    "url": url,
                    "access_event_id": "EV-1",
                    "projection_metrics": {"projected_chars": len(seg), "per_source_chars": m, "total_chars": m},
                    "source_excerpt": {
                        "source_event_id": "EV-1",
                        "text": seg,
                        "text_sha256": hashlib.sha256(seg.encode()).hexdigest(),
                        "start_char": s,
                        "end_char": e,
                        "extracted_text_chars": len(body),
                        "has_more": hm,
                        "next_start_char": e if hm else None,
                    },
                },
            )

        reg = DailyToolRegistry.__new__(DailyToolRegistry)
        reg.fetch_targets = None
        reg.web_adapter = None
        with patch.object(ToolRegistry, "execute", fake_super_exec):
            # 3,147-char Fed page with max_chars=3000 absorbs 147-char micro-tail -> 1 hop, has_more=False!
            r_fed = reg.execute("web_fetch", {"url": "https://fed.gov/p", "max_chars": 3000}, "obj")
            ex_fed = r_fed.data["source_excerpt"]
            self.assertFalse(ex_fed["has_more"])
            self.assertIsNone(ex_fed["next_start_char"])
            self.assertEqual(ex_fed["end_char"], 3147)
            self.assertEqual(ex_fed["text"], body_3147)
            self.assertEqual(ex_fed["text_sha256"], hashlib.sha256(body_3147.encode()).hexdigest())
            self.assertTrue(r_fed.message.startswith("End of saved extracted text"))

            # 10,457-char Stanford page with default window returns 5,000 chars & de-imperativized has_more=True wording!
            r_siepr = reg.execute("web_fetch", {"url": "https://siepr.stanford.edu/p"}, "obj")
            ex_s = r_siepr.data["source_excerpt"]
            self.assertTrue(ex_s["has_more"])
            self.assertEqual(ex_s["end_char"], 5000)
            self.assertEqual(ex_s["next_start_char"], 5000)
            self.assertEqual(ex_s["text_sha256"], hashlib.sha256(ex_s["text"].encode()).hexdigest())
            self.assertIn("Showing 0..5000 of 10457 chars (next_start_char=5000)", r_siepr.message)
            self.assertIn("Do NOT fetch further slices", r_siepr.message)
            self.assertNotIn("More saved text is available: call web_fetch", r_siepr.message)

        # 2.3: compact_wire_tool_receipts strips 64-UUID retained_request_ids -> retained_request_count on wire only
        host_payload = {
            "ok": True, "tool": "web_search",
            "data": {"execution_decision": {"allowed": True, "retained_request_ids": [f"input:{i}" for i in range(64)]}},
        }
        q_wire = {"input": [{"type": "function_call_output", "call_id": "c1", "output": json.dumps(host_payload)}]}
        study.compact_wire_tool_receipts(q_wire)
        out_ed = json.loads(q_wire["input"][0]["output"])["data"]["execution_decision"]
        self.assertNotIn("retained_request_ids", out_ed)
        self.assertEqual(out_ed["retained_request_count"], 64)
        self.assertEqual(len(host_payload["data"]["execution_decision"]["retained_request_ids"]), 64)

    def test_contract3_tls_retry_and_external_web_outage_pause(self):
        import sqlite3
        from daily_web import DailyWebAdapter
        from phase2.web_adapter import WebAccessResult, WebAdapter, WebSearchConstraints

        # 3.1: 1-hop retry on stage='open' SSLEOFError, NO retry on HTTP 403
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE web_access_events (access_event_id TEXT PRIMARY KEY, metadata_json TEXT)")
        sleeps = []
        calls = []

        def fake_search_tls(self_ad, c, q, *, max_results=5, constraints=None):
            idx = len(calls) + 1
            calls.append(idx)
            ev_id = f"EV-TLS-{idx}"
            if idx == 1:
                meta = {"execution_status": "network_failure", "network_diagnostics": {"error_kind": "ssl_error", "cause_type": "SSLEOFError", "network_error_stage": "open"}}
                c.execute("INSERT INTO web_access_events VALUES (?, ?)", (ev_id, json.dumps(meta)))
                return WebAccessResult(ev_id, "https://google.com", "failed", None, "", "fail", related_access_event_ids=(ev_id,))
            meta = {"execution_status": "success", "network_diagnostics": {}}
            c.execute("INSERT INTO web_access_events VALUES (?, ?)", (ev_id, json.dumps(meta)))
            return WebAccessResult(ev_id, "https://google.com", "fetched", 200, "", "ok", related_access_event_ids=(ev_id,))

        ad = DailyWebAdapter(provider="google", snapshot_root=Path("/tmp"), retry_backoff_seconds=1.0, retry_sleep=sleeps.append)
        cons = WebSearchConstraints(provider="google", allow_fallback=False, allow_fallback_specified=True)
        with patch.object(WebAdapter, "search", fake_search_tls):
            r = ad.search(conn, "AI labor", constraints=cons)
        self.assertEqual(r.status, "fetched")
        self.assertEqual(calls, [1, 2])
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(ad.retry_count_for("EV-TLS-2"), 1)
        stored_meta = json.loads(conn.execute("SELECT metadata_json FROM web_access_events WHERE access_event_id = 'EV-TLS-2'").fetchone()[0])
        self.assertEqual(stored_meta["network_diagnostics"]["transport_retry_count"], 1)

        # HTTP 403 must NOT retry
        calls.clear(); sleeps.clear()
        def fake_search_403(self_ad, c, q, *, max_results=5, constraints=None):
            calls.append(1)
            ev_id = "EV-403"
            meta = {"execution_status": "http_failure", "network_diagnostics": {"network_error_stage": "open"}}
            c.execute("INSERT INTO web_access_events VALUES (?, ?)", (ev_id, json.dumps(meta)))
            return WebAccessResult(ev_id, "https://google.com", "failed", 403, "", "403", related_access_event_ids=(ev_id,))

        with patch.object(WebAdapter, "search", fake_search_403):
            r403 = ad.search(conn, "AI labor", constraints=cons)
        self.assertEqual(r403.status, "failed")
        self.assertEqual(calls, [1])
        self.assertEqual(sleeps, [])
        self.assertEqual(ad.retry_count_for("EV-403"), 0)
        conn.close()

        # 3.2: external_web_outage detector + pilot pause notice + latest.json untouched + quarantine rewind
        outage_receipt = {
            "params": {"tool": "web_search", "arguments": {"provider": "google", "allow_fallback": False, "query": "x"}},
            "result": {"success": False, "contentItems": [{"type": "inputText", "text": json.dumps({
                "ok": False, "tool": "web_search", "status": "network_failure",
                "data": {"execution_status": "network_failure", "reason": "network_error",
                         "transport_failure": {"error_kind": "ssl_error", "cause_type": "SSLEOFError", "network_error_stage": "open"},
                         "requested_constraints": {"provider": "google", "allow_fallback": False}},
            })}]},
        }
        self.assertTrue(daily_delivery_check.is_external_web_outage([outage_receipt]))
        # Mixed with a usable receipt -> NOT an outage!
        ok_fetch = {
            "params": {"tool": "web_fetch", "arguments": {"url": "https://fed.gov"}},
            "result": {"success": True, "contentItems": [{"type": "inputText", "text": json.dumps({
                "ok": True, "tool": "web_fetch", "data": {"source_excerpt": {"text": "Fed paper"}},
            })}]},
        }
        self.assertFalse(daily_delivery_check.is_external_web_outage([outage_receipt, ok_fetch]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "prof"
            runs = home / "runs"
            t1 = runs / "turn-01"
            t2 = runs / "turn-02"
            t1.mkdir(parents=True)
            t2.mkdir(parents=True)
            thread = "th-outage"
            user_text = "查一下最新观点"
            (t1 / "restore-proof.json").write_text(json.dumps({"fresh": True, "source": None, "thread": thread}), encoding="utf-8")
            (t1 / "result.json").write_text(json.dumps({"thread": thread, "turn": "tu-1", "terminal": "completed", "classification": "completed", "answers": ["旧完整答复"]}), encoding="utf-8")
            latest_payload = {"checkpoint": str(t1), "thread": thread, "state_recoverable": True, "delivery_complete": True}
            (home / "latest.json").write_text(json.dumps(latest_payload), encoding="utf-8")

            import hashlib
            raw_hash = hashlib.sha256(user_text.encode()).hexdigest()
            (t2 / "input.json").write_text(json.dumps({"text": user_text}), encoding="utf-8")
            (t2 / "restore-proof.json").write_text(json.dumps({"fresh": False, "source": str(t1), "thread": thread}), encoding="utf-8")
            res_out = {"thread": thread, "turn": "tu-2", "terminal": "interrupted",
                       "classification": daily_delivery_check.OUTAGE_CLASS,
                       "reason": daily_delivery_check.OUTAGE, "answers": []}
            rem_out = {"terminal_confirmed": True, "resume_eligible": True, "thread": thread,
                       "historical_call_cache_complete": True, "stop_reason": daily_delivery_check.OUTAGE}
            (t2 / "result.json").write_text(json.dumps(res_out), encoding="utf-8")
            (t2 / "resume-manifest.json").write_text(json.dumps(rem_out), encoding="utf-8")
            (t2 / "budget-policy-final.json").write_text(json.dumps({
                "config": {"max_requests": 8, "max_compaction_requests": 1},
                "request_ids": ["provider-1"], "compaction_request_ids": [], "terminal": None, "first_terminal": None,
            }), encoding="utf-8")
            (t2 / "budget-events.jsonl").write_text(
                json.dumps({"event": "external_web_outage", "attempt": 2, "reason": daily_delivery_check.OUTAGE}) + "\n"
                + json.dumps({"event": "interrupt_existing_turn", "reason": daily_delivery_check.OUTAGE, "pending": {"turn_id": "tu-2"}}) + "\n",
                encoding="utf-8",
            )
            (t2 / "model-http-audit.jsonl").write_text(json.dumps({"event": "request_prepared", "request_id": "w-1"}) + "\n", encoding="utf-8")
            (t2 / "after-state.json").write_text(json.dumps({
                "snapshot": {"workflow_continuity": {"request_continuity": {"inputs": [{
                    "object_id": "input:2",
                    "metadata": {
                        "input_id": "input:2", "text": user_text, "raw_text_sha256": raw_hash,
                        "host_input_origin": {"channel": "registered_user_entry", "input_id": "input:2", "raw_text_sha256": raw_hash},
                        "provenance": {"item_id": "um-2", "input_id": "input:2", "thread_id": thread, "turn_id": "tu-2"},
                    },
                }]}}}
            }), encoding="utf-8")
            native_evs = [
                {"message": {"method": "item/completed", "params": {"threadId": thread, "turnId": "tu-2", "item": {"id": "um-2", "type": "userMessage", "content": [{"type": "text", "text": user_text}]}}}},
                {"message": {"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": "tu-2", "status": "interrupted"}}}},
            ]
            (t2 / "app-server-events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in native_evs) + "\n", encoding="utf-8")

            stdout = io.StringIO()
            with patch.object(sys, "stdout", stdout):
                outcome = pilot.record_outcome(t2, home / "needs-review.json", res_out, rem_out)
            self.assertFalse(outcome["advance_allowed"])
            self.assertIn("[UAEA Host · 外部网络暂停]", stdout.getvalue())
            marker = json.loads((home / "needs-review.json").read_text(encoding="utf-8"))
            self.assertTrue(marker["quarantined_to_latest"])
            # latest.json MUST stay untouched at T1!
            self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), latest_payload)

            with patch.object(entry_helpers, "verify_native_origin", lambda n: None):
                rewound = entry_helpers.reviewed_budget_source(
                    home,
                    lambda n: {"thread": thread, "classification": "completed", "complete_response_recorded": True, "upstream_status": "completed"},
                )
                self.assertEqual(rewound.resolve(), t1.resolve())


if __name__ == "__main__":
    unittest.main()

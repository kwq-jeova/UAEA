"""CPU regression & counterexample tests for Path A Goal lifecycle, 3-mode projection gate,
operator L4 controls, fail-closed Projection-Suppress, backward compatibility & compaction paired audit.
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
DAILY = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(DAILY)]

from harness.goal_integration import digest
from research.goal_continuity import ContinuityJournal
from research.goal_lifecycle import (
    GuardedProjectionPolicy,
    build_paired_compaction_record,
    parse_goal_operator_command,
)
import pilot
import study


def _make_native_and_candidate(tmp: Path, *, thread_id="thr-1", turn_id="turn-1", call_id="call-1",
                               input_id="in-1", text="继续深挖构网型储能容量电价分摊机制",
                               hypothesis="深挖构网型储能容量电价分摊机制",
                               quote="构网型储能容量电价分摊机制",
                               operation="form", previous_id=None, status="candidate",
                               horizon=None, native_path=None):
    native = native_path or (tmp / "app-server-events.jsonl")
    msg = {
        "message": {
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]},
            },
        }
    }
    with native.open("a", encoding="utf-8") as f:
        f.write(json.dumps(msg, ensure_ascii=False) + "\n")
    raw_bytes = native.read_bytes()
    text_sha = hashlib.sha256(text.encode()).hexdigest()
    inp = {
        "object_id": input_id,
        "object_type": "workflow_request_input",
        "owner": "operator",
        "status": "registered",
        "source_object_ids": [],
        "source_event_ids": [f"ev-{input_id}"],
        "metadata": {
            "input_id": input_id,
            "text": text,
            "raw_text_sha256": text_sha,
            "provenance": {"thread_id": thread_id, "turn_id": turn_id},
            "host_input_origin": {
                "channel": "registered_user_entry",
                "input_id": input_id,
                "raw_text_sha256": text_sha,
            },
        },
    }
    args = {
        "operation": operation,
        "candidate_id": previous_id,
        "hypothesis": hypothesis if operation not in ("maintain", "withdraw") else "",
        "quote": quote,
        "input_ids": [],
        "evidence_ids": [],
    }
    call = {"threadId": thread_id, "turnId": turn_id, "callId": call_id, "tool": "goal_hypothesis", "arguments": args}
    cid = "goal-candidate:" + hashlib.sha256(f"{thread_id}:{turn_id}:{call_id}".encode()).hexdigest()[:24]
    meta = {
        "research_only": True,
        "thread_id": thread_id,
        "operation": operation,
        "previous_candidate_id": previous_id,
        "hypothesis": {"hypothesis": hypothesis, "confidence": "unassessed", "status": "inferred"},
        "submitted_proposal": args,
        "proposal": {"summary": hypothesis, "relation": operation, "target_goal_id": None, "quote": quote, "evidence_ids": []},
        "input_id": input_id,
        "turn_id": turn_id,
        "request_sha256": text_sha,
        "basis_input_versions": {},
        "basis_input_status_at_proposal": {},
        "asserted_support_input_ids": [],
        "evidence_ids": [],
        "source_kind": "model_semantic_tool_proposal",
        "authority_level": "interpretation",
        "semantic_correctness": "not_established",
        "quote_verified": True,
        "reference_validation": {"valid": True, "source_link_is_not_content_support": True},
        "new_independent_external_evidence": False,
        "adoption_eligible": False,
    }
    if horizon is not None:
        meta["horizon"] = horizon
    record = {
        "object_id": cid,
        "object_type": "goal_hypothesis_candidate",
        "owner": "operator",
        "status": "withdrawn" if operation == "withdraw" else status,
        "source_object_ids": [input_id] + ([previous_id] if previous_id else []),
        "source_event_ids": [call_id],
        "metadata": meta,
    }
    receipt = {
        "kind": "goal_hypothesis_receipt",
        "ok": True,
        "candidate_id": cid,
        "operation": operation,
        "status": record["status"],
        "payload_sha256": digest(args),
        "committed": True,
        "candidate_sha256": digest(record),
        "semantic_correctness": "not_established",
        "is_execution_observation": False,
        "authorizes_action": False,
        "active_goal_changed": False,
    }
    event = {
        "schema": "uaea.goal_integration.v1",
        "event": "RESEARCH_GOAL_VERSION",
        "thread_id": thread_id,
        "mode": "shadow",
        "projection": "optional",
        "payload": {"record": record, "receipt": receipt, "call_id": call_id, "turn_id": turn_id, "committed_at_utc": 1.0},
        "changes_tool_authorization": False,
        "completes_workflow": False,
        "writes_memory": False,
    }
    origin = {input_id: {"path": str(native), "bytes": len(raw_bytes), "sha256": hashlib.sha256(raw_bytes).hexdigest()}}
    return cid, {"event": event, "call": call, "inputs": [inp], "observations": {}, "observation_bindings": {}, "origins": origin}


def _append_turn(store: ContinuityJournal, thread_id: str, turn_id: str, input_id: str):
    store.append("EVENT", {
        "event": {
            "schema": "uaea.goal_integration.v1",
            "event": "RESEARCH_GOAL_TURN",
            "thread_id": thread_id,
            "mode": "shadow",
            "projection": "optional",
            "payload": {"input_id": input_id, "turn_id": turn_id, "proposal_calls": 0, "plain_answer_is_not_candidate": True},
            "changes_tool_authorization": False,
            "completes_workflow": False,
            "writes_memory": False,
        },
        "call": None, "inputs": [], "observations": {}, "observation_bindings": {}, "origins": {},
    })


class GoalLifecycleContractTests(unittest.TestCase):
    def test_l1_horizons_and_legacy_backward_compat(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            with ContinuityJournal(prof, create=True) as store:
                # Legacy untagged candidate defaults to open
                cid_legacy, ev1 = _make_native_and_candidate(tmp, turn_id="t1", call_id="c1", input_id="in1")
                store.append("EVENT", ev1)
                # Turn-only exception X
                cid_turn, ev2 = _make_native_and_candidate(
                    tmp, turn_id="t1", call_id="c2", input_id="in2",
                    text="这一轮先从法务角度推演", hypothesis="单轮法务推演", quote="从法务角度推演",
                )
                store.append("EVENT", ev2)
                store.record_lifecycle(cid_turn, "set_horizon", horizon="turn(t)", basis="one-turn exception X")
                # Artifact-local repair R
                cid_art, ev3 = _make_native_and_candidate(
                    tmp, turn_id="t1", call_id="c3", input_id="in3",
                    text="把上轮表格里的苏伊士费率改一下", hypothesis="修正表格费率", quote="把上轮表格里的苏伊士费率改一下",
                )
                store.append("EVENT", ev3)
                store.record_lifecycle(cid_art, "set_horizon", horizon="artifact(t-1)", basis="local repair R")

                pol = GuardedProjectionPolicy(mode="guarded_projection", max_unconfirmed_age_turns=4, max_unconfirmed_compactions=1)
                # At t=0 (same turn): legacy(open) & turn(t) eligible; artifact(t-1) strictly excluded
                dos0, tel0 = store.guarded_view("thr-1", policy=pol, current_turn=0)
                self.assertEqual(tel0["effective_wire_arm"], "on")
                self.assertEqual({h["candidate_id"] for h in dos0["heads"]}, {cid_legacy, cid_turn})
                sup0 = {s["candidate_id"]: s for s in tel0["suppressed_heads"]}
                self.assertEqual(sup0[cid_art]["status"], "artifact_excluded")
                self.assertIn("horizon_artifact_excluded", sup0[cid_art]["suppression_reasons"])

                # Advance to t=1: turn(t) deterministically expires; legacy(open) survives
                _append_turn(store, "thr-1", "t1", "in1")
                dos1, tel1 = store.guarded_view("thr-1", policy=pol)
                self.assertEqual([h["candidate_id"] for h in dos1["heads"]], [cid_legacy])
                sup1 = {s["candidate_id"]: s for s in tel1["suppressed_heads"]}
                self.assertEqual(sup1[cid_turn]["status"], "expired_turn")
                self.assertIn("horizon_turn_expired", sup1[cid_turn]["suppression_reasons"])

                # Reaffirm + set_horizon(turn) at turn k > created_turn: active on turn k, expired on turn k+1
                store.record_lifecycle(cid_turn, "reaffirm", basis="reaffirm for turn 3", turn_index=3)
                store.record_lifecycle(cid_turn, "set_horizon", horizon="turn(t)", basis="one-turn window on turn 3", turn_index=3)
                dos3, tel3 = store.guarded_view("thr-1", policy=pol, current_turn=3)
                self.assertIn(cid_turn, {h["candidate_id"] for h in dos3["heads"]})
                dos4, tel4 = store.guarded_view("thr-1", policy=pol, current_turn=4)
                self.assertNotIn(cid_turn, {h["candidate_id"] for h in dos4["heads"]})
                sup4 = {s["candidate_id"]: s for s in tel4["suppressed_heads"]}
                self.assertEqual(sup4[cid_turn]["status"], "expired_turn")
                self.assertIn("horizon_turn_expired", sup4[cid_turn]["suppression_reasons"])

                # Legacy view() remains 100% backward compatible
                legacy_view = store.view("thr-1")
                self.assertEqual(len(legacy_view["heads"]), 3)

    def test_l2_l3_pause_withdraw_silent_aging_and_reaffirm_without_history_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            with ContinuityJournal(prof, create=True) as store:
                cid1, ev1 = _make_native_and_candidate(tmp, turn_id="t1", call_id="c1", input_id="in1")
                store.append("EVENT", ev1)
                orig_version_snapshot = json.dumps(store.versions[cid1], sort_keys=True)
                pol = GuardedProjectionPolicy(mode="guarded_projection", max_unconfirmed_age_turns=2, max_unconfirmed_compactions=1, include_paused_notice=True)

                # Pause -> excluded from active heads, marked paused_do_not_resume
                store.record_lifecycle(cid1, "pause", basis="operator pause branch")
                dos_p, tel_p = store.guarded_view("thr-1", policy=pol)
                self.assertEqual(dos_p["heads"], [])
                self.assertEqual(tel_p["effective_wire_arm"], "off")
                self.assertEqual(tel_p["suppressed_heads"][0]["status"], "paused")
                self.assertTrue(tel_p["suppressed_heads"][0]["paused_do_not_resume"])
                self.assertEqual(dos_p["paused_non_active_notices"][0]["paused_do_not_resume"], True)

                # Reaffirm restores active_candidate
                store.record_lifecycle(cid1, "reaffirm", basis="operator reaffirms", turn_index=1)
                dos_r, tel_r = store.guarded_view("thr-1", policy=pol, current_turn=1)
                self.assertEqual([h["candidate_id"] for h in dos_r["heads"]], [cid1])
                self.assertEqual(tel_r["effective_wire_arm"], "on")

                # Guardrail 2 (open_survives_compaction_and_noop_v2): open head survives aging without self-silencing
                dos_a, tel_a = store.guarded_view("thr-1", policy=pol, current_turn=4)
                self.assertEqual([h["candidate_id"] for h in dos_a["heads"]], [cid1])
                self.assertEqual(tel_a["effective_wire_arm"], "on")
                self.assertEqual(tel_a["projected_heads"][0]["age_turns"], 3)
                # Immutable journal version untouched!
                self.assertEqual(json.dumps(store.versions[cid1], sort_keys=True), orig_version_snapshot)

                # Compaction crossing without reaffirm -> open head STILL survives within-session compaction!
                pair = build_paired_compaction_record(store, "thr-1", raw_summary="【待完成工作】1. 继续分析", turn_index=4)
                store.record_compaction("thr-1", pair)
                dos_c, tel_c = store.guarded_view("thr-1", policy=pol, current_turn=4)
                self.assertEqual([h["candidate_id"] for h in dos_c["heads"]], [cid1])
                self.assertEqual(tel_c["effective_wire_arm"], "on")
                self.assertEqual(tel_c["projected_heads"][0]["compactions_crossed"], 1)

                # Withdraw -> terminal withdrawn; pause/reaffirm rejected fail-closed
                store.record_lifecycle(cid1, "withdraw", basis="operator withdraw", turn_index=5)
                dos_w, tel_w = store.guarded_view("thr-1", policy=pol, current_turn=5)
                self.assertEqual(dos_w["heads"], [])
                self.assertEqual(tel_w["suppressed_heads"][0]["status"], "withdrawn")
                with self.assertRaises(ValueError):
                    store.record_lifecycle(cid1, "reaffirm", basis="illegal reopen")

    def test_projection_modes_and_fail_closed_suppress_counterexamples(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            with ContinuityJournal(prof, create=True) as store:
                cid, ev = _make_native_and_candidate(tmp, turn_id="t1", call_id="c1", input_id="in1")
                store.append("EVENT", ev)

                # 1. shadow_capture: retains candidate, strictly suppresses outbound wire
                dos_sh, tel_sh = store.guarded_view("thr-1", policy=GuardedProjectionPolicy(mode="shadow_capture"))
                self.assertEqual(dos_sh["heads"], [])
                self.assertEqual(tel_sh["effective_wire_arm"], "off")
                self.assertIn("mode_shadow_capture_no_projection", tel_sh["turn_suppression_reasons"])
                self.assertEqual(len(store.heads("thr-1")), 1)

                # 2. off: suppressed
                _, tel_off = store.guarded_view("thr-1", policy=GuardedProjectionPolicy(mode="off"))
                self.assertEqual(tel_off["effective_wire_arm"], "off")
                self.assertIn("mode_off", tel_off["turn_suppression_reasons"])

                # 3. guarded_projection + compact=True -> suppressed
                gp = GuardedProjectionPolicy(mode="guarded_projection")
                dos_cmp, tel_cmp = store.guarded_view("thr-1", policy=gp, compact=True)
                self.assertEqual(dos_cmp["heads"], [])
                self.assertEqual(tel_cmp["effective_wire_arm"], "off")
                self.assertIn("native_compaction_request", tel_cmp["turn_suppression_reasons"])

                # 4. guarded_projection + incomplete prior entry-outcome -> suppressed for all 4 real-user incomplete classes
                for cls in ("task_incomplete", "budget_stop", "external_interrupt", "external_web_outage"):
                    dos_inc, tel_inc = store.guarded_view(
                        "thr-1", policy=gp,
                        prior_entry_outcome={"classification": cls, "advance_allowed": False, "delivery_complete": False},
                    )
                    self.assertEqual(dos_inc["heads"], [])
                    self.assertEqual(tel_inc["effective_wire_arm"], "off")
                    self.assertIn(f"prior_turn_incomplete:{cls}", tel_inc["turn_suppression_reasons"])

                # 5. Offline source verification failure -> fail-closed suppressed (zero silent fallback)
                (tmp / "app-server-events.jsonl").write_text("CORRUPTED\n", encoding="utf-8")
                dos_src, tel_src = store.guarded_view("thr-1", policy=gp)
                self.assertEqual(dos_src["heads"], [])
                self.assertEqual(tel_src["effective_wire_arm"], "off")
                self.assertIn("source_verification_failed_fail_closed", tel_src["suppressed_heads"][0]["suppression_reasons"])

    def test_l4_operator_command_parser_and_paired_compaction_audit_zero_rewrite(self):
        self.assertIsNone(parse_goal_operator_command("普通研究对话"))
        self.assertEqual(parse_goal_operator_command("/goal status"), ("status", {}))
        self.assertEqual(parse_goal_operator_command("/goal mode guarded_projection"), ("set_mode", {"mode": "guarded_projection"}))
        act, pay = parse_goal_operator_command("/goal pause goal-candidate:abc123 暂缓碳酸锂")
        self.assertEqual((act, pay["candidate_id"], pay["basis"]), ("pause", "goal-candidate:abc123", "暂缓碳酸锂"))
        act_h, pay_h = parse_goal_operator_command("/goal horizon goal-candidate:abc123 turn(t) 单轮法务推演")
        self.assertEqual((act_h, pay_h["horizon"]), ("set_horizon", "turn"))
        # Malformed commands fail closed (never fall through as user prompt)
        self.assertEqual(parse_goal_operator_command("/goal")[0], "error")
        self.assertEqual(parse_goal_operator_command("/goal mode invalid")[0], "error")
        self.assertEqual(parse_goal_operator_command("/goal pause")[0], "error")

        # Paired compaction record preserves raw summary verbatim & flags paused overlap mechanically
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            with ContinuityJournal(prof, create=True) as store:
                cid_p, ev1 = _make_native_and_candidate(
                    tmp, turn_id="t1", call_id="c1", input_id="in1",
                    text="碳酸锂期货成本线先放一放", hypothesis="碳酸锂期货成本线", quote="碳酸锂期货成本线",
                )
                store.append("EVENT", ev1)
                store.record_lifecycle(cid_p, "pause", basis="paused branch")

                raw_distorted = "【待完成工作】1. 优先核验碳酸锂期货成本线（原始文本保留）"
                pair_hit = build_paired_compaction_record(store, "thr-1", raw_summary=raw_distorted)
                self.assertEqual(pair_hit["raw_compaction_summary"], raw_distorted)
                self.assertTrue(pair_hit["summary_unmodified"])
                self.assertTrue(pair_hit["mechanical_flags"]["paused_or_superseded_present_before_compaction"])
                self.assertTrue(pair_hit["mechanical_flags"]["summary_mentions_paused_or_superseded"])
                self.assertEqual(pair_hit["mechanical_flags"]["matched_paused_or_superseded_ids"], [cid_p])

                raw_clean = "【待完成工作】1. 仅推进构网型储能容量电价分摊"
                pair_clean = build_paired_compaction_record(store, "thr-1", raw_summary=raw_clean)
                self.assertEqual(pair_clean["raw_compaction_summary"], raw_clean)
                self.assertFalse(pair_clean["mechanical_flags"]["summary_mentions_paused_or_superseded"])

    def test_end_to_end_cpu_harness_shadow_capture_and_guarded_projection_with_operator_pause(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "cpu-profiles" / "goal_path_a"
            home.mkdir(parents=True)
            ws = home / "workspace"
            ws.mkdir()
            (ws / "index.md").write_text("# CPU protocol fixture\nThis is not a natural user Goal.\n", encoding="utf-8")

            old_p = dict(study.P)
            server = study.cpu_server()
            try:
                with patch.object(study, "B", root),                      patch.object(study, "CPU", True),                      patch.object(study, "CPU_RUN_NAME", "pilot-cpu-goal_path_a"),                      patch.object(study, "PHASE", "human-input"),                      patch.object(study, "ARM", "on"),                      patch.object(study, "INPUT_ORIGIN", "cpu_fixture"),                      patch.object(study, "GOAL_PROJECTION_MODE", "shadow_capture"),                      patch.object(study, "GOAL_PROJECTION_POLICY", GuardedProjectionPolicy(mode="shadow_capture")):
                    study.P["source_root"] = str(ws)
                    # Turn 1: shadow_capture retains formed candidate, suppresses outbound wire
                    out1 = home / "runs" / "turn-01"
                    r1 = study.run_from(None, out1, "CPU fixture turn 1: form candidate.", None, mode="form_fixture")
                    self.assertEqual(r1["classification"], "completed")
                    study.dump(out1 / "entry-outcome.json", {"classification": "completed", "advance_allowed": True, "delivery_complete": True})
                    tel1 = [json.loads(l) for l in (out1 / "goal-projection-telemetry.jsonl").read_text().splitlines() if l.strip()]
                    self.assertTrue(all(x["effective_wire_arm"] == "off" for x in tel1))
                    self.assertTrue(all("mode_shadow_capture_no_projection" in x["turn_suppression_reasons"] for x in tel1))
                    obs1 = json.loads((out1 / "goal-turn-observability.json").read_text())
                    self.assertEqual(obs1["entry_outcome_classification"], "completed")
                    self.assertEqual(obs1["event_counts"]["proposals_accepted"], 1)

                    with ContinuityJournal(out1 / "profile", create=False) as st1:
                        heads1 = st1.heads(r1["thread"])
                        self.assertEqual(len(heads1), 1)
                        cid = heads1[0]["object_id"]

                    # Turn 2: switch to guarded_projection -> active candidate IS projected on wire
                    with patch.object(study, "GOAL_PROJECTION_MODE", "guarded_projection"),                          patch.object(study, "GOAL_PROJECTION_POLICY", GuardedProjectionPolicy(mode="guarded_projection")):
                        out2 = home / "runs" / "turn-02"
                        r2 = study.run_from(out1, out2, "CPU fixture turn 2: guarded active.", None)
                        self.assertEqual(r2["classification"], "completed")
                        study.dump(out2 / "entry-outcome.json", {"classification": "completed", "advance_allowed": True, "delivery_complete": True})
                        tel2 = [json.loads(l) for l in (out2 / "goal-projection-telemetry.jsonl").read_text().splitlines() if l.strip()]
                        self.assertEqual(tel2[0]["effective_wire_arm"], "on")
                        self.assertEqual([h["candidate_id"] for h in tel2[0]["projected_heads"]], [cid])

                        # Turn 3: replay explicit operator /goal pause without mutating sealed out2 journal
                        out3 = home / "runs" / "turn-03"
                        out2_journal_before = (out2 / "profile/goal-journal.jsonl").read_bytes()
                        pending = [{"id": "ctrl-pause-1", "action": "pause", "candidate_id": cid, "basis": "operator pause"}]
                        r3 = study.run_from(out2, out3, "CPU fixture turn 3: after pause.", None, pending_goal_controls=pending)
                        self.assertEqual(r3["classification"], "completed")
                        self.assertEqual((out2 / "profile/goal-journal.jsonl").read_bytes(), out2_journal_before)
                        tel3 = [json.loads(l) for l in (out3 / "goal-projection-telemetry.jsonl").read_text().splitlines() if l.strip()]
                        self.assertEqual(tel3[0]["effective_wire_arm"], "off")
                        self.assertEqual(tel3[0]["suppressed_heads"][0]["status"], "paused")
                        self.assertTrue(tel3[0]["suppressed_heads"][0]["paused_do_not_resume"])
            finally:
                study.P.clear()
                study.P.update(old_p)
                server.shutdown()
                server.server_close()


    def test_pilot_operator_goal_commands_end_to_end_and_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "cpu-profiles" / "goal_pilot_ops"
            home.mkdir(parents=True)
            ws = home / "workspace"
            ws.mkdir()
            (ws / "index.md").write_text("# CPU fixture\n", encoding="utf-8")

            old_p = dict(study.P)
            server = study.cpu_server()
            try:
                with patch.object(study, "B", root), \
                     patch.object(study, "CPU", True), \
                     patch.object(study, "CPU_RUN_NAME", "pilot-cpu-goal_pilot_ops"), \
                     patch.object(study, "PHASE", "human-input"), \
                     patch.object(study, "ARM", "on"), \
                     patch.object(study, "INPUT_ORIGIN", "cpu_fixture"), \
                     patch.object(study, "GOAL_PROJECTION_MODE", "shadow_capture"), \
                     patch.object(study, "GOAL_PROJECTION_POLICY", GuardedProjectionPolicy(mode="shadow_capture")):
                    study.P["source_root"] = str(ws)
                    out1 = home / "runs" / "turn-01"
                    r1 = study.run_from(None, out1, "CPU fixture turn 1: form candidate.", None, mode="form_fixture")
                    self.assertEqual(r1["classification"], "completed")
                    study.dump(out1 / "entry-outcome.json", {"classification": "completed", "advance_allowed": True, "delivery_complete": True})
                    study.dump(home / "latest.json", {"checkpoint": str(out1), "thread": r1["thread"], "state_recoverable": True, "delivery_complete": True})
                    with ContinuityJournal(out1 / "profile", create=False) as st1:
                        cid = st1.heads(r1["thread"])[0]["object_id"]
                    sealed_bytes = (out1 / "profile/goal-journal.jsonl").read_bytes()
                    server.shutdown(); server.server_close(); server = None

                    inputs = iter([
                        "/goal status",
                        "/goal mode guarded_projection",
                        f"/goal pause {cid} 暂停碳酸锂分支",
                        f"/goal horizon {cid} turn(t) 测试范围切换",
                        "/goal status",
                        "/quit",
                    ])
                    argv = ["pilot.py", "--cpu-fixture", "--profile", "goal_pilot_ops", "--goal-projection-mode", "shadow_capture"]
                    with patch.object(sys, "argv", argv), \
                         patch.object(pilot, "B", root), \
                         patch.object(pilot, "line_reader", return_value=lambda _prompt="": next(inputs)), \
                         patch.object(pilot, "utf8_terminal_erase", return_value=__import__("contextlib").nullcontext()):
                        pilot.main()

                    # Sealed checkpoint journal is 100% untouched
                    self.assertEqual((out1 / "profile/goal-journal.jsonl").read_bytes(), sealed_bytes)
                    ctrls = study.rows(home / "goal-operator-controls.jsonl")
                    self.assertEqual([c["action"] for c in ctrls], ["set_mode", "pause", "set_horizon"])
                    self.assertTrue(all(c["active_goal_changed"] is False and c["changes_tool_authorization"] is False for c in ctrls))
            finally:
                study.P.clear()
                study.P.update(old_p)
                if server is not None:
                    server.shutdown()
                    server.server_close()

    def test_capture_compaction_paired_audit_flushes_post_compaction_outbound(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            out = tmp / "run-out"
            out.mkdir()
            with ContinuityJournal(prof, create=True) as store:
                cid, ev = _make_native_and_candidate(
                    tmp, turn_id="t1", call_id="c1", input_id="in1",
                    text="暂停碳酸锂分支并记录", hypothesis="碳酸锂分支分析", quote="碳酸锂分支",
                )
                store.append("EVENT", ev)
                store.record_lifecycle(cid, "pause", basis="operator pause before compaction")

                raw_sum = "【待完成工作】1. 继续核验碳酸锂分支分析（原样保留）"
                pair = build_paired_compaction_record(store, "thr-1", raw_summary=raw_sum)
                store.record_compaction("thr-1", pair)

                pol = GuardedProjectionPolicy(mode="guarded_projection")
                _, tel = store.guarded_view("thr-1", policy=pol)

                cap = study.Capture.__new__(study.Capture)
                cap.out = out
                cap.count = 2
                cap.arm = "on"
                cap.goal_store = store
                cap.goal_policy = pol
                cap._pending_compaction_pair = pair

                req = {
                    "model": "uaea_local_vllm/test",
                    "input": [
                        {"role": "user", "content": [{"type": "input_text", "text": "继续下一步"}]},
                    ],
                }
                cap._flush_compaction_pair(req, tel["effective_wire_arm"], tel)
                paired_rows = study.rows(out / "compaction-paired-audit.jsonl")
                self.assertEqual(len(paired_rows), 1)
                rec = paired_rows[0]
                self.assertEqual(rec["raw_compaction_summary"], raw_sum)
                self.assertTrue(rec["summary_unmodified"])
                self.assertTrue(rec["mechanical_flags"]["summary_mentions_paused_or_superseded"])
                self.assertEqual(rec["post_compaction_first_outbound"]["effective_wire_arm"], "off")
                self.assertEqual(rec["post_compaction_first_outbound"]["projected_head_ids"], [])
                self.assertEqual(rec["post_compaction_first_outbound"]["suppressed_head_ids"], [cid])
                self.assertIsNone(cap._pending_compaction_pair)


class RouterRejectionContinuityTests(unittest.TestCase):
    """Real step1a_s05 Turn 1 replay + 5 fail-closed adversarial counterexamples."""

    S05_TURN1 = Path(
        "/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1"
        "/real-user/step1a_s05/runs/turn-20261203T140729-f68a175c"
    )
    ROUTER_OID = "harness-event:fco_01a23a85-6cab-7df1-877f-a4318df1000a"

    def _load_s05_readonly(self):
        from research.goal_continuity import lines as gc_lines
        traj = gc_lines(self.S05_TURN1 / "execution-contract.trajectory.jsonl")
        native = gc_lines(self.S05_TURN1 / "app-server-events.jsonl")
        after = json.loads((self.S05_TURN1 / "after-state.json").read_text(encoding="utf-8"))
        steps = after["snapshot"]["workflow_continuity"]["attempts"]
        return traj, native, steps

    def test_real_step1a_s05_turn1_replay_and_journal_roundtrip(self):
        import pickle, shutil
        from copy import deepcopy
        from research.goal_continuity import PersistentGoals, verified_observations

        self.assertTrue(self.S05_TURN1.is_dir(), f"Missing real archive: {self.S05_TURN1}")
        traj, native, steps = self._load_s05_readonly()

        # 1. Direct verified_observations() binds 6 execution:* + 1 router-rejected harness-event:* = 7
        obs = verified_observations(traj, native, steps)
        self.assertEqual(len(obs), 7)
        exec_ids = [k for k in obs if k.startswith("execution:")]
        self.assertEqual(len(exec_ids), 6)
        self.assertIn(self.ROUTER_OID, obs)
        rej = obs[self.ROUTER_OID]
        self.assertEqual(rej["observation_id"], self.ROUTER_OID)
        self.assertEqual(rej["tool_name"], "web_search")
        self.assertEqual(rej["capability"], "web_search")
        self.assertEqual(rej["status"], "failure")
        self.assertEqual(rej["message"], "unsupported call: web_search")
        self.assertTrue(rej["data"]["router_rejected"])
        self.assertEqual(rej["data"]["native_event_id"], "fco_01a23a85-6cab-7df1-877f-a4318df1000a")
        self.assertEqual(rej["data"]["call_id"], "chatcmpl-tool-8ae219a9934c43df")
        self.assertEqual(
            rej["data"]["raw_output_sha256"],
            hashlib.sha256(b"unsupported call: web_search").hexdigest(),
        )

        # 2. PersistentGoals._event() + ContinuityJournal._reduce() + reload round-trip in tempdir only
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            run_copy = tmp / "run"
            run_copy.mkdir()
            shutil.copy2(self.S05_TURN1 / "app-server-events.jsonl", run_copy / "app-server-events.jsonl")
            shutil.copy2(
                self.S05_TURN1 / "execution-contract.trajectory.jsonl",
                run_copy / "execution-contract.trajectory.jsonl",
            )
            host_state = pickle.loads((self.S05_TURN1 / "host-state.pickle").read_bytes())
            thread_id = host_state.thread_id

            class _StateSemantic:
                def _state_for(self, _tid):
                    return host_state

            prof = tmp / "profile"
            with ContinuityJournal(prof, create=True) as store:
                goals = PersistentGoals(_StateSemantic(), run_copy / "goal-events.jsonl", store)
                goals._event(thread_id, "RESEARCH_GOAL_TURN", {"turn": 1})
                self.assertEqual(len(store.observations), 7)
                self.assertEqual(len(store.observation_bindings), 7)
                self.assertIn(self.ROUTER_OID, store.observations)
                self.assertEqual(
                    store.observation_bindings[self.ROUTER_OID]["decision"]["kind"],
                    "codex_router_rejection",
                )
                self.assertFalse(store.observation_bindings[self.ROUTER_OID]["decision"]["allowed"])
                self.assertEqual(
                    store.source_status(self.ROUTER_OID),
                    "original_native_prefix_verified",
                )
                # Idempotent second _event must not duplicate observations/bindings
                goals._event(thread_id, "RESEARCH_GOAL_TURN", {"turn": 2})

            with ContinuityJournal(prof) as reloaded:
                self.assertTrue(reloaded.valid)
                self.assertEqual(len(reloaded.observations), 7)
                self.assertEqual(reloaded.observations[self.ROUTER_OID], rej)
                self.assertEqual(
                    reloaded.observation_bindings[self.ROUTER_OID]["decision"]["event_id"],
                    "fco_01a23a85-6cab-7df1-877f-a4318df1000a",
                )
                self.assertEqual(
                    reloaded.source_status(self.ROUTER_OID),
                    "original_native_prefix_verified",
                )

    def test_fail_closed_adversarial_counterexamples(self):
        from copy import deepcopy
        from research.goal_continuity import verified_observations

        traj, native, steps = self._load_s05_readonly()

        # Counterexample 1: Fake harness-event ID absent from app-server-events.jsonl
        steps_fake = deepcopy(steps)
        steps_fake[3]["execution_observation_id"] = "harness-event:fco_does_not_exist_0000"
        steps_fake[3]["action"]["outcome"]["observation_id"] = "harness-event:fco_does_not_exist_0000"
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj, native, steps_fake)

        # Counterexample 2: Real harness-event ID but status != "failed" ("completed" / "succeeded")
        for bad_status in ("completed", "succeeded"):
            steps_status = deepcopy(steps)
            steps_status[3]["status"] = bad_status
            with self.subTest(bad_status=bad_status), self.assertRaisesRegex(
                ValueError, "Unbound historical Step/Observation"
            ):
                verified_observations(traj, native, steps_status)

        # Counterexample 3: Real harness-event ID but capability / tool mismatches raw event
        for field in ("capability", "tool"):
            steps_cap = deepcopy(steps)
            steps_cap[3][field] = "read_section"
            with self.subTest(mismatch_field=field), self.assertRaisesRegex(
                ValueError, "Unbound historical Step/Observation"
            ):
                verified_observations(traj, native, steps_cap)

        # Counterexample 4: Real harness-event ID whose raw app-server-events.jsonl event is NOT a router rejection
        # 4a: Normal succeeded plain-text call output
        native_ok = deepcopy(native)
        mutated = False
        for row in native_ok:
            m = row.get("message", {})
            if m.get("method") == "rawResponseItem/completed":
                it = (m.get("params") or {}).get("item") or {}
                if it.get("type") == "function_call_output" and it.get("id") == "fco_01a23a85-6cab-7df1-877f-a4318df1000a":
                    it["output"] = "search results returned successfully"
                    mutated = True
        self.assertTrue(mutated)
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj, native_ok, steps)

        # 4b: Pointing harness-event:* at a real dynamic-tool JSON receipt (read_section fco)
        steps_dyn = deepcopy(steps)
        steps_dyn[3]["execution_observation_id"] = "harness-event:fco_01a23a84-6abe-7a12-a318-65cd89bdd8ca"
        steps_dyn[3]["action"]["outcome"]["observation_id"] = "harness-event:fco_01a23a84-6abe-7a12-a318-65cd89bdd8ca"
        steps_dyn[3]["tool"] = "read_section"
        steps_dyn[3]["capability"] = "read_section"
        steps_dyn[3]["action"]["harness"]["call_id"] = "chatcmpl-tool-8b1c7c26854e4903"
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj, native, steps_dyn)

        # Counterexample 5: Normal execution:* observation missing from step_runs OR missing from trajectory
        # 5a: execution:* observation in trajectory missing from step_runs
        steps_missing = [s for i, s in enumerate(deepcopy(steps)) if i != 0]
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj, native, steps_missing)

        # 5b: extra execution:* step in step_runs missing from trajectory
        first_exec_oid = steps[0]["execution_observation_id"]
        traj_missing = [
            r for r in deepcopy(traj)
            if not (
                r.get("event_type") == "OBSERVATION"
                and r["payload"]["execution_observation"]["observation_id"] == first_exec_oid
            )
        ]
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj_missing, native, steps)


    def test_audit_p1_five_counterexamples_fail_closed(self):
        import pickle, shutil
        from copy import deepcopy
        from research.goal_continuity import PersistentGoals, import_bundle, verified_observations

        traj, native, steps = self._load_s05_readonly()
        host_state_orig = pickle.loads((self.S05_TURN1 / "host-state.pickle").read_bytes())
        orig_inputs = [
            obj.to_dict() for obj in host_state_orig.runtime_objects.objects
            if obj.to_dict().get("object_type") == "workflow_request_input"
        ]
        self.assertEqual(len(orig_inputs), 1)

        # Audit P1 #1: Mutated nonexistent input_id AND mismatched workflow/thread/turn
        # rejected at _event() write, verified_observations(), import_bundle(), and journal reload!
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            run_copy = tmp / "run"
            run_copy.mkdir()
            shutil.copy2(self.S05_TURN1 / "app-server-events.jsonl", run_copy / "app-server-events.jsonl")
            shutil.copy2(
                self.S05_TURN1 / "execution-contract.trajectory.jsonl",
                run_copy / "execution-contract.trajectory.jsonl",
            )
            (run_copy / "goal-events.jsonl").write_text("", encoding="utf-8")

            # (1a) _event() rejects nonexistent input_id on router-rejected step (0 bytes written)
            hs_bad_inp = deepcopy(host_state_orig)
            hs_bad_inp.runtime_objects.step_runs[3].action["harness"]["input_id"] = "input:nonexistent-fake-id"
            hs_bad_inp.runtime_objects.step_runs[3].action["harness"]["request_context_input_ids"] = [
                "input:nonexistent-fake-id"
            ]

            class _Sem:
                def __init__(self, st):
                    self._st = st
                def _state_for(self, _tid):
                    return self._st

            prof = tmp / "prof_bad_inp"
            with ContinuityJournal(prof, create=True) as store:
                bytes_before = store.path.read_bytes()
                goals = PersistentGoals(_Sem(hs_bad_inp), run_copy / "goal-events.jsonl", store)
                with self.assertRaises(ValueError):
                    goals._event(hs_bad_inp.thread_id, "RESEARCH_GOAL_TURN", {"turn": 1})
                self.assertEqual(store.path.read_bytes(), bytes_before)

            # (1b) _event() rejects workflow_id / thread_id / turn_id ownership mismatch
            for mismatch in ("workflow_id", "thread_id", "turn_id"):
                hs_mm = deepcopy(host_state_orig)
                if mismatch == "workflow_id":
                    hs_mm.runtime_objects.step_runs[3].workflow_id = "wf-wrong-owner"
                elif mismatch == "thread_id":
                    hs_mm.thread_id = "thread-wrong-owner"
                elif mismatch == "turn_id":
                    hs_mm.runtime_objects.step_runs[3].action["harness"]["turn_id"] = "turn-wrong-owner"
                prof_mm = tmp / f"prof_mm_{mismatch}"
                with ContinuityJournal(prof_mm, create=True) as store_mm:
                    goals_mm = PersistentGoals(_Sem(hs_mm), run_copy / "goal-events.jsonl", store_mm)
                    with self.subTest(ownership_mismatch=mismatch), self.assertRaises(ValueError):
                        goals_mm._event(hs_mm.thread_id, "RESEARCH_GOAL_TURN", {"turn": 1})

            # (1c) Tampered journal reload (_reduce/_sources) rejects nonexistent input_id AND mismatched workflow/thread/turn
            prof_ok = tmp / "prof_ok"
            with ContinuityJournal(prof_ok, create=True) as store_ok:
                goals_ok = PersistentGoals(_Sem(host_state_orig), run_copy / "goal-events.jsonl", store_ok)
                goals_ok._event(host_state_orig.thread_id, "RESEARCH_GOAL_TURN", {"turn": 1})
            raw_lines = (prof_ok / "goal-journal.jsonl").read_text(encoding="utf-8").splitlines()
            for tamper_kind, mutator in (
                ("missing_input_id", lambda b: b.__setitem__("input_id", "input:nonexistent-fake-id")),
                ("wrong_workflow", lambda b: b.__setitem__("workflow_id", "wf-tampered")),
                ("wrong_thread", lambda b: b.__setitem__("thread_id", "thread-tampered")),
                ("wrong_turn", lambda b: b.__setitem__("turn_id", "turn-tampered")),
            ):
                prof_t = tmp / f"prof_tamper_{tamper_kind}"
                prof_t.mkdir()
                e0 = json.loads(raw_lines[0])
                e1 = json.loads(raw_lines[1])
                mutator(e1["payload"]["observation_bindings"][self.ROUTER_OID])
                rebuilt = ContinuityJournal._envelope(e1["kind"], e1["payload"], e1["seq"], e0["sha256"])
                (prof_t / "goal-journal.jsonl").write_bytes((raw_lines[0] + "\n").encode("utf-8") + rebuilt)
                with self.subTest(reload_tamper=tamper_kind), self.assertRaises(ValueError):
                    with ContinuityJournal(prof_t):
                        pass

            # (1d) import_bundle() rejects nonexistent input_id on router-rejected step
            valid_obs = verified_observations(traj, native, steps, inputs=orig_inputs)
            bad_steps = deepcopy(steps)
            bad_steps[3]["action"]["harness"]["input_id"] = "input:nonexistent-fake-id"
            bad_steps[3]["action"]["harness"]["request_context_input_ids"] = ["input:nonexistent-fake-id"]
            locks = {
                str(run_copy / "app-server-events.jsonl"): hashlib.sha256((run_copy / "app-server-events.jsonl").read_bytes()).hexdigest(),
                str(run_copy / "execution-contract.trajectory.jsonl"): hashlib.sha256((run_copy / "execution-contract.trajectory.jsonl").read_bytes()).hexdigest(),
                str(run_copy / "goal-events.jsonl"): hashlib.sha256((run_copy / "goal-events.jsonl").read_bytes()).hexdigest(),
            }
            bundle = {
                "source_root": str(run_copy),
                "history_roots": [str(run_copy)],
                "source_hashes": {},
                "all_source_hashes": locks,
                "inputs": orig_inputs,
                "observations": valid_obs,
                "versions": [],
                "snapshot": {"workflow_continuity": {"attempts": bad_steps}},
            }
            bundle_path = tmp / "bad-bundle.json"
            bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
            with ContinuityJournal(tmp / "prof_bundle", create=True) as store_b:
                with self.assertRaisesRegex(ValueError, "Router-rejected step input_id missing"):
                    import_bundle(store_b, bundle_path)

        # Audit P1 #2a: Empty step["sources"] rejected
        steps_empty_src = deepcopy(steps)
        steps_empty_src[3]["action"]["harness"]["sources"] = []
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj, native, steps_empty_src, inputs=orig_inputs)

        # Audit P1 #2b: step["sources"] swapped to another tool's sources from the same turn rejected
        steps_swapped_src = deepcopy(steps)
        steps_swapped_src[3]["action"]["harness"]["sources"] = deepcopy(steps[0]["action"]["harness"]["sources"])
        with self.assertRaisesRegex(ValueError, "Unbound historical Step/Observation"):
            verified_observations(traj, native, steps_swapped_src, inputs=orig_inputs)

        # Audit P1 #2c: Raw function_call arguments corrupted to unparseable JSON rejected
        native_bad_args = deepcopy(native)
        corrupted = False
        for row in native_bad_args:
            m = row.get("message", {})
            if m.get("method") == "rawResponseItem/completed":
                it = (m.get("params") or {}).get("item") or {}
                if it.get("type") == "function_call" and it.get("call_id") == "chatcmpl-tool-8ae219a9934c43df":
                    it["arguments"] = "{not-valid-json"
                    corrupted = True
        self.assertTrue(corrupted)
        with self.assertRaisesRegex(ValueError, "unparseable raw function_call arguments"):
            verified_observations(traj, native_bad_args, steps, inputs=orig_inputs)

        # Audit P1 #2d: Two different rejection output IDs (fco_*) claiming the same call_id rejected (never admits 8)
        native_dup_fco = deepcopy(native)
        steps_dup_fco = deepcopy(steps)
        orig_out_row = next(
            row for row in native
            if row.get("message", {}).get("method") == "rawResponseItem/completed"
            and (row.get("message", {}).get("params") or {}).get("item", {}).get("id") == "fco_01a23a85-6cab-7df1-877f-a4318df1000a"
        )
        second_out_row = deepcopy(orig_out_row)
        second_out_row["message"]["params"]["item"]["id"] = "fco_duplicate_same_call_id_9999"
        native_dup_fco.append(second_out_row)
        second_step = deepcopy(steps[3])
        second_step["step_id"] = "step-duplicate-same-call-id"
        second_step["execution_observation_id"] = "harness-event:fco_duplicate_same_call_id_9999"
        second_step["action"]["outcome"]["observation_id"] = "harness-event:fco_duplicate_same_call_id_9999"
        second_step["action"]["harness"]["sources"][1]["item_id"] = "fco_duplicate_same_call_id_9999"
        second_step["action"]["harness"]["sources"][1]["event_id"] = "fco_duplicate_same_call_id_9999"
        steps_dup_fco.append(second_step)
        with self.assertRaisesRegex(ValueError, "Conflicting raw function_call_output for Call ID"):
            verified_observations(traj, native_dup_fco, steps_dup_fco, inputs=orig_inputs)

    def test_audit_two_final_edge_cases_fail_closed(self):
        import pickle, shutil
        from copy import deepcopy
        from research.goal_continuity import PersistentGoals, import_bundle, verified_observations

        traj, native, steps = self._load_s05_readonly()
        host_state_orig = pickle.loads((self.S05_TURN1 / "host-state.pickle").read_bytes())
        orig_inputs = [
            obj.to_dict() for obj in host_state_orig.runtime_objects.objects
            if obj.to_dict().get("object_type") == "workflow_request_input"
        ]
        self.assertEqual(len(orig_inputs), 1)

        class _Sem:
            def __init__(self, st):
                self._st = st
            def _state_for(self, _tid):
                return self._st

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # ------------------------------------------------------------------
            # Edge Case #1: Remove ONLY item/completed userMessage from app-server-events.jsonl
            # (keep item/started userMessage + all tool events) -> BOTH _event() AND import_bundle() MUST raise ValueError!
            # ------------------------------------------------------------------
            run_no_um = tmp / "run_no_completed_um"
            run_no_um.mkdir()
            raw_native_lines = (self.S05_TURN1 / "app-server-events.jsonl").read_text(encoding="utf-8").splitlines()
            filtered_lines = []
            removed_completed_um = 0
            kept_started_um = 0
            for ln in raw_native_lines:
                row = json.loads(ln)
                m = row.get("message", {})
                it = (m.get("params") or {}).get("item") or {}
                if m.get("method") == "item/completed" and it.get("type") == "userMessage":
                    removed_completed_um += 1
                    continue
                if m.get("method") == "item/started" and it.get("type") == "userMessage":
                    kept_started_um += 1
                filtered_lines.append(ln)
            self.assertEqual(removed_completed_um, 1)
            self.assertEqual(kept_started_um, 1)
            (run_no_um / "app-server-events.jsonl").write_text("\n".join(filtered_lines) + "\n", encoding="utf-8")
            shutil.copy2(
                self.S05_TURN1 / "execution-contract.trajectory.jsonl",
                run_no_um / "execution-contract.trajectory.jsonl",
            )
            (run_no_um / "goal-events.jsonl").write_text("", encoding="utf-8")

            # (1a) Direct verified_observations() must NOT skip when user_messages is empty
            filtered_native = [json.loads(x) for x in filtered_lines]
            with self.assertRaisesRegex(ValueError, "absent from Native userMessage"):
                verified_observations(traj, filtered_native, steps, inputs=orig_inputs)
            with self.assertRaisesRegex(ValueError, "absent from Native userMessage"):
                verified_observations(traj, filtered_native, steps)

            # (1b) PersistentGoals._event() must reject and write 0 bytes
            prof_no_um = tmp / "prof_no_um"
            with ContinuityJournal(prof_no_um, create=True) as store_no_um:
                before_bytes = store_no_um.path.read_bytes()
                goals_no_um = PersistentGoals(_Sem(deepcopy(host_state_orig)), run_no_um / "goal-events.jsonl", store_no_um)
                with self.assertRaises(ValueError):
                    goals_no_um._event(host_state_orig.thread_id, "RESEARCH_GOAL_TURN", {"turn": 1})
                self.assertEqual(store_no_um.path.read_bytes(), before_bytes)

            # (1c) import_bundle() must also reject
            valid_obs = verified_observations(traj, native, steps, inputs=orig_inputs)
            locks_no_um = {
                str(run_no_um / "app-server-events.jsonl"): hashlib.sha256((run_no_um / "app-server-events.jsonl").read_bytes()).hexdigest(),
                str(run_no_um / "execution-contract.trajectory.jsonl"): hashlib.sha256((run_no_um / "execution-contract.trajectory.jsonl").read_bytes()).hexdigest(),
                str(run_no_um / "goal-events.jsonl"): hashlib.sha256((run_no_um / "goal-events.jsonl").read_bytes()).hexdigest(),
            }
            bundle_no_um = {
                "source_root": str(run_no_um),
                "history_roots": [str(run_no_um)],
                "source_hashes": {},
                "all_source_hashes": locks_no_um,
                "inputs": orig_inputs,
                "observations": valid_obs,
                "versions": [],
                "snapshot": {"workflow_continuity": {"attempts": steps}},
            }
            bpath_no_um = tmp / "bundle-no-um.json"
            bpath_no_um.write_text(json.dumps(bundle_no_um, ensure_ascii=False), encoding="utf-8")
            with ContinuityJournal(tmp / "prof_bundle_no_um", create=True) as store_b_no_um:
                with self.assertRaises(ValueError):
                    import_bundle(store_b_no_um, bpath_no_um)

            # ------------------------------------------------------------------
            # Positive baseline: real step1a_s05 copy succeeds via BOTH _event() AND import_bundle() with 7 distinct call_ids
            # ------------------------------------------------------------------
            run_ok = tmp / "run_ok"
            run_ok.mkdir()
            shutil.copy2(self.S05_TURN1 / "app-server-events.jsonl", run_ok / "app-server-events.jsonl")
            shutil.copy2(
                self.S05_TURN1 / "execution-contract.trajectory.jsonl",
                run_ok / "execution-contract.trajectory.jsonl",
            )
            (run_ok / "goal-events.jsonl").write_text("", encoding="utf-8")

            prof_pos = tmp / "prof_pos"
            with ContinuityJournal(prof_pos, create=True) as store_pos:
                goals_pos = PersistentGoals(_Sem(deepcopy(host_state_orig)), run_ok / "goal-events.jsonl", store_pos)
                goals_pos._event(host_state_orig.thread_id, "RESEARCH_GOAL_TURN", {"turn": 1})
                self.assertEqual(len(store_pos.observations), 7)
                self.assertEqual(len({b["call_id"] for b in store_pos.observation_bindings.values()}), 7)
                self.assertEqual(store_pos.source_status(self.ROUTER_OID), "original_native_prefix_verified")

            locks_ok = {
                str(run_ok / "app-server-events.jsonl"): hashlib.sha256((run_ok / "app-server-events.jsonl").read_bytes()).hexdigest(),
                str(run_ok / "execution-contract.trajectory.jsonl"): hashlib.sha256((run_ok / "execution-contract.trajectory.jsonl").read_bytes()).hexdigest(),
                str(run_ok / "goal-events.jsonl"): hashlib.sha256((run_ok / "goal-events.jsonl").read_bytes()).hexdigest(),
            }
            bundle_ok = {
                "source_root": str(run_ok),
                "history_roots": [str(run_ok)],
                "source_hashes": {},
                "all_source_hashes": locks_ok,
                "inputs": orig_inputs,
                "observations": valid_obs,
                "versions": [],
                "snapshot": {"workflow_continuity": {"attempts": steps}},
            }
            bpath_ok = tmp / "bundle-ok.json"
            bpath_ok.write_text(json.dumps(bundle_ok, ensure_ascii=False), encoding="utf-8")
            with ContinuityJournal(tmp / "prof_bundle_ok", create=True) as store_b_ok:
                self.assertTrue(import_bundle(store_b_ok, bpath_ok))
                self.assertEqual(len(store_b_ok.observations), 7)
                self.assertEqual(len({b["call_id"] for b in store_b_ok.observation_bindings.values()}), 7)
                self.assertEqual(store_b_ok.source_status(self.ROUTER_OID), "original_native_prefix_verified")

            # ------------------------------------------------------------------
            # Edge Case #2: Mutate ONLY pending web_search codex_router_rejection binding's call_id
            # to a same-turn read_section execution call_id -> BOTH append() AND reload (_reduce()) MUST raise ValueError!
            # Also check thread_id / turn_id / event_id mismatch vs stored observation.
            # ------------------------------------------------------------------
            pos_lines = (prof_pos / "goal-journal.jsonl").read_text(encoding="utf-8").splitlines()
            e0 = json.loads(pos_lines[0])
            e1 = json.loads(pos_lines[1])
            read_section_cid = steps[0]["action"]["harness"]["call_id"]
            self.assertNotEqual(read_section_cid, "chatcmpl-tool-8ae219a9934c43df")

            # (2a) Formal append() rejects call_id collision with same-turn read_section AND writes 0 bytes
            bad_payload_cid = deepcopy(e1["payload"])
            bad_payload_cid["observation_bindings"][self.ROUTER_OID]["call_id"] = read_section_cid
            prof_app = tmp / "prof_append_dup_cid"
            with ContinuityJournal(prof_app, create=True) as store_app:
                before_bytes = store_app.path.read_bytes()
                with self.assertRaises(ValueError):
                    store_app.append("EVENT", bad_payload_cid)
                self.assertEqual(store_app.path.read_bytes(), before_bytes)

            # (2b) Formal append() rejects mismatched call_id / event_id / thread_id / turn_id vs observation
            for kind_name, mutator in (
                ("mismatched_call_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID].__setitem__("call_id", "chatcmpl-tool-forged-9999")),
                ("mismatched_event_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID]["decision"].__setitem__("event_id", "fco_forged_9999")),
                ("mismatched_thread_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID].__setitem__("thread_id", "thread-forged")),
                ("mismatched_turn_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID].__setitem__("turn_id", "turn-forged")),
                ("mismatched_tool", lambda pl: pl["observation_bindings"][self.ROUTER_OID]["decision"].__setitem__("tool", "read_section")),
            ):
                bad_pl = deepcopy(e1["payload"])
                mutator(bad_pl)
                with ContinuityJournal(tmp / f"prof_app_{kind_name}", create=True) as store_m:
                    with self.subTest(append_mismatch=kind_name), self.assertRaises(ValueError):
                        store_m.append("EVENT", bad_pl)

            # (2c) Tampered journal reload (_reduce/_sources) rejects call_id collision & observation mismatches
            for tamper_name, mutator in (
                ("reload_dup_call_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID].__setitem__("call_id", read_section_cid)),
                ("reload_forged_call_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID].__setitem__("call_id", "chatcmpl-tool-forged-9999")),
                ("reload_forged_event_id", lambda pl: pl["observation_bindings"][self.ROUTER_OID]["decision"].__setitem__("event_id", "fco_forged_9999")),
                ("reload_both_obs_and_binding_forged_cid", lambda pl: (
                    pl["observation_bindings"][self.ROUTER_OID].__setitem__("call_id", "chatcmpl-tool-forged-9999"),
                    pl["observations"][self.ROUTER_OID]["data"].__setitem__("call_id", "chatcmpl-tool-forged-9999"),
                )),
            ):
                prof_rel = tmp / f"prof_rel_{tamper_name}"
                prof_rel.mkdir()
                bad_pl = deepcopy(e1["payload"])
                mutator(bad_pl)
                rebuilt = ContinuityJournal._envelope(e1["kind"], bad_pl, e1["seq"], e0["sha256"])
                (prof_rel / "goal-journal.jsonl").write_bytes((pos_lines[0] + "\n").encode("utf-8") + rebuilt)
                with self.subTest(reload_tamper=tamper_name), self.assertRaises(ValueError):
                    with ContinuityJournal(prof_rel):
                        pass


class AuditGuardrail1And2LifecycleTests(unittest.TestCase):
    """Gate G1-B1..B3 & Audit Guardrails 1-2: stage_answer verified resume + 4-entrypoint precedence unity."""

    def test_g1_b1_stage_answer_abandoned_vs_host_verified_resume(self):
        from research.goal_lifecycle import prior_turn_incomplete_reason

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with ContinuityJournal(tmp / "profile", create=True) as store:
                cid, ev = _make_native_and_candidate(tmp, turn_id="t10", call_id="c10", input_id="in10")
                store.append("EVENT", ev)
                pol = GuardedProjectionPolicy(mode="guarded_projection")

                # (a) Abandoned stage_answer (no Host resume verification flag, e.g. from old checkpoint) -> fail-closed
                abandoned = {"classification": "stage_answer", "delivery_complete": False, "advance_allowed": False, "state_recoverable": True}
                self.assertEqual(prior_turn_incomplete_reason(abandoned), "prior_turn_incomplete:stage_answer")
                dos_ab, tel_ab = store.guarded_view("thr-1", policy=pol, prior_entry_outcome=abandoned)
                self.assertEqual(dos_ab["heads"], [])
                self.assertEqual(tel_ab["effective_wire_arm"], "off")
                self.assertEqual(tel_ab["sidecar_effective_wire_arm"], "off")
                self.assertIn("prior_turn_incomplete:stage_answer", tel_ab["turn_suppression_reasons"])

                # (b) Unrecoverable stage_answer even with flag -> still fail-closed
                unrec = {**abandoned, "host_stage_resume_verified": True, "state_recoverable": False}
                self.assertEqual(prior_turn_incomplete_reason(unrec), "prior_turn_incomplete:stage_answer")

                # (c) Host-verified same-thread stage_answer resume (entry-outcome.json untouched on disk) -> exempt
                resumed = {**abandoned, "host_stage_resume_verified": True, "state_recoverable": True}
                self.assertIsNone(prior_turn_incomplete_reason(resumed))
                dos_res, tel_res = store.guarded_view("thr-1", policy=pol, prior_entry_outcome=resumed)
                self.assertEqual([h["candidate_id"] for h in dos_res["heads"]], [cid])
                self.assertEqual(tel_res["effective_wire_arm"], "on")
                self.assertEqual(tel_res["sidecar_effective_wire_arm"], "on")

                # (d) Other incomplete outcomes stay fail-closed even if flag forged
                for bad_cls in ("budget_stop", "resource_stop", "external_web_outage", "execution_failure", "task_incomplete", "external_interrupt"):
                    bad = {"classification": bad_cls, "delivery_complete": False, "advance_allowed": False, "state_recoverable": True, "host_stage_resume_verified": True}
                    self.assertEqual(prior_turn_incomplete_reason(bad), f"prior_turn_incomplete:{bad_cls}")

    def test_g1_b2_b3_four_entrypoint_precedence_unity_and_journal_reopen(self):
        import daily_goal_sidecar as sidecar
        from research.goal_lifecycle import evaluate_lifecycle

        def _append_native_user(native_path: Path, thread_id: str, turn_id: str, text: str) -> tuple[dict, dict]:
            msg = {"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]}}}
            line = json.dumps({"direction": "incoming", "message": msg}, ensure_ascii=False) + "\n"
            with native_path.open("a", encoding="utf-8") as f:
                f.write(line)
            raw = native_path.read_bytes()
            in_id = f"input:{turn_id}"
            text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            in_rec = {
                "object_id": in_id,
                "object_type": "workflow_request_input",
                "owner": "operator",
                "status": "registered",
                "source_object_ids": [],
                "source_event_ids": [f"ev-{turn_id}"],
                "metadata": {
                    "input_id": in_id,
                    "text": text,
                    "raw_text_sha256": text_sha,
                    "provenance": {"thread_id": thread_id, "turn_id": turn_id},
                    "host_input_origin": {"channel": "registered_user_entry", "input_id": in_id, "raw_text_sha256": text_sha},
                },
            }
            origin = {"path": str(native_path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "thread_id": thread_id, "turn_id": turn_id, "text_sha256": text_sha}
            return in_rec, origin

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            tid = "thr-unity"
            native_p = tmp / "app-server-events.jsonl"
            with ContinuityJournal(prof, create=True) as store:
                # 1. paused + artifact -> artifact_excluded beats paused!
                cid_pa, ev_pa = _make_native_and_candidate(
                    tmp, thread_id=tid, turn_id="t1", call_id="c1", input_id="in1",
                    text="Explain last turn artifact.", quote="last turn artifact", hypothesis="Explain artifact.", horizon="artifact",
                    native_path=native_p,
                )
                store.append("EVENT", ev_pa)
                store.record_lifecycle(cid_pa, "pause", basis="pause artifact candidate")

                # 2. shelved + expired_turn -> establish turn(t) then shelve with turn(t); at t+1 expired_turn beats shelved!
                u_se1 = "Single turn detour branch."
                in_se1, org_se1 = _append_native_user(native_p, tid, "t1-se1", u_se1)
                v_se1 = sidecar.validate_sidecar_proposal(
                    {"operation": "branch", "candidate_id": None, "parent_id": None, "horizon": "turn(t)", "summary": "Detour branch", "verbatim_quote": "Single turn detour", "shelved_topic": None, "standing_constraint": None},
                    user_request=u_se1, active_candidate_ids=set(),
                )
                r_se1 = sidecar.persist_sidecar_validation_to_journal(store=store, thread_id=tid, turn_id="t1-se1", user_request=u_se1, validation=v_se1, input_record=in_se1, input_origin=org_se1)
                u_se2 = "Shelve single turn detour now."
                in_se2, org_se2 = _append_native_user(native_p, tid, "t1-se2", u_se2)
                v_se2 = sidecar.validate_sidecar_proposal(
                    {"operation": "shelve", "candidate_id": r_se1["candidate_id"], "parent_id": None, "horizon": "turn(t)", "summary": "Shelve detour", "verbatim_quote": "Shelve single turn detour", "shelved_topic": "detour topic", "standing_constraint": None},
                    user_request=u_se2, active_candidate_ids={r_se1["candidate_id"]},
                )
                r_se2 = sidecar.persist_sidecar_validation_to_journal(store=store, thread_id=tid, turn_id="t1-se2", user_request=u_se2, validation=v_se2, input_record=in_se2, input_origin=org_se2)
                cid_se = r_se2["candidate_id"]

                # 3. shelved -> operator withdrawn -> withdrawn beats shelved (0 B tombstone)!
                u_sw1 = "Legacy sub-branch analysis."
                in_sw1, org_sw1 = _append_native_user(native_p, tid, "t1-sw1", u_sw1)
                v_sw1 = sidecar.validate_sidecar_proposal(
                    {"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Legacy branch", "verbatim_quote": "Legacy sub-branch", "shelved_topic": None, "standing_constraint": None},
                    user_request=u_sw1, active_candidate_ids=set(),
                )
                r_sw1 = sidecar.persist_sidecar_validation_to_journal(store=store, thread_id=tid, turn_id="t1-sw1", user_request=u_sw1, validation=v_sw1, input_record=in_sw1, input_origin=org_sw1)
                u_sw2 = "Shelve legacy sub-branch."
                in_sw2, org_sw2 = _append_native_user(native_p, tid, "t1-sw2", u_sw2)
                v_sw2 = sidecar.validate_sidecar_proposal(
                    {"operation": "shelve", "candidate_id": r_sw1["candidate_id"], "parent_id": None, "horizon": "open", "summary": "Shelve legacy", "verbatim_quote": "Shelve legacy sub-branch", "shelved_topic": "legacy sub-branch", "standing_constraint": None},
                    user_request=u_sw2, active_candidate_ids={r_sw1["candidate_id"]},
                )
                r_sw2 = sidecar.persist_sidecar_validation_to_journal(store=store, thread_id=tid, turn_id="t1-sw2", user_request=u_sw2, validation=v_sw2, input_record=in_sw2, input_origin=org_sw2)
                cid_sw = r_sw2["candidate_id"]
                store.record_lifecycle(cid_sw, "withdraw", basis="operator withdraw shelved item")

                # 4. open head surviving compaction + unlimited noops (non-refresh) + refine with shelved_topic
                u_op1 = "Build long-term macro liquidity framework."
                in_op1, org_op1 = _append_native_user(native_p, tid, "t1-op1", u_op1)
                v_op1 = sidecar.validate_sidecar_proposal(
                    {"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Macro liquidity framework", "verbatim_quote": "macro liquidity framework", "shelved_topic": None, "standing_constraint": None},
                    user_request=u_op1, active_candidate_ids=set(),
                )
                r_op1 = sidecar.persist_sidecar_validation_to_journal(store=store, thread_id=tid, turn_id="t1-op1", user_request=u_op1, validation=v_op1, input_record=in_op1, input_origin=org_op1)
                u_op2 = "Continue macro liquidity framework and shelve CDS sub-topic."
                in_op2, org_op2 = _append_native_user(native_p, tid, "t1-op2", u_op2)
                v_op2 = sidecar.validate_sidecar_proposal(
                    {"operation": "refine", "candidate_id": r_op1["candidate_id"], "parent_id": None, "horizon": "open", "summary": "Macro liquidity framework", "verbatim_quote": "shelve CDS sub-topic", "shelved_topic": "CDS sub-topic", "standing_constraint": None},
                    user_request=u_op2, active_candidate_ids={r_op1["candidate_id"]},
                )
                r_op2 = sidecar.persist_sidecar_validation_to_journal(store=store, thread_id=tid, turn_id="t1-op2", user_request=u_op2, validation=v_op2, input_record=in_op2, input_origin=org_op2)
                cid_open = r_op2["candidate_id"]

                _append_turn(store, tid, "t1", "input:t1-op2")
                _append_turn(store, tid, "t2", "in-t2")
                _append_turn(store, tid, "t3", "in-t3")
                pair = build_paired_compaction_record(store, tid, raw_summary="Summary after turn 3", turn_index=3)
                store.record_compaction(tid, pair)
                _append_turn(store, tid, "t4", "in-t4")

            # Reopen fresh Journal from disk and check ALL 3 Journal entrypoints + SidecarGoalState!
            with ContinuityJournal(prof, create=False) as reopened:
                pol = GuardedProjectionPolicy(mode="guarded_projection", max_unconfirmed_age_turns=1, max_unconfirmed_compactions=1)
                dos, tel = reopened.guarded_view(tid, policy=pol, current_turn=4)
                lc = evaluate_lifecycle(reopened, tid, policy=pol, current_turn=4, current_compactions=1)
                j_state = sidecar.extract_journal_goal_state(reopened, tid, current_turn=4, current_compactions=1, for_next_turn=False, verify_sources=True)
                j_act, j_sh = sidecar._extract_journal_sidecar_heads(reopened, tid, current_turn=4, current_compactions=1, for_next_turn=False, verify_sources=True)

                # Step A exclusions strictly match across all Journal entrypoints
                self.assertEqual(lc[cid_pa]["status"], "artifact_excluded")
                self.assertEqual(lc[cid_se]["status"], "expired_turn")
                self.assertEqual(lc[cid_sw]["status"], "withdrawn")
                self.assertEqual(lc[cid_open]["status"], "active_candidate")

                self.assertEqual([h["candidate_id"] for h in dos["heads"]], [cid_open])
                self.assertEqual([h["candidate_id"] for h in j_act], [cid_open])
                self.assertEqual([h["candidate_id"] for h in j_state["active_heads"]], [cid_open])
                # Only derived refine+shelved_topic survives in shelved_heads (pa/se/sw ALL excluded!)
                self.assertEqual([h["candidate_id"] for h in j_sh], [f"{cid_open}:shelved"])
                self.assertEqual([h["candidate_id"] for h in tel["projected_shelved_heads"]], [f"{cid_open}:shelved"])
                # open survived compaction & turns without refreshing last_reaffirmed_turn
                self.assertEqual(tel["projected_heads"][0]["compactions_crossed"], 1)
                self.assertEqual(tel["projected_heads"][0]["age_turns"], 4)
                self.assertEqual(tel["projected_heads"][0]["last_reaffirmed_turn"], 0)

            # 4th entrypoint: SidecarGoalState obeys identical Step A -> Step B precedence!
            sm = sidecar.SidecarGoalState(thread_id=tid)
            sm.advance_turn()
            sm._heads["pa"] = sidecar.SidecarHead("pa", "art", "q", "artifact(t-1)", "paused", 1, 1, 0, 0, operation="branch")
            sm._heads["se"] = sidecar.SidecarHead("se", "detour", "q", "turn(t)", "shelved_do_not_resume", 1, 1, 0, 0, shelved_topic="detour", operation="shelve")
            sm._heads["sw"] = sidecar.SidecarHead("sw", "legacy", "q", "open", "shelved_do_not_resume", 1, 1, 0, 0, shelved_topic="legacy", operation="shelve")
            sm._heads["op"] = sidecar.SidecarHead("op", "macro", "q", "open", "active_candidate", 1, 1, 0, 0, operation="establish")
            sm.withdraw("sw")
            sm.advance_turn()
            sm.record_compaction()
            # noop does not refresh last_updated_turn / last_updated_compactions
            sm.apply_validated_proposal({"operation": "noop", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "", "verbatim_quote": "", "shelved_topic": None, "standing_constraint": None})
            self.assertEqual([h.candidate_id for h in sm.active_heads()], ["op"])
            self.assertEqual(sm.shelved_heads(), [])
            self.assertEqual(sm._heads["op"].last_updated_turn, 1)
            self.assertEqual(sm._heads["op"].last_updated_compactions, 0)

    def test_audit_ce4_string_state_recoverable_false_on_completed_checkpoint_rejected(self):
        """Audit Counterexample 4.1: Resuming from a completed CPU checkpoint while caller passes
        stage_answer + string state_recoverable='false' MUST NOT coerce to bool True or set
        host_stage_resume_verified=True; turn MUST remain fail-closed suppressed!
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "cpu-profiles" / "ce4_stage_resume"
            home.mkdir(parents=True)
            ws = home / "workspace"
            ws.mkdir()
            (ws / "index.md").write_text("# CPU fixture\n", encoding="utf-8")

            old_p = dict(study.P)
            server = study.cpu_server()
            try:
                with patch.object(study, "B", root), \
                     patch.object(study, "CPU", True), \
                     patch.object(study, "CPU_RUN_NAME", "pilot-cpu-ce4"), \
                     patch.object(study, "PHASE", "human-input"), \
                     patch.object(study, "ARM", "on"), \
                     patch.object(study, "INPUT_ORIGIN", "cpu_fixture"), \
                     patch.object(study, "GOAL_PROJECTION_MODE", "guarded_projection"), \
                     patch.object(study, "GOAL_PROJECTION_POLICY", GuardedProjectionPolicy(mode="guarded_projection")):
                    study.P["source_root"] = str(ws)
                    out1 = home / "runs" / "turn-01"
                    r1 = study.run_from(None, out1, "CPU fixture turn 1: form candidate.", None, mode="form_fixture")
                    self.assertEqual(r1["classification"], "completed")
                    study.dump(out1 / "entry-outcome.json", {"classification": "completed", "advance_allowed": True, "delivery_complete": True, "state_recoverable": True})

                    out2 = home / "runs" / "turn-02"
                    spoofed = {"classification": "stage_answer", "delivery_complete": False, "advance_allowed": False, "state_recoverable": "false"}
                    study.run_from(out1, out2, "CPU fixture turn 2: spoofed stage_answer.", None, prior_entry_outcome=spoofed)
                    obs2 = json.loads((out2 / "goal-turn-observability.json").read_text(encoding="utf-8"))
                    self.assertNotEqual(obs2["prior_entry_outcome"].get("host_stage_resume_verified"), True)
                    self.assertEqual(obs2["prior_entry_outcome"].get("state_recoverable"), "false")
                    tel2 = [json.loads(l) for l in (out2 / "goal-projection-telemetry.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                    self.assertEqual(tel2[0]["effective_wire_arm"], "off")
                    self.assertIn("prior_turn_incomplete:stage_answer", tel2[0]["turn_suppression_reasons"])
            finally:
                study.P.clear()
                study.P.update(old_p)
                server.shutdown()
                server.server_close()

    def test_audit_ce5_derived_shelved_horizon_and_missing_native_source_4_entrypoint_unity(self):
        """Audit Counterexamples 5.1 & 5.2:
        (5.1) Applying set_horizon('artifact' or expired 'turn') to a refine+shelved_topic record MUST
              exclude BOTH the main record AND its derived ':shelved' item across all entrypoints after reopen,
              while a separate legitimate open+refine keeps its derived ':shelved' intact!
        (5.2) Removing native source in a temp copy -> evaluate_candidates, evaluate_lifecycle, AND
              extract_journal_goal_state(verify_sources=True) ALL agree (source_unverified, 0 active, 0 shelved)!
        """
        import shutil
        import daily_goal_sidecar as sidecar
        from research.goal_lifecycle import evaluate_lifecycle

        def _mk_native(native_path: Path, thread_id: str, turn_id: str, text: str) -> tuple[dict, dict]:
            msg = {"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]}}}
            with native_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"direction": "incoming", "message": msg}, ensure_ascii=False) + "\n")
            raw = native_path.read_bytes()
            in_id = f"input:{turn_id}"
            tsha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            in_rec = {
                "object_id": in_id, "object_type": "workflow_request_input", "owner": "operator", "status": "registered",
                "source_object_ids": [], "source_event_ids": [f"ev-{turn_id}"],
                "metadata": {"input_id": in_id, "text": text, "raw_text_sha256": tsha,
                             "provenance": {"thread_id": thread_id, "turn_id": turn_id},
                             "host_input_origin": {"channel": "registered_user_entry", "input_id": in_id, "raw_text_sha256": tsha}},
            }
            org = {"path": str(native_path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "thread_id": thread_id, "turn_id": turn_id, "text_sha256": tsha}
            return in_rec, org

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            tid = "thr-ce5"
            native_p = tmp / "app-server-events.jsonl"
            with ContinuityJournal(prof, create=True) as store:
                # Track 1 (artifact horizon on refine+shelved_topic -> derived Oracle CDS :shelved MUST be excluded)
                u1, u2 = "Track 1 SOXX and Oracle CDS.", "Track 1 focus SOXX, shelve Oracle CDS."
                in1, o1 = _mk_native(native_p, tid, "t1a", u1)
                r1 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1a", user_request=u1,
                    validation=sidecar.validate_sidecar_proposal({"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Track 1 SOXX", "verbatim_quote": "SOXX and Oracle CDS", "shelved_topic": None, "standing_constraint": None}, user_request=u1, active_candidate_ids=set()),
                    input_record=in1, input_origin=o1,
                )
                in2, o2 = _mk_native(native_p, tid, "t1b", u2)
                r2 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1b", user_request=u2,
                    validation=sidecar.validate_sidecar_proposal({"operation": "refine", "candidate_id": r1["candidate_id"], "parent_id": None, "horizon": "open", "summary": "Track 1 focus SOXX", "verbatim_quote": "shelve Oracle CDS", "shelved_topic": "Oracle CDS", "standing_constraint": None}, user_request=u2, active_candidate_ids={r1["candidate_id"]}),
                    input_record=in2, input_origin=o2,
                )
                cid_art = r2["candidate_id"]
                store.record_lifecycle(cid_art, "set_horizon", basis="demote to artifact", horizon="artifact")

                # Track 2 (expired turn horizon on refine+shelved_topic -> derived DXY :shelved MUST be excluded at turn 2)
                u3, u4 = "Track 2 NDX and DXY.", "Track 2 focus NDX, shelve DXY."
                in3, o3 = _mk_native(native_p, tid, "t1c", u3)
                r3 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1c", user_request=u3,
                    validation=sidecar.validate_sidecar_proposal({"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Track 2 NDX", "verbatim_quote": "NDX and DXY", "shelved_topic": None, "standing_constraint": None}, user_request=u3, active_candidate_ids=set()),
                    input_record=in3, input_origin=o3,
                )
                in4, o4 = _mk_native(native_p, tid, "t1d", u4)
                r4 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1d", user_request=u4,
                    validation=sidecar.validate_sidecar_proposal({"operation": "refine", "candidate_id": r3["candidate_id"], "parent_id": None, "horizon": "open", "summary": "Track 2 focus NDX", "verbatim_quote": "shelve DXY", "shelved_topic": "DXY", "standing_constraint": None}, user_request=u4, active_candidate_ids={r3["candidate_id"]}),
                    input_record=in4, input_origin=o4,
                )
                cid_trn = r4["candidate_id"]
                store.record_lifecycle(cid_trn, "set_horizon", basis="demote to turn", horizon="turn")

                # Track 3 (legitimate open refine+shelved_topic -> derived Gold :shelved MUST survive!)
                u5, u6 = "Track 3 Macro and Gold.", "Track 3 focus Macro, shelve Gold."
                in5, o5 = _mk_native(native_p, tid, "t1e", u5)
                r5 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1e", user_request=u5,
                    validation=sidecar.validate_sidecar_proposal({"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Track 3 Macro", "verbatim_quote": "Macro and Gold", "shelved_topic": None, "standing_constraint": None}, user_request=u5, active_candidate_ids=set()),
                    input_record=in5, input_origin=o5,
                )
                in6, o6 = _mk_native(native_p, tid, "t1f", u6)
                r6 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1f", user_request=u6,
                    validation=sidecar.validate_sidecar_proposal({"operation": "refine", "candidate_id": r5["candidate_id"], "parent_id": None, "horizon": "open", "summary": "Track 3 focus Macro", "verbatim_quote": "shelve Gold", "shelved_topic": "Gold", "standing_constraint": None}, user_request=u6, active_candidate_ids={r5["candidate_id"]}),
                    input_record=in6, input_origin=o6,
                )
                cid_ok = r6["candidate_id"]

                _append_turn(store, tid, "t1", "input:t1f")
                _append_turn(store, tid, "t2", "in-t2")

            # (5.1) Reopen and verify ALL entrypoints exclude cid_art:shelved & cid_trn:shelved while keeping cid_ok:shelved!
            with ContinuityJournal(prof, create=False) as reopened:
                pol = GuardedProjectionPolicy(mode="guarded_projection")
                dos, tel = reopened.guarded_view(tid, policy=pol, current_turn=2)
                lc = evaluate_lifecycle(reopened, tid, policy=pol, current_turn=2)
                j_st = sidecar.extract_journal_goal_state(reopened, tid, current_turn=2, for_next_turn=False, verify_sources=True)
                self.assertEqual(lc[cid_art]["status"], "artifact_excluded")
                self.assertEqual(lc[cid_trn]["status"], "expired_turn")
                self.assertEqual(lc[cid_ok]["status"], "active_candidate")
                self.assertEqual([h["candidate_id"] for h in dos["heads"]], [cid_ok])
                self.assertEqual([h["candidate_id"] for h in tel["projected_shelved_heads"]], [f"{cid_ok}:shelved"])
                self.assertEqual([h["candidate_id"] for h in j_st["active_heads"]], [cid_ok])
                self.assertEqual([h["candidate_id"] for h in j_st["shelved_heads"]], [f"{cid_ok}:shelved"])

            # (5.2) Strip native source in temp copy -> evaluate_candidates, evaluate_lifecycle, AND strict extractor ALL agree!
            prof_copy = tmp / "profile_no_native"
            shutil.copytree(prof, prof_copy)
            native_p.unlink()
            with ContinuityJournal(prof_copy, create=False) as reopened_missing:
                pol = GuardedProjectionPolicy(mode="guarded_projection")
                dos_m, tel_m = reopened_missing.guarded_view(tid, policy=pol, current_turn=2)
                lc_m = evaluate_lifecycle(reopened_missing, tid, policy=pol, current_turn=2)
                j_st_m = sidecar.extract_journal_goal_state(reopened_missing, tid, current_turn=2, for_next_turn=False, verify_sources=True)
                self.assertEqual(lc_m[cid_ok]["status"], "source_unverified")
                self.assertEqual(dos_m["heads"], [])
                self.assertEqual(tel_m["projected_heads"], [])
                self.assertEqual(tel_m["projected_shelved_heads"], [])
                self.assertEqual(j_st_m["active_heads"], [])
                self.assertEqual(j_st_m["shelved_heads"], [])

    def test_audit_r3_forged_resume_flag_and_selective_unverified_reopen_source(self):
        """Audit R3 Counterexamples 3a & 4:
        (3a) Formal study.run_from() on a disk-completed checkpoint while caller passes BOTH
             state_recoverable=True AND host_stage_resume_verified=True MUST overwrite to
             host_stage_resume_verified=False and fail-closed suppress!
        (4)  Selectively stripping ONLY the reopen turn's native source while keeping the original
             shelve's native source intact MUST NOT allow the source_unverified reopen record to
             suppress the verified original shelved reminder across ALL 4 entrypoints + reopen!
        """
        import shutil
        import daily_goal_sidecar as sidecar
        from research.goal_lifecycle import evaluate_lifecycle

        # --- (3a) Forged host_stage_resume_verified=True + state_recoverable=True on disk-completed checkpoint ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "cpu-profiles" / "r3_forged_flag"
            home.mkdir(parents=True)
            ws = home / "workspace"
            ws.mkdir()
            (ws / "index.md").write_text("# CPU fixture\n", encoding="utf-8")

            old_p = dict(study.P)
            server = study.cpu_server()
            try:
                with patch.object(study, "B", root), \
                     patch.object(study, "CPU", True), \
                     patch.object(study, "CPU_RUN_NAME", "pilot-cpu-r3-forged"), \
                     patch.object(study, "PHASE", "human-input"), \
                     patch.object(study, "ARM", "on"), \
                     patch.object(study, "INPUT_ORIGIN", "cpu_fixture"), \
                     patch.object(study, "GOAL_PROJECTION_MODE", "guarded_projection"), \
                     patch.object(study, "GOAL_PROJECTION_POLICY", GuardedProjectionPolicy(mode="guarded_projection")):
                    study.P["source_root"] = str(ws)
                    out1 = home / "runs" / "turn-01"
                    r1 = study.run_from(None, out1, "CPU fixture turn 1: form candidate.", None, mode="form_fixture")
                    self.assertEqual(r1["classification"], "completed")
                    study.dump(out1 / "entry-outcome.json", {"classification": "completed", "advance_allowed": True, "delivery_complete": True, "state_recoverable": True})

                    out2 = home / "runs" / "turn-02"
                    forged = {"classification": "stage_answer", "delivery_complete": False, "advance_allowed": False, "state_recoverable": True, "host_stage_resume_verified": True}
                    study.run_from(out1, out2, "CPU fixture turn 2: forged verified flag.", None, prior_entry_outcome=forged)
                    obs2 = json.loads((out2 / "goal-turn-observability.json").read_text(encoding="utf-8"))
                    self.assertIs(obs2["prior_entry_outcome"].get("host_stage_resume_verified"), False)
                    tel2 = [json.loads(l) for l in (out2 / "goal-projection-telemetry.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                    self.assertEqual(tel2[0]["effective_wire_arm"], "off")
                    self.assertEqual(tel2[0]["sidecar_effective_wire_arm"], "off")
                    self.assertIn("prior_turn_incomplete:stage_answer", tel2[0]["turn_suppression_reasons"])
            finally:
                study.P.clear()
                study.P.update(old_p)
                server.shutdown()
                server.server_close()

        # --- (4) Selective corruption of ONLY the reopen turn's native source ---
        def _mk_native(native_path: Path, thread_id: str, turn_id: str, text: str) -> tuple[dict, dict]:
            msg = {"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]}}}
            with native_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"direction": "incoming", "message": msg}, ensure_ascii=False) + "\n")
            raw = native_path.read_bytes()
            in_id = f"input:{turn_id}"
            tsha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            in_rec = {
                "object_id": in_id, "object_type": "workflow_request_input", "owner": "operator", "status": "registered",
                "source_object_ids": [], "source_event_ids": [f"ev-{turn_id}"],
                "metadata": {"input_id": in_id, "text": text, "raw_text_sha256": tsha,
                             "provenance": {"thread_id": thread_id, "turn_id": turn_id},
                             "host_input_origin": {"channel": "registered_user_entry", "input_id": in_id, "raw_text_sha256": tsha}},
            }
            org = {"path": str(native_path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "thread_id": thread_id, "turn_id": turn_id, "text_sha256": tsha}
            return in_rec, org

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            prof = tmp / "profile"
            tid = "thr-r3-sel"
            native_orig = tmp / "native-orig.jsonl"
            native_reopen = tmp / "native-reopen.jsonl"
            with ContinuityJournal(prof, create=True) as store:
                # Establish + direct shelve on native_orig (stays intact!)
                u1 = "研究 Oracle CDS 与信用风险。"
                in1, o1 = _mk_native(native_orig, tid, "t1", u1)
                r1 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request=u1,
                    validation=sidecar.validate_sidecar_proposal({"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Oracle CDS", "verbatim_quote": "研究 Oracle CDS", "shelved_topic": None, "standing_constraint": None}, user_request=u1, active_candidate_ids=set()),
                    input_record=in1, input_origin=o1,
                )
                u2 = "先搁置 Oracle CDS 数据。"
                in2, o2 = _mk_native(native_orig, tid, "t2", u2)
                r2 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request=u2,
                    validation=sidecar.validate_sidecar_proposal({"operation": "shelve", "candidate_id": r1["candidate_id"], "parent_id": None, "horizon": "open", "summary": "搁置 Oracle CDS", "verbatim_quote": "搁置 Oracle CDS 数据", "shelved_topic": "Oracle CDS 数据", "standing_constraint": None}, user_request=u2, active_candidate_ids={r1["candidate_id"]}),
                    input_record=in2, input_origin=o2,
                )
                cid_sh = r2["candidate_id"]
                # Also establish + refine+shelved_topic on native_orig (stays intact!)
                u3 = "研究 SOXX 与 DXY 指数。"
                in3, o3 = _mk_native(native_orig, tid, "t3", u3)
                r3 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t3", user_request=u3,
                    validation=sidecar.validate_sidecar_proposal({"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "SOXX 与 DXY", "verbatim_quote": "SOXX 与 DXY", "shelved_topic": None, "standing_constraint": None}, user_request=u3, active_candidate_ids=set()),
                    input_record=in3, input_origin=o3,
                )
                u4 = "聚焦 SOXX，搁置 DXY 指数。"
                in4, o4 = _mk_native(native_orig, tid, "t4", u4)
                r4 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t4", user_request=u4,
                    validation=sidecar.validate_sidecar_proposal({"operation": "refine", "candidate_id": r3["candidate_id"], "parent_id": None, "horizon": "open", "summary": "聚焦 SOXX", "verbatim_quote": "搁置 DXY 指数", "shelved_topic": "DXY 指数", "standing_constraint": None}, user_request=u4, active_candidate_ids={r3["candidate_id"]}),
                    input_record=in4, input_origin=o4,
                )
                cid_ref = r4["candidate_id"]
                # Reopen turn on SEPARATE native_reopen file (will be stripped in temp copy!)
                u5 = "把 Oracle CDS 重新纳入模型。把 DXY 指数重新纳入模型。"
                in5, o5 = _mk_native(native_reopen, tid, "t5", u5)
                r5 = sidecar.persist_sidecar_validation_to_journal(
                    store=store, thread_id=tid, turn_id="t5", user_request=u5,
                    validation=sidecar.validate_sidecar_proposal({"operation": "refine", "candidate_id": cid_ref, "parent_id": None, "horizon": "open", "summary": "重新纳入 Oracle CDS 与 DXY 指数", "verbatim_quote": "把 Oracle CDS 重新纳入模型", "shelved_topic": None, "standing_constraint": None}, user_request=u5, active_candidate_ids={cid_ref}),
                    input_record=in5, input_origin=o5,
                )
                cid_ro = r5["candidate_id"]
                self.assertEqual(len(r5["reopened_shelved"]), 2)

            # Before stripping native_reopen: reopen record is verified -> both shelved cleared
            with ContinuityJournal(prof, create=False) as re_ok:
                st_ok = sidecar.extract_journal_goal_state(re_ok, tid, for_next_turn=False, verify_sources=True)
                self.assertEqual(st_ok["shelved_heads"], [])

            # Strip ONLY native_reopen in temp copy while keeping native_orig 100% intact!
            prof_copy = tmp / "profile_reopen_stripped"
            shutil.copytree(prof, prof_copy)
            native_reopen.unlink()
            with ContinuityJournal(prof_copy, create=False) as re_corrupt:
                pol = GuardedProjectionPolicy(mode="guarded_projection")
                _, tel = re_corrupt.guarded_view(tid, policy=pol)
                lc = evaluate_lifecycle(re_corrupt, tid, policy=pol)
                j_st = sidecar.extract_journal_goal_state(re_corrupt, tid, for_next_turn=False, verify_sources=True)
                _, j_sh = sidecar._extract_journal_sidecar_heads(re_corrupt, tid, for_next_turn=False, verify_sources=True)

                # Reopen record is source_unverified; verified original shelved reminders MUST remain active/approved!
                self.assertEqual(lc[cid_ro]["status"], "source_unverified")
                self.assertEqual(lc[cid_sh]["status"], "shelved")
                self.assertEqual(set(h["candidate_id"] for h in tel["projected_shelved_heads"]), {cid_sh, f"{cid_ref}:shelved"})
                self.assertEqual(set(h["candidate_id"] for h in j_st["shelved_heads"]), {cid_sh, f"{cid_ref}:shelved"})
                self.assertEqual(set(h["candidate_id"] for h in j_sh), {cid_sh, f"{cid_ref}:shelved"})

                # Audit R4 Counterexample 2: Next formal post-turn sidecar call on THIS SAME reopened Journal
                # MUST use strict verify_sources=True so active_heads excludes the source_unverified reopen
                # record ('重新纳入 Oracle CDS') AND shelved_heads STILL carries the verified Oracle CDS reminder!
                captured_sidecar_req = {}
                def _capture_client(req_payload):
                    captured_sidecar_req["payload"] = req_payload
                    return {"id": "cap-r4", "status": "completed", "output_text": json.dumps({
                        "operation": "noop", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "", "verbatim_quote": "", "shelved_topic": None, "standing_constraint": None,
                    })}
                u6 = "继续核对当前主线。"
                in6, o6 = _mk_native(native_orig, tid, "t6", u6)
                sidecar.run_post_turn_sidecar_for_journal(
                    store=re_corrupt, thread_id=tid, turn_id="t6", user_request=u6,
                    assistant_final_text="ok", out_dir=tmp / "out_r4_post", base_url="http://127.0.0.1:1",
                    model="mock", client=_capture_client, input_record=in6, input_origin=o6,
                )
                self.assertIn("payload", captured_sidecar_req)
                sc_user_payload = json.loads(captured_sidecar_req["payload"]["input"][1]["content"][0]["text"])
                for ah in sc_user_payload["active_heads"]:
                    self.assertNotIn("重新纳入 Oracle CDS", ah.get("summary", ""))
                    self.assertNotEqual(ah.get("candidate_id"), cid_ro)
                self.assertTrue(
                    any("Oracle CDS" in (sh.get("shelved_topic") or "") for sh in sc_user_payload["shelved_heads"]),
                    f"Expected verified Oracle CDS in sidecar input shelved_heads, got {sc_user_payload['shelved_heads']}",
                )


if __name__ == "__main__":
    unittest.main()

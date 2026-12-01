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

                # Silent aging past max_unconfirmed_age_turns=2 (current_turn=4 -> age=3 > 2) -> unconfirmed_aged
                dos_a, tel_a = store.guarded_view("thr-1", policy=pol, current_turn=4)
                self.assertEqual(dos_a["heads"], [])
                self.assertEqual(tel_a["effective_wire_arm"], "off")
                self.assertEqual(tel_a["suppressed_heads"][0]["status"], "unconfirmed_aged")
                self.assertTrue(tel_a["suppressed_heads"][0]["needs_operator_reaffirmation"])
                # Immutable journal version untouched!
                self.assertEqual(json.dumps(store.versions[cid1], sort_keys=True), orig_version_snapshot)

                # Compaction crossing without reaffirm -> unconfirmed_aged
                store.record_lifecycle(cid1, "reaffirm", basis="fresh before compact", turn_index=4)
                pair = build_paired_compaction_record(store, "thr-1", raw_summary="【待完成工作】1. 继续分析", turn_index=4)
                store.record_compaction("thr-1", pair)
                dos_c, tel_c = store.guarded_view("thr-1", policy=pol, current_turn=4)
                self.assertEqual(dos_c["heads"], [])
                self.assertEqual(tel_c["suppressed_heads"][0]["status"], "unconfirmed_aged")
                self.assertEqual(tel_c["suppressed_heads"][0]["compactions_crossed"], 1)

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

if __name__ == "__main__":
    unittest.main()

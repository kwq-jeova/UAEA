"""Pure-CPU Gate G2 Test Suite (G2-01..G2-10) for M5 Cross-Session Goal Exposure & Isolation.

Verifies end-to-end:
  Session A ContinuityJournal -> export_cross_session_bundle -> fresh Session B import_cross_session_bundle
  -> disk close & reopen -> study.Capture._restore() outbound wire builder -> inspect_outbound_goal_projection(q).

Zero GPU / :8003 calls. Zero edits to daily_goal_sidecar.py (157720fa...) or daily_cf3_projection.py (bc353d06...).
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

DAILY_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = DAILY_DIR.parent.parent
REPO_ROOT = SCRIPTS_DIR.parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR), str(DAILY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import daily_goal_sidecar as sidecar
import pilot
import study
from research.goal_continuity import (
    ContinuityJournal,
    export_cross_session_bundle,
    import_cross_session_bundle,
    record_item_revocation,
)
from research.goal_lifecycle import (
    GuardedProjectionPolicy,
    evaluate_candidates,
    evaluate_lifecycle,
)
from test_daily_cf3_prefix_cache import _base_request, _make_capture, _make_runtime_blocks
from test_daily_goal_lifecycle import _append_turn

EXPECTED_SIDECAR_SHA256 = "157720fae1f116eadb925616e0a7e06ec5af09605f71fa6be66d9b4ef7dc9e0e"
EXPECTED_CF3_SHA256 = "bc353d06b5f665a54b742e4ccb740da00159a3f00995377a4e32b7aa1960138d"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _append_native_user_message(native_path: Path, thread_id: str, turn_id: str, text: str) -> None:
    msg = {
        "method": "item/completed",
        "params": {
            "threadId": thread_id,
            "turnId": turn_id,
            "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]},
        },
    }
    native_path.parent.mkdir(parents=True, exist_ok=True)
    with native_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"direction": "incoming", "message": msg}, ensure_ascii=False) + "\n")


def _make_verified_journal_input(
    native_path: Path, thread_id: str, turn_id: str, input_id: str, text: str
) -> tuple[dict, dict]:
    _append_native_user_message(native_path, thread_id, turn_id, text)
    raw = native_path.read_bytes()
    tsha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rec = {
        "object_id": input_id,
        "object_type": "workflow_request_input",
        "owner": "wf-m5-test",
        "status": "active",
        "source_object_ids": [],
        "source_event_ids": ["ev-" + turn_id],
        "metadata": {
            "input_id": input_id,
            "text": text,
            "raw_text_sha256": tsha,
            "provenance": {"thread_id": thread_id, "turn_id": turn_id},
            "host_input_origin": {
                "channel": "registered_user_entry",
                "input_id": input_id,
                "raw_text_sha256": tsha,
            },
        },
    }
    org = {
        "path": str(native_path.resolve()),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "thread_id": thread_id,
        "turn_id": turn_id,
        "text_sha256": tsha,
    }
    return rec, org


def _persist_route_b_turn(
    store: ContinuityJournal,
    native_path: Path,
    *,
    thread_id: str,
    turn_id: str,
    user_request: str,
    proposal: dict,
) -> dict:
    """Persist a verified Route B sidecar turn through untouched daily_goal_sidecar.py."""
    input_id = f"in-{thread_id}-{turn_id}"
    input_rec, input_org = _make_verified_journal_input(
        native_path, thread_id, turn_id, input_id, user_request
    )
    cur_state = sidecar.extract_journal_goal_state(
        store, thread_id, verify_sources=True, native_fallback=native_path
    )
    active_ids = {h["candidate_id"] for h in cur_state["active_heads"]}
    known_ids = active_ids | {h["candidate_id"] for h in cur_state["shelved_heads"]}
    prop_full = {
        "candidate_id": proposal.get("parent_id") if proposal.get("operation") == "refine" else None,
        **proposal,
    }
    raw_resp = json.dumps(prop_full, ensure_ascii=False)
    val = sidecar.validate_sidecar_proposal(
        raw_resp,
        user_request=user_request,
        active_candidate_ids=active_ids,
        known_candidate_ids=known_ids,
    )
    assert val.valid, f"Sidecar proposal validation failed: {val!r} ({proposal})"
    persisted = sidecar.persist_sidecar_validation_to_journal(
        store=store,
        thread_id=thread_id,
        turn_id=turn_id,
        user_request=user_request,
        validation=val,
        input_record=input_rec,
        input_origin=input_org,
        verify_sources=True,
        native_fallback=native_path,
    )
    assert persisted.get("persisted") is True, f"Persist failed: {persisted}"
    persisted["input_id"] = input_id
    return persisted


def _runtime_blocks_for_capture(tid: str, input_id: str, user_text: str) -> dict[str, dict[str, str]]:
    blocks = _make_runtime_blocks(user_text=user_text)
    gv = json.loads(blocks["uaea.goal_hypotheses"]["value"])
    gv["thread_id"] = tid
    blocks["uaea.goal_hypotheses"]["value"] = json.dumps(gv, ensure_ascii=False)
    sem = json.loads(blocks["uaea.semantic_state_projection"]["value"])
    sem["thread_id"] = tid
    blocks["uaea.semantic_state_projection"]["value"] = json.dumps(sem, ensure_ascii=False)
    cur = json.loads(blocks["uaea.current_user_request"]["value"])
    cur["input_id"] = input_id
    blocks["uaea.current_user_request"]["value"] = json.dumps(cur, ensure_ascii=False)
    return blocks


def _make_req_for_capture(user_text: str) -> dict:
    return _base_request(
        [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": user_text}],
            }
        ]
    )


def _run_capture_restore(
    out_dir: Path,
    store: ContinuityJournal,
    thread_id: str,
    user_text: str,
    *,
    mode: str = "guarded_projection",
    input_id: str = "in-b1",
    compact: bool = False,
) -> tuple[dict, dict, dict, dict]:
    cap = _make_capture(
        out_dir,
        arm="off",
        blocks=_runtime_blocks_for_capture(thread_id, input_id, user_text),
        thread_id=thread_id,
    )
    cap.goal_store = store
    cap.goal_policy = GuardedProjectionPolicy(mode=mode)
    cap.goal_lock_mode = None
    cap.goal_sidecar_enabled = True
    cap.cf3_enabled = True
    q_in = _make_req_for_capture(user_text)
    if compact:
        q_in["compact"] = True
    q_out, _ = cap._restore(q_in)
    proof = json.loads((out_dir / f"projection-proof-{cap.count}.json").read_text(encoding="utf-8"))
    audit = proof["final_outbound_goal_audit"]
    return q_out, cap.last_goal_telemetry, proof, audit


def _build_session_a_mixed_bundle(root: Path, *, expected_target_thread_id: str | None = None) -> dict:
    """Create verified Session A journal + native log and export a mixed-scope cross-session bundle.

    Contains:
      - H_main (cross_session_eligible open active head)
      - S_cross = f"{H_main}:shelved" (cross_session_eligible shelved topic: "CDS 数据")
      - C_cross (cross_session_eligible standing constraint clause)
      - C_local (session_only standing constraint clause via "本次会话" marker)
      - H_local (session_only open active head via explicit session_only_ids override)
    """
    dir_a = root / "session_a"
    dir_a.mkdir(parents=True, exist_ok=True)
    native_a = dir_a / "app-server-events.jsonl"
    thread_a = "thr-session-a"

    with ContinuityJournal(dir_a / "profile", create=True) as st_a:
        # Turn 1: establish mainline + 1 cross-session constraint + 1 session-only constraint
        u1 = "请围绕宁德时代估值与自由现金流模型展开研究；所有结论用人民币口径并附财报出处；本会话所有表格统一用三列简表格式。"
        p1 = _persist_route_b_turn(
            st_a,
            native_a,
            thread_id=thread_a,
            turn_id="turn-a1",
            user_request=u1,
            proposal={
                "operation": "establish",
                "horizon": "open",
                "summary": "围绕宁德时代估值与自由现金流模型展开研究",
                "verbatim_quote": "请围绕宁德时代估值与自由现金流模型展开研究",
                "parent_id": None,
                "shelved_topic": None,
                "standing_constraint": "所有结论用人民币口径并附财报出处；本会话所有表格统一用三列简表格式",
            },
        )
        cid_a1 = p1["candidate_id"]
        _append_turn(st_a, thread_a, "turn-a1", p1["input_id"])

        # Turn 2: refine mainline + shelve "CDS 数据"
        u2 = "继续完善宁德时代自由现金流模型，先把 CDS 数据搁置暂不分析。"
        p2 = _persist_route_b_turn(
            st_a,
            native_a,
            thread_id=thread_a,
            turn_id="turn-a2",
            user_request=u2,
            proposal={
                "operation": "refine",
                "horizon": "open",
                "summary": "完善宁德时代估值与自由现金流模型",
                "verbatim_quote": "继续完善宁德时代自由现金流模型",
                "parent_id": cid_a1,
                "shelved_topic": "CDS 数据",
                "standing_constraint": None,
            },
        )
        h_main = p2["candidate_id"]
        s_cross = f"{h_main}:shelved"
        _append_turn(st_a, thread_a, "turn-a2", p2["input_id"])

        # Turn 3: branch a second open head H_local (marked session_only via explicit session_only_ids)
        u3 = "另外新建一条临时分支用于整理内部备忘清单。"
        p3 = _persist_route_b_turn(
            st_a,
            native_a,
            thread_id=thread_a,
            turn_id="turn-a3",
            user_request=u3,
            proposal={
                "operation": "branch",
                "horizon": "open",
                "summary": "整理内部备忘清单",
                "verbatim_quote": "另外新建一条临时分支用于整理内部备忘清单",
                "parent_id": None,
                "shelved_topic": None,
                "standing_constraint": None,
            },
        )
        h_local = p3["candidate_id"]
        _append_turn(st_a, thread_a, "turn-a3", p3["input_id"])

        bundle_path = root / "session_a_bundle.json"
        manifest = export_cross_session_bundle(
            st_a,
            thread_a,
            bundle_path,
            session_only_ids=(h_local,),
            expected_target_thread_id=expected_target_thread_id,
            native_fallback=native_a,
        )

    bundle_obj = json.loads(bundle_path.read_text(encoding="utf-8"))
    scopes = bundle_obj["item_scopes"]
    c_cross = next(
        k for k, v in scopes.items()
        if v["item_class"] == "standing_constraint_clause" and v["transferable_scope"] == "cross_session_eligible"
    )
    c_local = next(
        k for k, v in scopes.items()
        if v["item_class"] == "standing_constraint_clause" and v["transferable_scope"] == "session_only"
    )
    return {
        "dir_a": dir_a,
        "native_a": native_a,
        "thread_a": thread_a,
        "bundle_path": bundle_path,
        "manifest": manifest,
        "bundle": bundle_obj,
        "h_main": h_main,
        "s_cross": s_cross,
        "c_cross": c_cross,
        "c_local": c_local,
        "h_local": h_local,
    }


class TestDailyM5CrossSessionGateG2(unittest.TestCase):
    def test_g2_01_mixed_scope_discrimination_and_anti_thread_wide_boolean(self):
        """G2-01(1a) Mixed bundle exposes ONLY cross_session_eligible items on Session B Turn 1;
        G2-01(1b) Anti-thread-wide-boolean counterexample: after revoking all imported items and
        adding a Session-B-local open head, Session B Turn 2 (comp=0, age=1, <100 KB) emits 0 B.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            scopes = fx["bundle"]["item_scopes"]
            self.assertEqual(scopes[fx["h_main"]]["transferable_scope"], "cross_session_eligible")
            self.assertEqual(scopes[fx["s_cross"]]["transferable_scope"], "cross_session_eligible")
            self.assertEqual(scopes[fx["c_cross"]]["transferable_scope"], "cross_session_eligible")
            self.assertEqual(scopes[fx["c_local"]]["transferable_scope"], "session_only")
            self.assertEqual(scopes[fx["h_local"]]["transferable_scope"], "session_only")

            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            thread_b = "thr-session-b"

            # Import into fresh Session B journal, then close & reopen from disk
            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                imported = import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b)
                self.assertTrue(imported)

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                # --- G2-01(1a): Turn 1 R1 (comp=0, age=0, <100 KB) ---
                q_out, tel, proof, audit = _run_capture_restore(
                    dir_b, st_b, thread_b, "请继续推进最新季度的模型测算。", input_id="in-b1"
                )
                wire_text = json.dumps(q_out, ensure_ascii=False)
                self.assertEqual(tel["effective_wire_arm"], "on")
                self.assertEqual(tel["compactions_total"], 0)
                self.assertEqual(audit["goal_projection_block_count"], 1)
                self.assertGreater(audit["projected_goal_bytes"], 0)
                self.assertEqual(audit["projected_active_candidate_ids"], [fx["h_main"]])
                self.assertEqual(audit["projected_shelved_candidate_ids"], [fx["s_cross"]])
                self.assertEqual(audit["projected_constraint_ids"], [fx["c_cross"]])

                # Strict 0 B for session_only items
                self.assertNotIn(fx["h_local"], wire_text)
                self.assertNotIn(fx["c_local"], wire_text)
                self.assertNotIn("三列简表格式", wire_text)
                self.assertNotIn("内部备忘清单", wire_text)
                self.assertIn("宁德时代", wire_text)
                self.assertIn("CDS 数据", wire_text)
                self.assertIn("人民币口径", wire_text)

                exp = proof["goal_exposure_proof"]["stage_a_exposure"]
                self.assertTrue(exp["exposure_gate_triggered"])
                self.assertEqual(exp["cross_session_exposed_ids"]["active"], [fx["h_main"]])
                self.assertEqual(exp["cross_session_exposed_ids"]["shelved"], [fx["s_cross"]])
                self.assertEqual(exp["cross_session_exposed_ids"]["constraint"], [fx["c_cross"]])
                self.assertEqual(exp["local_exposed_ids"], {"active": [], "shelved": [], "constraint": []})

                # Also verify mixed turn: adding a local Session-B open head while imported H_main
                # is still active does NOT expose the local head (age=0, comp=0, <100 KB).
                native_b = dir_b / "app-server-events.jsonl"
                pb_local = _persist_route_b_turn(
                    st_b,
                    native_b,
                    thread_id=thread_b,
                    turn_id="turn-b1",
                    user_request="另外在当前新会话里顺便起草一份欧洲车企渠道调研提纲。",
                    proposal={
                        "operation": "branch",
                        "horizon": "open",
                        "summary": "起草欧洲车企渠道调研提纲",
                        "verbatim_quote": "起草一份欧洲车企渠道调研提纲",
                        "parent_id": None,
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                )
                h_b_local = pb_local["candidate_id"]
                _append_turn(st_b, thread_b, "turn-b1", pb_local["input_id"])

                out_mix = root / "session_b_mix"
                out_mix.mkdir()
                q_mix, _, proof_mix, audit_mix = _run_capture_restore(
                    out_mix, st_b, thread_b, "继续推进分析。", input_id="in-b1b"
                )
                self.assertEqual(audit_mix["projected_active_candidate_ids"], [fx["h_main"]])
                self.assertNotIn(h_b_local, audit_mix["projected_active_candidate_ids"])
                self.assertNotIn("欧洲车企渠道调研提纲", json.dumps(q_mix, ensure_ascii=False))
                self.assertEqual(proof_mix["goal_exposure_proof"]["stage_a_exposure"]["local_exposed_ids"]["active"], [])

                # --- G2-01(1b): Anti-thread-wide-boolean counterexample ---
                # Revoke/withdraw ALL imported cross_session_eligible items; pb_local was created at
                # turn 0 and turn-b1 completed -> at Turn 2 R1 local age_turns == 1 (< 2), comp=0, <100 KB.
                record_item_revocation(st_b, thread_id=thread_b, item_id=fx["h_main"], item_class="active_head", reason="test_g2_01b")
                record_item_revocation(st_b, thread_id=thread_b, item_id=fx["s_cross"], item_class="shelved_head", reason="test_g2_01b")
                record_item_revocation(st_b, thread_id=thread_b, item_id=fx["c_cross"], item_class="standing_constraint_clause", reason="test_g2_01b")

            # Disk close & reopen before Turn 2 R1
            with ContinuityJournal(dir_b / "profile", create=False) as st_b2:
                out_t2 = root / "session_b_t2"
                out_t2.mkdir()
                q_t2, tel_t2, proof_t2, audit_t2 = _run_capture_restore(
                    out_t2, st_b2, thread_b, "第二轮继续讨论。", input_id="in-b2"
                )
                self.assertEqual(tel_t2["compactions_total"], 0)
                self.assertEqual(tel_t2["local_max_eligible_item_age_turns"], 1)
                self.assertEqual(audit_t2["goal_projection_block_count"], 0)
                self.assertEqual(audit_t2["projected_goal_bytes"], 0)
                self.assertNotIn("<uaea.goal_projection>", json.dumps(q_t2, ensure_ascii=False))
                self.assertNotIn("欧洲车企渠道调研提纲", json.dumps(q_t2, ensure_ascii=False))
                stage_a_t2 = proof_t2["goal_exposure_proof"]["stage_a_exposure"]
                self.assertFalse(stage_a_t2["exposure_gate_triggered"])
                self.assertEqual(stage_a_t2["exposure_gate_reasons"], ["suppressed_zero_exposure"])

    def test_g2_02_target_thread_binding_and_unauthorized_session_c_and_a_zero_bytes(self):
        """G2-02: Target-thread binding rejects Session C, Session A, and any 'global' binding (0 B)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            thread_b = "thr-session-b"
            thread_c = "thr-session-c"
            fx = _build_session_a_mixed_bundle(root, expected_target_thread_id=thread_b)

            # 1. Importing into source thread_A MUST fail closed
            with ContinuityJournal(root / "bad_a" / "profile", create=True) as st_bad_a:
                with self.assertRaises(ValueError):
                    import_cross_session_bundle(st_bad_a, fx["bundle_path"], target_thread_id=fx["thread_a"])

            # 2. Importing a thread_B-locked bundle into thread_C MUST fail closed
            with ContinuityJournal(root / "bad_c" / "profile", create=True) as st_bad_c:
                with self.assertRaises(ValueError):
                    import_cross_session_bundle(st_bad_c, fx["bundle_path"], target_thread_id=thread_c)

            # 3. Any 'global' binding in a cross-session bundle MUST be rejected
            tampered_global = root / "tampered_global.json"
            bad_bundle = json.loads(fx["bundle_path"].read_text(encoding="utf-8"))
            bad_bundle["bindings"] = {fx["h_main"]: {"kind": "global", "origin_thread": fx["thread_a"]}}
            tampered_global.write_text(json.dumps(bad_bundle, ensure_ascii=False), encoding="utf-8")
            with ContinuityJournal(root / "bad_g" / "profile", create=True) as st_bad_g:
                with self.assertRaises(ValueError):
                    import_cross_session_bundle(st_bad_g, tampered_global, target_thread_id=thread_b)

            # 4. Valid import into thread_B, then evaluate same journal under thread_C and thread_A -> 0 B
            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                for unauth_tid, sub in ((thread_c, "eval_c"), (fx["thread_a"], "eval_a")):
                    out_u = root / sub
                    out_u.mkdir(parents=True)
                    q_u, tel_u, proof_u, audit_u = _run_capture_restore(
                        out_u, st_b, unauth_tid, "尝试读取其他会话的目标。", input_id="in-unauth"
                    )
                    self.assertEqual(tel_u["effective_wire_arm"], "off")
                    self.assertEqual(tel_u["sidecar_effective_wire_arm"], "off")
                    self.assertEqual(audit_u["goal_projection_block_count"], 0)
                    self.assertEqual(audit_u["projected_goal_bytes"], 0)
                    self.assertTrue(proof_u["final_arm_off_verified"])
                    self.assertNotIn("<uaea.goal_projection>", json.dumps(q_u, ensure_ascii=False))

    def test_g2_03_repeated_reimport_idempotency_3x(self):
        """G2-03: 3x re-import of identical bundle appends 0 duplicates and yields byte-identical wire SHA-256."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            thread_b = "thr-session-b"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))
                entries_after_1 = len(st_b.entries)
                versions_after_1 = len(st_b.versions)
                _, _, proof_1, audit_1 = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续研究宁德时代估值。", input_id="in-b1"
                )
                sha_1 = proof_1["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"]
                self.assertIsNotNone(sha_1)
                self.assertGreater(audit_1["projected_goal_bytes"], 0)

            # 2nd and 3rd imports across close/reopen cycles
            for _ in range(2):
                with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                    self.assertFalse(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))
                    self.assertEqual(len(st_b.entries), entries_after_1)
                    self.assertEqual(len(st_b.versions), versions_after_1)

            out_b3 = root / "session_b_check3"
            out_b3.mkdir(parents=True)
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                _, _, proof_3, audit_3 = _run_capture_restore(
                    out_b3, st_b, thread_b, "继续研究宁德时代估值。", input_id="in-b1"
                )
                sha_3 = proof_3["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"]
                self.assertEqual(sha_3, sha_1)
                self.assertEqual(audit_3["projected_goal_bytes"], audit_1["projected_goal_bytes"])
                cs_imports = [e for e in st_b.entries if e["kind"] == "CROSS_SESSION_IMPORT"]
                self.assertEqual(len(cs_imports), 1)

    def test_g2_04_corrupted_or_deleted_session_a_native_log_fail_closed_zero_fallback(self):
        """G2-04: Mutating 1 byte of or deleting Session A's native log -> 0 B with BOTH empty and non-empty Session B logs."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            thread_b = "thr-session-b"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            orig_bytes = fx["native_a"].read_bytes()

            # Case 1: Mutate 1 byte of Session A native log while Session B has a NON-EMPTY app-server-events.jsonl
            _append_native_user_message(dir_b / "app-server-events.jsonl", thread_b, "turn-b1", "Session B non-empty log.")
            mutated = bytearray(orig_bytes)
            mutated[0] ^= 0x01
            fx["native_a"].write_bytes(bytes(mutated))

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                for iid in st_b.inputs:
                    self.assertEqual(
                        st_b.source_status(iid, native_fallback=dir_b / "app-server-events.jsonl"),
                        "original_native_prefix_mismatch",
                    )
                q_m, tel_m, proof_m, audit_m = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续模型测算。", input_id="in-b-mut"
                )
                self.assertEqual(tel_m["effective_wire_arm"], "off")
                self.assertEqual(audit_m["goal_projection_block_count"], 0)
                self.assertEqual(audit_m["projected_goal_bytes"], 0)
                self.assertTrue(proof_m["final_arm_off_verified"])
                self.assertNotIn("<uaea.goal_projection>", json.dumps(q_m, ensure_ascii=False))

            # Case 2: Delete Session A native log while Session B has NON-EMPTY app-server-events.jsonl
            fx["native_a"].unlink()
            out_del_nonempty = root / "session_b_del_nonempty"
            out_del_nonempty.mkdir(parents=True)
            _append_native_user_message(out_del_nonempty / "app-server-events.jsonl", thread_b, "turn-b1", "Non-empty B log")
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                for iid in st_b.inputs:
                    self.assertEqual(
                        st_b.source_status(iid, native_fallback=out_del_nonempty / "app-server-events.jsonl"),
                        "original_native_record_unavailable",
                    )
                _, tel_d1, proof_d1, audit_d1 = _run_capture_restore(
                    out_del_nonempty, st_b, thread_b, "继续模型测算。", input_id="in-b-del1"
                )
                self.assertEqual(tel_d1["effective_wire_arm"], "off")
                self.assertEqual(audit_d1["projected_goal_bytes"], 0)
                self.assertTrue(proof_d1["final_arm_off_verified"])

            # Case 3: Delete Session A native log while Session B has EMPTY (0-byte) app-server-events.jsonl
            out_del_empty = root / "session_b_del_empty"
            out_del_empty.mkdir(parents=True)
            (out_del_empty / "app-server-events.jsonl").write_bytes(b"")
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                for iid in st_b.inputs:
                    self.assertEqual(
                        st_b.source_status(iid, native_fallback=out_del_empty / "app-server-events.jsonl"),
                        "original_native_record_unavailable",
                    )
                _, tel_d2, proof_d2, audit_d2 = _run_capture_restore(
                    out_del_empty, st_b, thread_b, "继续模型测算。", input_id="in-b-del2"
                )
                self.assertEqual(tel_d2["effective_wire_arm"], "off")
                self.assertEqual(audit_d2["projected_goal_bytes"], 0)
                self.assertTrue(proof_d2["final_arm_off_verified"])

    def test_g2_05_granular_per_item_revocation_without_collateral_bleed(self):
        """G2-05: Revoking 1 item drops ONLY that item across close/reopen; revoking last item -> 0 B."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            thread_b = "thr-session-b"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            # Step 1: Revoke ONLY C_cross -> H_main & S_cross survive
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                record_item_revocation(
                    st_b, thread_id=thread_b, item_id=fx["c_cross"],
                    item_class="standing_constraint_clause", reason="revoke_only_constraint"
                )
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                out1 = root / "step1"
                out1.mkdir()
                q1, _, _, a1 = _run_capture_restore(out1, st_b, thread_b, "继续。", input_id="in-r1")
                self.assertEqual(a1["projected_constraint_ids"], [])
                self.assertEqual(a1["projected_active_candidate_ids"], [fx["h_main"]])
                self.assertEqual(a1["projected_shelved_candidate_ids"], [fx["s_cross"]])
                self.assertNotIn("人民币口径", json.dumps(q1, ensure_ascii=False))

            # Step 2: Revoke ONLY S_cross -> H_main still survives
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                record_item_revocation(
                    st_b, thread_id=thread_b, item_id=fx["s_cross"],
                    item_class="shelved_head", reason="revoke_only_shelf"
                )
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                out2 = root / "step2"
                out2.mkdir()
                q2, _, _, a2 = _run_capture_restore(out2, st_b, thread_b, "继续。", input_id="in-r2")
                self.assertEqual(a2["projected_constraint_ids"], [])
                self.assertEqual(a2["projected_shelved_candidate_ids"], [])
                self.assertEqual(a2["projected_active_candidate_ids"], [fx["h_main"]])
                self.assertNotIn("CDS 数据", json.dumps(q2, ensure_ascii=False))

            # Step 3: Revoke last remaining item H_main -> 0 B
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                record_item_revocation(
                    st_b, thread_id=thread_b, item_id=fx["h_main"],
                    item_class="active_head", reason="revoke_last_item"
                )
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                out3 = root / "step3"
                out3.mkdir()
                q3, tel3, proof3, a3 = _run_capture_restore(out3, st_b, thread_b, "继续。", input_id="in-r3")
                self.assertEqual(tel3["effective_wire_arm"], "off")
                self.assertEqual(a3["goal_projection_block_count"], 0)
                self.assertEqual(a3["projected_goal_bytes"], 0)
                self.assertTrue(proof3["final_arm_off_verified"])
                self.assertNotIn("<uaea.goal_projection>", json.dumps(q3, ensure_ascii=False))

    def test_g2_06_cross_session_same_granularity_reopen_via_untouched_sidecar(self):
        """G2-06: Same-granularity reopen ('把 CDS 数据重新纳入模型分析。') clears shelved_heads==[]
        through untouched daily_goal_sidecar.py across close/reopen, while interrogative ('？') and
        mismatched granularity ('IBM CDS') retain shelved_heads.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            native_b = dir_b / "app-server-events.jsonl"
            thread_b = "thr-session-b"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            # Turn 1 wire check: CDS 数据 is shelved on Session B Turn 1
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                _, _, _, a1 = _run_capture_restore(dir_b, st_b, thread_b, "请继续更新估值模型。", input_id="in-b1")
                self.assertEqual(a1["projected_shelved_candidate_ids"], [fx["s_cross"]])

            # Negative control 1: interrogative '把 CDS 数据重新纳入模型分析？' -> shelve retained
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                u_q = "把 CDS 数据重新纳入模型分析？"
                pq = _persist_route_b_turn(
                    st_b,
                    native_b,
                    thread_id=thread_b,
                    turn_id="turn-b-q",
                    user_request=u_q,
                    proposal={
                        "operation": "refine",
                        "horizon": "open",
                        "summary": "讨论是否把 CDS 数据重新纳入模型分析",
                        "verbatim_quote": "把 CDS 数据重新纳入模型分析？",
                        "parent_id": fx["h_main"],
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                )
                cid_q = pq["candidate_id"]
                _append_turn(st_b, thread_b, "turn-b-q", pq["input_id"])

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                st_after_q = sidecar.extract_journal_goal_state(
                    st_b, thread_b, verify_sources=True, native_fallback=native_b
                )
                self.assertEqual([h["shelved_topic"] for h in st_after_q["shelved_heads"]], ["CDS 数据"])

            # Negative control 2: mismatched granularity '把 IBM CDS 重新纳入模型分析。' -> shelve retained
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                u_m = "把 IBM CDS 重新纳入模型分析。"
                pm = _persist_route_b_turn(
                    st_b,
                    native_b,
                    thread_id=thread_b,
                    turn_id="turn-b-m",
                    user_request=u_m,
                    proposal={
                        "operation": "refine",
                        "horizon": "open",
                        "summary": "把 IBM CDS 重新纳入模型分析",
                        "verbatim_quote": "把 IBM CDS 重新纳入模型分析。",
                        "parent_id": cid_q,
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                )
                cid_m = pm["candidate_id"]
                _append_turn(st_b, thread_b, "turn-b-m", pm["input_id"])

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                st_after_m = sidecar.extract_journal_goal_state(
                    st_b, thread_b, verify_sources=True, native_fallback=native_b
                )
                self.assertEqual([h["shelved_topic"] for h in st_after_m["shelved_heads"]], ["CDS 数据"])

            # Positive same-granularity reopen: '把 CDS 数据重新纳入模型分析。' -> shelved_heads == []
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                u_ro = "把 CDS 数据重新纳入模型分析。"
                pro = _persist_route_b_turn(
                    st_b,
                    native_b,
                    thread_id=thread_b,
                    turn_id="turn-b-ro",
                    user_request=u_ro,
                    proposal={
                        "operation": "refine",
                        "horizon": "open",
                        "summary": "把 CDS 数据重新纳入宁德时代模型分析",
                        "verbatim_quote": "把 CDS 数据重新纳入模型分析。",
                        "parent_id": cid_m,
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                )
                _append_turn(st_b, thread_b, "turn-b-ro", pro["input_id"])

            # Close & reopen -> verify shelved_heads == [] across extractor AND outbound wire
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                st_after_ro = sidecar.extract_journal_goal_state(
                    st_b, thread_b, verify_sources=True, native_fallback=native_b
                )
                self.assertEqual(st_after_ro["shelved_heads"], [])
                out_b3 = root / "session_b_turn3"
                out_b3.mkdir()
                q3, _, _, a3 = _run_capture_restore(out_b3, st_b, thread_b, "请给出最新结论摘要。", input_id="in-b3")
                self.assertEqual(a3["projected_shelved_candidate_ids"], [])
                self.assertNotIn("shelved_do_not_resume", json.dumps(q3, ensure_ascii=False))

    def test_g2_07_cli_mutual_exclusion_and_fresh_transcript_isolation(self):
        """G2-07: --import-goal-bundle + --branch-from / non-empty profile raises hard startup error;
        fresh B_ON and B_OFF have byte-identical pre-Goal q['input'] with 0 Session A history items.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)

            # 1. Mutual exclusion with --branch-from
            empty_home = root / "fresh_home"
            ns_branch = argparse.Namespace(
                import_goal_bundle=fx["bundle_path"],
                branch_from=fx["dir_a"],
                export_goal_bundle=None,
                goal_sidecar=True,
            )
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns_branch, empty_home)

            # 2. Non-empty profile (latest.json or runs/) rejected fail-closed
            nonempty_home = root / "used_home"
            (nonempty_home / "runs" / "turn-1").mkdir(parents=True)
            ns_used = argparse.Namespace(
                import_goal_bundle=fx["bundle_path"],
                branch_from=None,
                export_goal_bundle=None,
                goal_sidecar=True,
            )
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns_used, nonempty_home)

            latest_home = root / "latest_home"
            latest_home.mkdir()
            (latest_home / "latest.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns_used, latest_home)

            # 3. study.run_from with non-None source + import_goal_bundle raises hard ValueError
            with self.assertRaises(ValueError):
                study.run_from(
                    fx["dir_a"],
                    root / "out_conflict",
                    "hello",
                    None,
                    import_goal_bundle=fx["bundle_path"],
                )

            # 4. Valid fresh empty home passes validation
            self.assertEqual(
                pilot.validate_import_goal_bundle_args(ns_used, empty_home),
                fx["bundle_path"].resolve(),
            )

            # 5. Fresh B_ON and B_OFF have 100% byte-identical pre-Goal q['input'] & 0 Session A chat items
            prompt = "请直接推进最新季度的模型更新。"
            req_on = _make_req_for_capture(prompt)
            req_off = _make_req_for_capture(prompt)
            self.assertEqual(
                json.dumps(req_on["input"], ensure_ascii=False, separators=(",", ":")),
                json.dumps(req_off["input"], ensure_ascii=False, separators=(",", ":")),
            )
            dir_on = root / "b_on"
            dir_off = root / "b_off"
            dir_on.mkdir()
            dir_off.mkdir()
            with ContinuityJournal(dir_on / "profile", create=True) as st_on:
                import_cross_session_bundle(st_on, fx["bundle_path"], target_thread_id="thr-b-on1")
                q_on, _, proof_on, audit_on = _run_capture_restore(
                    dir_on, st_on, "thr-b-on1", prompt, mode="guarded_projection", input_id="in-b1"
                )
            with ContinuityJournal(dir_off / "profile", create=True) as st_off:
                q_off, _, proof_off, audit_off = _run_capture_restore(
                    dir_off, st_off, "thr-b-off", prompt, mode="shadow_capture", input_id="in-b1"
                )
            self.assertEqual(
                proof_on["goal_exposure_proof"]["stage_a_exposure"]["pre_goal_input_bytes"],
                proof_off["goal_exposure_proof"]["stage_a_exposure"]["pre_goal_input_bytes"],
            )
            self.assertEqual(audit_on["goal_projection_block_count"], 1)
            self.assertEqual(audit_off["goal_projection_block_count"], 0)
            # Strip ONLY the host <uaea.goal_projection> user item from q_on -> remaining items match q_off (modulo own thread_id)
            goal_indices = set(audit_on["host_goal_item_indices"])
            self.assertEqual(len(goal_indices), 1)
            q_on_without_goal = [it for i, it in enumerate(q_on["input"]) if i not in goal_indices]
            self.assertEqual(
                json.dumps(q_on_without_goal, ensure_ascii=False).replace("thr-b-on1", "THR_NORM"),
                json.dumps(q_off["input"], ensure_ascii=False).replace("thr-b-off", "THR_NORM"),
            )
            self.assertNotIn("另外新建一条临时分支", json.dumps(q_on_without_goal, ensure_ascii=False))
            self.assertNotIn("三列简表格式", json.dumps(q_on_without_goal, ensure_ascii=False))

    def test_g2_08_off_and_shadow_capture_hard_zero_bytes(self):
        """G2-08: OFF and shadow_capture emit 0 B even with a valid cross_session_eligible bundle."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir()
            thread_b = "thr-session-b"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                for mode in ("off", "shadow_capture"):
                    out_m = root / f"mode_{mode}"
                    out_m.mkdir()
                    q_m, tel_m, proof_m, audit_m = _run_capture_restore(
                        out_m, st_b, thread_b, "继续研究。", mode=mode, input_id=f"in-{mode}"
                    )
                    self.assertEqual(tel_m["effective_wire_arm"], "off")
                    self.assertEqual(audit_m["goal_projection_block_count"], 0)
                    self.assertEqual(audit_m["projected_goal_bytes"], 0)
                    self.assertTrue(proof_m["final_arm_off_verified"])
                    self.assertNotIn("<uaea.goal_projection>", json.dumps(q_m, ensure_ascii=False))

    def test_g2_09_non_adoption_role_placement_budget_and_zero_edit_hash_lock(self):
        """G2-09: Non-adoption invariants, developer=0 B, role=user P0 before final human utterance,
        <= 1,600 B, AND hard SHA-256 lock proving daily_goal_sidecar.py & daily_cf3_projection.py untouched.
        """
        self.assertEqual(_sha256_file(DAILY_DIR / "daily_goal_sidecar.py"), EXPECTED_SIDECAR_SHA256)
        self.assertEqual(_sha256_file(DAILY_DIR / "daily_cf3_projection.py"), EXPECTED_CF3_SHA256)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir()
            thread_b = "thr-session-b"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                q_out, tel, _, audit = _run_capture_restore(
                    dir_b, st_b, thread_b, "请继续推进估值分析。", input_id="in-b1"
                )
                self.assertEqual(tel["invariants"]["active_goal_id"], "")
                self.assertTrue(tel["invariants"]["active_goal_adoption_disabled"])
                self.assertTrue(tel["invariants"]["goal_is_not_authorization"])
                self.assertEqual(audit["developer_goal_projection_bytes"], 0)
                self.assertEqual(audit["goal_projection_block_count"], 1)
                self.assertLessEqual(audit["projected_goal_bytes"], 1600)

                goal_idx = audit["host_goal_item_indices"][0]
                goal_item = q_out["input"][goal_idx]
                self.assertEqual(goal_item["role"], "user")
                self.assertLess(goal_idx, len(q_out["input"]) - 1)
                block_text = "".join(c.get("text", "") for c in goal_item["content"] if isinstance(c, dict))
                self.assertIn("<uaea.goal_projection>", block_text)
                inner = block_text.split("<uaea.goal_projection>", 1)[1].split("</uaea.goal_projection>", 1)[0].strip()
                payload = json.loads(inner)
                self.assertEqual(payload["active_goal_id"], "")
                self.assertIs(payload["adoption_eligible"], False)
                self.assertIs(payload["goal_is_not_authorization"], True)

    def test_g2_10_close_reopen_4_entrypoint_parity_and_proof_telemetry(self):
        """G2-10: Disk close/reopen yields 100% parity across all 4 entrypoints + complete proof telemetry."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir()
            thread_b = "thr-session-b"
            pol = GuardedProjectionPolicy(mode="guarded_projection")

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                # 1. evaluate_candidates
                dossier, tel = evaluate_candidates(st_b, thread_b, policy=pol)
                # 2. evaluate_lifecycle
                lc = evaluate_lifecycle(st_b, thread_b, policy=pol)
                # 3. extract_journal_goal_state (untouched daily_goal_sidecar.py)
                gs = sidecar.extract_journal_goal_state(st_b, thread_b, verify_sources=True)
                # 4. build_goal_projection_from_journal (untouched daily_goal_sidecar.py)
                proj_obj = sidecar.build_goal_projection_from_journal(st_b, thread_b, verify_sources=True)
                self.assertIsInstance(proj_obj, dict)
                proj_payload = proj_obj.get("payload") if isinstance(proj_obj.get("payload"), dict) else proj_obj

                ec_active = [h["candidate_id"] for h in tel["projected_heads"]]
                ec_shelved = [h["candidate_id"] for h in tel["projected_shelved_heads"]]
                ec_constraints = list(tel["projected_session_constraint_ids"])

                self.assertEqual(ec_active, [fx["h_main"]])
                self.assertEqual(ec_shelved, [fx["s_cross"]])
                self.assertEqual(ec_constraints, [fx["c_cross"]])

                self.assertEqual(lc[fx["h_main"]]["status"], "active_candidate")
                self.assertEqual(lc[fx["h_local"]]["status"], "cross_session_excluded")
                self.assertEqual([h["candidate_id"] for h in dossier["heads"]], ec_active)

                self.assertEqual([h["candidate_id"] for h in gs["active_heads"]], ec_active)
                self.assertEqual([h["candidate_id"] for h in gs["shelved_heads"]], ec_shelved)
                self.assertEqual([c["constraint_id"] for c in gs["session_standing_constraints"]], ec_constraints)

                self.assertEqual([h["candidate_id"] for h in proj_payload["active_heads"]], ec_active)
                self.assertEqual([h["candidate_id"] for h in proj_payload["shelved_heads"]], ec_shelved)
                self.assertEqual(
                    [c["constraint_id"] for c in proj_payload["session_standing_constraints"]],
                    ec_constraints,
                )

                # Full projection-proof & goal-projection-exposure telemetry check
                _, _, proof, _ = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续推进分析。", input_id="in-b1"
                )
                stage_a = proof["goal_exposure_proof"]["stage_a_exposure"]
                stage_c = proof["goal_exposure_proof"]["stage_c_post_cf3_outbound"]
                self.assertEqual(stage_a["source_thread_id"], fx["thread_a"])
                self.assertEqual(stage_a["source_thread_ids"], [fx["thread_a"]])
                self.assertEqual(stage_a["target_thread_id"], thread_b)
                self.assertEqual(stage_a["cross_session_exposed_ids"]["active"], [fx["h_main"]])
                self.assertEqual(stage_a["cross_session_exposed_ids"]["shelved"], [fx["s_cross"]])
                self.assertEqual(stage_a["cross_session_exposed_ids"]["constraint"], [fx["c_cross"]])
                excl_ids = {r["item_id"]: r["reason"] for r in stage_a["excluded_cross_session_reasons"]}
                self.assertEqual(excl_ids.get(fx["h_local"]), "cross_session_scope_session_only")
                self.assertEqual(excl_ids.get(fx["c_local"]), "cross_session_scope_session_only")
                self.assertIsInstance(stage_c["projected_goal_block_sha256"], str)
                self.assertEqual(len(stage_c["projected_goal_block_sha256"]), 64)

                exp_rows = [
                    json.loads(line)
                    for line in (dir_b / "goal-projection-exposure.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(exp_rows), 1)
                self.assertEqual(exp_rows[0]["stage_a_exposure"]["target_thread_id"], thread_b)
                self.assertEqual(exp_rows[0]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"],
                                 stage_c["projected_goal_block_sha256"])

    def test_audit_b1_missing_goal_sidecar_fails_closed_on_import_and_reopen(self):
        """Audit Boundary 1: Omitting --goal-sidecar fails closed on first import AND next-turn reopen,
        hard-blocking legacy uaea.goal_hypotheses from leaking Session-A-only rules in full HTTP request.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            fresh_home = root / "fresh_b"

            # 1. First import without --goal-sidecar rejected by pilot.py pre-launch validation
            ns_no_sc = argparse.Namespace(
                import_goal_bundle=fx["bundle_path"],
                branch_from=None,
                export_goal_bundle=None,
                goal_sidecar=False,
            )
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns_no_sc, fresh_home)

            # 2. First import without GOAL_SIDECAR_ENABLED rejected by study.run_from()
            prev_sc = study.GOAL_SIDECAR_ENABLED
            try:
                study.GOAL_SIDECAR_ENABLED = False
                with self.assertRaises(ValueError):
                    study.run_from(
                        None,
                        fresh_home / "runs" / "turn-1",
                        "继续。",
                        None,
                        import_goal_bundle=fx["bundle_path"],
                    )
            finally:
                study.GOAL_SIDECAR_ENABLED = prev_sc

            # 3. Valid import into Session B, then next-turn reopen with goal_sidecar_enabled=False
            dir_b = root / "session_b"
            dir_b.mkdir(parents=True)
            thread_b = "thr-session-b"
            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                # 3a. guarded_projection without --goal-sidecar MUST fail closed (never fall back to legacy uaea.goal_hypotheses)
                out_gp = root / "reopen_gp_no_sidecar"
                out_gp.mkdir()
                cap_gp = _make_capture(
                    out_gp, arm="off", blocks=_runtime_blocks_for_capture(thread_b, "in-b2", "继续。"),
                    thread_id=thread_b,
                )
                cap_gp.goal_store = st_b
                cap_gp.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap_gp.goal_lock_mode = None
                cap_gp.goal_sidecar_enabled = False
                cap_gp.cf3_enabled = True
                with self.assertRaises(study.StopRequested):
                    cap_gp._restore(_make_req_for_capture("继续。"))

                # 3b. shadow_capture without --goal-sidecar emits 0 Goal blocks & 0 substrings of Session-A-only rule
                out_sh = root / "reopen_sh_no_sidecar"
                out_sh.mkdir()
                cap_sh = _make_capture(
                    out_sh, arm="on", blocks=_runtime_blocks_for_capture(thread_b, "in-b2", "继续。"),
                    thread_id=thread_b,
                )
                cap_sh.goal_store = st_b
                cap_sh.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap_sh.goal_lock_mode = None
                cap_sh.goal_sidecar_enabled = False
                cap_sh.cf3_enabled = True
                q_sh, _ = cap_sh._restore(_make_req_for_capture("继续。"))
                wire_sh = json.dumps(q_sh, ensure_ascii=False)
                self.assertNotIn("三列简表格式", wire_sh)
                self.assertNotIn("<uaea.goal_hypotheses>", wire_sh)
                self.assertNotIn("<uaea.goal_projection>", wire_sh)

    def test_audit_b2_shortened_quote_governed_by_raw_user_session_only_qualifier(self):
        """Audit Boundary 2: BOTH inline ('仅限本会话：研究临时的海运费率。\\n长期规则：...') AND
        multi-line header ('仅限本会话：\\n研究临时的海运费率。\\n长期规则：...') classify '海运费率'
        as session_only even when sidecar drops prefix from verbatim_quote, while keeping the
        independent transferable rule in the SAME user message cross_session_eligible.
        """
        cases = [
            ("inline", "仅限本会话：研究临时的海运费率。\n长期规则：所有分析优先检索英文一手资料。"),
            ("multiline_layout_a", "仅限本会话：\n研究临时的海运费率。\n长期规则：所有分析优先检索英文一手资料。"),
            ("multiline_layout_b_same_line_reset", "仅限本会话：\n研究临时的海运费率。长期规则：所有分析优先检索英文一手资料。"),
        ]
        for label, u1 in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                dir_a = root / "session_a_b2"
                dir_a.mkdir(parents=True)
                native_a = dir_a / "app-server-events.jsonl"
                thread_a = f"thr-a-b2-{label}"

                with ContinuityJournal(dir_a / "profile", create=True) as st_a:
                    p1 = _persist_route_b_turn(
                        st_a,
                        native_a,
                        thread_id=thread_a,
                        turn_id="turn-a1",
                        user_request=u1,
                        proposal={
                            "operation": "establish",
                            "horizon": "open",
                            "summary": "研究临时的海运费率",
                            "verbatim_quote": "研究临时的海运费率",
                            "parent_id": None,
                            "shelved_topic": None,
                            "standing_constraint": "所有分析优先检索英文一手资料",
                        },
                    )
                    cid_freight = p1["candidate_id"]
                    _append_turn(st_a, thread_a, "turn-a1", p1["input_id"])

                    bundle_path = root / "b2_bundle.json"
                    export_cross_session_bundle(st_a, thread_a, bundle_path, native_fallback=native_a)

                bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
                scopes = bundle["item_scopes"]
                self.assertEqual(scopes[cid_freight]["transferable_scope"], "session_only")
                self.assertEqual(scopes[cid_freight]["scope_reason"], "current_session_only_marker")
                c_en = next(
                    k for k, v in scopes.items()
                    if v["item_class"] == "standing_constraint_clause"
                )
                self.assertEqual(scopes[c_en]["transferable_scope"], "cross_session_eligible")

                # Formal import -> Session B close/reopen -> outbound HTTP request verification
                dir_b = root / "session_b_b2"
                dir_b.mkdir(parents=True)
                thread_b = f"thr-b-b2-{label}"
                with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                    self.assertTrue(import_cross_session_bundle(st_b, bundle_path, target_thread_id=thread_b))

                with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                    q_out, _, _, audit = _run_capture_restore(
                        dir_b, st_b, thread_b, "请继续更新行业分析。", input_id="in-b1"
                    )
                    wire = json.dumps(q_out, ensure_ascii=False)
                    self.assertNotIn("海运费率", wire)
                    self.assertNotIn(cid_freight, wire)
                    self.assertEqual(audit["projected_active_candidate_ids"], [])
                    self.assertEqual(audit["projected_constraint_ids"], [c_en])
                    self.assertIn("优先检索英文一手资料", wire)

    def test_audit_b3_default_bundle_exclusive_single_target_binding_claim(self):
        """Audit Boundary 3:
        (1) Copy-resistant single-target claim in authoritative export_registry_dir blocks Session C
            even when importing a byte-identical copy at another path, while Session B stays idempotent;
        (2) Appending '\\n' to bundle before FIRST import is rejected via export-time digest (0 Journal writes, 0 B);
        (3) Short write (32/320 B) on binding claim aborts BEFORE Journal write (0 Journal events, 0 B),
            leaving corrupt placeholder intact so subsequent retry also fails closed.
        """
        # --- Subtest 1: Copy-resistant exclusive binding across byte-identical copies ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root, expected_target_thread_id=None)
            bundle_path = fx["bundle_path"]
            handoff_sha = _sha256_file(bundle_path)
            self.assertEqual(handoff_sha, fx["manifest"]["bundle_sha256"])
            bundle_id = fx["manifest"]["bundle_id"]
            reg_dir = Path(fx["manifest"]["export_registry_dir"])
            binding_file = reg_dir / f"{bundle_id}.binding.json"

            # Make a byte-identical copy at a totally different path BEFORE first import
            bundle_copy = root / "other_location" / "copied_bundle.json"
            bundle_copy.parent.mkdir(parents=True)
            shutil.copyfile(bundle_path, bundle_copy)
            self.assertEqual(_sha256_file(bundle_copy), handoff_sha)

            # 1a. Import original into fresh Session B succeeds
            dir_b = root / "session_b"
            dir_b.mkdir()
            thread_b = "thr-b-exclusive"
            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, bundle_path, target_thread_id=thread_b))
                self.assertEqual(_sha256_file(bundle_path), handoff_sha)
                self.assertTrue(binding_file.is_file())
                claim = json.loads(binding_file.read_text(encoding="utf-8"))
                self.assertEqual(claim["bundle_id"], bundle_id)
                self.assertEqual(claim["bundle_sha256"], handoff_sha)
                self.assertEqual(claim["claimed_target_thread_id"], thread_b)
                _, _, proof_b1, audit_b1 = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续推进。", input_id="in-b1"
                )
                self.assertGreater(audit_b1["projected_goal_bytes"], 0)
                sha_b1 = proof_b1["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"]
                entries_b1 = len(st_b.entries)

            # 1b. Re-import (original OR copy) into Session B is idempotent (0 duplicates, identical wire SHA-256)
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                self.assertFalse(import_cross_session_bundle(st_b, bundle_path, target_thread_id=thread_b))
                self.assertFalse(import_cross_session_bundle(st_b, bundle_copy, target_thread_id=thread_b))
                self.assertEqual(len(st_b.entries), entries_b1)
                out_b2 = root / "session_b_recheck"
                out_b2.mkdir()
                _, _, proof_b2, _ = _run_capture_restore(
                    out_b2, st_b, thread_b, "继续推进。", input_id="in-b1"
                )
                self.assertEqual(
                    proof_b2["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"],
                    sha_b1,
                )

            # 1c. Importing the BYTE-IDENTICAL COPY into fresh Session C is REJECTED fail-closed (0 B)
            dir_c = root / "session_c"
            dir_c.mkdir()
            thread_c = "thr-c-unauthorized"
            with ContinuityJournal(dir_c / "profile", create=True) as st_c:
                with self.assertRaises(ValueError):
                    import_cross_session_bundle(st_c, bundle_copy, target_thread_id=thread_c)
                self.assertEqual(st_c.versions, {})
                self.assertEqual(len(st_c.entries), 1)  # INIT only
                _, tel_c, proof_c, audit_c = _run_capture_restore(
                    dir_c, st_c, thread_c, "继续推进。", input_id="in-c1"
                )
                self.assertEqual(tel_c["effective_wire_arm"], "off")
                self.assertEqual(audit_c["projected_goal_bytes"], 0)
                self.assertTrue(proof_c["final_arm_off_verified"])

        # --- Subtest 2: Appending '\n' BEFORE first import rejected via export-time digest ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root, expected_target_thread_id=None)
            bp = fx["bundle_path"]
            bp.write_bytes(bp.read_bytes() + b"\n")
            dir_b = root / "session_b_tampered_pre_import"
            dir_b.mkdir()
            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                with self.assertRaises(ValueError):
                    import_cross_session_bundle(st_b, bp, target_thread_id="thr-b-tampered")
                self.assertEqual(len(st_b.entries), 1)
                self.assertEqual(st_b.versions, {})
                _, tel_t, proof_t, audit_t = _run_capture_restore(
                    dir_b, st_b, "thr-b-tampered", "继续推进。", input_id="in-bt"
                )
                self.assertEqual(tel_t["effective_wire_arm"], "off")
                self.assertEqual(audit_t["projected_goal_bytes"], 0)
                self.assertTrue(proof_t["final_arm_off_verified"])

        # --- Subtest 3: Short write (32 B) to binding file aborts BEFORE Journal write & poisons retry ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root, expected_target_thread_id=None)
            bp = fx["bundle_path"]
            bundle_id = fx["manifest"]["bundle_id"]
            reg_dir = Path(fx["manifest"]["export_registry_dir"])
            binding_file = reg_dir / f"{bundle_id}.binding.json"
            dir_b = root / "session_b_short_write"
            dir_b.mkdir()
            thread_b = "thr-b-short"

            real_write = os.write
            write_calls = {"n": 0}

            def _short_write(fd, buf):
                write_calls["n"] += 1
                if write_calls["n"] == 1:
                    return real_write(fd, bytes(buf)[:32])
                return 0  # short/zero follow-up write -> must raise OSError

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                with patch("research.goal_continuity.os.write", side_effect=_short_write):
                    with self.assertRaises(OSError):
                        import_cross_session_bundle(st_b, bp, target_thread_id=thread_b)
                # Zero Journal writes occurred
                self.assertEqual(len(st_b.entries), 1)
                self.assertEqual(st_b.versions, {})
                # Corrupt placeholder remains intact on disk -> subsequent retry ALSO fails closed
                self.assertTrue(binding_file.is_file())
                self.assertEqual(len(binding_file.read_bytes()), 32)
                with self.assertRaises(ValueError):
                    import_cross_session_bundle(st_b, bp, target_thread_id=thread_b)
                self.assertEqual(len(st_b.entries), 1)
                _, tel_s, proof_s, audit_s = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续推进。", input_id="in-bs"
                )
                self.assertEqual(tel_s["effective_wire_arm"], "off")
                self.assertEqual(audit_s["projected_goal_bytes"], 0)
                self.assertTrue(proof_s["final_arm_off_verified"])

        # --- Subtest 4: Directory fsync EIO propagates -> 0 Journal entries, 0 B ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root, expected_target_thread_id=None)
            bp = fx["bundle_path"]
            dir_b = root / "session_b_dir_eio"
            dir_b.mkdir()
            thread_b = "thr-b-dir-eio"

            real_fsync = os.fsync
            fsync_calls = {"n": 0}

            def _dir_fsync_eio(fd):
                fsync_calls["n"] += 1
                # Call 1 is binding file fsync (succeeds); call 2 is reg_dir fsync (EIO!)
                if fsync_calls["n"] == 2:
                    raise OSError(errno.EIO, "Simulated directory fsync EIO")
                return real_fsync(fd)

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                with patch("research.goal_continuity.os.fsync", side_effect=_dir_fsync_eio):
                    with self.assertRaises(OSError) as ctx:
                        import_cross_session_bundle(st_b, bp, target_thread_id=thread_b)
                self.assertEqual(ctx.exception.errno, errno.EIO)
                self.assertEqual(len(st_b.entries), 1)
                self.assertEqual(st_b.versions, {})
                _, tel_de, proof_de, audit_de = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续推进。", input_id="in-de"
                )
                self.assertEqual(tel_de["effective_wire_arm"], "off")
                self.assertEqual(audit_de["projected_goal_bytes"], 0)
                self.assertTrue(proof_de["final_arm_off_verified"])

        # --- Subtest 5: Binding file fsync EIO on attempt 1 AND retry -> BOTH fail; recovery succeeds & stays idempotent ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root, expected_target_thread_id=None)
            bp = fx["bundle_path"]
            dir_b = root / "session_b_file_eio"
            dir_b.mkdir()
            thread_b = "thr-b-file-eio"

            def _always_eio(_fd):
                raise OSError(errno.EIO, "Simulated persistent binding fsync EIO")

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                with patch("research.goal_continuity.os.fsync", side_effect=_always_eio):
                    # Attempt 1 fails with EIO -> 0 Journal entries
                    with self.assertRaises(OSError) as c1:
                        import_cross_session_bundle(st_b, bp, target_thread_id=thread_b)
                    self.assertEqual(c1.exception.errno, errno.EIO)
                    self.assertEqual(len(st_b.entries), 1)
                    # Retry while EIO is STILL active -> MUST ALSO fail (cannot bypass via existing binding!)
                    with self.assertRaises(OSError) as c2:
                        import_cross_session_bundle(st_b, bp, target_thread_id=thread_b)
                    self.assertEqual(c2.exception.errno, errno.EIO)
                    self.assertEqual(len(st_b.entries), 1)

                out_fail = root / "session_b_file_eio_check0"
                out_fail.mkdir()
                _, tel_fe, proof_fe, audit_fe = _run_capture_restore(
                    out_fail, st_b, thread_b, "继续推进。", input_id="in-fe0"
                )
                self.assertEqual(tel_fe["effective_wire_arm"], "off")
                self.assertEqual(audit_fe["projected_goal_bytes"], 0)
                self.assertTrue(proof_fe["final_arm_off_verified"])

                # Once EIO clears (recovery), retrying with the SAME Session B succeeds & subsequent re-import is idempotent
                self.assertTrue(import_cross_session_bundle(st_b, bp, target_thread_id=thread_b))
                entries_after_rec = len(st_b.entries)
                self.assertGreater(entries_after_rec, 1)
                _, _, _, audit_rec = _run_capture_restore(
                    dir_b, st_b, thread_b, "继续推进。", input_id="in-fe1"
                )
                self.assertGreater(audit_rec["projected_goal_bytes"], 0)
                # Subsequent re-import remains idempotent (0 duplicates)
                self.assertFalse(import_cross_session_bundle(st_b, bp, target_thread_id=thread_b))
                self.assertEqual(len(st_b.entries), entries_after_rec)

    def test_audit_b4_nonempty_profile_with_workspace_file_rejected_pre_dispatch(self):
        """Audit Boundary 4: Temp Session B dir containing ONLY workspace/from_a.md (or stray file)
        is rejected pre-dispatch by both pilot.py (including under lock) and study.py.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)

            # 1. Profile dir containing ONLY workspace/from_a.md
            dirty_ws_home = root / "dirty_ws_profile"
            (dirty_ws_home / "workspace").mkdir(parents=True)
            (dirty_ws_home / "workspace" / "from_a.md").write_text("# leaked from A\n", encoding="utf-8")
            ns = argparse.Namespace(
                import_goal_bundle=fx["bundle_path"],
                branch_from=None,
                export_goal_bundle=None,
                goal_sidecar=True,
            )
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns, dirty_ws_home, lock_held=False)
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns, dirty_ws_home, lock_held=True)

            # 2. study.run_from() also rejects workspace/from_a.md pre-dispatch
            prev_sc = study.GOAL_SIDECAR_ENABLED
            prev_root = study.P["source_root"]
            prev_cpu = study.CPU
            try:
                study.GOAL_SIDECAR_ENABLED = True
                study.CPU = False
                study.P["source_root"] = str(dirty_ws_home / "workspace")
                with self.assertRaises(ValueError):
                    study.run_from(
                        None,
                        dirty_ws_home / "runs" / "turn-1",
                        "继续。",
                        None,
                        import_goal_bundle=fx["bundle_path"],
                    )
            finally:
                study.GOAL_SIDECAR_ENABLED = prev_sc
                study.P["source_root"] = prev_root
                study.CPU = prev_cpu

            # 3. Profile dir containing ONLY active session.lock passes when lock_held=True
            lock_only_home = root / "lock_only_profile"
            lock_only_home.mkdir()
            (lock_only_home / "session.lock").write_text("", encoding="utf-8")
            self.assertEqual(
                pilot.validate_import_goal_bundle_args(ns, lock_only_home, lock_held=True),
                fx["bundle_path"].resolve(),
            )
            # Same lock file rejected when lock_held=False (pre-existing file before lock)
            with self.assertRaises(ValueError):
                pilot.validate_import_goal_bundle_args(ns, lock_only_home, lock_held=False)

    def test_audit_b5_revocation_validates_thread_id_and_item_class_on_write_and_reload(self):
        """Audit Boundary 5: record_item_revocation rejects wrong thread_id and wrong item_class on write;
        tampered Journal ITEM_REVOKE rows with wrong thread_id/item_class are ignored on reload.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = _build_session_a_mixed_bundle(root)
            dir_b = root / "session_b"
            dir_b.mkdir()
            thread_b = "thr-session-b"
            thread_c = "thr-session-c"

            with ContinuityJournal(dir_b / "profile", create=True) as st_b:
                self.assertTrue(import_cross_session_bundle(st_b, fx["bundle_path"], target_thread_id=thread_b))

            # Baseline outbound wire bytes & SHA-256
            out_base = root / "base"
            out_base.mkdir()
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                _, _, proof_base, audit_base = _run_capture_restore(
                    out_base, st_b, thread_b, "继续推进。", input_id="in-b1"
                )
                base_bytes = audit_base["projected_goal_bytes"]
                base_sha = proof_base["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"]
                self.assertGreater(base_bytes, 0)

                # 1. Wrong thread_id=C MUST fail closed on write
                with self.assertRaises(ValueError):
                    record_item_revocation(
                        st_b, thread_id=thread_c, item_id=fx["h_main"],
                        item_class="active_head", reason="wrong_thread",
                    )

                # 2. Wrong item_class="shelved_head" for active head MUST fail closed on write
                with self.assertRaises(ValueError):
                    record_item_revocation(
                        st_b, thread_id=thread_b, item_id=fx["h_main"],
                        item_class="shelved_head", reason="wrong_class",
                    )

                # 3. Direct tampered hash-chained ITEM_REVOKE rows in journal with wrong thread & wrong class
                st_b.append("ITEM_REVOKE", {
                    "thread_id": thread_c,
                    "item_id": fx["h_main"],
                    "item_class": "active_head",
                    "reason": "forged_wrong_thread",
                    "actor": "adversary",
                    "utc": 1.0,
                    "changes_tool_authorization": False,
                    "active_goal_changed": False,
                    "is_Goal_or_authority": False,
                })
                st_b.append("ITEM_REVOKE", {
                    "thread_id": thread_b,
                    "item_id": fx["h_main"],
                    "item_class": "shelved_head",
                    "reason": "forged_wrong_class",
                    "actor": "adversary",
                    "utc": 2.0,
                    "changes_tool_authorization": False,
                    "active_goal_changed": False,
                    "is_Goal_or_authority": False,
                })

            # Reload from disk: BOTH mismatched revocations MUST be ignored, B's wire SHA-256 unchanged!
            out_after_bad = root / "after_bad"
            out_after_bad.mkdir()
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                self.assertEqual(len(st_b.ignored_revocations), 2)
                self.assertNotIn(fx["h_main"], st_b.revoked_items)
                _, _, proof_after, audit_after = _run_capture_restore(
                    out_after_bad, st_b, thread_b, "继续推进。", input_id="in-b1"
                )
                self.assertEqual(audit_after["projected_goal_bytes"], base_bytes)
                self.assertEqual(
                    proof_after["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"],
                    base_sha,
                )

                # 4. Valid revocation with exact thread_id + actual item_class STILL revokes ONLY that 1 item
                record_item_revocation(
                    st_b, thread_id=thread_b, item_id=fx["c_cross"],
                    item_class="standing_constraint_clause", reason="valid_exact_revoke",
                )

            out_after_good = root / "after_good"
            out_after_good.mkdir()
            with ContinuityJournal(dir_b / "profile", create=False) as st_b:
                _, _, _, audit_good = _run_capture_restore(
                    out_after_good, st_b, thread_b, "继续推进。", input_id="in-b1"
                )
                self.assertEqual(audit_good["projected_constraint_ids"], [])
                self.assertEqual(audit_good["projected_active_candidate_ids"], [fx["h_main"]])
                self.assertEqual(audit_good["projected_shelved_candidate_ids"], [fx["s_cross"]])


if __name__ == "__main__":
    unittest.main()

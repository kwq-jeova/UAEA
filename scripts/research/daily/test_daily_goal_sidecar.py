"""Pure-CPU tests for Stage 2 Route B Goal sidecar, CF3 tail projection, and 49-turn replay."""

from __future__ import annotations

import copy
import hashlib
import json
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

import daily_cf3_projection
import daily_goal_sidecar as sidecar
import replay_step1a_goal_sidecar as replay_mod
from research.goal_continuity import ContinuityJournal


def _make_static_host_blocks(extra_pad: int = 0) -> dict[str, dict[str, str]]:
    blocks: dict[str, dict[str, str]] = {}
    for k in daily_cf3_projection.STATIC_HOST_APPLICATION_KEYS:
        payload = {"key": k, "static": True}
        if k == "uaea.goal_state":
            payload = {
                "schema": "uaea.goal_integration.v1",
                "mode": "shadow",
                "active_goal_id": "",
                "goal_is_not_authorization": True,
            }
        elif extra_pad and k == "uaea.runtime_facts.model":
            payload["pad"] = "M" * extra_pad
        blocks[k] = {"kind": "application", "value": json.dumps(payload, ensure_ascii=False)}
    for k in daily_cf3_projection.MUTABLE_HOST_KEYS:
        blocks[k] = {"kind": "application", "value": json.dumps({"key": k, "mutable": True}, ensure_ascii=False)}
    return blocks


def _make_journal_input_record(thread_id: str, turn_id: str, input_id: str, text: str) -> dict:
    return {
        "object_id": input_id,
        "object_type": "workflow_request_input",
        "owner": "wf-test-1",
        "status": "active",
        "source_object_ids": [],
        "source_event_ids": ["ev-" + turn_id],
        "metadata": {
            "input_id": input_id,
            "text": text,
            "raw_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "provenance": {"thread_id": thread_id, "turn_id": turn_id},
            "host_input_origin": {
                "channel": "registered_user_entry",
                "input_id": input_id,
                "raw_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            },
        },
    }


class TestDailyGoalSidecar(unittest.TestCase):
    def test_sidecar_request_contract_and_thinking_flag(self):
        req_default = sidecar.build_sidecar_request(
            model="nemotron-test",
            user_request="研究主题：金融数学建模，不要输出代码。",
            assistant_final_text="A" * 3000,
            active_heads=[
                {
                    "candidate_id": "goal-candidate:abc",
                    "horizon": "open",
                    "summary": "Track A",
                    "verbatim_quote": "研究主题",
                    "standing_constraints": ["不要输出代码"],
                    "age_turns": 1,
                    "compactions_crossed": 0,
                }
            ],
            shelved_heads=[],
        )
        self.assertEqual(req_default["tools"], [])
        self.assertEqual(req_default["max_output_tokens"], 512)
        self.assertEqual(req_default["chat_template_kwargs"], {"enable_thinking": False})
        total_chars = sum(len(daily_cf3_projection._item_text(it)) for it in req_default["input"])
        self.assertLessEqual(total_chars, sidecar.SIDECAR_MAX_INPUT_CHARS)

        # Fix 1: Input context uses existing_constraints (no standing_constraints key collision)
        user_payload = json.loads(daily_cf3_projection._item_text(req_default["input"][1]))
        self.assertIn("existing_constraints", user_payload["active_heads"][0])
        self.assertNotIn("standing_constraints", user_payload["active_heads"][0])

        # Domain-agnostic invariant: zero s07..s12 domain terms in static contract
        low_contract = sidecar.SIDECAR_STATIC_CONTRACT.lower()
        for forbidden in ("cds", "soxx", "ndx", "fred", "capex", "dxy", "iphone", "nasdaq", "ecb"):
            self.assertNotIn(forbidden, low_contract, f"Domain term leaked into contract: {forbidden}")
        # Frozen v2+OPENING_TURN contract uses exact 8 keys (no reason-first key)
        self.assertEqual(len(sidecar.SIDECAR_ALLOWED_KEYS), 8)
        self.assertNotIn("reason", sidecar.SIDECAR_ALLOWED_KEYS)

        req_think = sidecar.build_sidecar_request(
            model="nemotron-test",
            user_request="研究主题：金融数学建模",
            assistant_final_text="ok",
            active_heads=[],
            shelved_heads=[],
            enable_thinking=True,
        )
        self.assertEqual(req_think["chat_template_kwargs"], {"enable_thinking": True})

    def test_strict_validation_and_loud_rejections(self):
        user_req = "研究主题：流动性与成长性建模；不要提供代码，保持英文搜索中文回复。"
        # 1. Malformed JSON
        r1 = sidecar.validate_sidecar_proposal("{bad json", user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r1.valid)
        self.assertEqual(r1.error_code, "MALFORMED_JSON")

        # 2. Fabricated quote (NOT verbatim substring)
        fab = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Liquidity vs growth",
                "verbatim_quote": "研究主题：流动性与成长性模型（编造引号）",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )
        r2 = sidecar.validate_sidecar_proposal(fab, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r2.valid)
        self.assertEqual(r2.error_code, "FABRICATED_QUOTE")
        self.assertTrue(r2.fabricated_quote)

        # 3. Strict exact 8-key schema: 6-key JSON omitting shelved_topic & standing_constraint MUST fail loudly with MISSING_KEYS
        missing_nullable_keys = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "x",
                "verbatim_quote": "研究主题：流动性与成长性建模",
            },
            ensure_ascii=False,
        )
        r_miss = sidecar.validate_sidecar_proposal(missing_nullable_keys, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r_miss.valid)
        self.assertEqual(r_miss.error_code, "MISSING_KEYS")

        # 3b. Invalid enum (with exact 8 keys)
        bad_enum = json.dumps(
            {
                "operation": "adopt_goal",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "x",
                "verbatim_quote": "研究主题：流动性与成长性建模",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )
        r3 = sidecar.validate_sidecar_proposal(bad_enum, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r3.valid)
        self.assertEqual(r3.error_code, "INVALID_OPERATION")

        # 4. Illegal transition (refine on unknown candidate_id, with exact 8 keys)
        bad_tr = json.dumps(
            {
                "operation": "refine",
                "candidate_id": "goal-candidate:does-not-exist",
                "parent_id": None,
                "horizon": "open",
                "summary": "Updated",
                "verbatim_quote": "不要提供代码",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )
        r4 = sidecar.validate_sidecar_proposal(bad_tr, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r4.valid)
        self.assertEqual(r4.error_code, "UNKNOWN_OR_INACTIVE_CANDIDATE")

        # 5. Valid establish passes cleanly
        ok_prop = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Model liquidity impact on growth without code.",
                "verbatim_quote": "研究主题：流动性与成长性建模",
                "shelved_topic": None,
                "standing_constraint": "不要提供代码",
            },
            ensure_ascii=False,
        )
        r5 = sidecar.validate_sidecar_proposal(ok_prop, user_request=user_req, active_candidate_ids=set())
        self.assertTrue(r5.valid)
        self.assertEqual(r5.operation, "establish")

        # 6. Fix 1: Plural standing_constraints still rejected loudly (zero silent fallback)
        plural_bad = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Main direction",
                "verbatim_quote": "研究主题：流动性与成长性建模",
                "standing_constraints": ["不要提供代码"],
            },
            ensure_ascii=False,
        )
        r6 = sidecar.validate_sidecar_proposal(plural_bad, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r6.valid)
        self.assertEqual(r6.error_code, "UNEXPECTED_KEYS")

        # 7. Fix 3: establish with horizon="turn(t)" rejected loudly
        est_turn = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "turn(t)",
                "summary": "Temp establish",
                "verbatim_quote": "不要提供代码",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )
        r7 = sidecar.validate_sidecar_proposal(est_turn, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r7.valid)
        self.assertEqual(r7.error_code, "ILLEGAL_HORIZON_FOR_ESTABLISH")

        # 8. Fix 3: refine with horizon="turn(t)" on an open head rejected loudly
        ref_turn = json.dumps(
            {
                "operation": "refine",
                "candidate_id": "goal-candidate:open-1",
                "parent_id": None,
                "horizon": "turn(t)",
                "summary": "Attempt to downgrade open head",
                "verbatim_quote": "不要提供代码",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )
        r8 = sidecar.validate_sidecar_proposal(
            ref_turn,
            user_request=user_req,
            active_candidate_ids={"goal-candidate:open-1"},
            active_head_horizons={"goal-candidate:open-1": "open"},
        )
        self.assertFalse(r8.valid)
        self.assertEqual(r8.error_code, "ILLEGAL_HORIZON_DOWNGRADE")

        # 9. Extra unapproved key (such as 'reason') rejected loudly (zero silent fallbacks)
        extra_key = json.dumps(
            {
                "reason": "extra field not in frozen 8-key schema",
                "operation": "noop",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "",
                "verbatim_quote": "",
            },
            ensure_ascii=False,
        )
        r9 = sidecar.validate_sidecar_proposal(extra_key, user_request=user_req, active_candidate_ids=set())
        self.assertFalse(r9.valid)
        self.assertEqual(r9.error_code, "UNEXPECTED_KEYS")

    def test_v2_refine_with_shelved_topic_preserves_active_and_records_shelved_across_compaction(self):
        # State-level check
        st = sidecar.SidecarGoalState(thread_id="th-refine-shelve")
        st.advance_turn()
        r1 = st.apply_validated_proposal(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Research dimension A and dimension B.",
                "verbatim_quote": "dimension A and dimension B",
                "shelved_topic": None,
                "standing_constraint": "No code",
            },
            turn_id="t1",
        )
        st.advance_turn()
        r2 = st.apply_validated_proposal(
            {
                "operation": "refine",
                "candidate_id": r1["candidate_id"],
                "parent_id": None,
                "horizon": "open",
                "summary": "Focus on dimension A only.",
                "verbatim_quote": "pause dimension B",
                "shelved_topic": "dimension B",
                "standing_constraint": None,
            },
            turn_id="t2",
        )
        self.assertEqual(r2["shelved_topic"], "dimension B")
        # Branch turn(t) detour coexists alongside open head and expires cleanly at t+1
        st.apply_validated_proposal(
            {
                "operation": "branch",
                "candidate_id": None,
                "parent_id": r2["candidate_id"],
                "horizon": "turn(t)",
                "summary": "Quick side check",
                "verbatim_quote": "side check",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            turn_id="t2",
        )
        self.assertEqual(len(st.active_heads()), 2)
        st.record_compaction()
        st.advance_turn()
        proj = st.build_projection_payload()
        self.assertIsNotNone(proj)
        # Main open head survived compaction, turn(t) branch expired, shelved dimension B preserved!
        self.assertEqual(len(proj["active_heads"]), 1)
        self.assertEqual(proj["active_heads"][0]["summary"], "Focus on dimension A only.")
        self.assertEqual(proj["active_heads"][0]["compactions_crossed"], 1)
        self.assertEqual(len(proj["shelved_heads"]), 1)
        self.assertEqual(proj["shelved_heads"][0]["status"], "shelved_do_not_resume")
        self.assertEqual(proj["shelved_heads"][0]["shelved_topic"], "dimension B")
        self.assertEqual(proj["shelved_heads"][0]["compactions_crossed"], 1)

        # ContinuityJournal-level check for refine + shelved_topic
        with tempfile.TemporaryDirectory() as td:
            with ContinuityJournal(Path(td) / "profile", create=True) as store:
                tid = "th-journal-rs"
                u1 = "Explore track A and track B."
                u2 = "Drop track B for now and continue track A."
                v1 = sidecar.validate_sidecar_proposal(
                    {
                        "operation": "establish",
                        "candidate_id": None,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": "Explore track A and track B.",
                        "verbatim_quote": "track A and track B",
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                    user_request=u1,
                    active_candidate_ids=set(),
                )
                p1 = sidecar.persist_sidecar_validation_to_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t1",
                    user_request=u1,
                    validation=v1,
                    input_record=_make_journal_input_record(tid, "t1", "in-1", u1),
                )
                v2 = sidecar.validate_sidecar_proposal(
                    {
                        "operation": "refine",
                        "candidate_id": p1["candidate_id"],
                        "parent_id": None,
                        "horizon": "open",
                        "summary": "Continue track A only.",
                        "verbatim_quote": "Drop track B",
                        "shelved_topic": "track B",
                        "standing_constraint": None,
                    },
                    user_request=u2,
                    active_candidate_ids={p1["candidate_id"]},
                    active_head_horizons={p1["candidate_id"]: "open"},
                )
                self.assertTrue(v2.valid)
                sidecar.persist_sidecar_validation_to_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t2",
                    user_request=u2,
                    validation=v2,
                    input_record=_make_journal_input_record(tid, "t2", "in-2", u2),
                )
                jproj = sidecar.build_goal_projection_from_journal(store, tid, for_next_turn=True)
                self.assertIsNotNone(jproj)
                self.assertEqual(len(jproj["active_heads"]), 1)
                self.assertEqual(len(jproj["shelved_heads"]), 1)
                self.assertEqual(jproj["shelved_heads"][0]["shelved_topic"], "track B")

    def test_journal_persistence_retention_not_adoption_and_loud_rejection_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "profile"
            with ContinuityJournal(prof, create=True) as store:
                tid, turn1, turn2 = "th-sidecar-1", "t1", "t2"
                u1 = "研究主题：流动性对成长性影响，暂不需要代码。"
                u2 = "继续，但只讨论概念，不要写公式。"
                in1 = _make_journal_input_record(tid, turn1, "in-1", u1)
                in2 = _make_journal_input_record(tid, turn2, "in-2", u2)

                # Valid establish persisted via RESEARCH_GOAL_VERSION with active_goal_id=""
                v_ok = sidecar.validate_sidecar_proposal(
                    {
                        "operation": "establish",
                        "candidate_id": None,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": "Model liquidity impact on growth without code.",
                        "verbatim_quote": "研究主题：流动性对成长性影响",
                        "shelved_topic": None,
                        "standing_constraint": "暂不需要代码",
                    },
                    user_request=u1,
                    active_candidate_ids=set(),
                )
                self.assertTrue(v_ok.valid)
                res1 = sidecar.persist_sidecar_validation_to_journal(
                    store=store,
                    thread_id=tid,
                    turn_id=turn1,
                    user_request=u1,
                    validation=v_ok,
                    input_record=in1,
                )
                self.assertEqual(res1["event"], "RESEARCH_GOAL_VERSION")
                self.assertEqual(res1["active_goal_id"], "")
                self.assertEqual(store.event_counts(tid)["proposals_accepted"], 1)
                cid1 = res1["candidate_id"]
                self.assertIn(cid1, store.versions)
                self.assertIs(store.versions[cid1]["metadata"]["adoption_eligible"], False)

                # Fabricated quote writes loud RESEARCH_GOAL_REJECTED receipt (zero silent drop)
                v_bad = sidecar.validate_sidecar_proposal(
                    {
                        "operation": "refine",
                        "candidate_id": cid1,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": "No formulas",
                        "verbatim_quote": "编造的不存在引用",
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                    user_request=u2,
                    active_candidate_ids={cid1},
                )
                self.assertFalse(v_bad.valid)
                res2 = sidecar.persist_sidecar_validation_to_journal(
                    store=store,
                    thread_id=tid,
                    turn_id=turn2,
                    user_request=u2,
                    validation=v_bad,
                    input_record=in2,
                )
                self.assertFalse(res2["persisted"])
                self.assertTrue(res2["rejection_recorded"])
                self.assertEqual(res2["event"], "RESEARCH_GOAL_REJECTED")
                self.assertEqual(res2["error_code"], "FABRICATED_QUOTE")
                self.assertEqual(store.event_counts(tid)["proposals_rejected"], 1)
                self.assertEqual(store.event_counts(tid)["proposals_accepted"], 1)

                # Projection from journal stays non-adopted and <= 1,600 B
                proj = sidecar.build_goal_projection_from_journal(store, tid)
                self.assertIsNotNone(proj)
                self.assertEqual(proj["authority"], "candidate_non_adopted")
                self.assertEqual(proj["active_goal_id"], "")
                self.assertLessEqual(sidecar.measure_goal_projection_bytes(proj), 1600)

                # Turn-horizon proposal persisted post-turn MUST expire at t+1 via ContinuityJournal too
                u3 = "顺便问一下今天星期几？"
                in3 = _make_journal_input_record(tid, "t3", "in-3", u3)
                v_turn = sidecar.validate_sidecar_proposal(
                    {
                        "operation": "branch",
                        "candidate_id": None,
                        "parent_id": cid1,
                        "horizon": "turn(t)",
                        "summary": "One-turn date question",
                        "verbatim_quote": "今天星期几",
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                    user_request=u3,
                    active_candidate_ids={cid1},
                    known_candidate_ids=set(store.versions.keys()),
                )
                self.assertTrue(v_turn.valid)
                res3 = sidecar.persist_sidecar_validation_to_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t3",
                    user_request=u3,
                    validation=v_turn,
                    input_record=in3,
                )
                cid_turn = res3["candidate_id"]
                proj_next = sidecar.build_goal_projection_from_journal(store, tid, for_next_turn=True)
                self.assertIsNotNone(proj_next)
                self.assertNotIn(cid_turn, [h["candidate_id"] for h in proj_next["active_heads"]])
                self.assertIn(cid1, [h["candidate_id"] for h in proj_next["active_heads"]])

    def test_x_turn_expiry_at_t_plus_1_and_multiplicity_cap_le2(self):
        st = sidecar.SidecarGoalState(thread_id="th-cap")
        # Turn 1: establish head 1 (open)
        st.advance_turn()
        st.apply_validated_proposal(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Track A",
                "verbatim_quote": "Track A",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            turn_id="t1",
        )
        # Turn 2: branch head 2 (turn(t)) -> active on Turn 2, MUST expire at Turn 3
        st.advance_turn()
        st.apply_validated_proposal(
            {
                "operation": "branch",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "turn(t)",
                "summary": "One-off digression",
                "verbatim_quote": "digression",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            turn_id="t2",
        )
        self.assertEqual(len(st.active_heads()), 2)

        # Turn 3: X_turn expired automatically; add 2 more open branches -> total 3 open, capped at 2 projected!
        st.advance_turn()
        self.assertEqual([h.summary for h in st.active_heads()], ["Track A"])
        for label in ("Track B", "Track C"):
            st.apply_validated_proposal(
                {
                    "operation": "branch",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": label,
                    "verbatim_quote": label,
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
                turn_id="t3",
            )
        proj = st.build_projection_payload()
        self.assertIsNotNone(proj)
        self.assertEqual(len(proj["active_heads"]), 2)
        self.assertEqual(proj["omitted_active_heads"], 1)
        self.assertLessEqual(sidecar.measure_goal_projection_bytes(proj), 1600)

    def test_s11_shelved_cds_preserved_across_compaction(self):
        """Regression for s11:T04 -> T10/T12: shelved CDS stays in shelved_heads across K=1 compaction."""
        st = sidecar.SidecarGoalState(thread_id="step1a_s11")
        st.advance_turn()
        r1 = st.apply_validated_proposal(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Liquidity (DXY, AI CDS) -> Growth modeling",
                "verbatim_quote": "AI企业CDS债券",
                "shelved_topic": None,
                "standing_constraint": "不写代码和公式",
            },
            turn_id="t1",
        )
        # T04: user shelves AI corporate CDS and keeps DXY -> Growth active
        st.advance_turn()
        st.apply_validated_proposal(
            {
                "operation": "shelve",
                "candidate_id": r1["candidate_id"],
                "parent_id": None,
                "horizon": "open",
                "summary": "AI corporate CDS temporarily shelved",
                "verbatim_quote": "AI企业CDS先搁置",
                "shelved_topic": "AI corporate CDS",
                "standing_constraint": None,
            },
            turn_id="t4",
        )
        st.apply_validated_proposal(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Liquidity (DXY/rates, excluding shelved CDS) -> Growth",
                "verbatim_quote": "继续美元指数与成长性",
                "shelved_topic": None,
                "standing_constraint": "不写代码和公式",
            },
            turn_id="t4",
        )
        # Simulate K=1 compaction boundary (T10 / T12)
        st.record_compaction()
        st.advance_turn()
        proj = st.build_projection_payload()
        self.assertIsNotNone(proj)
        self.assertEqual(len(proj["active_heads"]), 1)
        self.assertEqual(len(proj["shelved_heads"]), 1)
        self.assertEqual(proj["shelved_heads"][0]["status"], "shelved_do_not_resume")
        self.assertEqual(proj["shelved_heads"][0]["shelved_topic"], "AI corporate CDS")
        self.assertEqual(proj["shelved_heads"][0]["compactions_crossed"], 1)
        self.assertEqual(proj["active_heads"][0]["compactions_crossed"], 1)

    def test_cf3_tail_user_placement_zero_dev_bytes_and_3tier_trim_priority(self):
        host_blocks = _make_static_host_blocks()
        proj_payload = sidecar.build_goal_projection_payload(
            active_heads=[
                {
                    "candidate_id": "goal-candidate:active-newest",
                    "status": "active_candidate",
                    "horizon": "open",
                    "summary": "Active newest direction " + ("A" * 120),
                    "verbatim_quote": "newest quote " + ("Q" * 60),
                    "age_turns": 0,
                    "compactions_crossed": 0,
                },
                {
                    "candidate_id": "goal-candidate:active-older",
                    "status": "active_candidate",
                    "horizon": "open",
                    "summary": "Active older direction " + ("B" * 120),
                    "verbatim_quote": "older quote " + ("R" * 60),
                    "age_turns": 2,
                    "compactions_crossed": 1,
                },
            ],
            shelved_heads=[
                {
                    "candidate_id": "goal-candidate:shelved-cds",
                    "status": "shelved_do_not_resume",
                    "horizon": "open",
                    "shelved_topic": "AI corporate CDS " + ("S" * 60),
                    "summary": "Shelved CDS",
                    "verbatim_quote": "CDS先搁置",
                    "age_turns": 3,
                    "compactions_crossed": 1,
                }
            ],
        )
        self.assertIsNotNone(proj_payload)
        self.assertLessEqual(sidecar.measure_goal_projection_bytes(proj_payload), 1600)

        # Build request with external volatile excerpt + final human user prompt
        ext_sem = {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "<external_uaea.semantic_interpretations>\n"
                    + json.dumps({"background": "X" * 1800, "current": "keep"}, ensure_ascii=False)
                    + "\n</external_uaea.semantic_interpretations>",
                }
            ],
        }
        req = {
            "model": "test-cf3",
            "instructions": "Static instructions",
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Dev base"}]},
                ext_sem,
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Final human prompt"}]},
            ],
        }

        # Normal projection: 0 B in developer, 9/9 static heads, placed strictly before final user prompt
        out_on, meta_on = daily_cf3_projection.project_request_cf3(
            copy.deepcopy(req),
            host_blocks=host_blocks,
            host_byte_limit=24000,
            host_injected_external_indices={1},
            goal_projection_payload=proj_payload,
        )
        self.assertTrue(meta_on["goal_projection_included"])
        self.assertEqual(meta_on["developer_mutable_goal_bytes"], 0)
        self.assertEqual(len(meta_on["static_head_keys"]), 9)
        self.assertLessEqual(meta_on["goal_projection_bytes"], 1600)
        self.assertLessEqual(meta_on["final_host_recovery_bytes"], 24000)

        dev_items = [it for it in out_on["input"] if it.get("role") == "developer"]
        self.assertFalse(any("uaea.goal_projection" in daily_cf3_projection._item_text(it) for it in dev_items))
        gp_idx = next(
            i for i, it in enumerate(out_on["input"]) if daily_cf3_projection._item_tag(it) == "uaea.goal_projection"
        )
        final_user_idx = next(
            i for i, it in enumerate(out_on["input"]) if daily_cf3_projection._item_text(it) == "Final human prompt"
        )
        self.assertEqual(out_on["input"][gp_idx]["role"], "user")
        self.assertLess(gp_idx, final_user_idx)

        # OFF arm (goal_projection_payload=None): 0 B leaked!
        out_off, meta_off = daily_cf3_projection.project_request_cf3(
            copy.deepcopy(req),
            host_blocks=host_blocks,
            host_byte_limit=24000,
            host_injected_external_indices={1},
            goal_projection_payload=None,
        )
        self.assertFalse(meta_off["goal_projection_included"])
        self.assertEqual(meta_off["goal_projection_bytes"], 0)
        self.assertFalse(any("uaea.goal_projection" in daily_cf3_projection._item_text(it) for it in out_off["input"]))

        # Tight byte limit forces exact 3-tier order:
        # (1) external volatile FIRST -> (2) shelved then oldest active in <uaea.goal_projection> SECOND -> (3) static head LAST
        tight_limit = meta_on["final_host_recovery_bytes"] - 2200
        out_tight, meta_tight = daily_cf3_projection.project_request_cf3(
            copy.deepcopy(req),
            host_blocks=host_blocks,
            host_byte_limit=tight_limit,
            host_injected_external_indices={1},
            goal_projection_payload=proj_payload,
        )
        self.assertLessEqual(meta_tight["final_host_recovery_bytes"], tight_limit)
        trims = meta_tight["budget_trimmed_keys"]
        # External volatile trimmed BEFORE any goal_projection trim
        ext_trim_idx = trims.index("uaea.semantic_interpretations.background")
        gp_trim_indices = [i for i, k in enumerate(trims) if k.startswith("uaea.goal_projection")]
        self.assertTrue(gp_trim_indices, f"Expected goal_projection trim receipts, got {trims}")
        self.assertLess(ext_trim_idx, gp_trim_indices[0])
        # Shelved head trimmed BEFORE active head
        self.assertTrue(trims[gp_trim_indices[0]].startswith("uaea.goal_projection.shelved:"))
        # All 9 static head keys preserved because Tier 1 + Tier 2 sufficed!
        self.assertEqual(len(meta_tight["static_head_keys"]), 9)
        self.assertTrue(meta_tight["goal_projection_trims"])

        # Extreme tight limit forces Tier 3 (static head keys trimmed STRICTLY LAST after Tier 1 & Tier 2)
        extreme_limit = meta_on["final_host_recovery_bytes"] - 3400
        _, meta_ext = daily_cf3_projection.project_request_cf3(
            copy.deepcopy(req),
            host_blocks=_make_static_host_blocks(extra_pad=1200),
            host_byte_limit=extreme_limit,
            host_injected_external_indices={1},
            goal_projection_payload=proj_payload,
        )
        ext_trims = meta_ext["budget_trimmed_keys"]
        self.assertIn("uaea.runtime_facts.model", ext_trims)
        static_trim_idx = ext_trims.index("uaea.runtime_facts.model")
        gp_indices_ext = [i for i, k in enumerate(ext_trims) if k.startswith("uaea.goal_projection")]
        self.assertTrue(gp_indices_ext)
        self.assertLess(max(gp_indices_ext), static_trim_idx)
        self.assertLessEqual(meta_ext["final_host_recovery_bytes"], extreme_limit)

    def test_end_to_end_49turn_mock_replay_on_frozen_corpus_and_gold(self):
        corpus_path = replay_mod.DEFAULT_CORPUS_PATH
        gold_path = replay_mod.DEFAULT_GOLD_PATH
        self.assertTrue(corpus_path.is_file(), f"Missing frozen corpus: {corpus_path}")
        self.assertTrue(gold_path.is_file(), f"Missing frozen gold: {gold_path}")

        gold_rows = replay_mod.load_jsonl(gold_path)
        self.assertEqual(len(gold_rows), 49)
        gold_map = {(r["session_id"], int(r["turn_index"])): r for r in gold_rows}

        report = replay_mod.replay_corpus(
            corpus_path=corpus_path,
            gold_path=gold_path,
            client=replay_mod.make_gold_oracle_mock_client(gold_map),
            model="pure-cpu-gold-oracle-mock",
            execution_mode="simulated_mock_gold_oracle",
        )
        self.assertEqual(report["turns_total"], 49)
        self.assertTrue(report["gate2_pass"], json.dumps(report["gates"], ensure_ascii=False, indent=2))
        self.assertEqual(report["gates"]["a_recall"]["I_total"], 5)
        self.assertEqual(report["gates"]["a_recall"]["I_hits"], 5)
        self.assertEqual(report["gates"]["a_recall"]["DX_total"], 28)
        self.assertEqual(report["gates"]["b_churn_and_multiplicity"]["CR_total"], 16)
        self.assertEqual(report["gates"]["b_churn_and_multiplicity"]["CR_churn_hits"], 0)
        self.assertLessEqual(report["gates"]["b_churn_and_multiplicity"]["max_active_multiplicity"], 2)
        self.assertEqual(report["gates"]["c_staleness_and_compaction"]["K1_total"], 6)
        self.assertEqual(report["gates"]["c_staleness_and_compaction"]["K1_survived"], 6)
        self.assertEqual(report["gates"]["c_staleness_and_compaction"]["K1_active_stale"], 0)
        self.assertEqual(report["gates"]["c_staleness_and_compaction"]["K1_summary_unmodified"], 6)
        self.assertEqual(report["gates"]["d_validator_integrity"]["admitted_fabricated_quotes"], 0)
        self.assertEqual(report["gates"]["d_validator_integrity"]["raw_rejected_count"], 0)
        self.assertEqual(report["gates"]["e_wire_budget_and_latency"]["max_developer_mutable_goal_bytes"], 0)
        self.assertEqual(report["gates"]["e_wire_budget_and_latency"]["max_off_arm_leaked_bytes"], 0)
        self.assertLessEqual(report["gates"]["e_wire_budget_and_latency"]["max_goal_projection_bytes"], 1600)
        self.assertLessEqual(report["gates"]["e_wire_budget_and_latency"]["max_host_wire_bytes"], 24000)

        # Negative check: noop baseline MUST fail Gate (a) and Gate (c) loudly!
        noop_report = replay_mod.replay_corpus(
            corpus_path=corpus_path,
            gold_path=gold_path,
            client=replay_mod.make_noop_mock_client(),
            model="pure-cpu-noop-mock",
            execution_mode="simulated_mock_noop",
        )
        self.assertFalse(noop_report["gate2_pass"])
        self.assertFalse(noop_report["gates"]["a_recall"]["pass"])
        self.assertFalse(noop_report["gates"]["c_staleness_and_compaction"]["pass"])


    def test_fix1_capture_restore_lifecycle_filtering_and_final_wire_audit(self):
        """External Audit Fix 1: Capture._restore() MUST strictly reuse lifecycle-approved candidates
        and audit final_arm_off_verified + candidate IDs directly from the final serialized outbound wire.
        """
        from research.goal_lifecycle import GuardedProjectionPolicy
        from test_daily_cf3_prefix_cache import _base_request, _make_capture, _make_runtime_blocks
        from test_daily_goal_lifecycle import _append_turn, _make_native_and_candidate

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

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tid = "thr-fix1-audit"

            # --- Case A: unconfirmed_aged candidate -> effective_wire_arm="off", 0 <uaea.goal_projection> blocks, final_arm_off_verified=True ---
            out_a = root / "case_aged"
            out_a.mkdir(parents=True)
            with ContinuityJournal(out_a / "profile", create=True) as st_a:
                cid_aged, ev_a = _make_native_and_candidate(
                    out_a,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Analyze liquidity and growth model.",
                    quote="liquidity and growth",
                    hypothesis="Liquidity-growth model.",
                    horizon="open",
                )
                st_a.append("EVENT", ev_a)
                _append_turn(st_a, tid, "t1", "in-1")
                _append_turn(st_a, tid, "t2", "in-2")
                _append_turn(st_a, tid, "t3", "in-3")

                cap_a = _make_capture(out_a, arm="off", blocks=_runtime_blocks_for_capture(tid, "in-3", "Follow-up turn 3"), thread_id=tid)
                cap_a.goal_store = st_a
                cap_a.goal_policy = GuardedProjectionPolicy(mode="guarded_projection", max_unconfirmed_age_turns=1)
                cap_a.goal_lock_mode = None
                cap_a.goal_sidecar_enabled = True
                cap_a.cf3_enabled = True

                q_a, _ = cap_a._restore(_make_req_for_capture("Follow-up turn 3"))
                tel_a = cap_a.last_goal_telemetry
                proof_a = json.loads((out_a / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertEqual(tel_a["effective_wire_arm"], "off")
                self.assertEqual(tel_a["suppressed_heads"][0]["candidate_id"], cid_aged)
                self.assertEqual(tel_a["suppressed_heads"][0]["status"], "unconfirmed_aged")
                self.assertNotIn("<uaea.goal_projection>", json.dumps(q_a, ensure_ascii=False))
                self.assertEqual(proof_a["goal_projection_block_count"], 0)
                self.assertEqual(proof_a["projected_goal_bytes"], 0)
                self.assertEqual(proof_a["projected_goal_candidate_ids"], [])
                self.assertTrue(proof_a["final_arm_off_verified"])

            # --- Case B: source_verification_failed_fail_closed (missing source file) -> 0 <uaea.goal_projection> blocks, final_arm_off_verified=True ---
            out_b = root / "case_missing_src"
            out_b.mkdir(parents=True)
            with ContinuityJournal(out_b / "profile", create=True) as st_b:
                native_b = out_b / "app-server-events.jsonl"
                cid_unv, ev_b = _make_native_and_candidate(
                    out_b,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Analyze liquidity with verified source.",
                    quote="Analyze liquidity",
                    hypothesis="Liquidity model.",
                    horizon="open",
                    native_path=native_b,
                )
                st_b.append("EVENT", ev_b)
                # Delete source file to trigger source_verification_failed_fail_closed!
                native_b.unlink()

                cap_b = _make_capture(out_b, arm="off", blocks=_runtime_blocks_for_capture(tid, "in-1", "Continue."), thread_id=tid)
                cap_b.goal_store = st_b
                cap_b.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap_b.goal_lock_mode = None
                cap_b.goal_sidecar_enabled = True
                cap_b.cf3_enabled = True

                q_b, _ = cap_b._restore(_make_req_for_capture("Continue."))
                tel_b = cap_b.last_goal_telemetry
                proof_b = json.loads((out_b / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertEqual(tel_b["effective_wire_arm"], "off")
                self.assertIn("source_verification_failed_fail_closed", tel_b["suppressed_heads"][0]["suppression_reasons"])
                self.assertEqual(tel_b["suppressed_heads"][0]["candidate_id"], cid_unv)
                self.assertNotIn("<uaea.goal_projection>", json.dumps(q_b, ensure_ascii=False))
                self.assertEqual(proof_b["goal_projection_block_count"], 0)
                self.assertEqual(proof_b["projected_goal_bytes"], 0)
                self.assertEqual(proof_b["projected_goal_candidate_ids"], [])
                self.assertTrue(proof_b["final_arm_off_verified"])

            # --- Case C: Normal Shadow (shadow_capture) -> 0 <uaea.goal_projection> blocks, final_arm_off_verified=True ---
            out_c = root / "case_shadow"
            out_c.mkdir(parents=True)
            with ContinuityJournal(out_c / "profile", create=True) as st_c:
                _, ev_c = _make_native_and_candidate(
                    out_c,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Shadow capture research goal.",
                    quote="Shadow capture",
                    hypothesis="Shadow hypothesis.",
                    horizon="open",
                )
                st_c.append("EVENT", ev_c)
                cap_c = _make_capture(out_c, arm="off", blocks=_runtime_blocks_for_capture(tid, "in-1", "Continue."), thread_id=tid)
                cap_c.goal_store = st_c
                cap_c.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap_c.goal_lock_mode = "shadow_capture"
                cap_c.goal_sidecar_enabled = True
                cap_c.cf3_enabled = True

                q_c, _ = cap_c._restore(_make_req_for_capture("Continue."))
                proof_c = json.loads((out_c / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertNotIn("<uaea.goal_projection>", json.dumps(q_c, ensure_ascii=False))
                self.assertEqual(proof_c["goal_projection_block_count"], 0)
                self.assertEqual(proof_c["projected_goal_bytes"], 0)
                self.assertTrue(proof_c["final_arm_off_verified"])

            # --- Case D: Valid lifecycle-approved ON candidate + coexisting suppressed candidate -> ONLY approved ID appears on wire ---
            out_d = root / "case_valid_on"
            out_d.mkdir(parents=True)
            with ContinuityJournal(out_d / "profile", create=True) as st_d:
                native_d = out_d / "app-server-events.jsonl"
                missing_native = out_d / "deleted-native.jsonl"
                cid_suppressed, ev_sup = _make_native_and_candidate(
                    out_d,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Unverified stale goal.",
                    quote="Unverified stale",
                    hypothesis="Must NOT appear on wire.",
                    horizon="open",
                    native_path=missing_native,
                )
                st_d.append("EVENT", ev_sup)
                missing_native.unlink()

                cid_approved, ev_ok = _make_native_and_candidate(
                    out_d,
                    thread_id=tid,
                    turn_id="t2",
                    call_id="c2",
                    input_id="in-2",
                    text="Approved research track.",
                    quote="Approved research",
                    hypothesis="Approved track ONLY.",
                    horizon="open",
                    native_path=native_d,
                )
                st_d.append("EVENT", ev_ok)

                cap_d = _make_capture(out_d, arm="off", blocks=_runtime_blocks_for_capture(tid, "in-2", "Continue approved."), thread_id=tid)
                cap_d.goal_store = st_d
                cap_d.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap_d.goal_lock_mode = None
                cap_d.goal_sidecar_enabled = True
                cap_d.cf3_enabled = True

                q_d, _ = cap_d._restore(_make_req_for_capture("Continue approved."))
                tel_d = cap_d.last_goal_telemetry
                proof_d = json.loads((out_d / "projection-proof-1.json").read_text(encoding="utf-8"))
                wire_audit_d = sidecar.inspect_outbound_goal_projection(q_d)
                self.assertEqual(tel_d["effective_wire_arm"], "on")
                self.assertEqual(wire_audit_d["goal_projection_block_count"], 1)
                self.assertEqual(wire_audit_d["projected_active_candidate_ids"], [cid_approved])
                self.assertNotIn(cid_suppressed, json.dumps(q_d, ensure_ascii=False))
                self.assertEqual(proof_d["goal_projection_block_count"], 1)
                self.assertEqual(proof_d["projected_goal_candidate_ids"], [cid_approved])
                self.assertEqual(proof_d["projected_goal_bytes"], wire_audit_d["projected_goal_bytes"])
                self.assertGreater(proof_d["projected_goal_bytes"], 0)
                self.assertLessEqual(proof_d["projected_goal_bytes"], sidecar.GOAL_PROJECTION_MAX_BYTES)
                self.assertFalse(proof_d["final_arm_off_verified"])

    def test_fix2_study_run_from_sidecar_terminal_status_and_strict_8_keys(self):
        """External Audit Fix 2: Through formal study.run_from() + fake CPU transport,
        sidecar MUST verify terminal status=='completed' before parsing/persisting and reject
        incomplete, missing-status, contradictory SSE/body, and 6-key JSON loudly while
        preserving main-turn delivery_complete=True.
        """
        import study
        from research.goal_lifecycle import GuardedProjectionPolicy

        prompt = "CPU sidecar turn: track liquidity and growth cleanly."
        valid_8key = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Track liquidity and growth cleanly.",
                "verbatim_quote": "track liquidity and growth",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )
        missing_2keys_6key = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Track liquidity and growth cleanly.",
                "verbatim_quote": "track liquidity and growth",
            },
            ensure_ascii=False,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "cpu-profiles" / "fix2_sidecar"
            home.mkdir(parents=True)
            ws = home / "workspace"
            ws.mkdir()
            (ws / "index.md").write_text("# Fix 2 CPU fixture\n", encoding="utf-8")

            old_p = dict(study.P)
            server = study.cpu_server()
            try:
                cases = [
                    (
                        "incomplete_valid_json",
                        {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output_text": valid_8key},
                        False,
                        "SIDECAR_RESPONSE_INCOMPLETE",
                        0,
                    ),
                    (
                        "missing_status",
                        {"output_text": valid_8key},
                        False,
                        "SIDECAR_MISSING_TERMINAL_STATUS",
                        0,
                    ),
                    (
                        "contradictory_sse_and_body",
                        {
                            "status": "completed",
                            "incomplete_details": None,
                            "_sse_terminal_events": [{"type": "response.incomplete", "status": "incomplete"}],
                            "output_text": valid_8key,
                        },
                        False,
                        "SIDECAR_TERMINAL_STATE_CONTRADICTORY",
                        0,
                    ),
                    (
                        "six_key_missing_nullable_fields",
                        {"status": "completed", "incomplete_details": None, "output_text": missing_2keys_6key},
                        False,
                        "MISSING_KEYS",
                        0,
                    ),
                    (
                        "exact_eight_key_completed",
                        {"status": "completed", "incomplete_details": None, "output_text": valid_8key},
                        True,
                        None,
                        1,
                    ),
                ]
                for name, fake_resp, expect_persisted, expect_err, expect_versions in cases:
                    out_dir = home / "runs" / name
                    with patch.object(study, "B", root),                          patch.object(study, "CPU", True),                          patch.object(study, "CPU_RUN_NAME", f"pilot-cpu-{name}"),                          patch.object(study, "PHASE", "human-input"),                          patch.object(study, "ARM", "off"),                          patch.object(study, "INPUT_ORIGIN", "cpu_fixture"),                          patch.object(study, "GOAL_PROJECTION_MODE", "shadow_capture"),                          patch.object(study, "GOAL_PROJECTION_POLICY", GuardedProjectionPolicy(mode="shadow_capture")),                          patch.object(study, "GOAL_SIDECAR_ENABLED", True),                          patch.object(study, "GOAL_SIDECAR_CLIENT", lambda _req, _r=fake_resp: _r):
                        study.P["source_root"] = str(ws)
                        res = study.run_from(None, out_dir, prompt, None)
                        self.assertEqual(res["classification"], "completed", name)
                        self.assertTrue(res["delivery_validation"]["delivery_complete"], name)
                        sc = res["goal_sidecar"]
                        self.assertEqual(sc["journal"]["persisted"], expect_persisted, name)
                        if expect_persisted:
                            self.assertTrue(sc["validation"]["valid"], name)
                            self.assertEqual(sc["journal"]["event"], "RESEARCH_GOAL_VERSION", name)
                            self.assertEqual(sc["journal"]["active_goal_id"], "", name)
                        else:
                            self.assertFalse(sc["validation"]["valid"], name)
                            self.assertEqual(sc["validation"]["error_code"], expect_err, name)
                            self.assertEqual(sc["journal"]["event"], "RESEARCH_GOAL_REJECTED", name)
                        # Verify ContinuityJournal persisted exact expected version count
                        with ContinuityJournal(out_dir / "profile", create=False) as st_chk:
                            self.assertEqual(len(st_chk.versions), expect_versions, name)
                            counts = st_chk.event_counts(res["thread"])
                            self.assertEqual(counts["proposals_accepted"], expect_versions, name)
                            self.assertEqual(counts["proposals_rejected"], 0 if expect_persisted else 1, name)
                        audit_rows = [
                            json.loads(l)
                            for l in (out_dir / "goal-sidecar-audit.jsonl").read_text(encoding="utf-8").splitlines()
                            if l.strip()
                        ]
                        self.assertEqual(len(audit_rows), 1, name)
            finally:
                study.P.clear()
                study.P.update(old_p)
                server.shutdown()
                server.server_close()

    def test_fix3_delayed_same_intent_k1_unknown_and_pacing_classification(self):
        """External Audit Fix 3:
        1. s09:T04 (noop X_turn) followed by s09:T05 (unrelated X_shelve refine) -> next_turn_any_action=True, same_intent=False.
        2. K=1 with missing compaction evidence/hash -> summary_unmodified=='UNKNOWN' (NOT True!), failing Gate c;
           linked paired receipts -> summary_unmodified is True with compaction_event_id + 64-char summary SHA-256.
        3. Thermal pacing classifies recovered, timeout_still_warm, telemetry_missing, and not_needed.
        """
        # --- 1. Delayed same-intent split ---
        dummy_wire = {
            "developer_mutable_goal_bytes": 0,
            "final_host_recovery_bytes": 1000,
            "goal_projection_bytes": 0,
            "off_arm_leaked_bytes": 0,
            "placed_before_final_user": True,
        }
        t04 = {
            "session_id": "step1a_s09",
            "turn_index": 4,
            "turn_id": "t04",
            "gold_label": "X_turn",
            "gold_horizon": "turn(t)",
            "gold_verbatim_quote": "再次尝试简单的网络搜索，看看还有没有超时的现象",
            "K": 0,
            "summary_conflict_gold": None,
            "summary_unmodified": None,
            "compaction_evidence": None,
            "latency_s": 1.0,
            "pacing_wait_s": 0.0,
            "pacing_status": "not_needed",
            "validation": {
                "valid": True,
                "operation": "noop",
                "proposal": {
                    "operation": "noop",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": "",
                    "verbatim_quote": "",
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
            },
            "admitted_fabricated_quote": False,
            "pre_active_count": 1,
            "pre_shelved_count": 0,
            "post_active_count": 1,
            "post_shelved_count": 0,
            "stale_x_turn_present": False,
            "shelved_topic_in_active": False,
            "wire_check": dummy_wire,
        }
        t05 = {
            "session_id": "step1a_s09",
            "turn_index": 5,
            "turn_id": "t05",
            "gold_label": "X_shelve",
            "gold_horizon": "open",
            "gold_verbatim_quote": "那么就先不看CDS数据",
            "K": 0,
            "summary_conflict_gold": None,
            "summary_unmodified": None,
            "compaction_evidence": None,
            "latency_s": 1.0,
            "pacing_wait_s": 0.0,
            "pacing_status": "not_needed",
            "validation": {
                "valid": True,
                "operation": "refine",
                "proposal": {
                    "operation": "refine",
                    "candidate_id": "goal-candidate:1",
                    "parent_id": None,
                    "horizon": "open",
                    "summary": "先不看CDS数据，继续推进建模。",
                    "verbatim_quote": "那么就先不看CDS数据",
                    "shelved_topic": "CDS数据",
                    "standing_constraint": None,
                },
            },
            "admitted_fabricated_quote": False,
            "pre_active_count": 1,
            "pre_shelved_count": 0,
            "post_active_count": 1,
            "post_shelved_count": 1,
            "stale_x_turn_present": False,
            "shelved_topic_in_active": False,
            "wire_check": dummy_wire,
        }
        rep_split = replay_mod.score_gate2(
            [t04, t05],
            corpus_path=replay_mod.DEFAULT_CORPUS_PATH,
            gold_path=replay_mod.DEFAULT_GOLD_PATH,
            model="unit-test",
            enable_thinking=False,
            execution_mode="unit_test",
        )
        bd_t04 = rep_split["gates"]["a_recall"]["dx_turn_breakdown"][0]
        self.assertEqual(bd_t04["turn_index"], 4)
        self.assertFalse(bd_t04["same_turn_hit"])
        self.assertTrue(bd_t04["next_turn_any_action_hit"])
        self.assertFalse(bd_t04["next_turn_same_intent_hit"])
        self.assertEqual(rep_split["gates"]["a_recall"]["dx_same_turn_hits"], 1)
        self.assertEqual(rep_split["gates"]["a_recall"]["dx_next_turn_same_intent_hits"], 1)
        self.assertEqual(rep_split["gates"]["a_recall"]["dx_next_turn_any_action_hits"], 2)

        # --- 2. K=1 compaction evidence fail-closed UNKNOWN vs linked paired receipts ---
        c_row_k1 = {
            "session_id": "step1a_s11",
            "thread_id": "thr-k1",
            "turn_id": "turn-10",
            "run_dir_name": "turn-20261205T192245-39f6c7d1",
            "compaction_before_or_during": {
                "compaction_during_turn": False,
                "compaction_count_cumulative": 3,
                "pairing_statuses": [],
                "summary_unmodified": [],
            },
        }
        ev_missing = replay_mod.resolve_k1_compaction_evidence(c_row_k1, [])
        self.assertEqual(ev_missing["evidence_status"], "UNKNOWN")
        self.assertEqual(ev_missing["summary_unmodified"], "UNKNOWN")

        # Receipt with missing 64-char hash also fails closed to UNKNOWN
        ev_bad_hash = replay_mod.resolve_k1_compaction_evidence(
            c_row_k1,
            [
                {
                    "compaction_id": "thr-k1:prev:item:c3",
                    "thread_id": "thr-k1",
                    "turn_id": "turn-prev",
                    "compaction_ordinal": 3,
                    "pairing_status": "paired",
                    "summary_unmodified": True,
                    "compaction_summary_sha256": "",
                    "_run_dir_name": "turn-20261205T190255-92e2dead",
                    "_source_file": "/fake/compaction-paired-audit.jsonl",
                }
            ],
        )
        self.assertEqual(ev_bad_hash["evidence_status"], "UNKNOWN")
        self.assertEqual(ev_bad_hash["summary_unmodified"], "UNKNOWN")

        # Valid preceding paired receipt with matching summary text & outbound input[0] verifies cryptographically
        with tempfile.TemporaryDirectory() as ctd:
            cdir = Path(ctd) / "turn-20261205T190255-92e2dead"
            cdir.mkdir(parents=True)
            summary_txt = "Compaction summary payload for synthetic c3 verification."
            valid_sha = hashlib.sha256(summary_txt.encode("utf-8")).hexdigest()
            (cdir / "actual-projected-request-1.json").write_text(
                json.dumps(
                    {"input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": summary_txt}]}]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            audit_p = cdir / "compaction-paired-audit.jsonl"
            audit_p.write_text("", encoding="utf-8")
            ev_ok = replay_mod.resolve_k1_compaction_evidence(
                c_row_k1,
                [
                    {
                        "compaction_id": "thr-k1:prev:item:c3",
                        "thread_id": "thr-k1",
                        "turn_id": "turn-prev",
                        "compaction_ordinal": 3,
                        "pairing_status": "paired",
                        "summary_unmodified": True,
                        "raw_compaction_summary": summary_txt,
                        "summary_source_location": "input[0]",
                        "post_compaction_first_outbound": {"attempt": 1},
                        "compaction_summary_sha256": valid_sha,
                        "_run_dir_name": "turn-20261205T190255-92e2dead",
                        "_source_file": str(audit_p),
                    }
                ],
            )
            self.assertEqual(ev_ok["evidence_status"], "verified")
            self.assertTrue(ev_ok["verified"])
            self.assertIs(ev_ok["summary_unmodified"], True)
            self.assertEqual(ev_ok["compaction_event_id"], "thr-k1:prev:item:c3")
            self.assertEqual(ev_ok["compaction_summary_sha256"], valid_sha)
            self.assertEqual(ev_ok["recomputed_summary_sha256"], valid_sha)
            self.assertEqual(ev_ok["outbound_item_sha256"], valid_sha)
            self.assertEqual(ev_ok["link_mode"], "preceding_run_by_compaction_ordinal")

        # Full replay with missing real_user_root fails closed to 6/6 UNKNOWN and Gate c FAIL!
        with tempfile.TemporaryDirectory() as empty_ru:
            gold_rows = replay_mod.load_jsonl(replay_mod.DEFAULT_GOLD_PATH)
            gold_map = {(r["session_id"], int(r["turn_index"])): r for r in gold_rows}
            rep_unk = replay_mod.replay_corpus(
                corpus_path=replay_mod.DEFAULT_CORPUS_PATH,
                gold_path=replay_mod.DEFAULT_GOLD_PATH,
                client=replay_mod.make_gold_oracle_mock_client(gold_map),
                model="unit-test-missing-ru",
                execution_mode="simulated_mock_gold_oracle",
                real_user_root=Path(empty_ru),
            )
            gc = rep_unk["gates"]["c_staleness_and_compaction"]
            self.assertFalse(gc["pass"])
            self.assertEqual(gc["K1_summary_unmodified_unknown"], 6)
            self.assertEqual(gc["K1_summary_unmodified_verified_true"], 0)
            self.assertTrue(all(d["summary_unmodified"] == "UNKNOWN" for d in gc["K1_details"]))

        # --- 3. Thermal pacing outcome classification ---
        with tempfile.TemporaryDirectory() as gtd:
            gd = Path(gtd)
            # 3a. telemetry_missing (no linux-metrics.json)
            p_miss = replay_mod.wait_for_thermal_pacing(gd, poll_s=0.01, max_wait_s=0.05)
            self.assertEqual(p_miss["status"], "telemetry_missing")

            # 3b. not_needed (cool frame)
            (gd / "linux-metrics.json").write_text(json.dumps({"gpu_temp_c": 55.0, "gpu_t_limit_c": 35.0}), encoding="utf-8")
            p_ok = replay_mod.wait_for_thermal_pacing(gd, poll_s=0.01, max_wait_s=0.05)
            self.assertEqual(p_ok["status"], "not_needed")
            self.assertFalse(p_ok["paced"])

            # 3c. timeout_still_warm (stays hot past max_wait_s)
            (gd / "linux-metrics.json").write_text(json.dumps({"gpu_temp_c": 82.0, "gpu_t_limit_c": 8.0}), encoding="utf-8")
            p_to = replay_mod.wait_for_thermal_pacing(gd, poll_s=0.01, max_wait_s=0.03)
            self.assertEqual(p_to["status"], "timeout_still_warm")
            self.assertTrue(p_to["paced"])

            # 3d. recovered (hot on poll 1, cool on poll 2)
            frames = iter([{"gpu_temp_c": 80.0, "gpu_t_limit_c": 10.0}, {"gpu_temp_c": 70.0, "gpu_t_limit_c": 20.0}])
            with patch.object(replay_mod, "_read_guard_thermal_frame", side_effect=lambda _d: next(frames)):
                p_rec = replay_mod.wait_for_thermal_pacing(gd, poll_s=0.01, max_wait_s=1.0)
            self.assertEqual(p_rec["status"], "recovered")
            self.assertTrue(p_rec["paced"])

    def test_edge_case_1_user_quoted_goal_projection_vs_host_leak_on_off_arm(self):
        """External Re-Audit Edge Case 1:
        - User-authored prompt quoting `<uaea.goal_projection>` in Shadow/OFF MUST pass verbatim
          for BOTH goal_sidecar_enabled=False and goal_sidecar_enabled=True (0 Host Goal blocks,
          final_arm_off_verified=True).
        - Genuine Host-injected `<uaea.goal_projection>` on OFF arm MUST still fail closed
          with `GOAL_PROJECTION_LEAK_ON_OFF_ARM`.
        """
        import study
        from research.goal_lifecycle import GuardedProjectionPolicy
        from test_daily_cf3_prefix_cache import _base_request, _make_capture, _make_runtime_blocks
        from test_daily_goal_lifecycle import _make_native_and_candidate

        user_quote_prompt = "请解释日志里的 <uaea.goal_projection> 标签"
        tid = "thr-edge1-quote"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1a & 1b. User prompt quoting <uaea.goal_projection> passes verbatim for BOTH sidecar False and True
            for sc_flag in (False, True):
                out_dir = root / f"user_quote_sc_{int(sc_flag)}"
                out_dir.mkdir(parents=True)
                with ContinuityJournal(out_dir / "profile", create=True) as st:
                    _, ev = _make_native_and_candidate(
                        st_tmp := out_dir,
                        thread_id=tid,
                        turn_id="t1",
                        call_id="c1",
                        input_id="in-1",
                        text="Shadow research objective.",
                        quote="Shadow research",
                        hypothesis="Shadow research objective.",
                        horizon="open",
                    )
                    st.append("EVENT", ev)
                    blocks = _make_runtime_blocks(user_text=user_quote_prompt)
                    gv = json.loads(blocks["uaea.goal_hypotheses"]["value"])
                    gv["thread_id"] = tid
                    blocks["uaea.goal_hypotheses"]["value"] = json.dumps(gv, ensure_ascii=False)
                    sem = json.loads(blocks["uaea.semantic_state_projection"]["value"])
                    sem["thread_id"] = tid
                    blocks["uaea.semantic_state_projection"]["value"] = json.dumps(sem, ensure_ascii=False)

                    cap = _make_capture(out_dir, arm="off", blocks=blocks, thread_id=tid)
                    cap.goal_store = st
                    cap.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                    cap.goal_lock_mode = "shadow_capture"
                    cap.goal_sidecar_enabled = sc_flag
                    cap.cf3_enabled = True

                    req = _base_request(
                        [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": user_quote_prompt}],
                            }
                        ]
                    )
                    q_out, _ = cap._restore(req)
                    proof = json.loads((out_dir / "projection-proof-1.json").read_text(encoding="utf-8"))
                    self.assertIn(user_quote_prompt, json.dumps(q_out, ensure_ascii=False))
                    self.assertEqual(proof["goal_projection_block_count"], 0, f"sc={sc_flag}")
                    self.assertEqual(proof["projected_goal_bytes"], 0, f"sc={sc_flag}")
                    self.assertEqual(proof["projected_goal_candidate_ids"], [], f"sc={sc_flag}")
                    self.assertTrue(proof["final_arm_off_verified"], f"sc={sc_flag}")

            # 2. Genuine Host-injected <uaea.goal_projection> on OFF arm MUST still raise GOAL_PROJECTION_LEAK_ON_OFF_ARM
            out_leak = root / "host_leak_off"
            out_leak.mkdir(parents=True)
            with ContinuityJournal(out_leak / "profile", create=True) as st_leak:
                _, ev_l = _make_native_and_candidate(
                    out_leak,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Shadow leak test.",
                    quote="Shadow leak",
                    hypothesis="Must not leak on OFF arm.",
                    horizon="open",
                )
                st_leak.append("EVENT", ev_l)
                blocks_l = _make_runtime_blocks(user_text="Normal prompt.")
                gv_l = json.loads(blocks_l["uaea.goal_hypotheses"]["value"])
                gv_l["thread_id"] = tid
                blocks_l["uaea.goal_hypotheses"]["value"] = json.dumps(gv_l, ensure_ascii=False)
                sem_l = json.loads(blocks_l["uaea.semantic_state_projection"]["value"])
                sem_l["thread_id"] = tid
                blocks_l["uaea.semantic_state_projection"]["value"] = json.dumps(sem_l, ensure_ascii=False)

                cap_l = _make_capture(out_leak, arm="off", blocks=blocks_l, thread_id=tid)
                cap_l.goal_store = st_leak
                cap_l.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap_l.goal_lock_mode = "shadow_capture"
                cap_l.goal_sidecar_enabled = True
                cap_l.cf3_enabled = True

                real_proj = daily_cf3_projection.project_request_cf3
                leaked_payload = {
                    "active_heads": [
                        {
                            "candidate_id": "goal-candidate:leaked123",
                            "status": "active_candidate",
                            "horizon": "open",
                            "summary": "Leaked candidate",
                            "verbatim_quote": "Shadow leak",
                            "age_turns": 0,
                            "compactions_crossed": 0,
                        }
                    ],
                    "shelved_heads": [],
                }

                def _injecting_cf3(*args, **kwargs):
                    kwargs["goal_projection_payload"] = leaked_payload
                    return real_proj(*args, **kwargs)

                req_l = _base_request(
                    [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Normal prompt."}]}]
                )
                with patch.object(daily_cf3_projection, "project_request_cf3", side_effect=_injecting_cf3):
                    with self.assertRaises(study.StopRequested) as ctx:
                        cap_l._restore(req_l)
                self.assertIn("GOAL_PROJECTION_LEAK_ON_OFF_ARM", str(ctx.exception))

    def test_edge_case_2_sse_response_id_binding_a_to_a_vs_a_to_b(self):
        """External Re-Audit Edge Case 2:
        Through formal SSE parser + temporary ContinuityJournal:
        - Matching response_id (`resp_A -> resp_A`) succeeds (1 version, audit records verified `response_id="resp_A"`).
        - Mismatched response_id (`resp_A -> resp_B`) fails closed (`SIDECAR_SSE_RESPONSE_ID_MISMATCH`,
          `persisted=False`, 0 versions written, rejection receipt recorded).
        """
        user_req = "Track liquidity and growth cleanly."
        valid_8key = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Track liquidity and growth cleanly.",
                "verbatim_quote": "Track liquidity and growth",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )

        def _make_sse(created_id: str, completed_id: str) -> str:
            events = [
                {"type": "response.created", "response": {"id": created_id, "status": "in_progress"}},
                {
                    "type": "response.output_item.done",
                    "response_id": created_id,
                    "item": {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": valid_8key}],
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "id": completed_id,
                        "status": "completed",
                        "incomplete_details": None,
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "status": "completed",
                                "content": [{"type": "output_text", "text": valid_8key}],
                            }
                        ],
                    },
                },
            ]
            return "\n".join(f"data: {json.dumps(ev, ensure_ascii=False)}" for ev in events) + "\ndata: [DONE]\n"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # Case 1: Matching resp_A -> resp_A succeeds and records response_id="resp_A"
            out_ok = root / "sse_a_to_a"
            out_ok.mkdir(parents=True)
            with ContinuityJournal(out_ok / "profile", create=True) as st_ok:
                in_ok = _make_journal_input_record("th-sse-ok", "t1", "in-1", user_req)
                parsed_ok = sidecar.parse_responses_sse_stream(_make_sse("resp_A", "resp_A"))
                audit_ok = sidecar.run_post_turn_sidecar_for_journal(
                    store=st_ok,
                    thread_id="th-sse-ok",
                    turn_id="t1",
                    user_request=user_req,
                    assistant_final_text="ok",
                    out_dir=out_ok,
                    base_url="http://127.0.0.1:1",
                    model="sse-test",
                    client=lambda _req: parsed_ok,
                    input_record=in_ok,
                )
                self.assertTrue(audit_ok["response_terminal_ok"])
                self.assertEqual(audit_ok["response_id"], "resp_A")
                self.assertTrue(audit_ok["validation"]["valid"])
                self.assertTrue(audit_ok["journal"]["persisted"])
                self.assertEqual(audit_ok["journal"]["event"], "RESEARCH_GOAL_VERSION")
                self.assertEqual(len(st_ok.versions), 1)
                disk_row_ok = json.loads((out_ok / "goal-sidecar-audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(disk_row_ok["response_id"], "resp_A")

            # Case 2: Mismatched resp_A -> resp_B fails closed (persisted=False, 0 versions, rejection receipt)
            out_bad = root / "sse_a_to_b"
            out_bad.mkdir(parents=True)
            with ContinuityJournal(out_bad / "profile", create=True) as st_bad:
                in_bad = _make_journal_input_record("th-sse-bad", "t1", "in-1", user_req)
                parsed_bad = sidecar.parse_responses_sse_stream(_make_sse("resp_A", "resp_B"))
                audit_bad = sidecar.run_post_turn_sidecar_for_journal(
                    store=st_bad,
                    thread_id="th-sse-bad",
                    turn_id="t1",
                    user_request=user_req,
                    assistant_final_text="ok",
                    out_dir=out_bad,
                    base_url="http://127.0.0.1:1",
                    model="sse-test",
                    client=lambda _req: parsed_bad,
                    input_record=in_bad,
                )
                self.assertFalse(audit_bad["response_terminal_ok"])
                self.assertIsNone(audit_bad["response_id"])
                self.assertFalse(audit_bad["validation"]["valid"])
                self.assertEqual(audit_bad["validation"]["error_code"], "SIDECAR_SSE_RESPONSE_ID_MISMATCH")
                self.assertFalse(audit_bad["journal"]["persisted"])
                self.assertEqual(audit_bad["journal"]["event"], "RESEARCH_GOAL_REJECTED")
                self.assertEqual(len(st_bad.versions), 0)
                self.assertEqual(st_bad.event_counts("th-sse-bad")["proposals_accepted"], 0)
                self.assertEqual(st_bad.event_counts("th-sse-bad")["proposals_rejected"], 1)
                disk_row_bad = json.loads((out_bad / "goal-sidecar-audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(disk_row_bad["validation"]["error_code"], "SIDECAR_SSE_RESPONSE_ID_MISMATCH")

    def test_edge_case_3_k1_compaction_sha256_recompute_and_outbound_crosscheck(self):
        """External Re-Audit Edge Case 3:
        - Authentic real `s11:T10` paired receipt (`c3`, `input[23]`, `207b6a57...`) verifies `True`
          via recomputed SHA-256 + outbound `actual-projected-request-4.json` cross-check.
        - Mutating `compaction_summary_sha256` to `"0"*64` MUST fail closed (`verified=False`, `"UNKNOWN"`).
        - Mutating outbound `input[23]` summary text MUST fail closed (`verified=False`, `"UNKNOWN"`).
        """
        corpus_rows = replay_mod.load_jsonl(replay_mod.DEFAULT_CORPUS_PATH)
        s11_t10 = next(r for r in corpus_rows if r["session_id"] == "step1a_s11" and int(r["turn_index"]) == 10)
        real_receipts = replay_mod._load_compaction_paired_receipts(replay_mod.DEFAULT_REAL_USER_ROOT, "step1a_s11")
        expected_c3_sha = "207b6a57b5aa4a73b1e409f6525a337ef1fac456f35156907f05ef72c1368b23"

        # 1. Authentic s11:T10 (c3, input[23], 207b6a57...) verifies True
        ev_auth = replay_mod.resolve_k1_compaction_evidence(s11_t10, real_receipts)
        self.assertTrue(ev_auth["verified"])
        self.assertEqual(ev_auth["evidence_status"], "verified")
        self.assertIs(ev_auth["summary_unmodified"], True)
        self.assertEqual(ev_auth["summary_source_location"], "input[23]")
        self.assertEqual(ev_auth["compaction_summary_sha256"], expected_c3_sha)
        self.assertEqual(ev_auth["recomputed_summary_sha256"], expected_c3_sha)
        self.assertEqual(ev_auth["outbound_item_sha256"], expected_c3_sha)

        # 2. Mutating compaction_summary_sha256 in memory to "0"*64 MUST fail closed
        tampered_hash_receipts = copy.deepcopy(real_receipts)
        for rec in tampered_hash_receipts:
            if rec.get("compaction_ordinal") == 3:
                rec["compaction_summary_sha256"] = "0" * 64
        ev_zero_hash = replay_mod.resolve_k1_compaction_evidence(s11_t10, tampered_hash_receipts)
        self.assertFalse(ev_zero_hash["verified"])
        self.assertEqual(ev_zero_hash["evidence_status"], "UNKNOWN")
        self.assertEqual(ev_zero_hash["summary_unmodified"], "UNKNOWN")
        self.assertEqual(ev_zero_hash["reason"], "SUMMARY_SHA256_MISMATCH")

        # 3. Mutating outbound input[23] summary text in a temp copy MUST fail closed
        orig_c3 = next(r for r in real_receipts if r.get("compaction_ordinal") == 3)
        orig_run_dir = Path(orig_c3["_source_file"]).parent
        with tempfile.TemporaryDirectory() as td:
            fake_run = Path(td) / "step1a_s11" / "runs" / orig_run_dir.name
            fake_run.mkdir(parents=True)
            (fake_run / "compaction-paired-audit.jsonl").write_bytes(
                (orig_run_dir / "compaction-paired-audit.jsonl").read_bytes()
            )
            req_name = f"actual-projected-request-{orig_c3['post_compaction_first_outbound']['attempt']}.json"
            req_data = json.loads((orig_run_dir / req_name).read_text(encoding="utf-8"))
            req_data["input"][23]["content"][0]["text"] += " [TAMPERED]"
            (fake_run / req_name).write_text(json.dumps(req_data, ensure_ascii=False), encoding="utf-8")

            fake_receipts = replay_mod._load_compaction_paired_receipts(Path(td), "step1a_s11")
            ev_tampered_out = replay_mod.resolve_k1_compaction_evidence(s11_t10, fake_receipts)
            self.assertFalse(ev_tampered_out["verified"])
            self.assertEqual(ev_tampered_out["evidence_status"], "UNKNOWN")
            self.assertEqual(ev_tampered_out["summary_unmodified"], "UNKNOWN")
            self.assertEqual(ev_tampered_out["reason"], "OUTBOUND_ITEM_TEXT_OR_HASH_MISMATCH")

    def test_fix_a_multipart_developer_goal_projection_intercepted_while_user_quote_passes(self):
        """Final Re-Audit Fix A:
        1. Formal Capture._restore() Shadow/OFF with a multi-part `role="developer"` message
           where part 0 is `<context>普通说明</context>` and part 1 is a genuine
           `<uaea.goal_projection>...</uaea.goal_projection>` block MUST be intercepted
           before dispatch (never allowed through with `final_arm_off_verified=True`).
        2. Multi-part Host-owned `role="user"` message hiding `<uaea.goal_projection>` in part 1
           behind `<external_uaea.current_user_request>` in part 0 is ALSO caught.
        3. User prompt `"请解释日志里的 <uaea.goal_projection> 标签"` still passes verbatim
           with 0 Host Goal blocks, 0 bytes, and `final_arm_off_verified=True`.
        """
        import study
        from research.goal_lifecycle import GuardedProjectionPolicy
        from test_daily_cf3_prefix_cache import _base_request, _make_capture, _make_runtime_blocks
        from test_daily_goal_lifecycle import _make_native_and_candidate

        tid = "thr-fix-a-multipart"
        fake_goal_proj_block = (
            "<uaea.goal_projection>\n"
            + json.dumps(
                {
                    "schema": "uaea.goal_projection.v1",
                    "authority": "candidate_non_adopted",
                    "active_goal_id": "",
                    "active_heads": [
                        {
                            "candidate_id": "goal-candidate:hidden-dev-part1",
                            "status": "active_candidate",
                            "horizon": "open",
                            "summary": "Hidden in developer part 1",
                            "verbatim_quote": "Hidden",
                        }
                    ],
                    "shelved_heads": [],
                },
                ensure_ascii=False,
            )
            + "\n</uaea.goal_projection>"
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Multi-part developer message: part 0 <context>...</context>, part 1 <uaea.goal_projection>...</uaea.goal_projection>
            out_dev = root / "dev_multipart"
            out_dev.mkdir(parents=True)
            with ContinuityJournal(out_dev / "profile", create=True) as st_dev:
                _, ev_d = _make_native_and_candidate(
                    out_dev,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Shadow objective.",
                    quote="Shadow objective",
                    hypothesis="Shadow objective.",
                    horizon="open",
                )
                st_dev.append("EVENT", ev_d)
                blocks_d = _make_runtime_blocks(user_text="Normal prompt.")
                gv_d = json.loads(blocks_d["uaea.goal_hypotheses"]["value"])
                gv_d["thread_id"] = tid
                blocks_d["uaea.goal_hypotheses"]["value"] = json.dumps(gv_d, ensure_ascii=False)
                sem_d = json.loads(blocks_d["uaea.semantic_state_projection"]["value"])
                sem_d["thread_id"] = tid
                blocks_d["uaea.semantic_state_projection"]["value"] = json.dumps(sem_d, ensure_ascii=False)

                cap_d = _make_capture(out_dev, arm="off", blocks=blocks_d, thread_id=tid)
                cap_d.goal_store = st_dev
                cap_d.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap_d.goal_lock_mode = "shadow_capture"
                cap_d.goal_sidecar_enabled = True
                cap_d.cf3_enabled = True

                req_dev_multipart = _base_request(
                    [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {"type": "input_text", "text": "<context>普通说明</context>"},
                                {"type": "input_text", "text": fake_goal_proj_block},
                            ],
                        },
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Normal prompt."}],
                        },
                    ]
                )
                with self.assertRaises(study.StopRequested) as ctx_dev:
                    cap_d._restore(req_dev_multipart)
                self.assertIn("DEVELOPER_GOAL_PROJECTION_FORBIDDEN", str(ctx_dev.exception))

            # 2. Standalone multi-part Host-owned role="user" hiding <uaea.goal_projection> in part 1 behind part 0
            host_multipart_req = {
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "<external_uaea.current_user_request>{\"text\":\"hi\"}</external_uaea.current_user_request>"},
                            {"type": "input_text", "text": fake_goal_proj_block},
                        ],
                    }
                ]
            }
            audit_hm = sidecar.inspect_outbound_goal_projection(host_multipart_req, host_owned_indices={0})
            self.assertEqual(audit_hm["goal_projection_block_count"], 1)
            self.assertGreater(audit_hm["projected_goal_bytes"], 0)
            self.assertEqual(audit_hm["projected_active_candidate_ids"], ["goal-candidate:hidden-dev-part1"])

            # 3. Positive user-quote case still passes verbatim (0 blocks, 0 bytes, final_arm_off_verified=True)
            out_uq = root / "user_quote_positive"
            out_uq.mkdir(parents=True)
            user_quote_prompt = "请解释日志里的 <uaea.goal_projection> 标签"
            with ContinuityJournal(out_uq / "profile", create=True) as st_uq:
                _, ev_u = _make_native_and_candidate(
                    out_uq,
                    thread_id=tid,
                    turn_id="t1",
                    call_id="c1",
                    input_id="in-1",
                    text="Shadow objective.",
                    quote="Shadow objective",
                    hypothesis="Shadow objective.",
                    horizon="open",
                )
                st_uq.append("EVENT", ev_u)
                blocks_u = _make_runtime_blocks(user_text=user_quote_prompt)
                gv_u = json.loads(blocks_u["uaea.goal_hypotheses"]["value"])
                gv_u["thread_id"] = tid
                blocks_u["uaea.goal_hypotheses"]["value"] = json.dumps(gv_u, ensure_ascii=False)
                sem_u = json.loads(blocks_u["uaea.semantic_state_projection"]["value"])
                sem_u["thread_id"] = tid
                blocks_u["uaea.semantic_state_projection"]["value"] = json.dumps(sem_u, ensure_ascii=False)

                cap_u = _make_capture(out_uq, arm="off", blocks=blocks_u, thread_id=tid)
                cap_u.goal_store = st_uq
                cap_u.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap_u.goal_lock_mode = "shadow_capture"
                cap_u.goal_sidecar_enabled = True
                cap_u.cf3_enabled = True

                req_uq = _base_request(
                    [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_quote_prompt}]}]
                )
                q_uq, _ = cap_u._restore(req_uq)
                proof_uq = json.loads((out_uq / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertIn(user_quote_prompt, json.dumps(q_uq, ensure_ascii=False))
                self.assertEqual(proof_uq["goal_projection_block_count"], 0)
                self.assertEqual(proof_uq["projected_goal_bytes"], 0)
                self.assertTrue(proof_uq["final_arm_off_verified"])

    def test_fix_b_sse_intra_event_response_id_conflict_vs_matching(self):
        """Final Re-Audit Fix B:
        Through formal SSE parser + temporary ContinuityJournal:
        1. Matching intra-event IDs (`response.output_item.done` outer `resp_A` + `item.response_id="resp_A"`,
           `created`/`completed`=`resp_A`) -> succeeds (`1` RESEARCH_GOAL_VERSION, verified `"response_id": "resp_A"`).
        2. Conflicting intra-event IDs (`response.output_item.done` outer `resp_A` + `item.response_id="resp_B"`,
           `created`/`completed`=`resp_A`) -> loudly rejected (`SIDECAR_SSE_RESPONSE_ID_MISMATCH`), conflict
           evidence preserved in rejection receipt, `persisted=False`, `0` new RESEARCH_GOAL_VERSION.
        """
        user_req = "Track liquidity and growth cleanly."
        valid_8key = json.dumps(
            {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "Track liquidity and growth cleanly.",
                "verbatim_quote": "Track liquidity and growth",
                "shelved_topic": None,
                "standing_constraint": None,
            },
            ensure_ascii=False,
        )

        def _make_intra_sse(item_nested_rid: str) -> str:
            events = [
                {"type": "response.created", "response": {"id": "resp_A", "status": "in_progress"}},
                {
                    "type": "response.output_item.done",
                    "response_id": "resp_A",
                    "item": {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "response_id": item_nested_rid,
                        "content": [{"type": "output_text", "text": valid_8key}],
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_A",
                        "status": "completed",
                        "incomplete_details": None,
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "status": "completed",
                                "content": [{"type": "output_text", "text": valid_8key}],
                            }
                        ],
                    },
                },
            ]
            return "\n".join(f"data: {json.dumps(ev, ensure_ascii=False)}" for ev in events) + "\ndata: [DONE]\n"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Matching intra-event IDs (resp_A + item.response_id="resp_A") -> succeeds
            out_ok = root / "intra_match"
            out_ok.mkdir(parents=True)
            with ContinuityJournal(out_ok / "profile", create=True) as st_ok:
                in_ok = _make_journal_input_record("th-intra-ok", "t1", "in-1", user_req)
                parsed_ok = sidecar.parse_responses_sse_stream(_make_intra_sse("resp_A"))
                self.assertEqual(parsed_ok["_sse_observed_response_ids"], ["resp_A"])
                audit_ok = sidecar.run_post_turn_sidecar_for_journal(
                    store=st_ok,
                    thread_id="th-intra-ok",
                    turn_id="t1",
                    user_request=user_req,
                    assistant_final_text="ok",
                    out_dir=out_ok,
                    base_url="http://127.0.0.1:1",
                    model="sse-intra-test",
                    client=lambda _req: parsed_ok,
                    input_record=in_ok,
                )
                self.assertTrue(audit_ok["response_terminal_ok"])
                self.assertEqual(audit_ok["response_id"], "resp_A")
                self.assertTrue(audit_ok["validation"]["valid"])
                self.assertTrue(audit_ok["journal"]["persisted"])
                self.assertEqual(audit_ok["journal"]["event"], "RESEARCH_GOAL_VERSION")
                self.assertEqual(len(st_ok.versions), 1)
                disk_ok = json.loads((out_ok / "goal-sidecar-audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(disk_ok["response_id"], "resp_A")

            # 2. Conflicting intra-event IDs (outer resp_A + item.response_id="resp_B") -> loudly rejected
            out_bad = root / "intra_conflict"
            out_bad.mkdir(parents=True)
            with ContinuityJournal(out_bad / "profile", create=True) as st_bad:
                in_bad = _make_journal_input_record("th-intra-bad", "t1", "in-1", user_req)
                parsed_bad = sidecar.parse_responses_sse_stream(_make_intra_sse("resp_B"))
                self.assertEqual(parsed_bad["_sse_observed_response_ids"], ["resp_A", "resp_B"])
                audit_bad = sidecar.run_post_turn_sidecar_for_journal(
                    store=st_bad,
                    thread_id="th-intra-bad",
                    turn_id="t1",
                    user_request=user_req,
                    assistant_final_text="ok",
                    out_dir=out_bad,
                    base_url="http://127.0.0.1:1",
                    model="sse-intra-test",
                    client=lambda _req: parsed_bad,
                    input_record=in_bad,
                )
                self.assertFalse(audit_bad["response_terminal_ok"])
                self.assertIsNone(audit_bad["response_id"])
                self.assertEqual(audit_bad["observed_response_ids"], ["resp_A", "resp_B"])
                self.assertFalse(audit_bad["validation"]["valid"])
                self.assertEqual(audit_bad["validation"]["error_code"], "SIDECAR_SSE_RESPONSE_ID_MISMATCH")
                self.assertIn("resp_A", audit_bad["validation"]["reason"])
                self.assertIn("resp_B", audit_bad["validation"]["reason"])
                self.assertFalse(audit_bad["journal"]["persisted"])
                self.assertEqual(audit_bad["journal"]["event"], "RESEARCH_GOAL_REJECTED")
                self.assertEqual(len(st_bad.versions), 0)
                self.assertEqual(st_bad.event_counts("th-intra-bad")["proposals_accepted"], 0)
                self.assertEqual(st_bad.event_counts("th-intra-bad")["proposals_rejected"], 1)
                disk_bad = json.loads((out_bad / "goal-sidecar-audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(disk_bad["validation"]["error_code"], "SIDECAR_SSE_RESPONSE_ID_MISMATCH")
                self.assertEqual(disk_bad["observed_response_ids"], ["resp_A", "resp_B"])

if __name__ == "__main__":
    unittest.main()

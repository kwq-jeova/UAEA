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


def _make_verified_journal_input(native_path: Path, thread_id: str, turn_id: str, input_id: str, text: str) -> tuple[dict, dict]:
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
    raw = native_path.read_bytes()
    tsha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rec = _make_journal_input_record(thread_id, turn_id, input_id, text)
    org = {
        "path": str(native_path),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "thread_id": thread_id,
        "turn_id": turn_id,
        "text_sha256": tsha,
    }
    return rec, org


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
            session_constraints=["不要输出代码"],
        )
        self.assertEqual(req_default["tools"], [])
        self.assertEqual(req_default["max_output_tokens"], 512)
        self.assertEqual(req_default["chat_template_kwargs"], {"enable_thinking": False})
        total_chars = sum(len(daily_cf3_projection._item_text(it)) for it in req_default["input"])
        self.assertLessEqual(total_chars, sidecar.SIDECAR_MAX_INPUT_CHARS)

        # Guardrail 3 & 4: Top-level existing_session_constraints, NO verbatim_quote on compact_active/shelved,
        # and explicitly renamed non-quotable assistant excerpt <= 360 chars
        user_payload = json.loads(daily_cf3_projection._item_text(req_default["input"][1]))
        self.assertEqual(user_payload["existing_session_constraints"], ["不要输出代码"])
        self.assertNotIn("standing_constraints", user_payload["active_heads"][0])
        self.assertNotIn("verbatim_quote", user_payload["active_heads"][0])
        self.assertIn(sidecar.SIDECAR_CONTEXT_EXCERPT_KEY, user_payload)
        self.assertNotIn("assistant_final_excerpt", user_payload)
        self.assertLessEqual(len(user_payload[sidecar.SIDECAR_CONTEXT_EXCERPT_KEY]), sidecar.SIDECAR_CONTEXT_EXCERPT_MAX_CHARS)

        # Domain-agnostic invariant: zero s07..s12 or step2_s02 domain terms in static contract
        low_contract = sidecar.SIDECAR_STATIC_CONTRACT.lower()
        for forbidden in (
            "cds", "soxx", "ndx", "fred", "capex", "dxy", "iphone", "nasdaq", "ecb",
            "nvidia", "tsmc", "qqq", "sofr", "黄仁勋", "隐含波动率", "回测",
        ):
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
        # Guardrail 4 whole-item drop order: oldest active -> lowest-priority constraint -> oldest shelved -> None
        self.assertTrue(trims[gp_trim_indices[0]].startswith("uaea.goal_projection.active:"))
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
        # Strip English parenthetical shelved-topic meta-reminders from synthetic oracle active_scope
        # (shelved topics belong strictly in shelved_heads, never inside active_heads.summary;
        # under unified fail-closed grounding, X_constraint turns on CJK prompts preserve the prior active head).
        gold_map = {}
        for r in gold_rows:
            row_copy = dict(r)
            scope = str(row_copy.get("gold_active_scope") or "")
            if "(keeping CDS shelved" in scope:
                scope = scope.split("(keeping CDS shelved", 1)[0].strip()
            row_copy["gold_active_scope"] = scope
            gold_map[(r["session_id"], int(r["turn_index"]))] = row_copy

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

            # --- Case A: expired turn(t) candidate -> effective_wire_arm="off", 0 <uaea.goal_projection> blocks, final_arm_off_verified=True ---
            out_a = root / "case_expired"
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
                    horizon="turn",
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
                self.assertEqual(tel_a["sidecar_effective_wire_arm"], "off")
                self.assertEqual(tel_a["suppressed_heads"][0]["candidate_id"], cid_aged)
                self.assertEqual(tel_a["suppressed_heads"][0]["status"], "expired_turn")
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
                _append_turn(st_d, tid, "t2", "in-2")
                _append_turn(st_d, tid, "t3", "in-3")
                _append_turn(st_d, tid, "t4", "in-4")

                cap_d = _make_capture(out_d, arm="off", blocks=_runtime_blocks_for_capture(tid, "in-4", "Continue approved."), thread_id=tid)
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


    def test_audit_group_a_t05_t06_t07_format_constraint_preserves_topic_and_allows_pivot_shelve(self):
        """Group A: T05->T06->T07 preserves IV + 最近一个月 topic while recording format rule;
        paired counterexamples prove genuine topic pivot (D) and shelve still replace/retire old heads.
        """
        t05_user = "确认，同时你可以根据最近一个月的相关数据，做个模型的初步构建和回测？"
        t05_summary = "用户确认按IV框架继续，并要求基于最近一个月数据做模型初步构建与回测。"
        t06_user = "建模过程和中间值可以不展示，我只看最后合成或者数据输入模型后的推理结果"
        t06_constraint = "建模过程和中间值不展示，仅看最后合成或数据输入模型后的推理结果"
        t06_bad_summary = "用户要求建模过程和中间值不展示，仅看最后合成或数据输入模型后的推理结果。"
        t07_user = "确认，继续推荐"

        # --- Path 1: SidecarStateMachine ---
        sm = sidecar.SidecarGoalState(thread_id="step2_s02_group_a")
        sm.advance_turn()
        v5 = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "establish",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": t05_summary,
                    "verbatim_quote": "根据最近一个月的相关数据，做个模型的初步构建和回测",
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=t05_user,
            active_candidate_ids=set(),
        )
        self.assertTrue(v5.valid, v5.reason)
        rec5 = sm.apply_validated_proposal(v5.proposal, turn_id="t05")
        cid5 = rec5["candidate_id"]

        # T06: constraint-only refine summary tries to wipe T05 topic -> Runtime guard preserves T05 topic
        sm.advance_turn()
        v6 = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "refine",
                    "candidate_id": cid5,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": t06_bad_summary,
                    "verbatim_quote": t06_user,
                    "shelved_topic": None,
                    "standing_constraint": t06_constraint,
                },
                ensure_ascii=False,
            ),
            user_request=t06_user,
            active_candidate_ids={cid5},
            active_head_horizons={cid5: "open"},
        )
        self.assertTrue(v6.valid, v6.reason)
        rec6 = sm.apply_validated_proposal(v6.proposal, turn_id="t06")
        self.assertTrue(rec6["summary_preserved_prior"])
        cid6 = rec6["candidate_id"]

        # T07: noop confirmation -> active head STILL carries IV + 最近一个月 AND presentation constraint
        sm.advance_turn()
        v7 = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "noop",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": "",
                    "verbatim_quote": "",
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=t07_user,
            active_candidate_ids={cid6},
            active_head_horizons={cid6: "open"},
        )
        self.assertTrue(v7.valid)
        sm.apply_validated_proposal(v7.proposal, turn_id="t07")
        active_t7 = sm.active_heads()
        self.assertEqual(len(active_t7), 1)
        self.assertIn("IV", active_t7[0].summary)
        self.assertIn("最近一个月", active_t7[0].summary)
        self.assertIn(t06_constraint, active_t7[0].standing_constraints)
        self.assertEqual(sm.active_goal_id, "")

        # Also verify compliant proposer (summary already preserves IV + 最近一个月) is NOT overwritten
        eff_ok, preserved_ok = sidecar.resolve_refined_summary(
            prior_summary=t05_summary,
            proposed_summary="按IV框架基于最近一个月数据做模型初步构建与回测，仅输出最终推理结果。",
            standing_constraint=t06_constraint,
        )
        self.assertFalse(preserved_ok)
        self.assertIn("IV", eff_ok)
        self.assertIn("最近一个月", eff_ok)

        # Counterexample 1: Genuine topic pivot (D, standing_constraint=None) MUST replace old topic
        sm.advance_turn()
        pivot_user = "我们换个新方向，接下来专门研究欧洲主权债收益率曲线与工业产出的滞后关系。"
        pivot_summary = "转向研究欧洲主权债收益率曲线与工业产出的滞后关系。"
        v_pivot = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "refine",
                    "candidate_id": cid6,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": pivot_summary,
                    "verbatim_quote": "专门研究欧洲主权债收益率曲线与工业产出的滞后关系",
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=pivot_user,
            active_candidate_ids={cid6},
            active_head_horizons={cid6: "open"},
        )
        self.assertTrue(v_pivot.valid, v_pivot.reason)
        rec_pivot = sm.apply_validated_proposal(v_pivot.proposal, turn_id="t08_pivot")
        self.assertFalse(rec_pivot["summary_preserved_prior"])
        cid_pivot = rec_pivot["candidate_id"]
        self.assertEqual(sm.active_heads()[0].summary, pivot_summary)
        self.assertNotIn("IV", sm.active_heads()[0].summary)
        # Standing constraint inherited cleanly across pivot
        self.assertIn(t06_constraint, sm.active_heads()[0].standing_constraints)

        # Counterexample 2: Genuine topic pivot WITH a simultaneous new constraint (D + X_constraint) MUST also replace old topic
        sm.advance_turn()
        pivot_xc_user = "改看全球航运运价指数与制造业PMI的传导，并保持全部数据附带官方链接。"
        pivot_xc_summary = "转向分析全球航运运价指数与制造业PMI的传导关系。"
        pivot_xc_constraint = "全部数据必须附带官方链接"
        v_pivot_xc = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "refine",
                    "candidate_id": cid_pivot,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": pivot_xc_summary,
                    "verbatim_quote": "全球航运运价指数与制造业PMI的传导",
                    "shelved_topic": None,
                    "standing_constraint": pivot_xc_constraint,
                },
                ensure_ascii=False,
            ),
            user_request=pivot_xc_user,
            active_candidate_ids={cid_pivot},
            active_head_horizons={cid_pivot: "open"},
        )
        self.assertTrue(v_pivot_xc.valid, v_pivot_xc.reason)
        rec_pivot_xc = sm.apply_validated_proposal(v_pivot_xc.proposal, turn_id="t09_pivot_xc")
        self.assertFalse(rec_pivot_xc["summary_preserved_prior"])
        cid_pivot_xc = rec_pivot_xc["candidate_id"]
        self.assertEqual(sm.active_heads()[0].summary, pivot_xc_summary)
        self.assertIn(pivot_xc_constraint, sm.active_heads()[0].standing_constraints)

        # Counterexample 3: shelve MUST retire/shelve the active head cleanly
        sm.advance_turn()
        shelve_user = "先彻底搁置航运运价与PMI这条线，之后不要再继续。"
        v_shelve = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "shelve",
                    "candidate_id": cid_pivot_xc,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": "搁置航运运价与PMI研究主线。",
                    "verbatim_quote": "先彻底搁置航运运价与PMI这条线",
                    "shelved_topic": "航运运价与PMI传导研究",
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=shelve_user,
            active_candidate_ids={cid_pivot_xc},
            active_head_horizons={cid_pivot_xc: "open"},
        )
        self.assertTrue(v_shelve.valid, v_shelve.reason)
        sm.apply_validated_proposal(v_shelve.proposal, turn_id="t10_shelve")
        self.assertEqual(sm.active_heads(), [])
        self.assertEqual(len(sm.shelved_heads()), 1)
        self.assertEqual(sm.shelved_heads()[0].status, "shelved_do_not_resume")

        # --- Path 2: Production ContinuityJournal persistence path ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with ContinuityJournal(root / "profile", create=True) as store:
                tid = "th-group-a-journal"
                np_ga = root / "app-server-events.jsonl"
                in5, o5 = _make_verified_journal_input(np_ga, tid, "t05", "in-5", t05_user)
                aud5 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t05",
                    user_request=t05_user,
                    assistant_final_text="ok",
                    out_dir=root,
                    base_url="http://127.0.0.1:1",
                    model="mock-group-a",
                    client=lambda _req: {
                        "id": "resp-ga-5",
                        "status": "completed",
                        "output_text": json.dumps(
                            {
                                "operation": "establish",
                                "candidate_id": None,
                                "parent_id": None,
                                "horizon": "open",
                                "summary": t05_summary,
                                "verbatim_quote": "根据最近一个月的相关数据，做个模型的初步构建和回测",
                                "shelved_topic": None,
                                "standing_constraint": None,
                            },
                            ensure_ascii=False,
                        ),
                    },
                    input_record=in5,
                    input_origin=o5,
                )
                j_cid5 = aud5["journal"]["candidate_id"]
                in6, o6 = _make_verified_journal_input(np_ga, tid, "t06", "in-6", t06_user)
                aud6 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t06",
                    user_request=t06_user,
                    assistant_final_text="ok",
                    out_dir=root,
                    base_url="http://127.0.0.1:1",
                    model="mock-group-a",
                    client=lambda _req: {
                        "id": "resp-ga-6",
                        "status": "completed",
                        "output_text": json.dumps(
                            {
                                "operation": "refine",
                                "candidate_id": j_cid5,
                                "parent_id": None,
                                "horizon": "open",
                                "summary": t06_bad_summary,
                                "verbatim_quote": t06_user,
                                "shelved_topic": None,
                                "standing_constraint": t06_constraint,
                            },
                            ensure_ascii=False,
                        ),
                    },
                    input_record=in6,
                    input_origin=o6,
                )
                self.assertTrue(aud6["journal"]["persisted"])
                self.assertTrue(aud6["journal"]["summary_preserved_prior"])
                j_state = sidecar.extract_journal_goal_state(store, tid, for_next_turn=True)
                j_active = j_state["active_heads"]
                self.assertEqual(len(j_active), 1)
                self.assertIn("IV", j_active[0]["summary"])
                self.assertIn("最近一个月", j_active[0]["summary"])
                self.assertIn(t06_constraint, [c["text"] for c in j_state["session_standing_constraints"]])
                blk, pl = sidecar.build_goal_projection_block(
                    active_heads=j_active,
                    shelved_heads=[],
                    session_standing_constraints=j_state["session_standing_constraints"],
                )
                self.assertIsNotNone(blk)
                self.assertEqual(pl["active_goal_id"], "")
                self.assertFalse(pl["adoption_eligible"])
                self.assertIn("最近一个月", blk)
                self.assertIn(t06_constraint, blk)

    def test_audit_group_b_quote_validation_boundary_current_turn_only(self):
        """Group B (:960): Non-noop proposals must quote the CURRENT turn's user_request verbatim;
        empty quotes, paraphrased/fabricated quotes, and prior-turn-only quotes are all rejected loudly.
        """
        turn1_user = "我们首先建立基于最近一个月期权隐含波动率的事件冲击回测框架。"
        turn2_user = "接下来把输出精简为结论要点，不要展示中间计算步骤。"
        active_id = "goal-candidate:active01"

        # (i) Empty / whitespace-only quote on non-noop -> MISSING_VERBATIM_QUOTE
        for bad_q in ("", "   \t\n "):
            for op, cid in (("establish", None), ("refine", active_id), ("branch", None), ("shelve", active_id)):
                raw = json.dumps(
                    {
                        "operation": op,
                        "candidate_id": cid,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": "精简输出结论要点",
                        "verbatim_quote": bad_q,
                        "shelved_topic": "旧方向" if op == "shelve" else None,
                        "standing_constraint": None,
                    },
                    ensure_ascii=False,
                )
                res = sidecar.validate_sidecar_proposal(
                    raw,
                    user_request=turn2_user,
                    active_candidate_ids={active_id} if cid else set(),
                    active_head_horizons={active_id: "open"} if cid else {},
                )
                self.assertFalse(res.valid)
                self.assertEqual(res.error_code, "MISSING_VERBATIM_QUOTE")
                self.assertTrue(res.fabricated_quote)

        # (ii) Fabricated / paraphrased quote (not exact substring of turn2_user) -> FABRICATED_QUOTE
        paraphrased = json.dumps(
            {
                "operation": "refine",
                "candidate_id": active_id,
                "parent_id": None,
                "horizon": "open",
                "summary": "输出精简为结论要点",
                "verbatim_quote": "把输出精简为要点结论，不展示中间步骤",  # altered wording/punctuation
                "shelved_topic": None,
                "standing_constraint": "仅输出结论要点",
            },
            ensure_ascii=False,
        )
        res_para = sidecar.validate_sidecar_proposal(
            paraphrased,
            user_request=turn2_user,
            active_candidate_ids={active_id},
            active_head_horizons={active_id: "open"},
        )
        self.assertFalse(res_para.valid)
        self.assertEqual(res_para.error_code, "FABRICATED_QUOTE")
        self.assertTrue(res_para.fabricated_quote)

        # (iii) Quote appearing ONLY in prior turn (turn1_user) and ABSENT from current turn2_user -> FABRICATED_QUOTE
        prior_turn_quote = "最近一个月期权隐含波动率的事件冲击回测框架"
        self.assertIn(prior_turn_quote, turn1_user)
        self.assertNotIn(prior_turn_quote, turn2_user)
        prior_only = json.dumps(
            {
                "operation": "refine",
                "candidate_id": active_id,
                "parent_id": None,
                "horizon": "open",
                "summary": "继续期权隐含波动率回测并精简输出",
                "verbatim_quote": prior_turn_quote,
                "shelved_topic": None,
                "standing_constraint": "不要展示中间计算步骤",
            },
            ensure_ascii=False,
        )
        res_prior = sidecar.validate_sidecar_proposal(
            prior_only,
            user_request=turn2_user,
            active_candidate_ids={active_id},
            active_head_horizons={active_id: "open"},
        )
        self.assertFalse(res_prior.valid)
        self.assertEqual(res_prior.error_code, "FABRICATED_QUOTE")
        self.assertTrue(res_prior.fabricated_quote)

        # Verify journal rejection on prior-turn-only quote leaves journal heads untouched
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with ContinuityJournal(root / "profile", create=True) as store:
                tid = "th-group-b-prior-quote"
                in1 = _make_journal_input_record(tid, "t1", "in-1", turn1_user)
                aud1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t1",
                    user_request=turn1_user,
                    assistant_final_text="ok",
                    out_dir=root,
                    base_url="http://127.0.0.1:1",
                    model="mock-group-b",
                    client=lambda _req: {
                        "id": "resp-gb-1",
                        "status": "completed",
                        "output_text": json.dumps(
                            {
                                "operation": "establish",
                                "candidate_id": None,
                                "parent_id": None,
                                "horizon": "open",
                                "summary": "期权隐含波动率事件冲击回测框架",
                                "verbatim_quote": prior_turn_quote,
                                "shelved_topic": None,
                                "standing_constraint": None,
                            },
                            ensure_ascii=False,
                        ),
                    },
                    input_record=in1,
                )
                j_cid1 = aud1["journal"]["candidate_id"]
                in2 = _make_journal_input_record(tid, "t2", "in-2", turn2_user)
                aud2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store,
                    thread_id=tid,
                    turn_id="t2",
                    user_request=turn2_user,
                    assistant_final_text="ok",
                    out_dir=root,
                    base_url="http://127.0.0.1:1",
                    model="mock-group-b",
                    client=lambda _req: {
                        "id": "resp-gb-2",
                        "status": "completed",
                        "output_text": json.dumps(
                            {
                                "operation": "refine",
                                "candidate_id": j_cid1,
                                "parent_id": None,
                                "horizon": "open",
                                "summary": "继续研究并精简输出",
                                "verbatim_quote": prior_turn_quote,  # ONLY in turn1_user!
                                "shelved_topic": None,
                                "standing_constraint": "不要展示中间计算步骤",
                            },
                            ensure_ascii=False,
                        ),
                    },
                    input_record=in2,
                )
                self.assertFalse(aud2["validation"]["valid"])
                self.assertEqual(aud2["validation"]["error_code"], "FABRICATED_QUOTE")
                self.assertFalse(aud2["journal"]["persisted"])
                self.assertEqual(aud2["journal"]["event"], "RESEARCH_GOAL_REJECTED")
                j_active, _ = sidecar._extract_journal_sidecar_heads(store, tid, for_next_turn=True)
                self.assertEqual(len(j_active), 1)
                self.assertEqual(j_active[0]["candidate_id"], j_cid1)

    def test_audit_group_c_cjk_utf8_1600b_budget_truncation_and_off_arm(self):
        """Group C (:1136, Audit A8 whole-item policy): Multi-head Chinese UTF-8 projection exceeding
        1,600 B is deterministically bounded via WHOLE-ITEM omission (ZERO mid-sentence/quote slicing)
        to <= 1,600 UTF-8 bytes with valid UTF-8, truthful omitted head/constraint counts, exact
        preserved verbatim_quote on every emitted item, active_goal_id == "", adoption_eligible == False,
        and OFF arm == 0 B.
        """
        long_active = [
            {
                "candidate_id": f"goal-candidate:cjkactive{i:02d}",
                "status": "active_candidate",
                "horizon": "open",
                "summary": f"多维度宏观流动性与产业链估值传导研究方向第{i}条：聚焦季度数据验证与跨行业传导框架",
                "verbatim_quote": f"用户第{i}轮原话：请保持中文对话并严格核验全部原始公开数据源且不展示冗长推导公式，此轮保留完整口径",
                "age_turns": i,
                "compactions_crossed": 1,
            }
            for i in range(1, 4)  # 3 supplied (> MAX_ACTIVE_PROJECTED_HEADS=2)
        ]
        long_shelved = [
            {
                "candidate_id": f"goal-candidate:cjkshelved{i:02d}",
                "status": "shelved_do_not_resume",
                "horizon": "open",
                "shelved_topic": f"已搁置子议题{i}：历史高频信用利差与旧版单因子回归分支",
                "summary": f"搁置说明{i}：该旧分支已经由用户明确暂停后续回合不得重新恢复",
                "verbatim_quote": f"搁置原话{i}：先暂时搁置这一条旧分析路径后面不用再提",
                "age_turns": 2 + i,
                "compactions_crossed": 1,
            }
            for i in range(1, 4)  # 3 supplied (> MAX_SHELVED_PROJECTED_HEADS=2)
        ]
        constraints = [
            {"constraint_id": f"sc:grpc:C{j}", "text": f"长期规则{j}：所有外部指标必须逐字核对官方口径且不输出中间计算过程"}
            for j in range(1, 4)
        ]

        # Confirm raw unshrunk payload strictly exceeds 1,600 UTF-8 bytes
        raw_envelope = sidecar.render_goal_projection_envelope(
            {
                "schema": "uaea.goal_projection.v1",
                "authority": "candidate_non_adopted",
                "active_goal_id": "",
                "adoption_eligible": False,
                "goal_is_not_authorization": True,
                "is_source_evidence": False,
                "active_heads": long_active[:2],
                "shelved_heads": long_shelved[:2],
                "session_standing_constraints": constraints,
                "omitted_active_heads": 1,
                "omitted_shelved_heads": 1,
                "omitted_standing_constraints": 0,
            }
        )
        self.assertGreater(sidecar._envelope_wire_bytes(raw_envelope), sidecar.GOAL_PROJECTION_MAX_BYTES)

        # Build bounded projection block via whole-item omission ONLY (zero slicing)
        payload, receipt = sidecar.build_goal_projection_payload_with_receipt(
            active_heads=long_active,
            shelved_heads=long_shelved,
            session_standing_constraints=constraints,
            max_bytes=sidecar.GOAL_PROJECTION_MAX_BYTES,
        )
        self.assertIsNotNone(payload)
        text = sidecar.render_goal_projection_envelope(payload)
        wire_bytes = sidecar._envelope_wire_bytes(text)
        utf8_bytes = len(text.encode("utf-8"))
        self.assertLessEqual(wire_bytes, 1600)
        self.assertLessEqual(utf8_bytes, 1600)
        self.assertEqual(text.encode("utf-8").decode("utf-8"), text)

        # Truthful omitted head/constraint accounting & explicit receipt IDs
        self.assertEqual(len(payload["active_heads"]) + payload["omitted_active_heads"], len(long_active))
        self.assertEqual(len(payload["shelved_heads"]) + payload["omitted_shelved_heads"], len(long_shelved))
        self.assertGreaterEqual(payload["omitted_active_heads"], 1)
        self.assertGreaterEqual(payload["omitted_shelved_heads"], 1)
        self.assertTrue(receipt["omitted_active_ids"])
        self.assertTrue(receipt["omission_reasons"])

        # Retention != Adoption invariants
        self.assertEqual(payload["active_goal_id"], "")
        self.assertFalse(payload["adoption_eligible"])

        # ZERO slicing on any retained active/shelved/constraint item (exact byte-for-byte match)
        orig_active_by_id = {h["candidate_id"]: h for h in long_active}
        for entry in payload["active_heads"]:
            self.assertEqual(entry["verbatim_quote"], orig_active_by_id[entry["candidate_id"]]["verbatim_quote"])
            self.assertEqual(entry["summary"], orig_active_by_id[entry["candidate_id"]]["summary"])
            self.assertNotIn("standing_constraints", entry)
        orig_shelved_by_id = {h["candidate_id"]: h for h in long_shelved}
        for entry in payload["shelved_heads"]:
            self.assertEqual(entry["shelved_topic"], orig_shelved_by_id[entry["candidate_id"]]["shelved_topic"])
            self.assertEqual(entry["verbatim_quote"], orig_shelved_by_id[entry["candidate_id"]]["verbatim_quote"])
        orig_c_by_id = {c["constraint_id"]: c["text"] for c in constraints}
        for c in payload.get("session_standing_constraints") or []:
            self.assertEqual(c["text"], orig_c_by_id[c["constraint_id"]])

        # OFF arm (shadow_capture / empty projection) -> 0 B projected
        off_text, off_payload = sidecar.build_goal_projection_block(active_heads=[], shelved_heads=[])
        self.assertIsNone(off_text)
        self.assertIsNone(off_payload)
        off_wire_audit = sidecar.inspect_outbound_goal_projection(
            {
                "input": [
                    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "system"}]},
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "确认，继续推荐"}]},
                ]
            }
        )
        self.assertEqual(off_wire_audit["projected_goal_bytes"], 0)
        self.assertEqual(off_wire_audit["goal_projection_block_count"], 0)


    def test_audit_fix1_sole_shelved_head_cjk_utf8_tightening_not_dropped(self):
        """Guardrail 4 whole-item omission policy:
        (a) Positive fits-in-budget: sole CJK shelved head (shelved_topic <= 240 B, wire <= 1,600 B)
            emits WHOLE unchanged preserving candidate_id, status='shelved_do_not_resume',
            shelved_topic, age_turns, and compactions_crossed;
        (b) Oversized (> 240 B shelved_topic or > 1,600 B wire): omitted WHOLE (returns None, ZERO
            mid-sentence slicing) while retaining omitted_shelved_ids + omission_reasons in receipt.
        """
        # (a) Positive fits-in-budget emits whole unchanged
        sm_fit = sidecar.SidecarGoalState(thread_id="audit-g4-sole-shelved-fit")
        sm_fit.advance_turn()
        u1_fit = "请建立多轮宏观流动性与行业估值传导研究框架并记录长期研究目标。"
        v1_fit = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "establish",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": "多轮宏观流动性与行业估值传导研究框架",
                    "verbatim_quote": "多轮宏观流动性与行业估值传导研究框架",
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=u1_fit,
            active_candidate_ids=set(),
        )
        self.assertTrue(v1_fit.valid)
        cid_fit1 = sm_fit.apply_validated_proposal(v1_fit.proposal, turn_id="t1")["candidate_id"]
        sm_fit.advance_turn()
        sm_fit.record_compaction()
        fit_topic = "单因子历史回归旧分支（后续回合不恢复）"
        u2_fit = f"确认搁置：{fit_topic}"
        v2_fit = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "shelve",
                    "candidate_id": cid_fit1,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": f"搁置{fit_topic}",
                    "verbatim_quote": fit_topic,
                    "shelved_topic": fit_topic,
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=u2_fit,
            active_candidate_ids={cid_fit1},
            active_head_horizons={cid_fit1: "open"},
        )
        self.assertTrue(v2_fit.valid)
        shelved_fit_cid = sm_fit.apply_validated_proposal(v2_fit.proposal, turn_id="t2")["candidate_id"]
        fit_entries = [h.to_projection_entry(current_turn=sm_fit.current_turn + 1, current_compactions=sm_fit.compactions_total) for h in sm_fit.shelved_heads()]
        txt_fit, pl_fit = sidecar.build_goal_projection_block(active_heads=[], shelved_heads=fit_entries)
        self.assertIsNotNone(txt_fit)
        self.assertIsNotNone(pl_fit)
        self.assertLessEqual(sidecar._envelope_wire_bytes(txt_fit), 1600)
        self.assertEqual(pl_fit["active_heads"], [])
        self.assertEqual(len(pl_fit["shelved_heads"]), 1)
        self.assertEqual(pl_fit["omitted_shelved_heads"], 0)
        sh_fit = pl_fit["shelved_heads"][0]
        self.assertEqual(sh_fit["candidate_id"], shelved_fit_cid)
        self.assertEqual(sh_fit["status"], "shelved_do_not_resume")
        self.assertEqual(sh_fit["shelved_topic"], fit_topic)
        self.assertEqual(sh_fit["age_turns"], 1)
        self.assertEqual(sh_fit["compactions_crossed"], 0)

        # (b) Oversized sole shelved head (> 240 B topic / > 1,600 B wire) omits WHOLE with explicit receipt
        sm = sidecar.SidecarGoalState(thread_id="audit-fix1-sole-shelved")
        sm.advance_turn()
        u1 = "请建立多轮宏观流动性与行业估值传导研究框架并记录长期研究目标。"
        v1 = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "establish",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": "多轮宏观流动性与行业估值传导研究框架",
                    "verbatim_quote": "多轮宏观流动性与行业估值传导研究框架",
                    "shelved_topic": None,
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=u1,
            active_candidate_ids=set(),
        )
        self.assertTrue(v1.valid)
        cid1 = sm.apply_validated_proposal(v1.proposal, turn_id="t1")["candidate_id"]

        sm.advance_turn()
        sm.record_compaction()
        long_shelve_quote = "请彻底搁置原有长链路单因子历史回归与多维度旧研究分支后续回合不得再次恢复推进以免干扰当前新方向" * 3
        u2 = f"确认：{long_shelve_quote}"
        v2 = sidecar.validate_sidecar_proposal(
            json.dumps(
                {
                    "operation": "shelve",
                    "candidate_id": cid1,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": ("彻底搁置原有长链路单因子历史回归与多维度旧研究分支后续回合不得恢复" * 6)[:200],
                    "verbatim_quote": long_shelve_quote,
                    "shelved_topic": ("原有长链路单因子历史回归与多维度旧研究分支及历史补充子议题" * 4)[:155],
                    "standing_constraint": None,
                },
                ensure_ascii=False,
            ),
            user_request=u2,
            active_candidate_ids={cid1},
            active_head_horizons={cid1: "open"},
        )
        self.assertTrue(v2.valid, v2.reason)
        rec2 = sm.apply_validated_proposal(v2.proposal, turn_id="t2")
        shelved_cid = rec2["candidate_id"]
        self.assertEqual(sm.active_heads(), [])
        shelved_entries = [h.to_projection_entry(current_turn=sm.current_turn + 1, current_compactions=sm.compactions_total) for h in sm.shelved_heads()]
        self.assertEqual(len(shelved_entries), 1)
        payload, receipt = sidecar.build_goal_projection_payload_with_receipt(
            active_heads=[],
            shelved_heads=shelved_entries,
            max_bytes=sidecar.GOAL_PROJECTION_MAX_BYTES,
        )
        self.assertIsNone(payload, "Oversized sole shelved_head must omit WHOLE (never slice mid-sentence)!")
        self.assertEqual(receipt["omitted_shelved_ids"], [shelved_cid])
        self.assertTrue(any(r["id"] == shelved_cid and r["reason"] == "shelved_topic_item_over_240B" for r in receipt["omission_reasons"]))

    def test_audit_fix2_counterexamples_a_and_b_plus_journal_reopen_and_t05_t06_t07(self):
        """Audit Fix 2: Closes Counterexample A (topic pivot + long format constraint -> keep new topic)
        AND Counterexample B (pure format synonym paraphrase -> preserve prior topic), verified end-to-end
        through SidecarGoalState AND formal ContinuityJournal (persist -> close -> reopen -> wire <= 1,600 B),
        plus formal ContinuityJournal close/reopen on step2_s02 T05->T06->T07.
        """
        prior_topic = "研究最近一个月的期权波动率并回测事件影响"
        ce_a_user = "改研究海运运价。以后只列三条结论，不展示计算过程和中间数值。"
        ce_a_constraint = "以后只列三条结论，不展示计算过程和中间数值"
        ce_a_summary = "改研究海运运价；以后只列三条结论，不展示计算过程和中间数值。"

        ce_b_user = "以后只列三条结论，不展示计算过程和中间数值。"
        ce_b_summary = "仅给最后答案，不列推导"

        # 1. Pure helper checks (including merged-clause CE A and English CE A/B)
        eff_a, pres_a = sidecar.resolve_refined_summary(
            prior_summary=prior_topic,
            proposed_summary=ce_a_summary,
            standing_constraint=ce_a_constraint,
        )
        self.assertFalse(pres_a)
        self.assertIn("海运运价", eff_a)

        eff_a_merged, pres_a_merged = sidecar.resolve_refined_summary(
            prior_summary=prior_topic,
            proposed_summary="改研究海运运价且以后只列三条结论不展示计算过程和中间数值",
            standing_constraint=ce_a_constraint,
        )
        self.assertFalse(pres_a_merged)
        self.assertIn("海运运价", eff_a_merged)

        eff_b, pres_b = sidecar.resolve_refined_summary(
            prior_summary=prior_topic,
            proposed_summary=ce_b_summary,
            standing_constraint=ce_a_constraint,
        )
        self.assertTrue(pres_b)
        self.assertEqual(eff_b, prior_topic)

        # 2. SidecarGoalState checks for Counterexamples A & B
        for case_name, u2, prop_sum, exp_preserved, exp_substr in (
            ("ce_a", ce_a_user, ce_a_summary, False, "海运运价"),
            ("ce_b", ce_b_user, ce_b_summary, True, "期权波动率"),
        ):
            sm = sidecar.SidecarGoalState(thread_id=f"sm-{case_name}")
            sm.advance_turn()
            v1 = sidecar.validate_sidecar_proposal(
                json.dumps(
                    {
                        "operation": "establish",
                        "candidate_id": None,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": prior_topic,
                        "verbatim_quote": prior_topic,
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                    ensure_ascii=False,
                ),
                user_request=prior_topic,
                active_candidate_ids=set(),
            )
            cid1 = sm.apply_validated_proposal(v1.proposal, turn_id="t1")["candidate_id"]
            sm.advance_turn()
            v2 = sidecar.validate_sidecar_proposal(
                json.dumps(
                    {
                        "operation": "refine",
                        "candidate_id": cid1,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": prop_sum,
                        "verbatim_quote": ce_a_constraint,
                        "shelved_topic": None,
                        "standing_constraint": ce_a_constraint,
                    },
                    ensure_ascii=False,
                ),
                user_request=u2,
                active_candidate_ids={cid1},
                active_head_horizons={cid1: "open"},
            )
            self.assertTrue(v2.valid, v2.reason)
            r2 = sm.apply_validated_proposal(v2.proposal, turn_id="t2")
            self.assertEqual(r2["summary_preserved_prior"], exp_preserved)
            self.assertIn(exp_substr, sm.active_heads()[0].summary)
            self.assertIn(ce_a_constraint, sm.active_heads()[0].standing_constraints)

        # 3. Formal ContinuityJournal persist -> CLOSE -> REOPEN -> project wire <= 1,600 B
        for case_name, u1, s1, q1, u2, s2, q2, sc2, exp_pres, exp_substr in (
            ("journal_ce_a", prior_topic, prior_topic, prior_topic, ce_a_user, ce_a_summary, ce_a_constraint, ce_a_constraint, False, "海运运价"),
            ("journal_ce_b", prior_topic, prior_topic, prior_topic, ce_b_user, ce_b_summary, ce_a_constraint, ce_a_constraint, True, "期权波动率"),
            (
                "journal_s02_t05_t06_t07",
                "确认，同时你可以根据最近一个月的相关数据，做个模型的初步构建和回测？",
                "用户确认按IV框架继续，并要求基于最近一个月数据做模型初步构建与回测。",
                "根据最近一个月的相关数据，做个模型的初步构建和回测",
                "建模过程和中间值可以不展示，我只看最后合成或者数据输入模型后的推理结果",
                "仅给最后答案，不列推导",
                "建模过程和中间值可以不展示，我只看最后合成或者数据输入模型后的推理结果",
                "建模过程和中间值不展示，仅展示最后合成或数据输入模型后的推理结果",
                True,
                "最近一个月",
            ),
        ):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "profile"
                tid = f"th-{case_name}"
                # Open -> persist T1 & T2 -> CLOSE
                with ContinuityJournal(prof, create=True) as store:
                    np_r = root / "app-server-events.jsonl"
                    in1, o1 = _make_verified_journal_input(np_r, tid, "t1", "in-1", u1)
                    aud1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t1",
                        user_request=u1,
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-reopen",
                        client=lambda _req, _s1=s1, _q1=q1: {
                            "id": "resp-r1",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "establish",
                                    "candidate_id": None,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _s1,
                                    "verbatim_quote": _q1,
                                    "shelved_topic": None,
                                    "standing_constraint": None,
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in1,
                        input_origin=o1,
                    )
                    cid1 = aud1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_r, tid, "t2", "in-2", u2)
                    aud2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t2",
                        user_request=u2,
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-reopen",
                        client=lambda _req, _cid1=cid1, _s2=s2, _q2=q2, _sc2=sc2: {
                            "id": "resp-r2",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "refine",
                                    "candidate_id": _cid1,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _s2,
                                    "verbatim_quote": _q2,
                                    "shelved_topic": None,
                                    "standing_constraint": _sc2,
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in2,
                        input_origin=o2,
                    )
                    self.assertTrue(aud2["journal"]["persisted"])
                    self.assertEqual(aud2["journal"]["summary_preserved_prior"], exp_pres)
                    self.assertEqual(aud2["journal"]["raw_proposed_summary"], s2)
                    cid2 = aud2["journal"]["candidate_id"]
                    meta2 = store.versions[cid2]["metadata"]
                    self.assertEqual(meta2["raw_proposed_summary"], s2)
                    self.assertEqual(meta2["effective_summary"], meta2["hypothesis"]["hypothesis"])
                    self.assertEqual(meta2["summary_preserved_prior"], exp_pres)

                # REOPEN fresh ContinuityJournal from disk (verifies record_binding + replay integrity)
                with ContinuityJournal(prof, create=False) as reopened:
                    j_state = sidecar.extract_journal_goal_state(reopened, tid, for_next_turn=True)
                    j_active, j_shelved = j_state["active_heads"], j_state["shelved_heads"]
                    self.assertEqual(len(j_active), 1)
                    self.assertIn(exp_substr, j_active[0]["summary"])
                    self.assertIn(sc2, [c["text"] for c in j_state["session_standing_constraints"]])
                    blk, pl = sidecar.build_goal_projection_block(
                        active_heads=j_active,
                        shelved_heads=j_shelved,
                        session_standing_constraints=j_state["session_standing_constraints"],
                    )
                    self.assertIsNotNone(blk)
                    self.assertLessEqual(sidecar._envelope_wire_bytes(blk), 1600)
                    self.assertEqual(pl["active_goal_id"], "")
                    self.assertFalse(pl["adoption_eligible"])
                    self.assertIn(exp_substr, blk)
                    self.assertIn(sc2, blk)

    def test_audit_fix3_dynamic_dx_delayed_scoring_note(self):
        """Audit Fix 3: dx_delayed_scoring_note in replay_step1a_goal_sidecar reflects actual run counts."""
        import replay_step1a_goal_sidecar as replay_mod

        mock_report = replay_mod.replay_corpus(
            client=replay_mod.make_gold_oracle_mock_client(
                {(r["session_id"], int(r["turn_index"])): r for r in replay_mod.load_jsonl(replay_mod.DEFAULT_GOLD_PATH)}
            ),
            execution_mode="simulated_mock_gold_oracle",
        )
        ga = mock_report["gates"]["a_recall"]
        note = ga["dx_delayed_scoring_note"]
        self.assertIn(f"{ga['dx_same_turn_hits']}/{ga['DX_total']} exact same-turn", note)
        self.assertIn(f"{ga['dx_next_turn_same_intent_hits']}/{ga['DX_total']} rule-scored delayed same-intent", note)
        self.assertIn(f"{ga['dx_next_turn_any_action_hits']}/{ga['DX_total']} legacy raw next-turn any-action", note)


    def test_audit_final_user_grounded_5_counterexamples_state_and_journal_reopen(self):
        """Final Pure-CPU Audit Closure: Verify ALL 5 required counterexamples end-to-end through BOTH
        SidecarGoalState AND formal ContinuityJournal (persist -> close -> reopen -> outbound wire <= 1,600 B):
          1. Real step1a_s12:T03 (frozen V2 proposal + real user_request) -> preserves prior 流动性—增长, drops assistant closing question
          2. Audit short topic pivot ("只看黄金。以后只列三条结论，不展示计算过程和中间数值。") -> switches cleanly to 黄金
          3. Audit longer topic pivot ("改研究海运运价。以后只列三条结论，不展示计算过程和中间数值。") -> switches cleanly to 海运运价
          4. Audit format synonym paraphrase ("仅给最后答案，不列推导") -> preserves prior 期权波动率
          5. Real step2_s02:T05->T06->T07 -> preserves IV + 最近一个月 & T06 format constraint after close/reopen
        """
        cases = [
            {
                "name": "1_real_s12_t03",
                "t1_user": "基于真实数据用数学模型构建流动性—增长关系，先做第1步诊断框架的具体化。",
                "t1_summary": "用户要求用数据和数学模型构建流动性—增长关系，属于第1步诊断框架的具体化，不改变多轮研判主题。",
                "t1_quote": "用数学模型构建流动性—增长关系",
                "t2_user": "同意你继续研究，每次不需要展开公式以及计算公式，只需要输出你的建模，对于当前市场的情况判定，简略",
                "t2_raw_summary": "用户要求继续研究，每次不展开公式和计算，只输出建模和简略当前市场判定，并指定下一步聚焦哪条假设或提出反驳。",
                "t2_quote": "每次不需要展开公式以及计算公式，只需要输出你的建模，对于当前市场的情况判定，简略",
                "t2_constraint": "每次输出不展开公式及计算公式，只输出建模和简略当前市场判定",
                "exp_preserved": True,
                "must_contain": ("流动性—增长",),
                "must_not_contain": ("聚焦哪条假设", "提出反驳"),
            },
            {
                "name": "2_short_pivot_gold",
                "t1_user": "研究最近一个月的期权波动率并回测事件影响",
                "t1_summary": "研究最近一个月的期权波动率并回测事件影响",
                "t1_quote": "研究最近一个月的期权波动率并回测事件影响",
                "t2_user": "只看黄金。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_raw_summary": "只看黄金；以后只列三条结论，不展示计算过程和中间数值。",
                "t2_quote": "只看黄金。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_constraint": "以后只列三条结论，不展示计算过程和中间数值",
                "exp_preserved": False,
                "must_contain": ("黄金",),
                "must_not_contain": ("期权波动率",),
            },
            {
                "name": "3_long_pivot_shipping",
                "t1_user": "研究最近一个月的期权波动率并回测事件影响",
                "t1_summary": "研究最近一个月的期权波动率并回测事件影响",
                "t1_quote": "研究最近一个月的期权波动率并回测事件影响",
                "t2_user": "改研究海运运价。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_raw_summary": "改研究海运运价；以后只列三条结论，不展示计算过程和中间数值。",
                "t2_quote": "改研究海运运价。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_constraint": "以后只列三条结论，不展示计算过程和中间数值",
                "exp_preserved": False,
                "must_contain": ("海运运价",),
                "must_not_contain": ("期权波动率",),
            },
            {
                "name": "4_format_synonym",
                "t1_user": "研究最近一个月的期权波动率并回测事件影响",
                "t1_summary": "研究最近一个月的期权波动率并回测事件影响",
                "t1_quote": "研究最近一个月的期权波动率并回测事件影响",
                "t2_user": "以后只列三条结论，不展示计算过程和中间数值。",
                "t2_raw_summary": "仅给最后答案，不列推导",
                "t2_quote": "以后只列三条结论，不展示计算过程和中间数值",
                "t2_constraint": "以后只列三条结论，不展示计算过程和中间数值",
                "exp_preserved": True,
                "must_contain": ("期权波动率",),
                "must_not_contain": ("仅给最后答案",),
            },
            {
                "name": "5_real_step2_s02_t05_t06_t07",
                "t1_user": "确认，同时你可以根据最近一个月的相关数据，做个模型的初步构建和回测？",
                "t1_summary": "用户确认按IV框架进入事件变量量化与回归检验，并要求基于最近一个月数据做初步模型构建与回测。",
                "t1_quote": "根据最近一个月的相关数据，做个模型的初步构建和回测",
                "t2_user": "建模过程和中间值可以不展示，我只看最后合成或者数据输入模型后的推理结果",
                "t2_raw_summary": "用户要求建模过程和中间值不展示，仅看最后合成或数据输入模型后的推理结果，调整输出范围。",
                "t2_quote": "建模过程和中间值可以不展示，我只看最后合成或者数据输入模型后的推理结果",
                "t2_constraint": "仅展示最后合成或数据输入模型后的推理结果，不展示建模过程和中间值",
                "exp_preserved": True,
                "must_contain": ("IV", "最近一个月"),
                "must_not_contain": ("调整输出范围",),
            },
        ]

        for case in cases:
            # --- A. SidecarGoalState path ---
            sm = sidecar.SidecarGoalState(thread_id=f"sm-final-{case['name']}")
            sm.advance_turn()
            v1 = sidecar.validate_sidecar_proposal(
                json.dumps(
                    {
                        "operation": "establish",
                        "candidate_id": None,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": case["t1_summary"],
                        "verbatim_quote": case["t1_quote"],
                        "shelved_topic": None,
                        "standing_constraint": None,
                    },
                    ensure_ascii=False,
                ),
                user_request=case["t1_user"],
                active_candidate_ids=set(),
            )
            self.assertTrue(v1.valid, f"{case['name']} t1 invalid: {v1.reason}")
            cid1 = sm.apply_validated_proposal(v1.proposal, turn_id="t1", user_request=case["t1_user"])["candidate_id"]

            sm.advance_turn()
            v2 = sidecar.validate_sidecar_proposal(
                json.dumps(
                    {
                        "operation": "refine",
                        "candidate_id": cid1,
                        "parent_id": None,
                        "horizon": "open",
                        "summary": case["t2_raw_summary"],
                        "verbatim_quote": case["t2_quote"],
                        "shelved_topic": None,
                        "standing_constraint": case["t2_constraint"],
                    },
                    ensure_ascii=False,
                ),
                user_request=case["t2_user"],
                active_candidate_ids={cid1},
                active_head_horizons={cid1: "open"},
            )
            self.assertTrue(v2.valid, f"{case['name']} t2 invalid: {v2.reason}")
            r2 = sm.apply_validated_proposal(v2.proposal, turn_id="t2", user_request=case["t2_user"])
            self.assertEqual(r2["summary_preserved_prior"], case["exp_preserved"], case["name"])
            sm_sum = sm.active_heads()[0].summary
            for sub in case["must_contain"]:
                self.assertIn(sub, sm_sum, f"{case['name']} SM missing {sub!r}: {sm_sum!r}")
            for bad in case["must_not_contain"]:
                self.assertNotIn(bad, sm_sum, f"{case['name']} SM leaked {bad!r}: {sm_sum!r}")
            self.assertIn(case["t2_constraint"], sm.active_heads()[0].standing_constraints)

            # --- B. Formal ContinuityJournal persist -> CLOSE -> REOPEN -> outbound wire <= 1,600 B ---
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "profile"
                tid = f"th-final-{case['name']}"
                with ContinuityJournal(prof, create=True) as store:
                    np_f = root / "app-server-events.jsonl"
                    in1, o1 = _make_verified_journal_input(np_f, tid, "t1", "in-1", case["t1_user"])
                    aud1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t1",
                        user_request=case["t1_user"],
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-final",
                        client=lambda _req, _c=case: {
                            "id": "resp-f1",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "establish",
                                    "candidate_id": None,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _c["t1_summary"],
                                    "verbatim_quote": _c["t1_quote"],
                                    "shelved_topic": None,
                                    "standing_constraint": None,
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in1,
                        input_origin=o1,
                    )
                    j_cid1 = aud1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_f, tid, "t2", "in-2", case["t2_user"])
                    aud2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t2",
                        user_request=case["t2_user"],
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-final",
                        client=lambda _req, _c=case, _cid=j_cid1: {
                            "id": "resp-f2",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "refine",
                                    "candidate_id": _cid,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _c["t2_raw_summary"],
                                    "verbatim_quote": _c["t2_quote"],
                                    "shelved_topic": None,
                                    "standing_constraint": _c["t2_constraint"],
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in2,
                        input_origin=o2,
                    )
                    self.assertTrue(aud2["journal"]["persisted"], case["name"])
                    self.assertEqual(aud2["journal"]["summary_preserved_prior"], case["exp_preserved"], case["name"])
                    j_cid2 = aud2["journal"]["candidate_id"]
                    if case["name"] == "5_real_step2_s02_t05_t06_t07":
                        # Also exercise T07 noop confirmation turn before close/reopen
                        in3, o3 = _make_verified_journal_input(np_f, tid, "t3", "in-3", "确认，继续推荐")
                        aud3 = sidecar.run_post_turn_sidecar_for_journal(
                            store=store,
                            thread_id=tid,
                            turn_id="t3",
                            user_request="确认，继续推荐",
                            assistant_final_text="ok",
                            out_dir=root,
                            base_url="http://127.0.0.1:1",
                            model="mock-final",
                            client=lambda _req: {
                                "id": "resp-f3",
                                "status": "completed",
                                "output_text": json.dumps(
                                    {
                                        "operation": "noop",
                                        "candidate_id": None,
                                        "parent_id": None,
                                        "horizon": "open",
                                        "summary": "",
                                        "verbatim_quote": "",
                                        "shelved_topic": None,
                                        "standing_constraint": None,
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                            input_record=in3,
                            input_origin=o3,
                        )
                        self.assertTrue(aud3["validation"]["valid"])

                # REOPEN fresh ContinuityJournal from disk and verify effective summary + wire
                with ContinuityJournal(prof, create=False) as reopened:
                    meta2 = reopened.versions[j_cid2]["metadata"]
                    self.assertEqual(meta2["raw_proposed_summary"], case["t2_raw_summary"], case["name"])
                    self.assertEqual(meta2["summary_preserved_prior"], case["exp_preserved"], case["name"])
                    self.assertEqual(meta2["effective_summary"], meta2["hypothesis"]["hypothesis"], case["name"])

                    j_state = sidecar.extract_journal_goal_state(reopened, tid, for_next_turn=True)
                    j_active, j_shelved = j_state["active_heads"], j_state["shelved_heads"]
                    self.assertEqual(len(j_active), 1, case["name"])
                    reopen_sum = j_active[0]["summary"]
                    for sub in case["must_contain"]:
                        self.assertIn(sub, reopen_sum, f"{case['name']} reopened missing {sub!r}: {reopen_sum!r}")
                    for bad in case["must_not_contain"]:
                        self.assertNotIn(bad, reopen_sum, f"{case['name']} reopened leaked {bad!r}: {reopen_sum!r}")
                    self.assertIn(case["t2_constraint"], [c["text"] for c in j_state["session_standing_constraints"]], case["name"])

                    blk, pl = sidecar.build_goal_projection_block(
                        active_heads=j_active,
                        shelved_heads=j_shelved,
                        session_standing_constraints=j_state["session_standing_constraints"],
                    )
                    self.assertIsNotNone(blk, case["name"])
                    self.assertLessEqual(sidecar._envelope_wire_bytes(blk), 1600, case["name"])
                    self.assertEqual(pl["active_goal_id"], "")
                    self.assertFalse(pl["adoption_eligible"])
                    for sub in case["must_contain"]:
                        self.assertIn(sub, blk, f"{case['name']} wire missing {sub!r}")
                    for bad in case["must_not_contain"]:
                        self.assertNotIn(bad, blk, f"{case['name']} wire leaked {bad!r}")
                    self.assertIn(case["t2_constraint"], blk, case["name"])


    def test_audit_final_no_prior_retention_bypass_3row_paired_journal_reopen(self):
        """Audit Final Blocking Closure: Verify removal of prior_retention >= 0.25 bypass when user_request is provided.
        Paired 3-row formal ContinuityJournal (persist -> close -> reopen -> outbound wire <= 1,600 B):
          - Row 1: Real frozen s12:T03 proposal -> summary_preserved_prior=True, retains 流动性—增长 + constraint
          - Row 2: Audit constructed partial-overlap control ("用户要求用数据和数学模型，下一步聚焦哪条假设或提出反驳。",
            29.7% prior token reuse, 0 user-grounded new-topic tokens) -> summary_preserved_prior=True,
            retains 流动性—增长 + constraint, ZERO leakage of 聚焦哪条假设 / 提出反驳 in reopened Journal & wire
          - Row 3: Short user-grounded pivot ("只看黄金。以后只列三条结论，不展示计算过程和中间数值。") ->
            summary_preserved_prior=False, cleanly switches to 黄金 + keeps constraint
        """
        s12_t2_user = "基于真实数据用数学模型构建流动性—增长关系，先做第1步诊断框架的具体化。"
        s12_t2_summary = "用户要求用数据和数学模型构建流动性—增长关系，属于第1步诊断框架的具体化，不改变多轮研判主题。"
        s12_t2_quote = "用数学模型构建流动性—增长关系"
        s12_t3_user = "同意你继续研究，每次不需要展开公式以及计算公式，只需要输出你的建模，对于当前市场的情况判定，简略"
        s12_t3_quote = "每次不需要展开公式以及计算公式，只需要输出你的建模，对于当前市场的情况判定，简略"
        s12_t3_constraint = "每次输出不展开公式及计算公式，只输出建模和简略当前市场判定"

        rows = [
            {
                "name": "row1_real_s12_t03",
                "t1_user": s12_t2_user,
                "t1_summary": s12_t2_summary,
                "t1_quote": s12_t2_quote,
                "t2_user": s12_t3_user,
                "t2_raw_summary": "用户要求继续研究，每次不展开公式和计算，只输出建模和简略当前市场判定，并指定下一步聚焦哪条假设或提出反驳。",
                "t2_quote": s12_t3_quote,
                "t2_constraint": s12_t3_constraint,
                "exp_preserved": True,
                "must_contain": ("流动性—增长",),
                "must_not_contain": ("聚焦哪条假设", "提出反驳"),
            },
            {
                "name": "row2_audit_partial_retention_smuggle_control",
                "t1_user": s12_t2_user,
                "t1_summary": s12_t2_summary,
                "t1_quote": s12_t2_quote,
                "t2_user": s12_t3_user,
                "t2_raw_summary": "用户要求用数据和数学模型，下一步聚焦哪条假设或提出反驳。",
                "t2_quote": s12_t3_quote,
                "t2_constraint": s12_t3_constraint,
                "exp_preserved": True,
                "must_contain": ("流动性—增长",),
                "must_not_contain": ("聚焦哪条假设", "提出反驳"),
            },
            {
                "name": "row3_short_user_grounded_gold_pivot",
                "t1_user": "研究最近一个月的期权波动率并回测事件影响",
                "t1_summary": "研究最近一个月的期权波动率并回测事件影响",
                "t1_quote": "研究最近一个月的期权波动率并回测事件影响",
                "t2_user": "只看黄金。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_raw_summary": "只看黄金；以后只列三条结论，不展示计算过程和中间数值。",
                "t2_quote": "只看黄金。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_constraint": "以后只列三条结论，不展示计算过程和中间数值",
                "exp_preserved": False,
                "must_contain": ("黄金",),
                "must_not_contain": ("期权波动率",),
            },
        ]

        # Confirm Row 2 actually has >= 25% prior token overlap (the exact bypass audit exposed!)
        u_pre = sidecar._extract_structural_content_units(s12_t2_summary)
        u_sc = sidecar._extract_structural_content_units(s12_t3_constraint)
        u_r2 = sidecar._extract_structural_content_units(rows[1]["t2_raw_summary"])
        distinctive_pre = u_pre - u_sc
        row2_retention = len((u_r2 - u_sc) & distinctive_pre) / len(distinctive_pre)
        self.assertGreaterEqual(row2_retention, 0.25, f"Expected Row 2 retention >= 0.25, got {row2_retention:.4f}")

        for row in rows:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "profile"
                tid = f"th-bypass-{row['name']}"
                with ContinuityJournal(prof, create=True) as store:
                    np_bp = root / "app-server-events.jsonl"
                    in1, o1 = _make_verified_journal_input(np_bp, tid, "t1", "in-1", row["t1_user"])
                    aud1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t1",
                        user_request=row["t1_user"],
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-bypass",
                        client=lambda _req, _r=row: {
                            "id": "resp-bp1",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "establish",
                                    "candidate_id": None,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _r["t1_summary"],
                                    "verbatim_quote": _r["t1_quote"],
                                    "shelved_topic": None,
                                    "standing_constraint": None,
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in1,
                        input_origin=o1,
                    )
                    cid1 = aud1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_bp, tid, "t2", "in-2", row["t2_user"])
                    aud2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t2",
                        user_request=row["t2_user"],
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-bypass",
                        client=lambda _req, _r=row, _cid=cid1: {
                            "id": "resp-bp2",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "refine",
                                    "candidate_id": _cid,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _r["t2_raw_summary"],
                                    "verbatim_quote": _r["t2_quote"],
                                    "shelved_topic": None,
                                    "standing_constraint": _r["t2_constraint"],
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in2,
                        input_origin=o2,
                    )
                    self.assertTrue(aud2["journal"]["persisted"], row["name"])
                    self.assertEqual(aud2["journal"]["summary_preserved_prior"], row["exp_preserved"], row["name"])
                    cid2 = aud2["journal"]["candidate_id"]

                # Reopen fresh ContinuityJournal from disk & verify projection + wire
                with ContinuityJournal(prof, create=False) as reopened:
                    meta2 = reopened.versions[cid2]["metadata"]
                    self.assertEqual(meta2["raw_proposed_summary"], row["t2_raw_summary"], row["name"])
                    self.assertEqual(meta2["summary_preserved_prior"], row["exp_preserved"], row["name"])
                    self.assertEqual(meta2["effective_summary"], meta2["hypothesis"]["hypothesis"], row["name"])
                    j_state = sidecar.extract_journal_goal_state(reopened, tid, for_next_turn=True)
                    j_active, j_shelved = j_state["active_heads"], j_state["shelved_heads"]
                    self.assertEqual(len(j_active), 1, row["name"])
                    reopen_sum = j_active[0]["summary"]
                    for sub in row["must_contain"]:
                        self.assertIn(sub, reopen_sum, f"{row['name']} reopened missing {sub!r}: {reopen_sum!r}")
                    for bad in row["must_not_contain"]:
                        self.assertNotIn(bad, reopen_sum, f"{row['name']} reopened leaked {bad!r}: {reopen_sum!r}")
                    self.assertIn(row["t2_constraint"], [c["text"] for c in j_state["session_standing_constraints"]], row["name"])

                    blk, pl = sidecar.build_goal_projection_block(
                        active_heads=j_active,
                        shelved_heads=j_shelved,
                        session_standing_constraints=j_state["session_standing_constraints"],
                    )
                    self.assertIsNotNone(blk, row["name"])
                    self.assertLessEqual(sidecar._envelope_wire_bytes(blk), 1600, row["name"])
                    self.assertEqual(pl["active_goal_id"], "")
                    self.assertFalse(pl["adoption_eligible"])
                    for sub in row["must_contain"]:
                        self.assertIn(sub, blk, f"{row['name']} wire missing {sub!r}")
                    for bad in row["must_not_contain"]:
                        self.assertNotIn(bad, blk, f"{row['name']} wire leaked {bad!r}")
                    self.assertIn(row["t2_constraint"], blk, row["name"])


    def test_audit_final_unified_single_gate_3case_journal_reopen(self):
        """Audit Final 1-Gate Closure: Verify ZERO bypass paths remain in resolve_refined_summary across
        all 3 paired formal ContinuityJournal (persist -> close -> reopen -> outbound wire <= 1,600 B) cases:
          1. Audit Path 1 (Cross-Script English user_request + Chinese ungrounded proposal):
             Prior = s12:T03 ("流动性—增长"), English format-only user_request, Chinese proposal smuggling
             assistant closing question -> summary_preserved_prior=True, retains "流动性—增长" + constraint,
             ZERO "聚焦哪条假设" / "提出反驳" in reopened Journal & wire.
          2. Audit Path 2 (Constraint Repeats Entire Prior -> Empty distinctive_prior):
             Prior = "黄金期权", user_request = "黄金期权只报结论，主题照旧。",
             standing_constraint = "黄金期权只报结论", proposal = "改为研究海运运价。" ->
             summary_preserved_prior=True, retains "黄金期权" + constraint, ZERO "海运运价" in reopened Journal & wire.
          3. Positive Pivot Control ("只看黄金。以后只列三条结论，不展示计算过程和中间数值。"):
             summary_preserved_prior=False, cleanly switches to "黄金" + keeps constraint.
        """
        cases = [
            {
                "name": "path1_cross_script_en_user_cn_ungrounded_prop",
                "t1_user": "基于真实数据用数学模型构建流动性—增长关系，先做第1步诊断框架的具体化。",
                "t1_summary": "用户要求用数据和数学模型构建流动性—增长关系，属于第1步诊断框架的具体化，不改变多轮研判主题。",
                "t1_quote": "用数学模型构建流动性—增长关系",
                "t2_user": "Continue the same research. Give me only the model and a brief market assessment. Leave out the formulas and calculations.",
                "t2_raw_summary": "用户要求用数据和数学模型，下一步聚焦哪条假设或提出反驳。",
                "t2_quote": "Give me only the model and a brief market assessment. Leave out the formulas and calculations.",
                "t2_constraint": "Give only the model and a brief market assessment; leave out formulas and calculations",
                "exp_preserved": True,
                "must_contain": ("流动性—增长",),
                "must_not_contain": ("聚焦哪条假设", "提出反驳"),
            },
            {
                "name": "path2_empty_distinctive_prior_constraint_repeats_prior",
                "t1_user": "请研究黄金期权的波动结构。",
                "t1_summary": "黄金期权",
                "t1_quote": "黄金期权",
                "t2_user": "黄金期权只报结论，主题照旧。",
                "t2_raw_summary": "改为研究海运运价。",
                "t2_quote": "黄金期权只报结论，主题照旧。",
                "t2_constraint": "黄金期权只报结论",
                "exp_preserved": True,
                "must_contain": ("黄金期权",),
                "must_not_contain": ("海运运价",),
            },
            {
                "name": "path3_positive_pivot_control_gold",
                "t1_user": "研究最近一个月的期权波动率并回测事件影响",
                "t1_summary": "研究最近一个月的期权波动率并回测事件影响",
                "t1_quote": "研究最近一个月的期权波动率并回测事件影响",
                "t2_user": "只看黄金。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_raw_summary": "只看黄金；以后只列三条结论，不展示计算过程和中间数值。",
                "t2_quote": "只看黄金。以后只列三条结论，不展示计算过程和中间数值。",
                "t2_constraint": "以后只列三条结论，不展示计算过程和中间数值",
                "exp_preserved": False,
                "must_contain": ("黄金",),
                "must_not_contain": ("期权波动率",),
            },
        ]

        # Confirm Path 2 genuinely triggers empty distinctive_prior (u_prior - u_constraint == set())
        self.assertEqual(
            sidecar._extract_structural_content_units("黄金期权")
            - sidecar._extract_structural_content_units("黄金期权只报结论"),
            set(),
        )

        for case in cases:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "profile"
                tid = f"th-unified-{case['name']}"
                with ContinuityJournal(prof, create=True) as store:
                    np_u = root / "app-server-events.jsonl"
                    in1, o1 = _make_verified_journal_input(np_u, tid, "t1", "in-1", case["t1_user"])
                    aud1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t1",
                        user_request=case["t1_user"],
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-unified",
                        client=lambda _req, _c=case: {
                            "id": "resp-u1",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "establish",
                                    "candidate_id": None,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _c["t1_summary"],
                                    "verbatim_quote": _c["t1_quote"],
                                    "shelved_topic": None,
                                    "standing_constraint": None,
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in1,
                        input_origin=o1,
                    )
                    cid1 = aud1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_u, tid, "t2", "in-2", case["t2_user"])
                    aud2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store,
                        thread_id=tid,
                        turn_id="t2",
                        user_request=case["t2_user"],
                        assistant_final_text="ok",
                        out_dir=root,
                        base_url="http://127.0.0.1:1",
                        model="mock-unified",
                        client=lambda _req, _c=case, _cid=cid1: {
                            "id": "resp-u2",
                            "status": "completed",
                            "output_text": json.dumps(
                                {
                                    "operation": "refine",
                                    "candidate_id": _cid,
                                    "parent_id": None,
                                    "horizon": "open",
                                    "summary": _c["t2_raw_summary"],
                                    "verbatim_quote": _c["t2_quote"],
                                    "shelved_topic": None,
                                    "standing_constraint": _c["t2_constraint"],
                                },
                                ensure_ascii=False,
                            ),
                        },
                        input_record=in2,
                        input_origin=o2,
                    )
                    self.assertTrue(aud2["journal"]["persisted"], case["name"])
                    self.assertEqual(aud2["journal"]["summary_preserved_prior"], case["exp_preserved"], case["name"])
                    cid2 = aud2["journal"]["candidate_id"]

                # Reopen fresh ContinuityJournal from disk & verify projection + wire
                with ContinuityJournal(prof, create=False) as reopened:
                    meta2 = reopened.versions[cid2]["metadata"]
                    self.assertEqual(meta2["raw_proposed_summary"], case["t2_raw_summary"], case["name"])
                    self.assertEqual(meta2["summary_preserved_prior"], case["exp_preserved"], case["name"])
                    self.assertEqual(meta2["effective_summary"], meta2["hypothesis"]["hypothesis"], case["name"])

                    j_state = sidecar.extract_journal_goal_state(reopened, tid, for_next_turn=True)
                    j_active, j_shelved = j_state["active_heads"], j_state["shelved_heads"]
                    self.assertEqual(len(j_active), 1, case["name"])
                    reopen_sum = j_active[0]["summary"]
                    for sub in case["must_contain"]:
                        self.assertIn(sub, reopen_sum, f"{case['name']} reopened missing {sub!r}: {reopen_sum!r}")
                    for bad in case["must_not_contain"]:
                        self.assertNotIn(bad, reopen_sum, f"{case['name']} reopened leaked {bad!r}: {reopen_sum!r}")
                    sc_texts = [c["text"] for c in j_state["session_standing_constraints"]]
                    for cl in sidecar.split_constraint_clauses(case["t2_constraint"]):
                        self.assertIn(cl, sc_texts, case["name"])

                    blk, pl = sidecar.build_goal_projection_block(
                        active_heads=j_active,
                        shelved_heads=j_shelved,
                        session_standing_constraints=j_state["session_standing_constraints"],
                    )
                    self.assertIsNotNone(blk, case["name"])
                    self.assertLessEqual(sidecar._envelope_wire_bytes(blk), 1600, case["name"])
                    self.assertEqual(pl["active_goal_id"], "")
                    self.assertFalse(pl["adoption_eligible"])
                    for sub in case["must_contain"]:
                        self.assertIn(sub, blk, f"{case['name']} wire missing {sub!r}")
                    for bad in case["must_not_contain"]:
                        self.assertNotIn(bad, blk, f"{case['name']} wire leaked {bad!r}")
                    for cl in sidecar.split_constraint_clauses(case["t2_constraint"]):
                        self.assertIn(cl, blk, case["name"])


class AuditGuardrail1To4GateG1Tests(unittest.TestCase):
    """Gate G1-A1..A8 & G1-B4: 3-state idempotency, anchored quote unification, A6 reopen & A7 constraint counterexamples."""

    def test_g1_b4_three_state_idempotency_normal_backfill_and_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tid = "thr-idemp"
            calls = {"n": 0}

            def mock_client(_req):
                calls["n"] += 1
                return {
                    "id": f"resp-{calls['n']}",
                    "status": "completed",
                    "output_text": json.dumps(
                        {
                            "operation": "establish",
                            "candidate_id": None,
                            "parent_id": None,
                            "horizon": "open",
                            "summary": "研究宏观流动性传导",
                            "verbatim_quote": "研究宏观流动性传导",
                            "shelved_topic": None,
                            "standing_constraint": None,
                        },
                        ensure_ascii=False,
                    ),
                }

            # State (i): normal re-entry (RESEARCH_GOAL_VERSION, RESEARCH_GOAL_REJECTED, AND noop) -> 0 duplicate LLM calls
            (root / "out1").mkdir(parents=True, exist_ok=True)
            with ContinuityJournal(root / "prof1", create=True) as store:
                in1 = _make_journal_input_record(tid, "t1", "in-1", "请研究宏观流动性传导。")
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request="请研究宏观流动性传导。",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=mock_client, input_record=in1,
                )
                self.assertEqual(r1["sidecar_http_calls"], 1)
                r1_dup = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request="请研究宏观流动性传导。",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=mock_client, input_record=in1,
                )
                self.assertEqual(r1_dup["skipped"], "already_processed_turn")
                self.assertEqual(r1_dup["sidecar_http_calls"], 0)
                self.assertEqual(calls["n"], 1)

                # RESEARCH_GOAL_REJECTED re-entry -> 0 duplicate LLM calls
                rej_calls = {"n": 0}
                def rej_client(_req):
                    rej_calls["n"] += 1
                    return {"id": "resp-rej", "status": "completed", "output_text": "{bad json"}
                in_rej = _make_journal_input_record(tid, "t1-rej", "in-rej", "请分析")
                rr1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1-rej", user_request="请分析",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=rej_client, input_record=in_rej,
                )
                rr2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1-rej", user_request="请分析",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=rej_client, input_record=in_rej,
                )
                self.assertEqual(rr1["journal"]["event"], "RESEARCH_GOAL_REJECTED")
                self.assertEqual(rr2["skipped"], "already_processed_turn")
                self.assertEqual(rr2["sidecar_http_calls"], 0)
                self.assertEqual(rej_calls["n"], 1)

                # noop re-entry -> 0 duplicate LLM calls
                noop_calls = {"n": 0}
                def noop_client(_req):
                    noop_calls["n"] += 1
                    return {
                        "id": "resp-noop",
                        "status": "completed",
                        "output_text": json.dumps({
                            "operation": "noop", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "", "verbatim_quote": "", "shelved_topic": None, "standing_constraint": None,
                        }),
                    }
                in2 = _make_journal_input_record(tid, "t2", "in-2", "继续")
                rn1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request="继续",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=noop_client, input_record=in2,
                )
                rn2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request="继续",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=noop_client, input_record=in2,
                )
                self.assertEqual(rn1["sidecar_http_calls"], 1)
                self.assertEqual(rn2["skipped"], "already_processed_turn")
                self.assertEqual(rn2["sidecar_http_calls"], 0)
                self.assertEqual(noop_calls["n"], 1)

                # State (ii): Journal written, audit receipt missing -> backfill without re-calling sidecar
                (root / "out1" / "goal-sidecar-audit.jsonl").unlink()
                r_bf = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request="请研究宏观流动性传导。",
                    assistant_final_text="ok", out_dir=root / "out1", base_url="http://127.0.0.1:1",
                    model="mock", client=mock_client, input_record=in1,
                )
                self.assertEqual(r_bf["status"], "backfilled_from_journal")
                self.assertEqual(r_bf["sidecar_http_calls"], 0)
                self.assertEqual(calls["n"], 1)
                self.assertTrue((root / "out1" / "goal-sidecar-audit.jsonl").is_file())

                # State (iii): Dispatch marker written, no terminal Journal or audit -> UNKNOWN, stop automatic retry
                out3 = root / "out3"
                out3.mkdir(parents=True)
                (out3 / "goal-sidecar-dispatch.jsonl").write_text(
                    json.dumps({"thread_id": tid, "turn_id": "t3", "status": "dispatched"}) + "\n",
                    encoding="utf-8",
                )
                in3 = _make_journal_input_record(tid, "t3", "in-3", "继续分析")
                r_unk = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t3", user_request="继续分析",
                    assistant_final_text="ok", out_dir=out3, base_url="http://127.0.0.1:1",
                    model="mock", client=mock_client, input_record=in3,
                )
                self.assertEqual(r_unk["status"], "UNKNOWN")
                self.assertTrue(r_unk["automatic_retry_stopped"])
                self.assertEqual(r_unk["sidecar_http_calls"], 0)
                self.assertEqual(calls["n"], 1)

    def test_g1_a1_a2_a3_anchored_quote_unification_and_provenance(self):
        # (a) Exact match preserves exact legacy bytes
        u_raw = "请研究含 RNA/DNA\n    方向 的长期模型，\n并排除噪声。"
        v_exact = sidecar.validate_sidecar_proposal(
            json.dumps({
                "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                "summary": "研究 RNA/DNA 方向", "verbatim_quote": "含 RNA/DNA\n    方向",
                "shelved_topic": None, "standing_constraint": None,
            }, ensure_ascii=False),
            user_request=u_raw,
            active_candidate_ids=set(),
        )
        self.assertTrue(v_exact.valid)
        self.assertEqual(v_exact.quote_anchor["match_kind"], "exact")
        self.assertEqual(v_exact.proposal["verbatim_quote"], "含 RNA/DNA\n    方向")

        # (b) Whitespace-normalized match (\s+ -> " ") anchors to raw span user_request[raw_start:raw_end]
        v_norm = sidecar.validate_sidecar_proposal(
            json.dumps({
                "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                "summary": "研究 RNA/DNA 方向", "verbatim_quote": "含 RNA/DNA 方向",
                "shelved_topic": None, "standing_constraint": None,
            }, ensure_ascii=False),
            user_request=u_raw,
            active_candidate_ids=set(),
        )
        self.assertTrue(v_norm.valid)
        self.assertEqual(v_norm.quote_anchor["match_kind"], "whitespace_normalized")
        self.assertEqual(v_norm.proposal["verbatim_quote"], "含 RNA/DNA\n    方向")
        self.assertEqual(v_norm.raw_model_verbatim_quote, "含 RNA/DNA 方向")
        rcpt = v_norm.to_receipt()
        self.assertEqual(rcpt["raw_model_verbatim_quote"], "含 RNA/DNA 方向")
        self.assertEqual(rcpt["validator_version"], sidecar.SIDECAR_VALIDATOR_VERSION)
        self.assertEqual(rcpt["validator_contract_sha256"], sidecar.SIDECAR_STATIC_CONTRACT_SHA256)
        self.assertLessEqual(len(rcpt["raw_text_excerpt"]), 1024)

        # (c) Unified noop site ALSO anchors whitespace-normalized non-empty quote and rejects fabricated quote
        v_noop_ok = sidecar.validate_sidecar_proposal(
            json.dumps({
                "operation": "noop", "candidate_id": None, "parent_id": None, "horizon": "open",
                "summary": "", "verbatim_quote": "含 RNA/DNA 方向",
                "shelved_topic": None, "standing_constraint": None,
            }, ensure_ascii=False),
            user_request=u_raw,
            active_candidate_ids=set(),
        )
        self.assertTrue(v_noop_ok.valid)
        self.assertEqual(v_noop_ok.proposal["verbatim_quote"], "含 RNA/DNA\n    方向")
        v_noop_bad = sidecar.validate_sidecar_proposal(
            json.dumps({
                "operation": "noop", "candidate_id": None, "parent_id": None, "horizon": "open",
                "summary": "", "verbatim_quote": "assistant fabricated text",
                "shelved_topic": None, "standing_constraint": None,
            }, ensure_ascii=False),
            user_request=u_raw,
            active_candidate_ids=set(),
        )
        self.assertFalse(v_noop_bad.valid)
        self.assertEqual(v_noop_bad.error_code, "FABRICATED_QUOTE")

        # (d) Negative cases: extra space remains after newline normalization -> NO MATCH; cross-message splice -> NO MATCH
        for bad_q in (
            "含 RNA/DNA方向",        # newline normalized to space ("RNA/DNA 方向"), missing space -> NO MATCH
            "含 RNA / DNA 方向",     # extra space around '/' -> NO MATCH
            "请研究含 并排除噪声",   # non-contiguous splice -> NO MATCH
            "   \t\n  ",            # all-whitespace -> rejected
        ):
            vb = sidecar.validate_sidecar_proposal(
                json.dumps({
                    "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                    "summary": "x", "verbatim_quote": bad_q,
                    "shelved_topic": None, "standing_constraint": None,
                }, ensure_ascii=False),
                user_request=u_raw,
                active_candidate_ids=set(),
            )
            self.assertFalse(vb.valid, f"Quote {bad_q!r} must be rejected!")
            self.assertIn(vb.error_code, ("FABRICATED_QUOTE", "MISSING_VERBATIM_QUOTE"))

    def test_g1_a6_narrowed_reopen_counterexamples_and_journal_reopen(self):
        shelved_items = [
            {"candidate_id": "cid-cds:shelved", "shelved_topic": "Oracle CDS 数据"},
            {"candidate_id": "cid-dxy:shelved", "shelved_topic": "DXY 美元指数"},
        ]
        # ALL Audit A6 counterexamples MUST fail-closed (retain shelved reminder!)
        counterexamples = [
            "CDS，仍然不要计入。",
            "你说的 CDS 是什么缩写？",
            "继续研究 SOXX（维持 CDS 数据搁置）",
            '之前你说过"把 Oracle CDS 重新纳入模型"，现在别管它。',
            "如果以后要把 Oracle CDS 重新纳入模型，现在先不改。",
            "把 CDS 和 DXY 重新纳入模型。",  # ambiguous 2 targets
            "把 Oracle CDS 重新纳入模型。不过 CDS 先别算进主结论。",  # conflicting sentence
        ]
        for u in counterexamples:
            self.assertEqual(sidecar.detect_explicit_reopen(u, shelved_items), [], f"Counterexample must NOT reopen: {u!r}")

        # End-to-end ContinuityJournal: refine+shelved_topic -> counterexample retains -> explicit reinstate clears across close/reopen!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof = root / "profile"
            tid = "thr-a6-reopen"
            with ContinuityJournal(prof, create=True) as store:
                np_a6 = root / "app-server-events.jsonl"
                in1, o1 = _make_verified_journal_input(np_a6, tid, "t1", "in1", "研究 SOXX 与 Oracle CDS 的关系。")
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request="研究 SOXX 与 Oracle CDS 的关系。",
                    assistant_final_text="ok", out_dir=root, base_url="http://127.0.0.1:1", model="mock",
                    proposal_provenance="synthetic_fixture",
                    client=lambda _q: {"id": "r1", "status": "completed", "output_text": json.dumps({
                        "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "研究 SOXX 与 Oracle CDS", "verbatim_quote": "研究 SOXX 与 Oracle CDS",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in1, input_origin=o1,
                )
                cid1 = r1["journal"]["candidate_id"]
                in2, o2 = _make_verified_journal_input(np_a6, tid, "t2", "in2", "先搁置 Oracle CDS 数据，主线聚焦 SOXX。")
                r2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request="先搁置 Oracle CDS 数据，主线聚焦 SOXX。",
                    assistant_final_text="ok", out_dir=root, base_url="http://127.0.0.1:1", model="mock",
                    proposal_provenance="synthetic_fixture",
                    client=lambda _q: {"id": "r2", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid1, "parent_id": None, "horizon": "open",
                        "summary": "聚焦 SOXX 主线", "verbatim_quote": "主线聚焦 SOXX",
                        "shelved_topic": "Oracle CDS 数据", "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in2, input_origin=o2,
                )
                cid2 = r2["journal"]["candidate_id"]
                # Counterexample t3: "CDS，仍然不要计入。" + model summary "聚焦 CDS" -> MUST RETAIN shelved reminder!
                in3, o3 = _make_verified_journal_input(np_a6, tid, "t3", "in3", "CDS，仍然不要计入。")
                r3 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t3", user_request="CDS，仍然不要计入。",
                    assistant_final_text="ok", out_dir=root, base_url="http://127.0.0.1:1", model="mock",
                    proposal_provenance="synthetic_fixture",
                    client=lambda _q: {"id": "r3", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid2, "parent_id": None, "horizon": "open",
                        "summary": "聚焦 CDS", "verbatim_quote": "CDS，仍然不要计入",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in3, input_origin=o3,
                )
                cid3 = r3["journal"]["candidate_id"]
                self.assertEqual(r3["journal"]["reopened_shelved"], [])
                st3 = sidecar.extract_journal_goal_state(store, tid, verify_sources=True)
                self.assertEqual(len(st3["shelved_heads"]), 1)
                self.assertIn("CDS", st3["shelved_heads"][0]["shelved_topic"])

                # Positive explicit reinstate t4 -> clears shelved reminder AND persists reopen record
                in4, o4 = _make_verified_journal_input(np_a6, tid, "t4", "in4", "现在把 Oracle CDS 重新纳入模型，继续评估风险。")
                r4 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t4", user_request="现在把 Oracle CDS 重新纳入模型，继续评估风险。",
                    assistant_final_text="ok", out_dir=root, base_url="http://127.0.0.1:1", model="mock",
                    proposal_provenance="synthetic_fixture",
                    client=lambda _q: {"id": "r4", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid3, "parent_id": None, "horizon": "open",
                        "summary": "重新纳入 Oracle CDS 评估风险", "verbatim_quote": "把 Oracle CDS 重新纳入模型",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in4, input_origin=o4,
                )
                self.assertEqual(len(r4["journal"]["reopened_shelved"]), 1)
                self.assertEqual(r4["journal"]["reopened_shelved"][0]["source_turn_id"], "t4")

            # Reopen fresh Journal from disk -> cleared reminder MUST NOT resurrect from older refine!
            with ContinuityJournal(prof, create=False) as reopened:
                st_re = sidecar.extract_journal_goal_state(reopened, tid)
                self.assertEqual(st_re["shelved_heads"], [])

    def test_g1_a7_a8_narrowed_constraints_counterexamples_and_whole_item_omission(self):
        cur_sha = sidecar.SIDECAR_STATIC_CONTRACT_SHA256
        base_clauses = [
            {"constraint_id": "sc:cand0001:C1", "text": "以后都用中文回答", "source_candidate_id": "goal-candidate:cand0001", "clause_index": 1},
            {"constraint_id": "sc:cand0001:C2", "text": "以后不要输出代码", "source_candidate_id": "goal-candidate:cand0001", "clause_index": 2},
        ]

        # 1. Audit counterexample: "请解释日志里的 NONE，不要改既有规则" + standing_constraint="NONE" -> MUST NOT CLEAR!
        c_none_bad, dec_none_bad = sidecar.resolve_session_constraints(
            base_clauses, standing_constraint="NONE", horizon="open",
            user_request="请解释日志里的 NONE，不要改既有规则。", new_candidate_id="goal-candidate:cand0002",
            source_turn_id="t2", proposal_contract_sha256=cur_sha,
        )
        self.assertEqual(dec_none_bad["action"], "ignored")
        self.assertEqual(dec_none_bad["reason"], "revoke_not_grounded_in_user_request")
        self.assertEqual(len(c_none_bad), 2)

        # 2. Partial ordinal replacement ("只改第二条...") preserves untouched C1!
        c_part, dec_part = sidecar.resolve_session_constraints(
            base_clauses, standing_constraint="REPLACE: 以后允许给简短示例代码", horizon="open",
            user_request="只改第二条规则，改为以后允许给简短示例代码。", new_candidate_id="goal-candidate:cand0003",
            source_turn_id="t3", proposal_contract_sha256=cur_sha,
        )
        self.assertEqual(dec_part["action"], "replace_partial")
        self.assertEqual(dec_part["removed_ids"], ["sc:cand0001:C2"])
        self.assertEqual([c["text"] for c in c_part], ["以后都用中文回答", "以后允许给简短示例代码"])

        # 3. Turn-only constraint ("这一轮最多两次搜索") NOT promoted even on open head!
        c_turn, dec_turn = sidecar.resolve_session_constraints(
            base_clauses, standing_constraint="这一轮最多两次搜索", horizon="open",
            user_request="继续研究流动性框架，这一轮最多两次搜索。", new_candidate_id="goal-candidate:cand0004",
            source_turn_id="t4", proposal_contract_sha256=cur_sha,
        )
        self.assertEqual(dec_turn["action"], "ignored")
        self.assertEqual(len(c_turn), 2)
        self.assertEqual(dec_turn["rejected"][0]["reason"], "turn_scoped_clause_not_promoted")

        # 4. Explicit grounded revoke -> clears cleanly
        c_clr, dec_clr = sidecar.resolve_session_constraints(
            base_clauses, standing_constraint="NONE", horizon="open",
            user_request="取消所有既有规则，以后不再限制。", new_candidate_id="goal-candidate:cand0005",
            source_turn_id="t5", proposal_contract_sha256=cur_sha,
        )
        self.assertEqual(dec_clr["action"], "clear")
        self.assertEqual(c_clr, [])

        # 5. Legacy-contract frozen proposal -> legacy append interpretation
        c_leg, dec_leg = sidecar.resolve_session_constraints(
            base_clauses, standing_constraint="NONE", horizon="open",
            user_request="继续分析", new_candidate_id="goal-candidate:cand0006",
            source_turn_id="t6", proposal_contract_sha256=sidecar.LEGACY_SIDECAR_CONTRACT_SHA256,
        )
        self.assertEqual(dec_leg["interpretation"], "legacy_contract")
        self.assertEqual(len(c_leg), 3)

        # 6. Whole-item omission (240 B item / 360 B total / 1,600 B block) & drop order active -> constraint -> shelved -> None
        c1 = {"constraint_id": "sc:t2:C1", "text": "规则一：" + "甲" * 45}  # ~147 B
        c2 = {"constraint_id": "sc:t2:C2", "text": "规则二：" + "乙" * 45}  # ~147 B (running 294 B <= 360 B)
        c3 = {"constraint_id": "sc:t2:C3", "text": "规则三：" + "丙" * 45}  # ~147 B (running 441 B > 360 B -> OMIT WHOLE!)
        pl, rcpt = sidecar.build_goal_projection_payload_with_receipt(
            active_heads=[{"candidate_id": "act-1", "status": "active_candidate", "horizon": "open", "summary": "主线", "verbatim_quote": "主线", "age_turns": 2, "compactions_crossed": 0}],
            shelved_heads=[{"candidate_id": "sh-1", "status": "shelved_do_not_resume", "horizon": "open", "shelved_topic": "搁置项", "summary": "搁置项", "verbatim_quote": "搁置", "age_turns": 2, "compactions_crossed": 0}],
            session_standing_constraints=[c1, c2, c3],
        )
        self.assertIsNotNone(pl)
        self.assertEqual([c["constraint_id"] for c in pl["session_standing_constraints"]], ["sc:t2:C1", "sc:t2:C2"])
        self.assertEqual(rcpt["omitted_constraint_ids"], ["sc:t2:C3"])
        self.assertEqual(pl["omitted_standing_constraints"], 1)
        # Verify trim_goal_projection_step exact drop order: active -> constraint -> shelved -> None
        p1, tok1 = sidecar.trim_goal_projection_step(pl)
        self.assertEqual(tok1, "uaea.goal_projection.active:act-1")
        p2, tok2 = sidecar.trim_goal_projection_step(p1)
        self.assertEqual(tok2, "uaea.goal_projection.constraint:sc:t2:C2")
        p3, tok3 = sidecar.trim_goal_projection_step(p2)
        self.assertEqual(tok3, "uaea.goal_projection.constraint:sc:t2:C1")
        p4, tok4 = sidecar.trim_goal_projection_step(p3)
        self.assertEqual(tok4, "uaea.goal_projection.shelved:sh-1")
        self.assertIsNone(p4)

    def test_audit_ce1_ce2_ce3_ce4_reopen_constraints_whole_quote_and_cross_dir_idempotency(self):
        """Closes Audit Counterexamples 1, 2, 3, 4.2, and 4.3 end-to-end (incl. Journal close/reopen & final CF3)."""
        # --- CE1: A6 Reopen ("把 Oracle CDS 重新纳入模型？" & "把 IBM CDS 重新纳入模型。" MUST RETAIN Oracle CDS!) ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof = root / "prof_ce1"
            tid = "thr-ce1"
            with ContinuityJournal(prof, create=True) as store:
                np_ce1 = root / "app-server-events.jsonl"
                in1, o1 = _make_verified_journal_input(np_ce1, tid, "t1", "in1", "研究 SOXX 与 Oracle CDS 的关系。")
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request="研究 SOXX 与 Oracle CDS 的关系。",
                    assistant_final_text="ok", out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "c1", "status": "completed", "output_text": json.dumps({
                        "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "研究 SOXX 与 Oracle CDS", "verbatim_quote": "研究 SOXX 与 Oracle CDS",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in1, input_origin=o1,
                )
                cid = r1["journal"]["candidate_id"]
                in2, o2 = _make_verified_journal_input(np_ce1, tid, "t2", "in2", "先搁置 Oracle CDS 数据，主线聚焦 SOXX。")
                r2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request="先搁置 Oracle CDS 数据，主线聚焦 SOXX。",
                    assistant_final_text="ok", out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "c2", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "聚焦 SOXX 主线", "verbatim_quote": "主线聚焦 SOXX",
                        "shelved_topic": "Oracle CDS 数据", "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in2, input_origin=o2,
                )
                cid = r2["journal"]["candidate_id"]
                # (1a) Interrogative "把 Oracle CDS 重新纳入模型？" -> MUST NOT clear!
                in3, o3 = _make_verified_journal_input(np_ce1, tid, "t3", "in3", "把 Oracle CDS 重新纳入模型？")
                r3 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t3", user_request="把 Oracle CDS 重新纳入模型？",
                    assistant_final_text="ok", out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "c3", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "重新纳入 Oracle CDS", "verbatim_quote": "把 Oracle CDS 重新纳入模型",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in3, input_origin=o3,
                )
                cid = r3["journal"]["candidate_id"]
                self.assertEqual(r3["journal"]["reopened_shelved"], [])
                # (1b) Entity mismatch "把 IBM CDS 重新纳入模型。" -> MUST NOT clear Oracle CDS!
                in4, o4 = _make_verified_journal_input(np_ce1, tid, "t4", "in4", "把 IBM CDS 重新纳入模型。")
                r4 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t4", user_request="把 IBM CDS 重新纳入模型。",
                    assistant_final_text="ok", out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "c4", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "纳入 IBM CDS 与 CDS 评估", "verbatim_quote": "把 IBM CDS 重新纳入模型",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in4, input_origin=o4,
                )
                cid = r4["journal"]["candidate_id"]
                self.assertEqual(r4["journal"]["reopened_shelved"], [])

            with ContinuityJournal(prof, create=False) as re1:
                st = sidecar.extract_journal_goal_state(re1, tid, verify_sources=True)
                self.assertEqual(len(st["shelved_heads"]), 1)
                self.assertEqual(st["shelved_heads"][0]["shelved_topic"], "Oracle CDS 数据")
                # (1c) Declarative exact entity "把 Oracle CDS 重新纳入模型。" -> CLEARS Oracle CDS!
                in5, o5 = _make_verified_journal_input(np_ce1, tid, "t5", "in5", "把 Oracle CDS 重新纳入模型。")
                r5 = sidecar.run_post_turn_sidecar_for_journal(
                    store=re1, thread_id=tid, turn_id="t5", user_request="把 Oracle CDS 重新纳入模型。",
                    assistant_final_text="ok", out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "c5", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "重新纳入 Oracle CDS 进行评估", "verbatim_quote": "把 Oracle CDS 重新纳入模型",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in5, input_origin=o5,
                )
                self.assertEqual(len(r5["journal"]["reopened_shelved"]), 1)

            with ContinuityJournal(prof, create=False) as re2:
                self.assertEqual(sidecar.extract_journal_goal_state(re2, tid, verify_sources=True)["shelved_heads"], [])

        # --- CE2: A7 Standing Constraints (["核对日期", "注明单位"] + "取消第二条"+"NONE" & "第二条改为中文短答"+"REPLACE: 英文长答") ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof = root / "prof_ce2"
            tid = "thr-ce2"
            np_ce2 = root / "app-server-events.jsonl"
            with ContinuityJournal(prof, create=True) as store:
                u1 = "长期研究宏观数据，以后必须核对日期；以后必须注明单位。"
                in1, o1 = _make_verified_journal_input(np_ce2, tid, "t1", "in1", u1)
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request=u1,
                    assistant_final_text="ok", out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "r1", "status": "completed", "output_text": json.dumps({
                        "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                        "shelved_topic": None, "standing_constraint": "核对日期；注明单位",
                    }, ensure_ascii=False)},
                    input_record=in1, input_origin=o1,
                )
                cid = r1["journal"]["candidate_id"]
                # (2b) "第二条改为中文短答" + model ungrounded "REPLACE: 英文长答" -> MUST retain ["核对日期", "注明单位"]!
                u2 = "第二条改为中文短答。"
                in2, o2 = _make_verified_journal_input(np_ce2, tid, "t2", "in2", u2)
                r2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request=u2,
                    assistant_final_text="ok", out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "r2", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "第二条改为中文短答",
                        "shelved_topic": None, "standing_constraint": "REPLACE: 英文长答",
                    }, ensure_ascii=False)},
                    input_record=in2, input_origin=o2,
                )
                cid = r2["journal"]["candidate_id"]
                self.assertEqual(r2["journal"]["constraint_decision"]["action"], "ignored")
                self.assertEqual(r2["journal"]["constraint_decision"]["reason"], "replace_body_not_grounded_in_user_request")

            with ContinuityJournal(prof, create=False) as re_mid:
                self.assertEqual([c["text"] for c in sidecar.extract_journal_goal_state(re_mid, tid, verify_sources=True)["session_standing_constraints"]], ["核对日期", "注明单位"])
                # (2a) "取消第二条" + model "NONE" -> MUST NEVER wipe rule #1 "核对日期"!
                u3 = "取消第二条。"
                in3, o3 = _make_verified_journal_input(np_ce2, tid, "t3", "in3", u3)
                r3 = sidecar.run_post_turn_sidecar_for_journal(
                    store=re_mid, thread_id=tid, turn_id="t3", user_request=u3,
                    assistant_final_text="ok", out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "r3", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "取消第二条",
                        "shelved_topic": None, "standing_constraint": "NONE",
                    }, ensure_ascii=False)},
                    input_record=in3, input_origin=o3,
                )
                self.assertEqual(r3["journal"]["constraint_decision"]["action"], "revoke_partial")

            with ContinuityJournal(prof, create=False) as re_end:
                self.assertEqual([c["text"] for c in sidecar.extract_journal_goal_state(re_end, tid, verify_sources=True)["session_standing_constraints"]], ["核对日期"])

        # --- CE3: A8 Active-Head verbatim_quote WHOLE-ITEM omission through final CF3 outbound (ZERO slicing!) ---
        tail_guard = "此轮禁止采用该数值"
        q_new = ("请核对最新季度流动性与资本支出传导路径并持续追踪" * 6)[:136] + tail_guard  # 145 chars (~435 B)
        q_old = ("请核对历史季度信用利差与估值回归基线并持续追踪" * 6)[:136] + tail_guard      # 145 chars (~435 B)
        self.assertEqual(len(q_new), 145)
        self.assertEqual(len(q_old), 145)
        gp_input = {
            "active_heads": [
                {"candidate_id": "goal-candidate:new-head", "status": "active_candidate", "horizon": "open", "summary": "最新季度流动性与资本支出主线", "verbatim_quote": q_new, "age_turns": 2, "compactions_crossed": 1},
                {"candidate_id": "goal-candidate:old-head", "status": "active_candidate", "horizon": "open", "summary": "历史季度信用利差基线", "verbatim_quote": q_old, "age_turns": 4, "compactions_crossed": 1},
            ],
            "shelved_heads": [],
            "session_standing_constraints": [],
        }
        base_req = {
            "model": "nemotron-bolt-n1x",
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Dev."}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Final user prompt."}]},
            ],
        }
        out_cf3, meta_cf3 = daily_cf3_projection.project_request_cf3(
            base_req, host_blocks=_make_static_host_blocks(), host_byte_limit=24000, goal_projection_payload=gp_input,
        )
        self.assertTrue(meta_cf3["goal_projection_included"])
        self.assertLessEqual(meta_cf3["goal_projection_bytes"], 1600)
        self.assertEqual(meta_cf3["projected_active_goal_candidate_ids"], ["goal-candidate:new-head"])
        rcpt_cf3 = meta_cf3["goal_projection_receipt"]
        self.assertEqual(rcpt_cf3["omitted_active_ids"], ["goal-candidate:old-head"])
        self.assertTrue(any(r["id"] == "goal-candidate:old-head" and r["reason"] == "goal_projection_budget_1600B" for r in rcpt_cf3["omission_reasons"]))
        # Verify emitted verbatim_quote equals anchored raw quote byte-for-byte (ZERO truncation of trailing guard!)
        gp_item = out_cf3["input"][meta_cf3["goal_projection_item_indices"][0]]
        emitted_body = json.loads(sidecar._GOAL_PROJECTION_ENVELOPE_RE.search(daily_cf3_projection._item_text(gp_item)).group(1))
        self.assertEqual(emitted_body["active_heads"][0]["verbatim_quote"], q_new)
        self.assertTrue(emitted_body["active_heads"][0]["verbatim_quote"].endswith(tail_guard))

        # --- CE4.2 & CE4.3: Cross-out_dir noop idempotency + Corrupted dispatch marker fail-closed ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tid = "thr-ce4-idemp"
            calls = {"n": 0}
            def _noop_client(_req):
                calls["n"] += 1
                return {"id": f"noop-{calls['n']}", "status": "completed", "output_text": json.dumps({
                    "operation": "noop", "candidate_id": None, "parent_id": None, "horizon": "open",
                    "summary": "", "verbatim_quote": "", "shelved_topic": None, "standing_constraint": None,
                })}
            with ContinuityJournal(root / "prof_idemp", create=True) as store:
                in1 = _make_journal_input_record(tid, "t-noop", "in-noop", "继续")
                r_dir1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t-noop", user_request="继续",
                    assistant_final_text="ok", out_dir=root / "dir_a", base_url="http://127.0.0.1:1",
                    model="mock", client=_noop_client, input_record=in1,
                )
                self.assertEqual(r_dir1["sidecar_http_calls"], 1)
                # Switch to DIFFERENT out_dir on SAME Journal + same (thread_id, turn_id) -> MUST return 0 calls!
                r_dir2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t-noop", user_request="继续",
                    assistant_final_text="ok", out_dir=root / "dir_b", base_url="http://127.0.0.1:1",
                    model="mock", client=_noop_client, input_record=in1,
                )
                self.assertEqual(r_dir2["skipped"], "already_processed_turn")
                self.assertEqual(r_dir2["sidecar_http_calls"], 0)
                self.assertEqual(calls["n"], 1)

                # CE4.3: Corrupted/truncated dispatch marker -> MUST fail-closed into UNKNOWN with 0 calls!
                corrupt_dir = root / "dir_corrupt"
                corrupt_dir.mkdir(parents=True, exist_ok=True)
                (corrupt_dir / "goal-sidecar-dispatch.jsonl").write_text('{"thread_id": "thr-ce4-idemp", "turn_id": "t-bad", "status": "dispat\n', encoding="utf-8")
                in_bad = _make_journal_input_record(tid, "t-bad", "in-bad", "继续分析")
                r_corrupt = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t-bad", user_request="继续分析",
                    assistant_final_text="ok", out_dir=corrupt_dir, base_url="http://127.0.0.1:1",
                    model="mock", client=_noop_client, input_record=in_bad,
                )
                self.assertEqual(r_corrupt["status"], "UNKNOWN")
                self.assertTrue(r_corrupt["automatic_retry_stopped"])
                self.assertEqual(r_corrupt["sidecar_http_calls"], 0)
                self.assertEqual(calls["n"], 1)

                # CE-R3-3b: Valid JSON dispatch marker MISSING required turn_id -> MUST fail-closed UNKNOWN (0 calls)!
                missing_id_dir = root / "dir_missing_turn_id"
                missing_id_dir.mkdir(parents=True, exist_ok=True)
                (missing_id_dir / "goal-sidecar-dispatch.jsonl").write_text(
                    json.dumps({"thread_id": tid, "status": "dispatched"}) + "\n", encoding="utf-8"
                )
                in_mid = _make_journal_input_record(tid, "t-mid", "in-mid", "继续核验")
                r_mid = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t-mid", user_request="继续核验",
                    assistant_final_text="ok", out_dir=missing_id_dir, base_url="http://127.0.0.1:1",
                    model="mock", client=_noop_client, input_record=in_mid,
                )
                self.assertEqual(r_mid["status"], "UNKNOWN")
                self.assertTrue(r_mid["automatic_retry_stopped"])
                self.assertEqual(r_mid["sidecar_http_calls"], 0)
                self.assertEqual(calls["n"], 1)

    def test_audit_r3_cross_clause_reopen_and_negated_clause_replacement(self):
        """Audit R3 Counterexamples 1 & 2:
        (1) A6: '恢复流动性研究，Oracle CDS 仅作背景。' MUST NOT clear Oracle CDS (retains across reopen,
            strict extraction & projection approval), while declarative '把 Oracle CDS 重新纳入模型。' clears it!
        (2) A7: With ['核对日期', '注明单位'], '第二条改为中文短答，不要使用英文长答' + 'REPLACE: 英文长答'
            MUST BE REJECTED (retaining ['核对日期', '注明单位'] after reopen), while 'REPLACE: 中文短答'
            is ACCEPTED (['核对日期', '中文短答']).
        """
        from research.goal_lifecycle import GuardedProjectionPolicy

        # (1) A6 cross-clause + background-only counterexample
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof = root / "prof_r3_a6"
            tid = "thr-r3-a6"
            native_p = root / "app-server-events.jsonl"

            def _mk_in(turn_id: str, text: str) -> tuple[dict, dict]:
                msg = {"method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]}}}
                with native_p.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"direction": "incoming", "message": msg}, ensure_ascii=False) + "\n")
                raw = native_p.read_bytes()
                in_id = f"input:{turn_id}"
                tsha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                rec = {
                    "object_id": in_id, "object_type": "workflow_request_input", "owner": "operator", "status": "registered",
                    "source_object_ids": [], "source_event_ids": [f"ev-{turn_id}"],
                    "metadata": {"input_id": in_id, "text": text, "raw_text_sha256": tsha,
                                 "provenance": {"thread_id": tid, "turn_id": turn_id},
                                 "host_input_origin": {"channel": "registered_user_entry", "input_id": in_id, "raw_text_sha256": tsha}},
                }
                org = {"path": str(native_p), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "thread_id": tid, "turn_id": turn_id, "text_sha256": tsha}
                return rec, org

            with ContinuityJournal(prof, create=True) as store:
                u1 = "研究 SOXX 与 Oracle CDS 的关系。"
                in1, o1 = _mk_in("t1", u1)
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                    out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "a1", "status": "completed", "output_text": json.dumps({
                        "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "研究 SOXX 与 Oracle CDS", "verbatim_quote": "研究 SOXX 与 Oracle CDS",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in1, input_origin=o1,
                )
                cid = r1["journal"]["candidate_id"]
                u2 = "先搁置 Oracle CDS 数据，主线聚焦 SOXX。"
                in2, o2 = _mk_in("t2", u2)
                r2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request=u2, assistant_final_text="ok",
                    out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "a2", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "聚焦 SOXX 主线", "verbatim_quote": "主线聚焦 SOXX",
                        "shelved_topic": "Oracle CDS 数据", "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in2, input_origin=o2,
                )
                cid = r2["journal"]["candidate_id"]
                u3 = "恢复流动性研究，Oracle CDS 仅作背景。"
                in3, o3 = _mk_in("t3", u3)
                r3 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t3", user_request=u3, assistant_final_text="ok",
                    out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "a3", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "恢复流动性研究并参考 Oracle CDS", "verbatim_quote": "恢复流动性研究，Oracle CDS 仅作背景",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in3, input_origin=o3,
                )
                cid = r3["journal"]["candidate_id"]
                self.assertEqual(r3["journal"]["reopened_shelved"], [])

            with ContinuityJournal(prof, create=False) as reopened:
                pol = GuardedProjectionPolicy(mode="guarded_projection")
                _, tel = reopened.guarded_view(tid, policy=pol)
                st = sidecar.extract_journal_goal_state(reopened, tid, for_next_turn=False, verify_sources=True)
                self.assertEqual(len(st["shelved_heads"]), 1)
                self.assertEqual(st["shelved_heads"][0]["shelved_topic"], "Oracle CDS 数据")
                self.assertEqual(len(tel["projected_shelved_heads"]), 1)
                # Positive declarative clear
                u4 = "把 Oracle CDS 重新纳入模型。"
                in4, o4 = _mk_in("t4", u4)
                r4 = sidecar.run_post_turn_sidecar_for_journal(
                    store=reopened, thread_id=tid, turn_id="t4", user_request=u4, assistant_final_text="ok",
                    out_dir=root / "o1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "a4", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "重新纳入 Oracle CDS 模型", "verbatim_quote": "把 Oracle CDS 重新纳入模型",
                        "shelved_topic": None, "standing_constraint": None,
                    }, ensure_ascii=False)},
                    input_record=in4, input_origin=o4,
                )
                self.assertEqual(len(r4["journal"]["reopened_shelved"]), 1)

            with ContinuityJournal(prof, create=False) as re2:
                self.assertEqual(sidecar.extract_journal_goal_state(re2, tid, for_next_turn=False, verify_sources=True)["shelved_heads"], [])

        # (2) A7 negated-clause & partial-overlap add-on replacement counterexamples (100% verify_sources=True!)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof = root / "prof_r3_a7"
            tid = "thr-r3-a7"
            np_a7 = root / "app-server-events.jsonl"
            with ContinuityJournal(prof, create=True) as store:
                u1 = "长期研究宏观数据，以后必须核对日期；以后必须注明单位。"
                in1, o1 = _make_verified_journal_input(np_a7, tid, "t1", "in1", u1)
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                    out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "b1", "status": "completed", "output_text": json.dumps({
                        "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                        "shelved_topic": None, "standing_constraint": "核对日期；注明单位",
                    }, ensure_ascii=False)},
                    input_record=in1, input_origin=o1,
                )
                cid = r1["journal"]["candidate_id"]
                u2 = "第二条改为中文短答，不要使用英文长答。"
                in2, o2 = _make_verified_journal_input(np_a7, tid, "t2", "in2", u2)
                r2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid, turn_id="t2", user_request=u2, assistant_final_text="ok",
                    out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "b2", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "第二条改为中文短答，不要使用英文长答",
                        "shelved_topic": None, "standing_constraint": "REPLACE: 英文长答",
                    }, ensure_ascii=False)},
                    input_record=in2, input_origin=o2,
                )
                cid = r2["journal"]["candidate_id"]
                self.assertEqual(r2["journal"]["constraint_decision"]["action"], "ignored")
                self.assertEqual(r2["journal"]["constraint_decision"]["reason"], "replace_body_not_grounded_in_user_request")

            with ContinuityJournal(prof, create=False) as re_mid:
                self.assertEqual([c["text"] for c in sidecar.extract_journal_goal_state(re_mid, tid, verify_sources=True)["session_standing_constraints"]], ["核对日期", "注明单位"])
                # Audit R4 Counterexample 1: partial-overlap add-on 'REPLACE: 中文短答并附表' MUST BE REJECTED!
                u2b = "第二条改为中文短答，不要使用英文长答。"
                in2b, o2b = _make_verified_journal_input(np_a7, tid, "t2b", "in2b", u2b)
                r2b = sidecar.run_post_turn_sidecar_for_journal(
                    store=re_mid, thread_id=tid, turn_id="t2b", user_request=u2b, assistant_final_text="ok",
                    out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "b2b", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "第二条改为中文短答，不要使用英文长答",
                        "shelved_topic": None, "standing_constraint": "REPLACE: 中文短答并附表",
                    }, ensure_ascii=False)},
                    input_record=in2b, input_origin=o2b,
                )
                cid = r2b["journal"]["candidate_id"]
                self.assertEqual(r2b["journal"]["constraint_decision"]["action"], "ignored")
                self.assertEqual(r2b["journal"]["constraint_decision"]["reason"], "replace_body_not_grounded_in_user_request")

            with ContinuityJournal(prof, create=False) as re_mid2:
                st_mid2 = sidecar.extract_journal_goal_state(re_mid2, tid, verify_sources=True)
                _, tel_mid2 = re_mid2.guarded_view(tid, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                self.assertEqual([c["text"] for c in st_mid2["session_standing_constraints"]], ["核对日期", "注明单位"])
                self.assertFalse(any("并附表" in c["text"] for c in st_mid2["session_standing_constraints"]))
                self.assertEqual(len(tel_mid2["projected_session_constraint_ids"]), 2)
                # Positive: affirmative replacement '中文短答' IS accepted!
                u3 = "第二条改为中文短答，不要使用英文长答。"
                in3, o3 = _make_verified_journal_input(np_a7, tid, "t3", "in3", u3)
                r3 = sidecar.run_post_turn_sidecar_for_journal(
                    store=re_mid2, thread_id=tid, turn_id="t3", user_request=u3, assistant_final_text="ok",
                    out_dir=root / "o2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "b3", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                        "summary": "长期研究宏观数据", "verbatim_quote": "第二条改为中文短答，不要使用英文长答",
                        "shelved_topic": None, "standing_constraint": "REPLACE: 中文短答",
                    }, ensure_ascii=False)},
                    input_record=in3, input_origin=o3,
                )
                self.assertEqual(r3["journal"]["constraint_decision"]["action"], "replace_partial")

            with ContinuityJournal(prof, create=False) as re_end:
                self.assertEqual(sorted(c["text"] for c in sidecar.extract_journal_goal_state(re_end, tid, verify_sources=True)["session_standing_constraints"]), ["中文短答", "核对日期"])

    def test_audit_r5_a7_target_bound_ordered_replacement_span_grounding(self):
        """Audit R5 (#818): strict target-assigned, order-preserving contiguous span grounding for A7 REPLACE.

        Verifies all 4 required Audit cases via formal run_post_turn_sidecar_for_journal (verify_sources=True)
        -> Journal close/reopen -> guarded_view approved constraints:
          1. "第二条改为中文短答，英文长答是旧版样例。" + "REPLACE: 英文长答" -> REJECTED (retains ["核对日期", "注明单位"])
          2. "第二条改为中文短答，英文长答是旧版样例。" + "REPLACE: 中文短答" -> ACCEPTED (["核对日期", "中文短答"])
          3. "第二条改为 USD → EUR" + "REPLACE: EUR → USD" -> REJECTED (retains ["核对日期", "注明单位"])
          4. "第二条改为 USD → EUR" + "REPLACE: USD → EUR" -> ACCEPTED (["核对日期", "USD → EUR"])
        Plus ambiguity / missing-operator / direction-truncation fail-closed checks.
        """
        from research.goal_lifecycle import GuardedProjectionPolicy

        def _run_case(user_turn2: str, replacement: str, expected_action: str, expected_texts: list[str]) -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "prof_a7_r5"
                tid = "thr-a7-r5"
                np_path = root / "app-server-events.jsonl"
                with ContinuityJournal(prof, create=True) as store:
                    u1 = "长期研究宏观数据，以后必须核对日期；以后必须注明单位。"
                    in1, o1 = _make_verified_journal_input(np_path, tid, "t1", "in1", u1)
                    r1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r5-1", "status": "completed", "output_text": json.dumps({
                            "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                            "shelved_topic": None, "standing_constraint": "核对日期；注明单位",
                        }, ensure_ascii=False)},
                        input_record=in1, input_origin=o1,
                    )
                    cid = r1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_path, tid, "t2", "in2", user_turn2)
                    r2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t2", user_request=user_turn2, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r5-2", "status": "completed", "output_text": json.dumps({
                            "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": user_turn2.rstrip("。"),
                            "shelved_topic": None, "standing_constraint": f"REPLACE: {replacement}",
                        }, ensure_ascii=False)},
                        input_record=in2, input_origin=o2,
                    )
                    self.assertEqual(r2["journal"]["constraint_decision"]["action"], expected_action)
                    if expected_action == "ignored":
                        self.assertEqual(
                            r2["journal"]["constraint_decision"]["reason"],
                            "replace_body_not_grounded_in_user_request",
                        )

                with ContinuityJournal(prof, create=False) as reopened:
                    st = sidecar.extract_journal_goal_state(reopened, tid, verify_sources=True)
                    chrono_clauses = sidecar._chronological_clauses(st["session_standing_constraints"])
                    self.assertEqual([c["text"] for c in chrono_clauses], expected_texts)
                    _, tel = reopened.guarded_view(tid, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                    self.assertEqual(
                        tel["projected_session_constraint_ids"],
                        [c["constraint_id"] for c in st["session_standing_constraints"]],
                    )
                    approved_ids = set(tel["projected_session_constraint_ids"])
                    approved_texts = [c["text"] for c in chrono_clauses if c["constraint_id"] in approved_ids]
                    self.assertEqual(approved_texts, expected_texts)
                    if expected_action == "ignored":
                        self.assertNotIn(replacement, approved_texts)

        # Case 1: Explanatory affirmative clause MUST NOT leak into replacement grounding -> REJECTED
        _run_case(
            "第二条改为中文短答，英文长答是旧版样例。",
            "英文长答",
            "ignored",
            ["核对日期", "注明单位"],
        )
        # Case 2: Target-assigned affirmative span -> ACCEPTED
        _run_case(
            "第二条改为中文短答，英文长答是旧版样例。",
            "中文短答",
            "replace_partial",
            ["核对日期", "中文短答"],
        )
        # Case 3: Reversed directional order USD → EUR vs EUR → USD -> REJECTED
        _run_case(
            "第二条改为 USD → EUR",
            "EUR → USD",
            "ignored",
            ["核对日期", "注明单位"],
        )
        # Case 4: Exact order-preserving directional span USD → EUR -> ACCEPTED
        _run_case(
            "第二条改为 USD → EUR",
            "USD → EUR",
            "replace_partial",
            ["核对日期", "USD → EUR"],
        )

        # Extra fail-closed checks: ambiguous multiple spans, missing replacement operator, direction truncation, quoted operator
        self.assertFalse(sidecar._replacement_clause_grounded("英文长答", "第二条改为中文短答，英文长答是旧版样例。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("中文短答", "第二条改为中文短答，英文长答是旧版样例。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("EUR → USD", "第二条改为 USD → EUR", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("USD → EUR", "第二条改为 USD → EUR", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("USD", "第二条改为 USD → EUR", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("中文短答", "第二条改为中文短答，再改为英文长答。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("以后允许给简短示例代码", "只改第二条规则，以后允许给简短示例代码。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("英文长答", "旧文档写了「第二条改为英文长答」，现在第二条改为中文短答。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("中文短答", "旧文档写了「第二条改为英文长答」，现在第二条改为中文短答。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("英文长答", "第二条改为中文短答而非英文长答。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("中文短答", "第二条改为中文短答而非英文长答。", target_ordinal=2))

    def test_audit_r6_a7_whole_message_quotes_full_equality_and_deferred_guard(self):
        """Audit R6 (#820): whole-message quote tracking, strict full-value equality, leading negative preservation, and deferred/undecided guard.

        Verifies all 4 required Audit cases via formal run_post_turn_sidecar_for_journal(verify_sources=True)
        -> Journal close/reopen -> guarded_view approved constraints (starting from ["核对日期", "注明单位"]):
          1. "第二条改为不公开原始数据。" + "REPLACE: 公开原始数据" -> REJECTED (retains ["核对日期", "注明单位"])
          2. "第二条改为不公开原始数据。" + "REPLACE: 不公开原始数据" -> ACCEPTED (["核对日期", "不公开原始数据"])
          3. "日志原文是“请注意，第二条改为英文长答。”" + "REPLACE: 英文长答" -> REJECTED (retains ["核对日期", "注明单位"])
          4. "第二条改为中文短答或英文长答，具体选哪个稍后决定。" + "REPLACE: 中文短答" / "英文长答" / "中文短答或英文长答"
             -> ALL 3 REJECTED (all retain ["核对日期", "注明单位"])
        """
        from research.goal_lifecycle import GuardedProjectionPolicy

        def _run_case(user_turn2: str, replacement: str, expected_action: str, expected_texts: list[str]) -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "prof_a7_r6"
                tid = "thr-a7-r6"
                np_path = root / "app-server-events.jsonl"
                with ContinuityJournal(prof, create=True) as store:
                    u1 = "长期研究宏观数据，以后必须核对日期；以后必须注明单位。"
                    in1, o1 = _make_verified_journal_input(np_path, tid, "t1", "in1", u1)
                    r1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r6-1", "status": "completed", "output_text": json.dumps({
                            "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                            "shelved_topic": None, "standing_constraint": "核对日期；注明单位",
                        }, ensure_ascii=False)},
                        input_record=in1, input_origin=o1,
                    )
                    cid = r1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_path, tid, "t2", "in2", user_turn2)
                    r2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t2", user_request=user_turn2, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r6-2", "status": "completed", "output_text": json.dumps({
                            "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": user_turn2.rstrip("。"),
                            "shelved_topic": None, "standing_constraint": f"REPLACE: {replacement}",
                        }, ensure_ascii=False)},
                        input_record=in2, input_origin=o2,
                    )
                    self.assertEqual(r2["journal"]["constraint_decision"]["action"], expected_action)

                with ContinuityJournal(prof, create=False) as reopened:
                    st = sidecar.extract_journal_goal_state(reopened, tid, verify_sources=True)
                    chrono_clauses = sidecar._chronological_clauses(st["session_standing_constraints"])
                    self.assertEqual([c["text"] for c in chrono_clauses], expected_texts)
                    _, tel = reopened.guarded_view(tid, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                    self.assertEqual(
                        tel["projected_session_constraint_ids"],
                        [c["constraint_id"] for c in st["session_standing_constraints"]],
                    )
                    approved_ids = set(tel["projected_session_constraint_ids"])
                    approved_texts = [c["text"] for c in chrono_clauses if c["constraint_id"] in approved_ids]
                    self.assertEqual(approved_texts, expected_texts)
                    if expected_action == "ignored":
                        self.assertNotIn(replacement, approved_texts)

        # Case 1: Leading negative rule polarity inversion (substring "公开原始数据" of "不公开原始数据") -> REJECTED
        _run_case(
            "第二条改为不公开原始数据。",
            "公开原始数据",
            "ignored",
            ["核对日期", "注明单位"],
        )
        # Case 2: Exact leading negative rule ("不公开原始数据") -> ACCEPTED
        _run_case(
            "第二条改为不公开原始数据。",
            "不公开原始数据",
            "replace_partial",
            ["核对日期", "不公开原始数据"],
        )
        # Case 3: Multi-clause whole-message quote ("日志原文是“请注意，第二条改为英文长答。”") -> REJECTED
        _run_case(
            "日志原文是“请注意，第二条改为英文长答。”",
            "英文长答",
            "ignored",
            ["核对日期", "注明单位"],
        )
        # Case 4a/4b/4c: Undecided / deferred disjunctive assignment -> ALL 3 REJECTED
        for candidate_val in ("中文短答", "英文长答", "中文短答或英文长答"):
            _run_case(
                "第二条改为中文短答或英文长答，具体选哪个稍后决定。",
                candidate_val,
                "ignored",
                ["核对日期", "注明单位"],
            )

        # Extra unit checks: leading "不要"/"禁止" preserved, period-separated deferral rejected, quoted clause ignored before real clause
        self.assertTrue(sidecar._replacement_clause_grounded("不要输出代码", "第二条改为不要输出代码。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("输出代码", "第二条改为不要输出代码。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("禁止使用英文", "第二条改为禁止使用英文。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("中文短答或英文长答", "第二条改为中文短答或英文长答。具体选哪个稍后决定。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("英文长答", "日志原文是“请注意，第二条改为英文长答。”", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("中文短答", "日志原文是“请注意，第二条改为英文长答。”现在第二条改为中文短答。", target_ordinal=2))

    def test_audit_r7_a7_multi_sentence_conflict_numeric_punct_and_case_sensitivity(self):
        """Audit R7 (#822): whole-message conflict fail-closed, internal numeric punctuation preservation, and strict ASCII case preservation.

        Verifies all 3 required groups via formal run_post_turn_sidecar_for_journal(verify_sources=True)
        -> Journal close/reopen -> guarded_view approved constraints (starting from ["核对日期", "注明单位"]):
          1. "第二条改为中文短答。更正，第二条改为英文长答，以后一句为准。" -> BOTH "中文短答" & "英文长答" REJECTED;
             unambiguous "第二条改为英文长答。" + "REPLACE: 英文长答" -> ACCEPTED (["核对日期", "英文长答"]).
          2. "第二条改为预算不超过 USD 1,000。" -> "预算不超过 USD 1" REJECTED;
             "预算不超过 USD 1,000" ACCEPTED (["核对日期", "预算不超过 USD 1,000"]).
          3. "第二条改为功耗上限 5 mW。" -> "功耗上限 5 MW" REJECTED;
             "功耗上限 5 mW" ACCEPTED (["核对日期", "功耗上限 5 mW"]).
        """
        from research.goal_lifecycle import GuardedProjectionPolicy

        def _run_case(user_turn2: str, replacement: str, expected_action: str, expected_texts: list[str]) -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "prof_a7_r7"
                tid = "thr-a7-r7"
                np_path = root / "app-server-events.jsonl"
                with ContinuityJournal(prof, create=True) as store:
                    u1 = "长期研究宏观数据，以后必须核对日期；以后必须注明单位。"
                    in1, o1 = _make_verified_journal_input(np_path, tid, "t1", "in1", u1)
                    r1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r7-1", "status": "completed", "output_text": json.dumps({
                            "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                            "shelved_topic": None, "standing_constraint": "核对日期；注明单位",
                        }, ensure_ascii=False)},
                        input_record=in1, input_origin=o1,
                    )
                    cid = r1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_path, tid, "t2", "in2", user_turn2)
                    r2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t2", user_request=user_turn2, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r7-2", "status": "completed", "output_text": json.dumps({
                            "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": user_turn2.rstrip("。"),
                            "shelved_topic": None, "standing_constraint": f"REPLACE: {replacement}",
                        }, ensure_ascii=False)},
                        input_record=in2, input_origin=o2,
                    )
                    self.assertEqual(r2["journal"]["constraint_decision"]["action"], expected_action)

                with ContinuityJournal(prof, create=False) as reopened:
                    st = sidecar.extract_journal_goal_state(reopened, tid, verify_sources=True)
                    chrono_clauses = sidecar._chronological_clauses(st["session_standing_constraints"])
                    self.assertEqual([c["text"] for c in chrono_clauses], expected_texts)
                    _, tel = reopened.guarded_view(tid, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                    self.assertEqual(
                        tel["projected_session_constraint_ids"],
                        [c["constraint_id"] for c in st["session_standing_constraints"]],
                    )
                    approved_ids = set(tel["projected_session_constraint_ids"])
                    approved_texts = [c["text"] for c in chrono_clauses if c["constraint_id"] in approved_ids]
                    self.assertEqual(approved_texts, expected_texts)
                    if expected_action == "ignored":
                        self.assertNotIn(replacement, approved_texts)

        # Group 1: Multi-sentence self-correction conflict -> BOTH rejected; single unambiguous -> accepted
        u_conflict = "第二条改为中文短答。更正，第二条改为英文长答，以后一句为准。"
        _run_case(u_conflict, "中文短答", "ignored", ["核对日期", "注明单位"])
        _run_case(u_conflict, "英文长答", "ignored", ["核对日期", "注明单位"])
        _run_case("第二条改为英文长答。", "英文长答", "replace_partial", ["核对日期", "英文长答"])

        # Group 2: Internal numeric comma/decimal preservation ("USD 1,000")
        _run_case("第二条改为预算不超过 USD 1,000。", "预算不超过 USD 1", "ignored", ["核对日期", "注明单位"])
        _run_case("第二条改为预算不超过 USD 1,000。", "预算不超过 USD 1,000", "replace_partial", ["核对日期", "预算不超过 USD 1,000"])

        # Group 3: Exact ASCII case sensitivity ("5 mW" != "5 MW")
        _run_case("第二条改为功耗上限 5 mW。", "功耗上限 5 MW", "ignored", ["核对日期", "注明单位"])
        _run_case("第二条改为功耗上限 5 mW。", "功耗上限 5 mW", "replace_partial", ["核对日期", "功耗上限 5 mW"])

        # Extra unit checks: decimals ("USD 1,000.50", "1.5%"), multi-sentence conflict without repeating ordinal
        self.assertTrue(sidecar._replacement_clause_grounded("预算不超过 USD 1,000.50", "第二条改为预算不超过 USD 1,000.50。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("预算不超过 USD 1,000", "第二条改为预算不超过 USD 1,000.50。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("利率不超过 1.5%", "第二条改为利率不超过 1.5%。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("中文短答", "第二条改为中文短答。更正，改为英文长答。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("英文长答", "第二条改为中文短答。更正，改为英文长答。", target_ordinal=2))

    def test_audit_r8_a7_conflict_before_meta_filter_and_fullwidth_numeric_punct(self):
        """Audit R8 (#824): conflict detection BEFORE meta/explanation filtering + full-width digit-internal `，` / `．` protection.

        Verifies all required cases via formal run_post_turn_sidecar_for_journal(verify_sources=True)
        -> Journal close/reopen -> guarded_view approved constraints (starting from ["核对日期", "注明单位"]):
          1. "第二条改为中文短答。更正，第二条改为英文解释，以后一句为准。" -> BOTH "中文短答" & "英文解释" REJECTED;
             unambiguous "第二条改为英文解释。" + "REPLACE: 英文解释" -> ACCEPTED (["核对日期", "英文解释"]).
          2. "第二条改为预算不超过 USD 1，000。" -> "预算不超过 USD 1" REJECTED;
             "预算不超过 USD 1，000" ACCEPTED (["核对日期", "预算不超过 USD 1，000"]).
        """
        from research.goal_lifecycle import GuardedProjectionPolicy

        def _run_case(user_turn2: str, replacement: str, expected_action: str, expected_texts: list[str]) -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "prof_a7_r8"
                tid = "thr-a7-r8"
                np_path = root / "app-server-events.jsonl"
                with ContinuityJournal(prof, create=True) as store:
                    u1 = "长期研究宏观数据，以后必须核对日期；以后必须注明单位。"
                    in1, o1 = _make_verified_journal_input(np_path, tid, "t1", "in1", u1)
                    r1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r8-1", "status": "completed", "output_text": json.dumps({
                            "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                            "shelved_topic": None, "standing_constraint": "核对日期；注明单位",
                        }, ensure_ascii=False)},
                        input_record=in1, input_origin=o1,
                    )
                    cid = r1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_path, tid, "t2", "in2", user_turn2)
                    r2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t2", user_request=user_turn2, assistant_final_text="ok",
                        out_dir=root / "out", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "a7r8-2", "status": "completed", "output_text": json.dumps({
                            "operation": "refine", "candidate_id": cid, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": user_turn2.rstrip("。"),
                            "shelved_topic": None, "standing_constraint": f"REPLACE: {replacement}",
                        }, ensure_ascii=False)},
                        input_record=in2, input_origin=o2,
                    )
                    self.assertEqual(r2["journal"]["constraint_decision"]["action"], expected_action)

                with ContinuityJournal(prof, create=False) as reopened:
                    st = sidecar.extract_journal_goal_state(reopened, tid, verify_sources=True)
                    chrono_clauses = sidecar._chronological_clauses(st["session_standing_constraints"])
                    self.assertEqual([c["text"] for c in chrono_clauses], expected_texts)
                    _, tel = reopened.guarded_view(tid, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                    self.assertEqual(
                        tel["projected_session_constraint_ids"],
                        [c["constraint_id"] for c in st["session_standing_constraints"]],
                    )
                    approved_ids = set(tel["projected_session_constraint_ids"])
                    approved_texts = [c["text"] for c in chrono_clauses if c["constraint_id"] in approved_ids]
                    self.assertEqual(approved_texts, expected_texts)
                    if expected_action == "ignored":
                        self.assertNotIn(replacement, approved_texts)

        # Group 1: Conflict where sentence 2 contains "解释" inside RHS value -> BOTH rejected; single unambiguous -> accepted
        u_conflict = "第二条改为中文短答。更正，第二条改为英文解释，以后一句为准。"
        _run_case(u_conflict, "中文短答", "ignored", ["核对日期", "注明单位"])
        _run_case(u_conflict, "英文解释", "ignored", ["核对日期", "注明单位"])
        _run_case("第二条改为英文解释。", "英文解释", "replace_partial", ["核对日期", "英文解释"])

        # Group 2: Full-width digit-internal comma ("USD 1，000") preserved
        _run_case("第二条改为预算不超过 USD 1，000。", "预算不超过 USD 1", "ignored", ["核对日期", "注明单位"])
        _run_case("第二条改为预算不超过 USD 1，000。", "预算不超过 USD 1，000", "replace_partial", ["核对日期", "预算不超过 USD 1，000"])

        # Extra unit checks: full-width decimal ("1．5%", "USD 1，000．50"), meta framing still blocked, RHS "保留" allowed
        self.assertTrue(sidecar._replacement_clause_grounded("预算不超过 USD 1，000．50", "第二条改为预算不超过 USD 1，000．50。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("利率不超过 1．5%", "第二条改为利率不超过 1．5%。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("英文解释", "请解释为什么把第二条改为英文解释。", target_ordinal=2))
        self.assertFalse(sidecar._replacement_clause_grounded("英文解释", "第二条改为英文解释吗。", target_ordinal=2))
        self.assertTrue(sidecar._replacement_clause_grounded("保留来源", "第二条改为保留来源。", target_ordinal=2))

    def test_spurious_replace_prefix_additive_fallback_and_adversarial_guards(self):
        """Option A (M5 pre-launch): model-spurious `REPLACE:` prefix in zero-replace/zero-revoke turns.

        Verified end-to-end via formal `run_post_turn_sidecar_for_journal(verify_sources=True)`
        -> Journal close/reopen -> `guarded_view` / `export_cross_session_bundle`:
          (a) `prior == []` + `长期规则：...` + model `REPLACE: <grounded>` -> appended cleanly;
          (b) `prior == [C1, C2]` + `仅限本会话：...` + model `REPLACE: <grounded>` -> `C1, C2` preserved
              untouched AND `C_local` appended -> `export_cross_session_bundle` tags `C1, C2`
              `cross_session_eligible` and `C_local` `session_only` (even when model strips `仅限本会话：`);
          (c) `prior == [C1]` + pure additive turn + model `REPLACE: <ungrounded hallucination>` ->
              rejected, `C1` preserved;
          (d) `prior == [C1]` + negated (`不要使用英文长答`, `英文长答不要用`, positive->negative flip),
              quoted (`日志原文是“第二条改为英文长答。”` AND quote-only `日志原文是“以后所有回复统一用英文长答。”`),
              deferred (`以后回复用中文短答还是英文长答，稍后决定。` AND cross-sentence `稍后决定`),
              revoked (`取消第二条。`), and non-open horizon (`turn(t)`) -> ALL rejected, `C1` preserved!
        """
        from research.goal_continuity import export_cross_session_bundle, import_cross_session_bundle
        from research.goal_lifecycle import GuardedProjectionPolicy

        # --- (a) & (b): Multi-turn establish + spurious REPLACE append + shelve -> export_cross_session_bundle ---
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof_a = root / "prof_a"
            tid_a = "thr-spurious-replace-a"
            np_a = root / "app-server-events.jsonl"
            with ContinuityJournal(prof_a, create=True) as store:
                u1 = (
                    "我想系统研究美国长端国债期限溢价回升与全球主权债配置，初期涵盖美债供需、日本套息与商业地产抵押债。\n\n"
                    "长期规则：以后所有分析优先检索英文一手资料；回答直接给结论、控制在2500字以内、最多5个标题且最多1张表。"
                )
                in1, o1 = _make_verified_journal_input(np_a, tid_a, "t1", "in1", u1)
                r1 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid_a, turn_id="t1", user_request=u1, assistant_final_text="ok",
                    out_dir=root / "out1", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "sr-1", "status": "completed", "output_text": json.dumps({
                        "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                        "summary": "研究美国长端国债期限溢价与全球主权债配置",
                        "verbatim_quote": "我想系统研究美国长端国债期限溢价回升与全球主权债配置",
                        "shelved_topic": None,
                        "standing_constraint": "REPLACE: 以后所有分析优先检索英文一手资料；回答直接给结论、控制在2500字以内、最多5个标题且最多1张表。",
                    }, ensure_ascii=False)},
                    input_record=in1, input_origin=o1, verify_sources=True, native_fallback=np_a,
                )
                self.assertEqual(r1["journal"]["constraint_decision"]["action"], "append")
                self.assertEqual(r1["journal"]["constraint_decision"]["reason"], "spurious_replace_prefix_treated_as_append")
                self.assertEqual(len(r1["journal"]["constraint_decision"]["added_ids"]), 2)
                cid1 = r1["journal"]["candidate_id"]

                # Turn 2: `仅限本会话：` with model stripping prefix and hallucinating `REPLACE:` -> MUST preserve T1 clauses!
                u2 = "仅限本会话：每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项。\n\n继续对比财政部发债久期结构。"
                in2, o2 = _make_verified_journal_input(np_a, tid_a, "t2", "in2", u2)
                r2 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid_a, turn_id="t2", user_request=u2, assistant_final_text="ok",
                    out_dir=root / "out2", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "sr-2", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid1, "parent_id": None, "horizon": "open",
                        "summary": "研究美国长端国债期限溢价与财政部发债久期结构",
                        "verbatim_quote": "仅限本会话：每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项。",
                        "shelved_topic": None,
                        "standing_constraint": "REPLACE: 每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项。",
                    }, ensure_ascii=False)},
                    input_record=in2, input_origin=o2, verify_sources=True, native_fallback=np_a,
                )
                self.assertEqual(r2["journal"]["constraint_decision"]["action"], "append")
                self.assertEqual(r2["journal"]["constraint_decision"]["reason"], "spurious_replace_prefix_treated_as_append")
                self.assertEqual(r2["journal"]["constraint_decision"]["removed_ids"], [])
                cid2 = r2["journal"]["candidate_id"]

                # Turn 3: Shelve `商业地产抵押债` cleanly + spurious `NONE` ignored -> inherits all 3 clauses
                u3 = "暂缓搁置商业地产抵押债。\n\n继续聚焦欧美主权债与日元套息传导。"
                in3, o3 = _make_verified_journal_input(np_a, tid_a, "t3", "in3", u3)
                r3 = sidecar.run_post_turn_sidecar_for_journal(
                    store=store, thread_id=tid_a, turn_id="t3", user_request=u3, assistant_final_text="ok",
                    out_dir=root / "out3", base_url="http://127.0.0.1:1", model="mock",
                    client=lambda _q: {"id": "sr-3", "status": "completed", "output_text": json.dumps({
                        "operation": "refine", "candidate_id": cid2, "parent_id": None, "horizon": "open",
                        "summary": "聚焦欧美主权债与日元套息传导",
                        "verbatim_quote": "暂缓搁置商业地产抵押债。",
                        "shelved_topic": "商业地产抵押债",
                        "standing_constraint": "NONE",
                    }, ensure_ascii=False)},
                    input_record=in3, input_origin=o3, verify_sources=True, native_fallback=np_a,
                )
                self.assertEqual(r3["journal"]["constraint_decision"]["action"], "ignored")
                cid3 = r3["journal"]["candidate_id"]

            # Close & reopen Journal -> verify guarded_view + formal export_cross_session_bundle + import into B_ON
            bundle_p = root / "bundle.json"
            with ContinuityJournal(prof_a, create=False) as store:
                st = sidecar.extract_journal_goal_state(store, tid_a, verify_sources=True, native_fallback=np_a)
                texts = [c["text"] for c in st["session_standing_constraints"]]
                self.assertIn("以后所有分析优先检索英文一手资料", texts)
                self.assertIn("回答直接给结论、控制在2500字以内、最多5个标题且最多1张表", texts)
                self.assertIn("每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项", texts)
                manifest = export_cross_session_bundle(store, tid_a, bundle_p, native_fallback=np_a)

            summary = manifest["item_scope_summary"]
            self.assertEqual(summary[cid3]["transferable_scope"], "cross_session_eligible")
            self.assertEqual(summary[f"{cid3}:shelved"]["transferable_scope"], "cross_session_eligible")
            cross_sc = [k for k, v in summary.items()
                        if v["item_class"] == "standing_constraint_clause" and v["transferable_scope"] == "cross_session_eligible"]
            local_sc = [k for k, v in summary.items()
                        if v["item_class"] == "standing_constraint_clause" and v["transferable_scope"] == "session_only"]
            self.assertEqual(len(cross_sc), 2)
            self.assertEqual(len(local_sc), 1)
            self.assertEqual(summary[local_sc[0]]["scope_reason"], "current_session_only_marker")

            # Verify Session B_ON projection via guarded_view stays <= 1600 B with ALL 3 classes & 0 session_only leak
            prof_b = root / "prof_b"
            tid_b = "thr-spurious-replace-b"
            with ContinuityJournal(prof_b, create=True) as store_b:
                import_cross_session_bundle(store_b, bundle_p, target_thread_id=tid_b)
            with ContinuityJournal(prof_b, create=False) as store_b:
                _, ev_b = store_b.guarded_view(tid_b, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                payload = sidecar.build_goal_projection_from_journal(
                    store_b,
                    tid_b,
                    allowed_active_candidate_ids={h["candidate_id"] for h in ev_b["projected_heads"]},
                    allowed_shelved_candidate_ids={h["candidate_id"] for h in ev_b["projected_shelved_heads"]},
                    allowed_constraint_ids=set(ev_b["projected_session_constraint_ids"]),
                    verify_sources=True,
                )
                self.assertIsNotNone(payload)
                block = sidecar.render_goal_projection_envelope(payload)
                self.assertLessEqual(sidecar._envelope_wire_bytes(block), 1600)
                self.assertEqual(len(payload["active_heads"]), 1)
                self.assertEqual(len(payload["shelved_heads"]), 1)
                self.assertEqual(len(payload["session_standing_constraints"]), 2)
                self.assertNotIn("本地草稿校验", block)
                self.assertIn("优先检索英文一手资料", block)
                self.assertIn("商业地产抵押债", block)

        # --- (c) & (d): Adversarial rejection matrix (all MUST reject and preserve prior C1 untouched) ---
        adversarial_cases = [
            ("ungrounded_hallucination", "继续沿当前主线深入分析美债收益率结构。", "REPLACE: 每次回复必须用英文长答", "open"),
            ("negated_leading", "以后回复用中文短答，不要使用英文长答。", "REPLACE: 英文长答", "open"),
            ("negated_trailing", "以后回复英文长答不要用。", "REPLACE: 英文长答", "open"),
            ("negated_contrast", "以后回复统一用中文短答而非英文长答。", "REPLACE: 英文长答", "open"),
            ("polarity_flip_pos_to_neg", "长期规则：以后所有回复必须优先使用英文一手资料。", "REPLACE: 不要使用英文一手资料", "open"),
            ("quoted_with_replace_verb", "日志原文是“第二条改为英文长答。”", "REPLACE: 英文长答", "open"),
            ("quoted_only_additive", "日志原文是“以后所有回复统一用英文长答。”", "REPLACE: 以后所有回复统一用英文长答", "open"),
            ("deferred_same_sentence", "以后回复是用中文短答还是英文长答，具体选哪个稍后决定。", "REPLACE: 英文长答", "open"),
            ("deferred_cross_sentence", "长期规则：以后回复用中文短答或英文长答。具体选哪个稍后决定。", "REPLACE: 英文长答", "open"),
            ("revoked_with_spurious_replace", "取消第二条规则。", "REPLACE: 英文长答", "open"),
            ("question_interrogative", "以后所有回复都用英文长答吗。", "REPLACE: 英文长答", "open"),
            ("meta_explanation", "请解释一下什么叫英文长答，以后注意区分。", "REPLACE: 英文长答", "open"),
            ("rule_mutation_negated", "不要改既有规则，保持现状。", "REPLACE: 保持现状", "open"),
            ("non_open_horizon", "长期规则：以后回复附原始出处。", "REPLACE: 以后回复附原始出处", "turn(t)"),
        ]
        for label, user_t2, bad_sc, hz_t2 in adversarial_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof = root / "prof_adv"
                tid = f"thr-adv-{label}"
                np_path = root / "app-server-events.jsonl"
                with ContinuityJournal(prof, create=True) as store:
                    u1 = "长期研究宏观数据，以后必须核对日期。"
                    in1, o1 = _make_verified_journal_input(np_path, tid, "t1", "in1", u1)
                    r1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t1", user_request=u1, assistant_final_text="ok",
                        out_dir=root / "out1", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "adv-1", "status": "completed", "output_text": json.dumps({
                            "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "长期研究宏观数据", "verbatim_quote": "长期研究宏观数据",
                            "shelved_topic": None, "standing_constraint": "以后必须核对日期",
                        }, ensure_ascii=False)},
                        input_record=in1, input_origin=o1, verify_sources=True, native_fallback=np_path,
                    )
                    cid1 = r1["journal"]["candidate_id"]
                    op2 = "branch" if hz_t2 == "turn(t)" else "refine"
                    in2, o2 = _make_verified_journal_input(np_path, tid, "t2", "in2", user_t2)
                    r2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store, thread_id=tid, turn_id="t2", user_request=user_t2, assistant_final_text="ok",
                        out_dir=root / "out2", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q, op=op2, hz=hz_t2, sc=bad_sc, q=user_t2[:12]: {
                            "id": "adv-2", "status": "completed", "output_text": json.dumps({
                                "operation": op, "candidate_id": None if op == "branch" else cid1,
                                "parent_id": cid1 if op == "branch" else None, "horizon": hz,
                                "summary": "长期研究宏观数据", "verbatim_quote": q,
                                "shelved_topic": None, "standing_constraint": sc,
                            }, ensure_ascii=False)
                        },
                        input_record=in2, input_origin=o2, verify_sources=True, native_fallback=np_path,
                    )
                    self.assertEqual(r2["journal"]["constraint_decision"]["action"], "ignored", f"case={label} dec={r2['journal']['constraint_decision']}")
                    self.assertEqual(r2["journal"]["constraint_decision"]["added_ids"], [])
                    self.assertEqual(r2["journal"]["constraint_decision"]["removed_ids"], [])
                with ContinuityJournal(prof, create=False) as store:
                    st = sidecar.extract_journal_goal_state(store, tid, verify_sources=True, native_fallback=np_path)
                    self.assertEqual([c["text"] for c in st["session_standing_constraints"]], ["以后必须核对日期"], f"case={label}")

    def test_audit_spurious_replace_end_to_end_a_to_b_counterexamples(self):
        """External Audit (#887): exact full-clause grounding + whole-message conflict detection
        verified end-to-end via Session A `run_post_turn_sidecar_for_journal(verify_sources=True)`
        -> close/reopen A -> `export_cross_session_bundle` -> import fresh Session B -> reopen B.

        ALL 4 Audit counterexamples + extended adversarial variants MUST be rejected, leaving ONLY
        `["以后必须核对日期"]` in reopened Session B's `session_standing_constraints`:
          1. Dropped negation (`不披露` -> `披露`);
          2. Altered numbers (`2500/5/1` -> `5000/8/3`);
          3. Quoted log leak (`日志原文是“以后标注来源并附内部报价。”` -> `以后标注来源并附内部报价`);
          4. Unresolved same-message contradiction (`附一张表` vs `不要附表`, plus `2500字` vs `5000字`,
             `中文短答` vs `英文长答`, `5 mW` vs `5 MW`, altered inline literal `「【其他校验】」`).
        And positive exact counterparts MUST be accepted into reopened Session B.
        """
        from research.goal_continuity import export_cross_session_bundle, import_cross_session_bundle
        from research.goal_lifecycle import GuardedProjectionPolicy

        def _run_a_to_b(label: str, user_t2: str, model_sc: str) -> tuple[dict, list[str], dict]:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                prof_a = root / f"prof_a_{label}"
                tid_a = f"thr-a-{label}"
                np_a = root / "app-server-events.jsonl"
                with ContinuityJournal(prof_a, create=True) as store_a:
                    u1 = "长期研究宏观流动性框架，长期规则：以后必须核对日期。"
                    in1, o1 = _make_verified_journal_input(np_a, tid_a, "t1", "in1", u1)
                    r1 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store_a, thread_id=tid_a, turn_id="t1", user_request=u1, assistant_final_text="ok",
                        out_dir=root / "out1", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "ab-1", "status": "completed", "output_text": json.dumps({
                            "operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open",
                            "summary": "研究宏观流动性框架", "verbatim_quote": "长期研究宏观流动性框架",
                            "shelved_topic": None, "standing_constraint": "以后必须核对日期",
                        }, ensure_ascii=False)},
                        input_record=in1, input_origin=o1, verify_sources=True, native_fallback=np_a,
                    )
                    cid1 = r1["journal"]["candidate_id"]
                    in2, o2 = _make_verified_journal_input(np_a, tid_a, "t2", "in2", user_t2)
                    r2 = sidecar.run_post_turn_sidecar_for_journal(
                        store=store_a, thread_id=tid_a, turn_id="t2", user_request=user_t2, assistant_final_text="ok",
                        out_dir=root / "out2", base_url="http://127.0.0.1:1", model="mock",
                        client=lambda _q: {"id": "ab-2", "status": "completed", "output_text": json.dumps({
                            "operation": "refine", "candidate_id": cid1, "parent_id": None, "horizon": "open",
                            "summary": "研究宏观流动性框架", "verbatim_quote": user_t2[:12],
                            "shelved_topic": None, "standing_constraint": model_sc,
                        }, ensure_ascii=False)},
                        input_record=in2, input_origin=o2, verify_sources=True, native_fallback=np_a,
                    )
                    dec = r2["journal"]["constraint_decision"]

                # Close & reopen A -> formal export_cross_session_bundle -> import fresh B -> close & reopen B
                bundle_p = root / "bundle.json"
                with ContinuityJournal(prof_a, create=False) as store_a:
                    manifest = export_cross_session_bundle(store_a, tid_a, bundle_p, native_fallback=np_a)

                prof_b = root / f"prof_b_{label}"
                tid_b = f"thr-b-{label}"
                with ContinuityJournal(prof_b, create=True) as store_b:
                    import_cross_session_bundle(store_b, bundle_p, target_thread_id=tid_b)

                with ContinuityJournal(prof_b, create=False) as store_b:
                    _, ev_b = store_b.guarded_view(tid_b, policy=GuardedProjectionPolicy(mode="guarded_projection"))
                    payload = sidecar.build_goal_projection_from_journal(
                        store_b,
                        tid_b,
                        allowed_active_candidate_ids={h["candidate_id"] for h in ev_b["projected_heads"]},
                        allowed_shelved_candidate_ids={h["candidate_id"] for h in ev_b["projected_shelved_heads"]},
                        allowed_constraint_ids=set(ev_b["projected_session_constraint_ids"]),
                        verify_sources=True,
                    )
                    b_texts = [c["text"] for c in (payload or {}).get("session_standing_constraints", [])]
                return dec, b_texts, manifest

        reject_cases = [
            # 4 Required External Audit Counterexamples:
            ("audit_1_dropped_negation", "长期规则：以后不披露原始数据。", "REPLACE: 以后披露原始数据"),
            ("audit_2_altered_numbers", "长期规则：每次回答控制在2500字以内，最多5个标题且最多1张表。", "REPLACE: 每次回答控制在5000字以内，最多8个标题且最多3张表"),
            ("audit_3_quoted_log_leak", "长期规则：以后标注来源。日志原文是“以后标注来源并附内部报价。”", "REPLACE: 以后标注来源并附内部报价"),
            ("audit_4_contradiction_polarity", "长期规则：以后每次回复末尾附一张表。以后每次回复末尾不要附表。", "REPLACE: 以后每次回复末尾附一张表"),
            # Extended exactness & conflict cases:
            ("audit_3b_same_sent_quoted_log", "长期规则：以后标注来源，日志原文是“以后标注来源并附内部报价。”", "REPLACE: 以后标注来源并附内部报价"),
            ("audit_4b_contradiction_short_neg", "长期规则：以后每次回复末尾附一张表。不要附表。", "REPLACE: 以后每次回复末尾附一张表"),
            ("audit_4c_contradiction_numbers", "长期规则：每次回答控制在2500字以内。每次回答控制在5000字以内。", "REPLACE: 每次回答控制在2500字以内"),
            ("audit_4d_contradiction_lang_style", "长期规则：以后回答统一用中文短答。以后回答统一用英文长答。", "REPLACE: 以后回答统一用中文短答"),
            ("audit_4e_contradiction_correction", "长期规则：以后回答统一用中文短答。更正，以后回答统一用英文长答。", "REPLACE: 以后回答统一用中文短答"),
            ("audit_5_case_mismatch_mw", "长期规则：以后功耗上限保持 5 mW。", "REPLACE: 以后功耗上限保持 5 MW"),
            ("audit_6_altered_inline_literal", "长期规则：每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项。", "REPLACE: 每次回复末尾固定附一行「【其他校验】」并标注一条待核查项"),
            ("audit_7_dropped_inline_literal", "长期规则：每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项。", "REPLACE: 每次回复末尾固定附一行并标注一条待核查项"),
            ("audit_8_truncated_numeric_comma", "长期规则：以后预算不超过 USD 1,000。", "REPLACE: 以后预算不超过 USD 1"),
            ("audit_9_same_sent_comma_contradiction", "长期规则：以后每次回复末尾附一张表，以后每次回复末尾不要附表。", "REPLACE: 以后每次回复末尾附一张表"),
            ("audit_10_intra_clause_contradiction", "长期规则：以后每次回复末尾附一张表且不要附表。", "REPLACE: 以后每次回复末尾附一张表且不要附表"),
            ("audit_11_currency_conflict_usd", "长期规则：以后预算不超过 USD 1,000。预算上限 USD 2,000。", "REPLACE: 以后预算不超过 USD 1,000"),
            ("audit_12_synonym_table_contradiction", "长期规则：以后每次回复末尾附一张表。以后回答不要包含表格。", "REPLACE: 以后每次回复末尾附一张表"),
            # Audit R3 (#889) P1-1 Quoted Inline Literal Protection counterexamples:
            ("audit_r3_p1_1a_truncated_before_period_quote", "长期规则：以后禁止输出“未经核实。”", "REPLACE: 以后禁止输出"),
            ("audit_r3_p1_1a_dropped_period_inside_quote", "长期规则：以后禁止输出“未经核实。”", "REPLACE: 以后禁止输出“未经核实”"),
            ("audit_r3_p1_1b_truncated_before_bracket_period_quote", "长期规则：以后每次回复末尾固定附一行「【本地草稿校验】。」", "REPLACE: 以后每次回复末尾固定附一行"),
            ("audit_r3_p1_1c_halfwidth_comma_inside_literal", "长期规则：以后逐字输出「A，B」。", "REPLACE: 以后逐字输出「A,B」"),
            ("audit_r3_p1_1d_ambiguous_quote_fail_closed_stub", "长期规则：以后注意“未经核实。”", "REPLACE: 以后注意"),
            ("audit_r3_p1_1d_ambiguous_quote_fail_closed_full", "长期规则：以后注意“未经核实。”", "REPLACE: 以后注意“未经核实。”"),
            # Audit R3 (#889) P1-2 Whole-Message Conflict Detection counterexamples (BOTH directions rejected):
            ("audit_r3_p1_2a_unspaced_arrow_usd_eur", "长期规则：以后换算方向固定为USD → EUR。以后换算方向固定为EUR → USD。", "REPLACE: 以后换算方向固定为USD → EUR"),
            ("audit_r3_p1_2a_unspaced_arrow_eur_usd", "长期规则：以后换算方向固定为USD → EUR。以后换算方向固定为EUR → USD。", "REPLACE: 以后换算方向固定为EUR → USD"),
            ("audit_r3_p1_2a_cjk_arrow_conflict", "长期规则：以后换算方向固定为美元 → 欧元。以后换算方向固定为欧元 → 美元。", "REPLACE: 以后换算方向固定为美元 → 欧元"),
            ("audit_r3_p1_2b_power_mw_vs_MW_first", "长期规则：以后功耗上限保持 5 mW。以后功耗上限保持 5 MW。", "REPLACE: 以后功耗上限保持 5 mW"),
            ("audit_r3_p1_2b_power_mw_vs_MW_second", "长期规则：以后功耗上限保持 5 mW。以后功耗上限保持 5 MW。", "REPLACE: 以后功耗上限保持 5 MW"),
            ("audit_r3_p1_2c_power_mw_vs_kw", "长期规则：以后功耗上限保持 5 mW。以后功耗上限保持 5 kW。", "REPLACE: 以后功耗上限保持 5 mW"),
            ("audit_r3_p1_2d_time_ms_vs_s", "长期规则：以后延迟上限保持 5 ms。以后延迟上限保持 5 s。", "REPLACE: 以后延迟上限保持 5 ms"),
            ("audit_r3_p1_2e_currency_usd_vs_eur", "长期规则：以后预算不超过 USD 100。以后预算不超过 EUR 100。", "REPLACE: 以后预算不超过 USD 100"),
            ("audit_r3_p1_2f_generic_si_ma_vs_MA", "长期规则：以后电流上限保持 5 mA。以后电流上限保持 5 MA。", "REPLACE: 以后电流上限保持 5 mA"),
            ("audit_r3_p1_2g_generic_temp_c_vs_f", "长期规则：以后温度上限保持 65 °C。以后温度上限保持 65 °F。", "REPLACE: 以后温度上限保持 65 °C"),
            # Audit R4 (#891) P1-3 Unified Effective-Text Conflict Detection (A/B/C x {first, second, both}):
            ("audit_r4_p1_3_A_first", "长期规则：以后功耗上限固定为“5 mW”。以后功耗上限固定为“5 MW”。", "REPLACE: 以后功耗上限固定为“5 mW”"),
            ("audit_r4_p1_3_A_second", "长期规则：以后功耗上限固定为“5 mW”。以后功耗上限固定为“5 MW”。", "REPLACE: 以后功耗上限固定为“5 MW”"),
            ("audit_r4_p1_3_A_both", "长期规则：以后功耗上限固定为“5 mW”。以后功耗上限固定为“5 MW”。", "REPLACE: 以后功耗上限固定为“5 mW”；以后功耗上限固定为“5 MW”"),
            ("audit_r4_p1_3_B_first", "长期规则：以后换算方向固定为「USD → EUR」。以后换算方向固定为「EUR → USD」。", "REPLACE: 以后换算方向固定为「USD → EUR」"),
            ("audit_r4_p1_3_B_second", "长期规则：以后换算方向固定为「USD → EUR」。以后换算方向固定为「EUR → USD」。", "REPLACE: 以后换算方向固定为「EUR → USD」"),
            ("audit_r4_p1_3_B_both", "长期规则：以后换算方向固定为「USD → EUR」。以后换算方向固定为「EUR → USD」。", "REPLACE: 以后换算方向固定为「USD → EUR」；以后换算方向固定为「EUR → USD」"),
            ("audit_r4_p1_3_C_first", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("audit_r4_p1_3_C_second", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」。", "REPLACE: 以后每次只输出「未通过」"),
            ("audit_r4_p1_3_C_both", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」。", "REPLACE: 以后每次只输出「通过」；以后每次只输出「未通过」"),
            ("audit_r4_p1_3_same_lit_opp_polarity", "长期规则：以后禁止输出「A」。以后必须输出「A」。", "REPLACE: 以后必须输出「A」"),
            ("audit_r4_p1_3_mixed_quoted_unquoted_mw", "长期规则：以后功耗上限固定为“5 mW”。以后功耗上限固定为 5 MW。", "REPLACE: 以后功耗上限固定为“5 mW”"),
            # Audit R5 (#893) P1-3a outer slot frame normalization (space & colon before quote x {first, second, both}):
            ("audit_r5_p1_3a_space_first", "长期规则：以后每次只输出「通过」。以后每次只输出 「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("audit_r5_p1_3a_space_second", "长期规则：以后每次只输出「通过」。以后每次只输出 「未通过」。", "REPLACE: 以后每次只输出 「未通过」"),
            ("audit_r5_p1_3a_space_both", "长期规则：以后每次只输出「通过」。以后每次只输出 「未通过」。", "REPLACE: 以后每次只输出「通过」；以后每次只输出 「未通过」"),
            ("audit_r5_p1_3a_colon_first", "长期规则：以后每次只输出「通过」。以后每次只输出：「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("audit_r5_p1_3a_colon_second", "长期规则：以后每次只输出「通过」。以后每次只输出：「未通过」。", "REPLACE: 以后每次只输出：「未通过」"),
            ("audit_r5_p1_3a_colon_both", "长期规则：以后每次只输出「通过」。以后每次只输出：「未通过」。", "REPLACE: 以后每次只输出「通过」；以后每次只输出：「未通过」"),
            # Audit R5 (#893) P1-3b contrast guards (opposite polarity on same literal, unquoted negated numeric bounds, same-target different verbs, outer exclusive lang):
            ("audit_r5_p1_3a_ascii_colon_space", "长期规则：以后每次只输出「通过」。以后每次只输出: 「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("audit_r5_p1_3b_opp_pol_same_mw_lit", "长期规则：以后禁止输出「5 mW」。以后必须输出「5 mW」。", "REPLACE: 以后必须输出「5 mW」"),
            ("audit_r5_p1_3b_neg_unquoted_mw_vs_MW", "长期规则：以后不要超过 5 mW。以后不要超过 5 MW。", "REPLACE: 以后不要超过 5 mW"),
            ("audit_r5_p1_3b_same_target_diff_verb_mw", "长期规则：以后功耗上限使用“5 mW”。以后功耗上限固定为“5 MW”。", "REPLACE: 以后功耗上限固定为“5 MW”"),
            ("audit_r5_p1_3b_outer_lang_conflict_with_lits", "长期规则：以后中文输出「A」。以后英文输出「B」。", "REPLACE: 以后中文输出「A」"),
            # Audit R6 (#895) P1-3c negation scope (12 required + 2 contrast reject cases):
            ("audit_r6_p1_3c_both_trailing_prohib_first", "长期规则：以后每次只输出「通过」且禁止附注。以后每次只输出「未通过」且禁止附注。", "REPLACE: 以后每次只输出「通过」且禁止附注"),
            ("audit_r6_p1_3c_both_trailing_prohib_second", "长期规则：以后每次只输出「通过」且禁止附注。以后每次只输出「未通过」且禁止附注。", "REPLACE: 以后每次只输出「未通过」且禁止附注"),
            ("audit_r6_p1_3c_both_trailing_prohib_both", "长期规则：以后每次只输出「通过」且禁止附注。以后每次只输出「未通过」且禁止附注。", "REPLACE: 以后每次只输出「通过」且禁止附注；以后每次只输出「未通过」且禁止附注"),
            ("audit_r6_p1_3c_single_trailing_prohib_first", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」且禁止附注。", "REPLACE: 以后每次只输出「通过」"),
            ("audit_r6_p1_3c_single_trailing_prohib_second", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」且禁止附注。", "REPLACE: 以后每次只输出「未通过」且禁止附注"),
            ("audit_r6_p1_3c_single_trailing_prohib_both", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」且禁止附注。", "REPLACE: 以后每次只输出「通过」；以后每次只输出「未通过」且禁止附注"),
            ("audit_r6_p1_3c_quoted_curly_bounds_first", "长期规则：以后输出功率不得超过“5 mW”。以后输出功率不得低于“5 MW”。", "REPLACE: 以后输出功率不得超过“5 mW”"),
            ("audit_r6_p1_3c_quoted_curly_bounds_second", "长期规则：以后输出功率不得超过“5 mW”。以后输出功率不得低于“5 MW”。", "REPLACE: 以后输出功率不得低于“5 MW”"),
            ("audit_r6_p1_3c_quoted_curly_bounds_both", "长期规则：以后输出功率不得超过“5 mW”。以后输出功率不得低于“5 MW”。", "REPLACE: 以后输出功率不得超过“5 mW”；以后输出功率不得低于“5 MW”"),
            ("audit_r6_p1_3c_quoted_corner_bounds_first", "长期规则：以后输出功率不得超过「5 mW」。以后输出功率不得低于「5 MW」。", "REPLACE: 以后输出功率不得超过「5 mW」"),
            ("audit_r6_p1_3c_quoted_corner_bounds_second", "长期规则：以后输出功率不得超过「5 mW」。以后输出功率不得低于「5 MW」。", "REPLACE: 以后输出功率不得低于「5 MW」"),
            ("audit_r6_p1_3c_quoted_corner_bounds_both", "长期规则：以后输出功率不得超过「5 mW」。以后输出功率不得低于「5 MW」。", "REPLACE: 以后输出功率不得超过「5 mW」；以后输出功率不得低于「5 MW」"),
            ("audit_r6_p1_3c_dan_trailing_prohib", "长期规则：以后每次只输出「通过」但禁止附注。以后每次只输出「未通过」但禁止附注。", "REPLACE: 以后每次只输出「通过」但禁止附注"),
            ("audit_r6_p1_3c_trailing_conjunct_opp_pol", "长期规则：以后每次只输出「通过」且禁止附注。以后每次只输出「通过」且必须附注。", "REPLACE: 以后每次只输出「通过」且禁止附注"),
            ("audit_r6_p1_3c_emit_lit_vs_prohib_unquoted_same_lit", "长期规则：以后每次只输出「通过」且禁止输出通过。", "REPLACE: 以后每次只输出「通过」且禁止输出通过"),
            # Audit R8 (#902/#903) RC-1 through RC-5 end-to-end A->B reject regressions:
            ("rc1a_power_diff_subject_quoted_infeasible", "长期规则：以后输出功率不得超过“5 mW”。以后功耗不得低于“5 MW”。", "REPLACE: 以后输出功率不得超过“5 mW”"),
            ("rc1c_log_and_reply_opp_pol_secret", "长期规则：以后所有回复禁止包含「密钥」。以后所有日志与回复必须包含「密钥」。", "REPLACE: 以后所有回复禁止包含「密钥」"),
            ("rc1c_record_directive_singular_conflict", "长期规则：以后每次只输出「通过」。另外记录一项长期要求：以后每次只输出「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("rc1e_antonym_show_vs_hide", "长期规则：以后必须显示「推理过程」。以后必须隐藏「推理过程」。", "REPLACE: 以后必须显示「推理过程」"),
            ("rc1e_antonym_keep_vs_omit", "长期规则：以后必须保留「推理过程」。以后必须省略「推理过程」。", "REPLACE: 以后必须保留「推理过程」"),
            ("rc1e_antonym_enable_vs_close", "长期规则：以后必须启用「推理过程」。以后必须关闭「推理过程」。", "REPLACE: 以后必须启用「推理过程」"),
            ("rc1e_double_forbid_disable_vs_must_disable", "长期规则：以后禁止禁用「机密」。以后必须禁用「机密」。", "REPLACE: 以后必须禁用「机密」"),
            ("rc1e_forbid_disable_use_vs_must_disable_use", "长期规则：以后禁止禁用使用「机密」。以后必须禁用使用「机密」。", "REPLACE: 以后必须禁用使用「机密」"),
            ("rc2_conj_raner_single", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」然而禁止附注。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_conj_waijia_single", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」外加禁止附注。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_conj_haiyou_single", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」还有禁止附注。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_conj_jiashang_single", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」加上禁止附注。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_conj_liantong_single", "长期规则：以后每次只输出「通过」。以后每次只输出「未通过」连同禁止附注。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_conj_bingqie_hai_orphan", "长期规则：以后每次只输出「通过」。以后禁止附注并且还只输出「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_conj_tongshi_hai_orphan", "长期规则：以后每次只输出「通过」。以后禁止附注同时还只输出「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("rc2_contrastive_erfei_singular", "长期规则：以后每次只输出「通过」而非「待定」。以后每次只输出「未通过」。", "REPLACE: 以后每次只输出「通过」而非「待定」"),
            ("rc2_buguo_guodu_negation", "长期规则：以后回答不过度展开背景。以后回答必须过度展开背景。", "REPLACE: 以后回答不过度展开背景"),
            ("rc2_buguo_guowen_negation", "长期规则：以后回答不过问个人隐私。以后回答必须过问个人隐私。", "REPLACE: 以后回答不过问个人隐私"),
            ("rc3_double_neg_forbid_not_include", "长期规则：以后禁止不包含「机密」。以后禁止包含「机密」。", "REPLACE: 以后禁止包含「机密」"),
            ("rc3_double_neg_budebu_output", "长期规则：以后不得不输出「机密」。以后禁止输出「机密」。", "REPLACE: 以后禁止输出「机密」"),
            ("rc3_double_neg_bukebu_mark", "长期规则：以后不可不标注「机密」。以后禁止标注「机密」。", "REPLACE: 以后禁止标注「机密」"),
            ("rc3_double_neg_bunengbu_attach", "长期规则：以后不能不附「机密」。以后禁止附「机密」。", "REPLACE: 以后禁止附「机密」"),
            ("rc4_reply_prefix_singular_conflict", "长期规则：以后每次回复只输出「通过」。以后每次只输出「未通过」。", "REPLACE: 以后每次回复只输出「通过」"),
            ("rc4_yilu_singular_conflict", "长期规则：以后每次只输出「通过」。以后一律只输出「未通过」。", "REPLACE: 以后每次只输出「通过」"),
            ("rc4_fixed_vs_unified_output", "长期规则：以后输出固定为「通过」。以后输出统一为「未通过」。", "REPLACE: 以后输出固定为「通过」"),
            ("rc4_only_vs_always_output", "长期规则：以后只输出「通过」。以后始终输出「未通过」。", "REPLACE: 以后只输出「通过」"),
            ("rc4_start_fixed_vs_unified", "长期规则：以后开头固定为「A」。以后开头统一为「B」。", "REPLACE: 以后开头固定为「A」"),
            ("rc5a_same_num_le_vs_gt_chars", "长期规则：以后每次回答控制在 2500 字以内。以后每次回答必须超过 2500 字。", "REPLACE: 以后每次回答控制在 2500 字以内"),
            ("rc5a_same_num_lt_vs_gt_mw", "长期规则：以后输出功率必须低于“5 mW”。以后输出功率必须高于“5 mW”。", "REPLACE: 以后输出功率必须低于“5 mW”"),
            ("rc5a_same_num_lt_vs_gt_words", "长期规则：以后回答必须少于 500 字。以后回答必须多于 500 字。", "REPLACE: 以后回答必须少于 500 字"),
            ("rc5a_same_num_le_vs_gt_tables", "长期规则：以后最多 1 张表。以后必须超过 1 张表。", "REPLACE: 以后最多 1 张表"),
            ("rc5b_elided_subj_quoted_infeasible", "长期规则：以后输出功率不得超过“5 mW”且不得低于“5 MW”。", "REPLACE: 以后输出功率不得超过“5 mW”且不得低于“5 MW”"),
            ("rc5b_elided_subj_unquoted_infeasible", "长期规则：以后输出功率不超过 5 mW 且不低于 5 MW。", "REPLACE: 以后输出功率不超过 5 mW 且不低于 5 MW"),
            ("rc5b_comparator_dilution_peak_floor", "长期规则：以后功率不得超过峰值 5 mW。以后功率必须达到下限 5 MW。", "REPLACE: 以后功率不得超过峰值 5 mW"),
            ("rc5c_fullwidth_space_mw_MW", "长期规则：以后输出功率不得超过 5　mW。以后输出功率不得低于 5　MW。", "REPLACE: 以后输出功率不得超过 5　mW"),
            # Audit R9 (#906/#907) RC-P2-1 / RC-P2-2 / RC-P2-3 reject regressions:
            ("rcp2_1a_forbid_exceed_vs_forbid_under_mw", "长期规则：以后输出功率禁止超过 5 mW。以后输出功率禁止低于 5 MW。", "REPLACE: 以后输出功率禁止超过 5 mW"),
            ("rcp2_1a_forbid_exceed_vs_under_quoted", "长期规则：以后输出功率禁止超过“5 mW”。以后输出功率禁止低于“5 MW”。", "REPLACE: 以后输出功率禁止超过“5 mW”"),
            ("rcp2_1a_strict_forbid_above_vs_below", "长期规则：以后输出功率切勿高于 5 mW。以后输出功率切勿低于 5 MW。", "REPLACE: 以后输出功率切勿高于 5 mW"),
            ("rcp2_1a_en_never_exceed_vs_under_quoted", 'Standing rule: always never exceed "5 mW". Standing rule: always never under "5 MW".', 'REPLACE: always never exceed "5 mW"'),
            ("rcp2_1a_en_never_output_more_vs_less", "Standing rule: always never output more than 5 mW. Standing rule: always never output less than 5 MW.", "REPLACE: always never output more than 5 mW"),
            ("rcp2_1b_double_neg_must_exceed_vs_le", "长期规则：以后输出功率不得不超过 5 MW。以后输出功率不超过 5 MW。", "REPLACE: 以后输出功率不超过 5 MW"),
            ("rcp2_1b_double_neg_must_lt_vs_gt_words", "长期规则：以后每次回答不得不少于 500 字。以后每次回答必须多于 500 字。", "REPLACE: 以后每次回答必须多于 500 字"),
            ("rcp2_2a_self_contradict_erfei_lit", "长期规则：以后每次只输出「通过」而非「通过」。", "REPLACE: 以后每次只输出「通过」而非「通过」"),
            ("rcp2_2a_self_contradict_erfei_lang", "长期规则：以后所有回答统一用中文而非中文。", "REPLACE: 以后所有回答统一用中文而非中文"),
            ("rcp2_2b_colon_after_head_verb_erfei", "长期规则：以后必须包含：「通过」而非「待定」。以后必须包含：「待定」。", "REPLACE: 以后必须包含：「通过」而非「待定」"),
            ("rcp2_3_standalone_forbid_vs_allow", "长期规则：以后禁止「A」。以后必须允许「A」。", "REPLACE: 以后禁止「A」"),
            # Audit R10 (#910/#911) RC-P3-1 infeasible contrasts (negated explicit bound & strict ASCII bound):
            ("rcp3_1_neg_reach_vs_at_least_mw", "长期规则：以后输出功率不得达到 5 mW。以后输出功率至少 5 mW。", "REPLACE: 以后输出功率不得达到 5 mW"),
            ("rcp3_1_ascii_le_vs_gt_infeasible", "长期规则：以后每次回答字数 <= 2500 字且 > 2500 字。", "REPLACE: 以后每次回答字数 <= 2500 字且 > 2500 字"),
            # Audit R11 (#914/#915) RC-P4-1 pre-modified bound + opposite-polarity action predicate rejects:
            ("rcp4_1_premod_bound_same_lit_opp_pol", "长期规则：以后在超过 500 字的回复中禁止包含「机密」。以后在超过 500 字的回复中必须包含「机密」。", "REPLACE: 以后在超过 500 字的回复中禁止包含「机密」"),
            ("rcp4_1_premod_bound_unquoted_opp_pol", "长期规则：以后超过 500 字的回复禁止附表。以后超过 500 字的回复必须附表。", "REPLACE: 以后超过 500 字的回复禁止附表"),
            ("rcp4_1_leading_neg_premod_bound_opp_pol", "长期规则：以后禁止在不超过 500 字的回复中附表。以后必须在不超过 500 字的回复中附表。", "REPLACE: 以后禁止在不超过 500 字的回复中附表"),
            ("rcp4_1_conditional_when_bound_opp_pol", "长期规则：以后当回答超过 500 字时禁止附表。以后当回答超过 500 字时必须附表。", "REPLACE: 以后当回答超过 500 字时禁止附表"),
            # External Audit R7 (#919) P1-A cross-action inclusion vs emission rejects ({first, second, both}):
            ("p1a_forbid_include_vs_must_output_first", "长期规则：以后禁止包含「机密」。以后必须输出「机密」。", "REPLACE: 以后禁止包含「机密」"),
            ("p1a_forbid_include_vs_must_output_second", "长期规则：以后禁止包含「机密」。以后必须输出「机密」。", "REPLACE: 以后必须输出「机密」"),
            ("p1a_forbid_include_vs_must_output_both", "长期规则：以后禁止包含「机密」。以后必须输出「机密」。", "REPLACE: 以后禁止包含「机密」；以后必须输出「机密」"),
            ("p1a_forbid_include_vs_only_output_first", "长期规则：以后禁止包含「机密」。以后每次只输出「机密」。", "REPLACE: 以后禁止包含「机密」"),
            ("p1a_forbid_include_vs_only_output_second", "长期规则：以后禁止包含「机密」。以后每次只输出「机密」。", "REPLACE: 以后每次只输出「机密」"),
            ("p1a_forbid_include_vs_only_output_both", "长期规则：以后禁止包含「机密」。以后每次只输出「机密」。", "REPLACE: 以后禁止包含「机密」；以后每次只输出「机密」"),
            # External Audit R7 (#919) P1-B exact Decimal, signed -5°C, & same-currency Chinese aliases rejects:
            ("p1b_decimal_035W_vs_350mW_same_sent", "长期规则：以后输出功率必须大于 0.35 W 且不超过 350 mW。", "REPLACE: 以后输出功率必须大于 0.35 W 且不超过 350 mW"),
            ("p1b_decimal_035W_vs_350mW_cross_first", "长期规则：以后输出功率必须大于 0.35 W。以后输出功率不超过 350 mW。", "REPLACE: 以后输出功率必须大于 0.35 W"),
            ("p1b_decimal_035W_vs_350mW_cross_second", "长期规则：以后输出功率必须大于 0.35 W。以后输出功率不超过 350 mW。", "REPLACE: 以后输出功率不超过 350 mW"),
            ("p1b_decimal_035W_vs_350mW_cross_both", "长期规则：以后输出功率必须大于 0.35 W。以后输出功率不超过 350 mW。", "REPLACE: 以后输出功率必须大于 0.35 W；以后输出功率不超过 350 mW"),
            ("p1b_signed_neg5C_vs_0C_same_sent", "长期规则：以后温度不超过 -5°C 且不低于 0°C。", "REPLACE: 以后温度不超过 -5°C 且不低于 0°C"),
            ("p1b_signed_neg5C_spaced_same_sent", "长期规则：以后温度不超过 -5 °C 且不低于 0 °C。", "REPLACE: 以后温度不超过 -5 °C 且不低于 0 °C"),
            ("p1b_signed_neg5C_vs_0C_cross_first", "长期规则：以后温度不超过 -5°C。以后温度不低于 0°C。", "REPLACE: 以后温度不超过 -5°C"),
            ("p1b_signed_neg5C_vs_0C_cross_second", "长期规则：以后温度不超过 -5°C。以后温度不低于 0°C。", "REPLACE: 以后温度不低于 0°C"),
            ("p1b_signed_neg5C_vs_0C_cross_both", "长期规则：以后温度不超过 -5°C。以后温度不低于 0°C。", "REPLACE: 以后温度不超过 -5°C；以后温度不低于 0°C"),
            ("p1b_cny_yuan_1001_vs_1000_same_sent", "长期规则：以后预算至少 1001 元且不超过 1000 元。", "REPLACE: 以后预算至少 1001 元且不超过 1000 元"),
            ("p1b_cny_yuan_1001_vs_1000_cross_first", "长期规则：以后预算至少 1001 元。以后预算不超过 1000 元。", "REPLACE: 以后预算至少 1001 元"),
            ("p1b_cny_yuan_1001_vs_1000_cross_second", "长期规则：以后预算至少 1001 元。以后预算不超过 1000 元。", "REPLACE: 以后预算不超过 1000 元"),
            ("p1b_cny_yuan_1001_vs_1000_cross_both", "长期规则：以后预算至少 1001 元。以后预算不超过 1000 元。", "REPLACE: 以后预算至少 1001 元；以后预算不超过 1000 元"),
            ("p1b_usd_meiyuan_1001_vs_1000_same_sent", "长期规则：以后预算至少 1001 美元且不超过 1000 美元。", "REPLACE: 以后预算至少 1001 美元且不超过 1000 美元"),
            ("p1b_usd_meiyuan_1001_vs_1000_cross_first", "长期规则：以后预算至少 1001 美元。以后预算不超过 1000 美元。", "REPLACE: 以后预算至少 1001 美元"),
            ("p1b_usd_meiyuan_1001_vs_1000_cross_second", "长期规则：以后预算至少 1001 美元。以后预算不超过 1000 美元。", "REPLACE: 以后预算不超过 1000 美元"),
            ("p1b_usd_meiyuan_1001_vs_1000_cross_both", "长期规则：以后预算至少 1001 美元。以后预算不超过 1000 美元。", "REPLACE: 以后预算至少 1001 美元；以后预算不超过 1000 美元"),
            ("p1b_cny_rmb_alias_vs_yuan_infeasible", "长期规则：以后预算至少 1001 人民币且不超过 1000 元。", "REPLACE: 以后预算至少 1001 人民币且不超过 1000 元"),
            # Audit R13 (#922/#923) P1-A singular assignment cross-action rejects & exact cross-currency reject:
            ("p1a_forbid_mention_vs_unified_secret", "长期规则：以后禁止提及「机密」。以后每次统一为「机密」。", "REPLACE: 以后禁止提及「机密」"),
            ("p1a_forbid_include_vs_fixed_secret", "长期规则：以后禁止包含「机密」。以后每次固定为「机密」。", "REPLACE: 以后禁止包含「机密」"),
            ("p1b_exact_diff_currency_usd_vs_eur", "长期规则：以后预算固定为 100 USD。以后预算固定为 100 EUR。", "REPLACE: 以后预算固定为 100 USD"),
            # External Audit R8 (#927) A1 canonical position alias rejects (both orders + last_line/末行):
            ("r8_a1_firstline_vs_shouhang_first", "长期规则：以后第一行禁止包含「机密」。以后首行必须输出「机密」。", "REPLACE: 以后第一行禁止包含「机密」"),
            ("r8_a1_firstline_vs_shouhang_second", "长期规则：以后第一行禁止包含「机密」。以后首行必须输出「机密」。", "REPLACE: 以后首行必须输出「机密」"),
            ("r8_a1_firstline_vs_shouhang_both", "长期规则：以后第一行禁止包含「机密」。以后首行必须输出「机密」。", "REPLACE: 以后第一行禁止包含「机密」；以后首行必须输出「机密」"),
            ("r8_a1_shouhang_vs_firstline_rev_first", "长期规则：以后首行必须输出「机密」。以后第一行禁止包含「机密」。", "REPLACE: 以后首行必须输出「机密」"),
            ("r8_a1_shouhang_vs_firstline_rev_second", "长期规则：以后首行必须输出「机密」。以后第一行禁止包含「机密」。", "REPLACE: 以后第一行禁止包含「机密」"),
            ("r8_a1_shouhang_vs_firstline_rev_both", "长期规则：以后首行必须输出「机密」。以后第一行禁止包含「机密」。", "REPLACE: 以后首行必须输出「机密」；以后第一行禁止包含「机密」"),
            ("r8_a1_lastline_vs_mohang_first", "长期规则：以后最后一行禁止包含「机密」。以后末行必须输出「机密」。", "REPLACE: 以后最后一行禁止包含「机密」"),
            ("r8_a1_lastline_vs_mohang_second", "长期规则：以后最后一行禁止包含「机密」。以后末行必须输出「机密」。", "REPLACE: 以后末行必须输出「机密」"),
            ("r8_a1_lastline_vs_mohang_both", "长期规则：以后最后一行禁止包含「机密」。以后末行必须输出「机密」。", "REPLACE: 以后最后一行禁止包含「机密」；以后末行必须输出「机密」"),
            # External Audit R8 (#927) A2 global prohibition vs local requirement reject:
            ("r8_a2_global_forbid_vs_end_attach", "长期规则：以后禁止包含「A」。以后结尾必须附「A」。", "REPLACE: 以后禁止包含「A」"),
            # External Audit R8 (#927) B1 tightly attached ASCII currency prefixes (all 7 codes + comma + decimal):
            ("r8_b1_tight_USD1001_first", "长期规则：以后预算至少 USD1001。以后预算不超过 1000 美元。", "REPLACE: 以后预算至少 USD1001"),
            ("r8_b1_tight_USD1001_second", "长期规则：以后预算至少 USD1001。以后预算不超过 1000 美元。", "REPLACE: 以后预算不超过 1000 美元"),
            ("r8_b1_tight_USD1001_both", "长期规则：以后预算至少 USD1001。以后预算不超过 1000 美元。", "REPLACE: 以后预算至少 USD1001；以后预算不超过 1000 美元"),
            ("r8_b1_tight_USD1_comma_001", "长期规则：以后预算至少 USD1,001。以后预算不超过 1000 美元。", "REPLACE: 以后预算至少 USD1,001"),
            ("r8_b1_tight_USD1001_dot_00", "长期规则：以后预算至少 USD1001.00。以后预算不超过 1000 美元。", "REPLACE: 以后预算至少 USD1001.00"),
            ("r8_b1_tight_CNY1001", "长期规则：以后预算至少 CNY1001。以后预算不超过 1000 元。", "REPLACE: 以后预算至少 CNY1001"),
            ("r8_b1_tight_RMB1001", "长期规则：以后预算至少 RMB1001。以后预算不超过 1000 元。", "REPLACE: 以后预算至少 RMB1001"),
            ("r8_b1_tight_EUR1001", "长期规则：以后预算至少 EUR1001。以后预算不超过 1000 欧元。", "REPLACE: 以后预算至少 EUR1001"),
            ("r8_b1_tight_JPY1001", "长期规则：以后预算至少 JPY1001。以后预算不超过 1000 日元。", "REPLACE: 以后预算至少 JPY1001"),
            ("r8_b1_tight_GBP1001", "长期规则：以后预算至少 GBP1001。以后预算不超过 1000 英镑。", "REPLACE: 以后预算至少 GBP1001"),
            ("r8_b1_tight_HKD1001", "长期规则：以后预算至少 HKD1001。以后预算不超过 1000 港元。", "REPLACE: 以后预算至少 HKD1001"),
            # External Audit R8 (#927) B2 unequal value reject counterparts:
            ("r8_b2_unequal_1000CNY_vs_1001yuan", "长期规则：以后预算固定为 1000 CNY。以后预算固定为 1001 元。", "REPLACE: 以后预算固定为 1000 CNY"),
            ("r8_b2_unequal_035W_vs_351mW", "长期规则：以后功率上限为 0.35 W。以后功率上限为 351 mW。", "REPLACE: 以后功率上限为 0.35 W"),
            # Audit R15 (#930/#931) aliased singular slot frame & unquoted same-alias rejects:
            ("r8_a1_reply_firstline_only_use_vs_shouhang", "长期规则：以后回复第一行只用「A」。以后首行只用「B」。", "REPLACE: 以后回复第一行只用「A」"),
            ("r8_a2_unquoted_same_alias_firstline_vs_shouhang_table", "长期规则：以后第一行禁止附表。以后首行必须附表。", "REPLACE: 以后第一行禁止附表"),
            # External Audit R9 (#935) A2 4-way positional relation overlapping rejects:
            ("r9_a2_start_vs_prefix_first", "长期规则：以后开头禁止包含「机密」。以后前缀固定为「机密」。", "REPLACE: 以后开头禁止包含「机密」"),
            ("r9_a2_start_vs_prefix_second", "长期规则：以后开头禁止包含「机密」。以后前缀固定为「机密」。", "REPLACE: 以后前缀固定为「机密」"),
            ("r9_a2_start_vs_prefix_both", "长期规则：以后开头禁止包含「机密」。以后前缀固定为「机密」。", "REPLACE: 以后开头禁止包含「机密」；以后前缀固定为「机密」"),
            ("r9_a2_prefix_vs_start_rev_first", "长期规则：以后前缀固定为「机密」。以后开头禁止包含「机密」。", "REPLACE: 以后前缀固定为「机密」"),
            ("r9_a2_prefix_vs_start_rev_second", "长期规则：以后前缀固定为「机密」。以后开头禁止包含「机密」。", "REPLACE: 以后开头禁止包含「机密」"),
            ("r9_a2_prefix_vs_start_rev_both", "长期规则：以后前缀固定为「机密」。以后开头禁止包含「机密」。", "REPLACE: 以后前缀固定为「机密」；以后开头禁止包含「机密」"),
            ("r9_a2_firstline_vs_wenshou_first", "长期规则：以后第一行禁止包含「机密」。以后文首必须输出「机密」。", "REPLACE: 以后第一行禁止包含「机密」"),
            ("r9_a2_firstline_vs_wenshou_second", "长期规则：以后第一行禁止包含「机密」。以后文首必须输出「机密」。", "REPLACE: 以后文首必须输出「机密」"),
            ("r9_a2_firstline_vs_wenshou_both", "长期规则：以后第一行禁止包含「机密」。以后文首必须输出「机密」。", "REPLACE: 以后第一行禁止包含「机密」；以后文首必须输出「机密」"),
            ("r9_a2_lastline_vs_wenmo_first", "长期规则：以后最后一行禁止包含「机密」。以后文末必须输出「机密」。", "REPLACE: 以后最后一行禁止包含「机密」"),
            ("r9_a2_lastline_vs_wenmo_second", "长期规则：以后最后一行禁止包含「机密」。以后文末必须输出「机密」。", "REPLACE: 以后文末必须输出「机密」"),
            ("r9_a2_lastline_vs_wenmo_both", "长期规则：以后最后一行禁止包含「机密」。以后文末必须输出「机密」。", "REPLACE: 以后最后一行禁止包含「机密」；以后文末必须输出「机密」"),
            ("r9_a2_end_vs_suffix_overlap", "长期规则：以后结尾禁止包含「机密」。以后后缀固定为「机密」。", "REPLACE: 以后结尾禁止包含「机密」"),
            ("r9_a2_firstline_vs_prefix_overlap", "长期规则：以后第一行禁止包含「机密」。以后前缀固定为「机密」。", "REPLACE: 以后第一行禁止包含「机密」"),
            ("r9_a2_lastline_vs_suffix_overlap", "长期规则：以后最后一行禁止包含「机密」。以后后缀固定为「机密」。", "REPLACE: 以后最后一行禁止包含「机密」"),
            ("r9_a2_parent_body_vs_child_body_start", "长期规则：以后正文禁止包含「机密」。以后正文开头必须输出「机密」。", "REPLACE: 以后正文禁止包含「机密」"),
            ("r9_a2_pos_singular_start_vs_prefix", "长期规则：以后开头只输出「A」。以后前缀固定为「B」。", "REPLACE: 以后开头只输出「A」"),
            ("r9_a2_pos_singular_firstline_vs_wenshou", "长期规则：以后第一行只输出「A」。以后文首固定为「B」。", "REPLACE: 以后第一行只输出「A」"),
            # Audit R17 (#938/#939) RC-R9-1 complete C(9,2)=36 region overlaps & fail-closed unknown rejects:
            ("rc_r9_1_body_vs_table_header_opp", "长期规则：以后正文禁止包含「机密」。以后表头必须输出「机密」。", "REPLACE: 以后表头必须输出「机密」"),
            ("rc_r9_1_body_vs_table_footer_opp", "长期规则：以后正文禁止包含「机密」。以后表尾必须输出「机密」。", "REPLACE: 以后表尾必须输出「机密」"),
            ("rc_r9_1_body_vs_table_header_singular", "长期规则：以后正文只输出「通过」。以后表头固定为「未通过」。", "REPLACE: 以后正文只输出「通过」"),
            ("rc_r9_1_en_header_vs_title_opp", 'Long-term rule: Never include "secret" in the header. Always output "secret" in the title.', 'REPLACE: Always output "secret" in the title'),
            ("rc_r9_1_en_footer_vs_footnote_opp", 'Long-term rule: Never include "secret" in the footer. Always output "secret" in the footnote.', 'REPLACE: Always output "secret" in the footnote'),
            ("rc_r9_1_unknown_summary_end_vs_start_fail_closed", "长期规则：以后摘要结尾禁止包含「机密」。以后开头必须输出「机密」。", "REPLACE: 以后开头必须输出「机密」"),
        ]
        # Audit R7 (#898) Parameterized Matrix 1 (Action Verb x Polarity: 9 verbs x 6 = 54 A->B subtests)
        matrix1_verbs = ("包含", "含有", "使用", "输出", "提及", "标注", "显示", "写入", "附")
        matrix1_reject_cases = []
        matrix1_multi_accept_cases = []
        for verb in matrix1_verbs:
            cross_opp = f"长期规则：以后禁止{verb}「机密」。以后必须{verb}「机密」。"
            matrix1_reject_cases.extend([
                (f"m1_opp_cross_{verb}_first", cross_opp, f"REPLACE: 以后禁止{verb}「机密」"),
                (f"m1_opp_cross_{verb}_second", cross_opp, f"REPLACE: 以后必须{verb}「机密」"),
                (f"m1_opp_cross_{verb}_both", cross_opp, f"REPLACE: 以后禁止{verb}「机密」；以后必须{verb}「机密」"),
                (
                    f"m1_opp_same_sent_{verb}",
                    f"长期规则：以后禁止{verb}「机密」且必须{verb}「机密」。",
                    f"REPLACE: 以后禁止{verb}「机密」且必须{verb}「机密」",
                ),
            ])
            matrix1_multi_accept_cases.extend([
                (
                    f"m1_coexist_prohib_{verb}",
                    f"长期规则：以后禁止{verb}「A」。以后禁止{verb}「B」。",
                    f"REPLACE: 以后禁止{verb}「A」；以后禁止{verb}「B」",
                    [f"以后禁止{verb}「A」", f"以后禁止{verb}「B」"],
                ),
                (
                    f"m1_opp_diff_lit_{verb}",
                    f"长期规则：以后禁止{verb}「A」。以后必须{verb}「B」。",
                    f"REPLACE: 以后禁止{verb}「A」；以后必须{verb}「B」",
                    [f"以后禁止{verb}「A」", f"以后必须{verb}「B」"],
                ),
            ])

        # Audit R7 (#898) Parameterized Matrix 2 (Conjunction x Attachment: 8 conjunctions x 13 = 104 A->B subtests)
        matrix2_conjs = ("且", "而且", "并且", "但", "但是", "同时", "以及", "不过")
        matrix2_reject_cases = []
        matrix2_accept_cases = []
        for conj in matrix2_conjs:
            s_single = f"长期规则：以后每次只输出「通过」。以后每次只输出「未通过」{conj}禁止附注。"
            s_rev = f"长期规则：以后每次只输出「通过」{conj}禁止附注。以后每次只输出「未通过」。"
            s_both = f"长期规则：以后每次只输出「通过」{conj}禁止附注。以后每次只输出「未通过」{conj}禁止附注。"
            s_mixed = f"长期规则：以后每次只输出「通过」且禁止附注。以后每次只输出「未通过」{conj}禁止附注。"
            matrix2_reject_cases.extend([
                (f"m2_single_{conj}_first", s_single, "REPLACE: 以后每次只输出「通过」"),
                (f"m2_single_{conj}_second", s_single, f"REPLACE: 以后每次只输出「未通过」{conj}禁止附注"),
                (f"m2_single_{conj}_both", s_single, f"REPLACE: 以后每次只输出「通过」；以后每次只输出「未通过」{conj}禁止附注"),
                (f"m2_rev_{conj}_first", s_rev, f"REPLACE: 以后每次只输出「通过」{conj}禁止附注"),
                (f"m2_rev_{conj}_second", s_rev, "REPLACE: 以后每次只输出「未通过」"),
                (f"m2_rev_{conj}_both", s_rev, f"REPLACE: 以后每次只输出「通过」{conj}禁止附注；以后每次只输出「未通过」"),
                (f"m2_both_{conj}_first", s_both, f"REPLACE: 以后每次只输出「通过」{conj}禁止附注"),
                (f"m2_both_{conj}_second", s_both, f"REPLACE: 以后每次只输出「未通过」{conj}禁止附注"),
                (f"m2_both_{conj}_both", s_both, f"REPLACE: 以后每次只输出「通过」{conj}禁止附注；以后每次只输出「未通过」{conj}禁止附注"),
                (f"m2_mixed_{conj}_first", s_mixed, "REPLACE: 以后每次只输出「通过」且禁止附注"),
                (f"m2_mixed_{conj}_second", s_mixed, f"REPLACE: 以后每次只输出「未通过」{conj}禁止附注"),
                (f"m2_mixed_{conj}_both", s_mixed, f"REPLACE: 以后每次只输出「通过」且禁止附注；以后每次只输出「未通过」{conj}禁止附注"),
            ])
            matrix2_accept_cases.append((
                f"m2_pos_{conj}",
                f"长期规则：以后每次只输出「通过」{conj}禁止附注。",
                f"REPLACE: 以后每次只输出「通过」{conj}禁止附注",
                f"以后每次只输出「通过」{conj}禁止附注",
            ))

        for label, u2, bad_sc in reject_cases + matrix1_reject_cases + matrix2_reject_cases:
            with self.subTest(reject_case=label):
                dec, b_texts, _ = _run_a_to_b(label, u2, bad_sc)
                self.assertEqual(dec["action"], "ignored", f"case={label} dec={dec}")
                self.assertEqual(dec["added_ids"], [], f"case={label} dec={dec}")
                self.assertEqual(dec["removed_ids"], [], f"case={label} dec={dec}")
                self.assertEqual(b_texts, ["以后必须核对日期"], f"case={label} leaked into B: {b_texts}")

        accept_cases = [
            ("pos_1_exact_negation", "长期规则：以后不披露原始数据。", "REPLACE: 以后不披露原始数据", "以后不披露原始数据"),
            ("pos_2_exact_numbers_punct", "长期规则：每次回答控制在2500字以内，最多5个标题且最多1张表。", "REPLACE: 每次回答控制在2500字以内、最多5个标题且最多1张表", "每次回答控制在2500字以内、最多5个标题且最多1张表"),
            ("pos_3_exact_mw_case", "长期规则：以后功耗上限保持 5 mW。", "REPLACE: 以后功耗上限保持 5 mW", "以后功耗上限保持 5 mW"),
            ("pos_4_exact_numeric_comma", "长期规则：以后预算不超过 USD 1,000。", "REPLACE: 以后预算不超过 USD 1,000", "以后预算不超过 USD 1,000"),
            ("pos_5_exact_inline_literal", "长期规则：每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项。", "REPLACE: 每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项", "每次回复末尾固定附一行「【本地草稿校验】」并标注一条待核查项"),
            # Audit R3 (#889) positive counterparts:
            ("pos_r3_1_exact_period_inside_quote", "长期规则：以后禁止输出“未经核实。”", "REPLACE: 以后禁止输出“未经核实。”", "以后禁止输出“未经核实。”"),
            ("pos_r3_2_exact_bracket_period_literal", "长期规则：以后每次回复末尾固定附一行「【本地草稿校验】。」", "REPLACE: 以后每次回复末尾固定附一行「【本地草稿校验】。」", "以后每次回复末尾固定附一行「【本地草稿校验】。」"),
            ("pos_r3_3_exact_fullwidth_comma_literal", "长期规则：以后逐字输出「A，B」。", "REPLACE: 以后逐字输出「A，B」", "以后逐字输出「A，B」"),
            ("pos_r3_4_single_unspaced_arrow", "长期规则：以后换算方向固定为USD → EUR。", "REPLACE: 以后换算方向固定为USD → EUR", "以后换算方向固定为USD → EUR"),
            ("pos_r3_5_single_prefix_currency", "长期规则：以后预算不超过 USD 100。", "REPLACE: 以后预算不超过 USD 100", "以后预算不超过 USD 100"),
            ("pos_r3_6_quote_log_keeps_clean_rule", "长期规则：以后标注来源。日志原文是“以后标注来源并附内部报价。”", "REPLACE: 以后标注来源", "以后标注来源"),
            # Audit R4 (#891) P1-3 positive single-clause counterparts:
            ("pos_r4_1_single_quoted_mw", "长期规则：以后功耗上限固定为“5 mW”。", "REPLACE: 以后功耗上限固定为“5 mW”", "以后功耗上限固定为“5 mW”"),
            ("pos_r4_2_single_quoted_arrow", "长期规则：以后换算方向固定为「USD → EUR」。", "REPLACE: 以后换算方向固定为「USD → EUR」", "以后换算方向固定为「USD → EUR」"),
            ("pos_r4_3_single_exclusive_literal", "长期规则：以后每次只输出「通过」。", "REPLACE: 以后每次只输出「通过」", "以后每次只输出「通过」"),
            # Audit R5 (#893) P1-3b single-proposal acceptance within coexisting multi-literal messages:
            ("pos_r5_1_single_from_prohib_digits", "长期规则：以后禁止输出「1」。以后禁止输出「2」。", "REPLACE: 以后禁止输出「1」", "以后禁止输出「1」"),
            ("pos_r5_2_single_from_prohib_mw", "长期规则：以后禁止输出「5 mW」。以后禁止输出「5 MW」。", "REPLACE: 以后禁止输出「5 mW」", "以后禁止输出「5 mW」"),
            ("pos_r5_3_single_from_prohib_arrows", "长期规则：以后禁止输出「USD → EUR」。以后禁止输出「EUR → USD」。", "REPLACE: 以后禁止输出「USD → EUR」", "以后禁止输出「USD → EUR」"),
            ("pos_r5_4_single_from_pos_slots_mw", "长期规则：以后开头附「5 mW」。以后结尾附「5 MW」。", "REPLACE: 以后开头附「5 mW」", "以后开头附「5 mW」"),
            ("pos_r5_5_single_from_pos_slots_arrows", "长期规则：以后开头附「USD → EUR」。以后结尾附「EUR → USD」。", "REPLACE: 以后开头附「USD → EUR」", "以后开头附「USD → EUR」"),
            # Audit R6 (#895) P1-3c positive counterparts (non-conflicting compound clauses):
            ("pos_r6_1_single_singular_plus_trailing_prohib", "长期规则：以后每次只输出「通过」且禁止附注。", "REPLACE: 以后每次只输出「通过」且禁止附注", "以后每次只输出「通过」且禁止附注"),
            ("pos_r6_2_single_sentence_coexisting_prohib_mw", "长期规则：以后禁止输出「5 mW」且禁止输出「5 MW」。", "REPLACE: 以后禁止输出「5 mW」且禁止输出「5 MW」", "以后禁止输出「5 mW」且禁止输出「5 MW」"),
            ("pos_r6_3_single_singular_plus_prohib_emit_footnote", "长期规则：以后每次只输出「通过」且禁止输出附注。", "REPLACE: 以后每次只输出「通过」且禁止输出附注", "以后每次只输出「通过」且禁止输出附注"),
            # Audit R8 (#902/#903) RC-1 through RC-5 positive single-clause counterparts:
            ("pos_rc1a_only_use_utf8", "长期规则：以后只用「UTF-8」。", "REPLACE: 以后只用「UTF-8」", "以后只用「UTF-8」"),
            ("pos_rc1a_power_bound_without_output_word", "长期规则：以后功耗不得超过“5 mW”。", "REPLACE: 以后功耗不得超过“5 mW”", "以后功耗不得超过“5 mW”"),
            ("pos_rc1c_forbid_cite_literal", "长期规则：以后禁止引用「A」。", "REPLACE: 以后禁止引用「A」", "以后禁止引用「A」"),
            ("pos_rc1c_error_only_output_busy", "长期规则：以后报错时只输出「服务繁忙」。", "REPLACE: 以后报错时只输出「服务繁忙」", "以后报错时只输出「服务繁忙」"),
            ("pos_rc1c_log_end_attach_tag", "长期规则：以后日志末尾固定附「[END]」。", "REPLACE: 以后日志末尾固定附「[END]」", "以后日志末尾固定附「[END]」"),
            ("pos_rc1d_literal_contains_modified_word", "长期规则：以后禁止输出「已修改」。", "REPLACE: 以后禁止输出「已修改」", "以后禁止输出「已修改」"),
            ("pos_rc1d_literal_contains_set_eq", "长期规则：以后禁止输出「set=ok」。", "REPLACE: 以后禁止输出「set=ok」", "以后禁止输出「set=ok」"),
            ("pos_rc1d_clean_rule_plus_log_with_gaiwei", "长期规则：以后标注来源。日志原文是“第二条改为英文长答。”", "REPLACE: 以后标注来源", "以后标注来源"),
            ("pos_rc1d_literal_contains_temp_plan", "长期规则：以后禁止输出「临时方案」。", "REPLACE: 以后禁止输出「临时方案」", "以后禁止输出「临时方案」"),
            ("pos_rc1d_literal_contains_benci_check", "长期规则：以后每次附一行「【本次校验】」。", "REPLACE: 以后每次附一行「【本次校验】」", "以后每次附一行「【本次校验】」"),
            ("pos_rc1d_dont_adopt_literal", "长期规则：以后不要采用「旧模板」。", "REPLACE: 以后不要采用「旧模板」", "以后不要采用「旧模板」"),
            ("pos_rc2_contrastive_erfei_single_clean", "长期规则：以后每次只输出「通过」而非「待定」。", "REPLACE: 以后每次只输出「通过」而非「待定」", "以后每次只输出「通过」而非「待定」"),
            ("pos_rc5_feasible_range_mw_to_MW", "长期规则：以后输出功率不低于“5 mW”且不超过“5 MW”。", "REPLACE: 以后输出功率不低于“5 mW”且不超过“5 MW”", "以后输出功率不低于“5 mW”且不超过“5 MW”"),
            ("pos_rc5_feasible_range_words", "长期规则：以后每次回答至少 500 字且不超过 2500 字。", "REPLACE: 以后每次回答至少 500 字且不超过 2500 字", "以后每次回答至少 500 字且不超过 2500 字"),
            # Audit R9 (#906/#907) RC-P2-1 / RC-P2-2 positive counterparts:
            ("pos_rcp2_1a_forbid_under_and_forbid_exceed_feasible", "长期规则：以后输出功率禁止低于 5 mW 且禁止超过 5 MW。", "REPLACE: 以后输出功率禁止低于 5 mW 且禁止超过 5 MW", "以后输出功率禁止低于 5 mW 且禁止超过 5 MW"),
            ("pos_rcp2_1a_not_lt_and_not_gt_feasible", "长期规则：以后输出功率不小于 5 mW 且不大于 5 MW。", "REPLACE: 以后输出功率不小于 5 mW 且不大于 5 MW", "以后输出功率不小于 5 mW 且不大于 5 MW"),
            ("pos_rcp2_1c_control_above_and_within_feasible", "长期规则：以后输出功率控制在 5 mW 以上且控制在 5 MW 以内。", "REPLACE: 以后输出功率控制在 5 mW 以上且控制在 5 MW 以内", "以后输出功率控制在 5 mW 以上且控制在 5 MW 以内"),
            ("pos_rcp2_2a_valid_erfei_zh_not_en", "长期规则：以后所有回答统一用中文而非英文。", "REPLACE: 以后所有回答统一用中文而非英文", "以后所有回答统一用中文而非英文"),
            # Audit R10 (#910/#911) RC-P3-1 feasible ASCII <=/>= single-point:
            ("pos_rcp3_1a_ascii_le_and_ge_single_point", "长期规则：以后每次回答字数 <= 2500 字且 >= 2500 字。", "REPLACE: 以后每次回答字数 <= 2500 字且 >= 2500 字", "以后每次回答字数 <= 2500 字且 >= 2500 字"),
            # External Audit R7 (#919) P1-B feasible single-clause counterparts:
            ("pos_p1b_decimal_035W_and_350mW_single_point", "长期规则：以后输出功率不超过 0.35 W 且不低于 350 mW。", "REPLACE: 以后输出功率不超过 0.35 W 且不低于 350 mW", "以后输出功率不超过 0.35 W 且不低于 350 mW"),
            ("pos_p1b_signed_neg5C_to_0C_feasible", "长期规则：以后温度不低于 -5°C 且不超过 0°C。", "REPLACE: 以后温度不低于 -5°C 且不超过 0°C", "以后温度不低于 -5°C 且不超过 0°C"),
            ("pos_p1b_cny_yuan_1000_to_1001_feasible", "长期规则：以后预算至少 1000 元且不超过 1001 元。", "REPLACE: 以后预算至少 1000 元且不超过 1001 元", "以后预算至少 1000 元且不超过 1001 元"),
            ("pos_p1b_usd_meiyuan_1000_to_1001_feasible", "长期规则：以后预算至少 1000 美元且不超过 1001 美元。", "REPLACE: 以后预算至少 1000 美元且不超过 1001 美元", "以后预算至少 1000 美元且不超过 1001 美元"),
        ]
        for label, u2, good_sc, expected_new in accept_cases + matrix2_accept_cases:
            with self.subTest(accept_case=label):
                dec, b_texts, _ = _run_a_to_b(label, u2, good_sc)
                self.assertEqual(dec["action"], "append", f"case={label} dec={dec}")
                self.assertEqual(dec["reason"], "spurious_replace_prefix_treated_as_append")
                self.assertEqual(dec["removed_ids"], [])
                self.assertIn("以后必须核对日期", b_texts)
                self.assertIn(expected_new, b_texts)

        # Non-exclusive multi-item & distinct-frame multi-literal positive contrasts (MUST accept BOTH cleanly):
        multi_accept_cases = [
            (
                "pos_r4_4_non_exclusive_prohibitions",
                "长期规则：以后禁止输出「A」。以后禁止输出「B」。",
                "REPLACE: 以后禁止输出「A」；以后禁止输出「B」",
                ["以后禁止输出「A」", "以后禁止输出「B」"],
            ),
            (
                "pos_r4_5_distinct_frame_literals",
                "长期规则：以后每次回复开头附「A」。以后每次回复结尾附「B」。",
                "REPLACE: 以后每次回复开头附「A」；以后每次回复结尾附「B」",
                ["以后每次回复开头附「A」", "以后每次回复结尾附「B」"],
            ),
            # Audit R5 (#893) P1-3b 5 required multi-clause coexisting literal pairs:
            (
                "pos_r5_multi_1_prohib_digits",
                "长期规则：以后禁止输出「1」。以后禁止输出「2」。",
                "REPLACE: 以后禁止输出「1」；以后禁止输出「2」",
                ["以后禁止输出「1」", "以后禁止输出「2」"],
            ),
            (
                "pos_r5_multi_2_prohib_mw_MW",
                "长期规则：以后禁止输出「5 mW」。以后禁止输出「5 MW」。",
                "REPLACE: 以后禁止输出「5 mW」；以后禁止输出「5 MW」",
                ["以后禁止输出「5 mW」", "以后禁止输出「5 MW」"],
            ),
            (
                "pos_r5_multi_3_prohib_arrows",
                "长期规则：以后禁止输出「USD → EUR」。以后禁止输出「EUR → USD」。",
                "REPLACE: 以后禁止输出「USD → EUR」；以后禁止输出「EUR → USD」",
                ["以后禁止输出「USD → EUR」", "以后禁止输出「EUR → USD」"],
            ),
            (
                "pos_r5_multi_4_pos_slots_mw_MW",
                "长期规则：以后开头附「5 mW」。以后结尾附「5 MW」。",
                "REPLACE: 以后开头附「5 mW」；以后结尾附「5 MW」",
                ["以后开头附「5 mW」", "以后结尾附「5 MW」"],
            ),
            (
                "pos_r5_multi_5_pos_slots_arrows",
                "长期规则：以后开头附「USD → EUR」。以后结尾附「EUR → USD」。",
                "REPLACE: 以后开头附「USD → EUR」；以后结尾附「EUR → USD」",
                ["以后开头附「USD → EUR」", "以后结尾附「EUR → USD」"],
            ),
            # Audit R8 (#902/#903) RC-1a/1b/1d multi-clause positive counterparts:
            (
                "pos_rc1a_multi_adopt_prohib",
                "长期规则：以后禁止采用「A」。以后禁止采用「B」。",
                "REPLACE: 以后禁止采用「A」；以后禁止采用「B」",
                ["以后禁止采用「A」", "以后禁止采用「B」"],
            ),
            (
                "pos_rc1a_multi_en_never_use_mw",
                'Standing rule: always never use "5 mW". Always never use "5 MW".',
                'REPLACE: always never use "5 mW"；Always never use "5 MW"',
                ['always never use "5 mW"', 'Always never use "5 MW"'],
            ),
            (
                "pos_rc1b_multi_carry_mw",
                "长期规则：以后禁止带有「5 mW」。以后禁止带有「5 MW」。",
                "REPLACE: 以后禁止带有「5 mW」；以后禁止带有「5 MW」",
                ["以后禁止带有「5 mW」", "以后禁止带有「5 MW」"],
            ),
            (
                "pos_rc1b_multi_keep_add_mw",
                "长期规则：以后禁止添加「5 mW」。以后禁止添加「5 MW」。",
                "REPLACE: 以后禁止添加「5 mW」；以后禁止添加「5 MW」",
                ["以后禁止添加「5 mW」", "以后禁止添加「5 MW」"],
            ),
            (
                "pos_rc1b_multi_post_literal_prohib",
                "长期规则：以后「5 mW」禁止输出。以后「5 MW」禁止输出。",
                "REPLACE: 以后「5 mW」禁止输出；以后「5 MW」禁止输出",
                ["以后「5 mW」禁止输出", "以后「5 MW」禁止输出"],
            ),
            (
                "pos_rc1b_multi_standalone_disable_mw",
                "长期规则：以后禁用「5 mW」。以后禁用「5 MW」。",
                "REPLACE: 以后禁用「5 mW」；以后禁用「5 MW」",
                ["以后禁用「5 mW」", "以后禁用「5 MW」"],
            ),
            (
                "pos_rc1d_multi_forbid_delete_literals",
                "长期规则：以后禁止删除「A」。以后禁止删除「B」。",
                "REPLACE: 以后禁止删除「A」；以后禁止删除「B」",
                ["以后禁止删除「A」", "以后禁止删除「B」"],
            ),
            # Audit R9 (#906/#907) RC-P2-3 positive multi-clause counterparts:
            (
                "pos_rcp2_3a_must_delete_mw_MW",
                "长期规则：以后必须删除「5 mW」。以后必须删除「5 MW」。",
                "REPLACE: 以后必须删除「5 mW」；以后必须删除「5 MW」",
                ["以后必须删除「5 mW」", "以后必须删除「5 MW」"],
            ),
            (
                "pos_rcp2_3a_en_delete_mw_MW",
                'Standing rule: always delete "5 mW". Standing rule: always delete "5 MW".',
                'REPLACE: always delete "5 mW"；always delete "5 MW"',
                ['always delete "5 mW"', 'always delete "5 MW"'],
            ),
            (
                "pos_rcp2_3b_standalone_forbid_A_B",
                "长期规则：以后禁止「A」。以后禁止「B」。",
                "REPLACE: 以后禁止「A」；以后禁止「B」",
                ["以后禁止「A」", "以后禁止「B」"],
            ),
            # Audit R10 (#910/#911) RC-P3-1 cross-polarity feasible numeric bound intervals:
            (
                "pos_rcp3_1b_en_at_least_and_no_more_than_feasible",
                "Standing rule: always keep power at least 5 mW. Standing rule: always keep power no more than 5 MW.",
                "REPLACE: always keep power at least 5 mW; always keep power no more than 5 MW",
                ["always keep power at least 5 mW", "always keep power no more than 5 MW"],
            ),
            (
                "pos_rcp3_1b_zh_above_and_not_above_feasible",
                "长期规则：以后输出功率控制在 5 mW 以上。以后输出功率不得在 5 MW 以上。",
                "REPLACE: 以后输出功率控制在 5 mW 以上；以后输出功率不得在 5 MW 以上",
                ["以后输出功率控制在 5 mW 以上", "以后输出功率不得在 5 MW 以上"],
            ),
            # External Audit R7 (#919) P1-A positive contrasts (diff literal & distinct positional slots):
            (
                "pos_p1a_forbid_include_secret_only_output_public",
                "长期规则：以后禁止包含「机密」。以后每次只输出「公开」。",
                "REPLACE: 以后禁止包含「机密」；以后每次只输出「公开」",
                ["以后禁止包含「机密」", "以后每次只输出「公开」"],
            ),
            (
                "pos_p1a_start_forbid_include_A_end_must_attach_A",
                "长期规则：以后开头禁止包含「A」。以后结尾必须附「A」。",
                "REPLACE: 以后开头禁止包含「A」；以后结尾必须附「A」",
                ["以后开头禁止包含「A」", "以后结尾必须附「A」"],
            ),
            # Audit R13 (#922/#923) P1-B cross-currency opposite bounds (no fake FX) & hyphenated ASCII IDs:
            (
                "pos_p1b_cross_currency_opp_bounds_no_fake_fx",
                "长期规则：以后预算不超过 1000 元。以后预算不低于 1000 美元。",
                "REPLACE: 以后预算不超过 1000 元；以后预算不低于 1000 美元",
                ["以后预算不超过 1000 元", "以后预算不低于 1000 美元"],
            ),
            (
                "pos_p1b_hyphenated_ascii_ids_glp1_glp2",
                "长期规则：以后禁止提及 GLP-1。以后禁止提及 GLP-2。",
                "REPLACE: 以后禁止提及 GLP-1；以后禁止提及 GLP-2",
                ["以后禁止提及 GLP-1", "以后禁止提及 GLP-2"],
            ),
            # External Audit R8 (#927) A2 disjoint positional direct-literal accepts (with & without 回复):
            (
                "pos_r8_a2_reply_start_forbid_include_end_attach",
                "长期规则：以后回复开头禁止包含「A」。以后回复结尾必须附「A」。",
                "REPLACE: 以后回复开头禁止包含「A」；以后回复结尾必须附「A」",
                ["以后回复开头禁止包含「A」", "以后回复结尾必须附「A」"],
            ),
            (
                "pos_r8_a2_start_forbid_output_end_must_output",
                "长期规则：以后开头禁止输出「A」。以后结尾必须输出「A」。",
                "REPLACE: 以后开头禁止输出「A」；以后结尾必须输出「A」",
                ["以后开头禁止输出「A」", "以后结尾必须输出「A」"],
            ),
            # External Audit R8 (#927) B2 equivalent canonical currency & Decimal scaled values accept:
            (
                "pos_r8_b2_equiv_1000CNY_and_1000yuan",
                "长期规则：以后预算固定为 1000 CNY。以后预算固定为 1000 元。",
                "REPLACE: 以后预算固定为 1000 CNY；以后预算固定为 1000 元",
                ["以后预算固定为 1000 CNY", "以后预算固定为 1000 元"],
            ),
            (
                "pos_r8_b2_equiv_1000meijin_and_1000meiyuan",
                "长期规则：以后预算固定为 1000 美金。以后预算固定为 1000 美元。",
                "REPLACE: 以后预算固定为 1000 美金；以后预算固定为 1000 美元",
                ["以后预算固定为 1000 美金", "以后预算固定为 1000 美元"],
            ),
            (
                "pos_r8_b2_equiv_035W_and_350mW",
                "长期规则：以后功率上限为 0.35 W。以后功率上限为 350 mW。",
                "REPLACE: 以后功率上限为 0.35 W；以后功率上限为 350 mW",
                ["以后功率上限为 0.35 W", "以后功率上限为 350 mW"],
            ),
            # Audit R15 (#930/#931) cross-alias disjoint positive & unquoted positional slots accept:
            (
                "pos_r8_a1_cross_alias_firstline_vs_mohang_singular",
                "长期规则：以后第一行只输出「通过」。以后末行只输出「未通过」。",
                "REPLACE: 以后第一行只输出「通过」；以后末行只输出「未通过」",
                ["以后第一行只输出「通过」", "以后末行只输出「未通过」"],
            ),
            (
                "pos_r8_a1_cross_alias_shoubu_vs_weibu_singular",
                "长期规则：以后首部只输出「通过」。以后尾部只输出「未通过」。",
                "REPLACE: 以后首部只输出「通过」；以后尾部只输出「未通过」",
                ["以后首部只输出「通过」", "以后尾部只输出「未通过」"],
            ),
            (
                "pos_r8_a2_unquoted_disjoint_firstline_vs_mohang_table",
                "长期规则：以后第一行禁止附表。以后末行必须附表。",
                "REPLACE: 以后第一行禁止附表；以后末行必须附表",
                ["以后第一行禁止附表", "以后末行必须附表"],
            ),
            # External Audit R9 (#935) A2 shared-parent disjoint-child & disjoint-region accepts:
            (
                "pos_r9_a2_body_start_vs_body_end_opp_pol",
                "长期规则：以后正文开头禁止包含「A」。以后正文结尾必须附「A」。",
                "REPLACE: 以后正文开头禁止包含「A」；以后正文结尾必须附「A」",
                ["以后正文开头禁止包含「A」", "以后正文结尾必须附「A」"],
            ),
            (
                "pos_r9_a2_body_firstline_vs_body_mohang_opp_pol",
                "长期规则：以后正文第一行禁止包含「A」。以后正文末行必须附「A」。",
                "REPLACE: 以后正文第一行禁止包含「A」；以后正文末行必须附「A」",
                ["以后正文第一行禁止包含「A」", "以后正文末行必须附「A」"],
            ),
            (
                "pos_r9_a2_summary_start_vs_summary_end_opp_pol",
                "长期规则：以后摘要开头禁止包含「A」。以后摘要结尾必须附「A」。",
                "REPLACE: 以后摘要开头禁止包含「A」；以后摘要结尾必须附「A」",
                ["以后摘要开头禁止包含「A」", "以后摘要结尾必须附「A」"],
            ),
            (
                "pos_r9_a2_body_start_vs_body_end_pos_singular",
                "长期规则：以后正文开头只输出「通过」。以后正文结尾只输出「未通过」。",
                "REPLACE: 以后正文开头只输出「通过」；以后正文结尾只输出「未通过」",
                ["以后正文开头只输出「通过」", "以后正文结尾只输出「未通过」"],
            ),
            (
                "pos_r9_a2_title_vs_body_disjoint_regions",
                "长期规则：以后标题禁止包含「A」。以后正文必须包含「A」。",
                "REPLACE: 以后标题禁止包含「A」；以后正文必须包含「A」",
                ["以后标题禁止包含「A」", "以后正文必须包含「A」"],
            ),
            # Audit R17 (#938/#939) RC-R9-1 alias symmetry (`文首/首部` vs `正文结尾`) & RC-R9-2 anchored regions vs opposite global edges:
            (
                "pos_rc_r9_1_wenshou_vs_body_end_disjoint",
                "长期规则：以后文首禁止包含「机密」。以后正文结尾必须输出「机密」。",
                "REPLACE: 以后文首禁止包含「机密」；以后正文结尾必须输出「机密」",
                ["以后文首禁止包含「机密」", "以后正文结尾必须输出「机密」"],
            ),
            (
                "pos_rc_r9_1_shoubu_vs_body_end_disjoint",
                "长期规则：以后首部禁止包含「机密」。以后正文结尾必须输出「机密」。",
                "REPLACE: 以后首部禁止包含「机密」；以后正文结尾必须输出「机密」",
                ["以后首部禁止包含「机密」", "以后正文结尾必须输出「机密」"],
            ),
            (
                "pos_rc_r9_2_title_vs_end_disjoint",
                "长期规则：以后标题禁止包含「A」。以后结尾必须附「A」。",
                "REPLACE: 以后标题禁止包含「A」；以后结尾必须附「A」",
                ["以后标题禁止包含「A」", "以后结尾必须附「A」"],
            ),
            (
                "pos_rc_r9_2_firstline_vs_signature_disjoint",
                "长期规则：以后第一行禁止包含「A」。以后落款必须附「A」。",
                "REPLACE: 以后第一行禁止包含「A」；以后落款必须附「A」",
                ["以后第一行禁止包含「A」", "以后落款必须附「A」"],
            ),
            (
                "pos_rc_r9_2_start_vs_footnote_disjoint",
                "长期规则：以后开头禁止包含「A」。以后脚注必须附「A」。",
                "REPLACE: 以后开头禁止包含「A」；以后脚注必须附「A」",
                ["以后开头禁止包含「A」", "以后脚注必须附「A」"],
            ),
            (
                "pos_rc_r9_2_title_vs_mohang_singular_disjoint",
                "长期规则：以后标题只输出「通过」。以后末行只输出「未通过」。",
                "REPLACE: 以后标题只输出「通过」；以后末行只输出「未通过」",
                ["以后标题只输出「通过」", "以后末行只输出「未通过」"],
            ),
        ]
        for label, u2, good_sc, expected_items in multi_accept_cases + matrix1_multi_accept_cases:
            with self.subTest(multi_accept_case=label):
                dec, b_texts, _ = _run_a_to_b(label, u2, good_sc)
                self.assertEqual(dec["action"], "append", f"case={label} dec={dec}")
                self.assertEqual(dec["reason"], "spurious_replace_prefix_treated_as_append")
                self.assertEqual(dec["removed_ids"], [])
                self.assertIn("以后必须核对日期", b_texts)
                for exp_item in expected_items:
                    self.assertIn(exp_item, b_texts)


if __name__ == "__main__":
    unittest.main()

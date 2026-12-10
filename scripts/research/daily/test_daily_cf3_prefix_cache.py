"""Formal pure-CPU production tests for CF3 prefix-cache projection & engine-arg alignment.

Exercises the REAL production entry (`study.Capture._restore` + `ProviderHistoryBridge` HTTP
handler) closing all 3 external audit blockers:
  1. Audit Fix #1 (Provenance-only stripping): archived complete `<uaea.runtime_facts.time>`
     record pasted verbatim inside a `role="user"` prompt is preserved verbatim (1 message,
     never 0), while genuine Host-injected prior blocks (`native_index.xml_source == "host"`
     or developer Host blocks) are replaced cleanly.
  2. Audit Fix #2 (Live authorized skills & LATEST permissions):
     - Skill body edit updates `rev` & description on the very next outbound request;
     - Skill revocation removes the skill from the very next outbound request;
     - Old broad `<permissions instructions>` followed by newer tightened `<permissions instructions>`
       emits ONLY the NEW tightened permission in the final outbound request;
     - `uaea.effective_capability_state` dynamically reflects real current permissions across
       both archived `s09` variants (T1 offline vs T8 web-enabled).
  3. Audit Fix #3 (Final-outbound binding of COMPACTION_PAIRED & arm="off" shadow proof):
     - Replays Stage D Attempt 4's real archived compaction turn
       (`session_20261204T075940Z/runs/turn-03-D3_continue_or_compact`) through the REAL
       `Capture` + `ProviderHistoryBridge` HTTP server;
     - Asserts `compaction-paired-audit.jsonl` `body_sha256` == `projection-proof`
       `body_sha256`/`final_outbound_sha256` == `actual-projected-request` wire SHA-256 ==
       `model-http-audit.jsonl` `forwarded_bytes_sha256`;
     - Asserts `summary_source_location` (`input[idx]`) points to the exact `input[idx]` of
       the compaction summary in the FINAL sent HTTP request;
     - Asserts `arm="off"` is verified on the FINAL sent HTTP request (`final_arm_off_verified`).
  4. Exact `chat_template.jinja:209` (`ns.last_user_idx`, `medium_effort`, `<think>` truncation)
     verification across all 4 shapes (Host-suffix turn, pure human turn, tool continuation,
     compaction `enable_thinking=False`) AND real `step1a_s09` `T6.R2 -> T7.R1 -> T7.R2 -> T8.R1`
     rendered prefix reuse (`>= 80%` aligned on `T7.R2 -> T8.R1`) through the formal production entry!

ZERO GPU access, ZERO `:8003` calls, ZERO writes outside `tempfile.TemporaryDirectory()`.
"""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[3]
DAILY = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(DAILY)]

import daily_cf3_projection as cf3  # noqa: E402
import study  # noqa: E402
from harness.native_context import NativeContextIndex  # noqa: E402
from harness.responses_bridge import ProviderHistoryBridge  # noqa: E402
from research.budget_policy import BudgetConfig, BudgetPolicy  # noqa: E402
from research.goal_lifecycle import (  # noqa: E402
    GuardedProjectionPolicy,
    build_pending_compaction_record,
)
from research.goal_view_condition import _wire_digest, verify_captured_turn  # noqa: E402

S09_RUNS = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user/step1a_s09/runs"
)
S10_TURN1 = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user/step1a_s10/runs/turn-20261205T162234-0f81f314"
)
STAGE_D_TURN3 = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/prefix-cache-align-trial-20261204/"
    "test_d_compaction/session_20261204T075940Z/runs/turn-03-D3_continue_or_compact"
)
OVERLAY_ROOT = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/goal-m3-reassociation-20261113T062312Z/overlay"
)
MODEL_ROOT = Path("/home/wqkan_wsl/uaea-n1x/models/nemotron-3.5-bolt-74b-24gb")
BOLT_BLOCK_SIZE = 2112


def _make_runtime_blocks(
    *,
    observed_at_utc: str = "2026-12-04T12:00:00Z",
    effective_state_id: str = "eff-state-1",
    user_text: str = "Check latest telemetry.",
    capability_state: dict[str, Any] | None = None,
) -> dict[str, dict[str, str]]:
    cap = capability_state or {
        "schema": "uaea.effective_capability_state.v0",
        "web_enabled": False,
        "tools": ["read_section", "goal_hypothesis"],
    }
    goal_view = {
        "schema": "uaea.goal_hypotheses.v0",
        "thread_id": "thr-cf3-test",
        "heads": [],
    }
    sem = {
        "schema": "uaea.semantic_projection.v0",
        "authority_contract": "uaea.semantic_authority.v0",
        "task_id": "task-cf3-test",
        "effective_state_id": effective_state_id,
        "thread_id": "thr-cf3-test",
    }
    ev = {
        "schema": "uaea.evidence_provenance.v0",
        "fetch_observations": [],
        "search_discoveries": [],
        "document_observations": [],
        "model_output_is_source_evidence": False,
        "workflow_completion_established": False,
    }
    tm = {
        "origin": "host_clock_at_context_projection",
        "observed_at_utc": observed_at_utc,
        "scope": "system_time_only_not_requested_as_of_or_source_coverage",
    }
    cur_req = {
        "schema": "uaea.current_user_request.v0",
        "input_id": "input:cf3-1",
        "text": user_text,
    }
    return {
        "uaea.runtime_facts.model": {
            "kind": "application",
            "value": json.dumps({"model": "nemotron-bolt-n1x"}, ensure_ascii=False),
        },
        "uaea.effective_capability_state": {
            "kind": "application",
            "value": json.dumps(cap, ensure_ascii=False, sort_keys=True),
        },
        "uaea.runtime_facts.time": {
            "kind": "application",
            "value": json.dumps(tm, ensure_ascii=False),
        },
        "uaea.evidence_provenance": {
            "kind": "application",
            "value": json.dumps(ev, ensure_ascii=False),
        },
        "uaea.semantic_state_projection": {
            "kind": "application",
            "value": json.dumps(sem, ensure_ascii=False),
        },
        "uaea.goal_hypotheses": {
            "kind": "untrusted",
            "value": json.dumps(goal_view, ensure_ascii=False),
        },
        "uaea.current_user_request": {
            "kind": "untrusted",
            "value": json.dumps(cur_req, ensure_ascii=False),
        },
    }


def _prior_goal_tool_def() -> dict[str, Any]:
    return json.loads((study.CODE / "actual-prior-tool-definition.json").read_text(encoding="utf-8"))


def _make_capture(
    out_dir: Path,
    *,
    upstream_url: str = "http://127.0.0.1:1",
    arm: str = "off",
    blocks: dict[str, dict[str, str]] | None = None,
    thread_id: str = "thr-cf3-test",
    native_index: NativeContextIndex | None = None,
) -> study.Capture:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "input.json").write_text(
        json.dumps({"text": "test", "received_at": "2026-12-04T12:00:00+08:00"}),
        encoding="utf-8",
    )
    study.ACTIVE = out_dir
    study.ARM = arm
    study.PHASE = "cf3_test"
    study.CPU = False
    study.POLICY = BudgetPolicy(
        BudgetConfig(
            soft_seconds=60.0,
            hard_seconds=300.0,
            no_progress_seconds=120.0,
            max_requests=6,
            max_compaction_requests=2,
            final_answer_wall_reserve_seconds=10.0,
        )
    )
    cap = study.Capture(
        upstream_url=upstream_url,
        journal_path=out_dir / "provider-history-decisions.jsonl",
        audit_path=out_dir / "model-http-audit.jsonl",
    )
    cap.web_specs = []
    cap.web_previous_text = ""
    cap.web_provider = None
    cap.web_excluded_providers = ()
    cap.first_web_tool = None
    if blocks is not None:
        cap.set_runtime_context(blocks, thread_id=thread_id, input_id="input:cf3-1")
    if native_index is not None:
        cap._native_context = native_index
    return cap


def _base_request(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "model": "nemotron-bolt-n1x",
        "instructions": "You are a helpful assistant.",
        "input": copy.deepcopy(items),
        "tools": [_prior_goal_tool_def()],
        "tool_choice": "auto",
    }


def _start_recording_upstream() -> tuple[HTTPServer, list[bytes]]:
    received_bodies: list[bytes] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            received_bodies.append(raw)
            payload = (
                b'event: response.completed\n'
                b'data: {"type":"response.completed","response":{"id":"resp_cf3_cpu","status":"completed","output":[]}}\n\n'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, received_bodies


class _StubGoalStore:
    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.seen_compaction_summary_hashes: set[str] = set()
        self.compaction_pairings: dict[str, Any] = {}
        self.compaction_closed_ids: set[str] = set()
        self.recorded_pairs: list[dict[str, Any]] = []

    def guarded_view(self, tid: str, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {"heads": []},
            {
                "projection_mode": "shadow_capture",
                "effective_wire_arm": "off",
                "projected_heads": [],
                "suppressed_heads": [],
                "turn_suppression_reasons": [],
                "thread_id": tid,
            },
        )

    def current_turn_index(self, tid: str) -> int:
        return 3

    def current_compaction_count(self, tid: str) -> int:
        return 0

    def visible(self, tid: str) -> list[dict[str, Any]]:
        return []

    def heads(self, tid: str) -> list[dict[str, Any]]:
        return []

    def record_compaction_paired(self, tid: str, pair: dict[str, Any]) -> None:
        self.compaction_closed_ids.add(pair["compaction_id"])
        self.recorded_pairs.append(copy.deepcopy(pair))


class TestCF3ProductionWiring(unittest.TestCase):
    """Formal production-entry tests closing Audit Blockers #1, #2, #3 + jinja & s09 reuse."""

    def test_audit_fix_1_provenance_only_stripping_through_real_capture(self) -> None:
        """Audit Fix #1: archived Host <uaea.runtime_facts.time> pasted verbatim in role='user'
        MUST survive verbatim (1 message, never 0) when provenance is unknown OR user, while
        genuine prior Host-injected blocks ARE cleanly replaced."""
        archived_time_json = json.dumps(
            {
                "origin": "host_clock_at_context_projection",
                "observed_at_utc": "2026-12-03T01:02:03Z",
                "scope": "system_time_only_not_requested_as_of_or_source_coverage",
                "host_provenance": "uaea_host_runtime_tail",
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        pasted_user_xml = f"<uaea.runtime_facts.time>\n{archived_time_json}\n</uaea.runtime_facts.time>"

        genuine_host_prior_xml = (
            "<uaea.runtime_facts.time>\n"
            + json.dumps(
                {
                    "origin": "host_clock_at_context_projection",
                    "observed_at_utc": "2026-12-04T00:00:01Z",
                    "scope": "system_time_only_not_requested_as_of_or_source_coverage",
                },
                ensure_ascii=False,
            )
            + "\n</uaea.runtime_facts.time>"
        )

        # Case A: provenance UNKNOWN (native_index is None) through REAL Capture._restore
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "runs" / "turn-01"
            cap = _make_capture(out, blocks=_make_runtime_blocks(observed_at_utc="2026-12-04T12:34:56Z"))
            try:
                user_msg = {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": pasted_user_xml}],
                }
                req = _base_request(
                    [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev prompt."}]},
                        # Prior developer Host block MUST be replaced
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": genuine_host_prior_xml}]},
                        # User pasting archived complete Host <uaea.runtime_facts.time> verbatim
                        user_msg,
                    ]
                )
                projected, _ = cap.restore_runtime_context(req, compact=False)
                # Verify verbatim user message survived (1 copy of the archived timestamp!)
                archived_hits = [
                    it for it in projected["input"]
                    if it.get("role") == "user"
                    and cf3._item_text(it).strip() == pasted_user_xml
                ]
                self.assertEqual(len(archived_hits), 1, "User-pasted archived Host XML MUST NOT be stripped!")
                # Verify stale prior developer block was replaced, leaving ONLY the new current Host time block
                stale_hits = [it for it in projected["input"] if "2026-12-04T00:00:01Z" in cf3._item_text(it)]
                self.assertEqual(len(stale_hits), 0, "Stale developer Host block must be replaced")
                fresh_hits = [it for it in projected["input"] if "2026-12-04T12:34:56Z" in cf3._item_text(it)]
                self.assertEqual(len(fresh_hits), 1, "Fresh Host time block must appear once")
            finally:
                cap.close()

        # Case B: WITH NativeContextIndex — genuine Host-injected role="user" block IS replaced,
        # while user-authored verbatim archived Host XML is preserved!
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rollout = tmp / "rollout.jsonl"
            tid = "thr-cf3-prov"
            host_item_wire = {
                "id": "msg_host_time_old",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": genuine_host_prior_xml}],
            }
            user_item_wire = {
                "id": "msg_user_pasted_time",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": pasted_user_xml}],
            }
            rollout_rows = [
                {"type": "session_meta", "payload": {"id": tid}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
                {
                    "type": "response_item",
                    "payload": {
                        **host_item_wire,
                        "internal_chat_message_metadata_passthrough": {
                            "turn_id": "turn-1",
                            "content_item_kinds": ["additional_content.uaea.runtime_facts.time"],
                        },
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        **user_item_wire,
                        "internal_chat_message_metadata_passthrough": {
                            "turn_id": "turn-1",
                            "content_item_kinds": ["user.text"],
                        },
                    },
                },
            ]
            rollout.write_text("\n".join(json.dumps(r) for r in rollout_rows) + "\n", encoding="utf-8")
            nidx = NativeContextIndex(rollout, tid)
            self.assertEqual(nidx.xml_source(host_item_wire, "uaea.runtime_facts.time"), "host")
            self.assertEqual(nidx.xml_source(user_item_wire, "uaea.runtime_facts.time"), "user")

            out = tmp / "runs" / "turn-02"
            cap = _make_capture(
                out,
                blocks=_make_runtime_blocks(observed_at_utc="2026-12-04T15:00:00Z"),
                thread_id=tid,
                native_index=nidx,
            )
            try:
                req = _base_request(
                    [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev prompt."}]},
                        host_item_wire,
                        user_item_wire,
                    ]
                )
                projected, _ = cap.restore_runtime_context(req, compact=False)
                # Genuine prior Host role="user" block WAS stripped
                self.assertFalse(
                    any("2026-12-04T00:00:01Z" in cf3._item_text(it) for it in projected["input"]),
                    "Genuine Host-provenance prior user block must be stripped",
                )
                # User-authored verbatim archived Host XML SURVIVED!
                self.assertEqual(
                    sum(1 for it in projected["input"] if cf3._item_text(it).strip() == pasted_user_xml),
                    1,
                    "User-authored verbatim archived Host XML must survive with native_index",
                )
                # Fresh current Host time block present once
                self.assertEqual(
                    sum(1 for it in projected["input"] if "2026-12-04T15:00:00Z" in cf3._item_text(it)),
                    1,
                )
            finally:
                cap.close()

    def test_audit_fix_2_live_skills_edit_revoke_latest_permissions_and_s09_capabilities(self) -> None:
        """Audit Fix #2: live skill body edit & revocation, LATEST tightened permissions winning
        over stale broad permissions, and dynamic s09 effective_capability_state variants."""
        with tempfile.TemporaryDirectory() as td:
            sess = Path(td) / "session_live"
            out = sess / "runs" / "turn-01"
            codex_skills = out / "codex-home" / "skills" / ".system"
            s_alpha = codex_skills / "alpha_skill"
            s_beta = codex_skills / "beta_skill"
            s_alpha.mkdir(parents=True)
            s_beta.mkdir(parents=True)
            (s_alpha / "SKILL.md").write_text("---\nname: alpha_skill\ndescription: Alpha v1\n---\nBody v1\n", encoding="utf-8")
            (s_beta / "SKILL.md").write_text("---\nname: beta_skill\ndescription: Beta v1\n---\nBeta body\n", encoding="utf-8")

            cap = _make_capture(out, blocks=_make_runtime_blocks())
            try:
                old_broad_perm = "<permissions instructions>\nFilesystem: workspace-write; Network: unrestricted\n</permissions instructions>"
                new_tight_perm = "<permissions instructions>\nFilesystem: read-only; Network: disabled\n</permissions instructions>"
                req = _base_request(
                    [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev prompt."}]},
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": (
                                "<skills_instructions>\n## Skills\n### Skill roots\n"
                                f"- `r0` = `{codex_skills}`\n"
                                "### Available skills\n"
                                "- alpha_skill: Alpha v1 (file: r0/alpha_skill/SKILL.md)\n"
                                "- beta_skill: Beta v1 (file: r0/beta_skill/SKILL.md)\n"
                                f"</skills_instructions>\n{old_broad_perm}"
                            )}],
                        },
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": new_tight_perm}],
                        },
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Run check."}]},
                    ]
                )

                # Request 1: both skills live, ONLY latest tightened permission emitted, root resolvable
                p1, _ = cap.restore_runtime_context(req, compact=False)
                dev_texts_1 = "\n".join(cf3._item_text(it) for it in p1["input"] if it.get("role") == "developer")
                self.assertIn("alpha_skill: Alpha v1", dev_texts_1)
                self.assertIn("beta_skill: Beta v1", dev_texts_1)
                self.assertIn("Filesystem: read-only; Network: disabled", dev_texts_1)
                self.assertNotIn("Filesystem: workspace-write; Network: unrestricted", dev_texts_1)
                self.assertEqual(dev_texts_1.count("<permissions instructions>"), 1)
                # Verify genuinely resolvable path on disk
                stable_root = (sess / "session-skills-root").resolve()
                self.assertIn(f"`r0` = `{stable_root}`", dev_texts_1)
                self.assertTrue((stable_root / "alpha_skill/SKILL.md").is_file())
                rev_v1 = hashlib.sha256((s_alpha / "SKILL.md").read_bytes()).hexdigest()[:12]
                self.assertIn(f"rev: {rev_v1}", dev_texts_1)

                # Request 2: Edit alpha_skill body AND revoke beta_skill -> next outbound reflects BOTH immediately!
                (s_alpha / "SKILL.md").write_text("---\nname: alpha_skill\ndescription: Alpha v2 edited\n---\nBody v2 changed\n", encoding="utf-8")
                (s_beta / "SKILL.md").unlink()
                s_beta.rmdir()
                p2, _ = cap.restore_runtime_context(req, compact=False)
                dev_texts_2 = "\n".join(cf3._item_text(it) for it in p2["input"] if it.get("role") == "developer")
                rev_v2 = hashlib.sha256((s_alpha / "SKILL.md").read_bytes()).hexdigest()[:12]
                self.assertNotEqual(rev_v1, rev_v2)
                self.assertIn("alpha_skill: Alpha v2 edited", dev_texts_2)
                self.assertIn(f"rev: {rev_v2}", dev_texts_2)
                self.assertNotIn("beta_skill", dev_texts_2)
                self.assertFalse((stable_root / "beta_skill/SKILL.md").exists())

                # Request 3 & 4: Dynamic uaea.effective_capability_state across real s09 T1 (offline) vs T8 (web-enabled)
                if S09_RUNS.is_dir():
                    s09_turns = sorted(p for p in S09_RUNS.iterdir() if p.is_dir())
                    t1_dir = s09_turns[0]
                    t8_dir = s09_turns[7]
                    t1_req = json.loads((t1_dir / "actual-projected-request-1.json").read_text(encoding="utf-8"))
                    t8_req = json.loads((t8_dir / "actual-projected-request-1.json").read_text(encoding="utf-8"))
                    cap_t1 = cf3.extract_host_application_blocks_from_request(t1_req)["uaea.effective_capability_state"]
                    cap_t8 = cf3.extract_host_application_blocks_from_request(t8_req)["uaea.effective_capability_state"]
                    self.assertNotEqual(cap_t1, cap_t8, "s09 T1 and T8 effective_capability_state must differ")

                    blk_t1 = _make_runtime_blocks(capability_state=json.loads(cap_t1))
                    cap.set_runtime_context(blk_t1, thread_id="thr-cf3-test", input_id="input:t1")
                    out_t1, _ = cap.restore_runtime_context(req, compact=False)
                    self.assertIn(
                        json.dumps(json.loads(cap_t1), ensure_ascii=False, sort_keys=True),
                        "\n".join(cf3._item_text(it) for it in out_t1["input"] if it.get("role") == "developer"),
                    )

                    blk_t8 = _make_runtime_blocks(capability_state=json.loads(cap_t8))
                    cap.set_runtime_context(blk_t8, thread_id="thr-cf3-test", input_id="input:t8")
                    out_t8, _ = cap.restore_runtime_context(req, compact=False)
                    self.assertIn(
                        json.dumps(json.loads(cap_t8), ensure_ascii=False, sort_keys=True),
                        "\n".join(cf3._item_text(it) for it in out_t8["input"] if it.get("role") == "developer"),
                    )
            finally:
                cap.close()

    def test_audit_fix_3_stage_d_compaction_replay_final_sha_and_shadow_binding(self) -> None:
        """Audit Fix #3: replay Stage D Attempt 4's archived compaction turn through the REAL
        Capture + ProviderHistoryBridge HTTP handler and verify exact triple SHA-256 identity,
        exact final `input[idx]` summary_source_location, and final arm='off' verification."""
        if not STAGE_D_TURN3.is_dir():
            self.skipTest(f"Archived Stage D turn-03 not present: {STAGE_D_TURN3}")

        archived_r2 = json.loads((STAGE_D_TURN3 / "actual-projected-request-2.json").read_text(encoding="utf-8"))
        archived_cpa = json.loads(
            (STAGE_D_TURN3 / "compaction-paired-audit.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )
        expected_summary = archived_cpa["raw_compaction_summary"]
        self.assertTrue(isinstance(expected_summary, str) and len(expected_summary) > 100)

        # Build raw pre-projection request matching Stage D Turn 3's post-compaction outbound input
        raw_items = [
            it for it in archived_r2["input"]
            if not (
                it.get("role") == "developer"
                and (cf3._item_tag(it) or "").startswith("uaea.")
            )
            and not (
                it.get("role") == "user"
                and (cf3._item_tag(it) or "").startswith("external_uaea.")
            )
        ]
        # Extract the real Host developer blocks from archived R2 and assemble live runtime blocks
        app_from_d3 = cf3.extract_host_application_blocks_from_request(archived_r2)
        blocks = _make_runtime_blocks()
        for k, v in app_from_d3.items():
            blocks[k] = {"kind": "application", "value": v}
        # Ensure semantic_state_projection has task_id/effective_state_id
        sem_obj = json.loads(blocks["uaea.semantic_state_projection"]["value"])
        tid = sem_obj.get("thread_id") or archived_cpa["thread_id"]

        upstream, received_bodies = _start_recording_upstream()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "runs" / "turn-03-replay"
                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=blocks, thread_id=tid)
                stub_store = _StubGoalStore(tid)
                cap.goal_store = stub_store
                cap.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap.goal_lock_mode = "shadow_capture"
                # Queue pending compaction record (without inline summary so Capture extracts from FINAL outbound!)
                pending = build_pending_compaction_record(
                    stub_store, tid, turn_id=archived_cpa["turn_id"], item_id=archived_cpa["item_id"],
                    policy=cap.goal_policy, turn_index=3, compactions_before=0,
                )
                stub_store.compaction_pairings[pending["compaction_id"]] = pending
                cap._queue_pending_compaction(pending)

                cap.start()
                try:
                    req_payload = {
                        "model": archived_r2["model"],
                        "instructions": archived_r2.get("instructions", ""),
                        "input": raw_items,
                        "tools": archived_r2.get("tools", [_prior_goal_tool_def()]),
                        "tool_choice": "auto",
                    }
                    raw_body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
                    u = urlparse(cap.base_url)
                    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                    conn.request("POST", "/v1/responses", body=raw_body, headers={"Content-Type": "application/json", "thread-id": tid})
                    resp = conn.getresponse()
                    _ = resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 200)
                finally:
                    cap.close()

                # 1. Exact HTTP wire bytes actually sent to upstream
                self.assertEqual(len(received_bodies), 1)
                sent_bytes = received_bodies[0]
                sent_sha = hashlib.sha256(sent_bytes).hexdigest()
                sent_obj = json.loads(sent_bytes.decode("utf-8"))

                # 2. actual-projected-request-1.json
                apr_obj = json.loads((out / "actual-projected-request-1.json").read_text(encoding="utf-8"))
                apr_sha = _wire_digest(apr_obj)

                # 3. model-http-audit.jsonl
                http_rows = [json.loads(l) for l in (out / "model-http-audit.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                prep = next(r for r in http_rows if r.get("event") == "request_prepared")
                http_sha = prep["forwarded_bytes_sha256"]

                # 4. projection-proof-1.json
                proof = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))

                # 5. compaction-paired-audit.jsonl
                cpa_rows = [json.loads(l) for l in (out / "compaction-paired-audit.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertEqual(len(cpa_rows), 1)
                cpa = cpa_rows[0]
                cpa_sha = cpa["post_compaction_first_outbound"]["body_sha256"]

                # ASSERT ALL 4 SHA-256 DIGESTS ARE IDENTICAL!
                self.assertEqual(cpa_sha, apr_sha, "compaction-paired-audit body_sha256 != actual-projected-request SHA-256")
                self.assertEqual(cpa_sha, sent_sha, "compaction-paired-audit body_sha256 != final sent HTTP SHA-256")
                self.assertEqual(cpa_sha, http_sha, "compaction-paired-audit body_sha256 != model-http-audit SHA-256")
                self.assertEqual(proof["body_sha256"], sent_sha)
                self.assertEqual(proof["final_outbound_sha256"], sent_sha)
                self.assertTrue(proof["final_arm_off_verified"])
                self.assertTrue(proof["cf3_projection"]["applied"])

                # ASSERT summary_source_location points to the EXACT input[idx] in the FINAL sent request!
                self.assertEqual(cpa["pairing_status"], "paired")
                self.assertTrue(cpa["summary_unmodified"])
                loc = cpa["summary_source_location"]
                self.assertRegex(loc, r"^input\[\d+\]$")
                idx = int(loc[len("input[") : -1])
                self.assertEqual(cf3._item_text(sent_obj["input"][idx]), expected_summary)
                # Also verify CF3 shifted static blocks to head so index differs from raw pre-CF3 input
                self.assertEqual(cf3._item_text(apr_obj["input"][idx]), expected_summary)

                # ASSERT formal verify_captured_turn (arm="off") passes on the FINAL captured turn!
                checks = verify_captured_turn(out, "off")
                self.assertEqual(len(checks), 1)
                self.assertTrue(checks[0]["valid"], checks[0])
                self.assertTrue(checks[0]["strict_off_verified"], checks[0])
        finally:
            upstream.shutdown()
            upstream.server_close()

    def test_chat_template_4_shapes_and_s09_rendered_prefix_reuse_via_formal_entry(self) -> None:
        """Verify chat_template.jinja:209 across all 4 shapes AND exact s09 T6.R2->T7.R1->T7.R2->T8.R1
        rendered prefix reuse (>= 80% aligned on T7.R2->T8.R1) through formal Capture._restore!"""
        if not (OVERLAY_ROOT.is_dir() and MODEL_ROOT.is_dir() and S09_RUNS.is_dir()):
            self.skipTest("Local overlay/model/s09 archive not present")
        if str(OVERLAY_ROOT) not in sys.path:
            sys.path.insert(0, str(OVERLAY_ROOT))
        from transformers import AutoTokenizer
        from vllm.entrypoints.openai.responses.protocol import ResponsesRequest
        from vllm.entrypoints.openai.responses.utils import construct_input_messages, construct_tool_dicts
        from vllm.renderers.hf import _consolidate_system_messages, _convert_developer_to_system

        tok = AutoTokenizer.from_pretrained(str(MODEL_ROOT), local_files_only=True, trust_remote_code=True)

        def render(payload: dict[str, Any]) -> tuple[str, list[int], list[dict[str, Any]]]:
            req = ResponsesRequest.model_validate(copy.deepcopy(payload))
            msgs = construct_input_messages(request_instructions=req.instructions, request_input=req.input)
            norm = []
            for m in msgs:
                m = copy.deepcopy(dict(m))
                c = m.get("content")
                if isinstance(c, list):
                    m["content"] = "\n".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in c)
                if m.get("tool_calls"):
                    for tc in m["tool_calls"]:
                        fn = tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                            try:
                                fn["arguments"] = json.loads(fn["arguments"])
                            except Exception:
                                pass
                norm.append(m)
            norm = _consolidate_system_messages(_convert_developer_to_system(norm))
            tools = construct_tool_dicts(req.tools, req.tool_choice) if req.tools else None
            ctk = dict(payload.get("chat_template_kwargs") or {})
            text = tok.apply_chat_template(norm, tools=tools, tokenize=False, add_generation_prompt=True, **ctk)
            ids = tok.encode(text, add_special_tokens=False)
            return text, ids, norm

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "runs" / "turn-shapes"
            cap = _make_capture(out, blocks=_make_runtime_blocks())
            try:
                # Shape 1: Host-suffix turn (Capture injects <external_uaea.current_user_request>)
                r1_in = _base_request(
                    [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Human prompt 1."}]},
                    ]
                )
                p_shape1, _ = cap.restore_runtime_context(r1_in, compact=False)
                t1, _, n1 = render(p_shape1)
                self.assertIn("{reasoning effort: efficient}", t1)
                self.assertEqual(n1[-1]["role"], "user")
                self.assertTrue(
                    n1[-1]["content"].startswith("[UAEA Host")
                    or "external_uaea.current_user_request" in n1[-1]["content"]
                )

                # Shape 2: Pure human turn (direct CF3 without trailing Host suffix -> human msg is last_user_idx)
                pure_req = {
                    "model": "nemotron-bolt-n1x",
                    "instructions": "You are helpful.",
                    "input": [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Pure human question?"}]},
                    ],
                    "chat_template_kwargs": {"enable_thinking": True, "medium_effort": True},
                }
                p_shape2, meta2 = cf3.project_request_cf3(pure_req, host_blocks=_make_runtime_blocks())
                self.assertEqual(meta2["mutable_placement"], "before_final_human_user")
                t2, _, n2 = render(p_shape2)
                self.assertEqual(n2[-1]["role"], "user")
                self.assertEqual(n2[-1]["content"], "Pure human question?")
                self.assertIn("Pure human question?\n\n{reasoning effort: efficient}", t2)

                # Shape 3: Tool continuation (ends with function_call_output, no Host suffix)
                tool_req = {
                    "model": "nemotron-bolt-n1x",
                    "instructions": "You are helpful.",
                    "input": [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Read section 1."}]},
                        {"type": "function_call", "call_id": "call_1", "name": "read_section", "arguments": '{"path":"a.md","section_index":1}'},
                        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'},
                    ],
                    "chat_template_kwargs": {"enable_thinking": True, "medium_effort": True},
                }
                p_shape3, meta3 = cf3.project_request_cf3(tool_req, host_blocks=_make_runtime_blocks())
                self.assertEqual(meta3["mutable_placement"], "tail_after_non_user")
                t3, _, _ = render(p_shape3)
                self.assertIn("{reasoning effort: efficient}", t3)

                # Shape 4: Compaction request (compact=True -> enable_thinking=False, zero <think> prompt, CF3 skipped)
                cap.set_compaction("turn-c", True)
                try:
                    c_in = {
                        "model": "nemotron-bolt-n1x",
                        "instructions": "Summarize cleanly.",
                        "input": [
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Earlier work."}]},
                        ],
                        "tools": [],
                    }
                    p_shape4, _ = cap.restore_runtime_context(c_in, compact=True)
                    self.assertEqual(p_shape4["chat_template_kwargs"], {"enable_thinking": False})
                    t4, _, _ = render(p_shape4)
                    self.assertIn("<think></think>", t4)
                    self.assertNotIn("{reasoning effort: efficient}", t4)
                finally:
                    cap.set_compaction("turn-c", False)
            finally:
                cap.close()

        # Exact s09 T6.R2 -> T7.R1 -> T7.R2 -> T8.R1 rendered prefix reuse through formal Capture._restore
        s09_turns = sorted(p for p in S09_RUNS.iterdir() if p.is_dir())
        t6_dir = s09_turns[5]
        t7_dir = s09_turns[6]
        t8_dir = s09_turns[7]
        chain_files = [
            ("T6.R2", t6_dir / "actual-projected-request-2.json"),
            ("T7.R1", t7_dir / "actual-projected-request-1.json"),
            ("T7.R2", t7_dir / "actual-projected-request-2.json"),
            ("T8.R1", t8_dir / "actual-projected-request-1.json"),
        ]
        rendered_ids: dict[str, list[int]] = {}
        with tempfile.TemporaryDirectory() as td:
            sess = Path(td) / "s09_chain"
            # Populate session-stable real skill root from archived s09 codex-home if present
            src_sys = t6_dir / "codex-home/skills"
            if src_sys.is_dir():
                cf3.sync_session_skills_root(src_sys, sess / "session-skills-root")

            for step_idx, (label, path) in enumerate(chain_files, 1):
                orig = json.loads(path.read_text(encoding="utf-8"))
                app_blks = cf3.extract_host_application_blocks_from_request(orig)
                blocks = _make_runtime_blocks()
                for k, v in app_blks.items():
                    blocks[k] = {"kind": "application", "value": v}
                # Strip original Host developer blocks + external_uaea.* so Capture._restore rebuilds cleanly
                raw_in = copy.deepcopy(orig)
                raw_in["input"] = [
                    it for it in orig["input"]
                    if not (it.get("role") == "developer" and (cf3._item_tag(it) or "").startswith("uaea."))
                    and not (it.get("role") == "user" and (cf3._item_tag(it) or "").startswith("external_uaea."))
                    and not (it.get("role") == "user" and cf3._item_text(it).strip().startswith("[UAEA Host"))
                ]
                # Preserve exact original external_uaea.* user items via blocks where present
                for it in orig["input"]:
                    tag = cf3._item_tag(it)
                    if it.get("role") == "user" and tag and tag.startswith("external_uaea."):
                        key = tag.removeprefix("external_")
                        blocks[key] = {"kind": "untrusted", "value": cf3._extract_envelope_body(cf3._item_text(it), tag)}

                out = sess / "runs" / f"step-{step_idx}-{label}"
                sem_obj = json.loads(blocks["uaea.semantic_state_projection"]["value"])
                cap = _make_capture(out, arm="off", blocks=blocks, thread_id=sem_obj.get("thread_id", "thr-s09"))
                cap.web_specs = [
                    {"name": t["name"], "description": t.get("description", ""), "inputSchema": t["parameters"]}
                    for t in raw_in.get("tools", []) if t.get("name") in study.WEB_NAMES
                ]
                try:
                    proj, _ = cap.restore_runtime_context(raw_in, compact=False)
                finally:
                    cap.close()
                _, ids, _ = render(proj)
                rendered_ids[label] = ids

        def lcp_aligned_pct(a: list[int], b: list[int]) -> tuple[int, int, float]:
            lcp = 0
            for x, y in zip(a, b):
                if x != y:
                    break
                lcp += 1
            aligned = (lcp // BOLT_BLOCK_SIZE) * BOLT_BLOCK_SIZE
            return lcp, aligned, (100.0 * aligned / len(b)) if b else 0.0

        lcp_62_71, al_62_71, pct_62_71 = lcp_aligned_pct(rendered_ids["T6.R2"], rendered_ids["T7.R1"])
        lcp_71_72, al_71_72, pct_71_72 = lcp_aligned_pct(rendered_ids["T7.R1"], rendered_ids["T7.R2"])
        lcp_72_81, al_72_81, pct_72_81 = lcp_aligned_pct(rendered_ids["T7.R2"], rendered_ids["T8.R1"])

        self.assertGreaterEqual(pct_62_71, 80.0, f"T6.R2->T7.R1 aligned hit too low: {pct_62_71:.2f}% ({al_62_71}/{len(rendered_ids['T7.R1'])})")
        self.assertGreaterEqual(pct_71_72, 65.0, f"T7.R1->T7.R2 aligned hit too low: {pct_71_72:.2f}% ({al_71_72}/{len(rendered_ids['T7.R2'])})")
        self.assertGreaterEqual(pct_72_81, 80.0, f"T7.R2->T8.R1 aligned hit must be >=80%, got {pct_72_81:.2f}% ({al_72_81}/{len(rendered_ids['T8.R1'])}, lcp={lcp_72_81})")


    def test_blocker_1_native_skills_allowlist_and_empty_announcement_via_http(self) -> None:
        """Audit Blocker #1 repro via formal HTTP entry:
        (a) Real s09 T8 4-skill native announcement + disk with 5th `review-agent` -> final outbound
            lists EXACTLY 4 skills (`review-agent` absent);
        (b) Removing skill source + explicit empty native announcement -> final outbound lists 0 skills
            (NEVER falls back to old cached session directory!)."""
        if not S09_RUNS.is_dir():
            self.skipTest("Archived step1a_s09 not present")

        s09_turns = sorted(p for p in S09_RUNS.iterdir() if p.is_dir())
        t8_dir = s09_turns[7]
        t8_req = json.loads((t8_dir / "actual-projected-request-1.json").read_text(encoding="utf-8"))
        # Extract the latest native <skills_instructions> block from real s09 T8 (announces 4 skills)
        t8_skills_dev = [
            it for it in t8_req["input"]
            if it.get("role") == "developer" and "<skills_instructions>" in cf3._item_text(it)
        ][-1]
        t8_skills_text = cf3._item_text(t8_skills_dev)
        self.assertIn("imagegen", t8_skills_text)
        self.assertIn("openai-docs", t8_skills_text)
        self.assertIn("skill-creator", t8_skills_text)
        self.assertIn("skill-installer", t8_skills_text)
        self.assertNotIn("review-agent", t8_skills_text)

        upstream, received_bodies = _start_recording_upstream()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
            with tempfile.TemporaryDirectory() as td:
                sess = Path(td) / "sess_blocker1"
                out = sess / "runs" / "turn-01"
                # Populate active codex-home/skills with ALL 5 disk dirs (including extra unannounced `review-agent`!)
                src_t8_skills = t8_dir / "codex-home/skills"
                dst_skills = out / "codex-home/skills"
                if src_t8_skills.is_dir():
                    import shutil
                    shutil.copytree(src_t8_skills, dst_skills)
                else:
                    for nm in ("imagegen", "openai-docs", "skill-creator", "skill-installer", "review-agent"):
                        d = dst_skills / ".system" / nm
                        d.mkdir(parents=True, exist_ok=True)
                        (d / "SKILL.md").write_text(f"---\nname: {nm}\ndescription: {nm} desc\n---\nbody\n", encoding="utf-8")
                self.assertTrue((dst_skills / ".system/review-agent/SKILL.md").is_file())

                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=_make_runtime_blocks())
                cap.start()
                try:
                    u = urlparse(cap.base_url)

                    # (a) Formal HTTP request carrying real s09 T8 4-skill native announcement
                    req_a = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            copy.deepcopy(t8_skills_dev),
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Summarize."}]},
                        ]
                    )
                    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                    conn.request("POST", "/v1/responses", body=json.dumps(req_a, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json", "thread-id": "thr-cf3-test"})
                    resp = conn.getresponse()
                    _ = resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 200)

                    sent_a = json.loads(received_bodies[-1].decode("utf-8"))
                    proof_a = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
                    dev_a = "\n".join(cf3._item_text(it) for it in sent_a["input"] if it.get("role") == "developer")
                    self.assertEqual(proof_a["cf3_projection"]["live_skills_count"], 4)
                    self.assertEqual(
                        sorted(proof_a["cf3_projection"]["live_skill_names"]),
                        ["imagegen", "openai-docs", "skill-creator", "skill-installer"],
                    )
                    self.assertNotIn("review-agent", dev_a)
                    self.assertFalse((sess / "session-skills-root/.system/review-agent/SKILL.md").exists())

                    # (b) Remove skill source on disk AND explicitly announce empty skill list -> MUST emit 0 skills!
                    import shutil
                    shutil.rmtree(dst_skills)
                    self.assertFalse(dst_skills.exists())
                    empty_skills_dev = {
                        "type": "message",
                        "role": "developer",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "<skills_instructions>\n## Skills\n### Available skills\n- (none)\n</skills_instructions>\n"
                                    "<permissions instructions>\nFilesystem: read-only; Network: disabled\n</permissions instructions>"
                                ),
                            }
                        ],
                    }
                    req_b = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            empty_skills_dev,
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue."}]},
                        ]
                    )
                    conn2 = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                    conn2.request("POST", "/v1/responses", body=json.dumps(req_b, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json", "thread-id": "thr-cf3-test"})
                    resp2 = conn2.getresponse()
                    _ = resp2.read()
                    conn2.close()
                    self.assertEqual(resp2.status, 200)

                    sent_b = json.loads(received_bodies[-1].decode("utf-8"))
                    proof_b = json.loads((out / "projection-proof-2.json").read_text(encoding="utf-8"))
                    dev_b = "\n".join(cf3._item_text(it) for it in sent_b["input"] if it.get("role") == "developer")
                    self.assertEqual(proof_b["cf3_projection"]["live_skills_count"], 0)
                    self.assertEqual(proof_b["cf3_projection"]["live_skill_names"], [])
                    for old_nm in ("imagegen", "openai-docs", "skill-creator", "skill-installer", "review-agent"):
                        self.assertNotIn(old_nm, dev_b)
                    self.assertIn("- (none)", dev_b)
                    self.assertIn("Filesystem: read-only; Network: disabled", dev_b)
                    self.assertEqual(list((sess / "session-skills-root").rglob("SKILL.md")), [])
                finally:
                    cap.close()
        finally:
            upstream.shutdown()
            upstream.server_close()

    def test_blocker_2_near_24kb_recovery_budget_trim_inherited_and_enforced_via_http(self) -> None:
        """Audit Blocker #2 + Issue A tail-first priority repro via formal HTTP entry:
        (a) When volatile tail (`uaea.recovery_sources` excerpt) is trimmable near 24,000 B,
            volatile tail trims FIRST while Token-0 static head `uaea.runtime_facts.model` SURVIVES,
            `compact-receipt-audit.jsonl` records the tail trim transparently, and final bytes <= 24,000 B;
        (b) When volatile tail is already exhausted (no trimmable tail bytes left), `daily_compact_receipts`
            trims `uaea.runtime_facts.model` cleanly as last resort, CF3 inherits it (never re-injects it),
            and final outbound Host/recovery JSON wire bytes <= 24,000 B."""
        fact = {
            "thread_id": "thr-cf3-test",
            "call_id": "call_compact_web_1",
            "tool": "web_search",
            "ok": True,
            "projection_omitted_results": 0,
            "query": "nemotron bolt hybrid mamba prefix cache",
            "results": [
                {
                    "source_id": "web_src_1",
                    "title": "Hybrid Mamba Align Report",
                    "url": "https://example.org/mamba-align",
                    "snippet": "Detailed empirical evidence snippet " + ("S" * 350),
                }
            ],
        }
        compacted_receipts = [(fact, "a" * 64, "b" * 64)]

        upstream, received_bodies = _start_recording_upstream()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"

            # --- Subtest (a): volatile tail trims FIRST; static head uaea.runtime_facts.model SURVIVES! ---
            blocks_tail = _make_runtime_blocks(user_text="Analyze compact recovery evidence.")
            blocks_tail["uaea.runtime_facts.model"] = {
                "kind": "application",
                "value": json.dumps({"model": "nemotron-bolt-n1x", "notes": "M" * 650}, ensure_ascii=False),
            }
            blocks_tail["uaea.runtime_facts.web_limits"] = {
                "kind": "application",
                "value": json.dumps({"limit": 10, "notes": "W" * 900}, ensure_ascii=False),
            }
            blocks_tail["uaea.recovery_sources"] = {
                "kind": "untrusted",
                "value": json.dumps([{"id": "src-1", "text": "X" * 16200}], ensure_ascii=False),
            }
            base_sz_a = len(json.dumps(ProviderHistoryBridge._render_blocks(blocks_tail), ensure_ascii=False).encode("utf-8"))
            delta_a = 23650 - base_sz_a
            blocks_tail["uaea.recovery_sources"]["value"] = json.dumps(
                [{"id": "src-1", "text": "X" * (16200 + delta_a)}], ensure_ascii=False
            )

            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "runs" / "turn-budget-tail-first"
                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=blocks_tail)
                cap.compacted_receipts = compacted_receipts
                cap.start()
                try:
                    u = urlparse(cap.base_url)
                    req = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Use recovered evidence."}]},
                        ]
                    )
                    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                    conn.request("POST", "/v1/responses", body=json.dumps(req, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json", "thread-id": "thr-cf3-test"})
                    resp = conn.getresponse()
                    _ = resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 200)
                finally:
                    cap.close()

                cra_a = json.loads((out / "compact-receipt-audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertTrue(
                    any(k.startswith("uaea.recovery_sources.text:") for k in cra_a["omitted_explanations"]),
                    f"Expected volatile recovery_sources trim first, got {cra_a['omitted_explanations']}",
                )
                self.assertNotIn("uaea.runtime_facts.model", cra_a["omitted_explanations"])
                self.assertLessEqual(cra_a["final_recovery_bytes"], 24000)

                sent_a = json.loads(received_bodies[-1].decode("utf-8"))
                sent_text_a = "\n".join(cf3._item_text(it) for it in sent_a["input"] if it.get("type", "message") == "message")
                self.assertIn("<uaea.runtime_facts.model>", sent_text_a, "Static head uaea.runtime_facts.model MUST survive when volatile tail covers budget!")
                self.assertIn("<uaea.runtime_facts.web_limits>", sent_text_a)
                self.assertIn("uaea.compacted_receipts.v1", sent_text_a)
                actual_host_a = cf3.measure_host_recovery_wire_bytes(sent_a["input"])
                self.assertLessEqual(actual_host_a, 24000)
                proof_a = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertIn("uaea.runtime_facts.model", proof_a["cf3_projection"]["static_head_keys"])
                self.assertIn("uaea.runtime_facts.web_limits", proof_a["cf3_projection"]["static_head_keys"])

            # --- Subtest (b): volatile tail EXHAUSTED -> uaea.runtime_facts.model trims cleanly as LAST RESORT & CF3 inherits it! ---
            blocks_last = _make_runtime_blocks(user_text="Analyze compact recovery evidence.")
            blocks_last["uaea.runtime_facts.model"] = {
                "kind": "application",
                "value": json.dumps({"model": "nemotron-bolt-n1x", "notes": "M" * 650}, ensure_ascii=False),
            }
            blocks_last["uaea.runtime_facts.web_limits"] = {
                "kind": "application",
                "value": json.dumps({"limit": 10, "notes": "W" * 900}, ensure_ascii=False),
            }
            blocks_last["uaea.runtime_facts.capabilities"] = {
                "kind": "application",
                "value": json.dumps({"caps": ["read_section"], "notes": "C" * 900}, ensure_ascii=False),
            }
            blocks_last["uaea.runtime_facts.interaction"] = {
                "kind": "application",
                "value": json.dumps({"mode": "cli", "notes": "I" * 900}, ensure_ascii=False),
            }
            blocks_last["uaea.runtime_facts.execution"] = {
                "kind": "application",
                "value": json.dumps({"contract": "shared", "notes": "E" * 900}, ensure_ascii=False),
            }
            # Put non-trimmable mandatory bytes in current_user_request so volatile tail is completely exhausted!
            blocks_last["uaea.current_user_request"] = {
                "kind": "untrusted",
                "value": json.dumps({"schema": "uaea.current_user_request.v0", "input_id": "input:cf3-1", "text": "U" * 16000}, ensure_ascii=False),
            }
            base_sz_b = len(json.dumps(ProviderHistoryBridge._render_blocks(blocks_last), ensure_ascii=False).encode("utf-8"))
            delta_b = 23650 - base_sz_b
            blocks_last["uaea.current_user_request"]["value"] = json.dumps(
                {"schema": "uaea.current_user_request.v0", "input_id": "input:cf3-1", "text": "U" * (16000 + delta_b)},
                ensure_ascii=False,
            )
            tuned_size = len(json.dumps(ProviderHistoryBridge._render_blocks(blocks_last), ensure_ascii=False).encode("utf-8"))
            self.assertGreaterEqual(tuned_size, 23500)
            self.assertLessEqual(tuned_size, 23850)

            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "runs" / "turn-budget-last-resort"
                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=blocks_last)
                cap.compacted_receipts = compacted_receipts
                cap.start()
                try:
                    u = urlparse(cap.base_url)
                    req = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Use recovered evidence."}]},
                        ]
                    )
                    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                    conn.request("POST", "/v1/responses", body=json.dumps(req, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json", "thread-id": "thr-cf3-test"})
                    resp = conn.getresponse()
                    _ = resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 200)
                finally:
                    cap.close()

                cra_rows = [json.loads(l) for l in (out / "compact-receipt-audit.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertEqual(len(cra_rows), 1)
                cra = cra_rows[0]
                self.assertIn("uaea.runtime_facts.model", cra["omitted_explanations"])
                self.assertLessEqual(cra["final_recovery_bytes"], 24000)

                sent_obj = json.loads(received_bodies[-1].decode("utf-8"))
                sent_text = "\n".join(cf3._item_text(it) for it in sent_obj["input"] if it.get("type", "message") == "message")
                self.assertNotIn("<uaea.runtime_facts.model>", sent_text, "Trimmed uaea.runtime_facts.model MUST NOT be re-injected by CF3!")
                self.assertIn("uaea.compacted_receipts.v1", sent_text)

                actual_host_bytes = cf3.measure_host_recovery_wire_bytes(sent_obj["input"])
                self.assertLessEqual(actual_host_bytes, 24000, f"Final outbound Host/recovery bytes {actual_host_bytes} > 24000!")
                self.assertEqual(actual_host_bytes, cra["final_recovery_bytes"])

                proof = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertEqual(proof["cf3_projection"]["final_host_recovery_bytes"], actual_host_bytes)
                self.assertIn("uaea.runtime_facts.model", proof["cf3_projection"]["inherited_omitted_keys"])
        finally:
            upstream.shutdown()
            upstream.server_close()

    def test_edge_case_1_user_quote_background_preserved_and_contract_never_dropped_via_http(self) -> None:
        """Audit Edge Case #1 repro via formal HTTP entry + bind_thread_rollout near 24,000 B:
        A `role="user"` quote carrying `<external_uaea.semantic_interpretations>` with a `background`
        field (bound as `user.text` in rollout via `bind_thread_rollout`) MUST survive byte-for-byte
        identical (no `background_omitted_for_budget`), `<uaea.host_mutable_contract>` MUST remain
        present, AND Host-injected recovery wire bytes MUST be <= 24,000 B."""
        tid = "thr-edge1-userquote"
        user_quote_payload = {
            "schema": "uaea.semantic_interpretations.v0",
            "background": "USER_QUOTED_BACKGROUND_DO_NOT_MUTATE_" + ("Q" * 1800),
            "note": "verbatim user quote",
        }
        user_quote_xml = (
            "<external_uaea.semantic_interpretations>\n"
            + json.dumps(user_quote_payload, ensure_ascii=False)
            + "\n</external_uaea.semantic_interpretations>"
        )
        user_item_wire = {
            "id": "msg_user_quoted_bg_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": user_quote_xml}],
        }

        # Build near-24,000 B Host blocks (with a large Host semantic_interpretations.background & recovery_sources)
        blocks = _make_runtime_blocks(user_text="Compare quoted background vs live host state.")
        blocks["uaea.semantic_interpretations"] = {
            "kind": "untrusted",
            "value": json.dumps({"background": "H" * 1200, "current": "host_state"}, ensure_ascii=False),
        }
        blocks["uaea.runtime_facts.model"] = {
            "kind": "application",
            "value": json.dumps({"model": "nemotron-bolt-n1x", "pad": "M" * 600}, ensure_ascii=False),
        }
        blocks["uaea.recovery_sources"] = {
            "kind": "untrusted",
            "value": json.dumps({"sources": [{"id": "s1", "text": "R" * 17000}]}, ensure_ascii=False),
        }
        base_sz = len(json.dumps(ProviderHistoryBridge._render_blocks(blocks), ensure_ascii=False).encode("utf-8"))
        delta = 23850 - base_sz
        blocks["uaea.recovery_sources"]["value"] = json.dumps(
            {"sources": [{"id": "s1", "text": "R" * (17000 + delta)}]}, ensure_ascii=False
        )
        tuned = len(json.dumps(ProviderHistoryBridge._render_blocks(blocks), ensure_ascii=False).encode("utf-8"))
        self.assertGreaterEqual(tuned, 23750)
        self.assertLessEqual(tuned, 23950)

        upstream, received_bodies = _start_recording_upstream()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "runs" / "turn-edge1"
                codex_home = out / "codex-home"
                sessions_dir = codex_home / "sessions"
                sessions_dir.mkdir(parents=True, exist_ok=True)
                rollout = sessions_dir / "rollout-edge1.jsonl"
                rollout_rows = [
                    {"type": "session_meta", "payload": {"id": tid}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-edge1"}},
                    {
                        "type": "response_item",
                        "payload": {
                            **user_item_wire,
                            "internal_chat_message_metadata_passthrough": {
                                "turn_id": "turn-edge1",
                                "content_item_kinds": ["user.text"],
                            },
                        },
                    },
                ]
                rollout.write_text("\n".join(json.dumps(r) for r in rollout_rows) + "\n", encoding="utf-8")

                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=blocks, thread_id=tid)
                cap.bind_thread_rollout(tid, str(rollout), codex_home)
                self.assertEqual(
                    cap._native_context.xml_source(user_item_wire, "uaea.semantic_interpretations"),
                    "user",
                )
                cap.start()
                try:
                    u = urlparse(cap.base_url)
                    req = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            copy.deepcopy(user_item_wire),
                        ]
                    )
                    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                    conn.request("POST", "/v1/responses", body=json.dumps(req, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json", "thread-id": tid})
                    resp = conn.getresponse()
                    _ = resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 200)
                finally:
                    cap.close()

                self.assertEqual(len(received_bodies), 1)
                sent = json.loads(received_bodies[0].decode("utf-8"))

                # (a) User-origin quote MUST survive byte-for-byte identical!
                matched_user_items = [it for it in sent["input"] if it.get("id") == "msg_user_quoted_bg_1"]
                self.assertEqual(len(matched_user_items), 1)
                self.assertEqual(cf3._item_text(matched_user_items[0]), user_quote_xml)
                self.assertIn("USER_QUOTED_BACKGROUND_DO_NOT_MUTATE_", cf3._item_text(matched_user_items[0]))
                self.assertNotIn("background_omitted_for_budget", cf3._item_text(matched_user_items[0]))

                # (b) <uaea.host_mutable_contract> MUST remain present!
                dev_texts = "\n".join(cf3._item_text(it) for it in sent["input"] if it.get("role") == "developer")
                self.assertIn("<uaea.host_mutable_contract>", dev_texts)

                # (c) Final Host-injected recovery bytes <= 24,000 B!
                proof = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertLessEqual(proof["cf3_projection"]["final_host_recovery_bytes"], 24000)
                self.assertNotIn(cf3.HOST_MUTABLE_CONTRACT_KEY, proof["cf3_projection"]["budget_trimmed_keys"])
        finally:
            upstream.shutdown()
            upstream.server_close()

    def test_edge_case_2_continuation_without_skills_instructions_never_scans_disk_via_http(self) -> None:
        """Audit Edge Case #2 repro via formal HTTP entry:
        Req 1 announces 4 skills (`review-agent` on disk) -> outbound 4 skills;
        Req 2 carries tightened `<permissions instructions>` with NO `<skills_instructions>`
              -> outbound STILL 4 skills (`review-agent` absent) + tightened permissions;
        Req 3 explicit empty `<skills_instructions>` -> outbound 0 skills (`- (none)`)."""
        if not S09_RUNS.is_dir():
            self.skipTest("Archived step1a_s09 not present")

        s09_turns = sorted(p for p in S09_RUNS.iterdir() if p.is_dir())
        t8_dir = s09_turns[7]
        t8_req = json.loads((t8_dir / "actual-projected-request-1.json").read_text(encoding="utf-8"))
        t8_skills_dev = [
            it for it in t8_req["input"]
            if it.get("role") == "developer" and "<skills_instructions>" in cf3._item_text(it)
        ][-1]

        upstream, received_bodies = _start_recording_upstream()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
            with tempfile.TemporaryDirectory() as td:
                sess = Path(td) / "sess_edge2"
                out = sess / "runs" / "turn-01"
                dst_skills = out / "codex-home/skills"
                src_t8_skills = t8_dir / "codex-home/skills"
                if src_t8_skills.is_dir():
                    import shutil
                    shutil.copytree(src_t8_skills, dst_skills)
                else:
                    for nm in ("imagegen", "openai-docs", "skill-creator", "skill-installer", "review-agent"):
                        d = dst_skills / ".system" / nm
                        d.mkdir(parents=True, exist_ok=True)
                        (d / "SKILL.md").write_text(f"---\nname: {nm}\ndescription: {nm} desc\n---\nbody\n", encoding="utf-8")
                self.assertTrue((dst_skills / ".system/review-agent/SKILL.md").is_file())

                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=_make_runtime_blocks())
                cap.start()
                try:
                    u = urlparse(cap.base_url)

                    def post(req_obj: dict[str, Any]) -> dict[str, Any]:
                        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                        conn.request(
                            "POST", "/v1/responses",
                            body=json.dumps(req_obj, ensure_ascii=False).encode("utf-8"),
                            headers={"Content-Type": "application/json", "thread-id": "thr-cf3-test"},
                        )
                        r = conn.getresponse()
                        _ = r.read()
                        conn.close()
                        self.assertEqual(r.status, 200)
                        return json.loads(received_bodies[-1].decode("utf-8"))

                    # Req 1: announces 4 skills (review-agent on disk) -> outbound 4 skills
                    req1 = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            copy.deepcopy(t8_skills_dev),
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Step 1."}]},
                        ]
                    )
                    sent1 = post(req1)
                    p1 = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
                    self.assertEqual(p1["cf3_projection"]["live_skills_count"], 4)
                    self.assertNotIn("review-agent", "\n".join(cf3._item_text(it) for it in sent1["input"] if it.get("role") == "developer"))

                    # Req 2: continuation with tightened <permissions instructions> and NO <skills_instructions>!
                    tight_perm = "<permissions instructions>\nFilesystem: read-only; Network: disabled; Strict: true\n</permissions instructions>"
                    req2 = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": tight_perm}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Step 2 continuation."}]},
                        ]
                    )
                    sent2 = post(req2)
                    p2 = json.loads((out / "projection-proof-2.json").read_text(encoding="utf-8"))
                    dev2 = "\n".join(cf3._item_text(it) for it in sent2["input"] if it.get("role") == "developer")
                    self.assertEqual(p2["cf3_projection"]["live_skills_count"], 4)
                    self.assertEqual(
                        sorted(p2["cf3_projection"]["live_skill_names"]),
                        ["imagegen", "openai-docs", "skill-creator", "skill-installer"],
                    )
                    self.assertNotIn("review-agent", dev2)
                    self.assertIn("Strict: true", dev2)

                    # Req 3: explicit empty <skills_instructions> -> outbound 0 skills
                    req3 = _base_request(
                        [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Root dev."}]},
                            {
                                "type": "message",
                                "role": "developer",
                                "content": [{"type": "input_text", "text": "<skills_instructions>\n## Skills\n### Available skills\n- (none)\n</skills_instructions>\n" + tight_perm}],
                            },
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Step 3."}]},
                        ]
                    )
                    sent3 = post(req3)
                    p3 = json.loads((out / "projection-proof-3.json").read_text(encoding="utf-8"))
                    dev3 = "\n".join(cf3._item_text(it) for it in sent3["input"] if it.get("role") == "developer")
                    self.assertEqual(p3["cf3_projection"]["live_skills_count"], 0)
                    self.assertEqual(p3["cf3_projection"]["live_skill_names"], [])
                    for nm in ("imagegen", "openai-docs", "skill-creator", "skill-installer", "review-agent"):
                        self.assertNotIn(nm, dev3)
                    self.assertIn("- (none)", dev3)
                finally:
                    cap.close()
        finally:
            upstream.shutdown()
            upstream.server_close()

    def test_s10_turn1_req1_req2_replay_preserves_static_head_and_improves_prefix_hit(self) -> None:
        """Issue A regression via formal HTTP entry on real unmodified step1a_s10 Turn 1 Req 1 & Req 2:
        Reconstruct exact pre-trim Host recovery snapshots for Req 1 & Req 2 (including 5 web_fetch
        recovery_sources + semantic_interpretations.background + all 9 static head <uaea.*> blocks),
        post both through real Capture + ProviderHistoryBridge HTTP server, and assert:
          1. `uaea.runtime_facts.model` AND `uaea.runtime_facts.web_limits` stay intact in `static_head_keys` on Req 2;
          2. `final_host_recovery_bytes <= 24000` on BOTH Req 1 and Req 2 (volatile tail trimmed first);
          3. Rendered Bolt token prefix match (`Req 1 -> Req 2`) strictly exceeds old `4,224` tokens!"""
        if not (S10_TURN1.is_dir() and OVERLAY_ROOT.is_dir() and MODEL_ROOT.is_dir()):
            self.skipTest("Archived step1a_s10 Turn 1 / overlay / model not present")
        if str(OVERLAY_ROOT) not in sys.path:
            sys.path.insert(0, str(OVERLAY_ROOT))
        from transformers import AutoTokenizer
        from vllm.entrypoints.openai.responses.protocol import ResponsesRequest
        from vllm.entrypoints.openai.responses.utils import construct_input_messages, construct_tool_dicts
        from vllm.renderers.hf import _consolidate_system_messages, _convert_developer_to_system

        tok = AutoTokenizer.from_pretrained(str(MODEL_ROOT), local_files_only=True, trust_remote_code=True)

        def render_ids(payload: dict[str, Any]) -> list[int]:
            req = ResponsesRequest.model_validate(copy.deepcopy(payload))
            msgs = construct_input_messages(request_instructions=req.instructions, request_input=req.input)
            norm = []
            for m in msgs:
                m = copy.deepcopy(dict(m))
                c = m.get("content")
                if isinstance(c, list):
                    m["content"] = "\n".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in c)
                if m.get("tool_calls"):
                    for tc in m["tool_calls"]:
                        fn = tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                            try:
                                fn["arguments"] = json.loads(fn["arguments"])
                            except Exception:
                                pass
                norm.append(m)
            norm = _consolidate_system_messages(_convert_developer_to_system(norm))
            tools = construct_tool_dicts(req.tools, req.tool_choice) if req.tools else None
            ctk = dict(payload.get("chat_template_kwargs") or {})
            text = tok.apply_chat_template(norm, tools=tools, tokenize=False, add_generation_prompt=True, **ctk)
            return tok.encode(text, add_special_tokens=False)

        r1_arch = json.loads((S10_TURN1 / "actual-projected-request-1.json").read_text(encoding="utf-8"))
        r2_arch = json.loads((S10_TURN1 / "actual-projected-request-2.json").read_text(encoding="utf-8"))

        def extract_blocks(arch: dict[str, Any], *, fallback_app: dict[str, str] | None = None) -> dict[str, dict[str, str]]:
            blks: dict[str, dict[str, str]] = {}
            app = cf3.extract_host_application_blocks_from_request(arch)
            if fallback_app:
                for k, v in fallback_app.items():
                    app.setdefault(k, v)
            for k, v in app.items():
                if k != cf3.HOST_MUTABLE_CONTRACT_KEY:
                    blks[k] = {"kind": "application", "value": v}
            for it in arch["input"]:
                tag = cf3._item_tag(it)
                if not tag:
                    continue
                if it.get("role") == "user" and tag in cf3.MUTABLE_HOST_KEY_SET:
                    blks[tag] = {"kind": "application", "value": cf3._extract_envelope_body(cf3._item_text(it), tag)}
                elif it.get("role") == "user" and tag.startswith("external_uaea."):
                    blks[tag.removeprefix("external_")] = {
                        "kind": "untrusted",
                        "value": cf3._extract_envelope_body(cf3._item_text(it), tag),
                    }
            blks["uaea.goal_hypotheses"] = {
                "kind": "untrusted",
                "value": json.dumps({"schema": "uaea.goal_hypotheses.v0", "thread_id": "01a2454c-51db-78d2-8c1d-370280eb14d7", "heads": []}, ensure_ascii=False),
            }
            return blks

        r1_app = cf3.extract_host_application_blocks_from_request(r1_arch)
        blks1 = extract_blocks(r1_arch)
        # Reconstruct pre-trim Req 2 blocks: restore uaea.runtime_facts.model & web_limits from Req 1 + background!
        blks2 = extract_blocks(r2_arch, fallback_app=r1_app)
        sem_interp_1 = json.loads(blks1["uaea.semantic_interpretations"]["value"])
        if "background" in sem_interp_1:
            sem_interp_2 = json.loads(blks2["uaea.semantic_interpretations"]["value"])
            sem_interp_2.pop("background_omitted_for_budget", None)
            sem_interp_2["background"] = sem_interp_1["background"]
            blks2["uaea.semantic_interpretations"]["value"] = json.dumps(sem_interp_2, ensure_ascii=False)

        def strip_host_for_raw(arch: dict[str, Any]) -> dict[str, Any]:
            raw = copy.deepcopy(arch)
            raw["input"] = [
                it for it in arch["input"]
                if not (it.get("role") == "developer" and (cf3._item_tag(it) or "").startswith("uaea."))
                and not (it.get("role") == "user" and (cf3._item_tag(it) or "") in cf3.MUTABLE_HOST_KEY_SET)
                and not (it.get("role") == "user" and (cf3._item_tag(it) or "").startswith("external_uaea."))
                and not (it.get("role") == "user" and cf3._item_text(it).strip().startswith("[UAEA Host"))
            ]
            return raw

        raw1 = strip_host_for_raw(r1_arch)
        raw2 = strip_host_for_raw(r2_arch)

        upstream, received_bodies = _start_recording_upstream()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
            with tempfile.TemporaryDirectory() as td:
                sess = Path(td) / "sess_s10_replay"
                out = sess / "runs" / "turn-01"
                src_skills = S10_TURN1 / "codex-home/skills"
                if src_skills.is_dir():
                    import shutil
                    shutil.copytree(src_skills, out / "codex-home/skills")

                tid = "01a2454c-51db-78d2-8c1d-370280eb14d7"
                cap = _make_capture(out, upstream_url=upstream_url, arm="off", blocks=blks1, thread_id=tid)
                cap.session_skill_root = sess / "session-skills-root"
                cap.web_specs = [
                    {"name": t["name"], "description": t.get("description", ""), "inputSchema": t["parameters"]}
                    for t in raw1.get("tools", []) if t.get("name") in study.WEB_NAMES
                ]
                cap.start()
                try:
                    u = urlparse(cap.base_url)

                    def post(req_obj: dict[str, Any]) -> dict[str, Any]:
                        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=15)
                        conn.request(
                            "POST", "/v1/responses",
                            body=json.dumps(req_obj, ensure_ascii=False).encode("utf-8"),
                            headers={"Content-Type": "application/json", "thread-id": tid},
                        )
                        r = conn.getresponse()
                        _ = r.read()
                        conn.close()
                        self.assertEqual(r.status, 200)
                        return json.loads(received_bodies[-1].decode("utf-8"))

                    sent1 = post(raw1)
                    cap.set_runtime_context(blks2, thread_id=tid, input_id="input:1752718d-edbc-40cd-acac-f84815f2d01a")
                    sent2 = post(raw2)
                finally:
                    cap.close()

                proof1 = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
                proof2 = json.loads((out / "projection-proof-2.json").read_text(encoding="utf-8"))
                cf3_1 = proof1["cf3_projection"]
                cf3_2 = proof2["cf3_projection"]

                # 1. Static head uaea.runtime_facts.model AND web_limits MUST survive intact on Req 2!
                self.assertIn("uaea.runtime_facts.model", cf3_2["static_head_keys"])
                self.assertIn("uaea.runtime_facts.web_limits", cf3_2["static_head_keys"])
                self.assertEqual(cf3_1["static_head_keys"], cf3_2["static_head_keys"])
                self.assertNotIn("uaea.runtime_facts.model", cf3_2["budget_trimmed_keys"])
                self.assertNotIn("uaea.runtime_facts.web_limits", cf3_2["budget_trimmed_keys"])

                # 2. Final Host recovery bytes <= 24,000 B on both requests!
                self.assertLessEqual(cf3_1["final_host_recovery_bytes"], 24000)
                self.assertLessEqual(cf3_2["final_host_recovery_bytes"], 24000)
                self.assertEqual(cf3.measure_host_recovery_wire_bytes(sent2["input"]), cf3_2["final_host_recovery_bytes"])

                # 3. Exact rendered Bolt token prefix match dramatically beats old 4,224 tokens!
                ids1 = render_ids(sent1)
                ids2 = render_ids(sent2)
                lcp = 0
                for a, b in zip(ids1, ids2):
                    if a != b:
                        break
                    lcp += 1
                aligned = (lcp // BOLT_BLOCK_SIZE) * BOLT_BLOCK_SIZE
                self.assertGreater(aligned, 4224, f"Expected aligned prefix > 4224, got aligned={aligned} (lcp={lcp})")
                self.assertGreaterEqual(aligned, 8448, f"Expected >= 4 Bolt blocks (8448 tokens), got aligned={aligned} (lcp={lcp})")
        finally:
            upstream.shutdown()
            upstream.server_close()


class AuditGuardrail5ExposureAndBoundariesTests(unittest.TestCase):
    """Gate G1-C1..C6 & Guardrail 5: 3-stage exposure proof, 3-class outbound verification, and all 5 boundary paths."""

    def test_g1_c1_to_c6_three_stage_exposure_proof_and_all_five_boundary_paths(self) -> None:
        import daily_goal_sidecar as sidecar
        from research.goal_continuity import ContinuityJournal
        from research.goal_lifecycle import GuardedProjectionPolicy, build_paired_compaction_record
        from test_daily_goal_lifecycle import _append_turn, _make_native_and_candidate

        def _rt_blocks(tid: str, input_id: str, user_text: str) -> dict[str, dict[str, str]]:
            blks = _make_runtime_blocks(user_text=user_text)
            for k in ("uaea.goal_hypotheses", "uaea.semantic_state_projection"):
                obj = json.loads(blks[k]["value"])
                obj["thread_id"] = tid
                blks[k]["value"] = json.dumps(obj, ensure_ascii=False)
            cur = json.loads(blks["uaea.current_user_request"]["value"])
            cur["input_id"] = input_id
            blks["uaea.current_user_request"]["value"] = json.dumps(cur, ensure_ascii=False)
            return blks

        def _req(user_text: str) -> dict[str, Any]:
            return _base_request([{"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_text}]}])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tid = "thr-g5-exp"

            # --- Path 1: Mid-turn R1 (zero exposure -> 0 B) -> compaction -> R2 (exposure hit -> projects + 3-stage proof!) ---
            out1 = root / "p1_midturn"
            out1.mkdir(parents=True)
            with ContinuityJournal(out1 / "profile", create=True) as st1:
                cid1, ev1 = _make_native_and_candidate(
                    out1, thread_id=tid, turn_id="t1", call_id="c1", input_id="in1",
                    text="Build liquidity model.", quote="liquidity model", hypothesis="Liquidity model", horizon="open",
                )
                st1.append("EVENT", ev1)
                _append_turn(st1, tid, "t1", "in1")

                cap1 = _make_capture(out1, arm="off", blocks=_rt_blocks(tid, "in1", "R1 prompt"), thread_id=tid)
                cap1.goal_store = st1
                cap1.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap1.goal_lock_mode = None
                cap1.goal_sidecar_enabled = True
                cap1.cf3_enabled = True

                q_r1, _ = cap1._restore(_req("R1 prompt"))
                p_r1 = json.loads((out1 / "projection-proof-1.json").read_text(encoding="utf-8"))
                g_r1 = p_r1["goal_exposure_proof"]
                self.assertFalse(g_r1["stage_a_exposure"]["exposure_condition"])
                self.assertFalse(g_r1["stage_a_exposure"]["exposure_gate_triggered"])
                self.assertEqual(g_r1["stage_c_post_cf3_outbound"]["effective_wire_arm"], "off")
                self.assertEqual(g_r1["stage_c_post_cf3_outbound"]["projected_goal_bytes"], 0)
                self.assertIsNone(g_r1["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"])

                # Mid-turn compaction occurs -> R2 triggers compactions_total >= 1!
                pair = build_paired_compaction_record(st1, tid, raw_summary="Compacted mid-turn", turn_index=1)
                st1.record_compaction(tid, pair)
                q_r2, _ = cap1._restore(_req("R2 after compaction"))
                p_r2 = json.loads((out1 / "projection-proof-2.json").read_text(encoding="utf-8"))
                g_r2 = p_r2["goal_exposure_proof"]
                self.assertTrue(g_r2["stage_a_exposure"]["exposure_condition"])
                self.assertTrue(g_r2["stage_a_exposure"]["exposure_gate_triggered"])
                self.assertIn("compactions_total>=1", g_r2["stage_a_exposure"]["exposure_gate_reasons"])
                self.assertEqual(g_r2["stage_b_pre_budget_candidates"]["active_ids"], [cid1])
                self.assertEqual(g_r2["stage_c_post_cf3_outbound"]["effective_wire_arm"], "on")
                self.assertGreater(g_r2["stage_c_post_cf3_outbound"]["projected_goal_bytes"], 0)
                self.assertEqual(g_r2["stage_c_post_cf3_outbound"]["projected_active_ids"], [cid1])
                self.assertEqual(len(g_r2["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"]), 64)
                # Confirm SHA matches actual Host-owned outbound item in q_r2!
                g_idx = p_r2["final_outbound_goal_audit"]["host_goal_item_indices"]
                expected_sha = hashlib.sha256(json.dumps([q_r2["input"][i] for i in g_idx], ensure_ascii=False).encode("utf-8")).hexdigest()
                self.assertEqual(g_r2["stage_c_post_cf3_outbound"]["projected_goal_block_sha256"], expected_sha)
                exp_rows = [json.loads(l) for l in (out1 / "goal-projection-exposure.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertEqual(len(exp_rows), 2)

            # --- Path 2: Exact 99,999 B vs 100,000 B threshold (zero compactions, age 0) ---
            out2 = root / "p2_bytes"
            out2.mkdir(parents=True)
            with ContinuityJournal(out2 / "profile", create=True) as st2:
                cid2, ev2 = _make_native_and_candidate(
                    out2, thread_id=tid, turn_id="t1", call_id="c1", input_id="in1",
                    text="Analyze threshold.", quote="Analyze threshold", hypothesis="Threshold test", horizon="open",
                )
                st2.append("EVENT", ev2)
                _append_turn(st2, tid, "t1", "in1")
                cap2 = _make_capture(out2, arm="off", blocks=_rt_blocks(tid, "in1", "Short"), thread_id=tid)
                cap2.goal_store = st2
                cap2.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap2.goal_lock_mode = None
                cap2.goal_sidecar_enabled = True
                cap2.cf3_enabled = True

                # Probe base pre-goal bytes then pad user message to exact 99,999 B and 100,000 B
                cap2._restore(_req("probe"))
                p_probe = json.loads((out2 / "projection-proof-1.json").read_text(encoding="utf-8"))
                base_b = p_probe["goal_exposure_proof"]["stage_a_exposure"]["pre_goal_input_bytes"]
                pad_99999 = "A" * (99_999 - base_b + len("probe"))
                pad_100000 = "A" * (100_000 - base_b + len("probe"))

                cap2._restore(_req(pad_99999))
                p_99 = json.loads((out2 / "projection-proof-2.json").read_text(encoding="utf-8"))
                self.assertEqual(p_99["goal_exposure_proof"]["stage_a_exposure"]["pre_goal_input_bytes"], 99_999)
                self.assertFalse(p_99["goal_exposure_proof"]["stage_a_exposure"]["exposure_condition"])
                self.assertEqual(p_99["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_bytes"], 0)

                cap2._restore(_req(pad_100000))
                p_100 = json.loads((out2 / "projection-proof-3.json").read_text(encoding="utf-8"))
                self.assertEqual(p_100["goal_exposure_proof"]["stage_a_exposure"]["pre_goal_input_bytes"], 100_000)
                self.assertTrue(p_100["goal_exposure_proof"]["stage_a_exposure"]["exposure_gate_triggered"])
                self.assertIn("pre_goal_input_bytes>=100000", p_100["goal_exposure_proof"]["stage_a_exposure"]["exposure_gate_reasons"])
                self.assertEqual(p_100["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["effective_wire_arm"], "on")
                self.assertGreater(p_100["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["projected_goal_bytes"], 0)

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

            # --- Path 3: Zero-active-head (shelved + session constraint only) + exposure True -> projects & verifies all 3 classes ---
            out3 = root / "p3_zero_active"
            out3.mkdir(parents=True)
            with ContinuityJournal(out3 / "profile", create=True) as st3:
                np3 = out3 / "app-server-events.jsonl"
                u3a = "研究 Oracle CDS，以后都用中文回答。"
                in3a, org3a = _append_native_user(np3, tid, "t1a", u3a)
                v3a = sidecar.validate_sidecar_proposal(
                    {"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "Oracle CDS", "verbatim_quote": "研究 Oracle CDS", "shelved_topic": None, "standing_constraint": "以后都用中文回答"},
                    user_request=u3a, active_candidate_ids=set(),
                )
                r3a = sidecar.persist_sidecar_validation_to_journal(store=st3, thread_id=tid, turn_id="t1a", user_request=u3a, validation=v3a, input_record=in3a, input_origin=org3a)
                u3b = "先搁置 Oracle CDS 数据。"
                in3b, org3b = _append_native_user(np3, tid, "t1b", u3b)
                v3b = sidecar.validate_sidecar_proposal(
                    {"operation": "shelve", "candidate_id": r3a["candidate_id"], "parent_id": None, "horizon": "open", "summary": "搁置 Oracle CDS", "verbatim_quote": "搁置 Oracle CDS 数据", "shelved_topic": "Oracle CDS 数据", "standing_constraint": None},
                    user_request=u3b, active_candidate_ids={r3a["candidate_id"]},
                )
                r3b = sidecar.persist_sidecar_validation_to_journal(store=st3, thread_id=tid, turn_id="t1b", user_request=u3b, validation=v3b, input_record=in3b, input_origin=org3b)
                cid3 = r3b["candidate_id"]
                _append_turn(st3, tid, "t1", "input:t1b")
                _append_turn(st3, tid, "t2", "in2")
                _append_turn(st3, tid, "t3", "in3")

                cap3 = _make_capture(out3, arm="off", blocks=_rt_blocks(tid, "in3", "Turn 3"), thread_id=tid)
                cap3.goal_store = st3
                cap3.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap3.goal_lock_mode = None
                cap3.goal_sidecar_enabled = True
                cap3.cf3_enabled = True

                cap3._restore(_req("Turn 3"))
                p3 = json.loads((out3 / "projection-proof-1.json").read_text(encoding="utf-8"))
                g3 = p3["goal_exposure_proof"]
                self.assertTrue(g3["stage_a_exposure"]["exposure_gate_triggered"])
                self.assertIn("max_eligible_item_age_turns>=2", g3["stage_a_exposure"]["exposure_gate_reasons"])
                self.assertEqual(g3["stage_c_post_cf3_outbound"]["effective_wire_arm"], "on")
                self.assertEqual(g3["stage_c_post_cf3_outbound"]["projected_active_ids"], [])
                self.assertEqual(g3["stage_c_post_cf3_outbound"]["projected_shelved_ids"], [cid3])
                self.assertEqual(len(g3["stage_c_post_cf3_outbound"]["projected_constraint_ids"]), 1)

            # --- Path 4 & 5: OFF / Shadow (0 B) + Native contextCompaction (0 B) + Exposure True with ALL items omitted (0 B + reasons) ---
            out4 = root / "p4_off_compact_omit"
            out4.mkdir(parents=True)
            with ContinuityJournal(out4 / "profile", create=True) as st4:
                np4 = out4 / "app-server-events.jsonl"
                u4a = "建立超长搁置主题分支。"
                in4a, org4a = _append_native_user(np4, tid, "t1a", u4a)
                v4a = sidecar.validate_sidecar_proposal(
                    {"operation": "establish", "candidate_id": None, "parent_id": None, "horizon": "open", "summary": "超长分支", "verbatim_quote": "超长搁置主题分支", "shelved_topic": None, "standing_constraint": None},
                    user_request=u4a, active_candidate_ids=set(),
                )
                r4a = sidecar.persist_sidecar_validation_to_journal(store=st4, thread_id=tid, turn_id="t1a", user_request=u4a, validation=v4a, input_record=in4a, input_origin=org4a)
                u4b = "搁置超长搁置主题分支。"
                in4b, org4b = _append_native_user(np4, tid, "t1b", u4b)
                v4b = sidecar.validate_sidecar_proposal(
                    {"operation": "shelve", "candidate_id": r4a["candidate_id"], "parent_id": None, "horizon": "open", "summary": "搁置超长主题", "verbatim_quote": "搁置超长搁置主题分支", "shelved_topic": "超长搁置主题" * 16, "standing_constraint": None},  # 288 B > 240 B -> omit whole!
                    user_request=u4b, active_candidate_ids={r4a["candidate_id"]},
                )
                r4b = sidecar.persist_sidecar_validation_to_journal(store=st4, thread_id=tid, turn_id="t1b", user_request=u4b, validation=v4b, input_record=in4b, input_origin=org4b)
                cid4 = r4b["candidate_id"]
                _append_turn(st4, tid, "t1", "input:t1b")
                pair4 = build_paired_compaction_record(st4, tid, raw_summary="Compact 1", turn_index=1)
                st4.record_compaction(tid, pair4)

                # (4a) Shadow mode -> 0 B
                (out4 / "shadow").mkdir(parents=True, exist_ok=True)
                (out4 / "compact").mkdir(parents=True, exist_ok=True)
                (out4 / "omitted").mkdir(parents=True, exist_ok=True)
                cap4s = _make_capture(out4 / "shadow", arm="off", blocks=_rt_blocks(tid, "in1", "Shadow"), thread_id=tid)
                cap4s.goal_store = st4
                cap4s.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap4s.goal_lock_mode = "shadow_capture"
                cap4s.goal_sidecar_enabled = True
                cap4s.cf3_enabled = True
                cap4s._restore(_req("Shadow"))
                ps = json.loads((out4 / "shadow" / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertEqual(ps["projected_goal_bytes"], 0)
                self.assertTrue(ps["final_arm_off_verified"])

                # (4b) Native contextCompaction (compact=True) -> 0 B
                cap4c = _make_capture(out4 / "compact", arm="off", blocks=_rt_blocks(tid, "in1", "Compact"), thread_id=tid)
                cap4c.goal_store = st4
                cap4c.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap4c.goal_lock_mode = None
                cap4c.goal_sidecar_enabled = True
                cap4c.cf3_enabled = True
                cap4c._restore(_req("Compact"), compact=True)
                pc = json.loads((out4 / "compact" / "projection-proof-1.json").read_text(encoding="utf-8"))
                self.assertEqual(pc["projected_goal_bytes"], 0)
                self.assertIn("native_compaction_request", pc["goal_exposure_proof"]["stage_a_exposure"]["exposure_gate_reasons"])
                self.assertEqual(pc["goal_exposure_proof"]["stage_c_post_cf3_outbound"]["effective_wire_arm"], "off")

                # (4c) Exposure gate True + sole item > 240 B omitted to None -> effective_wire_arm="off", 0 B, explicit omission reasons!
                cap4o = _make_capture(out4 / "omitted", arm="off", blocks=_rt_blocks(tid, "in1", "Omitted"), thread_id=tid)
                cap4o.goal_store = st4
                cap4o.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap4o.goal_lock_mode = None
                cap4o.goal_sidecar_enabled = True
                cap4o.cf3_enabled = True
                cap4o._restore(_req("Omitted"))
                po = json.loads((out4 / "omitted" / "projection-proof-1.json").read_text(encoding="utf-8"))
                go = po["goal_exposure_proof"]
                self.assertTrue(go["stage_a_exposure"]["exposure_gate_triggered"])
                self.assertEqual(go["stage_c_post_cf3_outbound"]["effective_wire_arm"], "off")
                self.assertEqual(go["stage_c_post_cf3_outbound"]["projected_goal_bytes"], 0)
                self.assertEqual(go["stage_c_post_cf3_outbound"]["omitted_shelved_ids"], [cid4])
                self.assertTrue(any(r["reason"] == "shelved_topic_item_over_240B" for r in go["stage_c_post_cf3_outbound"]["omission_reasons"]))

    def test_audit_ce6_final_outbound_rejects_exposure_false_leak_and_idless_constraint(self) -> None:
        """Audit Counterexample 6:
        (a) When exposure_gate_triggered=False, if CF3 leaks a <uaea.goal_projection> block (even with
            a valid candidate_id + an ID-less constraint), Capture._restore() MUST reject pre-dispatch!
        (b) When exposure_gate_triggered=True, if CF3 emits an ID-less constraint item, Capture._restore()
            MUST reject pre-dispatch (every active/shelved/constraint item requires a resolvable approved ID)!
        """
        from unittest.mock import patch
        import daily_goal_sidecar as sidecar
        from research.goal_continuity import ContinuityJournal
        from research.goal_lifecycle import GuardedProjectionPolicy, build_paired_compaction_record
        from test_daily_goal_lifecycle import _append_turn, _make_native_and_candidate

        def _rt_blocks(tid: str, input_id: str, user_text: str) -> dict[str, dict[str, str]]:
            blks = _make_runtime_blocks(user_text=user_text)
            for k in ("uaea.goal_hypotheses", "uaea.semantic_state_projection"):
                obj = json.loads(blks[k]["value"])
                obj["thread_id"] = tid
                blks[k]["value"] = json.dumps(obj, ensure_ascii=False)
            cur = json.loads(blks["uaea.current_user_request"]["value"])
            cur["input_id"] = input_id
            blks["uaea.current_user_request"]["value"] = json.dumps(cur, ensure_ascii=False)
            return blks

        def _req(user_text: str) -> dict[str, Any]:
            return _base_request([{"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_text}]}])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tid = "thr-ce6"
            out = root / "ce6_run"
            out.mkdir(parents=True)
            with ContinuityJournal(out / "profile", create=True) as st:
                cid, ev = _make_native_and_candidate(
                    out, thread_id=tid, turn_id="t1", call_id="c1", input_id="in1",
                    text="Build liquidity framework.", quote="liquidity framework", hypothesis="Liquidity framework", horizon="open",
                )
                st.append("EVENT", ev)
                _append_turn(st, tid, "t1", "in1")

                real_project = cf3.project_request_cf3

                def _inject_rogue_block(req_arg, *args, **kwargs):
                    cleaned, meta = real_project(req_arg, *args, **{**kwargs, "goal_projection_payload": None})
                    rogue_payload = {
                        "schema": "uaea.goal_projection.v1",
                        "authority": "candidate_non_adopted",
                        "active_goal_id": "",
                        "adoption_eligible": False,
                        "goal_is_not_authorization": True,
                        "is_source_evidence": False,
                        "active_heads": [{"candidate_id": cid, "status": "active_candidate", "horizon": "open", "summary": "Liquidity framework", "verbatim_quote": "liquidity framework", "age_turns": 0, "compactions_crossed": 0}],
                        "shelved_heads": [],
                        "session_standing_constraints": [{"text": "ID-LESS-ROGUE-CONSTRAINT"}],
                    }
                    g_item = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": sidecar.render_goal_projection_envelope(rogue_payload)}]}
                    cleaned["input"].insert(-1, g_item)
                    g_idx = len(cleaned["input"]) - 2
                    meta["host_owned_item_indices"] = sorted(set(meta.get("host_owned_item_indices") or []) | {g_idx})
                    meta["goal_projection_item_indices"] = [g_idx]
                    return cleaned, meta

                # (a) exposure_gate_triggered=False + rogue CF3 Goal block -> MUST raise pre-dispatch!
                (out / "case_a").mkdir(parents=True, exist_ok=True)
                cap_a = _make_capture(out / "case_a", arm="off", blocks=_rt_blocks(tid, "in1", "Zero exposure turn"), thread_id=tid)
                cap_a.goal_store = st
                cap_a.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap_a.goal_lock_mode = None
                cap_a.goal_sidecar_enabled = True
                cap_a.cf3_enabled = True
                with patch.object(cf3, "project_request_cf3", side_effect=_inject_rogue_block):
                    with self.assertRaises(study.StopRequested) as ctx_a:
                        cap_a._restore(_req("Zero exposure turn"))
                self.assertIn("GOAL_PROJECTION_LEAK_WHEN_EXPOSURE_GATE_FALSE", str(ctx_a.exception))

                # (b) exposure_gate_triggered=True + ID-less constraint in CF3 Goal block -> MUST raise pre-dispatch!
                pair = build_paired_compaction_record(st, tid, raw_summary="Compact 1", turn_index=1)
                st.record_compaction(tid, pair)
                (out / "case_b").mkdir(parents=True, exist_ok=True)
                cap_b = _make_capture(out / "case_b", arm="off", blocks=_rt_blocks(tid, "in1", "Exposed turn"), thread_id=tid)
                cap_b.goal_store = st
                cap_b.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
                cap_b.goal_lock_mode = None
                cap_b.goal_sidecar_enabled = True
                cap_b.cf3_enabled = True
                with patch.object(cf3, "project_request_cf3", side_effect=_inject_rogue_block):
                    with self.assertRaises(study.StopRequested) as ctx_b:
                        cap_b._restore(_req("Exposed turn"))
                self.assertIn("UNIDENTIFIED_OR_MALFORMED_GOAL_PROJECTION_ITEM", str(ctx_b.exception))


if __name__ == "__main__":
    unittest.main()

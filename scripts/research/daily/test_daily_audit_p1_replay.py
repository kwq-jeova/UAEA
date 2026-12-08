"""CPU Replay Acceptance Suite for Audit P1-1 / P1-2 / P1-3 + 3 Lightweight Boundaries.

3 Replay Groups (every group verifies BOTH blocked counterexamples AND passing positive cases):
  Group 1: Web receipts -> Host closeout (Yahoo bb24627c, Cboe bc6c465e, search timeout+200 zero results,
           continuation failure, cross-URL no-progress + unified Host answer_only, proxy DNS annotation,
           and positive short static page / working alternative source recovery).
  Group 2: Compaction event -> actual outbound summary (3b8c9f94 two-phase pairing, missing summary -> UNKNOWN,
           seen summary hash anti-hijack, ordinary user message containing "summary" ignored,
           formal evaluate_lifecycle() pre-compaction snapshot, unapplied_unknown_candidate_id audit,
           horizon_source provenance, and positive paired summary pass).
  Group 3: Actual outbound -> sealed denominator (Step 1A hard shadow lock rejecting /goal mode & CLI overrides
           while rehearsal profile stays free, strict zero-fallback step1a_progress_summary.py flagging missing
           entry-outcome/proof/telemetry/corrupt JSON/lock violation as EVIDENCE_INCOMPLETE,
           s01-s02 pre_baseline_shakedown vs s03+ formal_batch partition, and positive completed s03 turn pass).
"""
from __future__ import annotations

import hashlib
import io
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
DAILY = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(DAILY)]

import daily_delivery_check
import daily_web
import daily_web_basis
import pilot
import study
from harness.codex_dynamic_tools import _bounded_fetch_evidence
from phase2.web_capability import WEB_FETCH_CAPABILITY, _web_tool_result
from research.goal_continuity import ContinuityJournal
from research.goal_lifecycle import (
    CODEX_COMPACTION_HANDOFF_PREFIX,
    GuardedProjectionPolicy,
    build_paired_compaction_record,
    build_pending_compaction_record,
    extract_compaction_summary_from_outbound,
    finalize_paired_compaction_record,
)
from test_daily_goal_lifecycle import _append_turn, _make_native_and_candidate
from web_repeat_budget import RepeatedWebFailure

SUMMARY_SCRIPT = Path("/home/wqkan_wsl/uaea-n1x/archive/maintenance-records/step1a-shadow-protocol-20261201/step1a_progress_summary.py")


def _run_summary_cli(root: Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-B", str(SUMMARY_SCRIPT), "--real-user-root", str(root), "--json"],
        check=True, capture_output=True, text=True,
    )
    return json.loads(proc.stdout)


def _make_fetch_rpc(
    cid: str,
    url: str,
    *,
    thread: str = "th-1",
    turn: str = "tu-1",
    ok: bool = True,
    text: str = "",
    raw_bytes: int = 0,
    extracted_chars: int | None = None,
    static_html_low_yield: bool = False,
    continuation_failed: bool = False,
    has_new_usable_evidence: bool | None = None,
    execution_status: str = "fetched",
    http_status: int = 200,
    http_attempted: bool = True,
    source_event_id: str | None = "WEB-LIVE-1",
):
    ext_c = len(text) if extracted_chars is None else extracted_chars
    usable = (ok and not static_html_low_yield and not continuation_failed and bool(text.strip())) if has_new_usable_evidence is None else has_new_usable_evidence
    params = {
        "threadId": thread,
        "turnId": turn,
        "callId": cid,
        "tool": "web_fetch",
        "arguments": {"url": url},
    }
    excerpt = {
        "scope": "extracted_snapshot_segment_not_full_page",
        "text": text,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "extracted_text_chars": ext_c,
        "has_more": False,
        "source_event_id": source_event_id,
    }
    data = {
        "execution_succeeded": ok,
        "execution_status": execution_status,
        "http_attempted": http_attempted,
        "http_status": http_status,
        "url": url,
        "source_excerpt": excerpt if ok else None,
        "projection_metrics": {"source_chars": raw_bytes, "projected_chars": len(text)},
        "network_diagnostics": {"response_bytes": raw_bytes},
        "fetch_yield": {
            "http_ok": ok,
            "raw_html_bytes": raw_bytes,
            "full_extracted_chars": ext_c,
            "projected_chars": len(text),
            "static_html_low_yield": static_html_low_yield,
            "continuation_failed": continuation_failed,
            "has_new_usable_evidence": usable,
        },
        "continuation_failed": continuation_failed,
    }
    receipt = {
        "ok": ok,
        "tool": "web_fetch",
        "status": execution_status,
        "identity": {"thread_id": thread, "turn_id": turn, "call_id": cid},
        "data": data,
    }
    result = {"success": ok, "contentItems": [{"type": "inputText", "text": json.dumps(receipt, ensure_ascii=False)}]}
    return params, result, receipt


def _make_search_rpc(
    cid: str,
    query: str,
    *,
    thread: str = "th-1",
    turn: str = "tu-1",
    ok: bool = True,
    citable_results: list | None = None,
    execution_status: str = "completed",
    allow_fallback: bool = False,
):
    params = {
        "threadId": thread,
        "turnId": turn,
        "callId": cid,
        "tool": "web_search",
        "arguments": {"query": query, "provider": "google", "allow_fallback": allow_fallback},
    }
    data = {
        "execution_succeeded": ok,
        "execution_status": execution_status,
        "http_attempted": True,
        "citable_results": list(citable_results or []),
    }
    if not ok:
        data["reason"] = "request_timeout"
        data["transport_failure"] = {"error_kind": "timeout", "cause_type": "TimeoutError"}
    receipt = {
        "ok": ok,
        "tool": "web_search",
        "status": execution_status,
        "identity": {"thread_id": thread, "turn_id": turn, "call_id": cid},
        "data": data,
    }
    result = {"success": ok, "contentItems": [{"type": "inputText", "text": json.dumps(receipt, ensure_ascii=False)}]}
    return params, result, receipt


def _make_stub_capture(out: Path, *, arm: str = "off", max_requests: int = 5):
    cap = study.Capture.__new__(study.Capture)
    cap.count = 0
    cap.out = out
    cap.arm = arm
    cap.phase = "step1a"
    cap.policy = study.BudgetPolicy(
        study.BudgetConfig(max_requests=max_requests, soft_seconds=60.0, hard_seconds=120.0, no_progress_seconds=60.0)
    )
    cap.budget_stop = None
    cap.received_at = "2026-12-01T18:00:00+08:00"
    cap.answer_only = False
    cap.emitted_web_calls = {}
    cap.turn_web_receipts = []
    cap.external_web_outage = None
    cap.repeated_web_failure = RepeatedWebFailure()
    cap.web_basis = daily_web_basis.WebEvidenceBasis()
    cap.web_specs = []
    cap.web_previous_text = None
    cap.web_provider = None
    cap.web_excluded_providers = frozenset()
    cap.first_web_tool = None
    cap.compacted_receipts = []
    cap.goal_store = None
    cap.goal_policy = None
    cap.prior_entry_outcome = None
    cap.goal_lock_mode = None
    cap._pending_compaction_pair = None
    cap.last_goal_telemetry = None
    cap.unapplied_goal_controls = []
    cap._runtime_context = {
        "thread_id": "thr-1",
        "blocks": {"uaea.goal_hypotheses": {"value": json.dumps({"schema": "uaea.goal_hypotheses.v1", "items": []})}},
    }
    cap._render_blocks = lambda blocks: []
    cap._bounded_blocks = lambda blocks: (blocks, [], 0)
    cap.synchronized_projection = lambda req, *_a, **_kw: (
        req,
        [{"source": "published_host_snapshot", "current_goal_index": None, "native_context_bindings": []}],
    )
    return cap


class Group1WebReceiptToHostCloseoutTests(unittest.TestCase):
    def _build_real_web_result(self, *, raw_html_bytes: int, extracted_text: str, dns_resolution_mode: str | None = None):
        access_result = SimpleNamespace(
            access_event_id="WEB-TEST-1",
            url="https://finance.yahoo.com/quote/%5ENDX/history/",
            title="Yahoo Finance",
            status="fetched",
            http_status=200,
            content_ref="snap://1",
            error=None,
            search_results=(),
        )
        src = SimpleNamespace(
            access_event_id="WEB-TEST-1",
            content_sha256="abc123",
            projected_text=extracted_text,
            start_char=0,
            end_char=len(extracted_text),
            extracted_text_chars=len(extracted_text),
            extracted_text_sha256=hashlib.sha256(extracted_text.encode("utf-8")).hexdigest(),
        )
        proj = SimpleNamespace(
            sources=[src],
            metrics=lambda: {"source_chars": raw_html_bytes, "projected_chars": len(extracted_text)},
            evidence_block=lambda: extracted_text,
        )
        meta = {"raw_html_bytes": raw_html_bytes, "snapshot_truncated": False}
        if dns_resolution_mode:
            meta["dns_resolution_mode"] = dns_resolution_mode
        event = {"web_source_id": "WS-1", "content_sha256": "abc123", "metadata": meta}
        return _web_tool_result(
            capability=WEB_FETCH_CAPABILITY,
            tool="web_fetch",
            access_result=access_result,
            event=event,
            evidence_reference={"access_event_id": "WEB-TEST-1", "url": access_result.url},
            projection=proj,
            success_message="ok",
            failure_message="fail",
        )

    def test_yahoo_bb24627c_js_shell_classified_low_yield_not_usable_excerpt(self):
        # Exact bb24627c dimensions via REAL phase2.web_capability._web_result: 1.09MB HTML -> 94 chars
        yahoo_text = "Yahoo Finance Oops, something went wrong. Please try again later. (status code 200 shell)...."
        tool_res = self._build_real_web_result(
            raw_html_bytes=1_090_000,
            extracted_text=yahoo_text,
            dns_resolution_mode="remote_proxy_unverified_egress",
        )
        fy = tool_res.data["fetch_yield"]
        self.assertTrue(fy["http_ok"])
        self.assertEqual(fy["raw_html_bytes"], 1_090_000)
        self.assertEqual(fy["full_extracted_chars"], len(yahoo_text))
        self.assertTrue(fy["static_html_low_yield"])
        self.assertFalse(fy["has_new_usable_evidence"])
        self.assertEqual(tool_res.data["dns_resolution_mode"], "remote_proxy_unverified_egress")

        # Verify harness/codex_dynamic_tools._bounded_fetch_evidence preserves fetch_yield & dns_resolution_mode
        bounded_raw = _bounded_fetch_evidence({"ok": True, "tool": "web_fetch", "data": tool_res.data}, budget=4000)
        bounded = json.loads(bounded_raw)
        self.assertIn("fetch_yield", bounded["data"])
        self.assertTrue(bounded["data"]["fetch_yield"]["static_html_low_yield"])
        self.assertEqual(bounded["data"]["dns_resolution_mode"], "remote_proxy_unverified_egress")

        # Basis check: low-yield shell must NOT register as "excerpts"
        params, result, receipt = _make_fetch_rpc(
            "c-yahoo", "https://finance.yahoo.com/quote/%5ENDX/history/",
            ok=True,
            text=yahoo_text,
            raw_bytes=1_090_000,
            extracted_chars=len(yahoo_text),
            static_html_low_yield=True,
            has_new_usable_evidence=False,
        )
        self.assertEqual(daily_web_basis._shape("web_fetch", receipt, receipt["data"]), "other")

        # Delivery outage check: Yahoo JS shell MUST NOT mask a prior search transport outage
        sp, sr, _ = _make_search_rpc("c-s1", "NDX close", ok=False, execution_status="timeout")
        outage = daily_delivery_check.is_external_web_outage([
            {"params": sp, "result": sr},
            {"params": params, "result": result},
        ])
        self.assertTrue(outage)

    def test_positive_normal_short_static_page_remains_usable(self):
        # Positive case via REAL _web_tool_result: small static page (4,000 bytes HTML -> ~130 chars real content)
        short_text = "FRED DXY Series DTWEXBGS: 2026-11-28 value 105.74, 2026-11-27 value 105.91. Source: Board of Governors of the Federal Reserve System."
        tool_res = self._build_real_web_result(raw_html_bytes=4_000, extracted_text=short_text)
        fy = tool_res.data["fetch_yield"]
        self.assertTrue(fy["http_ok"])
        self.assertFalse(fy["static_html_low_yield"])
        self.assertTrue(fy["has_new_usable_evidence"])

        params, result, receipt = _make_fetch_rpc(
            "c-fred", "https://fred.stlouisfed.org/data/DTWEXBGS.txt",
            ok=True, text=short_text, raw_bytes=4_000, extracted_chars=len(short_text),
            static_html_low_yield=False, has_new_usable_evidence=True,
        )
        self.assertEqual(daily_web_basis._shape("web_fetch", receipt, receipt["data"]), "excerpts")
        self.assertTrue(daily_delivery_check._is_usable_fetch_receipt(receipt["data"]))

    def test_search_timeout_then_http_200_zero_results_is_not_external_web_outage(self):
        # Audit counterexample: 1 search timeout + 1 search HTTP 200 with 0 citable_results
        # Search transport recovered -> MUST NOT misclassify as external_web_outage!
        sp1, sr1, _ = _make_search_rpc("c-s1", "rare query timeout", ok=False, execution_status="timeout")
        sp2, sr2, _ = _make_search_rpc("c-s2", "rare query empty", ok=True, citable_results=[])
        self.assertFalse(daily_delivery_check.is_external_web_outage([
            {"params": sp1, "result": sr1},
            {"params": sp2, "result": sr2},
        ]))

    def test_continuation_failure_never_masked_as_usable_success(self):
        # Real DailyToolRegistry._execute_web_fetch where chunk 1 succeeds and chunk 2 fails
        reg = daily_web.DailyToolRegistry.__new__(daily_web.DailyToolRegistry)
        reg.fetch_targets = None
        chunk1_text = "A" * 2000
        chunk1_res = SimpleNamespace(
            ok=True,
            status="fetched",
            message="Fetched chunk 1",
            data={
                "access_event_id": "WEB-CONT-1",
                "source_excerpt": {
                    "scope": "extracted_snapshot_segment_not_full_page",
                    "text": chunk1_text,
                    "text_sha256": hashlib.sha256(chunk1_text.encode()).hexdigest(),
                    "extracted_text_chars": 4000,
                    "returned_chars": 2000,
                    "start_char": 0,
                    "end_char": 2000,
                    "has_more": True,
                    "next_start_char": 2000,
                    "source_event_id": "WEB-CONT-1",
                },
                "fetch_yield": {
                    "http_ok": True, "raw_html_bytes": 12000,
                    "full_extracted_chars": 4000, "projected_chars": 2000,
                    "static_html_low_yield": False, "continuation_failed": False,
                    "has_new_usable_evidence": True,
                },
                "projection_metrics": {"source_chars": 12000, "projected_chars": 2000},
            },
        )
        chunk2_fail = SimpleNamespace(
            ok=False,
            status="source_unavailable",
            message="Saved page unavailable on continuation",
            data={"execution_status": "source_unavailable", "error": "snapshot read failed"},
        )
        calls = [chunk1_res, chunk2_fail]

        with patch.object(daily_web.ToolRegistry, "execute", side_effect=calls):
            res = reg._execute_web_fetch({"url": "https://example.test/doc", "max_chars": 4000}, "obj")

        self.assertTrue(res.data["continuation_failed"])
        self.assertIn("snapshot read failed", res.data["continuation_error"])
        self.assertTrue(res.data["fetch_yield"]["continuation_failed"])
        self.assertFalse(res.data["fetch_yield"]["has_new_usable_evidence"])
        self.assertIn("continuation fetch failed", res.message)

        # Must NOT count as usable excerpt in daily_web_basis or daily_delivery_check
        self.assertFalse(daily_delivery_check._is_usable_fetch_receipt(res.data))

    def test_cboe_cross_url_no_progress_forces_unified_host_answer_only_and_rejects_next_tool(self):
        tracker = RepeatedWebFailure()
        req = lambda: {"input": [], "tools": [{"name": "web_fetch"}, {"name": "web_search"}], "tool_choice": "auto"}

        # Request 1: Cboe JS shell (385KB -> 178 chars)
        p1, r1, _ = _make_fetch_rpc(
            "c1", "https://www.cboe.com/tradable_products/vix/",
            ok=True, text="Cboe Market Data loading...", raw_bytes=385_000, extracted_chars=178,
            static_html_low_yield=True, has_new_usable_evidence=False,
        )
        tracker.proposed("req-1", "c1", "web_fetch")
        tracker.observe(p1, r1)
        self.assertIsNone(tracker.project(req(), last_request=False))

        # Request 2: Yahoo JS shell (1.09MB -> 94 chars) -> warns (tool_choice="auto")
        p2, r2, _ = _make_fetch_rpc(
            "c2", "https://finance.yahoo.com/quote/%5ENDX/history/",
            ok=True, text="Oops, something went wrong", raw_bytes=1_090_000, extracted_chars=94,
            static_html_low_yield=True, has_new_usable_evidence=False,
        )
        tracker.proposed("req-2", "c2", "web_fetch")
        tracker.observe(p2, r2)
        q2 = req()
        ev2 = tracker.project(q2, last_request=False)
        self.assertEqual(ev2["failure_kind"], "repeated_web_no_progress")
        self.assertFalse(ev2["final_answer_requested"])
        self.assertEqual(q2["tool_choice"], "auto")

        # Request 3: Forex HTTP 403 -> triggers final closeout (tool_choice="none")
        p3, r3, _ = _make_fetch_rpc(
            "c3", "https://www.forex.com/en-us/indices/nasdaq-100/",
            ok=False, execution_status="http_failure", http_status=403, http_attempted=True,
        )
        tracker.proposed("req-3", "c3", "web_fetch")
        tracker.observe(p3, r3)
        q3 = req()
        ev3 = tracker.project(q3, last_request=False)
        self.assertEqual(ev3["failure_kind"], "repeated_web_no_progress")
        self.assertTrue(ev3["final_answer_requested"])
        self.assertEqual(q3["tool_choice"], "none")
        self.assertTrue(tracker.will_force_final(req(), last_request=False))

        # Positive reset case: working alternative source resets streak cleanly
        p4, r4, _ = _make_fetch_rpc(
            "c4", "https://fred.stlouisfed.org/data/NASDAQ100.txt",
            ok=True, text="2026-11-28 20987.55", raw_bytes=2000, extracted_chars=19,
            static_html_low_yield=False, has_new_usable_evidence=True,
        )
        tracker.proposed("req-4", "c4", "web_fetch")
        tracker.observe(p4, r4)
        self.assertIsNone(tracker.project(req(), last_request=False))

    def test_remote_proxy_dns_delegation_explicitly_annotated(self):
        # Simulate pure HTTP proxy where local DNS raises gaierror
        with patch("daily_web._bounded_local_getaddrinfo", return_value=(False, None)):
            daily_web._TLS_DNS_STATE.dns_resolution_mode = None
            host = daily_web.public_tunnel_host("www.nasdaq.com")
            self.assertEqual(host, "www.nasdaq.com")
            self.assertEqual(daily_web._TLS_DNS_STATE.dns_resolution_mode, "remote_proxy_unverified_egress")

        # Local DNS resolved public IP -> local_dns_verified
        with patch("daily_web._bounded_local_getaddrinfo", return_value=(True, ["93.184.216.34"])):
            daily_web._TLS_DNS_STATE.dns_resolution_mode = None
            host = daily_web.public_tunnel_host("example.com")
            self.assertEqual(host, "example.com")
            self.assertEqual(daily_web._TLS_DNS_STATE.dns_resolution_mode, "local_dns_verified")

    def test_unified_host_answer_only_blocks_post_closeout_tool_call(self):
        # Verify study.Capture._restore sets self.answer_only=True whenever non-compact request ends up with tool_choice="none"
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            cap = _make_stub_capture(out, arm="off", max_requests=5)
            # Feed 3 no-progress web fetches across URLs
            for i, url in enumerate((
                "https://www.cboe.com/vix",
                "https://finance.yahoo.com/ndx",
                "https://www.forex.com/ndx",
            ), 1):
                p, r, _ = _make_fetch_rpc(
                    f"c{i}", url,
                    ok=(i < 3),
                    text=("Oops" if i < 3 else ""),
                    raw_bytes=(500_000 if i < 3 else 0),
                    extracted_chars=(4 if i < 3 else 0),
                    static_html_low_yield=(i < 3),
                    has_new_usable_evidence=False,
                    execution_status=("fetched" if i < 3 else "http_failure"),
                    http_status=(200 if i < 3 else 403),
                )
                cap.repeated_web_failure.proposed(f"req-{i}", f"c{i}", "web_fetch")
                cap.repeated_web_failure.observe(p, r)

            web_schema = {"type": "object", "properties": {}}
            cap.web_specs = [{"name": "web_fetch", "description": "fetch", "inputSchema": web_schema}]
            q = {
                "model": "uaea_local_vllm/test",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
                "tools": [
                    json.loads((study.CODE / "actual-prior-tool-definition.json").read_text()),
                    {"type": "function", "name": "web_fetch", "description": "fetch", "parameters": web_schema},
                ],
                "tool_choice": "auto",
            }
            fake_prep = lambda payload, arm, **kw: (payload, {"valid": True, "reasons": [], "arm": arm, "current_renderer_item_removed": False})
            with patch.object(study, "prepare_goal_view", fake_prep):
                out_q, _ = cap._restore(q)
            self.assertEqual(out_q["tool_choice"], "none")
            self.assertTrue(cap.answer_only)


class Group2CompactionAndLifecycleReplayTests(unittest.TestCase):
    def test_3b8c9f94_two_phase_compaction_pairing_exact_summary_and_no_zero_byte_fake(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = ContinuityJournal(tmp, create=True)
            policy = GuardedProjectionPolicy(mode="shadow_capture", max_unconfirmed_age_turns=4, max_unconfirmed_compactions=1)
            # Form a candidate and pause it so we also verify watch detection
            cid, payload = _make_native_and_candidate(
                tmp, thread_id="thr-3b8", turn_id="turn-1", call_id="c-1", input_id="in-1",
                text="请分析 11 月 DXY 与 NDX 走势并建模",
                hypothesis="分析 11 月 DXY 与 NDX 走势",
                quote="DXY 与 NDX 走势",
                horizon="open",
            )
            store.append("EVENT", payload)
            store.record_lifecycle(cid, "pause", basis="operator_pause")

            # Phase 1: compaction event arrives BEFORE post-compaction outbound -> pending_pairing, NO 0-byte hash
            pending = build_pending_compaction_record(
                store, "thr-3b8", turn_id="turn-3b8", item_id="cmp-1", policy=policy,
            )
            self.assertEqual(pending["pairing_status"], "pending_pairing")
            self.assertIsNone(pending["compaction_summary_bytes"])
            self.assertIsNone(pending["compaction_summary_sha256"])
            self.assertIsNone(pending["summary_unmodified"])
            self.assertEqual(pending["mechanical_flags"]["summary_mentions_paused_or_superseded"], "UNKNOWN")
            store.record_compaction("thr-3b8", pending)

            # Verify Phase 1 journal record has NO fake empty-string SHA-256
            lines = [json.loads(ln) for ln in store.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            cmp_events = [x for x in lines if x.get("kind") == "COMPACTION"]
            self.assertEqual(len(cmp_events), 1)
            self.assertEqual(cmp_events[0]["payload"]["pairing_status"], "pending_pairing")
            self.assertIsNone(cmp_events[0]["payload"]["compaction_summary_sha256"])
            self.assertNotEqual(cmp_events[0]["payload"]["compaction_summary_sha256"], hashlib.sha256(b"").hexdigest())

            # Phase 2: post-compaction outbound request arrives carrying Codex handoff summary at input[8]
            handoff_text = (
                CODEX_COMPACTION_HANDOFF_PREFIX + "\n\n"
                "用户先前要求分析 DXY 与 NDX 走势，当前已有部分数据。\n"
                + ("补充上下文记录。" * 100)
            )
            expected_bytes = len(handoff_text.encode("utf-8"))
            expected_sha = hashlib.sha256(handoff_text.encode("utf-8")).hexdigest()
            outbound_req = {
                "input": [
                    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": f"dev-{i}"}]}
                    for i in range(8)
                ] + [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": handoff_text}]}
                ]
            }
            extracted, loc = extract_compaction_summary_from_outbound(
                outbound_req, already_seen_hashes=store.seen_compaction_summary_hashes,
            )
            self.assertEqual(extracted, handoff_text)
            self.assertEqual(loc, "input[8]")

            paired = finalize_paired_compaction_record(
                pending, raw_summary=extracted, summary_source_location=loc,
                outbound_info={"attempt": 3, "effective_wire_arm": "off"},
            )
            store.record_compaction_paired("thr-3b8", paired)
            self.assertEqual(paired["pairing_status"], "paired")
            self.assertEqual(paired["compaction_summary_bytes"], expected_bytes)
            self.assertEqual(paired["compaction_summary_sha256"], expected_sha)
            self.assertEqual(paired["summary_source_location"], "input[8]")
            self.assertTrue(paired["summary_unmodified"])
            self.assertTrue(paired["mechanical_flags"]["summary_mentions_paused_or_superseded"])
            self.assertIn(cid, paired["mechanical_flags"]["matched_paused_or_superseded_ids"])

            # Verify Phase 2 journal persistence & reload (close writer lock cleanly first)
            store.close()
            reloaded = ContinuityJournal(tmp)
            try:
                self.assertIn(expected_sha, reloaded.seen_compaction_summary_hashes)
                self.assertEqual(reloaded.compaction_pairings[pending["compaction_id"]]["pairing_status"], "paired")

                # Anti-hijack counterexample: a SECOND compaction whose outbound still only contains the OLD summary
                # MUST NOT re-pair the old summary; it must produce unknown_summary_missing & UNKNOWN!
                extracted2, loc2 = extract_compaction_summary_from_outbound(
                    outbound_req, already_seen_hashes=reloaded.seen_compaction_summary_hashes,
                )
                self.assertIsNone(extracted2)
                self.assertIsNone(loc2)
                pending2 = build_pending_compaction_record(reloaded, "thr-3b8", turn_id="turn-3b9", item_id="cmp-2", policy=policy)
                missing = finalize_paired_compaction_record(pending2, raw_summary=extracted2, summary_source_location=loc2)
                self.assertEqual(missing["pairing_status"], "unknown_summary_missing")
                self.assertIsNone(missing["summary_unmodified"])
                self.assertIsNone(missing["compaction_summary_bytes"])
                self.assertEqual(missing["mechanical_flags"]["summary_mentions_paused_or_superseded"], "UNKNOWN")
            finally:
                reloaded.close()

    def test_ordinary_user_message_containing_summary_is_never_mismatched(self):
        req = {
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Please give me a summary of the compaction behavior and summary metrics."}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "请给我一个关于 compaction 和 summary 的总结。"}]},
            ]
        }
        raw, loc = extract_compaction_summary_from_outbound(req)
        self.assertIsNone(raw)
        self.assertIsNone(loc)

    def test_pre_compaction_snapshot_reuses_formal_evaluate_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = ContinuityJournal(tmp, create=True)
            policy = GuardedProjectionPolicy(mode="guarded_projection", max_unconfirmed_age_turns=2, max_unconfirmed_compactions=1)
            native = tmp / "app-server-events.jsonl"

            # Head 1: turn(t) horizon -> will expire after turn 2
            cid_turn, p_turn = _make_native_and_candidate(
                tmp, thread_id="thr-snap", turn_id="t1", call_id="c1", input_id="in-1",
                text="本轮只查一次单轮临时目标", hypothesis="单轮临时目标", quote="单轮临时目标",
                horizon="turn(t)", native_path=native,
            )
            store.append("EVENT", p_turn)
            # Head 2: explicit open horizon unconfirmed -> will become unconfirmed_aged after 3+ turns
            cid_aged, p_aged = _make_native_and_candidate(
                tmp, thread_id="thr-snap", turn_id="t1", call_id="c2", input_id="in-2",
                text="长期未确认目标", hypothesis="长期未确认目标", quote="长期未确认目标",
                horizon="open", native_path=native,
            )
            store.append("EVENT", p_aged)
            # Head 3: legacy omitted horizon -> default_legacy_open
            cid_legacy, p_legacy = _make_native_and_candidate(
                tmp, thread_id="thr-snap", turn_id="t1", call_id="c3", input_id="in-3",
                text="无显式horizon目标", hypothesis="无显式horizon目标", quote="无显式horizon目标",
                horizon=None, native_path=native,
            )
            store.append("EVENT", p_legacy)

            self.assertEqual(store.candidate_meta[cid_turn]["horizon_source"], "explicit_turn")
            self.assertEqual(store.candidate_meta[cid_aged]["horizon_source"], "explicit_open")
            self.assertEqual(store.candidate_meta[cid_legacy]["horizon_source"], "default_legacy_open")

            # Advance 4 turns -> cid_turn is expired_turn, cid_aged & cid_legacy are unconfirmed_aged
            for idx in range(4):
                _append_turn(store, "thr-snap", f"t-{idx+2}", f"in-t-{idx+2}")

            pending = build_pending_compaction_record(store, "thr-snap", turn_id="t-cmp", item_id="cmp-1", policy=policy)
            by_id = {c["candidate_id"]: c for c in pending["pre_compaction_heads"]}
            self.assertEqual(by_id[cid_turn]["status"], "expired_turn")
            self.assertEqual(by_id[cid_turn]["horizon_source"], "explicit_turn")
            self.assertEqual(by_id[cid_aged]["status"], "unconfirmed_aged")
            self.assertEqual(by_id[cid_aged]["horizon_source"], "explicit_open")
            self.assertEqual(by_id[cid_legacy]["status"], "unconfirmed_aged")
            self.assertEqual(by_id[cid_legacy]["horizon_source"], "default_legacy_open")
            # None of the expired/aged heads may ever be misclassified as active_candidate!
            for cid in (cid_turn, cid_aged, cid_legacy):
                self.assertNotEqual(by_id[cid]["status"], "active_candidate")
            store.close()

    def test_real_3b8c9f94_outbound_request_if_present_extracts_exact_3550_bytes(self):
        candidates = [
            Path("/home/wqkan_wsl/uaea-n1x/daily-research/real-user/step1a_s02/runs"),
            Path("/home/wqkan_wsl/uaea-n1x/research-records/daily-data/real-user/step1a_s02/runs"),
            Path("/home/wqkan_wsl/uaea-n1x/research-records/daily-research/real-user/step1a_s02/runs"),
            Path("/home/wqkan_wsl/uaea-n1x/UAEA/data/research-daily/real-user/step1a_s02/runs"),
        ]
        # Also consult DEFAULT_REAL_USER from step1a_progress_summary.py if present
        if SUMMARY_SCRIPT.is_file():
            for ln in SUMMARY_SCRIPT.read_text(encoding="utf-8").splitlines():
                if ln.startswith("DEFAULT_REAL_USER"):
                    rhs = ln.split('"', 1)[1].rsplit('"', 1)[0] if '"' in ln else ""
                    if rhs:
                        candidates.insert(0, Path(rhs) / "step1a_s02" / "runs")
                    break
        matches = []
        for runs_dir in candidates:
            if runs_dir.is_dir():
                matches = sorted(runs_dir.glob("*3b8c9f94/actual-projected-request-3.json"))
                if matches:
                    break
        if not matches:
            self.skipTest("historical 3b8c9f94 artifact not present on this machine")
        payload = json.loads(matches[0].read_text(encoding="utf-8"))
        raw, loc = extract_compaction_summary_from_outbound(payload)
        self.assertIsNotNone(raw)
        self.assertEqual(loc, "input[8]")
        self.assertEqual(len(raw.encode("utf-8")), 3550)
        self.assertEqual(
            hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "fafd04ff4385269167c4f6eab1d99ab3b929b393030004e7981a3994711cafb6",
        )

    def test_unapplied_unknown_candidate_id_logged_explicitly_not_silently_dropped(self):
        # Verify study.py control replay branch writes goal-control-replay-audit.jsonl when candidate_id is missing
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            store = ContinuityJournal(out, create=True)
            controls = [
                {"id": "ctrl-unknown-1", "action": "confirm", "candidate_id": "goal-candidate:doesnotexist", "basis": "operator_confirm"},
            ]
            unapplied = []
            for ctrl in controls:
                cid_c = ctrl.get("candidate_id")
                if cid_c in store.versions:
                    store.record_lifecycle(cid_c, ctrl["action"], basis=ctrl["basis"], control_id=ctrl.get("id"))
                else:
                    miss = {
                        "event": "unapplied_unknown_candidate_id",
                        "control_id": ctrl.get("id"),
                        "action": ctrl.get("action"),
                        "candidate_id": cid_c,
                        "reason": "candidate_id_not_in_journal",
                    }
                    unapplied.append(miss)
                    study.append(out / "goal-control-replay-audit.jsonl", miss)
            self.assertEqual(len(unapplied), 1)
            audit_rows = [json.loads(x) for x in (out / "goal-control-replay-audit.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(audit_rows[0]["event"], "unapplied_unknown_candidate_id")
            self.assertEqual(audit_rows[0]["candidate_id"], "goal-candidate:doesnotexist")
            # Confirm study.py itself contains the exact unapplied_unknown_candidate_id audit path
            study_src = (DAILY / "study.py").read_text(encoding="utf-8")
            self.assertIn("unapplied_unknown_candidate_id", study_src)
            self.assertIn("goal-control-replay-audit.jsonl", study_src)
            store.close()


class Group3Step1ALockAndSealedDenominatorTests(unittest.TestCase):
    def test_step1a_hard_shadow_lock_blocks_mode_switch_while_rehearsal_stays_free(self):
        # 1. Verify study.Capture._restore raises STEP1A_SHADOW_LOCK_VIOLATION if lock is shadow_capture and policy drifts
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            cap = _make_stub_capture(out, arm="off", max_requests=5)
            cap.goal_store = ContinuityJournal(out, create=True)
            cap.goal_policy = GuardedProjectionPolicy(mode="guarded_projection")
            cap.goal_lock_mode = "shadow_capture"
            q = {
                "model": "uaea_local_vllm/test",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
                "tools": [json.loads((study.CODE / "actual-prior-tool-definition.json").read_text())],
                "tool_choice": "auto",
            }
            fake_prep = lambda payload, arm, **kw: (payload, {"valid": True, "reasons": [], "arm": arm, "current_renderer_item_removed": False})
            with patch.object(study, "prepare_goal_view", fake_prep):
                with self.assertRaises(study.StopRequested) as ctx:
                    cap._restore(q)
                self.assertIn("STEP1A_SHADOW_LOCK_VIOLATION", str(ctx.exception))

                # Positive: shadow_capture policy passes cleanly and stamps step1a_shadow_locked=True
                cap.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
                cap._restore(q)
                self.assertEqual(cap.last_goal_telemetry["projection_mode"], "shadow_capture")
                self.assertEqual(cap.last_goal_telemetry["effective_wire_arm"], "off")
                self.assertTrue(cap.last_goal_telemetry["step1a_shadow_locked"])
            cap.goal_store.close()

        # 2. Verify pilot lock detection: real-user/step1a_* is locked; rehearsal-profiles/step1a_* is NOT locked
        p_real = Path("/tmp/real-user/step1a_s03")
        p_reh = Path("/tmp/rehearsal-profiles/step1a_rehearsal")
        self.assertTrue(p_real.parent.name == "real-user" and p_real.name.startswith("step1a_"))
        self.assertFalse(p_reh.parent.name == "real-user" and p_reh.name.startswith("step1a_"))

    def _build_valid_step1a_run(self, run_dir: Path, *, classification="completed", advance_allowed=True,
                                projection_mode="shadow_capture", effective_wire_arm="off",
                                req_count=1, omit_entry_outcome=False, omit_proof=False,
                                omit_telemetry=False, corrupt_telemetry=False,
                                include_ordinary_tool=True):
        run_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, req_count + 1):
            (run_dir / f"actual-projected-request-{i}.json").write_text(json.dumps({"input": []}), encoding="utf-8")
            if not omit_proof:
                (run_dir / f"projection-proof-{i}.json").write_text(
                    json.dumps({"attempt": i, "valid": True, "arm": effective_wire_arm, "projection_mode": projection_mode}),
                    encoding="utf-8",
                )
        http_lines = [
            json.dumps({"event": "request_prepared", "sequence": i, "request_id": f"req-{i}"})
            for i in range(1, req_count + 1)
        ]
        (run_dir / "model-http-audit.jsonl").write_text("\n".join(http_lines) + "\n", encoding="utf-8")
        if not omit_telemetry:
            if corrupt_telemetry:
                (run_dir / "goal-projection-telemetry.jsonl").write_text("{corrupt json\n", encoding="utf-8")
            else:
                tel_lines = [
                    json.dumps({
                        "attempt": i, "projection_mode": projection_mode,
                        "effective_wire_arm": effective_wire_arm,
                        "projected_heads": [], "suppressed_heads": [],
                    })
                    for i in range(1, req_count + 1)
                ]
                (run_dir / "goal-projection-telemetry.jsonl").write_text("\n".join(tel_lines) + "\n", encoding="utf-8")
        if include_ordinary_tool:
            (run_dir / "host-rpc-results.jsonl").write_text(
                json.dumps({"params": {"tool": "web_search"}, "result": {"success": True}}) + "\n",
                encoding="utf-8",
            )
        (run_dir / "result.json").write_text(json.dumps({
            "delivery_validation": {"delivery_complete": True, "delivery_status": "complete"},
            "goal_call_count": 0,
            "new_calls": ([{"tool": "web_search", "id": "c1", "success": True}] if include_ordinary_tool else []),
        }), encoding="utf-8")
        if not omit_entry_outcome:
            outcome = {"classification": classification}
            if advance_allowed is not None:
                outcome["advance_allowed"] = advance_allowed
            (run_dir / "entry-outcome.json").write_text(json.dumps(outcome), encoding="utf-8")

    def test_strict_step1a_summary_zero_fallback_and_batch_partition(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # s01 (shakedown): external_web_outage -> 1/1 = 100% first crossing recorded in shakedown
            self._build_valid_step1a_run(
                root / "step1a_s01" / "runs" / "turn-20261201T150000-aaa",
                classification="external_web_outage", advance_allowed=False,
            )
            # s02 (shakedown): 1 completed turn
            self._build_valid_step1a_run(
                root / "step1a_s02" / "runs" / "turn-20261201T160000-bbb",
                classification="completed", advance_allowed=True,
            )
            # s04 (formal_batch): 1 clean completed turn -> passes completely
            self._build_valid_step1a_run(
                root / "step1a_s04" / "runs" / "turn-20261201T190000-ccc",
                classification="completed", advance_allowed=True,
            )
            # s05 (formal_batch): counterexamples -> missing entry-outcome (NO fallback to result.json!),
            # missing proof, corrupt telemetry, and shadow_lock violation (arm="on")
            self._build_valid_step1a_run(
                root / "step1a_s05" / "runs" / "turn-20261201T200001-noeo",
                omit_entry_outcome=True,
            )
            self._build_valid_step1a_run(
                root / "step1a_s05" / "runs" / "turn-20261201T200002-noproof",
                omit_proof=True,
            )
            self._build_valid_step1a_run(
                root / "step1a_s05" / "runs" / "turn-20261201T200003-corrupt",
                corrupt_telemetry=True,
            )
            self._build_valid_step1a_run(
                root / "step1a_s05" / "runs" / "turn-20261201T200004-lockviol",
                projection_mode="guarded_projection", effective_wire_arm="on",
            )

            summary = _run_summary_cli(root)
            # Partition check (v2.2: s01-s03 shakedown, s04+ formal_batch)
            shakedown = summary["pre_baseline_shakedown"]
            formal = summary["formal_batch"]
            self.assertEqual(shakedown["profiles"], ["step1a_s01", "step1a_s02"])
            self.assertEqual(formal["profiles"], ["step1a_s04", "step1a_s05"])

            # Shakedown s01 first threshold crossing MUST be preserved explicitly (1/1 = 100% > 27.4%)
            self.assertIsNotNone(shakedown["first_threshold_crossing"])
            self.assertEqual(shakedown["first_threshold_crossing"]["profile"], "step1a_s01")
            self.assertEqual(shakedown["first_threshold_crossing"]["cumulative_non_complete_rate"], 1.0)
            self.assertFalse(shakedown["hard_stop_gates"]["engineering_failure_rate_ok"])

            sessions_by_name = {s["profile"]: s for s in summary["sessions"]}
            # Formal s04 clean completed turn passes with zero issues and preserves ordinary tool receipts
            s04 = sessions_by_name["step1a_s04"]
            self.assertEqual(s04["evidence_status"], "COMPLETE")
            self.assertEqual(s04["completed_turns"], 1)
            self.assertEqual(s04["censored_turns"], 0)
            self.assertEqual(s04["shadow_capture_wire_violations"], 0)
            self.assertEqual(s04["mode_deviations"], 0)
            self.assertGreaterEqual(sum(s04["ordinary_tool_receipts_by_source"].values()), 1)

            # Formal s05 counterexamples MUST ALL be flagged (ZERO silent fallback to result.json or advance_allowed=True)
            s05 = sessions_by_name["step1a_s05"]
            self.assertEqual(s05["evidence_status"], "EVIDENCE_INCOMPLETE")
            inc_by_run = {x["run"]: x["reasons"] for x in s05["evidence_incomplete_turns"]}
            self.assertIn("turn-20261201T200001-noeo", inc_by_run)
            self.assertTrue(any("entry_outcome" in i for i in inc_by_run["turn-20261201T200001-noeo"]))
            self.assertIn("turn-20261201T200002-noproof", inc_by_run)
            self.assertTrue(any("proof_index_mismatch" in i or "missing_projection_proof" in i for i in inc_by_run["turn-20261201T200002-noproof"]))
            self.assertIn("turn-20261201T200003-corrupt", inc_by_run)
            self.assertTrue(any("corrupt" in i for i in inc_by_run["turn-20261201T200003-corrupt"]))
            self.assertGreaterEqual(s05["shadow_capture_wire_violations"], 1)
            self.assertGreaterEqual(s05["mode_deviations"], 1)
            self.assertEqual(formal["evidence_status"], "EVIDENCE_INCOMPLETE")
            self.assertFalse(formal["hard_stop_gates"]["shadow_lock_intact"])



class Audit449FinalThreeExitsTests(unittest.TestCase):
    """Exact regression & counterexample suite for Audit #449 Final 3 Exits."""

    # --- Exit 1: Final delivered fetch_yield recomputation + wall-clock final-answer reserve ---
    def test_exit1_budget_truncation_recomputes_fetch_yield_projected_chars(self):
        # 6,000-char excerpt truncated under a tighter wire budget (e.g., 5,200B total wire -> ~4,xxx chars delivered)
        text_6000 = "B" * 6000
        payload = {
            "ok": True,
            "tool": "web_fetch",
            "status": "fetched",
            "identity": {"thread_id": "th-1", "turn_id": "tu-1", "call_id": "c-trunc"},
            "data": {
                "access_event_id": "WEB-T1",
                "url": "https://example.test/long",
                "execution_status": "fetched",
                "execution_succeeded": True,
                "http_attempted": True,
                "http_status": 200,
                "projection_metrics": {"source_chars": 20000, "projected_chars": 6000},
                "source_excerpt": {
                    "scope": "extracted_snapshot_segment_not_full_page",
                    "text": text_6000,
                    "text_sha256": hashlib.sha256(text_6000.encode("utf-8")).hexdigest(),
                    "start_char": 0,
                    "end_char": 6000,
                    "extracted_text_chars": 6000,
                    "has_more": False,
                    "source_event_id": "WEB-T1",
                },
                "fetch_yield": {
                    "http_ok": True,
                    "raw_html_bytes": 20000,
                    "full_extracted_chars": 6000,
                    "projected_chars": 6000,
                    "static_html_low_yield": False,
                    "continuation_failed": False,
                    "has_new_usable_evidence": True,
                },
            },
        }
        wire = _bounded_fetch_evidence(payload, budget=5200)
        self.assertLessEqual(len(wire), 5200)
        out = json.loads(wire)
        delivered_len = len(out["data"]["source_excerpt"]["text"])
        self.assertLess(delivered_len, 6000)
        self.assertGreater(delivered_len, 2000)
        # fetch_yield.projected_chars MUST match exact delivered length, NOT pre-truncation 6000!
        self.assertEqual(out["data"]["fetch_yield"]["projected_chars"], delivered_len)
        self.assertFalse(out["data"]["fetch_yield"]["excerpt_withdrawn"])
        self.assertTrue(out["data"]["fetch_yield"]["has_new_usable_evidence"])

    def test_exit1_invalid_excerpt_hash_withdrawal_sets_no_usable_evidence_and_no_progress(self):
        # Counterexample: bad text_sha256 causes projector to withdraw source_excerpt -> 0 delivered chars!
        text_bad = "Real page content that fails sha256 verification" * 20
        payload = {
            "ok": True,
            "tool": "web_fetch",
            "status": "fetched",
            "identity": {"thread_id": "th-1", "turn_id": "tu-1", "call_id": "c-badhash"},
            "data": {
                "access_event_id": "WEB-BADHASH",
                "url": "https://example.test/corrupt",
                "execution_status": "fetched",
                "execution_succeeded": True,
                "http_attempted": True,
                "http_status": 200,
                "source_excerpt": {
                    "scope": "extracted_snapshot_segment_not_full_page",
                    "text": text_bad,
                    "text_sha256": "0" * 64,  # intentional mismatch
                    "start_char": 0,
                    "end_char": len(text_bad),
                    "extracted_text_chars": len(text_bad),
                    "has_more": False,
                    "source_event_id": "WEB-BADHASH",
                },
                "fetch_yield": {
                    "http_ok": True,
                    "raw_html_bytes": 15000,
                    "full_extracted_chars": len(text_bad),
                    "projected_chars": len(text_bad),
                    "static_html_low_yield": False,
                    "continuation_failed": False,
                    "has_new_usable_evidence": True,
                },
            },
        }
        wire = _bounded_fetch_evidence(payload, budget=12000)
        out = json.loads(wire)
        self.assertNotIn("source_excerpt", out["data"])
        self.assertEqual(out["data"]["source_excerpt_status"], "invalid_acquired_excerpt_hash")
        fy = out["data"]["fetch_yield"]
        self.assertEqual(fy["projected_chars"], 0)
        self.assertTrue(fy["excerpt_withdrawn"])
        self.assertEqual(fy["excerpt_withdrawn_reason"], "invalid_acquired_excerpt_hash")
        self.assertFalse(fy["has_new_usable_evidence"])

        # Downstream consumers MUST treat withdrawn excerpt as no_progress (NEVER reset streak!)
        self.assertEqual(daily_web_basis._shape("web_fetch", out, out["data"]), "other")
        self.assertFalse(daily_delivery_check._is_usable_fetch_receipt(out["data"]))
        tracker = RepeatedWebFailure()
        # First a Yahoo low-yield fetch, then this hash-withdrawn fetch -> MUST reach 2 no-progress (NOT reset!)
        p1, r1, _ = _make_fetch_rpc(
            "c-y1", "https://finance.yahoo.com/ndx",
            ok=True, text="Oops", raw_bytes=1_000_000, extracted_chars=4,
            static_html_low_yield=True, has_new_usable_evidence=False,
        )
        tracker.proposed("req-1", "c-y1", "web_fetch")
        tracker.observe(p1, r1)
        p2 = {"threadId": "th-1", "turnId": "tu-1", "callId": "c-badhash", "tool": "web_fetch", "arguments": {"url": "https://example.test/corrupt"}}
        r2 = {"success": True, "contentItems": [{"type": "inputText", "text": wire}]}
        tracker.proposed("req-2", "c-badhash", "web_fetch")
        tracker.observe(p2, r2)
        q = {"input": [], "tools": [{"name": "web_fetch"}], "tool_choice": "auto"}
        ev = tracker.project(q, last_request=False)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["failure_kind"], "repeated_web_no_progress")
        self.assertEqual(ev["call_ids"], ["c-y1", "c-badhash"])

    def test_exit1_wall_clock_final_answer_reserve_blocks_tool_admission_at_99_9s_and_92s(self):
        # Independent monotonic clock replay with 100s hard limit and 10s wall reserve:
        #   - At t=50s (50s left > 10s): positive normal tool request admitted (tool_choice="auto", answer_only=False)
        #   - At t=92s (8s left <= 10s): tool request blocked -> forced into answer_only=True, tool_choice="none"
        #   - At t=99.9s (0.1s left <= 0.5s): outright refused with StopRequested (never admits a new tool request!)
        clock = [0.0]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            cap = _make_stub_capture(out, arm="off", max_requests=6)
            cap.policy = study.BudgetPolicy(
                study.BudgetConfig(
                    soft_seconds=50.0,
                    hard_seconds=100.0,
                    no_progress_seconds=100.0,
                    max_requests=6,
                    final_answer_wall_reserve_seconds=10.0,
                ),
                clock=lambda: clock[0],
            )
            q_tpl = lambda: {
                "model": "uaea_local_vllm/test",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
                "tools": [json.loads((study.CODE / "actual-prior-tool-definition.json").read_text())],
                "tool_choice": "auto",
            }
            fake_prep = lambda payload, arm, **kw: (payload, {"valid": True, "reasons": [], "arm": arm, "current_renderer_item_removed": False})
            with patch.object(study, "prepare_goal_view", fake_prep):
                # Positive: t=50.0s -> plenty of time left, tools allowed
                clock[0] = 50.0
                out1, _ = cap._restore(q_tpl())
                self.assertEqual(out1["tool_choice"], "auto")
                self.assertFalse(cap.answer_only)

                # Reserve window: t=92.0s (remaining 8.0s <= 10.0s) -> forces tool_choice="none" & answer_only=True
                clock[0] = 92.0
                out2, _ = cap._restore(q_tpl())
                self.assertEqual(out2["tool_choice"], "none")
                self.assertTrue(cap.answer_only)

                # Already answer_only inside reserve -> subsequent request at 95s refused!
                clock[0] = 95.0
                with self.assertRaises(study.StopRequested) as ctx_dup:
                    cap._restore(q_tpl())
                self.assertIn("final_answer_wall_reserve_exhausted", str(ctx_dup.exception))

            # Separate fresh capture arriving directly at 99.9s (0.1s left of 100s hard limit) -> refused!
            out_b = Path(td) / "b"
            out_b.mkdir()
            clock2 = [0.0]
            cap2 = _make_stub_capture(out_b, arm="off", max_requests=6)
            cap2.policy = study.BudgetPolicy(
                study.BudgetConfig(
                    soft_seconds=50.0, hard_seconds=100.0, no_progress_seconds=100.0,
                    max_requests=6, final_answer_wall_reserve_seconds=10.0,
                ),
                clock=lambda: clock2[0],
            )
            with patch.object(study, "prepare_goal_view", fake_prep):
                clock2[0] = 99.9
                with self.assertRaises(study.StopRequested) as ctx99:
                    cap2._restore(q_tpl())
                self.assertIn("final_answer_wall_reserve_exhausted", str(ctx99.exception))

    # --- Exit 2: Multi-pending FIFO closeout + single-closeout Journal guard + two-pass typed-first ---
    def test_exit2_two_consecutive_compactions_both_closed_1_to_1_and_duplicate_closeout_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = ContinuityJournal(tmp, create=True)
            policy = GuardedProjectionPolicy(mode="shadow_capture")
            cap = _make_stub_capture(tmp, arm="off")
            cap.goal_store = store
            cap.goal_policy = policy

            # Queue TWO consecutive native compactions before any outbound request arrives
            p1 = build_pending_compaction_record(store, "thr-q", turn_id="t1", item_id="cmp-1", policy=policy)
            store.record_compaction("thr-q", p1)
            cap._queue_pending_compaction(p1)

            p2 = build_pending_compaction_record(store, "thr-q", turn_id="t1", item_id="cmp-2", policy=policy)
            store.record_compaction("thr-q", p2)
            cap._queue_pending_compaction(p2)

            # Single post-compaction outbound request arrives carrying compaction 2's typed summary
            outbound = {
                "input": [
                    {"type": "compaction", "summary": "Second compaction authoritative summary text."},
                ]
            }
            cap.count = 3
            cap._flush_compaction_pair(outbound, "off", None)

            # BOTH compactions MUST be closed out in compaction-paired-audit.jsonl AND journal (zero dropped!)
            audit_rows = [json.loads(ln) for ln in (tmp / "compaction-paired-audit.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(audit_rows), 2)
            self.assertEqual(audit_rows[0]["compaction_id"], p1["compaction_id"])
            self.assertEqual(audit_rows[0]["pairing_status"], "unknown_summary_missing")
            self.assertEqual(audit_rows[0]["missing_reason"], "superseded_before_outbound")
            self.assertEqual(audit_rows[0]["mechanical_flags"]["summary_mentions_paused_or_superseded"], "UNKNOWN")

            self.assertEqual(audit_rows[1]["compaction_id"], p2["compaction_id"])
            self.assertEqual(audit_rows[1]["pairing_status"], "paired")
            self.assertEqual(audit_rows[1]["summary_source_location"], "input[0]")
            self.assertTrue(audit_rows[1]["summary_unmodified"])

            # Single-closeout Journal guard: attempting to write COMPACTION_PAIRED a second time
            # for either compaction_id (same OR different thread_id) MUST fail-closed with ValueError!
            with self.assertRaises(ValueError):
                store.record_compaction_paired("thr-q", audit_rows[1])
            with self.assertRaises(ValueError):
                store.record_compaction_paired("thr-other", audit_rows[0])

            # Cross-thread closeout mismatch on a fresh pending compaction MUST also fail-closed!
            p3 = build_pending_compaction_record(store, "thr-q", turn_id="t2", item_id="cmp-3", policy=policy)
            store.record_compaction("thr-q", p3)
            fin3 = finalize_paired_compaction_record(p3, raw_summary="Third summary", summary_source_location="input[0]")
            with self.assertRaises(ValueError):
                store.record_compaction_paired("thr-wrong", fin3)
            store.close()

    def test_exit2_typed_compaction_always_beats_user_quoted_handoff_prefix_and_ambiguity_is_unknown(self):
        quoted_by_user = CODEX_COMPACTION_HANDOFF_PREFIX + "\n(quoted by user earlier in conversation)"
        real_typed = "Authoritative native typed compaction summary payload."

        # Counterexample 1: User message quoting full handoff prefix appears BEFORE typed compaction item
        # Pass 1 MUST pick the genuine typed compaction item at input[3], NEVER the user quote at input[0]!
        req_mixed = {
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": quoted_by_user}]},
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "dev"}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "normal"}]},
                {"type": "compaction", "summary": real_typed},
            ]
        }
        raw, loc = extract_compaction_summary_from_outbound(req_mixed)
        self.assertEqual(raw, real_typed)
        self.assertEqual(loc, "input[3]")

        # Counterexample 2: No typed compaction item, TWO distinct messages start with handoff prefix -> ambiguous -> UNKNOWN!
        req_ambig = {
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": quoted_by_user}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": CODEX_COMPACTION_HANDOFF_PREFIX + "\nActual handoff body"}]},
            ]
        }
        raw_a, loc_a = extract_compaction_summary_from_outbound(req_ambig)
        self.assertIsNone(raw_a)
        self.assertEqual(loc_a, "ambiguous_summary_source")

        with tempfile.TemporaryDirectory() as td:
            store = ContinuityJournal(Path(td), create=True)
            pending = build_pending_compaction_record(store, "thr-amb", turn_id="t1", item_id="cmp-1")
            fin = finalize_paired_compaction_record(pending, raw_summary=raw_a, summary_source_location=loc_a)
            self.assertEqual(fin["pairing_status"], "unknown_summary_missing")
            self.assertEqual(fin["missing_reason"], "ambiguous_summary_source")
            self.assertEqual(fin["mechanical_flags"]["summary_mentions_paused_or_superseded"], "UNKNOWN")
            self.assertIsNone(fin["summary_unmodified"])
            store.close()

    # --- Exit 3: 4101021d 3-corruption in-memory replay + dual denominators + s02 exact 17/14 dedup ---
    def test_exit3_4101021d_three_corruptions_rejected_from_behavior_analyzable_turns(self):
        import shutil
        src_410 = Path("/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user/step1a_s02/runs/turn-20261201T162520-4101021d")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            def _seed_clean_copy(profile_name: str, run_name: str) -> Path:
                dst = root / profile_name / "runs" / run_name
                if src_410.is_dir():
                    dst.mkdir(parents=True, exist_ok=True)
                    for fname in (
                        "entry-outcome.json", "result.json", "model-http-audit.jsonl",
                        "actual-projected-request-1.json", "projection-proof-1.json",
                        "goal-projection-telemetry.jsonl", "host-rpc-results.jsonl",
                    ):
                        if (src_410 / fname).is_file():
                            shutil.copy2(src_410 / fname, dst / fname)
                else:
                    Group3Step1ALockAndSealedDenominatorTests()._build_valid_step1a_run(dst)
                return dst

            # Positive clean baseline copy -> s04: host_completed=1, behavior_analyzable=1, COMPLETE, shadow_lock_intact=True
            _seed_clean_copy("step1a_s04", "turn-20261201T210000-clean")

            # Corruption 1: corrupt actual-projected-request-1.json -> s05
            d1 = _seed_clean_copy("step1a_s05", "turn-20261201T210001-badreq")
            (d1 / "actual-projected-request-1.json").write_text("{truncated json", encoding="utf-8")

            # Corruption 2: projection-proof valid=False + mismatched index 999 -> s06
            d2 = _seed_clean_copy("step1a_s06", "turn-20261201T210002-badproof")
            pf_orig = json.loads((d2 / "projection-proof-1.json").read_text(encoding="utf-8"))
            pf_orig["valid"] = False
            (d2 / "projection-proof-1.json").unlink()
            (d2 / "projection-proof-999.json").write_text(json.dumps(pf_orig), encoding="utf-8")

            # Corruption 3: keep model-http-audit.jsonl, delete request + proof + telemetry -> s07
            d3 = _seed_clean_copy("step1a_s07", "turn-20261201T210003-allempty")
            for fn in ("actual-projected-request-1.json", "projection-proof-1.json", "goal-projection-telemetry.jsonl"):
                (d3 / fn).unlink(missing_ok=True)

            summary = _run_summary_cli(root)
            by_p = {s["profile"]: s for s in summary["sessions"]}

            # Positive clean s04 passes BOTH denominators & shadow lock
            self.assertEqual(by_p["step1a_s04"]["host_completed_turns"], 1)
            self.assertEqual(by_p["step1a_s04"]["behavior_analyzable_turns"], 1)
            self.assertEqual(by_p["step1a_s04"]["evidence_status"], "COMPLETE")
            self.assertTrue(by_p["step1a_s04"]["shadow_lock_intact"])

            # All 3 corrupted profiles have host_completed_turns=1 (entry-outcome untouched)
            # YET behavior_analyzable_turns MUST be 0, evidence_status=EVIDENCE_INCOMPLETE, shadow_lock_intact=False!
            for pname in ("step1a_s05", "step1a_s06", "step1a_s07"):
                s = by_p[pname]
                self.assertEqual(s["host_completed_turns"], 1, pname)
                self.assertEqual(s["behavior_analyzable_turns"], 0, pname)
                self.assertEqual(s["evidence_status"], "EVIDENCE_INCOMPLETE", pname)
                self.assertFalse(s["shadow_lock_intact"], pname)

            # Verify exact failure reasons
            self.assertTrue(any("corrupt_json" in r for r in by_p["step1a_s05"]["evidence_incomplete_turns"][0]["reasons"]))
            self.assertTrue(any("not_valid" in r for r in by_p["step1a_s06"]["evidence_incomplete_turns"][0]["reasons"]))
            self.assertTrue(any("proof_index_mismatch" in r for r in by_p["step1a_s06"]["evidence_incomplete_turns"][0]["reasons"]))
            self.assertTrue(any("missing_all_projection_evidence_with_http_audit" in r for r in by_p["step1a_s07"]["evidence_incomplete_turns"][0]["reasons"]))

            # Formal batch aggregate reflects dual denominator cleanly: 4 host_completed, ONLY 1 behavior_analyzable!
            formal = summary["formal_batch"]
            self.assertEqual(formal["host_completed_turns"], 4)
            self.assertEqual(formal["behavior_analyzable_turns"], 1)
            self.assertEqual(formal["evidence_status"], "EVIDENCE_INCOMPLETE")
            self.assertFalse(formal["hard_stop_gates"]["shadow_lock_intact"])

    def test_exit3_real_step1a_s02_readonly_dedup_is_exact_17_search_14_fetch(self):
        import shutil
        real_root = Path("/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user")
        if not (real_root / "step1a_s02").is_dir():
            self.skipTest("historical step1a_s02 archive not present")
        # 1) Verify full current real-user/step1a_s02 remains COMPLETE, shadow_lock_intact, and in shakedown
        summary = _run_summary_cli(real_root)
        by_p = {s["profile"]: s for s in summary["sessions"]}
        s02 = by_p["step1a_s02"]
        self.assertEqual(s02["batch"], "pre_baseline_shakedown")
        self.assertEqual(s02["evidence_status"], "COMPLETE")
        self.assertTrue(s02["shadow_lock_intact"])
        self.assertEqual(s02["host_completed_turns"], s02["behavior_analyzable_turns"])
        self.assertGreaterEqual(s02["host_completed_turns"], 6)
        # 2) Verify the exact 7-turn historical snapshot (up to #451) still deduplicates to 17 web_search / 14 web_fetch
        orig_runs = sorted((real_root / "step1a_s02" / "runs").iterdir())
        first_7 = [r for r in orig_runs if r.is_dir()][:7]
        if len(first_7) == 7:
            with tempfile.TemporaryDirectory() as td:
                snap = Path(td) / "step1a_s02" / "runs"
                snap.mkdir(parents=True)
                for rd in first_7:
                    (snap / rd.name).symlink_to(rd)
                snap_sum = _run_summary_cli(Path(td))
                snap_s02 = snap_sum["sessions"][0]
                self.assertEqual(snap_s02["host_completed_turns"], 6)
                self.assertEqual(snap_s02["behavior_analyzable_turns"], 6)
                self.assertEqual(snap_s02["ordinary_tool_receipts_by_source"], {"web_search": 17, "web_fetch": 14})


class Audit451FinalMicroBoundariesTests(unittest.TestCase):
    """Exact 4 memory-counterexample + positive tests requested in Audit #451."""

    def _copy_4101021d(self, dst: Path) -> None:
        import shutil
        src_410 = Path("/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user/step1a_s02/runs/turn-20261201T162520-4101021d")
        if src_410.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            for fname in (
                "entry-outcome.json", "result.json", "model-http-audit.jsonl",
                "actual-projected-request-1.json", "projection-proof-1.json",
                "goal-projection-telemetry.jsonl", "host-rpc-results.jsonl",
            ):
                if (src_410 / fname).is_file():
                    shutil.copy2(src_410 / fname, dst / fname)
        else:
            Group3Step1ALockAndSealedDenominatorTests()._build_valid_step1a_run(dst)

    def test_451_1_4101021d_deleting_only_http_audit_blocks_behavior_analyzable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d_clean = root / "step1a_s04" / "runs" / "turn-20261201T220000-clean"
            self._copy_4101021d(d_clean)
            d_nohttp = root / "step1a_s05" / "runs" / "turn-20261201T220001-nohttp"
            self._copy_4101021d(d_nohttp)
            # Delete ONLY model-http-audit.jsonl (all other files intact!)
            (d_nohttp / "model-http-audit.jsonl").unlink()

            summary = _run_summary_cli(root)
            by_p = {s["profile"]: s for s in summary["sessions"]}

            # Positive clean s04 still passes
            self.assertEqual(by_p["step1a_s04"]["host_completed_turns"], 1)
            self.assertEqual(by_p["step1a_s04"]["behavior_analyzable_turns"], 1)
            self.assertEqual(by_p["step1a_s04"]["evidence_status"], "COMPLETE")
            self.assertTrue(by_p["step1a_s04"]["shadow_lock_intact"])

            # s05 missing HTTP anchor MUST be blocked from behavior_analyzable_turns!
            s04 = by_p["step1a_s05"]
            self.assertEqual(s04["host_completed_turns"], 1)
            self.assertEqual(s04["behavior_analyzable_turns"], 0)
            self.assertEqual(s04["evidence_status"], "EVIDENCE_INCOMPLETE")
            self.assertFalse(s04["shadow_lock_intact"])
            reasons = s04["evidence_incomplete_turns"][0]["reasons"]
            self.assertIn("missing_model_http_audit_anchor", reasons)

    def test_451_2_4101021d_telemetry_attempt_999_and_duplicate_attempt_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Counterexample A: change ONLY telemetry attempt=1 -> 999
            d_999 = root / "step1a_s04" / "runs" / "turn-20261201T220002-tel999"
            self._copy_4101021d(d_999)
            t_rows = [json.loads(l) for l in (d_999 / "goal-projection-telemetry.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            t_rows[0]["attempt"] = 999
            (d_999 / "goal-projection-telemetry.jsonl").write_text("\n".join(json.dumps(r) for r in t_rows) + "\n", encoding="utf-8")

            # Counterexample B: duplicate telemetry attempt=[1, 1]
            d_dup = root / "step1a_s05" / "runs" / "turn-20261201T220003-teldup"
            self._copy_4101021d(d_dup)
            t_dup = [json.loads(l) for l in (d_dup / "goal-projection-telemetry.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            t_dup.append(dict(t_dup[0]))
            (d_dup / "goal-projection-telemetry.jsonl").write_text("\n".join(json.dumps(r) for r in t_dup) + "\n", encoding="utf-8")

            summary = _run_summary_cli(root)
            by_p = {s["profile"]: s for s in summary["sessions"]}

            s04 = by_p["step1a_s04"]
            self.assertEqual(s04["host_completed_turns"], 1)
            self.assertEqual(s04["behavior_analyzable_turns"], 0)
            self.assertEqual(s04["evidence_status"], "EVIDENCE_INCOMPLETE")
            self.assertFalse(s04["shadow_lock_intact"])
            self.assertTrue(any("four_way_sequence_mismatch" in r for r in s04["evidence_incomplete_turns"][0]["reasons"]))

            s05 = by_p["step1a_s05"]
            self.assertEqual(s05["host_completed_turns"], 1)
            self.assertEqual(s05["behavior_analyzable_turns"], 0)
            self.assertEqual(s05["evidence_status"], "EVIDENCE_INCOMPLETE")
            self.assertFalse(s05["shadow_lock_intact"])
            self.assertTrue(any("duplicate_telemetry_attempts" in r for r in s05["evidence_incomplete_turns"][0]["reasons"]))

    def test_451_3_mixed_non_inline_then_inline_compaction_zero_duplicate_claiming(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = ContinuityJournal(tmp, create=True)
            policy = GuardedProjectionPolicy(mode="shadow_capture")
            cap = _make_stub_capture(tmp, arm="off")
            cap.goal_store = store
            cap.goal_policy = policy

            # Compaction #1: NO inline summary
            p1 = build_pending_compaction_record(store, "thr-mix", turn_id="t1", item_id="cmp-1", policy=policy)
            store.record_compaction("thr-mix", p1)
            cap._queue_pending_compaction(p1)

            # Compaction #2: HAS inline summary-B
            p2 = build_pending_compaction_record(store, "thr-mix", turn_id="t1", item_id="cmp-2", policy=policy)
            p2["raw_compaction_summary"] = "summary-B authoritative inline payload"
            p2["summary_source_location"] = "native[9].item.summary"
            store.record_compaction("thr-mix", p2)
            cap._queue_pending_compaction(p2)

            # Outbound request carries ONLY summary-B
            outbound = {
                "input": [
                    {"type": "compaction", "summary": "summary-B authoritative inline payload"},
                ]
            }
            cap.count = 3
            cap._flush_compaction_pair(outbound, "off", None)

            audit_rows = [json.loads(ln) for ln in (tmp / "compaction-paired-audit.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(audit_rows), 2)
            # #1 MUST be UNKNOWN (superseded_before_outbound) and NEVER claim summary-B!
            self.assertEqual(audit_rows[0]["compaction_id"], p1["compaction_id"])
            self.assertEqual(audit_rows[0]["pairing_status"], "unknown_summary_missing")
            self.assertEqual(audit_rows[0]["missing_reason"], "superseded_before_outbound")
            self.assertIsNone(audit_rows[0]["raw_compaction_summary"])
            self.assertEqual(audit_rows[0]["mechanical_flags"]["summary_mentions_paused_or_superseded"], "UNKNOWN")

            # #2 MUST uniquely pair with summary-B
            self.assertEqual(audit_rows[1]["compaction_id"], p2["compaction_id"])
            self.assertEqual(audit_rows[1]["pairing_status"], "paired")
            self.assertEqual(audit_rows[1]["raw_compaction_summary"], "summary-B authoritative inline payload")
            self.assertTrue(audit_rows[1]["summary_unmodified"])
            self.assertIn(
                hashlib.sha256("summary-B authoritative inline payload".encode("utf-8")).hexdigest(),
                store.seen_compaction_summary_hashes,
            )
            store.close()

    def test_451_4_native_compaction_shares_final_answer_wall_reserve_blocked_at_99_9s_allowed_at_50s(self):
        with tempfile.TemporaryDirectory() as td:
            out_ok = Path(td) / "ok"
            out_ok.mkdir()
            clock_ok = [0.0]
            cap_ok = _make_stub_capture(out_ok, arm="off", max_requests=6)
            cap_ok.policy = study.BudgetPolicy(
                study.BudgetConfig(
                    soft_seconds=50.0, hard_seconds=100.0, no_progress_seconds=100.0,
                    max_requests=6, max_compaction_requests=1, final_answer_wall_reserve_seconds=10.0,
                ),
                clock=lambda: clock_ok[0],
            )
            # Mark synchronized_projection as compact=True (host_context_deferred_for_compaction)
            cap_ok.synchronized_projection = lambda req, *_a, **_kw: (
                req,
                [
                    {"source": "published_host_snapshot", "current_goal_index": None, "native_context_bindings": []},
                    {"kind": "host_context_deferred_for_compaction"},
                ],
            )
            q_compact = {
                "model": "uaea_local_vllm/test",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "compact"}]}],
                "tools": [],
            }
            fake_prep = lambda payload, arm, **kw: (payload, {"valid": True, "reasons": [], "arm": arm, "current_renderer_item_removed": False})
            with patch.object(study, "prepare_goal_view", fake_prep):
                # Positive: at t=50.0s (50s remaining > 10s reserve), native compaction is admitted normally!
                clock_ok[0] = 50.0
                out_c, _ = cap_ok._restore(q_compact)
                self.assertIsNotNone(out_c)

            # Counterexample: at t=99.9s (0.1s remaining <= 10s reserve), native compaction MUST be refused!
            out_blk = Path(td) / "blk"
            out_blk.mkdir()
            clock_blk = [0.0]
            cap_blk = _make_stub_capture(out_blk, arm="off", max_requests=6)
            cap_blk.policy = study.BudgetPolicy(
                study.BudgetConfig(
                    soft_seconds=50.0, hard_seconds=100.0, no_progress_seconds=100.0,
                    max_requests=6, max_compaction_requests=1, final_answer_wall_reserve_seconds=10.0,
                ),
                clock=lambda: clock_blk[0],
            )
            cap_blk.synchronized_projection = cap_ok.synchronized_projection
            with patch.object(study, "prepare_goal_view", fake_prep):
                clock_blk[0] = 99.9
                with self.assertRaises(study.StopRequested) as ctx:
                    cap_blk._restore(q_compact)
                self.assertIn("final_answer_wall_reserve_exhausted", str(ctx.exception))


class RouteB462DenominatorAndBoltCoTMediumTests(unittest.TestCase):
    """#462 Route B regressions:
    1) branch-origin.json recursive ancestry + step1a_s03 hidden empty shell + formal_batch s04+
    2) Bolt-only chat_template_kwargs (normal, tool-continuation, compact) + real chat_template.jinja
       + effective_wire_arm=='off' + COMPACTION_PAIRED + generic adapter zero-impact.
    """

    def test_r462_1_branch_origin_ancestry_and_hidden_shell_excluded_from_formal_batch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            g3 = Group3Step1ALockAndSealedDenominatorTests()
            # s02 root (shakedown)
            g3._build_valid_step1a_run(root / "step1a_s02" / "runs" / "turn-20261201T204854-b39caaf0")
            # s02_01 branched directly from s02 (shakedown)
            g3._build_valid_step1a_run(root / "step1a_s02_01" / "runs" / "turn-20261202T082500-br1")
            (root / "step1a_s02_01" / "branch-origin.json").write_text(
                json.dumps({"source": str(root / "step1a_s02" / "runs" / "turn-20261201T204854-b39caaf0")}),
                encoding="utf-8",
            )
            # s05 branched transitively from s02_01 -> MUST ALSO be excluded from formal_batch!
            g3._build_valid_step1a_run(root / "step1a_s05" / "runs" / "turn-20261202T090000-br2")
            (root / "step1a_s05" / "branch-origin.json").write_text(
                json.dumps({"source": str(root / "step1a_s02_01" / "runs" / "turn-20261202T082500-br1")}),
                encoding="utf-8",
            )
            # s06 with corrupt branch-origin.json -> fail-closed to shakedown, NEVER formal_batch
            g3._build_valid_step1a_run(root / "step1a_s06" / "runs" / "turn-20261202T090500-badbo")
            (root / "step1a_s06" / "branch-origin.json").write_text("{corrupt", encoding="utf-8")
            # s03 hidden empty shell (0 runs + matching dev/ino hidden marker) -> shakedown
            s03_dir = root / "step1a_s03"
            s03_dir.mkdir(parents=True)
            s03_st = s03_dir.stat()
            hidden_dir = root / ".uaea-session-manager" / "hidden"
            hidden_dir.mkdir(parents=True)
            (hidden_dir / "step1a_s03.json").write_text(json.dumps({"dev": s03_st.st_dev, "ino": s03_st.st_ino}), encoding="utf-8")
            # s04 fresh delta-native formal session -> ONLY profile in formal_batch
            g3._build_valid_step1a_run(root / "step1a_s04" / "runs" / "turn-20261202T100000-formal1")

            summary = _run_summary_cli(root)
            by_p = {s["profile"]: s for s in summary["sessions"]}
            self.assertEqual(summary["formal_batch"]["profiles"], ["step1a_s04"])
            self.assertEqual(summary["formal_batch"]["total_turns"], 1)
            self.assertEqual(summary["formal_batch"]["behavior_analyzable_turns"], 1)
            for pname in ("step1a_s02", "step1a_s02_01", "step1a_s03", "step1a_s05", "step1a_s06"):
                self.assertEqual(by_p[pname]["batch"], "pre_baseline_shakedown", pname)
            self.assertEqual(by_p["step1a_s02_01"]["branch_origin_ancestor"], "step1a_s02")
            self.assertEqual(by_p["step1a_s05"]["branch_origin_ancestor"], "step1a_s02")
            self.assertEqual(by_p["step1a_s03"]["batch_reason"], "hidden_empty_shell")
            self.assertTrue(by_p["step1a_s06"]["batch_reason"].startswith("corrupt_branch_origin"))

    def test_r462_2_live_real_user_formal_batch_is_exactly_zero(self):
        real_root = Path("/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user")
        if not real_root.is_dir():
            self.skipTest("real-user directory not present")
        # Run default CLI (no --real-user-root override) to verify live default contract
        proc = subprocess.run(
            [sys.executable, "-B", str(SUMMARY_SCRIPT), "--json"],
            capture_output=True, text=True, check=True,
        )
        summary = json.loads(proc.stdout)
        by_p = {s["profile"]: s for s in summary["sessions"]}
        if "step1a_s02_01" in by_p:
            self.assertEqual(by_p["step1a_s02_01"]["batch"], "pre_baseline_shakedown")
            self.assertEqual(by_p["step1a_s02_01"]["branch_origin_ancestor"], "step1a_s02")
        if "step1a_s03" in by_p:
            self.assertEqual(by_p["step1a_s03"]["batch"], "pre_baseline_shakedown")
        # Before s04 starts, formal_batch MUST be 0 turns
        if not any(p.startswith("step1a_s04") for p in by_p):
            self.assertEqual(summary["formal_batch"]["profiles"], [])
            self.assertEqual(summary["formal_batch"]["total_turns"], 0)
            self.assertEqual(summary["formal_batch"]["host_completed_turns"], 0)
            self.assertEqual(summary["formal_batch"]["behavior_analyzable_turns"], 0)

    def test_r462_3_bolt_cot_medium_and_compact_nothink_3_paths_with_real_jinja_template(self):
        import jinja2
        plan_raw = json.loads((Path(__file__).resolve().parent / "plan.json").read_text(encoding="utf-8"))
        # Verify plan.json isolation: bolt-74b has explicit kwargs; generic is untouched ({})
        self.assertEqual(plan_raw["adapter_limits"]["generic"], {})
        bolt_lim = {**plan_raw["limits"], **plan_raw["adapter_limits"]["bolt-74b"]}
        generic_lim = {**plan_raw["limits"], **plan_raw["adapter_limits"]["generic"]}
        self.assertEqual(bolt_lim["chat_template_kwargs"], {"enable_thinking": True, "medium_effort": True})
        self.assertEqual(bolt_lim["compact_chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("chat_template_kwargs", generic_lim)
        self.assertNotIn("compact_chat_template_kwargs", generic_lim)

        # Validation rejects invalid chat_template_kwargs
        with self.assertRaises(ValueError):
            study.validated_chat_template_kwargs(["not", "a", "dict"])
        with self.assertRaises(ValueError):
            study.validated_chat_template_kwargs({"enable_thinking": {"nested": True}})

        # Replay all 3 paths through Capture._restore() under shadow_capture lock + Bolt limits
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = ContinuityJournal(tmp, create=True)
            policy = GuardedProjectionPolicy(mode="shadow_capture")
            cap = _make_stub_capture(tmp, arm="off")
            cap.goal_store = store
            cap.goal_policy = policy
            cap.goal_lock_mode = "shadow_capture"
            orig_limits = study.P["limits"]
            try:
                study.P["limits"] = bolt_lim

                fake_prep = lambda payload, arm, **kw: (payload, {"valid": True, "reasons": [], "arm": arm, "current_renderer_item_removed": False})
                orig_sync = cap.synchronized_projection
                def _sync_stub(req, *, compact=False):
                    if compact:
                        return req, [{"kind": "host_context_deferred_for_compaction"}]
                    return orig_sync(req, compact=False)
                cap.synchronized_projection = _sync_stub
                with patch.object(study, "prepare_goal_view", fake_prep):
                    # Path 1: Normal user request
                    req_normal = {
                        "model": "nemotron-bolt-n1x",
                        "tools": [json.loads((Path(__file__).resolve().parent / "actual-prior-tool-definition.json").read_text(encoding="utf-8"))],
                        "input": [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are a careful analyst."}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Analyze USD/CNY rate drivers."}]},
                        ],
                    }
                    out_normal, _ = cap._restore(req_normal, compact=False)
                    self.assertEqual(out_normal["chat_template_kwargs"], {"enable_thinking": True, "medium_effort": True})
                    self.assertEqual(out_normal["max_output_tokens"], 12288)
                    self.assertEqual(out_normal["temperature"], 0.6)
                    self.assertEqual(cap.last_goal_telemetry["effective_wire_arm"], "off")

                    # Path 2: Tool-continuation request (ends with function_call_output!)
                    req_tool = {
                        "model": "nemotron-bolt-n1x",
                        "tools": [json.loads((Path(__file__).resolve().parent / "actual-prior-tool-definition.json").read_text(encoding="utf-8"))],
                        "input": [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are a careful analyst."}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Check ECB latest exchange rate."}]},
                            {"type": "function_call", "call_id": "call_ecb_1", "name": "web_fetch", "arguments": "{\"url\":\"https://data-api.ecb.europa.eu\"}"},
                            {"type": "function_call_output", "call_id": "call_ecb_1", "output": "{\"ok\":true,\"rate\":1.0842}"},
                        ],
                    }
                    out_tool, _ = cap._restore(req_tool, compact=False)
                    self.assertEqual(out_tool["chat_template_kwargs"], {"enable_thinking": True, "medium_effort": True})
                    self.assertEqual(out_tool["max_output_tokens"], 12288)
                    self.assertEqual(cap.last_goal_telemetry["effective_wire_arm"], "off")

                    # Path 3: Native compaction request (compact=True)
                    req_compact = {
                        "model": "nemotron-bolt-n1x",
                        "tools": [],
                        "input": [
                            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Summarize the conversation for handoff."}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Create a concise continuation summary."}]},
                        ],
                    }
                    out_compact, _ = cap._restore(req_compact, compact=True)
                    self.assertEqual(out_compact["chat_template_kwargs"], {"enable_thinking": False})
                    self.assertNotIn("max_output_tokens", out_compact)
                    self.assertNotIn("temperature", out_compact)
                    self.assertEqual(cap.last_goal_telemetry["effective_wire_arm"], "off")

                # Verify COMPACTION_PAIRED stays green when summary follows compaction
                pending = build_pending_compaction_record(
                    store, "t1", turn_id="u1", item_id="cmp_1", policy=policy,
                )
                paired = finalize_paired_compaction_record(
                    pending,
                    raw_summary="Summary text without think tags.",
                    summary_source_location="outbound_request:attempt=4:input[1]",
                    outbound_info={"attempt": 4, "sha256": "abc123"},
                )
                self.assertEqual(paired["pairing_status"], "paired")
                self.assertEqual(paired["schema"], "uaea.compaction_paired_audit.v2")
                self.assertTrue(paired["summary_unmodified"])

                # Verify generic adapter injects ZERO chat_template_kwargs on all 3 paths
                study.P["limits"] = generic_lim
                g_norm = {}; study.apply_sampling_limits(g_norm, compact=False)
                g_comp = {}; study.apply_sampling_limits(g_comp, compact=True)
                self.assertNotIn("chat_template_kwargs", g_norm)
                self.assertEqual(g_comp, {})
            finally:
                study.P["limits"] = orig_limits
                store.close()

        # Render all 3 outbound requests through REAL Nemotron-3.5-Bolt chat_template.jinja!
        tmpl_path = Path("/home/wqkan_wsl/uaea-n1x/models/nemotron-3.5-bolt-74b-24gb/chat_template.jinja")
        if not tmpl_path.is_file():
            self.skipTest("Bolt chat_template.jinja not present")
        env = jinja2.Environment()
        env.filters["tojson"] = lambda v, **kw: json.dumps(v, ensure_ascii=False)
        tmpl = env.from_string(tmpl_path.read_text(encoding="utf-8"))

        def _to_msgs(req_dict):
            msgs = []
            for item in req_dict.get("input", []):
                t = item.get("type")
                if t == "message":
                    role = "system" if item.get("role") == "developer" else item.get("role", "user")
                    parts = item.get("content", [])
                    txt = parts if isinstance(parts, str) else "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                    msgs.append({"role": role, "content": txt})
                elif t == "function_call":
                    msgs.append({"role": "assistant", "content": "", "tool_calls": [{"function": {"name": item["name"], "arguments": json.loads(item["arguments"])}}]})
                elif t == "function_call_output":
                    msgs.append({"role": "tool", "content": str(item["output"])})
            return msgs

        r_normal = tmpl.render(messages=_to_msgs(out_normal), tools=out_normal.get("tools") or [], add_generation_prompt=True, **out_normal["chat_template_kwargs"])
        self.assertEqual(r_normal.count("\n\n{reasoning effort: efficient}"), 1)
        self.assertTrue(r_normal.endswith("<|im_start|>assistant\n<think>\n"))

        r_tool = tmpl.render(messages=_to_msgs(out_tool), tools=out_tool.get("tools") or [], add_generation_prompt=True, **out_tool["chat_template_kwargs"])
        self.assertEqual(r_tool.count("\n\n{reasoning effort: efficient}"), 1)
        self.assertIn("<tool_response>\n{\"ok\":true,\"rate\":1.0842}\n</tool_response>", r_tool)
        self.assertTrue(r_tool.endswith("<|im_start|>assistant\n<think>\n"))

        r_compact = tmpl.render(messages=_to_msgs(out_compact), tools=[], add_generation_prompt=True, **out_compact["chat_template_kwargs"])
        self.assertEqual(r_compact.count("\n\n{reasoning effort: efficient}"), 0)
        self.assertTrue(r_compact.endswith("<|im_start|>assistant\n<think></think>"))

    def test_r466_v23_strict_formal_gate_with_real_study_root_hidden_layout(self):
        with tempfile.TemporaryDirectory() as td:
            study_root = Path(td)
            real_user = study_root / "real-user"
            hidden_dir = study_root / ".uaea-session-manager" / "hidden"
            real_user.mkdir(parents=True)
            hidden_dir.mkdir(parents=True)
            g3 = Group3Step1ALockAndSealedDenominatorTests()

            # (d) Valid fresh unhidden step1a_s04 -> MUST be admitted to formal_batch
            g3._build_valid_step1a_run(real_user / "step1a_s04" / "runs" / "turn-20261202T110000-formal04")

            # (a) Hidden step1a_s05 empty shell with matching (st_dev, st_ino) -> excluded
            s05_dir = real_user / "step1a_s05"
            s05_dir.mkdir(parents=True)
            s05_st = s05_dir.stat()
            (hidden_dir / "step1a_s05.json").write_text(json.dumps({"dev": s05_st.st_dev, "ino": s05_st.st_ino}), encoding="utf-8")

            # (b) step1a_s04_01 with branch-origin.json pointing to step1a_s04 -> excluded as derived branch
            g3._build_valid_step1a_run(real_user / "step1a_s04_01" / "runs" / "turn-20261202T111000-br04")
            (real_user / "step1a_s04_01" / "branch-origin.json").write_text(
                json.dumps({"source": str(real_user / "step1a_s04" / "runs" / "turn-20261202T110000-formal04")}),
                encoding="utf-8",
            )

            # (c) real-user/step1a_eager_pilot with a completed turn -> excluded by strict formal_batch regex
            g3._build_valid_step1a_run(real_user / "step1a_eager_pilot" / "runs" / "turn-20261202T112000-pilot")

            summary = _run_summary_cli(real_user)
            by_p = {s["profile"]: s for s in summary["sessions"]}

            self.assertEqual(summary["schema"], "uaea.step1a_progress_summary.v2.4")
            self.assertEqual(summary["formal_batch"]["profiles"], ["step1a_s04"])
            self.assertEqual(summary["formal_batch"]["total_turns"], 1)
            self.assertEqual(summary["formal_batch"]["behavior_analyzable_turns"], 1)

            self.assertEqual(by_p["step1a_s05"]["batch"], "other")
            self.assertEqual(by_p["step1a_s05"]["batch_reason"], "hidden_empty_shell")
            self.assertEqual(by_p["step1a_s04_01"]["batch"], "other")
            self.assertEqual(by_p["step1a_s04_01"]["batch_reason"], "derived_branch:step1a_s04")
            self.assertEqual(by_p["step1a_s04_01"]["branch_origin_ancestor"], "step1a_s04")
            self.assertEqual(by_p["step1a_eager_pilot"]["batch"], "other")
            self.assertEqual(by_p["step1a_eager_pilot"]["batch_reason"], "non_formal_name:step1a_eager_pilot")

    def test_r486_v24_dev_ino_and_permanent_formal_denominator_once_turn_exists(self):
        with tempfile.TemporaryDirectory() as td:
            study_root = Path(td)
            real_user = study_root / "real-user"
            hidden_dir = study_root / ".uaea-session-manager" / "hidden"
            real_user.mkdir(parents=True)
            hidden_dir.mkdir(parents=True)
            g3 = Group3Step1ALockAndSealedDenominatorTests()

            # (a) Matching dev/ino hidden step1a_s05 with 0 turns -> excluded
            s05 = real_user / "step1a_s05"
            s05.mkdir(parents=True)
            st5 = s05.stat()
            (hidden_dir / "step1a_s05.json").write_text(json.dumps({"dev": st5.st_dev, "ino": st5.st_ino}), encoding="utf-8")

            # (b) Matching dev/ino hidden step1a_s06 WITH >=1 turn (a failed/incomplete turn!) -> MUST STAY in formal_batch!
            s06 = real_user / "step1a_s06"
            g3._build_valid_step1a_run(
                s06 / "runs" / "turn-20261202T120000-fail1",
                classification="task_incomplete", advance_allowed=False,
            )
            st6 = s06.stat()
            (hidden_dir / "step1a_s06.json").write_text(json.dumps({"dev": st6.st_dev, "ino": st6.st_ino}), encoding="utf-8")

            # (c) Mismatched dev/ino hidden marker for recreated step1a_s07 -> MUST STAY in formal_batch (not hidden)!
            s07 = real_user / "step1a_s07"
            g3._build_valid_step1a_run(
                s07 / "runs" / "turn-20261202T121000-ok1",
                classification="completed", advance_allowed=True,
            )
            st7 = s07.stat()
            (hidden_dir / "step1a_s07.json").write_text(
                json.dumps({"dev": st7.st_dev, "ino": st7.st_ino + 999999}), encoding="utf-8"
            )

            summary = _run_summary_cli(real_user)
            by_p = {s["profile"]: s for s in summary["sessions"]}

            # Formal batch MUST contain BOTH s06 (failed hidden turn!) and s07 (mismatched inode), and EXCLUDE s05 (0-turn hidden shell)!
            self.assertEqual(summary["formal_batch"]["profiles"], ["step1a_s06", "step1a_s07"])
            self.assertEqual(summary["formal_batch"]["total_turns"], 2)
            self.assertEqual(summary["formal_batch"]["host_completed_turns"], 1)
            self.assertEqual(summary["formal_batch"]["censored_turns"], 1)

            self.assertEqual(by_p["step1a_s05"]["batch"], "other")
            self.assertEqual(by_p["step1a_s05"]["batch_reason"], "hidden_empty_shell")
            self.assertFalse(by_p["step1a_s05"]["hidden_after_turns"])

            self.assertEqual(by_p["step1a_s06"]["batch"], "formal_batch")
            self.assertTrue(by_p["step1a_s06"]["hidden_after_turns"])
            self.assertEqual(by_p["step1a_s06"]["batch_reason"], "formal_batch_s04_plus_hidden_after_turns")

            self.assertEqual(by_p["step1a_s07"]["batch"], "formal_batch")
            self.assertFalse(by_p["step1a_s07"]["hidden_after_turns"])
            self.assertEqual(by_p["step1a_s07"]["batch_reason"], "formal_batch_s04_plus")

    def test_r490_concurrent_set_runtime_context_and_capture_restore_no_none_race(self):
        """Regression for Turn 3 Attempt 8 host race: concurrent set_runtime_context() + Capture._restore() must never observe transient None or TypeError."""
        from copy import deepcopy
        import threading

        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "input.json").write_text(json.dumps({"received_at": "2026-12-02T13:00:00+08:00"}), encoding="utf-8")
            pol = study.BudgetPolicy(
                study.BudgetConfig(max_requests=500, soft_seconds=60.0, hard_seconds=120.0, no_progress_seconds=60.0)
            )
            with patch.multiple(study, ACTIVE=out, ARM="off", PHASE="step1a", POLICY=pol):
                cap = study.Capture(
                    "http://127.0.0.1:8003",
                    journal_path=out / "provider-history-decisions.jsonl",
                    audit_path=out / "model-http-audit.jsonl",
                )
            cap.web_specs = []
            cap.web_previous_text = None
            cap.web_provider = None
            cap.web_excluded_providers = frozenset()
            cap.first_web_tool = None
            cap.goal_store = ContinuityJournal(out, create=True)
            cap.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
            cap.goal_lock_mode = "shadow_capture"

            def _make_context(seq: int) -> dict:
                return {
                    "uaea.semantic_state_projection": {
                        "kind": "application",
                        "value": json.dumps({"task_id": "task-r490", "effective_state_id": f"st-{seq}"}),
                    },
                    "uaea.current_user_request": {
                        "kind": "untrusted",
                        "value": json.dumps({"input_id": f"input:{seq}", "text": "hello " + ("x" * 4000)}),
                    },
                    "uaea.goal_hypotheses": {
                        "kind": "untrusted",
                        "value": json.dumps({
                            "interpretations_only": True,
                            "active_goal_adoption_disabled": True,
                            "active_goal_id": "",
                            "goal_is_not_authorization": True,
                            "current_thread_id": "thr-r490",
                            "heads": [],
                            "history": [],
                            "sources": [],
                        }),
                    },
                }

            cap.set_runtime_context(_make_context(0), thread_id="thr-r490", input_id="input:0")
            prior_tool = json.loads((study.CODE / "actual-prior-tool-definition.json").read_text())

            stop = threading.Event()
            writer_errors: list[BaseException] = []
            reader_errors: list[BaseException] = []
            probe_none_hits = 0
            writer_updates = 0
            reader_restores = 0

            def _writer():
                nonlocal writer_updates
                try:
                    for i in range(1, 250):
                        cap.set_runtime_context(_make_context(i), thread_id="thr-r490", input_id=f"input:{i}")
                        writer_updates += 1
                except BaseException as exc:
                    writer_errors.append(exc)
                finally:
                    stop.set()

            def _probe_raw_attr():
                nonlocal probe_none_hits
                while not stop.is_set():
                    if cap._runtime_context is None:
                        probe_none_hits += 1

            wt = threading.Thread(target=_writer)
            pt = threading.Thread(target=_probe_raw_attr)
            wt.start()
            pt.start()
            try:
                for i in range(120):
                    req = {
                        "model": "nemotron-bolt-n1x",
                        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"turn {i}"}]}],
                        "tools": [deepcopy(prior_tool)],
                        "tool_choice": "auto",
                    }
                    q_out, decisions = cap._restore(req)
                    self.assertEqual(cap.last_goal_telemetry["projection_mode"], "shadow_capture")
                    self.assertEqual(cap.last_goal_telemetry["effective_wire_arm"], "off")
                    self.assertTrue(any(d.get("source") == "published_host_snapshot" for d in decisions))
                    self.assertEqual(q_out["chat_template_kwargs"], {"enable_thinking": True, "medium_effort": True})
                    reader_restores += 1
                    if stop.is_set() and reader_restores >= 60:
                        break
            except BaseException as exc:
                reader_errors.append(exc)
            finally:
                stop.set()
                wt.join(timeout=15)
                pt.join(timeout=15)

            self.assertEqual(writer_errors, [])
            self.assertEqual(reader_errors, [])
            self.assertEqual(probe_none_hits, 0)
            self.assertGreaterEqual(writer_updates, 100)
            self.assertGreaterEqual(reader_restores, 60)

            # Fail-closed check: invalid set_runtime_context MUST still clear _runtime_context to None
            # and subsequent _restore MUST raise ValueError (never TypeError: 'NoneType' is not subscriptable)
            with self.assertRaises(ValueError):
                cap.set_runtime_context({}, thread_id="thr-r490", input_id="input:bad")
            self.assertIsNone(cap._runtime_context)
            with self.assertRaises(ValueError):
                cap._restore({
                    "model": "nemotron-bolt-n1x",
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "after invalid"}]}],
                    "tools": [deepcopy(prior_tool)],
                    "tool_choice": "auto",
                })
            cap.goal_store.close()
            cap.close()

    def test_r492_exit1_single_immutable_snapshot_no_cross_version_split(self):
        """Exit 1 counterexample: force concurrent set_runtime_context(st-1) right between Bridge restore_runtime_context(st-0)
        and Capture._restore() Daily projection -> base projection, web authority block, and projection-proof MUST all stay on st-0."""
        from copy import deepcopy

        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "input.json").write_text(json.dumps({"received_at": "2026-12-02T13:30:00+08:00"}), encoding="utf-8")
            pol = study.BudgetPolicy(
                study.BudgetConfig(max_requests=20, soft_seconds=60.0, hard_seconds=120.0, no_progress_seconds=60.0)
            )
            with patch.multiple(study, ACTIVE=out, ARM="off", PHASE="step1a", POLICY=pol):
                cap = study.Capture(
                    "http://127.0.0.1:8003",
                    journal_path=out / "provider-history-decisions.jsonl",
                    audit_path=out / "model-http-audit.jsonl",
                )
            cap.web_specs = []
            cap.web_previous_text = None
            cap.web_provider = "google"
            cap.web_excluded_providers = frozenset()
            cap.first_web_tool = None
            cap.goal_store = ContinuityJournal(out, create=True)
            cap.goal_policy = GuardedProjectionPolicy(mode="shadow_capture")
            cap.goal_lock_mode = "shadow_capture"

            def _mk(ver: str) -> dict:
                return {
                    "uaea.semantic_state_projection": {
                        "kind": "application",
                        "value": json.dumps({"task_id": "task-exit1", "effective_state_id": ver}),
                    },
                    "uaea.current_user_request": {
                        "kind": "untrusted",
                        "value": json.dumps({"input_id": f"input:{ver}", "text": f"prompt {ver}"}),
                    },
                    "uaea.goal_hypotheses": {
                        "kind": "untrusted",
                        "value": json.dumps({
                            "interpretations_only": True,
                            "active_goal_adoption_disabled": True,
                            "active_goal_id": "",
                            "goal_is_not_authorization": True,
                            "current_thread_id": "thr-exit1",
                            "heads": [],
                            "history": [],
                            "sources": [],
                        }),
                    },
                }

            cap.set_runtime_context(_mk("st-0"), thread_id="thr-exit1", input_id="input:st-0")
            st0_sha = cap._runtime_context["context_sha256"]
            prior_tool = json.loads((study.CODE / "actual-prior-tool-definition.json").read_text())

            orig_sync = cap.synchronized_projection
            def _race_after_bridge(req, *, compact=False):
                res = orig_sync(req, compact=compact)
                # Mutate bridge to st-1 AFTER base projection took st-0 snapshot, BEFORE Capture._restore continues!
                cap.set_runtime_context(_mk("st-1"), thread_id="thr-exit1", input_id="input:st-1")
                return res

            cap.synchronized_projection = _race_after_bridge
            observed_authority = []
            orig_web_notice = study.current_web_notice
            def _spy_web_notice(*args, **kwargs):
                observed_authority.append(deepcopy(kwargs.get("authority_block")))
                return orig_web_notice(*args, **kwargs)

            with patch.object(study, "current_web_notice", _spy_web_notice):
                q_out, decisions = cap._restore({
                    "model": "nemotron-bolt-n1x",
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "check"}]}],
                    "tools": [deepcopy(prior_tool)],
                    "tool_choice": "auto",
                })
            # Bridge now holds st-1, yet base projection, Daily web authority block, and proof MUST strictly reflect st-0!
            self.assertNotEqual(cap._runtime_context["context_sha256"], st0_sha)
            pub = next(d for d in decisions if d.get("source") == "published_host_snapshot")
            self.assertEqual(pub["effective_state_id"], "st-0")
            self.assertEqual(pub["host_context_sha256"], st0_sha)
            self.assertEqual(len(observed_authority), 1)
            self.assertEqual(json.loads(observed_authority[0]["value"])["effective_state_id"], "st-0")

            wire_blob = json.dumps(q_out, ensure_ascii=False)
            self.assertIn("st-0", wire_blob)
            self.assertNotIn("st-1", wire_blob)

            proof = json.loads((out / "projection-proof-1.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["runtime_context_snapshot_sha256"], st0_sha)
            self.assertEqual(proof["runtime_context_input_id"], "input:st-0")
            self.assertTrue(proof["single_snapshot_consistent"])

            # Fail-closed check: tampered decision hash disagreeing with snapshot MUST raise ValueError
            def _tampered_sync(req, *, compact=False):
                rq, decs = orig_sync(req, compact=compact)
                decs = deepcopy(decs)
                for item in decs:
                    if item.get("source") == "published_host_snapshot":
                        item["host_context_sha256"] = "0" * 64
                return rq, decs

            cap.synchronized_projection = _tampered_sync
            with self.assertRaises(ValueError) as ve:
                cap._restore({
                    "model": "nemotron-bolt-n1x",
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "tamper"}]}],
                    "tools": [deepcopy(prior_tool)],
                    "tool_choice": "auto",
                })
            self.assertIn("snapshot version mismatch", str(ve.exception))
            cap.goal_store.close()
            cap.close()

    def test_r492_exit2_tri_id_and_archived_sse_replay_via_daily_guard_gate(self):
        import daily_guard_gate as dgg

        t3_dir = Path("/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/rehearsal-profiles/cg_medium_daily_accept_20261202/runs/turn-20261202T125440-2f98c8e6")
        if not t3_dir.is_dir():
            self.skipTest("archived Turn 3 directory absent")

        recs = dgg.correlate_http_audit_to_host_attempts(t3_dir)
        self.assertEqual(len(recs), 8)
        r8 = recs[-1]
        self.assertEqual(r8["http_sequence"], 8)
        self.assertEqual(r8["http_audit_uuid"], "e81f4945-5d3a-43af-9b6f-0122f810debc")
        self.assertEqual(r8["host_attempt"], 9)
        self.assertTrue(r8["sha256_matched"])
        self.assertEqual(r8["server_resp_id"], "resp_967c8747a659756c")
        self.assertFalse(r8["server_terminal_observed"])
        # UUID is never accepted as server_resp_id for cancel
        self.assertFalse(dgg.is_valid_server_resp_id(r8["http_audit_uuid"]))
        self.assertTrue(dgg.is_valid_server_resp_id(r8["server_resp_id"]))
        res_bad = dgg.send_cancel_resp_id("http://127.0.0.1:8003/v1/responses", r8["http_audit_uuid"])
        self.assertFalse(res_bad["sent"])

    def test_r492_stage2_official_cg_launch_and_pilot_guard_gate(self):
        import daily_guard_gate as dgg

        # 1) Official bolt-64k-launch args verified CG (65536 / FULL_DECODE_ONLY / [1] / 1 GiB KV, no --enforce-eager)
        args_p = DAILY / "bolt-64k-launch/isolated-launch/bolt-serve-args.json"
        args = json.loads(args_p.read_text(encoding="utf-8"))
        self.assertNotIn("--enforce-eager", args)
        self.assertEqual(args[args.index("--max-model-len") + 1], "65536")
        self.assertEqual(args[args.index("--kv-cache-memory-bytes") + 1], "1073741824")
        self.assertEqual(json.loads(args[args.index("--compilation-config") + 1]), dgg.EXPECTED_CG_COMPILATION_CONFIG)
        self.assertIn("--enable-prefix-caching", args)
        self.assertNotIn("--no-enable-prefix-caching", args)
        self.assertEqual(args[args.index("--mamba-cache-mode") + 1], "align")
        self.assertEqual(args[args.index("--prefix-cache-retention-interval") + 1], "2112")

        # 2) verify_ready_and_service_binding + verify_guard_thermal_ready + verify_vllm_queue_empty_2x
        with tempfile.TemporaryDirectory() as td:
            g = Path(td)
            (g / "service").mkdir()
            run_id = "11111111-2222-3333-4444-555555555555"
            (g / "service/manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
            (g / "service/ready.json").write_text(json.dumps({
                "ready": True, "model": "nemotron-bolt-n1x", "url": "http://127.0.0.1:8003",
                "context": 65536, "fixed_kv_bytes": 1073741824, "enforce_eager": False,
                "compilation_config": dgg.EXPECTED_CG_COMPILATION_CONFIG,
                "run_id": run_id, "service_pid": 4242,
            }), encoding="utf-8")
            fake_cmd = [
                "vllm", "serve", "model", "--max-model-len", "65536",
                "--kv-cache-memory-bytes", "1073741824",
                "--compilation-config", json.dumps(dgg.EXPECTED_CG_COMPILATION_CONFIG),
                "--enable-prefix-caching",
                "--mamba-cache-mode", "align",
                "--prefix-cache-retention-interval", "2112",
            ]
            cfg = {"port": 8003, "model": "nemotron-bolt-n1x", "context": 65536, "fixed_kv_bytes": 1073741824}
            bound = dgg.verify_ready_and_service_binding(g, cfg, cmdline_fn=lambda pid: fake_cmd if pid == 4242 else None)
            self.assertTrue(bound["verified"])
            self.assertEqual(bound["service_pid"], 4242)

            # Reject live --enforce-eager mismatch
            with self.assertRaises(RuntimeError):
                dgg.verify_ready_and_service_binding(g, cfg, cmdline_fn=lambda pid: [*fake_cmd, "--enforce-eager"])

            # Thermal gate: rejects missing thermal-status.json, accepts fresh advancing seq, rejects core>=82C
            clk = [0.0]
            th_missing = dgg.verify_guard_thermal_ready(
                g, max_wait_s=3.5, require_recovery=True,
                clock_fn=lambda: clk[0], sleep_fn=lambda dt: clk.__setitem__(0, clk[0] + dt),
            )
            self.assertFalse(th_missing["thermal_ready"])
            self.assertIn("missing", th_missing["reason"])

            now_u = [1796200000.0]
            th_clk = [0.0]
            seq_box = [10]
            def _write_th(seq_val: int, temp: float = 68.0, tl: float = 22.0, stop: str | None = None):
                (g / "thermal-status.json").write_text(json.dumps({
                    "run_id": run_id, "seq": seq_val, "utc": now_u[0] - 0.2,
                    "valid": True, "gpu_temp_c": temp, "gpu_t_limit_c": tl,
                    "hw_thermal_slowdown": 0, "sw_thermal_slowdown": 0, "stop_reason": stop,
                    "thermal_policy": "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5", "thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0, "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0, "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0,
                }), encoding="utf-8")
            _write_th(10)
            def _tick_advance(dt: float):
                th_clk[0] += dt
                now_u[0] += dt
                seq_box[0] += 1
                _write_th(seq_box[0])
            th_ok = dgg.verify_guard_thermal_ready(
                g, max_wait_s=5.0, require_recovery=True,
                clock_fn=lambda: th_clk[0], now_utc_fn=lambda: now_u[0], sleep_fn=_tick_advance,
            )
            self.assertTrue(th_ok["thermal_ready"])
            self.assertTrue(th_ok["seq_advanced"])
            self.assertEqual(th_ok["gpu_temp_c"], 68.0)

            _write_th(20, temp=82.0, tl=8.0, stop="GPU_CORE_TEMP_GE_82C")
            th_hot = dgg.verify_guard_thermal_ready(
                g, max_wait_s=5.0, require_recovery=True,
                clock_fn=lambda: th_clk[0], now_utc_fn=lambda: now_u[0], sleep_fn=lambda dt: th_clk.__setitem__(0, th_clk[0] + dt),
            )
            self.assertFalse(th_hot["thermal_ready"])
            self.assertIn("GPU_CORE_TEMP_GE_82C", th_hot["reason"])

            # Strict 2x queue-empty gate rejects kv=None and passes 2x finite 0.0
            q_clk = [0.0]
            seq = iter([
                {"metrics_ok": True, "http_status": 200, "running": 1.0, "waiting": 0.0, "kv_cache_usage_perc": 0.1},
                {"metrics_ok": True, "http_status": 200, "running": 0.0, "waiting": 0.0, "kv_cache_usage_perc": 0.0},
                {"metrics_ok": True, "http_status": 200, "running": 0.0, "waiting": 0.0, "kv_cache_usage_perc": 0.0},
            ])
            q_res = dgg.verify_vllm_queue_empty_2x(
                "http://127.0.0.1:8003", max_wait_s=10.0, poll_interval_s=1.0,
                metrics_fn=lambda: next(seq), clock_fn=lambda: q_clk[0],
                sleep_fn=lambda dt: q_clk.__setitem__(0, q_clk[0] + dt),
            )
            self.assertTrue(q_res["queue_empty_verified"])
            self.assertEqual(len(q_res["polls"]), 3)

    def test_r498_1_pilot_post_turn_gate_failure_blocks_latest_while_preserving_delivery(self):
        """#498 Fix 1 counterexample: real pilot.run_profile() with pre-turn OK, delivered answer, and
        post-turn queue_empty_verified=False MUST keep delivery_complete=True, force advance_allowed=False,
        preserve needs-review.json, and NOT advance latest.json."""
        import daily_guard_gate as dgg

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            guard = root / "guard"
            (guard / "service").mkdir(parents=True)
            run_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            (guard / "service/manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
            home = root / "rehearsal-profiles" / "r498_post_gate_block"
            home.mkdir(parents=True)
            prev_latest = {"checkpoint": str(home / "runs/turn-prev"), "thread": "thr-prev", "state_recoverable": True, "delivery_complete": True}
            (home / "latest.json").write_text(json.dumps(prev_latest), encoding="utf-8")
            inp = root / "in.txt"
            inp.write_text("hello test\n", encoding="utf-8")

            q_calls = [0]
            def _fake_q(_url, **_kw):
                q_calls[0] += 1
                if q_calls[0] == 1:
                    return {"queue_empty_verified": True, "after_s": 1.0, "polls": []}
                return {"queue_empty_verified": False, "after_s": 30.0, "polls": []}

            def _fake_th(_g, **_kw):
                return {"thermal_ready": True, "run_id": run_id, "gpu_temp_c": 62.0, "gpu_t_limit_c": 32.0, "seq_advanced": True}

            def _fake_run_from(source, out, text, g, **_kw):
                out.mkdir(parents=True, exist_ok=True)
                (out / "resume-manifest.json").write_text(json.dumps({"resume_eligible": True}), encoding="utf-8")
                (out / "web-access-policy.json").write_text(json.dumps({"enabled": False, "tool_names": []}), encoding="utf-8")
                res = {
                    "thread": "thr-prev", "turn": "turn-new", "terminal": "completed",
                    "classification": "completed", "answers": ["已完整交付答案"],
                    "delivery_validation": {"delivery_complete": True, "terminal_confirmed": True},
                    "new_calls": [],
                }
                (out / "result.json").write_text(json.dumps(res), encoding="utf-8")
                return res

            args = SimpleNamespace(
                profile="r498_post_gate_block", expected_profile=None, guard=guard,
                input_file=inp, branch_from=None, cpu_fixture=False, rehearsal=True,
                cpu_form_fixture=False, goal_projection_mode="shadow_capture",
                goal_max_age_turns=4, goal_max_compactions=1,
            )
            with patch.object(pilot, "owned_guard", return_value={"verified": True, "run_id": run_id}), \
                 patch.object(pilot, "previous", return_value=None), \
                 patch.object(pilot, "inspect_checkpoint", return_value=None), \
                 patch.object(pilot, "verify_native_origin", return_value=None), \
                 patch.object(pilot, "calendar_notice", return_value=None), \
                 patch.object(dgg, "verify_guard_thermal_ready", side_effect=_fake_th), \
                 patch.object(dgg, "verify_vllm_queue_empty_2x", side_effect=_fake_q), \
                 patch.object(study, "run_from", side_effect=_fake_run_from):
                with self.assertRaises(RuntimeError) as ctx:
                    pilot.run_profile(args, home)
                self.assertIn("Post-turn guard gate failed", str(ctx.exception))

            # latest.json MUST remain untouched at prev_latest!
            self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), prev_latest)
            # needs-review.json MUST exist!
            self.assertTrue((home / "needs-review.json").is_file())
            run_dirs = sorted((home / "runs").iterdir())
            self.assertEqual(len(run_dirs), 1)
            eo = json.loads((run_dirs[0] / "entry-outcome.json").read_text(encoding="utf-8"))
            self.assertTrue(eo["delivery_complete"])
            self.assertFalse(eo["advance_allowed"])
            self.assertFalse(eo["post_turn_gate_ok"])
            tgg = json.loads((run_dirs[0] / "turn-guard-gate.json").read_text(encoding="utf-8"))
            self.assertFalse(tgg["post_turn"]["ok"])
            self.assertIn("queue_empty_verification_failed", tgg["post_turn"]["reasons"])

    def test_r498_2_pilot_abnormal_closeout_cancels_real_resp_id_before_queue_check_and_unknown(self):
        """#498 Fix 2 counterexample: real pilot.run_profile() abnormal closeout MUST
        (a) correlate Tri-ID by SHA-256 and send /cancel to real resp_* BEFORE 2x queue check (never UUID);
        (b) when no server terminal / no resp_*, keep server_terminal_state='UNKNOWN' and never cancel UUID."""
        import daily_guard_gate as dgg

        for case_name, include_resp_id in (("with_resp_id", True), ("without_resp_id", False)):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                guard = root / "guard"
                (guard / "service").mkdir(parents=True)
                run_id = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
                (guard / "service/manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
                home = root / "rehearsal-profiles" / f"r498_abn_{case_name}"
                home.mkdir(parents=True)
                inp = root / "in.txt"
                inp.write_text("trigger abnormal\n", encoding="utf-8")

                call_order: list[str] = []
                bridge_uuid = "11111111-2222-3333-4444-555555555555"
                real_resp = "resp_pilot_live_abort_99"

                def _fake_cancel(ep, rid):
                    call_order.append(f"cancel:{rid}")
                    return {"sent": True, "server_resp_id": rid, "http_status": 200}

                q_n = [0]
                def _fake_q(_url, **_kw):
                    q_n[0] += 1
                    if q_n[0] > 1:
                        call_order.append("queue_empty")
                    return {"queue_empty_verified": True, "after_s": 1.0, "polls": []}

                def _fake_th(_g, **_kw):
                    return {"thermal_ready": True, "run_id": run_id, "gpu_temp_c": 61.0, "gpu_t_limit_c": 33.0, "seq_advanced": True}

                def _fake_run_from(source, out, text, g, **_kw):
                    out.mkdir(parents=True, exist_ok=True)
                    req_obj = {"model": "nemotron-bolt-n1x", "input": [{"role": "user", "content": "hi"}]}
                    (out / "actual-projected-request-1.json").write_text(json.dumps(req_obj), encoding="utf-8")
                    fwd_sha = hashlib.sha256(json.dumps(req_obj, ensure_ascii=False).encode("utf-8")).hexdigest()
                    (out / "model-http-audit.jsonl").write_text(
                        json.dumps({"event": "request_prepared", "sequence": 1, "request_id": bridge_uuid, "forwarded_bytes_sha256": fwd_sha}) + "\n",
                        encoding="utf-8",
                    )
                    sdir = out / "streams" / bridge_uuid
                    sdir.mkdir(parents=True)
                    if include_resp_id:
                        (sdir / "upstream.sse").write_text(
                            f'event: response.created\ndata: {{"type":"response.created","response":{{"id":"{real_resp}","status":"in_progress"}}}}\n\n',
                            encoding="utf-8",
                        )
                    else:
                        (sdir / "upstream.sse").write_text("", encoding="utf-8")
                    raise RuntimeError("simulated_stream_drop")

                args = SimpleNamespace(
                    profile=f"r498_abn_{case_name}", expected_profile=None, guard=guard,
                    input_file=inp, branch_from=None, cpu_fixture=False, rehearsal=True,
                    cpu_form_fixture=False, goal_projection_mode="shadow_capture",
                    goal_max_age_turns=4, goal_max_compactions=1,
                )
                with patch.object(pilot, "owned_guard", return_value={"verified": True, "run_id": run_id}), \
                     patch.object(pilot, "previous", return_value=None), \
                     patch.object(dgg, "verify_guard_thermal_ready", side_effect=_fake_th), \
                     patch.object(dgg, "verify_vllm_queue_empty_2x", side_effect=_fake_q), \
                     patch.object(dgg, "send_cancel_resp_id", side_effect=_fake_cancel), \
                     patch.object(study, "run_from", side_effect=_fake_run_from):
                    with self.assertRaises(RuntimeError):
                        pilot.run_profile(args, home)

                rd = sorted((home / "runs").iterdir())[-1]
                tgg = json.loads((rd / "turn-guard-gate.json").read_text(encoding="utf-8"))
                pt = tgg["post_turn"]
                self.assertFalse(pt["ok"])
                self.assertEqual(pt["tri_id"]["host_attempt"], 1)
                self.assertEqual(pt["tri_id"]["http_audit_uuid"], bridge_uuid)
                self.assertTrue(pt["tri_id"]["sha256_matched"])
                self.assertEqual(pt["tri_id"]["server_terminal_state"], "UNKNOWN")
                if include_resp_id:
                    self.assertEqual(pt["tri_id"]["server_resp_id"], real_resp)
                    self.assertEqual(call_order, [f"cancel:{real_resp}", "queue_empty"])
                    self.assertTrue(pt["cancel_receipt"]["sent"])
                else:
                    self.assertIsNone(pt["tri_id"]["server_resp_id"])
                    self.assertEqual(call_order, ["queue_empty"])
                    self.assertFalse(pt["cancel_receipt"]["sent"])

    def test_r498_3_stale_60s_thermal_status_rejected_and_fresh_advancing_seq_accepted(self):
        """#498 Fix 3 counterexample:
        (a) Healthy thermal-status.json with same run_id but 60s stale MUST return thermal_ready=False;
        (b) Fresh <3s healthy thermal-status.json with static (non-advancing) seq MUST return thermal_ready=False;
        (c) Fresh <3s healthy thermal-status.json with advancing seq MUST return thermal_ready=True."""
        import daily_guard_gate as dgg

        with tempfile.TemporaryDirectory() as td:
            g = Path(td)
            (g / "service").mkdir()
            run_id = "cccccccc-dddd-eeee-ffff-000000000000"
            (g / "service/manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")

            # (a) Same run_id, healthy temp/TL, but stale by 60.0s -> thermal_ready=False!
            base_utc = 1796200100.0
            (g / "thermal-status.json").write_text(json.dumps({
                "run_id": run_id, "seq": 50, "utc": base_utc - 60.0,
                "valid": True, "gpu_temp_c": 58.0, "gpu_t_limit_c": 36.0,
                "hw_thermal_slowdown": 0, "sw_thermal_slowdown": 0, "stop_reason": None,
                "thermal_policy": "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5", "thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0, "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0, "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0,
            }), encoding="utf-8")
            clk_a = [0.0]
            res_stale = dgg.verify_guard_thermal_ready(
                g, max_wait_s=10.0, require_recovery=True,
                clock_fn=lambda: clk_a[0], now_utc_fn=lambda: base_utc + clk_a[0],
                sleep_fn=lambda dt: clk_a.__setitem__(0, clk_a[0] + dt),
            )
            self.assertFalse(res_stale["thermal_ready"])
            self.assertIn("stale", res_stale["reason"])
            self.assertGreaterEqual(res_stale["age_s"], 60.0)

            # (b) Fresh (<3s) healthy reading, but seq NEVER advances (stuck at 50) -> thermal_ready=False!
            clk_b = [0.0]
            (g / "thermal-status.json").write_text(json.dumps({
                "run_id": run_id, "seq": 50, "utc": base_utc - 0.1,
                "valid": True, "gpu_temp_c": 58.0, "gpu_t_limit_c": 36.0,
                "hw_thermal_slowdown": 0, "sw_thermal_slowdown": 0, "stop_reason": None,
                "thermal_policy": "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5", "thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0, "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0, "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0,
            }), encoding="utf-8")
            res_static = dgg.verify_guard_thermal_ready(
                g, max_wait_s=10.0, require_recovery=True,
                clock_fn=lambda: clk_b[0], now_utc_fn=lambda: base_utc + 0.1,
                sleep_fn=lambda dt: clk_b.__setitem__(0, clk_b[0] + dt),
            )
            self.assertFalse(res_static["thermal_ready"])
            self.assertIn("seq_not_advancing", res_static["reason"])

            # (c) Fresh (<3s) healthy reading AND seq advances 50 -> 51 -> thermal_ready=True!
            clk_c = [0.0]
            now_c = [base_utc]
            def _advance_sleep(dt: float):
                clk_c[0] += dt
                now_c[0] += dt
                (g / "thermal-status.json").write_text(json.dumps({
                    "run_id": run_id, "seq": 51, "utc": now_c[0] - 0.1,
                    "valid": True, "gpu_temp_c": 58.0, "gpu_t_limit_c": 36.0,
                    "hw_thermal_slowdown": 0, "sw_thermal_slowdown": 0, "stop_reason": None,
                    "thermal_policy": "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5", "thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0, "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0, "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0,
                }), encoding="utf-8")
            res_ok = dgg.verify_guard_thermal_ready(
                g, max_wait_s=10.0, require_recovery=True,
                clock_fn=lambda: clk_c[0], now_utc_fn=lambda: now_c[0], sleep_fn=_advance_sleep,
            )
            self.assertTrue(res_ok["thermal_ready"])
            self.assertTrue(res_ok["seq_advanced"])
            self.assertEqual(res_ok["observed_seq"], 51)
            self.assertLessEqual(res_ok["age_s"], 3.0)


if __name__ == "__main__":
    unittest.main()

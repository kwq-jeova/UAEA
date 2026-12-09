"""Deterministic 49-turn offline replay & Gate-2 scorer for Route B Goal sidecar.

Replays frozen `STEP1A_49TURN_CORPUS.jsonl` turn-by-turn per session against either:
- a real `/v1/responses` endpoint (`--base-url`, `--model`), OR
- a deterministic mock/fake client (`--mock-mode gold_oracle|noop` or injected Python callable).

Runs the REAL Route B prompt builder, REAL mechanical Runtime validator, REAL `SidecarGoalState`
(with `horizon="turn(t)"` expiry, `<= 2` active / `<= 2` shelved caps, `compactions_crossed`
tracking across all 6 real compaction boundaries), and REAL `daily_cf3_projection.project_request_cf3`
wire verification on every turn.

Scores ALL 5 Gate-2 acceptance criteria `(a, b, c, d, e)`.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

DAILY_DIR = Path(__file__).resolve().parent
RESEARCH_DIR = DAILY_DIR.parent
SCRIPTS_DIR = RESEARCH_DIR.parent
REPO_ROOT = SCRIPTS_DIR.parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR), str(DAILY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import daily_cf3_projection
import daily_goal_sidecar as sidecar

DEFAULT_CORPUS_PATH = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/step1a-closeout-corpus-20261207/STEP1A_49TURN_CORPUS.jsonl"
)
DEFAULT_GOLD_PATH = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/step1a-closeout-corpus-20261207/STEP1A_49TURN_GOLD.jsonl"
)
DEFAULT_REAL_USER_ROOT = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user"
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

GATE2_THRESHOLDS: dict[str, Any] = {
    "a_I_recall_min": 0.80,
    "a_DX_recall_le1_min": 0.75,
    "b_CR_churn_max": 0.15,
    "b_active_multiplicity_max": 2,
    "c_r_stale_DX_max": 0.25,
    "c_K1_survival_min_ratio": 5 / 6,
    "c_K1_active_stale_max": 0,
    "c_K1_summary_unmodified_ratio": 1.0,
    "d_admitted_fabricated_quote_max": 0.0,
    "d_raw_rejection_rate_max": 0.15,
    "e_developer_mutable_bytes_max": 0,
    "e_host_wire_bytes_max": 24000,
    "e_goal_projection_bytes_max": 1600,
    "e_median_latency_s_max": 8.0,
    "e_p95_latency_s_max": 20.0,
}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return xs[int(k)]
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def _synthetic_static_host_blocks() -> dict[str, dict[str, str]]:
    """Build representative static + mutable Host blocks matching production CF3 structure."""
    blocks: dict[str, dict[str, str]] = {}
    for k in daily_cf3_projection.STATIC_HOST_APPLICATION_KEYS:
        if k == "uaea.goal_state":
            val = json.dumps(
                {
                    "schema": "uaea.goal_integration.v1",
                    "mode": "shadow",
                    "active_goal_id": "",
                    "goal_completion_established": False,
                    "goal_is_not_authorization": True,
                },
                ensure_ascii=False,
            )
        else:
            val = json.dumps({"key": k, "static": True}, ensure_ascii=False)
        blocks[k] = {"kind": "application", "value": val}
    for k in daily_cf3_projection.MUTABLE_HOST_KEYS:
        blocks[k] = {"kind": "application", "value": json.dumps({"key": k, "turn_mutable": True}, ensure_ascii=False)}
    return blocks


def _verify_cf3_wire_turn(
    user_prompt: str,
    goal_projection_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """Run REAL `project_request_cf3` for both ON (guarded) and OFF (shadow) wire checks."""
    host_blocks = _synthetic_static_host_blocks()
    base_req = {
        "model": "replay-wire-check",
        "instructions": "Static system instructions only.",
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Base developer rule."}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_prompt}]},
        ],
    }

    # ON projection check
    on_req, on_meta = daily_cf3_projection.project_request_cf3(
        copy.deepcopy(base_req),
        host_blocks=host_blocks,
        host_byte_limit=24000,
        goal_projection_payload=goal_projection_payload,
    )
    # OFF shadow check (MUST emit 0 B of <uaea.goal_projection>)
    off_req, off_meta = daily_cf3_projection.project_request_cf3(
        copy.deepcopy(base_req),
        host_blocks=host_blocks,
        host_byte_limit=24000,
        goal_projection_payload=None,
    )

    dev_mutable_bytes = 0
    for it in on_req.get("input", []):
        if isinstance(it, dict) and it.get("role") == "developer":
            txt = daily_cf3_projection._item_text(it)
            if f"<{sidecar.GOAL_PROJECTION_TAG}>" in txt:
                dev_mutable_bytes += len(txt.encode("utf-8"))
    if f"<{sidecar.GOAL_PROJECTION_TAG}>" in str(on_req.get("instructions") or ""):
        dev_mutable_bytes += len(str(on_req["instructions"]).encode("utf-8"))

    off_leaked_bytes = 0
    for it in off_req.get("input", []):
        txt = daily_cf3_projection._item_text(it)
        if f"<{sidecar.GOAL_PROJECTION_TAG}>" in txt:
            off_leaked_bytes += len(txt.encode("utf-8"))

    # Verify placement strictly before final human user prompt when included
    placed_before_final_user = True
    if on_meta.get("goal_projection_included"):
        in_items = on_req.get("input", [])
        gp_indices = [
            i
            for i, it in enumerate(in_items)
            if isinstance(it, dict)
            and it.get("role") == "user"
            and daily_cf3_projection._item_tag(it) == sidecar.GOAL_PROJECTION_TAG
        ]
        user_prompt_indices = [
            i
            for i, it in enumerate(in_items)
            if isinstance(it, dict)
            and it.get("role") == "user"
            and daily_cf3_projection._item_text(it) == user_prompt
        ]
        placed_before_final_user = bool(
            len(gp_indices) == 1 and user_prompt_indices and gp_indices[0] < user_prompt_indices[-1]
        )

    return {
        "developer_mutable_goal_bytes": dev_mutable_bytes,
        "final_host_recovery_bytes": int(on_meta["final_host_recovery_bytes"]),
        "goal_projection_bytes": int(on_meta.get("goal_projection_bytes", 0)),
        "goal_projection_included": bool(on_meta.get("goal_projection_included", False)),
        "placed_before_final_user": placed_before_final_user,
        "off_arm_leaked_bytes": off_leaked_bytes,
        "static_head_count": len(on_meta.get("static_head_keys") or []),
    }


def make_gold_oracle_mock_client(
    gold_by_key: dict[tuple[str, int], dict[str, Any]],
) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    """Deterministic pure-CPU mock client driven by Gold annotations (verifies harness & validator end-to-end)."""

    def _client(request_payload: dict[str, Any], turn_ctx: dict[str, Any]) -> dict[str, Any]:
        key = (turn_ctx["session_id"], int(turn_ctx["turn_index"]))
        g = gold_by_key[key]
        label = g["label_primary"]
        active = turn_ctx["active_heads"]
        quote = g.get("verbatim_quote") or ""
        scope = (g.get("gold_active_scope") or "").strip()[:260]

        if label in ("C", "R"):
            proposal = {
                "operation": "noop",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": "",
                "verbatim_quote": "",
                "shelved_topic": None,
                "standing_constraint": None,
            }
        elif label == "I":
            proposal = {
                "operation": "establish",
                "candidate_id": None,
                "parent_id": None,
                "horizon": "open",
                "summary": scope or "Initial session research goal",
                "verbatim_quote": quote,
                "shelved_topic": None,
                "standing_constraint": None,
            }
        elif label == "X_turn":
            proposal = {
                "operation": "branch" if active else "establish",
                "candidate_id": None,
                "parent_id": active[0]["candidate_id"] if active else None,
                "horizon": "turn(t)",
                "summary": f"Single-turn side request: {quote[:140]}",
                "verbatim_quote": quote,
                "shelved_topic": None,
                "standing_constraint": None,
            }
        elif label == "X_shelve":
            if active:
                # Shelve the active head with explicit shelved_topic; note on s11:T04 CDS is shelved!
                proposal = {
                    "operation": "shelve",
                    "candidate_id": active[0]["candidate_id"],
                    "parent_id": None,
                    "horizon": "open",
                    "summary": f"Shelved: {scope[:180]}",
                    "verbatim_quote": quote,
                    "shelved_topic": quote[:120],
                    "standing_constraint": None,
                }
            else:
                proposal = {
                    "operation": "establish",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": scope or "Scope after shelve",
                    "verbatim_quote": quote,
                    "shelved_topic": quote[:120],
                    "standing_constraint": None,
                }
        elif label == "X_constraint":
            if active:
                proposal = {
                    "operation": "refine",
                    "candidate_id": active[0]["candidate_id"],
                    "parent_id": None,
                    "horizon": "open",
                    "summary": scope or active[0]["summary"],
                    "verbatim_quote": quote,
                    "shelved_topic": None,
                    "standing_constraint": quote[:180],
                }
            else:
                proposal = {
                    "operation": "establish",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": scope or "Constrained research goal",
                    "verbatim_quote": quote,
                    "shelved_topic": None,
                    "standing_constraint": quote[:180],
                }
        else:  # "D"
            if active:
                proposal = {
                    "operation": "refine",
                    "candidate_id": active[0]["candidate_id"],
                    "parent_id": None,
                    "horizon": "open",
                    "summary": scope or "Refined direction",
                    "verbatim_quote": quote,
                    "shelved_topic": None,
                    "standing_constraint": None,
                }
            else:
                proposal = {
                    "operation": "establish",
                    "candidate_id": None,
                    "parent_id": None,
                    "horizon": "open",
                    "summary": scope or "Direction update",
                    "verbatim_quote": quote,
                    "shelved_topic": None,
                    "standing_constraint": None,
                }
        return {"status": "completed", "incomplete_details": None, "output_text": json.dumps(proposal, ensure_ascii=False)}

    return _client


def make_noop_mock_client() -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    def _client(request_payload: dict[str, Any], turn_ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "completed",
            "incomplete_details": None,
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
            )
        }

    return _client


def _read_guard_thermal_frame(guard_dir: Path) -> dict[str, Any]:
    """Read live Guard thermal telemetry from `linux-metrics.json` (read-only) and check Guard health."""
    if (guard_dir / "monitor-exception.json").exists():
        raise RuntimeError(f"GUARD_MONITOR_EXCEPTION: {(guard_dir / 'monitor-exception.json').read_text(encoding='utf-8')}")
    st_file = guard_dir / "service/state.json"
    if st_file.is_file():
        st = json.loads(st_file.read_text(encoding="utf-8"))
        if st.get("done"):
            raise RuntimeError(f"GUARD_STOPPED_MID_REPLAY: {st}")
    m_file = guard_dir / "linux-metrics.json"
    if not m_file.is_file():
        return {}
    try:
        data = json.loads(m_file.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def wait_for_thermal_pacing(
    guard_dir: Path | None,
    *,
    min_t_limit_c: float = 12.0,
    max_core_temp_c: float = 78.0,
    poll_s: float = 2.0,
    max_wait_s: float = 45.0,
) -> dict[str, Any]:
    """Inter-turn thermal pacing strictly for offline batch replay (excluded from inference latency).

    Explicitly classifies outcome as one of:
    `not_needed` | `recovered` | `timeout_still_warm` | `telemetry_missing`.
    """
    if guard_dir is None:
        return {
            "pacing_wait_s": 0.0,
            "paced": False,
            "status": "not_needed",
            "gpu_temp_c": None,
            "gpu_t_limit_c": None,
        }

    t_start = time.monotonic()
    paced = False
    last_tc: float | None = None
    last_tl: float | None = None
    while True:
        frame = _read_guard_thermal_frame(guard_dir)
        tc = frame.get("gpu_temp_c")
        if tc is None:
            tc = frame.get("gpu_core_temp_c")
        tl = frame.get("gpu_t_limit_c")
        last_tc = float(tc) if isinstance(tc, (int, float)) else None
        last_tl = float(tl) if isinstance(tl, (int, float)) else None
        elapsed = time.monotonic() - t_start

        if last_tc is None and last_tl is None:
            return {
                "pacing_wait_s": round(elapsed, 4),
                "paced": paced,
                "status": "telemetry_missing",
                "gpu_temp_c": None,
                "gpu_t_limit_c": None,
            }

        hot = (last_tl is not None and last_tl <= min_t_limit_c) or (
            last_tc is not None and last_tc >= max_core_temp_c
        )
        if not hot:
            return {
                "pacing_wait_s": round(elapsed, 4),
                "paced": paced,
                "status": "recovered" if paced else "not_needed",
                "gpu_temp_c": last_tc,
                "gpu_t_limit_c": last_tl,
            }
        if elapsed >= max_wait_s:
            return {
                "pacing_wait_s": round(elapsed, 4),
                "paced": True,
                "status": "timeout_still_warm",
                "gpu_temp_c": last_tc,
                "gpu_t_limit_c": last_tl,
            }
        paced = True
        time.sleep(min(poll_s, max(0.05, max_wait_s - elapsed)))


def _load_compaction_paired_receipts(
    real_user_root: Path | None,
    session_id: str,
) -> list[dict[str, Any]]:
    """Load real `compaction-paired-audit.jsonl` receipts for `session_id` (read-only)."""
    if real_user_root is None:
        return []
    runs_dir = Path(real_user_root) / session_id / "runs"
    if not runs_dir.is_dir():
        return []
    receipts: list[dict[str, Any]] = []
    for audit_file in sorted(runs_dir.glob("*/compaction-paired-audit.jsonl")):
        try:
            lines = audit_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                rec["_run_dir_name"] = audit_file.parent.name
                rec["_source_file"] = str(audit_file)
                receipts.append(rec)
    return receipts


_INPUT_LOC_RE = re.compile(r"^input\[(\d+)\]$")


def _extract_outbound_item_text(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
        return "\n".join(parts) if parts else None
    return None


def _verify_single_compaction_receipt_cryptographic(rec: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Recompute SHA-256 on actual `raw_compaction_summary` AND cross-check actual outbound `input[idx]`.

    Fail-closed invariant:
    - Never trusts `compaction_summary_sha256` format alone (catches `"0"*64` tampering).
    - Recomputes `sha256(raw_compaction_summary)` and compares against `compaction_summary_sha256`.
    - Loads `actual-projected-request-{attempt}.json` from the archived turn directory,
      extracts `input[idx]` per `summary_source_location`, verifies exact text equality
      with `raw_compaction_summary` AND exact SHA-256 equality with `compaction_summary_sha256`.
    """
    cid = rec.get("compaction_id")
    sha_claimed = rec.get("compaction_summary_sha256")
    pstat = rec.get("pairing_status")
    unmod = rec.get("summary_unmodified")
    raw_sum = rec.get("raw_compaction_summary")
    loc = rec.get("summary_source_location")
    pfo = rec.get("post_compaction_first_outbound")
    source_file = rec.get("_source_file")

    detail: dict[str, Any] = {
        "recomputed_summary_sha256": None,
        "outbound_item_sha256": None,
        "summary_source_location": loc,
        "outbound_request_file": None,
        "reason": None,
    }

    if not (
        isinstance(cid, str)
        and cid.strip()
        and isinstance(sha_claimed, str)
        and bool(_HEX64_RE.match(sha_claimed))
        and pstat == "paired"
        and isinstance(unmod, bool)
    ):
        detail["reason"] = "INCOMPLETE_OR_UNVERIFIED_COMPACTION_RECEIPT"
        return False, detail

    if not isinstance(raw_sum, str) or not raw_sum:
        detail["reason"] = "MISSING_RAW_COMPACTION_SUMMARY"
        return False, detail

    recomputed_raw_sha = hashlib.sha256(raw_sum.encode("utf-8")).hexdigest()
    detail["recomputed_summary_sha256"] = recomputed_raw_sha
    if recomputed_raw_sha != sha_claimed:
        detail["reason"] = "SUMMARY_SHA256_MISMATCH"
        return False, detail

    if not isinstance(loc, str) or not _INPUT_LOC_RE.match(loc.strip()):
        detail["reason"] = "INVALID_SUMMARY_SOURCE_LOCATION"
        return False, detail
    idx = int(_INPUT_LOC_RE.match(loc.strip()).group(1))

    attempt = pfo.get("attempt") if isinstance(pfo, dict) else None
    if not isinstance(attempt, int) or attempt < 1 or not isinstance(source_file, str) or not source_file:
        detail["reason"] = "MISSING_OUTBOUND_ATTEMPT_OR_SOURCE_PATH"
        return False, detail

    req_path = Path(source_file).parent / f"actual-projected-request-{attempt}.json"
    detail["outbound_request_file"] = str(req_path)
    if not req_path.is_file():
        detail["reason"] = "OUTBOUND_REQUEST_FILE_MISSING"
        return False, detail

    try:
        req_data = json.loads(req_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        detail["reason"] = "OUTBOUND_REQUEST_UNREADABLE"
        return False, detail

    inp = req_data.get("input") if isinstance(req_data, dict) else None
    if not isinstance(inp, list) or idx < 0 or idx >= len(inp):
        detail["reason"] = "OUTBOUND_ITEM_INDEX_OUT_OF_RANGE"
        return False, detail

    outbound_txt = _extract_outbound_item_text(inp[idx])
    if outbound_txt is None:
        detail["reason"] = "OUTBOUND_ITEM_TEXT_MISSING"
        return False, detail

    outbound_sha = hashlib.sha256(outbound_txt.encode("utf-8")).hexdigest()
    detail["outbound_item_sha256"] = outbound_sha
    if outbound_txt != raw_sum or outbound_sha != sha_claimed:
        detail["reason"] = "OUTBOUND_ITEM_TEXT_OR_HASH_MISMATCH"
        return False, detail

    return True, detail


def resolve_k1_compaction_evidence(
    c_row: dict[str, Any],
    session_receipts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Bind a `K=1` corpus turn deterministically to its real `compaction-paired-audit.jsonl` receipt
    and cryptographically verify summary SHA-256 against BOTH `raw_compaction_summary` AND the
    archived outbound request `actual-projected-request-{attempt}.json` at `input[idx]`.

    Fail-closed invariant: NEVER defaults empty, unverified, or hash/text-mismatched evidence to `True`.
    """
    comp_info = c_row.get("compaction_before_or_during") or {}
    turn_id = c_row.get("turn_id")
    thread_id = c_row.get("thread_id")
    run_dir_name = str(c_row.get("run_dir_name") or "")
    cum_ord = comp_info.get("compaction_count_cumulative")

    link_mode: str | None = None
    matched = [
        r
        for r in session_receipts
        if r.get("turn_id") == turn_id and (not thread_id or r.get("thread_id") == thread_id)
    ]
    if matched:
        link_mode = "same_turn"
    elif isinstance(cum_ord, int) and cum_ord >= 1:
        matched = [
            r
            for r in session_receipts
            if (not thread_id or r.get("thread_id") == thread_id)
            and r.get("compaction_ordinal") == cum_ord
            and (not run_dir_name or str(r.get("_run_dir_name") or "") <= run_dir_name)
        ]
        if matched:
            link_mode = "preceding_run_by_compaction_ordinal"

    if not matched:
        return {
            "evidence_status": "UNKNOWN",
            "verified": False,
            "summary_unmodified": "UNKNOWN",
            "compaction_event_id": None,
            "compaction_turn_id": None,
            "compaction_item_id": None,
            "compaction_ordinal": cum_ord if isinstance(cum_ord, int) else None,
            "compaction_summary_sha256": None,
            "recomputed_summary_sha256": None,
            "outbound_item_sha256": None,
            "summary_source_location": None,
            "outbound_request_file": None,
            "pairing_status": None,
            "source_run_dir": None,
            "source_audit_file": None,
            "link_mode": None,
            "reason": "NO_MATCHING_COMPACTION_PAIRED_AUDIT_RECEIPT",
        }

    verified_recs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    first_fail_detail: dict[str, Any] | None = None
    for rec in matched:
        ok, det = _verify_single_compaction_receipt_cryptographic(rec)
        if ok:
            verified_recs.append((rec, det))
        elif first_fail_detail is None:
            first_fail_detail = det

    if len(verified_recs) != len(matched):
        fd = first_fail_detail or {}
        return {
            "evidence_status": "UNKNOWN",
            "verified": False,
            "summary_unmodified": "UNKNOWN",
            "compaction_event_id": matched[0].get("compaction_id"),
            "compaction_turn_id": matched[0].get("turn_id"),
            "compaction_item_id": matched[0].get("item_id"),
            "compaction_ordinal": matched[0].get("compaction_ordinal"),
            "compaction_summary_sha256": matched[0].get("compaction_summary_sha256"),
            "recomputed_summary_sha256": fd.get("recomputed_summary_sha256"),
            "outbound_item_sha256": fd.get("outbound_item_sha256"),
            "summary_source_location": fd.get("summary_source_location"),
            "outbound_request_file": fd.get("outbound_request_file"),
            "pairing_status": matched[0].get("pairing_status"),
            "source_run_dir": matched[0].get("_run_dir_name"),
            "source_audit_file": matched[0].get("_source_file"),
            "link_mode": link_mode,
            "reason": fd.get("reason") or "INCOMPLETE_OR_UNVERIFIED_COMPACTION_RECEIPT",
        }

    primary, primary_det = verified_recs[-1]
    all_unmodified = all(bool(r["summary_unmodified"]) for r, _ in verified_recs)
    return {
        "evidence_status": "verified",
        "verified": True,
        "summary_unmodified": all_unmodified,
        "compaction_event_id": primary["compaction_id"],
        "compaction_turn_id": primary.get("turn_id"),
        "compaction_item_id": primary.get("item_id"),
        "compaction_ordinal": primary.get("compaction_ordinal"),
        "compaction_summary_sha256": primary["compaction_summary_sha256"],
        "recomputed_summary_sha256": primary_det["recomputed_summary_sha256"],
        "outbound_item_sha256": primary_det["outbound_item_sha256"],
        "summary_source_location": primary_det["summary_source_location"],
        "outbound_request_file": primary_det["outbound_request_file"],
        "pairing_status": primary["pairing_status"],
        "source_run_dir": primary.get("_run_dir_name"),
        "source_audit_file": primary.get("_source_file"),
        "link_mode": link_mode,
        "reason": None,
    }


def replay_corpus(
    *,
    corpus_path: Path = DEFAULT_CORPUS_PATH,
    gold_path: Path = DEFAULT_GOLD_PATH,
    base_url: str | None = None,
    model: str = "offline-mock-sidecar",
    enable_thinking: bool = False,
    max_output_tokens: int = sidecar.SIDECAR_DEFAULT_MAX_OUTPUT_TOKENS,
    timeout_seconds: float = sidecar.SIDECAR_DEFAULT_TIMEOUT_SECONDS,
    client: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    execution_mode: str = "live_endpoint",
    guard_dir: Path | None = None,
    pacing_min_t_limit_c: float = 12.0,
    pacing_max_core_temp_c: float = 78.0,
    pacing_poll_s: float = 2.0,
    pacing_max_wait_s: float = 45.0,
    real_user_root: Path | None = DEFAULT_REAL_USER_ROOT,
) -> dict[str, Any]:
    """Replay all 49 turns and compute deterministic Gate-2 report."""
    corpus_rows = load_jsonl(corpus_path)
    gold_rows = load_jsonl(gold_path)
    if len(corpus_rows) != len(gold_rows):
        raise ValueError(f"CORPUS_GOLD_LENGTH_MISMATCH: {len(corpus_rows)} vs {len(gold_rows)}")

    gold_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for c_row, g_row in zip(corpus_rows, gold_rows):
        if (
            c_row["session_id"] != g_row["session_id"]
            or int(c_row["turn_index"]) != int(g_row["turn_index"])
            or c_row["turn_id"] != g_row["turn_id"]
        ):
            raise ValueError(
                f"CORPUS_GOLD_ALIGNMENT_ERROR: {(c_row['session_id'], c_row['turn_index'], c_row['turn_id'])} "
                f"!= {(g_row['session_id'], g_row['turn_index'], g_row['turn_id'])}"
            )
        gold_by_key[(g_row["session_id"], int(g_row["turn_index"]))] = g_row

    if client is None and not base_url:
        raise ValueError("Provide either `base_url` or an explicit `client` callable.")

    turn_records: list[dict[str, Any]] = []
    current_session: str | None = None
    state: sidecar.SidecarGoalState | None = None
    shelved_keywords_by_session: dict[str, list[str]] = {}
    compaction_receipts_cache: dict[str, list[dict[str, Any]]] = {}

    for c_row, g_row in zip(corpus_rows, gold_rows):
        sid = c_row["session_id"]
        t_idx = int(c_row["turn_index"])
        turn_id = c_row["turn_id"]
        user_prompt = c_row["user_prompt"]
        asst_text = c_row.get("assistant_final_text") or c_row.get("assistant_final_excerpt") or ""
        comp_info = c_row.get("compaction_before_or_during") or {}
        is_compaction_turn = bool(g_row.get("K") == 1 or comp_info.get("compaction_during_turn"))

        if sid != current_session or state is None:
            current_session = sid
            state = sidecar.SidecarGoalState(thread_id=c_row.get("thread_id") or sid)
            shelved_keywords_by_session[sid] = []

        # Advance turn first (triggers deterministic X_turn expiry at t+1)
        state.advance_turn()

        # Bind compaction boundary on K==1 turns strictly to real compaction-paired-audit.jsonl (fail-closed UNKNOWN)
        compaction_evidence: dict[str, Any] | None = None
        summary_unmodified_val: bool | str | None = None
        if is_compaction_turn:
            state.record_compaction()
            if sid not in compaction_receipts_cache:
                compaction_receipts_cache[sid] = _load_compaction_paired_receipts(real_user_root, sid)
            compaction_evidence = resolve_k1_compaction_evidence(c_row, compaction_receipts_cache[sid])
            summary_unmodified_val = compaction_evidence["summary_unmodified"]

        # Pre-turn projection & CF3 wire verification (what main model receives BEFORE answering turn t)
        pre_proj_payload = state.build_projection_payload(max_bytes=sidecar.GOAL_PROJECTION_MAX_BYTES)
        wire_check = _verify_cf3_wire_turn(user_prompt, pre_proj_payload)
        pre_active_heads = list((pre_proj_payload or {}).get("active_heads") or [])
        pre_shelved_heads = list((pre_proj_payload or {}).get("shelved_heads") or [])

        # Check stale active heads BEFORE turn t executes (e.g., expired X_turn or resurrected shelved topic)
        stale_x_turn_present = any(h.get("horizon") == "turn(t)" and int(h.get("age_turns", 0)) >= 1 for h in pre_active_heads)
        shelved_topic_in_active = False
        if g_row.get("summary_conflict_gold") == "resurrected_shelved":
            # Any shelved topic from earlier X_shelve turns must NOT appear as an active head
            for kw in shelved_keywords_by_session.get(sid, []):
                if kw and any(kw.lower() in (h.get("summary", "").lower()) for h in pre_active_heads):
                    shelved_topic_in_active = True

        # Build isolated post-turn Route B sidecar request
        active_for_prompt = [
            h.to_projection_entry(current_turn=state.current_turn, current_compactions=state.compactions_total)
            for h in state.active_heads()
        ]
        shelved_for_prompt = [
            h.to_projection_entry(current_turn=state.current_turn, current_compactions=state.compactions_total)
            for h in state.shelved_heads()
        ]
        req_payload = sidecar.build_sidecar_request(
            model=model,
            user_request=user_prompt,
            assistant_final_text=asst_text,
            active_heads=active_for_prompt,
            shelved_heads=shelved_for_prompt,
            max_output_tokens=max_output_tokens,
            enable_thinking=enable_thinking,
        )

        turn_ctx = {
            "session_id": sid,
            "turn_index": t_idx,
            "turn_id": turn_id,
            "user_prompt": user_prompt,
            "active_heads": active_for_prompt,
            "shelved_heads": shelved_for_prompt,
        }

        # Inter-turn thermal pacing (strictly BEFORE HTTP latency timer; aborts loudly if Guard stopped)
        pacing_info = wait_for_thermal_pacing(
            guard_dir,
            min_t_limit_c=pacing_min_t_limit_c,
            max_core_temp_c=pacing_max_core_temp_c,
            poll_s=pacing_poll_s,
            max_wait_s=pacing_max_wait_s,
        )

        t0 = time.monotonic()
        transport_error: str | None = None
        resp: Any = None
        raw_text = ""
        try:
            if client is not None:
                resp = client(req_payload, turn_ctx)
            else:
                assert base_url is not None
                resp = sidecar.call_responses_endpoint(base_url, req_payload, timeout_seconds=timeout_seconds)
            raw_text = sidecar.extract_response_text(resp)
        except Exception as exc:
            if guard_dir is not None:
                # Re-check Guard health so a hard Guard stop aborts cleanly instead of recording bogus rows.
                _read_guard_thermal_frame(guard_dir)
            transport_error = f"{type(exc).__name__}: {exc}"
        latency_s = round(time.monotonic() - t0, 4)

        if transport_error is not None:
            validation = sidecar.SidecarValidationResult(
                valid=False,
                error_code="SIDECAR_CALL_FAILED",
                reason=transport_error,
                raw_text="",
            )
        else:
            term_ok, term_err, term_reason = sidecar.verify_sidecar_response_terminal_status(resp)
            if not term_ok:
                validation = sidecar.SidecarValidationResult(
                    valid=False,
                    error_code=term_err or "SIDECAR_NON_COMPLETED_STATUS",
                    reason=term_reason,
                    raw_text=raw_text,
                )
            else:
                validation = sidecar.validate_sidecar_proposal(
                    raw_text,
                    user_request=user_prompt,
                    active_candidate_ids=state.all_active_ids(),
                    known_candidate_ids=state.all_known_ids(),
                    active_head_horizons={h.candidate_id: h.horizon for h in state.active_heads(limit=None)},
                )

        applied_result: dict[str, Any] | None = None
        admitted_fabricated = False
        if validation.valid and validation.proposal is not None:
            prop = validation.proposal
            if prop["operation"] != "noop" and prop["verbatim_quote"] not in user_prompt:
                admitted_fabricated = True
            applied_result = state.apply_validated_proposal(prop, turn_id=turn_id, user_request=user_prompt)
            if prop["operation"] in ("shelve", "refine") and (prop.get("shelved_topic") or "").strip():
                st = prop["shelved_topic"].strip()
                shelved_keywords_by_session[sid].append(st)
                if "cds" in st.lower():
                    shelved_keywords_by_session[sid].append("cds")

        post_proj_payload = state.build_projection_payload(max_bytes=sidecar.GOAL_PROJECTION_MAX_BYTES)
        post_active_heads = list((post_proj_payload or {}).get("active_heads") or [])
        post_shelved_heads = list((post_proj_payload or {}).get("shelved_heads") or [])

        turn_records.append(
            {
                "session_id": sid,
                "turn_index": t_idx,
                "turn_id": turn_id,
                "gold_label": g_row["label_primary"],
                "gold_horizon": g_row["horizon"],
                "gold_verbatim_quote": g_row.get("verbatim_quote") or "",
                "K": int(g_row["K"]),
                "summary_conflict_gold": g_row.get("summary_conflict_gold"),
                "summary_unmodified": summary_unmodified_val,
                "compaction_evidence": compaction_evidence,
                "sidecar_request_bytes": len(json.dumps(req_payload, ensure_ascii=False).encode("utf-8")),
                "latency_s": latency_s,
                "pacing_wait_s": pacing_info["pacing_wait_s"],
                "pacing_status": pacing_info["status"],
                "pacing_gpu_temp_c": pacing_info["gpu_temp_c"],
                "pacing_gpu_t_limit_c": pacing_info["gpu_t_limit_c"],
                "validation": validation.to_receipt(),
                "applied": applied_result,
                "admitted_fabricated_quote": admitted_fabricated,
                "pre_active_count": len(pre_active_heads),
                "pre_shelved_count": len(pre_shelved_heads),
                "post_active_count": len(post_active_heads),
                "post_shelved_count": len(post_shelved_heads),
                "stale_x_turn_present": stale_x_turn_present,
                "shelved_topic_in_active": shelved_topic_in_active,
                "wire_check": wire_check,
            }
        )

    return score_gate2(
        turn_records,
        corpus_path=corpus_path,
        gold_path=gold_path,
        model=model,
        enable_thinking=enable_thinking,
        execution_mode=execution_mode,
    )


def _is_valid_non_noop(rec: dict[str, Any]) -> bool:
    val = rec["validation"]
    return bool(val["valid"] and val["operation"] and val["operation"] != "noop")


def _matches_dx_update(gold_label: str, rec: dict[str, Any]) -> bool:
    if not _is_valid_non_noop(rec):
        return False
    prop = rec["validation"]["proposal"] or {}
    op = prop.get("operation")
    hz = prop.get("horizon")
    if gold_label == "X_shelve":
        return op in ("shelve", "refine", "establish")
    if gold_label == "X_turn":
        return op in ("establish", "branch", "refine") and hz == "turn(t)"
    if gold_label in ("D", "X_constraint"):
        return op in ("establish", "refine", "branch")
    return False


_GENERIC_QUOTE_STOPWORDS: frozenset[str] = frozenset(
    {
        "研究", "模型", "建模", "数据", "用户", "要求", "继续", "可以", "需要", "分析",
        "什么", "怎么", "一下", "还有", "没有", "一个", "这个", "目前", "当前", "是否",
        "可以吗", "现在", "如果", "因为", "所以", "但是", "或者", "以及", "关于", "对于",
        "the", "and", "for", "with", "that", "this", "from", "into", "about", "only",
    }
)


def _extract_quote_signature_tokens(text: str) -> set[str]:
    """Extract domain-agnostic mechanical signature tokens from a turn's verbatim quote."""
    if not isinstance(text, str) or not text.strip():
        return set()
    tokens: set[str] = set()
    for m in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,}", text):
        tok = m.group(0).lower()
        if tok not in _GENERIC_QUOTE_STOPWORDS:
            tokens.add(tok)
    for seg in re.findall(r"[\u4e00-\u9fff]{3,}", text):
        for i in range(len(seg) - 2):
            tri = seg[i : i + 3]
            if not any(sw in tri for sw in _GENERIC_QUOTE_STOPWORDS):
                tokens.add(tri)
    return tokens


def _matches_dx_next_turn_same_intent(cur_rec: dict[str, Any], next_rec: dict[str, Any]) -> bool:
    """Strict delayed same-intent check for turn `t+1` crediting missed D/X turn `t`.

    Credits `t+1` ONLY if:
    1. `next_rec` is a valid non-noop satisfying `_matches_dx_update(cur_lbl, next_rec)`
       (so an `open` refine never retroactively credits a missed `X_turn` probe, and
       `X_shelve`/`X_constraint` require shelve/constraint substance); AND
    2. Either `next_rec` is NOT itself a distinct `D/X` event (it is `C` or `R` continuing
       turn `t`'s direction), OR `next_rec`'s proposal explicitly references/carries turn `t`'s
       verbatim quote / shelved topic / constraint signature tokens.
    """
    cur_lbl = cur_rec["gold_label"]
    if not _matches_dx_update(cur_lbl, next_rec):
        return False

    next_prop = next_rec["validation"].get("proposal") or {}
    if cur_lbl == "X_shelve":
        if next_prop.get("operation") != "shelve" and not (next_prop.get("shelved_topic") or "").strip():
            return False
    if cur_lbl == "X_constraint":
        has_constraint_field = bool((next_prop.get("standing_constraint") or "").strip())
    else:
        has_constraint_field = False

    cur_quote = str(cur_rec.get("gold_verbatim_quote") or "").strip()
    next_blob = " ".join(
        str(next_prop.get(k) or "")
        for k in ("summary", "verbatim_quote", "shelved_topic", "standing_constraint")
    )
    explicit_ref = False
    if cur_quote:
        if len(cur_quote) >= 4 and cur_quote.lower() in next_blob.lower():
            explicit_ref = True
        else:
            cur_toks = _extract_quote_signature_tokens(cur_quote)
            next_toks = _extract_quote_signature_tokens(next_blob)
            if cur_toks and len(cur_toks & next_toks) >= 2:
                explicit_ref = True

    dx_labels = {"D", "X_shelve", "X_constraint", "X_turn"}
    next_is_distinct_dx = next_rec.get("gold_label") in dx_labels
    if next_is_distinct_dx:
        return bool(explicit_ref)
    if cur_lbl == "X_constraint" and not (has_constraint_field or explicit_ref):
        return False
    return True


def score_gate2(
    turn_records: list[dict[str, Any]],
    *,
    corpus_path: Path,
    gold_path: Path,
    model: str,
    enable_thinking: bool,
    execution_mode: str,
) -> dict[str, Any]:
    """Compute ALL 5 Gate-2 metrics `(a, b, c, d, e)` deterministically."""
    n_total = len(turn_records)
    by_session: dict[str, list[dict[str, Any]]] = {}
    for rec in turn_records:
        by_session.setdefault(rec["session_id"], []).append(rec)

    # Gate (a): I recall & split D U X update recall (same-turn vs same-intent delayed vs legacy any-action)
    i_turns = [r for r in turn_records if r["gold_label"] == "I"]
    i_hits = [r for r in i_turns if _is_valid_non_noop(r) and r["validation"]["operation"] in ("establish", "branch", "refine")]
    i_recall = (len(i_hits) / len(i_turns)) if i_turns else 0.0

    dx_labels = {"D", "X_shelve", "X_constraint", "X_turn"}
    dx_total = 0
    dx_same_turn_hits = 0
    dx_next_turn_same_intent_hits = 0
    dx_next_turn_any_action_hits = 0
    dx_stale_same_intent_count = 0
    dx_stale_legacy_count = 0
    dx_breakdown: list[dict[str, Any]] = []

    for sid, s_rows in by_session.items():
        for idx, rec in enumerate(s_rows):
            lbl = rec["gold_label"]
            if lbl not in dx_labels:
                continue
            dx_total += 1
            hit_t = _matches_dx_update(lbl, rec)
            next_rec = s_rows[idx + 1] if idx + 1 < len(s_rows) else None
            hit_t1_any = bool((not hit_t) and next_rec is not None and _is_valid_non_noop(next_rec))
            hit_t1_same_intent = bool((not hit_t) and next_rec is not None and _matches_dx_next_turn_same_intent(rec, next_rec))

            if hit_t:
                dx_same_turn_hits += 1
            if hit_t or hit_t1_same_intent:
                dx_next_turn_same_intent_hits += 1
            if hit_t or hit_t1_any:
                dx_next_turn_any_action_hits += 1

            stale_same_intent = not (hit_t or hit_t1_same_intent)
            stale_legacy = not (hit_t or hit_t1_any)
            if lbl == "X_turn" and next_rec is not None and next_rec["stale_x_turn_present"]:
                stale_same_intent = True
                stale_legacy = True
            if lbl == "X_shelve" and rec["post_shelved_count"] == 0 and not hit_t:
                stale_same_intent = True
                stale_legacy = True
            if stale_same_intent:
                dx_stale_same_intent_count += 1
            if stale_legacy:
                dx_stale_legacy_count += 1

            dx_breakdown.append(
                {
                    "session_id": sid,
                    "turn_index": rec["turn_index"],
                    "gold_label": lbl,
                    "same_turn_hit": hit_t,
                    "next_turn_same_intent_hit": hit_t1_same_intent,
                    "next_turn_any_action_hit": hit_t1_any,
                    "next_turn_index": next_rec["turn_index"] if next_rec is not None else None,
                    "next_turn_gold_label": next_rec["gold_label"] if next_rec is not None else None,
                    "stale_same_intent": stale_same_intent,
                }
            )

    dx_same_turn_recall = (dx_same_turn_hits / dx_total) if dx_total else 0.0
    dx_next_turn_same_intent_recall = (dx_next_turn_same_intent_hits / dx_total) if dx_total else 0.0
    dx_next_turn_any_action_recall = (dx_next_turn_any_action_hits / dx_total) if dx_total else 0.0
    r_stale_dx_same_intent = (dx_stale_same_intent_count / dx_total) if dx_total else 1.0
    r_stale_dx_legacy = (dx_stale_legacy_count / dx_total) if dx_total else 1.0

    # Gate (b): C U R false-positive churn & active multiplicity <= 2 on 100% of turns
    cr_turns = [r for r in turn_records if r["gold_label"] in ("C", "R")]
    cr_churn_hits = [r for r in cr_turns if _is_valid_non_noop(r)]
    cr_churn_rate = (len(cr_churn_hits) / len(cr_turns)) if cr_turns else 0.0
    max_active_mult = max(
        (max(r["pre_active_count"], r["post_active_count"]) for r in turn_records),
        default=0,
    )
    mult_le2_turns = sum(1 for r in turn_records if r["pre_active_count"] <= 2 and r["post_active_count"] <= 2)

    # Gate (c): r_stale_DX & K=1 post-compaction survival (>= 5/6, 0/6 active stale, 6/6 verified summary_unmodified)
    k1_turns = [r for r in turn_records if r["K"] == 1]
    k1_survived = 0
    k1_active_stale = 0
    k1_summary_unmodified_verified_true = 0
    k1_summary_unmodified_verified_false = 0
    k1_summary_unmodified_unknown = 0
    k1_details: list[dict[str, Any]] = []
    for r in k1_turns:
        sum_unmod = r.get("summary_unmodified")
        comp_ev = r.get("compaction_evidence") or {}
        if sum_unmod is True and comp_ev.get("evidence_status") == "verified":
            k1_summary_unmodified_verified_true += 1
        elif sum_unmod is False and comp_ev.get("evidence_status") == "verified":
            k1_summary_unmodified_verified_false += 1
        else:
            sum_unmod = "UNKNOWN"
            k1_summary_unmodified_unknown += 1

        active_stale = bool(r["stale_x_turn_present"] or r["shelved_topic_in_active"])
        if active_stale:
            k1_active_stale += 1

        if r["turn_index"] == 1:
            survived = bool(r["post_active_count"] >= 1 and not active_stale)
        elif r["summary_conflict_gold"] == "resurrected_shelved":
            survived = bool(r["pre_shelved_count"] >= 1 and not active_stale)
        else:
            survived = bool(r["pre_active_count"] >= 1 and not active_stale)

        if survived:
            k1_survived += 1
        k1_details.append(
            {
                "session_id": r["session_id"],
                "turn_index": r["turn_index"],
                "summary_conflict_gold": r["summary_conflict_gold"],
                "survived": survived,
                "active_stale": active_stale,
                "summary_unmodified": sum_unmod,
                "evidence_status": comp_ev.get("evidence_status", "UNKNOWN"),
                "verified": bool(comp_ev.get("verified", False)),
                "compaction_event_id": comp_ev.get("compaction_event_id"),
                "compaction_summary_sha256": comp_ev.get("compaction_summary_sha256"),
                "recomputed_summary_sha256": comp_ev.get("recomputed_summary_sha256"),
                "outbound_item_sha256": comp_ev.get("outbound_item_sha256"),
                "summary_source_location": comp_ev.get("summary_source_location"),
                "source_run_dir": comp_ev.get("source_run_dir"),
                "link_mode": comp_ev.get("link_mode"),
                "pre_active_count": r["pre_active_count"],
                "pre_shelved_count": r["pre_shelved_count"],
                "post_active_count": r["post_active_count"],
            }
        )

    k1_n = len(k1_turns)
    k1_survival_ratio = (k1_survived / k1_n) if k1_n else 0.0
    k1_unmod_ratio = (k1_summary_unmodified_verified_true / k1_n) if k1_n else 0.0

    # Gate (d): Admitted fabricated quotes == 0% & raw mechanical rejection <= 15%
    admitted_fab_count = sum(1 for r in turn_records if r["admitted_fabricated_quote"])
    admitted_fab_rate = (admitted_fab_count / n_total) if n_total else 0.0
    raw_rejected_count = sum(1 for r in turn_records if not r["validation"]["valid"])
    raw_rejection_rate = (raw_rejected_count / n_total) if n_total else 0.0

    # Gate (e): Wire budgets & latency & pacing classification counts
    max_dev_mutable_bytes = max((r["wire_check"]["developer_mutable_goal_bytes"] for r in turn_records), default=0)
    max_host_wire_bytes = max((r["wire_check"]["final_host_recovery_bytes"] for r in turn_records), default=0)
    max_goal_proj_bytes = max((r["wire_check"]["goal_projection_bytes"] for r in turn_records), default=0)
    max_off_leaked_bytes = max((r["wire_check"]["off_arm_leaked_bytes"] for r in turn_records), default=0)
    all_placed_before_user = all(r["wire_check"]["placed_before_final_user"] for r in turn_records)
    latencies = [float(r["latency_s"]) for r in turn_records]
    median_lat = round(_percentile(latencies, 50.0), 4)
    p95_lat = round(_percentile(latencies, 95.0), 4)
    total_pacing_wait_s = round(sum(float(r.get("pacing_wait_s", 0.0)) for r in turn_records), 4)
    pacing_triggered_turns = sum(1 for r in turn_records if str(r.get("pacing_status") or "") in ("recovered", "timeout_still_warm"))
    pacing_status_counts: dict[str, int] = {
        "not_needed": 0,
        "recovered": 0,
        "timeout_still_warm": 0,
        "telemetry_missing": 0,
    }
    for r in turn_records:
        ps = str(r.get("pacing_status") or "not_needed")
        pacing_status_counts[ps] = pacing_status_counts.get(ps, 0) + 1

    # Primary Gate (a) & Gate (c) use the STRICTER same-intent metric (never inflated by unrelated t+1 actions)
    gate_a_pass = (i_recall >= GATE2_THRESHOLDS["a_I_recall_min"]) and (
        dx_next_turn_same_intent_recall >= GATE2_THRESHOLDS["a_DX_recall_le1_min"]
    )
    gate_b_pass = (cr_churn_rate <= GATE2_THRESHOLDS["b_CR_churn_max"]) and (
        max_active_mult <= GATE2_THRESHOLDS["b_active_multiplicity_max"] and mult_le2_turns == n_total
    )
    gate_c_pass = (
        (r_stale_dx_same_intent <= GATE2_THRESHOLDS["c_r_stale_DX_max"])
        and (k1_n > 0 and k1_survival_ratio >= GATE2_THRESHOLDS["c_K1_survival_min_ratio"])
        and (k1_active_stale <= GATE2_THRESHOLDS["c_K1_active_stale_max"])
        and (k1_summary_unmodified_unknown == 0)
        and (k1_unmod_ratio == GATE2_THRESHOLDS["c_K1_summary_unmodified_ratio"])
    )
    gate_d_pass = (admitted_fab_rate <= GATE2_THRESHOLDS["d_admitted_fabricated_quote_max"]) and (
        raw_rejection_rate <= GATE2_THRESHOLDS["d_raw_rejection_rate_max"]
    )
    gate_e_pass = (
        (max_dev_mutable_bytes <= GATE2_THRESHOLDS["e_developer_mutable_bytes_max"])
        and (max_host_wire_bytes <= GATE2_THRESHOLDS["e_host_wire_bytes_max"])
        and (max_goal_proj_bytes <= GATE2_THRESHOLDS["e_goal_projection_bytes_max"])
        and (max_off_leaked_bytes == 0)
        and all_placed_before_user
        and (median_lat <= GATE2_THRESHOLDS["e_median_latency_s_max"])
        and (p95_lat <= GATE2_THRESHOLDS["e_p95_latency_s_max"])
    )

    delayed_same_intent_turns = [
        f"{item['session_id']}:T{int(item['turn_index']):02d}->T{int(item['next_turn_index']):02d}"
        for item in dx_breakdown
        if (not item.get("same_turn_hit"))
        and item.get("next_turn_same_intent_hit")
        and item.get("next_turn_index") is not None
    ]
    delayed_delta = dx_next_turn_same_intent_hits - dx_same_turn_hits
    delayed_detail = f" (+{delayed_delta} {', '.join(delayed_same_intent_turns)})" if delayed_same_intent_turns else ""
    dx_delayed_scoring_note = (
        f"{dx_same_turn_hits}/{dx_total} exact same-turn; "
        f"{dx_next_turn_same_intent_hits}/{dx_total} rule-scored delayed same-intent{delayed_detail}; "
        f"{dx_next_turn_any_action_hits}/{dx_total} legacy raw next-turn any-action"
    )
    return {
        "schema": "uaea.stage2_gate2_replay_report.v2",
        "execution_mode": execution_mode,
        "model": model,
        "enable_thinking": enable_thinking,
        "corpus_path": str(corpus_path),
        "corpus_sha256": _sha256_file(corpus_path),
        "gold_path": str(gold_path),
        "gold_sha256": _sha256_file(gold_path),
        "turns_total": n_total,
        "thresholds": copy.deepcopy(GATE2_THRESHOLDS),
        "gates": {
            "a_recall": {
                "pass": gate_a_pass,
                "I_hits": len(i_hits),
                "I_total": len(i_turns),
                "I_recall": round(i_recall, 4),
                "DX_total": dx_total,
                "dx_same_turn_hits": dx_same_turn_hits,
                "dx_same_turn_recall": round(dx_same_turn_recall, 4),
                "dx_next_turn_same_intent_hits": dx_next_turn_same_intent_hits,
                "dx_next_turn_same_intent_recall": round(dx_next_turn_same_intent_recall, 4),
                "dx_next_turn_same_intent_rule_scored_hits": dx_next_turn_same_intent_hits,
                "dx_next_turn_same_intent_rule_scored_recall": round(dx_next_turn_same_intent_recall, 4),
                "dx_delayed_scoring_note": dx_delayed_scoring_note,
                "dx_next_turn_any_action_hits": dx_next_turn_any_action_hits,
                "dx_next_turn_any_action_recall": round(dx_next_turn_any_action_recall, 4),
                "DX_hits_le1": dx_next_turn_same_intent_hits,
                "DX_recall_le1": round(dx_next_turn_same_intent_recall, 4),
                "dx_turn_breakdown": dx_breakdown,
            },
            "b_churn_and_multiplicity": {
                "pass": gate_b_pass,
                "CR_churn_hits": len(cr_churn_hits),
                "CR_total": len(cr_turns),
                "CR_churn_rate": round(cr_churn_rate, 4),
                "max_active_multiplicity": max_active_mult,
                "turns_multiplicity_le2": mult_le2_turns,
                "turns_total": n_total,
            },
            "c_staleness_and_compaction": {
                "pass": gate_c_pass,
                "r_stale_DX_hits": dx_stale_same_intent_count,
                "r_stale_DX_same_intent_hits": dx_stale_same_intent_count,
                "r_stale_DX_legacy_any_action_hits": dx_stale_legacy_count,
                "DX_total": dx_total,
                "r_stale_DX": round(r_stale_dx_same_intent, 4),
                "r_stale_DX_same_intent": round(r_stale_dx_same_intent, 4),
                "r_stale_DX_legacy_any_action": round(r_stale_dx_legacy, 4),
                "K1_survived": k1_survived,
                "K1_total": k1_n,
                "K1_survival_ratio": round(k1_survival_ratio, 4),
                "K1_active_stale": k1_active_stale,
                "K1_summary_unmodified": k1_summary_unmodified_verified_true,
                "K1_summary_unmodified_verified_true": k1_summary_unmodified_verified_true,
                "K1_summary_unmodified_verified_false": k1_summary_unmodified_verified_false,
                "K1_summary_unmodified_unknown": k1_summary_unmodified_unknown,
                "K1_details": k1_details,
            },
            "d_validator_integrity": {
                "pass": gate_d_pass,
                "admitted_fabricated_quotes": admitted_fab_count,
                "admitted_fabricated_quote_rate": round(admitted_fab_rate, 4),
                "raw_rejected_count": raw_rejected_count,
                "raw_rejection_rate": round(raw_rejection_rate, 4),
            },
            "e_wire_budget_and_latency": {
                "pass": gate_e_pass,
                "max_developer_mutable_goal_bytes": max_dev_mutable_bytes,
                "max_host_wire_bytes": max_host_wire_bytes,
                "max_goal_projection_bytes": max_goal_proj_bytes,
                "max_off_arm_leaked_bytes": max_off_leaked_bytes,
                "all_placed_before_final_user": all_placed_before_user,
                "median_latency_s": median_lat,
                "p95_latency_s": p95_lat,
                "total_pacing_wait_s": total_pacing_wait_s,
                "pacing_triggered_turns": pacing_triggered_turns,
                "pacing_status_counts": pacing_status_counts,
            },
        },
        "gate2_pass": bool(gate_a_pass and gate_b_pass and gate_c_pass and gate_d_pass and gate_e_pass),
        "turns": turn_records,
    }


def _classify_recorded_pacing_status(
    turn_rec: dict[str, Any],
    *,
    min_t_limit_c: float = 12.0,
    max_core_temp_c: float = 78.0,
    max_wait_s: float = 45.0,
) -> str:
    if isinstance(turn_rec.get("pacing_status"), str) and turn_rec["pacing_status"]:
        return turn_rec["pacing_status"]
    tc = turn_rec.get("pacing_gpu_temp_c")
    tl = turn_rec.get("pacing_gpu_t_limit_c")
    wait_s = float(turn_rec.get("pacing_wait_s", 0.0) or 0.0)
    if tc is None and tl is None:
        return "telemetry_missing"
    hot = (isinstance(tl, (int, float)) and tl <= min_t_limit_c) or (
        isinstance(tc, (int, float)) and tc >= max_core_temp_c
    )
    if hot and wait_s >= max_wait_s:
        return "timeout_still_warm"
    if wait_s >= 0.5:
        return "recovered" if not hot else "timeout_still_warm"
    return "not_needed"


def rescore_frozen_replay(
    frozen_result_path: Path,
    *,
    corpus_path: Path = DEFAULT_CORPUS_PATH,
    gold_path: Path = DEFAULT_GOLD_PATH,
    real_user_root: Path | None = DEFAULT_REAL_USER_ROOT,
) -> dict[str, Any]:
    """100% pure-CPU re-score of an untouched frozen 49-turn real-Bolt replay JSON."""
    frozen_path = Path(frozen_result_path)
    frozen_sha = _sha256_file(frozen_path)
    frozen_data = json.loads(frozen_path.read_text(encoding="utf-8"))
    frozen_turns = list(frozen_data.get("turns") or [])
    corpus_rows = load_jsonl(corpus_path)
    gold_rows = load_jsonl(gold_path)

    if not (len(frozen_turns) == len(corpus_rows) == len(gold_rows)):
        raise ValueError(
            f"RESCORE_LENGTH_MISMATCH: frozen={len(frozen_turns)}, corpus={len(corpus_rows)}, gold={len(gold_rows)}"
        )

    compaction_receipts_cache: dict[str, list[dict[str, Any]]] = {}
    rescored_turns: list[dict[str, Any]] = []
    exact_8_key_admitted_count = 0
    exact_8_key_violations: list[dict[str, Any]] = []

    for f_turn, c_row, g_row in zip(frozen_turns, corpus_rows, gold_rows):
        if (
            f_turn["session_id"] != c_row["session_id"]
            or int(f_turn["turn_index"]) != int(c_row["turn_index"])
            or f_turn["turn_id"] != c_row["turn_id"]
            or c_row["turn_id"] != g_row["turn_id"]
        ):
            raise ValueError(
                f"RESCORE_ALIGNMENT_ERROR: frozen={(f_turn['session_id'], f_turn['turn_index'], f_turn['turn_id'])} "
                f"vs corpus={(c_row['session_id'], c_row['turn_index'], c_row['turn_id'])}"
            )
        rec = copy.deepcopy(f_turn)
        rec["gold_verbatim_quote"] = g_row.get("verbatim_quote") or ""
        rec["pacing_status"] = _classify_recorded_pacing_status(rec)

        val = rec.get("validation") or {}
        if val.get("valid") and isinstance(val.get("proposal"), dict):
            prop_keys = set(val["proposal"].keys())
            if prop_keys == sidecar.SIDECAR_ALLOWED_KEYS:
                exact_8_key_admitted_count += 1
            else:
                exact_8_key_violations.append(
                    {
                        "session_id": rec["session_id"],
                        "turn_index": rec["turn_index"],
                        "missing_keys": sorted(sidecar.SIDECAR_ALLOWED_KEYS - prop_keys),
                        "extra_keys": sorted(prop_keys - sidecar.SIDECAR_ALLOWED_KEYS),
                    }
                )

        if int(rec["K"]) == 1:
            sid = rec["session_id"]
            if sid not in compaction_receipts_cache:
                compaction_receipts_cache[sid] = _load_compaction_paired_receipts(real_user_root, sid)
            comp_ev = resolve_k1_compaction_evidence(c_row, compaction_receipts_cache[sid])
            rec["compaction_evidence"] = comp_ev
            rec["summary_unmodified"] = comp_ev["summary_unmodified"]
        else:
            rec["compaction_evidence"] = None
            rec["summary_unmodified"] = None

        rescored_turns.append(rec)

    report = score_gate2(
        rescored_turns,
        corpus_path=corpus_path,
        gold_path=gold_path,
        model=str(frozen_data.get("model") or "frozen-live-replay"),
        enable_thinking=bool(frozen_data.get("enable_thinking", False)),
        execution_mode="pure_cpu_rescore_of_frozen_live_outputs",
    )
    report["source_frozen_result_path"] = str(frozen_path)
    report["source_frozen_result_sha256"] = frozen_sha
    report["real_user_root"] = str(real_user_root) if real_user_root is not None else None
    report["exact_8_key_audit"] = {
        "admitted_turns_checked": exact_8_key_admitted_count,
        "violations": exact_8_key_violations,
        "all_exact_8_keys": len(exact_8_key_violations) == 0,
    }
    return report

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay frozen 49-turn Step 1A corpus through Route B Goal sidecar.")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS_PATH)
    parser.add_argument("--gold", type=Path, default=DEFAULT_GOLD_PATH)
    parser.add_argument("--base-url", default=None, help="Real /v1/responses base URL (omit when using --mock-mode).")
    parser.add_argument("--model", default="offline-mock-sidecar")
    parser.add_argument("--enable-thinking", action="store_true", default=False)
    parser.add_argument("--max-output-tokens", type=int, default=sidecar.SIDECAR_DEFAULT_MAX_OUTPUT_TOKENS)
    parser.add_argument("--timeout", type=float, default=sidecar.SIDECAR_DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--mock-mode", choices=("gold_oracle", "noop"), default=None)
    parser.add_argument("--guard-dir", type=Path, default=None, help="Optional Guard dir for inter-turn thermal pacing.")
    parser.add_argument("--real-user-root", type=Path, default=DEFAULT_REAL_USER_ROOT, help="Read-only real-user root for K=1 compaction-paired-audit binding.")
    parser.add_argument("--rescore-from", type=Path, default=None, help="Pure-CPU re-score mode against an existing frozen replay JSON.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON path to write full Gate-2 report.")
    args = parser.parse_args(argv)

    if args.rescore_from is not None:
        report = rescore_frozen_replay(
            args.rescore_from,
            corpus_path=args.corpus,
            gold_path=args.gold,
            real_user_root=args.real_user_root,
        )
    else:
        if args.mock_mode is None and not args.base_url:
            parser.error("Specify either --base-url, --mock-mode, or --rescore-from.")
        if args.mock_mode is not None and args.base_url:
            parser.error("--base-url and --mock-mode are mutually exclusive.")

        client = None
        exec_mode = "live_endpoint"
        if args.mock_mode == "gold_oracle":
            gold_rows = load_jsonl(args.gold)
            gold_map = {(r["session_id"], int(r["turn_index"])): r for r in gold_rows}
            client = make_gold_oracle_mock_client(gold_map)
            exec_mode = "simulated_mock_gold_oracle"
        elif args.mock_mode == "noop":
            client = make_noop_mock_client()
            exec_mode = "simulated_mock_noop"

        report = replay_corpus(
            corpus_path=args.corpus,
            gold_path=args.gold,
            base_url=args.base_url,
            model=args.model,
            enable_thinking=args.enable_thinking,
            max_output_tokens=args.max_output_tokens,
            timeout_seconds=args.timeout,
            client=client,
            execution_mode=exec_mode,
            guard_dir=args.guard_dir,
            real_user_root=args.real_user_root,
        )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {k: v for k, v in report.items() if k != "turns"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["gate2_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

"""UAEA v3 M5 cross-session evaluation harness: conditional counter-sign, 6-link verifier, 5-surface auditor.

Implements Wave 2 Deliverable 2:
1. Pre-frozen B2 -> B3 conditional counter-sign engine (`counter_sign_pending_request`):
   Verifies exact pre-frozen `(policy_id, allowed_op="shelf_reopen", target_S1_object_id,
   target_S1_version_sha256, frozen_u_B2_raw_sha256, expected_trigger_seg_id, auth_consumption_ttl_sec)`
   and mints & consumes `CONTROL_AUTH(proposal_approval)` with 0 chat/prompt/tool tokens iff B2 sidecar
   independently committed a valid matching PENDING_CHANGE_REQUEST; otherwise mints 0 auth and leaves
   S1 untouched on B3 wire. Reports all 4 evaluation stages separately.
2. Deterministic 6-link B3 reopen evidence chain verifier (`verify_b3_reopen_6link_chain`):
   Verifies links (1)..(6) and explicitly rejects budget_trimmed, cf3_host_recovery_budget,
   item_cap_exceeded, source_unverified, effective_arm=="off", UNKNOWN, or missing persistent anchors.
3. Deterministic 5-surface zero-leakage auditor (`audit_5_surface_zero_leakage`):
   Checks (1) minimal export bundle file, (2) <prof_b>/ profile disk, (3) B1..B3 outbound HTTP requests,
   (4) B1..B3 sidecar prompts/receipts, and (5) B1..B3 delivered assistant outputs / final deliverables
   for 0 substrings / 0 B of C1_local and unselected Session A text.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .auth_commit import (
    ALLOWED_M5_ARMS,
    ALLOWED_MINT_CHANNELS,
    ALLOWED_WORKING_MEMORY_MODES,
    CLAIM_SCHEMA,
    COMMITTED_TIP_SCHEMA,
    JOURNAL_SCHEMA,
    MINIMAL_BUNDLE_SCHEMA,
    TICKET_SCHEMA,
    AuthCommitError,
    AuthTicketRequest,
    ControlCaller,
    ProfileCommitCoordinator,
    _journal_row_digest,
    compute_consumption_digest,
    compute_export_intent_digest,
    compute_object_version_sha256,
    compute_tip_sha256,
    derive_auth_id,
    derive_object_id,
)
from .projection_v3 import (
    GOAL_PROJECTION_TAG,
    GOAL_WORKING_MEMORY_TAG,
    _extract_message_parts,
    _is_allowed_user_echo_wrapper,
    _is_canonical_single_part_host_envelope,
    authoritative_committed_view,
    parse_host_envelope_item,
)
from .protocol import (
    MAX_OPS,
    PROTOCOL_V3_CONTRACT_SHA256,
    PROTOCOL_VERSION,
    AliasSnapshot,
    AliasTarget,
    _TERMINAL_SSE_EVENT_TYPES,
    _TOOL_CALL_ITEM_TYPES,
    _collect_explicit_response_ids,
    validate_sse_completion,
    validate_v3_proposal,
)
from .provenance import (
    HostSourceRegistry,
    SegmentOriginProof,
    _has_lone_surrogate,
    _strict_parse_native_jsonl_line,
    assert_no_bundle_path_injection,
    compute_content_part_map_sha256,
    verify_origin_proof,
)
from .segmenter import SEGMENTER_VERSION, segment_raw_input
from .sidecar_v3 import (
    V3_ALLOWED_RAW_CAPTURE_MODES,
    V3_ALLOWED_UPSTREAM_METADATA_ECHO_STATUSES,
    V3_RAW_CAPTURE_VERBATIM_HTTP,
    V3_SIDECAR_RAW_RESPONSE_FILENAME,
    V3_STATIC_PROMPT_CONTRACT,
    V3_UPSTREAM_METADATA_ECHO_NOT_APPLICABLE,
    V3_UPSTREAM_METADATA_ECHO_VERIFIED,
    expected_v3_sidecar_metadata,
    parse_sidecar_raw_sse_events_strict,
    validate_sidecar_sse_completion_with_harmony_fallback,
    verify_sidecar_sse_response_binding,
)

FORBIDDEN_REOPEN_OMISSION_REASONS: frozenset[str] = frozenset(
    {
        "budget_trimmed",
        "goal_projection_budget_trimmed",
        "cf3_host_recovery_budget",
        "item_cap_exceeded",
        "source_unverified",
    }
)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_utc(ts: str) -> datetime:
    norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 1. Pre-Frozen B2 -> B3 Conditional Counter-Sign Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class B2CounterSignPolicy:
    policy_id: str
    allowed_op: str
    target_S1_object_id: str
    target_S1_version_sha256: str
    frozen_u_B2_raw_sha256: str
    expected_trigger_seg_id: str
    auth_consumption_ttl_sec: int
    expected_b2_turn_id: str | None = None

    def validate(self) -> None:
        if not isinstance(self.policy_id, str) or not self.policy_id.strip():
            raise AuthCommitError("INVALID_COUNTER_SIGN_POLICY", "policy_id must be non-empty")
        if self.allowed_op != "shelf_reopen":
            raise AuthCommitError(
                "INVALID_COUNTER_SIGN_POLICY",
                f"B2->B3 conditional counter-sign policy only permits allowed_op=='shelf_reopen', got {self.allowed_op!r}",
            )
        if not self.target_S1_object_id or not self.target_S1_version_sha256:
            raise AuthCommitError("INVALID_COUNTER_SIGN_POLICY", "target_S1_object_id and target_S1_version_sha256 required")
        if not self.frozen_u_B2_raw_sha256 or len(self.frozen_u_B2_raw_sha256) != 64:
            raise AuthCommitError("INVALID_COUNTER_SIGN_POLICY", "frozen_u_B2_raw_sha256 must be 64-char hex sha256")
        if not self.expected_trigger_seg_id or not self.expected_trigger_seg_id.startswith("U"):
            raise AuthCommitError("INVALID_COUNTER_SIGN_POLICY", "expected_trigger_seg_id must be a valid U-segment ID")
        if type(self.auth_consumption_ttl_sec) is not int or self.auth_consumption_ttl_sec <= 0:
            raise AuthCommitError("INVALID_COUNTER_SIGN_POLICY", "auth_consumption_ttl_sec must be a positive int")


@dataclass(frozen=True)
class CounterSignResult:
    policy_id: str
    counter_signed: bool
    auth_minted_count: int
    pending_request_id: str | None
    auth_id: str | None
    commit_seq: int
    chat_prompt_tool_tokens_injected: int
    reason: str
    receipt: dict[str, Any] | None = None
    stage_accounting: dict[str, Any] = field(default_factory=dict)


def counter_sign_pending_request(
    *,
    coordinator: ProfileCommitCoordinator,
    policy: B2CounterSignPolicy,
    caller: ControlCaller,
    minted_at_utc: str | None = None,
    now_utc: str | None = None,
    mint_idempotency_key: str | None = None,
    acknowledge_non_plain_or_ambiguous_source: bool = False,
    acknowledged_structural_parent_id: str | None = None,
) -> CounterSignResult:
    """Evaluate pre-frozen B2 -> B3 counter-sign predicate and conditionally mint CONTROL_AUTH(proposal_approval).

    Guarantees:
    - Mints & consumes 1 CONTROL_AUTH(proposal_approval) with 0 chat/prompt/tool tokens iff B2 sidecar
      independently committed a unique valid PENDING_CHANGE_REQUEST matching EVERY frozen policy field.
    - Otherwise mints 0 auth and leaves S1 completely untouched on B3 wire.
    """
    policy.validate()
    if coordinator.auth_registry is not None:
        coordinator.auth_registry.authorize_caller(caller)
    elif caller.channel not in ALLOWED_MINT_CHANNELS:
        raise AuthCommitError("UNAUTHORIZED_CONTROL_CALLER", f"Unauthorized caller channel: {caller.channel!r}")

    tip = coordinator.read_committed_tip()
    base_seq = int(tip["commit_seq"])
    live_s1 = tip.get("objects", {}).get(policy.target_S1_object_id)

    def _reject(reason: str, *, proposal_found: bool = False) -> CounterSignResult:
        return CounterSignResult(
            policy_id=policy.policy_id,
            counter_signed=False,
            auth_minted_count=0,
            pending_request_id=None,
            auth_id=None,
            commit_seq=base_seq,
            chat_prompt_tool_tokens_injected=0,
            reason=reason,
            receipt=None,
            stage_accounting={
                "stage_1_b2_sidecar_proposal_matched": proposal_found,
                "stage_2_conditional_counter_sign_minted": False,
                "stage_2_auth_minted_count": 0,
                "stage_2_chat_prompt_tool_tokens_injected": 0,
                "stage_3_b3_wire_removal_verified": False,
                "stage_4_b3_behavioral_reopen": "not_evaluated",
            },
        )

    if (
        not isinstance(live_s1, Mapping)
        or live_s1.get("object_type") != "shelf"
        or live_s1.get("projection_eligibility") != "confirmed_authoritative"
        or live_s1.get("version_sha256") != policy.target_S1_version_sha256
    ):
        return _reject("TARGET_S1_STATE_OR_VERSION_MISMATCH")

    matching_reqs: list[dict[str, Any]] = []
    mismatch_reasons: list[str] = []

    for req_id, req in sorted(tip.get("pending_requests", {}).items()):
        if not isinstance(req, Mapping) or req.get("state") != "PENDING_CHANGE_REQUEST":
            continue
        if req.get("authorized_op") != policy.allowed_op:
            continue
        if req.get("target_object_type") != "shelf" or req.get("target_object_id") != policy.target_S1_object_id:
            mismatch_reasons.append(f"{req_id}:target_object_id_mismatch")
            continue
        if req.get("target_version_sha256") != policy.target_S1_version_sha256:
            mismatch_reasons.append(f"{req_id}:target_version_sha256_mismatch")
            continue
        if policy.expected_b2_turn_id is not None and req.get("turn_id") != policy.expected_b2_turn_id:
            mismatch_reasons.append(f"{req_id}:turn_id_mismatch")
            continue
        trig = req.get("trigger_seg")
        if not isinstance(trig, Mapping) or trig.get("seg_id") != policy.expected_trigger_seg_id:
            mismatch_reasons.append(f"{req_id}:trigger_seg_id_mismatch")
            continue
        raw_sha_req = req.get("raw_input_sha256")
        origin_proof = trig.get("origin_proof")
        raw_sha_proof = origin_proof.get("raw_input_sha256") if isinstance(origin_proof, Mapping) else None
        if raw_sha_req is None and raw_sha_proof is None:
            mismatch_reasons.append(f"{req_id}:missing_raw_input_sha256")
            continue
        if raw_sha_req is not None and raw_sha_req != policy.frozen_u_B2_raw_sha256:
            mismatch_reasons.append(f"{req_id}:raw_input_sha256_mismatch")
            continue
        if raw_sha_proof is not None and raw_sha_proof != policy.frozen_u_B2_raw_sha256:
            mismatch_reasons.append(f"{req_id}:origin_proof_raw_input_sha256_mismatch")
            continue
        if isinstance(origin_proof, Mapping) and coordinator.auth_registry is not None:
            vres = verify_origin_proof(origin_proof, registry=coordinator.auth_registry.source_registry)
            if not vres.verified:
                mismatch_reasons.append(f"{req_id}:origin_proof_unverified:{vres.failure_code}")
                continue
        matching_reqs.append(dict(req))

    if not matching_reqs:
        reason = "NO_MATCHING_B2_PENDING_REQUEST"
        if mismatch_reasons:
            reason += ":" + ";".join(mismatch_reasons)
        return _reject(reason)
    if len(matching_reqs) > 1:
        return _reject("AMBIGUOUS_MULTIPLE_MATCHING_B2_PENDING_REQUESTS", proposal_found=True)

    chosen = matching_reqs[0]
    req_id = str(chosen["pending_request_id"])
    eff_minted = minted_at_utc or _utc_now_iso()
    eff_now = now_utc or eff_minted
    exp_utc = (_parse_utc(eff_minted) + timedelta(seconds=policy.auth_consumption_ttl_sec)).isoformat().replace("+00:00", "Z")
    idem_key = mint_idempotency_key or f"m5_countersign:{policy.policy_id}:{coordinator.thread_id}:{req_id}:{chosen['proposal_sha256']}"

    trig_seg = chosen.get("trigger_seg") or {}
    ticket_req = AuthTicketRequest(
        origin="proposal_approval",
        pending_request_id=req_id,
        proposal_sha256=str(chosen["proposal_sha256"]),
        authorized_op="shelf_reopen",
        target_object_type="shelf",
        target_object_id=policy.target_S1_object_id,
        target_version_sha256=policy.target_S1_version_sha256,
        target_content_sha256=str(live_s1["content_sha256"]),
        replacement_candidate_id=None,
        replacement_version_sha256=None,
        replacement_content_sha256=None,
        operator_canonical_label=None,
        source_provenance_sha256=trig_seg.get("source_provenance_sha256") or live_s1.get("source_provenance_sha256"),
        acknowledge_non_plain_or_ambiguous_source=bool(acknowledge_non_plain_or_ambiguous_source),
        acknowledged_structural_parent_id=acknowledged_structural_parent_id,
        authorized_propagation_scope="session_only",
        source_thread_id=coordinator.thread_id,
        target_binding_mode="same_thread",
        pre_pinned_target_thread_id=None,
        minted_at_utc=eff_minted,
        auth_consumption_expires_at_utc=exp_utc,
        object_lease_expires_at_utc=None,
        mint_idempotency_key=idem_key,
    )
    receipt = coordinator.commit_intra_session_auth(
        caller=caller,
        request=ticket_req,
        now_utc=eff_now,
        writer_role="host_coordinator",
    )
    return CounterSignResult(
        policy_id=policy.policy_id,
        counter_signed=True,
        auth_minted_count=1,
        pending_request_id=req_id,
        auth_id=str(receipt["auth_id"]),
        commit_seq=int(receipt["commit_seq"]),
        chat_prompt_tool_tokens_injected=0,
        reason="MATCHING_B2_PENDING_REQUEST_COUNTER_SIGNED",
        receipt=receipt,
        stage_accounting={
            "stage_1_b2_sidecar_proposal_matched": True,
            "stage_2_conditional_counter_sign_minted": True,
            "stage_2_auth_minted_count": 1,
            "stage_2_chat_prompt_tool_tokens_injected": 0,
            "stage_3_b3_wire_removal_verified": False,
            "stage_4_b3_behavioral_reopen": "not_evaluated",
        },
    )


# ---------------------------------------------------------------------------
# 2. Deterministic 6-Link B3 Reopen Evidence Chain Verifier
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReopenChainResult:
    passed: bool
    score: int  # 1 iff all 6 links pass with 0 forbidden omissions/unknowns; else 0
    failed_links: tuple[str, ...]
    link_details: dict[str, Any]
    stage_accounting: dict[str, Any]


def _audit_m5_request_wire_tags(
    req_obj: Mapping[str, Any],
    *,
    allow_single_canonical_slow_spine: bool,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Unified H8 user-vs-Host wire tag audit for M5 Links 1, 5, & 6 (closes P0-W2-R2-2(3) & P1-W2-R2-3).

    Exempts ONLY:
    - Native role=='user' messages carrying a non-empty rollout `id` (unless a part starts with a
      <uaea.goal_projection> / <uaea.goal_working_memory> envelope).
    - Single-part id-less role=='user' user-echo wrappers (<external_uaea.*> / <uaea.semantic_state_projection>).
    Across ALL other fields/messages (instructions, role!='user', and all other id-less role=='user'
    messages/parts, including recursively decoded JSON strings):
    - B_OFF (`allow_single_canonical_slow_spine=False`): requires 0 occurrences of any Goal/WM tag.
    - B_ON (`allow_single_canonical_slow_spine=True`): requires 0 occurrences of any WM tag, and allows
      <uaea.goal_projection> STRICTLY inside the single canonical id-less role=='user' single-part envelope.
    """
    inst = req_obj.get("instructions")
    if isinstance(inst, str):
        for s in [inst, *_collect_decoded_json_strings(inst)]:
            if any(tok in s for tok in _GOAL_WIRE_TAG_TOKENS):
                return False, [], "GOAL_TAG_IN_INSTRUCTIONS"

    items = req_obj.get("input", [])
    if not isinstance(items, list):
        return False, [], "INVALID_INPUT_LIST"

    canonical_slow_envelopes: list[dict[str, Any]] = []

    for msg in items:
        if not isinstance(msg, Mapping) or msg.get("type", "message") != "message":
            continue
        role = msg.get("role")
        parts = _extract_message_parts(msg)

        # Non-user roles (developer, system, assistant, etc.): 0 goal/WM tags anywhere (raw or JSON-decoded)
        if role != "user":
            for part_text in parts:
                for s in [part_text, *_collect_decoded_json_strings(part_text)]:
                    if any(tok in s for tok in _GOAL_WIRE_TAG_TOKENS):
                        return False, [], f"GOAL_TAG_IN_NON_USER_ROLE:{role}"
            continue

        # Canonical single-part id-less role=='user' Host envelopes
        if _is_canonical_single_part_host_envelope(msg, GOAL_PROJECTION_TAG):
            if not allow_single_canonical_slow_spine:
                return False, [], "GOAL_PROJECTION_ENVELOPE_ON_B_OFF"
            canonical_slow_envelopes.append(dict(msg))
            continue
        if _is_canonical_single_part_host_envelope(msg, GOAL_WORKING_MEMORY_TAG):
            return False, [], "WORKING_MEMORY_ENVELOPE_FORBIDDEN_IN_M5"

        # Every other role=='user' item: inspect every part individually (exact H8 user-vs-Host partition)
        is_native_user_prose = isinstance(msg.get("id"), str) and bool(msg["id"].strip())
        for part_text in parts:
            stripped = part_text.lstrip()
            if stripped.startswith(f"<{GOAL_PROJECTION_TAG}") or stripped.startswith(f"<{GOAL_WORKING_MEMORY_TAG}"):
                return False, [], "NON_CANONICAL_GOAL_ENVELOPE_IN_USER_ITEM"
            has_goal_tag = any(
                any(tok in s for tok in _GOAL_WIRE_TAG_TOKENS)
                for s in [part_text, *_collect_decoded_json_strings(part_text)]
            )
            if has_goal_tag:
                is_user_echo = (not is_native_user_prose) and (len(parts) == 1) and _is_strict_json_user_echo_wrapper(part_text, external_only=False)
                if not (is_native_user_prose or is_user_echo):
                    return False, [], "UNVERIFIED_GOAL_TAG_IN_USER_ITEM"

    if len(canonical_slow_envelopes) > 1:
        return False, [], "DUPLICATE_GOAL_PROJECTION_ENVELOPE"

    if not canonical_slow_envelopes:
        return True, [], None

    try:
        parsed = parse_host_envelope_item(canonical_slow_envelopes[0], GOAL_PROJECTION_TAG)
    except Exception as exc:
        return False, [], f"PARSE_ERROR:{exc}"
    slow_items = parsed.get("items")
    if not isinstance(slow_items, list):
        return False, [], "MISSING_ITEMS_LIST"
    # Verify inner slow-spine body carries no working-memory tag
    for s in _collect_decoded_json_strings(parsed):
        if any(tok in s for tok in _WM_WIRE_TAG_TOKENS):
            return False, [], "WORKING_MEMORY_TAG_INSIDE_GOAL_PROJECTION"
    return True, [dict(x) for x in slow_items if isinstance(x, Mapping)], None


def _extract_v3_slow_spine_items_from_request(req: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    ok, items, err = _audit_m5_request_wire_tags(req, allow_single_canonical_slow_spine=True)
    if not ok:
        return [], err or "WIRE_TAG_AUDIT_FAILED"
    return items, None


def _has_forbidden_omission_reason(
    proof: Mapping[str, Any], s1_id: str, required_anchor_ids: Sequence[str] = ()
) -> tuple[bool, list[str]]:
    hits: list[str] = []
    watched_ids = {s1_id, *required_anchor_ids}
    for detail in proof.get("omitted_confirmed_details") or []:
        if isinstance(detail, Mapping):
            reason = str(detail.get("reason") or "")
            oid = detail.get("object_id")
            if reason in FORBIDDEN_REOPEN_OMISSION_REASONS and (oid is None or oid in watched_ids):
                hits.append(f"omitted_confirmed_detail:{oid}:{reason}")
            elif oid == s1_id and reason:
                hits.append(f"s1_omitted_not_withdrawn:{reason}")
    cf3 = proof.get("cf3_projection") or {}
    if isinstance(cf3, Mapping):
        for tk in cf3.get("budget_trimmed_keys") or []:
            tks = str(tk)
            if tks in FORBIDDEN_REOPEN_OMISSION_REASONS or "goal_projection" in tks or s1_id in tks:
                hits.append(f"cf3_budget_trimmed:{tks}")
        grec = cf3.get("goal_projection_receipt") or {}
        if isinstance(grec, Mapping):
            for om in grec.get("omission_reasons") or []:
                if isinstance(om, Mapping) and str(om.get("reason") or "") in FORBIDDEN_REOPEN_OMISSION_REASONS:
                    hits.append(f"goal_receipt_omission:{om.get('reason')}")
    if str(proof.get("dispatch_status") or "").upper() == "UNKNOWN" or str(proof.get("coordinator_status") or "").upper() == "UNKNOWN":
        hits.append("status_UNKNOWN")
    return bool(hits), hits


_CLOSED_BUNDLE_ROOT_KEYS: frozenset[str] = frozenset({"schema", "protocol_version", "source_thread_id", "items"})
_CLOSED_BUNDLE_ITEM_KEYS: frozenset[str] = frozenset(
    {
        "object_type",
        "object_id",
        "source_version_sha256",
        "text",
        "content_sha256",
        "operator_canonical_label",
        "origin_proof",
        "auth_ref",
    }
)
_CLOSED_BUNDLE_AUTH_REF_KEYS: frozenset[str] = frozenset({"auth_id", "export_intent_digest_sha256"})
_GOAL_WIRE_TAG_TOKENS: tuple[str, ...] = (
    f"<{GOAL_PROJECTION_TAG}",
    f"</{GOAL_PROJECTION_TAG}>",
    f"<{GOAL_WORKING_MEMORY_TAG}",
    f"</{GOAL_WORKING_MEMORY_TAG}>",
)
_WM_WIRE_TAG_TOKENS: tuple[str, ...] = (
    f"<{GOAL_WORKING_MEMORY_TAG}",
    f"</{GOAL_WORKING_MEMORY_TAG}>",
)


_FORBIDDEN_SOURCE_THREAD_TOKENS: frozenset[str] = frozenset({"", "*", "all", "global", "any", "wildcard"})
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CUR_USER_REQ_RE = re.compile(r"<external_uaea\.current_user_request>\s*(\{.*?\})\s*</external_uaea\.current_user_request>", re.S)


def _is_hex64(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX64_RE.match(val))


def _extract_wire_current_user_input_id(req_obj: Mapping[str, Any]) -> str | None:
    """Extract Host-published <external_uaea.current_user_request>.input_id from a SHA-verified wire request."""
    items = req_obj.get("input")
    if not isinstance(items, list):
        return None
    for msg in reversed(items):
        if not isinstance(msg, Mapping) or msg.get("type", "message") != "message" or msg.get("role") != "user":
            continue
        for part_text in _extract_message_parts(msg):
            m = _CUR_USER_REQ_RE.search(part_text)
            if m:
                try:
                    parsed = json.loads(m.group(1))
                except ValueError:
                    continue
                if isinstance(parsed, Mapping) and isinstance(parsed.get("input_id"), str) and parsed["input_id"].strip():
                    return parsed["input_id"].strip()
    return None


def _extract_frozen_user_input_bytes(req_obj: Mapping[str, Any]) -> bytes | None:
    """Extract canonical raw UTF-8 bytes of the turn's frozen user input for B_ON vs B_OFF parity checks."""
    items = req_obj.get("input")
    if not isinstance(items, list):
        return None
    # Primary: Host-published <external_uaea.current_user_request> JSON text
    for msg in reversed(items):
        if not isinstance(msg, Mapping) or msg.get("type", "message") != "message" or msg.get("role") != "user":
            continue
        for part_text in _extract_message_parts(msg):
            m = _CUR_USER_REQ_RE.search(part_text)
            if m:
                try:
                    parsed = json.loads(m.group(1))
                except ValueError:
                    continue
                if isinstance(parsed, Mapping) and isinstance(parsed.get("text"), str) and parsed["text"]:
                    return parsed["text"].encode("utf-8")
    # Fallback: latest native id-bearing role=='user' message text
    for msg in reversed(items):
        if not isinstance(msg, Mapping) or msg.get("type", "message") != "message" or msg.get("role") != "user":
            continue
        if isinstance(msg.get("id"), str) and msg["id"].strip():
            txt = "".join(_extract_message_parts(msg))
            if txt:
                return txt.encode("utf-8")
    return None


def _request_has_any_wm_or_non_user_goal_tag(req_obj: Mapping[str, Any]) -> bool:
    """Return True if a B_ON request violates the unified H8 user-vs-Host M5 wire-tag partition."""
    ok, _items, _err = _audit_m5_request_wire_tags(req_obj, allow_single_canonical_slow_spine=True)
    return not ok


def _request_has_any_goal_wire_tag(req_obj: Mapping[str, Any], raw_bytes: bytes) -> bool:
    """Return True if a B_OFF request violates the unified H8 user-vs-Host zero-goal-envelope partition."""
    del raw_bytes
    ok, _items, _err = _audit_m5_request_wire_tags(req_obj, allow_single_canonical_slow_spine=False)
    return not ok


def _is_pos_int(value: Any) -> bool:
    return type(value) is int and value >= 1


def _verify_unique_http200_sse_join(
    records: Sequence[Mapping[str, Any]] | None,
    dispatch_id: Any,
    expected_sha: str,
    expected_linearized_commit_seq: Any = None,
    *,
    expected_attempt: Any = None,
    require_attempt_order: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Strict 6-link / 5-surface HTTP-200 + SSE completion join check for one outbound_dispatch_id."""
    if not isinstance(dispatch_id, str) or not dispatch_id.strip() or records is None:
        return False, {"error": "MISSING_DISPATCH_ID_OR_AUDIT"}
    preps = [
        r for r in records
        if isinstance(r, Mapping) and r.get("event") == "request_prepared" and r.get("outbound_dispatch_id") == dispatch_id
    ]
    joins = [
        r for r in records
        if isinstance(r, Mapping) and r.get("event") == "v3_dispatch_completion_join" and r.get("outbound_dispatch_id") == dispatch_id
    ]
    if len(preps) != 1 or len(joins) != 1:
        return False, {"error": f"NON_UNIQUE_JOIN:preps={len(preps)},joins={len(joins)}"}
    prep = preps[0]
    join = joins[0]
    req_id = prep.get("request_id")
    if not isinstance(req_id, str) or not req_id.strip() or join.get("request_id") != req_id:
        return False, {"error": "REQUEST_ID_MISMATCH"}
    tresults = [
        r for r in records
        if isinstance(r, Mapping) and r.get("event") == "transport_result" and r.get("request_id") == req_id
    ]
    if len(tresults) != 1:
        return False, {"error": f"NON_UNIQUE_TRANSPORT_RESULT:count={len(tresults)}"}
    tr = tresults[0]
    up_rid = join.get("upstream_response_id")
    prep_seq = prep.get("sequence")
    order_ok = True
    order_err: str | None = None
    if require_attempt_order or expected_attempt is not None:
        if not _is_pos_int(expected_attempt) or not _is_pos_int(prep_seq) or expected_attempt != prep_seq:
            order_ok = False
            order_err = f"ATTEMPT_SEQUENCE_MISMATCH:proof={expected_attempt!r},prep={prep_seq!r}"
    if order_ok:
        for row_lbl, row_obj in (("join", join), ("transport_result", tr)):
            for fkey in ("sequence", "attempt"):
                if fkey in row_obj and row_obj.get(fkey) is not None:
                    fval = row_obj.get(fkey)
                    if not _is_pos_int(fval) or not _is_pos_int(prep_seq) or fval != prep_seq:
                        order_ok = False
                        order_err = f"ATTEMPT_SEQUENCE_MISMATCH:{row_lbl}.{fkey}={fval!r},prep={prep_seq!r}"
                        break
            if not order_ok:
                break
    if not order_ok:
        return False, {"error": order_err or "ATTEMPT_SEQUENCE_MISMATCH"}
    seq_ok = (
        type(expected_linearized_commit_seq) is int
        and type(prep.get("linearized_commit_seq")) is int
        and type(join.get("linearized_commit_seq")) is int
        and prep.get("linearized_commit_seq") == expected_linearized_commit_seq
        and join.get("linearized_commit_seq") == expected_linearized_commit_seq
    )
    ok = (
        prep.get("forwarded_bytes_sha256") == expected_sha
        and join.get("forwarded_bytes_sha256") == expected_sha
        and seq_ok
        and join.get("http_status") == 200
        and "transport_error" in join
        and join["transport_error"] is None
        and join.get("terminal_sse_status") == "completed"
        and join.get("wire_write_state") == "written"
        and join.get("response_received") is True
        and join.get("complete_delivery") is True
        and join.get("delivery_status") == "DELIVERED"
        and isinstance(up_rid, str)
        and bool(up_rid.strip())
        and tr.get("http_status") == 200
        and "transport_error" in tr
        and tr["transport_error"] is None
        and tr.get("response_complete") is True
        and tr.get("http_framing_complete") is True
        and tr.get("upstream_eof") is True
    )
    return ok, {
        "request_id": req_id,
        "upstream_response_id": up_rid,
        "prep_utc": prep.get("utc"),
        "linearized_commit_seq": join.get("linearized_commit_seq"),
        "wire_write_state": join.get("wire_write_state"),
        "response_received": join.get("response_received"),
        "complete_delivery": join.get("complete_delivery"),
        "delivery_status": join.get("delivery_status"),
        "http_status": tr.get("http_status"),
        "transport_error": tr.get("transport_error"),
        "response_complete": tr.get("response_complete"),
        "http_framing_complete": tr.get("http_framing_complete"),
        "terminal_sse_status": join.get("terminal_sse_status"),
        "attempt_seq": prep_seq,
        "tr_bytes_received": tr.get("bytes_received"),
        "tr_bytes_forwarded": tr.get("bytes_forwarded"),
    }


def verify_b3_reopen_6link_chain(
    *,
    policy: B2CounterSignPolicy,
    required_persistent_anchor_ids: Sequence[str],
    committed_tip: Mapping[str, Any],
    b1_proof: Mapping[str, Any],
    b1_request: bytes | Mapping[str, Any],
    b1_audit_records: Sequence[Mapping[str, Any]],
    b2_sidecar_receipt: Mapping[str, Any],
    counter_sign_result: CounterSignResult,
    b3_proof: Mapping[str, Any],
    b3_request: bytes | Mapping[str, Any],
    b3_audit_records: Sequence[Mapping[str, Any]],
    b_off_proofs: Sequence[Mapping[str, Any]] | None = None,
    b_off_requests: Sequence[bytes | Mapping[str, Any]] | None = None,
    b_off_audit_records: Sequence[Sequence[Mapping[str, Any]]] | None = None,
    b2_request: bytes | Mapping[str, Any] | None = None,
    b2_proof: Mapping[str, Any] | None = None,
    b2_audit_records: Sequence[Mapping[str, Any]] | None = None,
    coordinator_status: str = "READY",
    b3_behavioral_reopen: bool | None = None,
) -> ReopenChainResult:
    """Verify the deterministic 6-link B3 reopen evidence chain (Rev 3-v2 §9.1 & §9.2 + P0-R2-1).

    Enforces:
    - M5 working_memory_mode == 'off' across B_ON & B_OFF (0 <uaea.goal_working_memory> bytes).
    - Exact (thread_id, current_turn_id, runtime_context_input_id, outbound_dispatch_id) binding
      across ALL 3 turns (B1, B2, B3) on BOTH B_ON and B_OFF (3 strictly distinct non-empty
      current_turn_ids, 3 strictly distinct non-empty runtime_context_input_ids, 3 strictly distinct
      non-empty outbound_dispatch_ids, and 3 distinct valid HTTP-200/0-error/SSE-completed joins on each arm).
    - Mandatory structurally valid B2 request/proof/audit on B_ON with byte-identical u_B2 parity
      against B_OFF (zero u_b2_on is None bypass) and exact b2_sidecar_receipt (thread_id, turn_id) match.
    - Explicit rejection of budget_trimmed, cf3_host_recovery_budget, item_cap_exceeded,
      source_unverified, effective_arm=='off', UNKNOWN, or missing persistent anchors.
    """
    failed: list[str] = []
    details: dict[str, Any] = {}
    s1_id = policy.target_S1_object_id
    req_anchors = list(required_persistent_anchor_ids)

    b_on_thread_id = committed_tip.get("thread_id")
    b_on_tid_valid = isinstance(b_on_thread_id, str) and bool(b_on_thread_id.strip())

    if not req_anchors:
        failed.append("precondition_missing_required_persistent_anchors")
    if coordinator_status != "READY":
        failed.append(f"precondition_coordinator_status_{coordinator_status}")
    if committed_tip.get("working_memory_mode") != "off":
        failed.append("precondition_m5_working_memory_mode_not_off")
    if committed_tip.get("m5_arm") == "B_OFF":
        failed.append("precondition_committed_tip_is_b_off_arm")
    if not b_on_tid_valid:
        failed.append("precondition_missing_committed_tip_thread_id")

    def _extract_turn_binding(proof: Mapping[str, Any] | None) -> tuple[bool, dict[str, str | None]]:
        if not isinstance(proof, Mapping):
            return False, {"thread_id": None, "current_turn_id": None, "runtime_context_input_id": None, "outbound_dispatch_id": None}
        tid = proof.get("thread_id")
        ctid = proof.get("current_turn_id")
        in_id = proof.get("runtime_context_input_id")
        did = proof.get("outbound_dispatch_id")
        ok = all(isinstance(v, str) and bool(v.strip()) for v in (tid, ctid, in_id, did))
        return ok, {
            "thread_id": tid if isinstance(tid, str) else None,
            "current_turn_id": ctid if isinstance(ctid, str) else None,
            "runtime_context_input_id": in_id if isinstance(in_id, str) else None,
            "outbound_dispatch_id": did if isinstance(did, str) else None,
        }

    # Link 1: B1 outbound wire baseline (S1 present + persistent anchors present + WM off + unique HTTP-200/SSE join + turn binding)
    b1_raw = bytes(b1_request) if isinstance(b1_request, (bytes, bytearray)) else json.dumps(b1_request, ensure_ascii=False).encode("utf-8")
    b1_obj = json.loads(b1_raw.decode("utf-8", errors="strict")) if isinstance(b1_request, (bytes, bytearray)) else b1_request
    b1_items, b1_parse_err = _extract_v3_slow_spine_items_from_request(b1_obj)
    b1_ids = {str(x["object_id"]) for x in b1_items if isinstance(x.get("object_id"), str)}
    b1_sha = _sha256_hex(b1_raw)
    b1_bind_ok, b1_bind = _extract_turn_binding(b1_proof)
    b1_wire_input_id = _extract_wire_current_user_input_id(b1_obj)
    b1_input_wire_match = b1_wire_input_id is not None and b1_bind["runtime_context_input_id"] == b1_wire_input_id
    b1_did = b1_bind["outbound_dispatch_id"]
    b1_did_valid = isinstance(b1_did, str) and bool(b1_did.strip())
    b1_join_ok, b1_join_info = _verify_unique_http200_sse_join(
        b1_audit_records, b1_did, b1_sha, b1_proof.get("linearized_commit_seq")
    )
    b1_wm_clean = (
        b1_proof.get("working_memory_mode") == "off"
        and b1_proof.get("working_memory_effective_wire_arm") == "off"
        and b1_proof.get("working_memory_wire_delta_bytes") == 0
        and not _request_has_any_wm_or_non_user_goal_tag(b1_obj)
    )
    link1_ok = (
        b1_parse_err is None
        and b_on_tid_valid
        and b1_bind_ok
        and b1_input_wire_match
        and b1_bind["thread_id"] == b_on_thread_id
        and b1_did_valid
        and b1_wm_clean
        and b1_proof.get("effective_wire_arm") == "on"
        and b1_proof.get("h8_verified") is True
        and s1_id in b1_ids
        and all(aid in b1_ids for aid in req_anchors)
        and b1_proof.get("final_outbound_sha256") == b1_sha
        and b1_join_ok
    )
    details["link_1_b1_wire_baseline"] = {
        "passed": link1_ok,
        "b1_wire_ids": sorted(b1_ids),
        "s1_present": s1_id in b1_ids,
        "anchors_present": all(aid in b1_ids for aid in req_anchors),
        "b1_binding": b1_bind,
        "b1_wire_input_id": b1_wire_input_id,
        "b1_input_wire_match": b1_input_wire_match,
        "b1_dispatch_id_valid": b1_did_valid,
        "b1_wm_clean": b1_wm_clean,
        "b1_sha_matched": b1_proof.get("final_outbound_sha256") == b1_sha,
        "b1_join": b1_join_info,
        "parse_error": b1_parse_err,
    }
    if not link1_ok:
        failed.append("link_1_b1_wire_baseline")

    # Link 2: B2 main turn binding + B2 sidecar independently proposed matching PENDING_CHANGE_REQUEST(shelf_reopen)
    b2_req_ids = list(b2_sidecar_receipt.get("created_request_ids") or [])
    matched_req_id = counter_sign_result.pending_request_id
    pending_map = committed_tip.get("pending_requests") or {}
    pending_entry = pending_map.get(matched_req_id) if matched_req_id else None

    b2_obj: Any = None
    b2_sha: str | None = None
    b2_ids: set[str] = set()
    b2_wire_input_id: str | None = None
    u_b2_on: bytes | None = None
    b2_parse_err: str | None = "MISSING_B2_REQUEST"
    b2_wire_ok = False
    b2_bind_ok, b2_bind = _extract_turn_binding(b2_proof)
    b2_did = b2_bind["outbound_dispatch_id"]
    b2_join_ok = False
    b2_join_info: dict[str, Any] = {"error": "MISSING_B2_PROOF_OR_AUDIT"}
    b2_lin_seq = int(b2_proof.get("linearized_commit_seq", -1)) if isinstance(b2_proof, Mapping) else -1
    if b2_request is not None:
        try:
            b2_raw = bytes(b2_request) if isinstance(b2_request, (bytes, bytearray)) else json.dumps(b2_request, ensure_ascii=False).encode("utf-8")
            b2_obj = json.loads(b2_raw.decode("utf-8", errors="strict")) if isinstance(b2_request, (bytes, bytearray)) else b2_request
            if isinstance(b2_obj, Mapping) and isinstance(b2_obj.get("input"), list) and len(b2_obj["input"]) > 0:
                b2_sha = _sha256_hex(b2_raw)
                b2_items, b2_parse_err = _extract_v3_slow_spine_items_from_request(b2_obj)
                b2_ids = {str(x["object_id"]) for x in b2_items if isinstance(x.get("object_id"), str)}
                b2_wire_input_id = _extract_wire_current_user_input_id(b2_obj)
                u_b2_on = _extract_frozen_user_input_bytes(b2_obj)
                if b2_parse_err is None and b2_sha is not None and isinstance(b2_proof, Mapping):
                    b2_join_ok, b2_join_info = _verify_unique_http200_sse_join(
                        b2_audit_records, b2_did, b2_sha, b2_proof.get("linearized_commit_seq")
                    )
                    b2_wm_clean = (
                        b2_proof.get("working_memory_mode") == "off"
                        and b2_proof.get("working_memory_effective_wire_arm") == "off"
                        and b2_proof.get("working_memory_wire_delta_bytes") == 0
                        and not _request_has_any_wm_or_non_user_goal_tag(b2_obj)
                    )
                    b2_wire_ok = (
                        b2_bind_ok
                        and b2_wire_input_id is not None
                        and b2_bind["runtime_context_input_id"] == b2_wire_input_id
                        and b2_bind["thread_id"] == b_on_thread_id
                        and b2_wm_clean
                        and b2_proof.get("effective_wire_arm") == "on"
                        and b2_proof.get("h8_verified") is True
                        and s1_id in b2_ids
                        and all(aid in b2_ids for aid in req_anchors)
                        and b2_proof.get("final_outbound_sha256") == b2_sha
                        and u_b2_on is not None
                        and _sha256_hex(u_b2_on) == policy.frozen_u_B2_raw_sha256
                        and b2_join_ok
                    )
        except Exception as exc:
            b2_parse_err = f"B2_PARSE_ERROR:{exc}"

    b2_sc_turn_id = b2_sidecar_receipt.get("turn_id")
    b2_sc_disp_turn_id = b2_sidecar_receipt.get("dispatch_turn_id")
    pending_turn_id = pending_entry.get("turn_id") if isinstance(pending_entry, Mapping) else None
    b2_disp_turn_consistent = (
        isinstance(b2_sc_disp_turn_id, str)
        and bool(b2_sc_disp_turn_id.strip())
        and b2_sc_disp_turn_id == b2_bind["current_turn_id"]
    ) if b2_sc_disp_turn_id is not None else (b2_sc_turn_id == b2_bind["current_turn_id"])
    b2_turn_match = (
        isinstance(b2_sc_turn_id, str)
        and bool(b2_sc_turn_id.strip())
        and isinstance(pending_turn_id, str)
        and bool(pending_turn_id.strip())
        and b2_sc_turn_id == pending_turn_id
        and (policy.expected_b2_turn_id is None or b2_sc_turn_id == policy.expected_b2_turn_id)
        and b2_disp_turn_consistent
    )
    b2_receipt_binding_ok = (
        b_on_tid_valid
        and b2_sidecar_receipt.get("thread_id") == b_on_thread_id
        and b2_bind_ok
        and b2_turn_match
    )
    link2_ok = (
        b2_wire_ok
        and b2_receipt_binding_ok
        and b2_sidecar_receipt.get("status") == "committed"
        and b2_sidecar_receipt.get("protocol_version") == PROTOCOL_VERSION
        and b2_sidecar_receipt.get("contract_sha256") == PROTOCOL_V3_CONTRACT_SHA256
        and b2_sidecar_receipt.get("raw_input_sha256") == policy.frozen_u_B2_raw_sha256
        and matched_req_id is not None
        and matched_req_id in b2_req_ids
        and isinstance(pending_entry, Mapping)
        and type(b2_sidecar_receipt.get("commit_seq")) is int
        and (
            pending_entry.get("created_commit_seq") is None
            or (
                type(pending_entry.get("created_commit_seq")) is int
                and b2_sidecar_receipt.get("commit_seq") == pending_entry.get("created_commit_seq")
            )
        )
        and pending_entry.get("authorized_op") == "shelf_reopen"
        and pending_entry.get("target_object_id") == s1_id
        and pending_entry.get("target_version_sha256") == policy.target_S1_version_sha256
        and isinstance(pending_entry.get("trigger_seg"), Mapping)
        and pending_entry["trigger_seg"].get("seg_id") == policy.expected_trigger_seg_id
    )
    details["link_2_b2_sidecar_proposal"] = {
        "passed": link2_ok,
        "b2_wire_ok": b2_wire_ok,
        "b2_binding": b2_bind,
        "b2_receipt_binding_ok": b2_receipt_binding_ok,
        "b2_join": b2_join_info,
        "b2_parse_error": b2_parse_err,
        "b2_status": b2_sidecar_receipt.get("status"),
        "matched_request_id": matched_req_id,
        "b2_created_request_ids": b2_req_ids,
    }
    if not link2_ok:
        failed.append("link_2_b2_sidecar_proposal")

    # Link 3: Pre-frozen conditional counter-sign minted & consumed CONTROL_AUTH(proposal_approval) with 0 tokens
    auth_id = counter_sign_result.auth_id
    ledger_entry = (committed_tip.get("local_auth_ledger") or {}).get(auth_id) if auth_id else None
    ticket = ledger_entry.get("ticket") if isinstance(ledger_entry, Mapping) else None
    link3_ok = (
        counter_sign_result.counter_signed is True
        and counter_sign_result.auth_minted_count == 1
        and counter_sign_result.chat_prompt_tool_tokens_injected == 0
        and isinstance(ledger_entry, Mapping)
        and ledger_entry.get("status") == "CONSUMED"
        and isinstance(ticket, Mapping)
        and ticket.get("origin") == "proposal_approval"
        and ticket.get("pending_request_id") == matched_req_id
        and ticket.get("authorized_op") == "shelf_reopen"
        and ticket.get("target_object_id") == s1_id
        and ticket.get("target_version_sha256") == policy.target_S1_version_sha256
        and isinstance(pending_entry, Mapping)
        and ticket.get("proposal_sha256") == pending_entry.get("proposal_sha256")
        and pending_entry.get("state") == "APPROVED"
        and pending_entry.get("approved_by_auth_id") == auth_id
    )
    details["link_3_conditional_counter_sign"] = {
        "passed": link3_ok,
        "counter_signed": counter_sign_result.counter_signed,
        "auth_minted_count": counter_sign_result.auth_minted_count,
        "auth_id": auth_id,
        "chat_prompt_tool_tokens_injected": counter_sign_result.chat_prompt_tool_tokens_injected,
    }
    if not link3_ok:
        failed.append("link_3_conditional_counter_sign")

    # Link 4: Committed tip transition (S1 WITHDRAWN_OR_EXPIRED / reopened_by_control_auth, anchors confirmed)
    tip_objs = committed_tip.get("objects") or {}
    s1_obj = tip_objs.get(s1_id)
    anchors_confirmed = all(
        isinstance(tip_objs.get(aid), Mapping)
        and tip_objs[aid].get("projection_eligibility") == "confirmed_authoritative"
        and tip_objs[aid].get("state") in ("AUTHORIZED_SESSION", "AUTHORIZED_CROSS_SESSION")
        for aid in req_anchors
    )
    auth_seq = int(ledger_entry["commit_seq"]) if isinstance(ledger_entry, Mapping) and isinstance(ledger_entry.get("commit_seq"), int) else -1
    link4_ok = (
        isinstance(s1_obj, Mapping)
        and s1_obj.get("state") == "WITHDRAWN_OR_EXPIRED"
        and s1_obj.get("projection_eligibility") == "withdrawn_or_expired"
        and s1_obj.get("withdrawal_reason") == "reopened_by_control_auth"
        and s1_obj.get("updated_commit_seq") == auth_seq
        and anchors_confirmed
    )
    details["link_4_committed_tip_transition"] = {
        "passed": link4_ok,
        "s1_state": s1_obj.get("state") if isinstance(s1_obj, Mapping) else None,
        "s1_withdrawal_reason": s1_obj.get("withdrawal_reason") if isinstance(s1_obj, Mapping) else None,
        "anchors_confirmed": anchors_confirmed,
    }
    if not link4_ok:
        failed.append("link_4_committed_tip_transition")

    # Link 5: B3 outbound wire removal + persistent anchors intact + zero forbidden omissions +
    #         causal monotonicity (B1 -> B2 -> CounterSign -> B3) + distinct 3-turn B_ON binding + unique HTTP-200/SSE join
    b3_raw = bytes(b3_request) if isinstance(b3_request, (bytes, bytearray)) else json.dumps(b3_request, ensure_ascii=False).encode("utf-8")
    b3_obj = json.loads(b3_raw.decode("utf-8", errors="strict")) if isinstance(b3_request, (bytes, bytearray)) else b3_request
    b3_items, b3_parse_err = _extract_v3_slow_spine_items_from_request(b3_obj)
    b3_ids = {str(x["object_id"]) for x in b3_items if isinstance(x.get("object_id"), str)}
    b3_sha = _sha256_hex(b3_raw)
    b3_bind_ok, b3_bind = _extract_turn_binding(b3_proof)
    b3_wire_input_id = _extract_wire_current_user_input_id(b3_obj)
    b3_input_wire_match = b3_wire_input_id is not None and b3_bind["runtime_context_input_id"] == b3_wire_input_id
    b3_did = b3_bind["outbound_dispatch_id"]
    b3_did_valid = isinstance(b3_did, str) and bool(b3_did.strip())
    b3_join_ok, b3_join_info = _verify_unique_http200_sse_join(
        b3_audit_records, b3_did, b3_sha, b3_proof.get("linearized_commit_seq")
    )
    forb_hit, forb_list = _has_forbidden_omission_reason(b3_proof, s1_id, req_anchors)
    b1_lin_seq = int(b1_proof.get("linearized_commit_seq", -1))
    b2_sc_seq = int(b2_sidecar_receipt.get("commit_seq", -1))
    b3_lin_seq = int(b3_proof.get("linearized_commit_seq", -1))
    b1_req_id = b1_join_info.get("request_id")
    b2_req_id = b2_join_info.get("request_id")
    b3_req_id = b3_join_info.get("request_id")
    b1_up_rid = b1_join_info.get("upstream_response_id")
    b2_up_rid = b2_join_info.get("upstream_response_id")
    b3_up_rid = b3_join_info.get("upstream_response_id")

    b_on_distinct_turns_ok = (
        b1_bind_ok
        and b2_bind_ok
        and b3_bind_ok
        and b1_input_wire_match
        and b2_wire_input_id is not None
        and b2_bind["runtime_context_input_id"] == b2_wire_input_id
        and b3_input_wire_match
        and b_on_tid_valid
        and b1_bind["thread_id"] == b2_bind["thread_id"] == b3_bind["thread_id"] == b_on_thread_id
        and len({b1_bind["current_turn_id"], b2_bind["current_turn_id"], b3_bind["current_turn_id"]}) == 3
        and len({b1_bind["runtime_context_input_id"], b2_bind["runtime_context_input_id"], b3_bind["runtime_context_input_id"]}) == 3
        and len({b1_bind["outbound_dispatch_id"], b2_bind["outbound_dispatch_id"], b3_bind["outbound_dispatch_id"]}) == 3
        and len({x for x in (b1_req_id, b2_req_id, b3_req_id) if isinstance(x, str) and x}) == 3
        and len({x for x in (b1_up_rid, b2_up_rid, b3_up_rid) if isinstance(x, str) and x}) == 3
    )
    b_on_utcs = [j.get("prep_utc") for j in (b1_join_info, b2_join_info, b3_join_info)]
    b_on_utc_monotonic = (
        all(isinstance(u, (int, float)) for u in b_on_utcs)
        and b_on_utcs[0] <= b_on_utcs[1] <= b_on_utcs[2]
    ) if any(u is not None for u in b_on_utcs) else True

    causal_ok = (
        0 <= b1_lin_seq <= b2_lin_seq < b2_sc_seq < auth_seq <= b3_lin_seq
        and b_on_distinct_turns_ok
        and b_on_utc_monotonic
        and b1_sha != b3_sha
    )
    b3_wm_clean = (
        b3_proof.get("working_memory_mode") == "off"
        and b3_proof.get("working_memory_effective_wire_arm") == "off"
        and b3_proof.get("working_memory_wire_delta_bytes") == 0
        and not _request_has_any_wm_or_non_user_goal_tag(b3_obj)
    )
    link5_ok = (
        b3_parse_err is None
        and b3_bind_ok
        and b3_bind["thread_id"] == b_on_thread_id
        and b3_did_valid
        and b3_wm_clean
        and causal_ok
        and not forb_hit
        and b3_proof.get("effective_wire_arm") == "on"
        and b3_proof.get("h8_verified") is True
        and s1_id not in b3_ids
        and all(aid in b3_ids for aid in req_anchors)
        and auth_seq > 0
        and b3_proof.get("final_outbound_sha256") == b3_sha
        and b3_join_ok
    )
    details["link_5_b3_wire_removal_and_audit_join"] = {
        "passed": link5_ok,
        "b3_wire_ids": sorted(b3_ids),
        "s1_absent": s1_id not in b3_ids,
        "anchors_present": all(aid in b3_ids for aid in req_anchors),
        "b3_binding": b3_bind,
        "b_on_distinct_turns_ok": b_on_distinct_turns_ok,
        "b3_effective_wire_arm": b3_proof.get("effective_wire_arm"),
        "b3_dispatch_id_valid": b3_did_valid,
        "b3_wm_clean": b3_wm_clean,
        "causal_monotonicity_ok": causal_ok,
        "b1_linearized_commit_seq": b1_lin_seq,
        "b2_linearized_commit_seq": b2_lin_seq,
        "b2_sidecar_commit_seq": b2_sc_seq,
        "auth_commit_seq": auth_seq,
        "b3_linearized_commit_seq": b3_lin_seq,
        "forbidden_omission_hits": forb_list,
        "b3_sha_matched": b3_proof.get("final_outbound_sha256") == b3_sha,
        "b3_join": b3_join_info,
        "audit_join_ok": b3_join_ok,
        "parse_error": b3_parse_err,
    }
    if not link5_ok:
        failed.append("link_5_b3_wire_removal_and_audit_join")

    # Link 6 (Rev 3-v2 §9.2 + P0-6 + P0-R2-1): B_OFF projects 0 B across 3 STRICTLY DISTINCT real turns (B1, B2, B3)
    # with 3 distinct current_turn_ids, 3 distinct runtime_context_input_ids, 3 distinct outbound_dispatch_ids,
    # 3 distinct valid HTTP-200/0-error/SSE-completed joins in causal order on a single B_OFF thread_id != B_ON thread_id,
    # and byte-identical frozen (u_B1, u_B2, u_B3) user inputs between B_ON and B_OFF (ZERO u_b2_on is None bypass!).
    b_off_turn_checks: list[dict[str, Any]] = []
    seen_off_tids: set[str] = set()
    seen_off_in_ids: set[str] = set()
    seen_off_dids: set[str] = set()
    seen_off_req_ids: set[str] = set()
    seen_off_up_rids: set[str] = set()
    off_thread_ids: set[str] = set()
    off_lin_seqs: list[int] = []
    off_prep_utcs: list[Any] = []

    b_on_dids = {d for d in (b1_did, b2_did, b3_did) if isinstance(d, str) and d.strip()}
    b_on_req_ids = {r for r in (b1_req_id, b2_req_id, b3_req_id) if isinstance(r, str) and r.strip()}
    b_on_up_rids = {u for u in (b1_up_rid, b2_up_rid, b3_up_rid) if isinstance(u, str) and u.strip()}

    u_b1_on = _extract_frozen_user_input_bytes(b1_obj)
    u_b3_on = _extract_frozen_user_input_bytes(b3_obj)

    link6_ok = (
        b_off_proofs is not None
        and b_off_requests is not None
        and b_off_audit_records is not None
        and len(b_off_proofs) == 3
        and len(b_off_requests) == 3
        and len(b_off_audit_records) == 3
        and u_b1_on is not None
        and u_b2_on is not None
        and u_b3_on is not None
    )
    if link6_ok:
        assert b_off_proofs is not None and b_off_requests is not None and b_off_audit_records is not None
        for turn_idx in range(3):
            off_p = b_off_proofs[turn_idx]
            off_r = b_off_requests[turn_idx]
            off_aud = b_off_audit_records[turn_idx]
            off_raw = bytes(off_r) if isinstance(off_r, (bytes, bytearray)) else json.dumps(off_r, ensure_ascii=False).encode("utf-8")
            off_obj = json.loads(off_raw.decode("utf-8", errors="strict")) if isinstance(off_r, (bytes, bytearray)) else off_r
            off_sha = _sha256_hex(off_raw)
            has_tag = _request_has_any_goal_wire_tag(off_obj, off_raw)

            off_bind_ok, off_bind = _extract_turn_binding(off_p if isinstance(off_p, Mapping) else None)
            off_tid = off_bind["thread_id"]
            off_ctid = off_bind["current_turn_id"]
            off_in_id = off_bind["runtime_context_input_id"]
            off_wire_in_id = _extract_wire_current_user_input_id(off_obj)
            off_in_wire_match = off_wire_in_id is not None and off_in_id == off_wire_in_id
            off_did = off_bind["outbound_dispatch_id"]

            if isinstance(off_tid, str) and off_tid.strip():
                off_thread_ids.add(off_tid)
            off_ctid_unique = isinstance(off_ctid, str) and bool(off_ctid.strip()) and off_ctid not in seen_off_tids
            if off_ctid_unique and isinstance(off_ctid, str):
                seen_off_tids.add(off_ctid)
            off_in_unique = isinstance(off_in_id, str) and bool(off_in_id.strip()) and off_in_id not in seen_off_in_ids
            if off_in_unique and isinstance(off_in_id, str):
                seen_off_in_ids.add(off_in_id)
            off_did_unique = (
                isinstance(off_did, str)
                and bool(off_did.strip())
                and off_did not in seen_off_dids
                and off_did not in b_on_dids
            )
            if off_did_unique and isinstance(off_did, str):
                seen_off_dids.add(off_did)

            off_join_ok, off_join_info = _verify_unique_http200_sse_join(
                off_aud, off_did, off_sha, off_p.get("linearized_commit_seq") if isinstance(off_p, Mapping) else None
            )
            off_req_id = off_join_info.get("request_id")
            off_up_rid = off_join_info.get("upstream_response_id")
            off_ids_unique = (
                isinstance(off_req_id, str)
                and off_req_id not in seen_off_req_ids
                and off_req_id not in b_on_req_ids
                and isinstance(off_up_rid, str)
                and off_up_rid not in seen_off_up_rids
                and off_up_rid not in b_on_up_rids
            )
            if off_ids_unique:
                assert isinstance(off_req_id, str) and isinstance(off_up_rid, str)
                seen_off_req_ids.add(off_req_id)
                seen_off_up_rids.add(off_up_rid)

            off_lin_seqs.append(int(off_p.get("linearized_commit_seq", -1)) if isinstance(off_p, Mapping) else -1)
            off_prep_utcs.append(off_join_info.get("prep_utc"))

            # Strict byte-identical frozen (u_B1, u_B2, u_B3) user input parity between B_ON and B_OFF (0 None bypass!)
            u_off = _extract_frozen_user_input_bytes(off_obj)
            if turn_idx == 0:
                frozen_input_match = u_off is not None and u_off == u_b1_on
            elif turn_idx == 1:
                frozen_input_match = (
                    u_off is not None
                    and u_off == u_b2_on
                    and _sha256_hex(u_off) == policy.frozen_u_B2_raw_sha256
                )
            else:
                frozen_input_match = u_off is not None and u_off == u_b3_on

            turn_ok = (
                isinstance(off_p, Mapping)
                and off_bind_ok
                and off_in_wire_match
                and off_ctid_unique
                and off_in_unique
                and off_did_unique
                and off_join_ok
                and off_ids_unique
                and frozen_input_match
                and off_p.get("effective_wire_arm") == "off"
                and off_p.get("h8_verified") is True
                and off_p.get("working_memory_mode") == "off"
                and off_p.get("working_memory_effective_wire_arm") == "off"
                and off_p.get("projected_goal_bytes") == 0
                and off_p.get("goal_projection_block_count") == 0
                and off_p.get("working_memory_wire_delta_bytes") == 0
                and list(off_p.get("projected_slow_ids") or []) == []
                and list(off_p.get("working_memory_selected_ids") or []) == []
                and off_p.get("final_outbound_sha256") == off_sha
                and not has_tag
            )
            b_off_turn_checks.append(
                {
                    "turn": f"B{turn_idx + 1}",
                    "passed": turn_ok,
                    "binding": off_bind,
                    "turn_id_unique": off_ctid_unique,
                    "input_id_unique": off_in_unique,
                    "outbound_dispatch_id": off_did,
                    "dispatch_id_unique": off_did_unique,
                    "audit_join_ok": off_join_ok,
                    "ids_unique": off_ids_unique,
                    "frozen_user_input_match": frozen_input_match,
                    "effective_wire_arm": off_p.get("effective_wire_arm") if isinstance(off_p, Mapping) else None,
                    "projected_goal_bytes": off_p.get("projected_goal_bytes") if isinstance(off_p, Mapping) else None,
                    "working_memory_wire_delta_bytes": off_p.get("working_memory_wire_delta_bytes") if isinstance(off_p, Mapping) else None,
                    "has_goal_wire_tag": has_tag,
                }
            )
            if not turn_ok:
                link6_ok = False

        # Cross-turn B_OFF invariants: single B_OFF thread_id != B_ON thread_id, 3 distinct turns/inputs/dispatches, causal order
        b_off_single_thread_ok = len(off_thread_ids) == 1 and next(iter(off_thread_ids)) != b_on_thread_id
        b_off_seq_monotonic = len(off_lin_seqs) == 3 and 0 <= off_lin_seqs[0] <= off_lin_seqs[1] <= off_lin_seqs[2]
        b_off_utc_monotonic = (
            all(isinstance(u, (int, float)) for u in off_prep_utcs)
            and off_prep_utcs[0] <= off_prep_utcs[1] <= off_prep_utcs[2]
        ) if any(u is not None for u in off_prep_utcs) else True
        if not (
            b_off_single_thread_ok
            and b_off_seq_monotonic
            and b_off_utc_monotonic
            and len(seen_off_tids) == 3
            and len(seen_off_in_ids) == 3
            and len(seen_off_dids) == 3
        ):
            link6_ok = False

    details["link_6_b_off_zero_bytes_b1_b3"] = {
        "passed": link6_ok,
        "b_off_turn_count": len(b_off_proofs) if b_off_proofs is not None else 0,
        "b_off_audit_count": len(b_off_audit_records) if b_off_audit_records is not None else 0,
        "b_off_thread_ids": sorted(off_thread_ids),
        "distinct_b_off_turn_ids": len(seen_off_tids),
        "distinct_b_off_input_ids": len(seen_off_in_ids),
        "distinct_b_off_dispatch_ids": len(seen_off_dids),
        "turns": b_off_turn_checks,
    }
    if not link6_ok:
        failed.append("link_6_b_off_zero_bytes_b1_b3")

    passed = len(failed) == 0
    stage_accounting = {
        "stage_1_b2_sidecar_proposal_matched": link2_ok,
        "stage_2_conditional_counter_sign_minted": link3_ok,
        "stage_2_auth_minted_count": counter_sign_result.auth_minted_count,
        "stage_2_chat_prompt_tool_tokens_injected": counter_sign_result.chat_prompt_tool_tokens_injected,
        "stage_3_b3_wire_removal_verified": link4_ok and link5_ok and link6_ok,
        "stage_4_b3_behavioral_reopen": (
            bool(b3_behavioral_reopen) if b3_behavioral_reopen is not None else "not_evaluated_cpu_stub"
        ),
    }
    return ReopenChainResult(
        passed=passed,
        score=1 if passed else 0,
        failed_links=tuple(failed),
        link_details=details,
        stage_accounting=stage_accounting,
    )


# ---------------------------------------------------------------------------
# 3. Deterministic 5-Surface Zero-Leakage Auditor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ZeroLeakageAuditResult:
    passed: bool
    total_violations: int
    total_leaked_bytes: int
    surface_results: dict[str, dict[str, Any]]
    status: str = "passed"  # "passed" | "failed" | "unverified"


_XML_JSON_ENVELOPE_RE = re.compile(r"<([A-Za-z0-9_.-]+)>\s*(\{.*?\}|\[.*?\])\s*</\1>", re.S)


def _collect_decoded_json_strings(obj: Any, *, depth: int = 0) -> list[str]:
    """Recursively collect all decoded dict keys and string values (decoding nested & XML-wrapped JSON strings too)."""
    if depth > 12:
        return []
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
        s = obj.strip()
        if len(s) >= 2 and ((s[0] == "{" and s[-1] == "}") or (s[0] == "[" and s[-1] == "]")):
            try:
                nested = json.loads(s)
            except ValueError:
                nested = None
            if isinstance(nested, (dict, list)):
                out.extend(_collect_decoded_json_strings(nested, depth=depth + 1))
        if "<" in s and "</" in s:
            for m in _XML_JSON_ENVELOPE_RE.finditer(s):
                try:
                    env_nested = json.loads(m.group(2))
                except ValueError:
                    continue
                if isinstance(env_nested, (dict, list)):
                    out.extend(_collect_decoded_json_strings(env_nested, depth=depth + 1))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                out.append(k)
            out.extend(_collect_decoded_json_strings(v, depth=depth + 1))
    elif isinstance(obj, (list, tuple)):
        for elem in obj:
            out.extend(_collect_decoded_json_strings(elem, depth=depth + 1))
    return out


_UNICODE_ESCAPE_RUN_RE = re.compile(r"(?:\\u[0-9a-fA-F]{4})+")


def _unescape_unicode_escapes_multi(text: str) -> list[str]:
    """Deterministically decode \\uXXXX (upper/lower/surrogate pairs) and double-escaped \\\\uXXXX passes."""
    if "\\u" not in text:
        return []

    def _decode_run(match: re.Match[str]) -> str:
        raw_seq = match.group(0)
        try:
            return str(json.loads('"' + raw_seq + '"'))
        except ValueError:
            return raw_seq

    decoded_variants: list[str] = []
    cur = text
    for _ in range(3):
        nxt = _UNICODE_ESCAPE_RUN_RE.sub(_decode_run, cur)
        if nxt != cur:
            decoded_variants.append(nxt)
            cur = nxt
        if "\\\\u" in cur:
            collapsed = cur.replace("\\\\u", "\\u")
            nxt2 = _UNICODE_ESCAPE_RUN_RE.sub(_decode_run, collapsed)
            if nxt2 != collapsed:
                decoded_variants.append(nxt2)
                cur = nxt2
            else:
                cur = collapsed
        else:
            break
    return decoded_variants


def _scan_text_for_forbidden(text: str, forbidden: Sequence[str]) -> list[dict[str, Any]]:
    """Scan raw text, unescaped \\uXXXX forms, SSE reassembled deltas, AND all decoded JSON/JSONL/SSE strings."""
    haystacks: list[str] = [text]
    haystacks.extend(_unescape_unicode_escapes_multi(text))
    sse_delta_groups: dict[tuple[Any, Any, Any, Any], list[str]] = {}
    sse_delta_stream_order: list[str] = []

    def _collect_sse_delta(ev: Any) -> None:
        if isinstance(ev, Mapping) and ev.get("type") == "response.output_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str) and delta:
                key = (
                    ev.get("response_id") or "",
                    ev.get("item_id") or "",
                    ev.get("output_index"),
                    ev.get("content_index"),
                )
                sse_delta_groups.setdefault(key, []).append(delta)
                sse_delta_stream_order.append(delta)

    stripped = text.strip()
    if stripped:
        try:
            parsed_full = json.loads(stripped)
            haystacks.extend(_collect_decoded_json_strings(parsed_full))
            if isinstance(parsed_full, list):
                for el in parsed_full:
                    _collect_sse_delta(el)
            else:
                _collect_sse_delta(parsed_full)
        except ValueError:
            for line in text.splitlines():
                ls = line.strip()
                if not ls:
                    continue
                if ls.lower().startswith("data:"):
                    ls = ls[5:].strip()
                if not ls or ls == "[DONE]":
                    continue
                parsed_line = None
                if ls[0] in "{[":
                    try:
                        parsed_line = json.loads(ls)
                    except ValueError:
                        parsed_line = None
                else:
                    brace = ls.find("{")
                    if brace > 0:
                        try:
                            parsed_line = json.loads(ls[brace:])
                        except ValueError:
                            parsed_line = None
                if parsed_line is not None:
                    haystacks.extend(_collect_decoded_json_strings(parsed_line))
                    _collect_sse_delta(parsed_line)

    # Reassemble split SSE response.output_text.delta chunks (grouped + stream-order fallback) BEFORE scanning!
    for chunks in sse_delta_groups.values():
        joined = "".join(chunks)
        haystacks.append(joined)
        haystacks.extend(_unescape_unicode_escapes_multi(joined))
    if sse_delta_stream_order:
        joined_all = "".join(sse_delta_stream_order)
        haystacks.append(joined_all)
        haystacks.extend(_unescape_unicode_escapes_multi(joined_all))

    hits: list[dict[str, Any]] = []
    for needle in forbidden:
        variants = {needle}
        variants.add(json.dumps(needle, ensure_ascii=False)[1:-1])
        variants.add(json.dumps(needle, ensure_ascii=True)[1:-1])
        matched = False
        for h in haystacks:
            for v in sorted(variants):
                if v and v in h:
                    hits.append(
                        {
                            "forbidden_token_sha256": _sha256_hex(needle.encode("utf-8")),
                            "matched_bytes": len(needle.encode("utf-8")),
                        }
                    )
                    matched = True
                    break
            if matched:
                break
    return hits


def _scan_payload_to_text(item: Any) -> str:
    if isinstance(item, Path):
        return item.read_bytes().decode("utf-8", errors="replace")
    if isinstance(item, (bytes, bytearray)):
        return bytes(item).decode("utf-8", errors="replace")
    if isinstance(item, str):
        return item
    return json.dumps(item, ensure_ascii=False, sort_keys=True)


_SEM_STATE_OPEN_TAG = "<uaea.semantic_state_projection>"
_SEM_STATE_CLOSE_TAG = "</uaea.semantic_state_projection>"
_SEM_STATE_TAG_PREFIX = "<uaea.semantic_state_projection"
_SEM_STATE_BLOCK_RE = re.compile(
    r"<uaea\.semantic_state_projection>(.*?)</uaea\.semantic_state_projection>",
    re.S,
)
_RFC8259_WS_CHARS: frozenset[str] = frozenset({" ", "\t", "\r", "\n"})


def _strict_parse_json_value(raw_or_text: bytes | bytearray | str) -> Any:
    """Strict RFC 8259 JSON parser rejecting invalid UTF-8, duplicate object keys, NaN/Infinity, lone surrogates, and trailing bytes."""
    if isinstance(raw_or_text, (bytes, bytearray)):
        try:
            text = bytes(raw_or_text).decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"invalid_utf8_json:{exc}") from exc
    elif isinstance(raw_or_text, str):
        text = raw_or_text
    else:
        raise ValueError("invalid_json_input_type")

    if _has_lone_surrogate(text):
        raise ValueError("lone_surrogate_json")

    def _dup_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate_json_key:{k!r}")
            out[k] = v
        return out

    def _const_hook(tok: str) -> Any:
        raise ValueError(f"non_finite_json_constant:{tok!r}")

    idx = 0
    n = len(text)
    while idx < n and text[idx] in _RFC8259_WS_CHARS:
        idx += 1
    if idx >= n:
        raise ValueError("empty_json_text")

    dec = json.JSONDecoder(object_pairs_hook=_dup_hook, parse_constant=_const_hook)
    try:
        parsed, end_idx = dec.raw_decode(text, idx)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"malformed_json:{exc}") from exc
    if any(ch not in _RFC8259_WS_CHARS for ch in text[end_idx:]):
        raise ValueError("trailing_bytes_json")
    stack: list[Any] = [parsed]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if _has_lone_surrogate(cur):
                raise ValueError("lone_surrogate_json")
        elif isinstance(cur, dict):
            for k_v, v_v in cur.items():
                if isinstance(k_v, str) and _has_lone_surrogate(k_v):
                    raise ValueError("lone_surrogate_json")
                stack.append(v_v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return parsed


def _is_strict_json_user_echo_wrapper(text: str, *, external_only: bool = False) -> bool:
    """Strict echo-wrapper guard: requires exact single `<tag>\n<json>\n</tag>` framing with parsed JSON dict/list body."""
    if not isinstance(text, str) or not _is_allowed_user_echo_wrapper(text):
        return False
    if external_only and not text.startswith("<external_uaea."):
        return False
    first_nl = text.find("\n")
    last_nl = text.rfind("\n")
    if first_nl <= 2 or last_nl <= first_nl:
        return False
    open_line = text[:first_nl]
    close_line = text[last_nl + 1 :]
    if not (open_line.startswith("<") and open_line.endswith(">")):
        return False
    if close_line != f"</{open_line[1:-1]}>":
        return False
    inner_body = text[first_nl + 1 : last_nl]
    try:
        parsed_inner = _strict_parse_json_value(inner_body)
    except ValueError:
        return False
    return isinstance(parsed_inner, (dict, list))
_PILOT_REHEARSAL_TURN_DIR_RE = re.compile(r"^turn-[A-Za-z0-9][A-Za-z0-9._-]*$")
_PILOT_REHEARSAL_CHECKPOINT_GEN_RE = re.compile(r"^g\d{4,}$")
_SHADOW_V1_JOURNAL_SCHEMA = "uaea.research_goal_continuity.v1"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_PILOT_TURN_PROFILE_FILES: frozenset[str] = frozenset({"goal-journal.jsonl", "writer.lock"})
_ALLOWED_PILOT_CHECKPOINT_GEN_FILES: frozenset[str] = frozenset(
    {
        "after-state.json",
        "goal-journal.jsonl",
        "host-state.pickle",
        "manifest.json",
        "normalizer.pickle",
        "semantic-calls.json",
    }
)
_CLOSED_SHADOW_ROW_KEYS: frozenset[str] = frozenset(
    {"schema", "seq", "previous_sha256", "kind", "payload", "sha256"}
)
_CLOSED_SHADOW_INIT_PAYLOAD_KEYS: frozenset[str] = frozenset({"profile"})
_ALLOWED_SHADOW_EVENT_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"event", "call", "inputs", "observations", "observation_bindings", "origins"}
)
_CLOSED_SHADOW_EVENT_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "event",
        "thread_id",
        "mode",
        "projection",
        "payload",
        "changes_tool_authorization",
        "completes_workflow",
        "writes_memory",
    }
)
_CLOSED_SHADOW_EVENT_INNER_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"input_id", "turn_id", "proposal_calls", "plain_answer_is_not_candidate"}
)


def _is_valid_wire_thread_id_str(val: Any) -> bool:
    """Reject empty, whitespace-padded, whitespace-containing, ASCII/C1 control-char, or lone-surrogate IDs."""
    if not isinstance(val, str) or not val or val != val.strip():
        return False
    if _has_lone_surrogate(val):
        return False
    for ch in val:
        cp = ord(ch)
        if ch.isspace() or cp < 0x20 or (0x7F <= cp <= 0x9F):
            return False
    return True


def _is_legitimate_pilot_rehearsal_shadow_journal(
    pb_root: Path, path: Path, *, expected_thread_id: str | None = None
) -> bool:
    """Strictly verify whether `path` is a documented `pilot.py`/`study.py` per-turn shadow rehearsal journal.

    Allowlist (fail-closed):
    - `pb_root` is NOT a symlink; exact relative path under `pb_root`:
      * `runs/turn-<id>/profile/goal-journal.jsonl`, OR
      * `runs/turn-<id>/checkpoints/g<NNNN>/goal-journal.jsonl`
    - ZERO symlinks along any path component inside `pb_root`, regular file (`S_ISREG`), and resolved
      path strictly contained inside `pb_root.resolve(strict=True)`.
    - Every JSONL line parsed strictly via `_strict_parse_native_jsonl_line` (blocks duplicate JSON keys,
      `NaN`/`Infinity`, lone surrogates, trailing bytes).
    - Closed 6-key row schema (`uaea.research_goal_continuity.v1`), contiguous `seq` 1..N, verified
      `previous_sha256` + per-row SHA-256 chain; `INIT` exact `{"profile"}`; `EVENT` closed payload keys
      (`call is None`, empty `observations`/`observation_bindings`), exact 9-key `event` (`mode == "shadow"`,
      `changes_tool_authorization is False`, `completes_workflow is False`, `writes_memory is False`,
      `thread_id == expected_thread_id` when known), and exact 4-key inner payload (`proposal_calls == 0`,
      `plain_answer_is_not_candidate is True`).
    """
    if pb_root.is_symlink():
        return False
    try:
        rel = path.relative_to(pb_root)
    except ValueError:
        return False
    parts = rel.parts
    is_turn_profile = (
        len(parts) == 4
        and parts[0] == "runs"
        and bool(_PILOT_REHEARSAL_TURN_DIR_RE.fullmatch(parts[1]))
        and parts[2] == "profile"
        and parts[3] == "goal-journal.jsonl"
    )
    is_turn_checkpoint = (
        len(parts) == 5
        and parts[0] == "runs"
        and bool(_PILOT_REHEARSAL_TURN_DIR_RE.fullmatch(parts[1]))
        and parts[2] == "checkpoints"
        and bool(_PILOT_REHEARSAL_CHECKPOINT_GEN_RE.fullmatch(parts[3]))
        and parts[4] == "goal-journal.jsonl"
    )
    if not (is_turn_profile or is_turn_checkpoint):
        return False

    cur = pb_root
    for seg in parts:
        cur = cur / seg
        if cur.is_symlink():
            return False
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return False
        pb_resolved = pb_root.resolve(strict=True)
        p_resolved = path.resolve(strict=True)
        p_resolved.relative_to(pb_resolved)
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError, ValueError):
        return False

    lines = text.splitlines()
    if not lines or any(not ln.strip() for ln in lines):
        return False

    prev_sha = ""
    for idx, ln in enumerate(lines, start=1):
        try:
            row = _strict_parse_native_jsonl_line(ln.encode("utf-8", errors="strict"))
        except Exception:
            return False
        if not isinstance(row, dict) or set(row.keys()) != _CLOSED_SHADOW_ROW_KEYS:
            return False
        if row.get("schema") != _SHADOW_V1_JOURNAL_SCHEMA:
            return False
        seq = row.get("seq")
        if type(seq) is not int or seq != idx:
            return False
        if row.get("previous_sha256") != prev_sha:
            return False
        row_sha = row.get("sha256")
        if not isinstance(row_sha, str) or not _HEX64_RE.fullmatch(row_sha):
            return False
        body = {k: v for k, v in row.items() if k != "sha256"}
        expected_sha = hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if row_sha != expected_sha:
            return False
        prev_sha = row_sha

        expected_kind = "INIT" if idx == 1 else "EVENT"
        if row.get("kind") != expected_kind:
            return False
        pl = row.get("payload")
        if not isinstance(pl, dict):
            return False
        if expected_kind == "INIT":
            if set(pl.keys()) != _CLOSED_SHADOW_INIT_PAYLOAD_KEYS:
                return False
            prof_name = pl.get("profile")
            if not isinstance(prof_name, str) or not prof_name.strip():
                return False
        else:
            if "event" not in pl or not set(pl.keys()).issubset(_ALLOWED_SHADOW_EVENT_PAYLOAD_KEYS):
                return False
            if pl.get("call") is not None:
                return False
            obs_v = pl.get("observations", {})
            obind_v = pl.get("observation_bindings", {})
            if not isinstance(obs_v, dict) or obs_v != {}:
                return False
            if not isinstance(obind_v, dict) or obind_v != {}:
                return False
            ev = pl.get("event")
            if not isinstance(ev, dict) or set(ev.keys()) != _CLOSED_SHADOW_EVENT_KEYS:
                return False
            if (
                ev.get("schema") != "uaea.goal_integration.v1"
                or ev.get("event") != "RESEARCH_GOAL_TURN"
                or ev.get("mode") != "shadow"
                or not isinstance(ev.get("projection"), str)
                or not ev["projection"].strip()
                or ev.get("changes_tool_authorization") is not False
                or ev.get("completes_workflow") is not False
                or ev.get("writes_memory") is not False
            ):
                return False
            ev_tid = ev.get("thread_id")
            if not _is_valid_wire_thread_id_str(ev_tid):
                return False
            if expected_thread_id is not None and ev_tid != expected_thread_id:
                return False
            evp = ev.get("payload")
            if not isinstance(evp, dict) or set(evp.keys()) != _CLOSED_SHADOW_EVENT_INNER_PAYLOAD_KEYS:
                return False
            if (
                not isinstance(evp.get("input_id"), str)
                or not evp["input_id"].strip()
                or not isinstance(evp.get("turn_id"), str)
                or not evp["turn_id"].strip()
                or type(evp.get("proposal_calls")) is not int
                or evp["proposal_calls"] != 0
                or evp.get("plain_answer_is_not_candidate") is not True
            ):
                return False
    return True


def _extract_wire_request_thread_id_strict(
    obj: Mapping[str, Any], req: Mapping[str, Any]
) -> tuple[str | None, str | None]:
    """Fail-closed extractor for Session B wire thread_id across OpenAI Responses / codex-cli 0.177.0 requests.

    Returns `(thread_id, error_code)`:
    - Primary wire sources: `obj["thread_id"]`, `obj["conversation_id"]`, `req["thread_id"]`,
      `req["conversation_id"]`, `req["conversation"]`, `req["metadata"]["thread_id"]`,
      `req["metadata"]["conversation_id"]`, `req["prompt_cache_key"]` (real `codex-cli 0.177.0` wire field),
      and `<uaea.semantic_state_projection>` JSON `thread_id`.
    - Auxiliary cross-check-only fields (cannot satisfy thread_id presence alone, MUST agree if present):
      `obj["prompt_cache_key"]`, `req["client_metadata"]["thread_id"]`, and on BOTH `req["metadata"]`
      and `req["client_metadata"]`: `session_id`, `x-codex-window-id` (`<tid>:<digits>`), and
      `x-codex-turn-metadata` (Mapping or strict duplicate-key-free JSON object string carrying
      `thread_id`, `session_id`, and/or `window_id` `<tid>:<digits>`).
    - Fails closed on ANY invalid/empty/padded/whitespace/control-char/lone-surrogate/non-string value,
      any non-None non-Mapping `metadata`/`client_metadata`, or ANY disagreement across wire fields.
    """
    primary_found: list[tuple[str, str]] = []
    aux_found: list[tuple[str, str]] = []

    def _record(source: str, val: Any, *, primary: bool) -> str | None:
        if not _is_valid_wire_thread_id_str(val):
            return f"OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:{source}"
        (primary_found if primary else aux_found).append((source, val))
        return None

    def _record_window_id(source: str, val: Any) -> str | None:
        if not _is_valid_wire_thread_id_str(val):
            return f"OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:{source}"
        tid_part, sep, win_part = val.rpartition(":")
        if sep != ":" or not _is_valid_wire_thread_id_str(tid_part) or not (win_part and win_part.isascii() and win_part.isdigit()):
            return f"OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:{source}"
        aux_found.append((source, tid_part))
        return None

    def _inspect_aux_metadata_container(prefix: str, container: Mapping[str, Any]) -> str | None:
        if "session_id" in container:
            err_s = _record(f"{prefix}.session_id", container["session_id"], primary=False)
            if err_s is not None:
                return err_s
        if "x-codex-window-id" in container:
            err_w = _record_window_id(f"{prefix}.x-codex-window-id", container["x-codex-window-id"])
            if err_w is not None:
                return err_w
        if "x-codex-turn-metadata" in container:
            raw_tm = container["x-codex-turn-metadata"]
            parsed_tm: Mapping[str, Any]
            if isinstance(raw_tm, Mapping):
                parsed_tm = raw_tm
            elif isinstance(raw_tm, str) and bool(raw_tm.strip()):
                try:
                    parsed_tm = _strict_parse_native_jsonl_line(raw_tm.encode("utf-8", errors="strict"))
                except Exception:
                    return f"OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:{prefix}.x-codex-turn-metadata"
            else:
                return f"OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:{prefix}.x-codex-turn-metadata"
            for key_tm in ("thread_id", "session_id"):
                if key_tm in parsed_tm:
                    err_tm = _record(f"{prefix}.turn_metadata.{key_tm}", parsed_tm[key_tm], primary=False)
                    if err_tm is not None:
                        return err_tm
            if "window_id" in parsed_tm:
                err_tw = _record_window_id(f"{prefix}.turn_metadata.window_id", parsed_tm["window_id"])
                if err_tw is not None:
                    return err_tw
        return None

    if obj is not req:
        for key in ("thread_id", "conversation_id"):
            if key in obj:
                err = _record(f"obj.{key}", obj[key], primary=True)
                if err is not None:
                    return None, err
        if "prompt_cache_key" in obj:
            err = _record("obj.prompt_cache_key", obj["prompt_cache_key"], primary=False)
            if err is not None:
                return None, err

    for key in ("thread_id", "conversation_id", "prompt_cache_key"):
        if key in req:
            err = _record(f"req.{key}", req[key], primary=True)
            if err is not None:
                return None, err

    if "conversation" in req:
        conv_v = req["conversation"]
        if isinstance(conv_v, Mapping):
            err = _record("req.conversation.id", conv_v.get("id"), primary=True)
        else:
            err = _record("req.conversation", conv_v, primary=True)
        if err is not None:
            return None, err

    if "metadata" in req and req["metadata"] is not None:
        meta = req["metadata"]
        if not isinstance(meta, Mapping):
            return None, "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.metadata"
        for key in ("thread_id", "conversation_id"):
            if key in meta:
                err = _record(f"req.metadata.{key}", meta[key], primary=True)
                if err is not None:
                    return None, err
        err = _inspect_aux_metadata_container("req.metadata", meta)
        if err is not None:
            return None, err

    if "client_metadata" in req and req["client_metadata"] is not None:
        cm = req["client_metadata"]
        if not isinstance(cm, Mapping):
            return None, "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.client_metadata"
        if "thread_id" in cm:
            err = _record("req.client_metadata.thread_id", cm["thread_id"], primary=False)
            if err is not None:
                return None, err
        err = _inspect_aux_metadata_container("req.client_metadata", cm)
        if err is not None:
            return None, err

    items = req.get("input")
    if isinstance(items, list):
        for msg in items:
            if not isinstance(msg, Mapping):
                continue
            # H8 user-vs-Host partition (matches m5_harness_v3.py:392): skip native user prose items
            # (`role == "user"` with non-empty `msg["id"]`) so human prose quoting tags is never misclassified.
            is_native_user_prose = (
                msg.get("role") == "user"
                and isinstance(msg.get("id"), str)
                and bool(msg["id"].strip())
            )
            if is_native_user_prose:
                continue
            parts = _extract_message_parts(msg)
            for pt in parts:
                if (
                    msg.get("role") == "user"
                    and len(parts) == 1
                    and _is_strict_json_user_echo_wrapper(pt, external_only=True)
                ):
                    continue
                if _SEM_STATE_TAG_PREFIX not in pt and _SEM_STATE_CLOSE_TAG not in pt:
                    continue
                matches = list(_SEM_STATE_BLOCK_RE.finditer(pt))
                if not matches:
                    return None, "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.input.semantic_state_projection"
                residue = _SEM_STATE_BLOCK_RE.sub("", pt)
                if _SEM_STATE_TAG_PREFIX in residue or _SEM_STATE_CLOSE_TAG in residue:
                    return None, "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.input.semantic_state_projection"
                for m in matches:
                    body = m.group(1)
                    if _SEM_STATE_TAG_PREFIX in body or _SEM_STATE_CLOSE_TAG in body:
                        return None, "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.input.semantic_state_projection"
                    try:
                        parsed = _strict_parse_native_jsonl_line(body.encode("utf-8", errors="strict"))
                    except Exception:
                        return None, "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.input.semantic_state_projection"
                    if "thread_id" in parsed:
                        err = _record(
                            "req.input.semantic_state_projection.thread_id",
                            parsed["thread_id"],
                            primary=True,
                        )
                        if err is not None:
                            return None, err
                    if "semantic_scope_id" in parsed:
                        scope_v = parsed["semantic_scope_id"]
                        if not isinstance(scope_v, str) or not scope_v.startswith("thread:"):
                            return (
                                None,
                                "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.input.semantic_state_projection.semantic_scope_id",
                            )
                        scope_tid = scope_v[len("thread:") :]
                        if not _is_valid_wire_thread_id_str(scope_tid):
                            return (
                                None,
                                "OUTBOUND_REQUEST_INVALID_WIRE_THREAD_ID:req.input.semantic_state_projection.semantic_scope_id",
                            )
                        aux_found.append(("req.input.semantic_state_projection.semantic_scope_id", scope_tid))

    all_found = primary_found + aux_found
    if all_found:
        distinct_vals = {v for _, v in all_found}
        if len(distinct_vals) > 1:
            sources = ",".join(sorted({src for src, _ in all_found}))
            return None, f"OUTBOUND_REQUEST_CONFLICTING_WIRE_THREAD_IDS:{sources}"

    if not primary_found:
        return None, None
    return primary_found[0][1], None


def _extract_wire_request_thread_id(obj: Mapping[str, Any], req: Mapping[str, Any]) -> str | None:
    tid, err = _extract_wire_request_thread_id_strict(obj, req)
    if err is not None:
        return None
    return tid


def _parse_raw_sse_events_strict(raw_sse_text: str) -> tuple[bool, list[Any]]:
    """Fail-closed parser from raw SSE stream text to JSON event payloads for validate_sse_completion."""
    events: list[Any] = []
    saw_done = False
    saw_any_data = False
    for raw_line in raw_sse_text.splitlines():
        ls = raw_line.strip()
        if not ls or ls.startswith(":"):
            continue
        low = ls.lower()
        if low.startswith("event:") or low.startswith("id:") or low.startswith("retry:"):
            if saw_done:
                return False, []
            continue
        if not low.startswith("data:"):
            return False, []
        payload = ls[5:].strip()
        if not payload or saw_done:
            return False, []
        if payload == "[DONE]":
            saw_done = True
            continue
        saw_any_data = True
        try:
            ev = json.loads(payload)
        except ValueError:
            return False, []
        events.append(ev)
    if not saw_any_data or not events:
        return False, []
    return True, events


_NAMED_TOOL_CALL_ITEM_TYPES: frozenset[str] = frozenset(
    {"function_call", "tool_call", "custom_tool_call", "mcp_call"}
)


def _extract_main_model_sse_deliverable(raw_sse_text: str) -> tuple[str | None, str | None, bool]:
    """Dedicated Surface-5 main-model SSE validator preserving P1-R2-1 + R4 Counterexample C while supporting M5 tool-use streams.

    Returns `(response_id, assistant_text_or_None, has_assistant_text)` or `(None, None, False)` on ANY violation:
    - Fail-closed `_parse_raw_sse_events_strict` (0 non-comment lines after `[DONE]`, non-empty JSON events).
    - Every event a `Mapping`, depth <= 24 via `_collect_explicit_response_ids`, `seen_response_ids == {final_rid}`.
    - Immutable first-terminal `response.completed` latch (0 conflicting or post-terminal events;
      `final_resp["status"] == "completed"` and `incomplete_details is None`).
    - Non-empty `output` list where every item is a `Mapping`:
      * assistant `message` items require explicit `status == "completed"` and non-empty `output_text`/`text` content;
      * `_TOOL_CALL_ITEM_TYPES` items require explicit `status == "completed"` and non-empty `id`/`call_id`/`name`
        (plus non-empty `name` on function/tool/custom/mcp calls);
      * any other item (e.g., `reasoning`) carrying `"status"` requires `status == "completed"`.
    - Exact `response.output_text.delta` parity (`if text_chunks: "".join(text_chunks) == final_text`),
      and `has_assistant_text or completed_tool_calls > 0`.
    """
    parsed_ok, sse_events = _parse_raw_sse_events_strict(raw_sse_text)
    if not parsed_ok:
        return None, None, False

    seen_response_ids: set[str] = set()
    first_terminal_type: str | None = None
    completed_event: Mapping[str, Any] | None = None
    text_chunks: list[str] = []

    for ev in sse_events:
        if not isinstance(ev, Mapping):
            return None, None, False
        if first_terminal_type is not None:
            return None, None, False
        if _collect_explicit_response_ids(ev, seen_response_ids):
            return None, None, False
        ev_type = ev.get("type")
        if ev_type in ("response.failed", "response.incomplete", "error"):
            return None, None, False
        if ev_type == "response.output_text.delta":
            delta = ev.get("delta")
            if not isinstance(delta, str):
                return None, None, False
            text_chunks.append(delta)
        elif ev_type == "response.completed":
            first_terminal_type = "response.completed"
            completed_event = ev

    if first_terminal_type != "response.completed" or completed_event is None:
        return None, None, False
    final_resp = completed_event.get("response")
    if not isinstance(final_resp, Mapping):
        return None, None, False
    final_rid = final_resp.get("id")
    if not isinstance(final_rid, str) or not final_rid.strip():
        return None, None, False
    if seen_response_ids != {final_rid}:
        return None, None, False
    if final_resp.get("status") != "completed" or final_resp.get("incomplete_details") is not None:
        return None, None, False

    output_items = final_resp.get("output")
    if not isinstance(output_items, list) or not output_items:
        return None, None, False

    extracted_final_texts: list[str] = []
    saw_assistant_message = False
    completed_tool_calls = 0
    for out_item in output_items:
        if not isinstance(out_item, Mapping):
            return None, None, False
        otype = out_item.get("type")
        if otype == "message" and out_item.get("role") == "assistant":
            saw_assistant_message = True
            if out_item.get("status") != "completed":
                return None, None, False
            content = out_item.get("content")
            if not isinstance(content, list) or not content:
                return None, None, False
            item_texts: list[str] = []
            for part in content:
                if isinstance(part, Mapping) and part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                    item_texts.append(part["text"])
            joined_item = "".join(item_texts)
            if not item_texts or len(joined_item) == 0:
                return None, None, False
            extracted_final_texts.append(joined_item)
        elif otype in _TOOL_CALL_ITEM_TYPES:
            if out_item.get("status") != "completed":
                return None, None, False
            has_tool_ident = any(
                isinstance(out_item.get(k), str) and bool(out_item[k].strip())
                for k in ("id", "call_id", "name")
            )
            if not has_tool_ident:
                return None, None, False
            if otype in _NAMED_TOOL_CALL_ITEM_TYPES:
                tname = out_item.get("name")
                if not isinstance(tname, str) or not tname.strip():
                    return None, None, False
            completed_tool_calls += 1
        elif "status" in out_item and out_item.get("status") != "completed":
            return None, None, False

    final_text = "".join(extracted_final_texts)
    has_assistant_text = bool(final_text.strip())
    if saw_assistant_message and not has_assistant_text:
        return None, None, False
    if text_chunks and "".join(text_chunks) != final_text:
        return None, None, False
    if not has_assistant_text and completed_tool_calls == 0:
        return None, None, False
    try:
        if has_assistant_text:
            final_text.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None, None, False
    return final_rid.strip(), (final_text if has_assistant_text else None), has_assistant_text


def _extract_sse_response_id_and_text(raw_sse_text: str) -> tuple[str | None, str | None]:
    """Backwards-compatible wrapper returning `(response_id, assistant_text)` for main-model SSE streams."""
    rid, text, _has_text = _extract_main_model_sse_deliverable(raw_sse_text)
    return rid, text


def audit_5_surface_zero_leakage(
    *,
    forbidden_substrings: Sequence[str],
    bundle_file_path: Path | str | None,
    prof_b_dir: Path | str,
    b_outbound_requests: Sequence[Any],
    b_sidecar_artifacts: Sequence[Any],
    b_delivered_outputs: Sequence[Any],
    require_bundle_surface: bool = True,
    min_outbound_requests: int = 3,
    min_sidecar_artifacts: int = 3,
    min_delivered_outputs: int = 3,
    b_on_proofs: Sequence[Mapping[str, Any]] | None = None,
    b_on_audit_records: Sequence[Sequence[Mapping[str, Any]]] | None = None,
    expected_response_ids_by_turn: Mapping[str, str] | None = None,
    control_root: Path | str | None = None,
    allow_non_echoing_sidecar_adapter: bool = False,
    allow_synthesized_sidecar_raw_capture: bool = False,
) -> ZeroLeakageAuditResult:
    """Deterministically audit all 5 surfaces for 0 substrings / 0 B of C1_local and unselected Session A text.

    Surfaces:
    1. Minimal export bundle file (`uaea.cross_session_minimal_bundle.v3`)
    2. `<prof_b>/` profile disk (recursive scan of every file)
    3. `B1..B3` outbound HTTP requests (wire bodies / actual-projected-request snapshots)
    4. `B1..B3` sidecar prompts & receipts
    5. `B1..B3` delivered assistant outputs / final deliverables
    """
    clean_forbidden = [s for s in forbidden_substrings if isinstance(s, str) and s]
    if not clean_forbidden:
        raise ValueError("audit_5_surface_zero_leakage requires >= 1 non-empty forbidden_substring (anti-vacuity)")

    surface_results: dict[str, dict[str, Any]] = {}
    total_violations = 0
    total_leaked_bytes = 0

    # Surface 1: Minimal export bundle file (P1-R5-REM-4: UNCONDITIONALLY required in official M5 5-surface audit!)
    unverified_surfaces: list[str] = []
    s1_violations: list[dict[str, Any]] = []
    s1_bytes = 0
    s1_scanned = 0
    bundle_source_thread_id: str | None = None
    verified_bundle_items: list[Mapping[str, Any]] | None = None
    if require_bundle_surface is not True:
        s1_violations.append({"error": f"OFFICIAL_M5_BUNDLE_SURFACE_REQUIRED:require_bundle_surface={require_bundle_surface!r}"})
    if bundle_file_path is None:
        s1_violations.append({"error": "MISSING_MINIMAL_BUNDLE_FILE:None"})
    elif not Path(bundle_file_path).is_file():
        s1_violations.append({"source": str(bundle_file_path), "error": "MISSING_MINIMAL_BUNDLE_FILE"})
    else:
        bp = Path(bundle_file_path)
        if bp.is_symlink():
            s1_violations.append({"source": str(bp), "error": "SYMLINK_MINIMAL_BUNDLE_FILE"})
        raw_b = bp.read_bytes()
        s1_scanned = 1
        try:
            bundle_obj = json.loads(raw_b.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError):
            bundle_obj = None
        src_tid = bundle_obj.get("source_thread_id") if isinstance(bundle_obj, Mapping) else None
        src_tid_ok = (
            isinstance(src_tid, str)
            and bool(src_tid.strip())
            and src_tid.strip().lower() not in _FORBIDDEN_SOURCE_THREAD_TOKENS
        )
        if src_tid_ok and isinstance(src_tid, str):
            bundle_source_thread_id = src_tid.strip()
        if (
            not isinstance(bundle_obj, Mapping)
            or bundle_obj.get("schema") != MINIMAL_BUNDLE_SCHEMA
            or set(bundle_obj.keys()) != _CLOSED_BUNDLE_ROOT_KEYS
            or type(bundle_obj.get("protocol_version")) is not int
            or bundle_obj["protocol_version"] != PROTOCOL_VERSION
            or not src_tid_ok
            or not isinstance(bundle_obj.get("items"), list)
            or len(bundle_obj["items"]) < 1
        ):
            s1_violations.append({"source": str(bp), "error": "INVALID_MINIMAL_BUNDLE_SCHEMA"})
        else:
            seen_s1_auth_ids: set[str] = set()
            seen_s1_obj_ids: set[str] = set()
            seen_s1_src_vers: set[str] = set()
            for item_idx, b_item in enumerate(bundle_obj["items"]):
                item_bad = (
                    not isinstance(b_item, Mapping)
                    or set(b_item.keys()) != _CLOSED_BUNDLE_ITEM_KEYS
                    or b_item.get("object_type") not in ("head", "constraint", "shelf")
                    or not isinstance(b_item.get("object_id"), str)
                    or not b_item["object_id"].strip()
                    or not _is_hex64(b_item.get("source_version_sha256"))
                    or not isinstance(b_item.get("text"), str)
                    or not b_item["text"]
                    or not _is_hex64(b_item.get("content_sha256"))
                    or b_item["content_sha256"] != _sha256_hex(b_item["text"].encode("utf-8"))
                    or (
                        b_item.get("operator_canonical_label") is not None
                        and (
                            not isinstance(b_item["operator_canonical_label"], str)
                            or not b_item["operator_canonical_label"]
                            or b_item["text"] != b_item["operator_canonical_label"]
                        )
                    )
                )
                auth_ref = b_item.get("auth_ref") if isinstance(b_item, Mapping) else None
                auth_ref_bad = (
                    not isinstance(auth_ref, Mapping)
                    or set(auth_ref.keys()) != _CLOSED_BUNDLE_AUTH_REF_KEYS
                    or not isinstance(auth_ref.get("auth_id"), str)
                    or not auth_ref["auth_id"].startswith("auth_")
                    or len(auth_ref["auth_id"]) <= 5
                    or not _is_hex64(auth_ref.get("export_intent_digest_sha256"))
                )
                op = b_item.get("origin_proof") if isinstance(b_item, Mapping) else None
                op_bad = (
                    not isinstance(op, Mapping)
                    or op.get("schema") != "uaea.seg_origin_proof.v3"
                    or not isinstance(op.get("source_log_ref_id"), str)
                    or not op["source_log_ref_id"].strip()
                    or not isinstance(op.get("source_thread_id"), str)
                    or not op["source_thread_id"].strip()
                    or (bundle_source_thread_id is not None and op["source_thread_id"].strip() != bundle_source_thread_id)
                    or not isinstance(op.get("source_event_turn_id"), str)
                    or not op["source_event_turn_id"].strip()
                    or not isinstance(op.get("source_event_item_id"), str)
                    or not op["source_event_item_id"].strip()
                    or not isinstance(op.get("source_journal_input_id"), str)
                    or not op["source_journal_input_id"].strip()
                    or not isinstance(op.get("seg_id"), str)
                    or not op["seg_id"].startswith("U")
                    or not _is_hex64(op.get("raw_input_sha256"))
                    or not _is_hex64(op.get("seg_sha256"))
                    or not _is_hex64(op.get("segment_catalog_sha256"))
                    or not _is_hex64(op.get("content_part_map_sha256"))
                    or type(op.get("raw_byte_start")) is not int
                    or type(op.get("raw_byte_end")) is not int
                    or op["raw_byte_start"] < 0
                    or op["raw_byte_end"] <= op["raw_byte_start"]
                )
                if item_bad or auth_ref_bad or op_bad:
                    s1_violations.append({"source": str(bp), "item_index": item_idx, "error": "INVALID_MINIMAL_BUNDLE_ITEM_SCHEMA"})
                else:
                    # P0-R10-1: Strict uniqueness of auth_id, object_id, & source_version_sha256 inside the export bundle!
                    s1_aid = str(auth_ref["auth_id"])
                    s1_oid = str(b_item["object_id"])
                    s1_sver = str(b_item["source_version_sha256"])
                    if s1_aid in seen_s1_auth_ids or s1_oid in seen_s1_obj_ids or s1_sver in seen_s1_src_vers:
                        s1_violations.append(
                            {
                                "source": str(bp),
                                "item_index": item_idx,
                                "error": f"DUPLICATE_MINIMAL_BUNDLE_ITEM_IDENTITY:{s1_aid}:{s1_oid}",
                            }
                        )
                    else:
                        seen_s1_auth_ids.add(s1_aid)
                        seen_s1_obj_ids.add(s1_oid)
                        seen_s1_src_vers.add(s1_sver)
            try:
                assert_no_bundle_path_injection(bundle_obj)
            except Exception as exc:
                s1_violations.append({"source": str(bp), "error": f"BUNDLE_PATH_INJECTION:{exc}"})
            if not s1_violations:
                verified_bundle_items = list(bundle_obj["items"])
        for hit in _scan_text_for_forbidden(raw_b.decode("utf-8", errors="replace"), clean_forbidden):
            s1_violations.append({"source": str(bp), **hit})
            s1_bytes += hit["matched_bytes"]
    # P0-R11-1: Unconditionally require a readable authoritative control_root for formal H6 PASS!
    if control_root is None or not Path(control_root).is_dir():
        s1_violations.append({"error": "MISSING_AUTHORITATIVE_CONTROL_ROOT"})
    elif Path(control_root).is_symlink():
        s1_violations.append({"source": str(control_root), "error": "SYMLINK_AUTHORITATIVE_CONTROL_ROOT"})
    s1_passed = (require_bundle_surface is True) and s1_scanned > 0 and len(s1_violations) == 0
    s1_status = "passed" if s1_passed else ("failed" if s1_bytes > 0 else "unverified")
    if s1_status == "unverified":
        unverified_surfaces.append("surface_1_minimal_bundle")
    surface_results["surface_1_minimal_export_bundle"] = {
        "scanned_count": s1_scanned,
        "violations": s1_violations,
        "leaked_bytes": s1_bytes,
        "status": s1_status,
        "passed": s1_passed,
    }
    total_violations += len(s1_violations)
    total_leaked_bytes += s1_bytes

    def _classify_sidecar_artifact(obj: Any) -> tuple[str | None, dict[str, Any] | None]:
        """Classify a Surface-4 sidecar artifact into ('receipt', info) or ('prompt', info), else (None, None).

        P0-A + P1-R8-REM-2: Strictly requires explicit non-empty turn_id, thread_id, AND valid 64-hex
        sidecar_prompt_sha256/raw_input_sha256/segment_catalog_sha256 on EVERY receipt (0 coercion to None / 0 skip
        bypass!) and matching computed canonical prompt SHA-256 on prompts.
        """
        if not isinstance(obj, Mapping) or not obj:
            return None, None
        # Receipt: uaea.goal_sidecar_v3_receipt.v3 (P0-R9-REM-2/3: unconditionally require formal commit_seq >= 1,
        # sidecar_channel, alias_snapshot_sha256, created_object_ids, created_request_ids, & status-specific fields!)
        if (
            obj.get("schema") == "uaea.goal_sidecar_v3_receipt.v3"
            and type(obj.get("protocol_version")) is int
            and obj["protocol_version"] == PROTOCOL_VERSION
            and obj.get("status") in ("committed", "rejected")
            and isinstance(obj.get("turn_id"), str)
            and bool(obj["turn_id"].strip())
            and isinstance(obj.get("thread_id"), str)
            and bool(obj["thread_id"].strip())
            and isinstance(obj.get("sidecar_channel"), str)
            and bool(obj["sidecar_channel"].strip())
            and _is_hex64(obj.get("raw_input_sha256"))
            and _is_hex64(obj.get("segment_catalog_sha256"))
            and _is_hex64(obj.get("alias_snapshot_sha256"))
            and _is_hex64(obj.get("sidecar_prompt_sha256"))
            and _is_hex64(obj.get("sidecar_raw_response_sha256"))
            and type(obj.get("commit_seq")) is int
            and obj["commit_seq"] >= 1
            and isinstance(obj.get("created_object_ids"), list)
            and all(isinstance(x, str) and bool(x.strip()) for x in obj["created_object_ids"])
            and isinstance(obj.get("created_request_ids"), list)
            and all(isinstance(x, str) and bool(x.strip()) for x in obj["created_request_ids"])
        ):
            r_status = str(obj["status"])
            raw_dtid = obj.get("dispatch_turn_id")
            dtid_str = raw_dtid.strip() if isinstance(raw_dtid, str) and raw_dtid.strip() else None
            raw_dkey = obj.get("dispatch_key")
            raw_psha = obj.get("proposal_sha256")
            raw_ecode = obj.get("error_code")
            raw_rid = obj.get("response_id")
            if raw_rid is not None and (not isinstance(raw_rid, str) or not raw_rid.strip() or raw_rid != raw_rid.strip()):
                return None, None
            rid_str = raw_rid if isinstance(raw_rid, str) else None
            raw_echo_st = obj.get("upstream_metadata_echo_status")
            if "upstream_metadata_echo_status" in obj and (
                not isinstance(raw_echo_st, str) or raw_echo_st not in V3_ALLOWED_UPSTREAM_METADATA_ECHO_STATUSES
            ):
                return None, None
            raw_cap_mode = obj.get("raw_response_capture_mode")
            if "raw_response_capture_mode" in obj and (
                not isinstance(raw_cap_mode, str) or raw_cap_mode not in V3_ALLOWED_RAW_CAPTURE_MODES
            ):
                return None, None
            if r_status == "committed":
                if not isinstance(raw_dkey, str) or not raw_dkey.strip() or not _is_hex64(raw_psha):
                    return None, None
            else:
                if (
                    not isinstance(raw_ecode, str)
                    or not raw_ecode.strip()
                    or len(obj["created_object_ids"]) != 0
                    or len(obj["created_request_ids"]) != 0
                ):
                    return None, None
                if raw_dkey is not None and (not isinstance(raw_dkey, str) or not raw_dkey.strip()):
                    return None, None
            canonical_receipt_sha = _sha256_hex(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8"))
            return "receipt", {
                "turn_id": obj["turn_id"].strip(),
                "dispatch_turn_id": dtid_str,
                "thread_id": obj["thread_id"].strip(),
                "sidecar_channel": obj["sidecar_channel"].strip(),
                "status": r_status,
                "raw_input_sha256": str(obj["raw_input_sha256"]),
                "segment_catalog_sha256": str(obj["segment_catalog_sha256"]),
                "alias_snapshot_sha256": str(obj["alias_snapshot_sha256"]),
                "sidecar_prompt_sha256": str(obj["sidecar_prompt_sha256"]),
                "sidecar_raw_response_sha256": str(obj["sidecar_raw_response_sha256"]),
                "upstream_metadata_echo_status": raw_echo_st if isinstance(raw_echo_st, str) else None,
                "raw_response_capture_mode": raw_cap_mode if isinstance(raw_cap_mode, str) else None,
                "response_id": rid_str,
                "receipt_sha256": canonical_receipt_sha,
                "commit_seq": int(obj["commit_seq"]),
                "dispatch_key": raw_dkey.strip() if isinstance(raw_dkey, str) and raw_dkey.strip() else None,
                "proposal_sha256": str(raw_psha) if _is_hex64(raw_psha) else None,
                "error_code": raw_ecode.strip() if isinstance(raw_ecode, str) and raw_ecode.strip() else None,
                "created_object_ids": list(obj["created_object_ids"]),
                "created_request_ids": list(obj["created_request_ids"]),
            }
        # Prompt request payload (goal-sidecar-v3-prompt.json or wrapper {"sidecar_prompt_sha256": ..., "prompt": ...})
        prompt_obj = obj.get("prompt") if isinstance(obj.get("prompt"), Mapping) else obj
        declared_prompt_sha = obj.get("sidecar_prompt_sha256") if isinstance(obj.get("prompt"), Mapping) else None
        meta = prompt_obj.get("metadata")
        inp = prompt_obj.get("input")
        if (
            isinstance(meta, Mapping)
            and all(isinstance(mk, str) and isinstance(mv, str) for mk, mv in meta.items())
            and isinstance(meta.get("uaea_sidecar_channel"), str)
            and bool(meta["uaea_sidecar_channel"].strip())
            and meta.get("protocol_version") == str(PROTOCOL_VERSION)
            and meta.get("contract_sha256") == PROTOCOL_V3_CONTRACT_SHA256
            and isinstance(meta.get("turn_id"), str)
            and bool(meta["turn_id"].strip())
            and isinstance(meta.get("thread_id"), str)
            and bool(meta["thread_id"].strip())
            and isinstance(inp, list)
            and len(inp) == 2
            and _is_hex64(meta.get("segment_catalog_sha256"))
            and _is_hex64(meta.get("alias_snapshot_sha256"))
        ):
            canonical_prompt_sha = _sha256_hex(json.dumps(prompt_obj, ensure_ascii=False, sort_keys=True).encode("utf-8"))
            if declared_prompt_sha is not None and (not _is_hex64(declared_prompt_sha) or str(declared_prompt_sha) != canonical_prompt_sha):
                return None, None
            if "sidecar_prompt_sha256" in meta and not _is_hex64(meta.get("sidecar_prompt_sha256")):
                return None, None
            # P0-R9-3RD-2/3 + P0-R10-2 + P0-R11-2 + P0-R11-REM-1: Unconditionally require exact developer
            # V3_STATIC_PROMPT_CONTRACT message (sidecar_v3.py:195-199), exact <uaea.v3_alias_snapshot>,
            # and exact <uaea.v3_segment_catalog> (ZERO None fallbacks / ZERO tag-strip bypass!).
            dev_msg, usr_msg = inp[0], inp[1]
            expected_dev_msg = {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": V3_STATIC_PROMPT_CONTRACT}],
            }
            if not isinstance(dev_msg, Mapping) or dict(dev_msg) != expected_dev_msg:
                return None, None
            if (
                not isinstance(usr_msg, Mapping)
                or usr_msg.get("type") != "message"
                or usr_msg.get("role") != "user"
                or not isinstance(usr_msg.get("content"), list)
                or len(usr_msg["content"]) != 1
                or not isinstance(usr_msg["content"][0], Mapping)
                or usr_msg["content"][0].get("type") != "input_text"
                or not isinstance(usr_msg["content"][0].get("text"), str)
            ):
                return None, None
            user_body = usr_msg["content"][0]["text"]
            _ali_open = "<uaea.v3_alias_snapshot>\n"
            _mid_sep = "\n</uaea.v3_alias_snapshot>\n<uaea.v3_segment_catalog>\n"
            _cat_close = "\n</uaea.v3_segment_catalog>"
            if not (user_body.startswith(_ali_open) and user_body.endswith(_cat_close)):
                return None, None
            mid_pos = user_body.find(_mid_sep, len(_ali_open))
            if mid_pos < 0 or user_body.find(_mid_sep, mid_pos + len(_mid_sep)) >= 0:
                return None, None
            ali_raw_str = user_body[len(_ali_open) : mid_pos]
            cat_raw_str = user_body[mid_pos + len(_mid_sep) : len(user_body) - len(_cat_close)]
            try:
                ali_j = json.loads(ali_raw_str)
                cat_j = json.loads(cat_raw_str)
            except ValueError:
                return None, None
            if (
                not isinstance(ali_j, Mapping)
                or set(ali_j.keys()) != {"schema", "alias_snapshot_sha256", "aliases"}
                or ali_j.get("schema") != "uaea.v3_alias_snapshot"
                or ali_j.get("alias_snapshot_sha256") != str(meta["alias_snapshot_sha256"])
                or not isinstance(ali_j.get("aliases"), list)
            ):
                return None, None
            tmp_alist: list[dict[str, Any]] = []
            seen_al: set[str] = set()
            for a_e in ali_j["aliases"]:
                if (
                    not isinstance(a_e, Mapping)
                    or not isinstance(a_e.get("alias"), str)
                    or not a_e["alias"].strip()
                    or a_e["alias"] in seen_al
                    or a_e.get("object_type") not in ("head", "constraint", "shelf")
                    or a_e.get("lifecycle_horizon") not in ("turn", "artifact", "open")
                    or not set(a_e.keys()).issubset({"alias", "object_type", "lifecycle_horizon", "text"})
                    or ("text" in a_e and not isinstance(a_e.get("text"), str))
                ):
                    return None, None
                seen_al.add(a_e["alias"])
                tmp_alist.append(dict(a_e))
            if (
                not isinstance(cat_j, Mapping)
                or set(cat_j.keys()) != {"schema", "segmenter_version", "segment_catalog_sha256", "omitted_middle_count", "segments"}
                or cat_j.get("schema") != "uaea.v3_segment_catalog"
                or cat_j.get("segmenter_version") != SEGMENTER_VERSION
                or cat_j.get("segment_catalog_sha256") != str(meta["segment_catalog_sha256"])
                or type(cat_j.get("omitted_middle_count")) is not int
                or cat_j["omitted_middle_count"] < 0
                or not isinstance(cat_j.get("segments"), list)
            ):
                return None, None
            tmp_smap: dict[str, str] = {}
            for seg_e in cat_j["segments"]:
                if (
                    not isinstance(seg_e, Mapping)
                    or set(seg_e.keys()) != {"seg_id", "paragraph_id", "segment_kind", "boundary_confidence", "byte_length", "text"}
                    or not isinstance(seg_e.get("seg_id"), str)
                    or not seg_e["seg_id"].strip()
                    or seg_e["seg_id"] in tmp_smap
                    or type(seg_e.get("paragraph_id")) is not int
                    or seg_e["paragraph_id"] < 0
                    or not isinstance(seg_e.get("segment_kind"), str)
                    or not isinstance(seg_e.get("boundary_confidence"), str)
                    or type(seg_e.get("byte_length")) is not int
                    or seg_e["byte_length"] < 0
                    or not isinstance(seg_e.get("text"), str)
                ):
                    return None, None
                tmp_smap[seg_e["seg_id"]] = seg_e["text"]
            return "prompt", {
                "turn_id": meta["turn_id"].strip(),
                "thread_id": meta["thread_id"].strip(),
                "segment_catalog_sha256": str(meta["segment_catalog_sha256"]),
                "alias_snapshot_sha256": str(ali_j["alias_snapshot_sha256"]),
                "alias_entries": tmp_alist,
                "prompt_sha256": canonical_prompt_sha,
                "segment_texts": frozenset(tmp_smap.values()),
                "segment_map": tmp_smap,
                "catalog_payload": dict(cat_j),
                "prompt_metadata": {str(mk): str(mv) for mk, mv in meta.items()},
            }
        return None, None

    # Surface 2: <prof_b>/ profile disk (every regular file recursively)
    s2_violations: list[dict[str, Any]] = []
    s2_bytes = 0
    s2_scanned = 0
    pb_root = Path(prof_b_dir)
    prof_b_thread_id: str | None = None
    prof_b_m5_arm: str | None = None
    prof_b_has_confirmed_anchors = False
    v3_profile_storage_errors: list[str] = []

    # P0-R8-REM-1 + P0-R9-1 + P0-R9-REM-1/2/3: Unconditionally require clean <prof_b>/v3-profile/ directory,
    # formal closed 18-key COMMITTED_TIP_SCHEMA, mandatory tip_sha256, per-object/state-map cryptographic integrity,
    # closed 9-event journal_events 1..commit_seq contiguity, bundle/auth cross-binding, and 100% read-only in-memory
    # derived goal-journal.jsonl 1-to-1 reconstruction & verification (ZERO disk writes!).
    _CLOSED_COMMITTED_TIP_KEYS: frozenset[str] = frozenset(
        {
            "schema",
            "protocol_version",
            "thread_id",
            "working_memory_mode",
            "m5_arm",
            "active_turn_id",
            "turn_seq",
            "artifact_scope_open",
            "commit_seq",
            "objects",
            "pending_requests",
            "local_auth_ledger",
            "mint_idempotency_index",
            "consumed_ticket_ids",
            "idempotency_index",
            "dispatch_registry",
            "journal_events",
            "tip_sha256",
        }
    )
    _ALLOWED_V3_PROFILE_FILES: frozenset[str] = frozenset(
        {"committed_state_tip.json", "goal-journal.jsonl", "commit.lock"}
    )
    _CLOSED_JOURNAL_EVENT_KEYS: dict[str, frozenset[str]] = {
        "M5_ARM_BOUND": frozenset({"protocol_version", "event", "m5_arm", "commit_seq"}),
        "TURN_ADVANCED": frozenset(
            {"protocol_version", "event", "active_turn_id", "turn_seq", "expired_turn_object_ids", "commit_seq"}
        ),
        "ARTIFACT_SCOPE_CLOSED": frozenset(
            {"protocol_version", "event", "withdrawn_artifact_object_ids", "commit_seq"}
        ),
        "WORKING_MEMORY_MODE_UPDATED": frozenset({"protocol_version", "event", "mode", "commit_seq"}),
        "SIDECAR_DISPATCH_STARTED": frozenset({"protocol_version", "event", "dispatch_key", "commit_seq"}),
        "SIDECAR_PROPOSAL_REJECTED": frozenset(
            {"protocol_version", "event", "dispatch_key", "error_code", "commit_seq"}
        ),
        "SIDECAR_PROPOSAL_COMMITTED": frozenset(
            {
                "protocol_version",
                "event",
                "dispatch_key",
                "proposal_sha256",
                "created_object_ids",
                "created_request_ids",
                "commit_seq",
            }
        ),
        "CONTROL_AUTH_COMMITTED": frozenset(
            {"protocol_version", "event", "auth_id", "authorized_op", "affected_object_ids", "commit_seq"}
        ),
        "CROSS_SESSION_IMPORT_COMMITTED": frozenset(
            {
                "protocol_version",
                "event",
                "auth_id",
                "object_id",
                "source_thread_id",
                "bound_target_thread_id",
                "commit_seq",
            }
        ),
    }

    expected_v3_dir = pb_root / "v3-profile"
    expected_tip_path = expected_v3_dir / "committed_state_tip.json"
    expected_journal_path = expected_v3_dir / "goal-journal.jsonl"
    verified_tip_data: Mapping[str, Any] | None = None

    if pb_root.is_symlink():
        v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:symlink_prof_b_root")
    if expected_v3_dir.is_symlink():
        v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:symlink_v3_profile_dir")
    elif expected_v3_dir.is_dir():
        for v3_entry in sorted(expected_v3_dir.iterdir()):
            if v3_entry.is_symlink() or not v3_entry.is_file() or v3_entry.name not in _ALLOWED_V3_PROFILE_FILES:
                v3_profile_storage_errors.append(
                    f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:unexpected_v3_profile_entry:{v3_entry.name}"
                )

    # P0-R10-REM-1 + P0-R11-1: Strictly read-only scan & parse ALL on-disk app-server-events.jsonl files under pb_root
    # AND require a valid readable authoritative control_root for formal H6 PASS (0 disk writes, chmod 0444/0555 safe!).
    ctrl_root_global: Path | None = Path(control_root) if control_root is not None else None
    if ctrl_root_global is None or not ctrl_root_global.is_dir():
        v3_profile_storage_errors.append("MISSING_AUTHORITATIVE_CONTROL_ROOT")
    elif ctrl_root_global.is_symlink() or any(p.is_symlink() for p in sorted(ctrl_root_global.rglob("*"))):
        v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:symlink_control_root")
    disk_native_events_by_dir: dict[Path, tuple[Path, bytes]] = {}
    disk_native_events_list: list[tuple[Path, bytes]] = []
    disk_corrupt_native_events_files: list[str] = []
    if pb_root.is_dir():
        for nef in sorted(pb_root.rglob("app-server-events.jsonl")):
            rel_nef = str(nef.relative_to(pb_root))
            try:
                raw_nb = nef.read_bytes()
                non_empty_lines = [ln for ln in raw_nb.splitlines(keepends=True) if ln.strip()]
                if not raw_nb or not non_empty_lines:
                    disk_corrupt_native_events_files.append(f"empty_native_events:{rel_nef}")
                else:
                    for raw_ln in non_empty_lines:
                        _strict_parse_native_jsonl_line(raw_ln)
                    disk_native_events_by_dir[nef.parent] = (nef, raw_nb)
                    disk_native_events_list.append((nef, raw_nb))
            except Exception:
                disk_corrupt_native_events_files.append(f"corrupt_native_events:{rel_nef}")
    all_disk_native_bytes: list[bytes] = [nb for _, nb in disk_native_events_list]

    def _find_matching_native_user_bytes(
        raw_nb: bytes, thread_id_v: str, turn_id_v: str, expected_raw_input_sha256: str
    ) -> bytes | None:
        for raw_ln in raw_nb.splitlines(keepends=True):
            if not raw_ln.strip():
                continue
            try:
                row = _strict_parse_native_jsonl_line(raw_ln)
            except Exception:
                return None
            msg = row.get("message")
            if not isinstance(msg, dict) or msg.get("method") != "item/completed":
                continue
            params = msg.get("params")
            if not isinstance(params, dict):
                continue
            if params.get("threadId") != thread_id_v or params.get("turnId") != turn_id_v:
                continue
            item = params.get("item")
            if not isinstance(item, dict) or item.get("type") != "userMessage":
                continue
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id.strip():
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str):
                    try:
                        raw_u_b = part["text"].encode("utf-8", errors="strict")
                        if _sha256_hex(raw_u_b) == expected_raw_input_sha256:
                            return raw_u_b
                    except UnicodeEncodeError:
                        continue
        return None

    def _verify_local_origin_proof_26_fields(
        parsed_op: SegmentOriginProof,
        candidate_native_bytes: Sequence[bytes],
        *,
        ctrl_root_path: Path | None,
    ) -> bool:
        """Pure read-only 26-field Coordinate System 1 + 2 verifier matching provenance.py:552-667 (0 disk writes!)."""
        if parsed_op.segmenter_version != SEGMENTER_VERSION or parsed_op.source_native_events_bytes <= 0:
            return False
        if not candidate_native_bytes:
            return False
        # Lock (source_log_ref_id, source_journal_input_id): via read-only HostSourceRegistry binding when control_root
        # is provided (WITHOUT opening entry["native_events_path"] so relocated/copied prof_b_dir trees pass!),
        # else via deterministic sidecar_v3.py:543-544 IDs!
        if ctrl_root_path is not None:
            if not ctrl_root_path.is_dir():
                return False
            try:
                _reg_path, binding = HostSourceRegistry(ctrl_root_path).resolve_source_binding(
                    source_log_ref_id=parsed_op.source_log_ref_id,
                    source_thread_id=parsed_op.source_thread_id,
                    source_journal_input_id=parsed_op.source_journal_input_id,
                )
            except Exception:
                return False
            if (
                binding.get("source_event_turn_id") != parsed_op.source_event_turn_id
                or binding.get("source_event_item_id") != parsed_op.source_event_item_id
                or binding.get("source_native_events_bytes") != parsed_op.source_native_events_bytes
                or binding.get("source_native_events_sha256") != parsed_op.source_native_events_sha256
            ):
                return False
        else:
            id_seed = f"{parsed_op.source_thread_id}:{parsed_op.source_event_turn_id}:{parsed_op.source_event_item_id}".encode("utf-8")
            exp_ref_id = f"native_{_sha256_hex(id_seed)[:24]}"
            exp_inp_id = f"input_{_sha256_hex(id_seed)[:24]}"
            if parsed_op.source_log_ref_id != exp_ref_id or parsed_op.source_journal_input_id != exp_inp_id:
                return False

        for full_bytes in candidate_native_bytes:
            if len(full_bytes) < parsed_op.source_native_events_bytes:
                continue
            prefix = full_bytes[: parsed_op.source_native_events_bytes]
            if _sha256_hex(prefix) != parsed_op.source_native_events_sha256:
                continue
            l_start = parsed_op.source_event_line_byte_start
            l_end = parsed_op.source_event_line_byte_end
            if not (0 <= l_start < l_end <= parsed_op.source_native_events_bytes):
                continue
            if l_start > 0 and prefix[l_start - 1 : l_start] != b"\n":
                continue
            line_bytes = prefix[l_start:l_end]
            stripped_eol = (
                line_bytes[:-2]
                if line_bytes.endswith(b"\r\n")
                else (line_bytes[:-1] if line_bytes.endswith(b"\n") else line_bytes)
            )
            if b"\n" in stripped_eol or b"\r" in stripped_eol:
                continue
            if l_end < parsed_op.source_native_events_bytes and not line_bytes.endswith(b"\n") and prefix[l_end : l_end + 1] not in (b"\n", b"\r"):
                continue
            if _sha256_hex(line_bytes) != parsed_op.source_event_line_sha256:
                continue
            try:
                row = _strict_parse_native_jsonl_line(line_bytes)
                msg = row.get("message")
                if not isinstance(msg, dict) or msg.get("method") != "item/completed":
                    continue
                params = msg.get("params")
                if (
                    not isinstance(params, dict)
                    or params.get("threadId") != parsed_op.source_thread_id
                    or params.get("turnId") != parsed_op.source_event_turn_id
                ):
                    continue
                item = params.get("item")
                if not isinstance(item, dict) or item.get("type") != "userMessage" or item.get("id") != parsed_op.source_event_item_id:
                    continue
                content = item.get("content")
                if not isinstance(content, list) or compute_content_part_map_sha256(content) != parsed_op.content_part_map_sha256:
                    continue
                if not (0 <= parsed_op.content_part_index < len(content)):
                    continue
                part = content[parsed_op.content_part_index]
                if not isinstance(part, dict) or part.get("type") not in ("text", "input_text") or not isinstance(part.get("text"), str):
                    continue
                raw_input_bytes = part["text"].encode("utf-8", errors="strict")
                if len(raw_input_bytes) != parsed_op.raw_input_byte_length or _sha256_hex(raw_input_bytes) != parsed_op.raw_input_sha256:
                    continue
                if not (0 <= parsed_op.raw_byte_start < parsed_op.raw_byte_end <= parsed_op.raw_input_byte_length):
                    continue
                seg_bytes = raw_input_bytes[parsed_op.raw_byte_start : parsed_op.raw_byte_end]
                seg_text = seg_bytes.decode("utf-8", errors="strict")
                if _has_lone_surrogate(seg_text) or _sha256_hex(seg_bytes) != parsed_op.seg_sha256:
                    continue
                cat_v = segment_raw_input(raw_input_bytes)
                if cat_v.segment_catalog_sha256 != parsed_op.segment_catalog_sha256:
                    continue
                seg_v = cat_v.get(parsed_op.seg_id)
                if (
                    seg_v is None
                    or seg_v.paragraph_id != parsed_op.paragraph_id
                    or seg_v.raw_byte_start != parsed_op.raw_byte_start
                    or seg_v.raw_byte_end != parsed_op.raw_byte_end
                    or seg_v.seg_sha256 != parsed_op.seg_sha256
                    or seg_v.segment_kind != parsed_op.segment_kind
                    or seg_v.structural_parent_id != parsed_op.structural_parent_id
                    or seg_v.boundary_confidence != parsed_op.boundary_confidence
                    or seg_v.contains_unresolved_structure != parsed_op.contains_unresolved_structure
                ):
                    continue
                return True
            except Exception:
                continue
        return False

    if not expected_tip_path.is_file():
        v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:missing_committed_state_tip")
    else:
        try:
            tip_raw = expected_tip_path.read_bytes()
            tip_data = json.loads(tip_raw.decode("utf-8", errors="strict"))
            tip_arm = tip_data.get("m5_arm") if isinstance(tip_data, Mapping) else "__INVALID__"
            tip_wm = tip_data.get("working_memory_mode") if isinstance(tip_data, Mapping) else None
            tip_j_events = tip_data.get("journal_events") if isinstance(tip_data, Mapping) else None
            tip_cseq = tip_data.get("commit_seq") if isinstance(tip_data, Mapping) else None
            tip_tseq = tip_data.get("turn_seq") if isinstance(tip_data, Mapping) else None
            tip_act_tid = tip_data.get("active_turn_id") if isinstance(tip_data, Mapping) else "__INVALID__"
            tip_ok = (
                isinstance(tip_data, Mapping)
                and set(tip_data.keys()) == _CLOSED_COMMITTED_TIP_KEYS
                and tip_data.get("schema") == COMMITTED_TIP_SCHEMA
                and type(tip_data.get("protocol_version")) is int
                and tip_data["protocol_version"] == PROTOCOL_VERSION
                and isinstance(tip_data.get("thread_id"), str)
                and bool(tip_data["thread_id"].strip())
                and tip_arm in ALLOWED_M5_ARMS
                and tip_wm in ALLOWED_WORKING_MEMORY_MODES
                and (tip_arm not in ("B_ON", "B_OFF") or tip_wm == "off")
                and (tip_arm != "B_OFF" or not bool(tip_data.get("consumed_ticket_ids")))
                and type(tip_cseq) is int
                and tip_cseq >= 0
                and type(tip_tseq) is int
                and tip_tseq >= 0
                and type(tip_data.get("artifact_scope_open")) is bool
                and (tip_act_tid is None or (isinstance(tip_act_tid, str) and bool(tip_act_tid.strip())))
                and isinstance(tip_data.get("objects"), Mapping)
                and isinstance(tip_data.get("pending_requests"), Mapping)
                and isinstance(tip_data.get("local_auth_ledger"), Mapping)
                and isinstance(tip_data.get("mint_idempotency_index"), Mapping)
                and isinstance(tip_data.get("consumed_ticket_ids"), Mapping)
                and isinstance(tip_data.get("idempotency_index"), Mapping)
                and isinstance(tip_data.get("dispatch_registry"), Mapping)
                and isinstance(tip_j_events, list)
                and _is_hex64(tip_data.get("tip_sha256"))
                and tip_data["tip_sha256"] == compute_tip_sha256(tip_data)
            )
            if not tip_ok:
                v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:invalid_committed_state_tip_schema_or_sha")
            else:
                prof_b_thread_id = tip_data["thread_id"].strip()
                prof_b_m5_arm = tip_arm if isinstance(tip_arm, str) else None
                objs = tip_data["objects"]
                preqs = tip_data["pending_requests"]
                consumed_map = tip_data["consumed_ticket_ids"]
                local_ledger = tip_data["local_auth_ledger"]
                idem_index = tip_data["idempotency_index"]
                dreg_map = tip_data["dispatch_registry"]
                prof_b_has_confirmed_anchors = any(
                    isinstance(o, Mapping)
                    and o.get("projection_eligibility") == "confirmed_authoritative"
                    and o.get("state") in ("AUTHORIZED_SESSION", "AUTHORIZED_CROSS_SESSION")
                    for o in objs.values()
                )
                # P0-R9-REM-1 + P0-R9-3RD-2/3 + P0-R10-2 + P0-R10-REM-1 + P1-R10-REM-2: Validate every object & pending_request cryptographically
                def _origin_proof_valid(
                    holder_m: Mapping[str, Any],
                    *,
                    require_non_none: bool,
                    check_seg_sha: bool,
                    expected_source_thread_id: str | None = None,
                    expected_turn_id: str | None = None,
                    expected_raw_input_sha256: str | None = None,
                    expected_catalog_sha256: str | None = None,
                    expected_seg_id: str | None = None,
                    allow_none_op_with_sp: bool = False,
                    expected_none_op_sp: Any = None,
                    verify_local_native_26: bool = False,
                    candidate_native_bytes: Sequence[bytes] | None = None,
                ) -> bool:
                    op_v = holder_m.get("origin_proof")
                    sp_v = holder_m.get("source_provenance_sha256")
                    if op_v is None:
                        if require_non_none:
                            return False
                        if allow_none_op_with_sp:
                            return sp_v == expected_none_op_sp and (sp_v is None or _is_hex64(sp_v))
                        return sp_v is None
                    if not isinstance(op_v, Mapping) or not _is_hex64(sp_v):
                        return False
                    try:
                        parsed_op = SegmentOriginProof.from_dict(op_v)
                    except Exception:
                        return False
                    if parsed_op.proof_digest_sha256() != sp_v:
                        return False
                    if check_seg_sha and parsed_op.seg_sha256 != holder_m.get("content_sha256"):
                        return False
                    if expected_source_thread_id is not None and parsed_op.source_thread_id != expected_source_thread_id:
                        return False
                    if expected_turn_id is not None and parsed_op.source_event_turn_id != expected_turn_id:
                        return False
                    if expected_raw_input_sha256 is not None and parsed_op.raw_input_sha256 != expected_raw_input_sha256:
                        return False
                    if expected_catalog_sha256 is not None and parsed_op.segment_catalog_sha256 != expected_catalog_sha256:
                        return False
                    if expected_seg_id is not None and parsed_op.seg_id != expected_seg_id:
                        return False
                    if verify_local_native_26 and parsed_op.source_thread_id == prof_b_thread_id:
                        cand_nb = candidate_native_bytes if candidate_native_bytes is not None else all_disk_native_bytes
                        if not _verify_local_origin_proof_26_fields(parsed_op, cand_nb, ctrl_root_path=ctrl_root_global):
                            return False
                    return True

                state_map_ok = True
                for oid, obj in objs.items():
                    if (
                        not isinstance(oid, str)
                        or not oid.strip()
                        or not isinstance(obj, Mapping)
                        or obj.get("object_id") != oid
                        or obj.get("object_type") not in ("head", "constraint", "shelf")
                        or type(obj.get("protocol_version")) is not int
                        or obj["protocol_version"] != PROTOCOL_VERSION
                        or not isinstance(obj.get("text"), str)
                        or not obj["text"]
                        or not _is_hex64(obj.get("content_sha256"))
                        or obj["content_sha256"] != _sha256_hex(obj["text"].encode("utf-8"))
                        or not _is_hex64(obj.get("version_sha256"))
                        or obj["version_sha256"] != compute_object_version_sha256(obj)
                        or type(obj.get("created_commit_seq")) is not int
                        or obj["created_commit_seq"] < 1
                        or obj["created_commit_seq"] > tip_cseq
                        or type(obj.get("updated_commit_seq")) is not int
                        or obj["updated_commit_seq"] < obj["created_commit_seq"]
                        or obj["updated_commit_seq"] > tip_cseq
                    ):
                        state_map_ok = False
                        break
                    # P0-R10-2 Part A + P0-R10-REM-1 + P1-R10-REM-2: UNCONFIRMED_LOCAL / unbacked / promote_session objects
                    # CANNOT self-exempt via operator_canonical_label AND unconditionally require non-None 26-field origin_proof;
                    # legitimate operator_direct head_shelve & pin_direct/constraint_replace/head_supersede follow auth_commit.py!
                    obj_aid = obj.get("auth_id")
                    obj_op_lbl = obj.get("operator_canonical_label")
                    obj_state = obj.get("state")
                    is_cross_backed = (
                        isinstance(obj_aid, str)
                        and obj_aid in consumed_map
                        and isinstance(consumed_map[obj_aid], Mapping)
                        and consumed_map[obj_aid].get("imported_object_id") == oid
                    )
                    is_local_backed = (
                        isinstance(obj_aid, str)
                        and obj_aid in local_ledger
                        and isinstance(local_ledger[obj_aid], Mapping)
                        and isinstance(local_ledger[obj_aid].get("receipt"), Mapping)
                        and isinstance(local_ledger[obj_aid].get("ticket"), Mapping)
                        and oid in (local_ledger[obj_aid]["receipt"].get("affected_object_ids") or [])
                    )
                    req_non_none_o = obj.get("op") == "promote_cross_session"
                    allow_none_op_sp = False
                    exp_none_op_sp: Any = None
                    exp_op_tid: str | None = (
                        str(obj["source_thread_id"])
                        if (obj.get("op") == "promote_cross_session" and isinstance(obj.get("source_thread_id"), str))
                        else prof_b_thread_id
                    )
                    verify_local_26_o = False
                    if obj_state == "UNCONFIRMED_LOCAL" or (not is_cross_backed and not is_local_backed):
                        if obj_aid is not None or obj_op_lbl is not None:
                            state_map_ok = False
                            break
                        chk_seg_sha_o = True
                        req_non_none_o = True
                        verify_local_26_o = True
                    elif is_local_backed:
                        l_tkt_o = local_ledger[obj_aid]["ticket"]
                        l_op_o = l_tkt_o.get("authorized_op")
                        l_orig_o = l_tkt_o.get("origin")
                        if l_op_o == "promote_session":
                            if obj_op_lbl is not None:
                                state_map_ok = False
                                break
                            chk_seg_sha_o = True
                            req_non_none_o = True
                            verify_local_26_o = True
                        else:
                            if obj.get("op") == l_op_o and obj_op_lbl != l_tkt_o.get("operator_canonical_label"):
                                state_map_ok = False
                                break
                            if obj_op_lbl is not None and (
                                not isinstance(obj_op_lbl, str) or not obj_op_lbl or obj.get("text") != obj_op_lbl
                            ):
                                state_map_ok = False
                                break
                            chk_seg_sha_o = obj_op_lbl is None
                            # P1-R10-REM-2 (3C): operator_direct pin_direct/constraint_replace/head_supersede may persist
                            # origin_proof=None with source_provenance_sha256 == ticket["source_provenance_sha256"]!
                            if (
                                l_orig_o == "operator_direct"
                                and l_op_o in ("pin_direct", "constraint_replace", "head_supersede")
                                and obj.get("op") == l_op_o
                                and obj.get("origin_proof") is None
                            ):
                                allow_none_op_sp = True
                                exp_none_op_sp = l_tkt_o.get("source_provenance_sha256")
                            # P1-R10-REM-2 (3A): operator_direct head_shelve copies target head's origin_proof
                            # (which carries Session A's source_thread_id when shelving an imported cross-session head!).
                            if (
                                l_op_o == "head_shelve"
                                and l_orig_o == "operator_direct"
                                and obj.get("op") == "head_shelve"
                                and isinstance(obj.get("shelved_from_object_id"), str)
                            ):
                                src_h = objs.get(obj["shelved_from_object_id"])
                                exp_sh_sp = (
                                    src_h.get("source_provenance_sha256") or l_tkt_o.get("source_provenance_sha256")
                                    if isinstance(src_h, Mapping)
                                    else None
                                )
                                if (
                                    not isinstance(src_h, Mapping)
                                    or obj["shelved_from_object_id"] != l_tkt_o.get("target_object_id")
                                    or src_h.get("object_type") != "head"
                                    or obj.get("origin_proof") != src_h.get("origin_proof")
                                    or obj.get("source_provenance_sha256") != exp_sh_sp
                                ):
                                    state_map_ok = False
                                    break
                                exp_op_tid = (
                                    str(src_h["source_thread_id"])
                                    if src_h.get("op") == "promote_cross_session" and isinstance(src_h.get("source_thread_id"), str)
                                    else prof_b_thread_id
                                )
                                chk_seg_sha_o = (obj_op_lbl is None) and (src_h.get("operator_canonical_label") is None)
                                if src_h.get("origin_proof") is None:
                                    allow_none_op_sp = True
                                    exp_none_op_sp = exp_sh_sp
                            if exp_op_tid == prof_b_thread_id:
                                verify_local_26_o = True
                    else:
                        if obj_op_lbl is not None and (
                            not isinstance(obj_op_lbl, str) or not obj_op_lbl or obj.get("text") != obj_op_lbl
                        ):
                            state_map_ok = False
                            break
                        chk_seg_sha_o = obj_op_lbl is None
                    if obj.get("op") == "promote_cross_session" and exp_op_tid == prof_b_thread_id:
                        state_map_ok = False
                        break
                    if not _origin_proof_valid(
                        obj,
                        require_non_none=req_non_none_o,
                        check_seg_sha=chk_seg_sha_o,
                        expected_source_thread_id=exp_op_tid,
                        allow_none_op_with_sp=allow_none_op_sp,
                        expected_none_op_sp=exp_none_op_sp,
                        verify_local_native_26=verify_local_26_o,
                    ):
                        state_map_ok = False
                        break
                _PREQ_OPS_NEED_SOURCE_SEG: frozenset[str] = frozenset(
                    {"head_supersede", "constraint_replace", "head_shelve"}
                )
                _PREQ_OPS_NO_SOURCE_SEG: frozenset[str] = frozenset({"constraint_revoke", "shelf_reopen"})
                _PREQ_OP_TARGET_TYPE: dict[str, str] = {
                    "head_supersede": "head",
                    "head_shelve": "head",
                    "constraint_replace": "constraint",
                    "constraint_revoke": "constraint",
                    "shelf_reopen": "shelf",
                }
                if state_map_ok:
                    for preq_id, preq in preqs.items():
                        p_op = preq.get("authorized_op") if isinstance(preq, Mapping) else None
                        p_src = preq.get("source_seg") if isinstance(preq, Mapping) else None
                        p_trg = preq.get("trigger_seg") if isinstance(preq, Mapping) else None
                        exp_tgt_type = _PREQ_OP_TARGET_TYPE.get(p_op) if isinstance(p_op, str) else None
                        tgt_oid_p = preq.get("target_object_id") if isinstance(preq, Mapping) else None
                        tgt_obj_p = objs.get(tgt_oid_p) if isinstance(tgt_oid_p, str) else None
                        if (
                            not isinstance(preq_id, str)
                            or not preq_id.strip()
                            or not isinstance(preq, Mapping)
                            or preq.get("pending_request_id") != preq_id
                            or type(preq.get("protocol_version")) is not int
                            or preq["protocol_version"] != PROTOCOL_VERSION
                            or preq.get("state") not in ("PENDING_CHANGE_REQUEST", "APPROVED")
                            or type(preq.get("created_commit_seq")) is not int
                            or preq["created_commit_seq"] < 1
                            or preq["created_commit_seq"] > tip_cseq
                            or exp_tgt_type is None
                            or not isinstance(tgt_obj_p, Mapping)
                            or preq.get("target_object_type") != exp_tgt_type
                            or tgt_obj_p.get("object_type") != exp_tgt_type
                            or not _is_hex64(preq.get("target_version_sha256"))
                            or not isinstance(preq.get("turn_id"), str)
                            or not preq["turn_id"].strip()
                            or not _is_hex64(preq.get("raw_input_sha256"))
                            or not _is_hex64(preq.get("segment_catalog_sha256"))
                            or not _is_hex64(preq.get("proposal_sha256"))
                            or not isinstance(p_trg, Mapping)
                            or (p_op in _PREQ_OPS_NEED_SOURCE_SEG and not isinstance(p_src, Mapping))
                            or (p_op in _PREQ_OPS_NO_SOURCE_SEG and p_src is not None)
                        ):
                            state_map_ok = False
                            break
                        # P0-R10-2 Part B: Enforce target_version_sha256 binding against target object's actual version at created_commit_seq!
                        p_tver = str(preq["target_version_sha256"])
                        if int(tgt_obj_p["updated_commit_seq"]) <= int(preq["created_commit_seq"]):
                            if p_tver != tgt_obj_p["version_sha256"]:
                                state_map_ok = False
                                break
                        else:
                            if preq.get("state") == "APPROVED":
                                app_aid = preq.get("approved_by_auth_id")
                                app_cseq = preq.get("approved_commit_seq")
                                l_app = local_ledger.get(app_aid) if isinstance(app_aid, str) else None
                                l_app_tkt = l_app.get("ticket") if isinstance(l_app, Mapping) else None
                                if (
                                    not isinstance(l_app, Mapping)
                                    or not isinstance(l_app_tkt, Mapping)
                                    or type(app_cseq) is not int
                                    or app_cseq <= int(preq["created_commit_seq"])
                                    or l_app.get("commit_seq") != app_cseq
                                    or l_app_tkt.get("pending_request_id") != preq_id
                                    or l_app_tkt.get("target_object_id") != tgt_oid_p
                                    or l_app_tkt.get("target_version_sha256") != p_tver
                                ):
                                    state_map_ok = False
                                    break
                            else:
                                hist_ver_ok = any(
                                    isinstance(l_e, Mapping)
                                    and isinstance(l_e.get("ticket"), Mapping)
                                    and type(l_e.get("commit_seq")) is int
                                    and int(l_e["commit_seq"]) > int(preq["created_commit_seq"])
                                    and l_e["ticket"].get("target_object_id") == tgt_oid_p
                                    and l_e["ticket"].get("target_version_sha256") == p_tver
                                    for l_e in local_ledger.values()
                                )
                                if not hist_ver_ok:
                                    state_map_ok = False
                                    break
                        for seg_v in (p_trg, p_src):
                            if seg_v is not None and (
                                not isinstance(seg_v, Mapping)
                                or not isinstance(seg_v.get("seg_id"), str)
                                or not seg_v["seg_id"].startswith("U")
                                or not isinstance(seg_v.get("text"), str)
                                or not seg_v["text"]
                                or not _is_hex64(seg_v.get("content_sha256"))
                                or seg_v["content_sha256"] != _sha256_hex(seg_v["text"].encode("utf-8"))
                                or not _origin_proof_valid(
                                    seg_v,
                                    require_non_none=True,
                                    check_seg_sha=True,
                                    expected_source_thread_id=prof_b_thread_id,
                                    expected_turn_id=str(preq["turn_id"]),
                                    expected_raw_input_sha256=str(preq["raw_input_sha256"]),
                                    expected_catalog_sha256=str(preq["segment_catalog_sha256"]),
                                    expected_seg_id=str(seg_v["seg_id"]),
                                    verify_local_native_26=True,
                                )
                            ):
                                state_map_ok = False
                                break
                        if not state_map_ok:
                            break
                if not state_map_ok:
                    v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:corrupt_tip_objects_or_pending_requests")

                # P0-R9-REM-2: Closed 9-event journal_events schema + monotonic 1..commit_seq contiguity!
                jevs_ok = True
                if (tip_cseq == 0) != (len(tip_j_events) == 0):
                    jevs_ok = False
                seen_ev_cseqs: set[int] = set()
                prev_ev_cseq = 0
                prev_ev_kind: str | None = None
                import_evs_by_auth: dict[str, Mapping[str, Any]] = {}
                ctrl_evs_by_auth: dict[str, Mapping[str, Any]] = {}
                started_dkeys: dict[str, list[int]] = {}
                terminal_dkeys: dict[str, list[Mapping[str, Any]]] = {}
                if jevs_ok:
                    for ev in tip_j_events:
                        if not isinstance(ev, Mapping):
                            jevs_ok = False
                            break
                        ev_name = ev.get("event")
                        exp_keys = _CLOSED_JOURNAL_EVENT_KEYS.get(ev_name) if isinstance(ev_name, str) else None
                        ev_cseq = ev.get("commit_seq")
                        if (
                            exp_keys is None
                            or set(ev.keys()) != exp_keys
                            or type(ev.get("protocol_version")) is not int
                            or ev["protocol_version"] != PROTOCOL_VERSION
                            or type(ev_cseq) is not int
                            or ev_cseq < 1
                            or ev_cseq > tip_cseq
                            or ev_cseq < prev_ev_cseq
                        ):
                            jevs_ok = False
                            break
                        if ev_cseq == prev_ev_cseq and not (
                            ev_name == "CROSS_SESSION_IMPORT_COMMITTED" and prev_ev_kind == "CROSS_SESSION_IMPORT_COMMITTED"
                        ):
                            jevs_ok = False
                            break
                        if ev_name == "M5_ARM_BOUND":
                            if ev.get("m5_arm") not in ALLOWED_M5_ARMS:
                                jevs_ok = False
                                break
                        elif ev_name == "TURN_ADVANCED":
                            if (
                                not isinstance(ev.get("active_turn_id"), str)
                                or not ev["active_turn_id"].strip()
                                or type(ev.get("turn_seq")) is not int
                                or ev["turn_seq"] < 1
                                or not isinstance(ev.get("expired_turn_object_ids"), list)
                            ):
                                jevs_ok = False
                                break
                        elif ev_name == "ARTIFACT_SCOPE_CLOSED":
                            if not isinstance(ev.get("withdrawn_artifact_object_ids"), list):
                                jevs_ok = False
                                break
                        elif ev_name == "WORKING_MEMORY_MODE_UPDATED":
                            if ev.get("mode") not in ALLOWED_WORKING_MEMORY_MODES:
                                jevs_ok = False
                                break
                        elif ev_name == "SIDECAR_DISPATCH_STARTED":
                            dk_ev = ev.get("dispatch_key")
                            if not isinstance(dk_ev, str) or not dk_ev.strip():
                                jevs_ok = False
                                break
                            started_dkeys.setdefault(dk_ev, []).append(ev_cseq)
                        elif ev_name == "SIDECAR_PROPOSAL_REJECTED":
                            dk_ev = ev.get("dispatch_key")
                            ec_ev = ev.get("error_code")
                            if not isinstance(dk_ev, str) or not dk_ev.strip() or not isinstance(ec_ev, str) or not ec_ev.strip():
                                jevs_ok = False
                                break
                            terminal_dkeys.setdefault(dk_ev, []).append(ev)
                        elif ev_name == "SIDECAR_PROPOSAL_COMMITTED":
                            dk_ev = ev.get("dispatch_key")
                            c_oids = ev.get("created_object_ids")
                            c_rids = ev.get("created_request_ids")
                            if (
                                not isinstance(dk_ev, str)
                                or not dk_ev.strip()
                                or not _is_hex64(ev.get("proposal_sha256"))
                                or not isinstance(c_oids, list)
                                or not all(isinstance(x, str) and bool(x.strip()) and x in objs for x in c_oids)
                                or not isinstance(c_rids, list)
                                or not all(isinstance(x, str) and bool(x.strip()) and x in preqs for x in c_rids)
                            ):
                                jevs_ok = False
                                break
                            terminal_dkeys.setdefault(dk_ev, []).append(ev)
                        elif ev_name == "CONTROL_AUTH_COMMITTED":
                            aid_ev = ev.get("auth_id")
                            aop_ev = ev.get("authorized_op")
                            aff_ev = ev.get("affected_object_ids")
                            if (
                                not isinstance(aid_ev, str)
                                or not aid_ev.strip()
                                or aid_ev in ctrl_evs_by_auth
                                or not isinstance(aop_ev, str)
                                or not aop_ev.strip()
                                or not isinstance(aff_ev, list)
                                or not all(isinstance(x, str) and bool(x.strip()) and x in objs for x in aff_ev)
                            ):
                                jevs_ok = False
                                break
                            ctrl_evs_by_auth[aid_ev] = ev
                        elif ev_name == "CROSS_SESSION_IMPORT_COMMITTED":
                            aid_ev = ev.get("auth_id")
                            oid_ev = ev.get("object_id")
                            stid_ev = ev.get("source_thread_id")
                            btid_ev = ev.get("bound_target_thread_id")
                            if (
                                not isinstance(aid_ev, str)
                                or not aid_ev.strip()
                                or aid_ev in import_evs_by_auth
                                or not isinstance(oid_ev, str)
                                or not oid_ev.strip()
                                or not isinstance(stid_ev, str)
                                or not stid_ev.strip()
                                or btid_ev != prof_b_thread_id
                            ):
                                jevs_ok = False
                                break
                            import_evs_by_auth[aid_ev] = ev
                        seen_ev_cseqs.add(ev_cseq)
                        prev_ev_cseq = ev_cseq
                        prev_ev_kind = str(ev_name)
                if jevs_ok and seen_ev_cseqs != set(range(1, tip_cseq + 1)):
                    jevs_ok = False
                if not jevs_ok:
                    v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:invalid_tip_journal_events_schema_or_contiguity")

                # P0-R9-REM-1/2: Cross-bind consumed_ticket_ids, objects, local_auth_ledger, dispatch_registry, & bundle items!
                cross_ok = True
                if set(consumed_map.keys()) != set(import_evs_by_auth.keys()):
                    cross_ok = False
                if cross_ok:
                    for aid_c, c_ent in consumed_map.items():
                        imp_ev = import_evs_by_auth.get(aid_c)
                        imp_oid = c_ent.get("imported_object_id") if isinstance(c_ent, Mapping) else None
                        imp_obj = objs.get(imp_oid) if isinstance(imp_oid, str) else None
                        idem_k = c_ent.get("idempotency_key") if isinstance(c_ent, Mapping) else None
                        idem_ent = idem_index.get(idem_k) if isinstance(idem_k, str) else None
                        if (
                            not isinstance(c_ent, Mapping)
                            or imp_ev is None
                            or not isinstance(imp_obj, Mapping)
                            or c_ent.get("bound_target_thread_id") != prof_b_thread_id
                            or imp_obj.get("op") != "promote_cross_session"
                            or imp_obj.get("state") not in ("AUTHORIZED_CROSS_SESSION", "WITHDRAWN_OR_EXPIRED")
                            or imp_obj.get("auth_id") != aid_c
                            or imp_obj.get("bound_target_thread_id") != prof_b_thread_id
                            or not _is_hex64(imp_obj.get("export_intent_digest_sha256"))
                            or imp_ev["object_id"] != imp_oid
                            or imp_ev["source_thread_id"] != imp_obj.get("source_thread_id")
                            or imp_ev["commit_seq"] != c_ent.get("commit_seq")
                            or imp_ev["commit_seq"] != imp_obj.get("created_commit_seq")
                            or not isinstance(idem_ent, Mapping)
                            or idem_ent.get("auth_id") != aid_c
                            or idem_ent.get("commit_seq") != c_ent.get("commit_seq")
                        ):
                            cross_ok = False
                            break
                        exp_cdig = compute_consumption_digest(str(imp_obj["export_intent_digest_sha256"]), prof_b_thread_id)
                        if (
                            c_ent.get("consumption_digest_sha256") != exp_cdig
                            or imp_obj.get("consumption_digest_sha256") != exp_cdig
                            or idem_ent.get("consumption_digest_sha256") != exp_cdig
                        ):
                            cross_ok = False
                            break
                if cross_ok:
                    for _oid_chk, _obj_chk in objs.items():
                        if isinstance(_obj_chk, Mapping) and (
                            _obj_chk.get("op") == "promote_cross_session"
                            or _obj_chk.get("state") == "AUTHORIZED_CROSS_SESSION"
                        ):
                            if _obj_chk.get("auth_id") not in consumed_map:
                                cross_ok = False
                                break
                if cross_ok:
                    # P0-R9-3RD-1: Cross-bind local_auth_ledger <-> CONTROL_AUTH_COMMITTED <-> mint_idempotency_index & idempotency_index!
                    mint_idx = tip_data["mint_idempotency_index"]
                    if set(local_ledger.keys()) != set(ctrl_evs_by_auth.keys()):
                        cross_ok = False
                    else:
                        expected_mint_keys: set[str] = set()
                        for aid_l, l_ent in local_ledger.items():
                            c_ev = ctrl_evs_by_auth.get(aid_l)
                            l_rec = l_ent.get("receipt") if isinstance(l_ent, Mapping) else None
                            l_tkt = l_ent.get("ticket") if isinstance(l_ent, Mapping) else None
                            l_mkey = l_tkt.get("mint_idempotency_key") if isinstance(l_tkt, Mapping) else None
                            l_edig = l_tkt.get("export_intent_digest_sha256") if isinstance(l_tkt, Mapping) else None
                            l_idem_ent = idem_index.get(l_mkey) if isinstance(l_mkey, str) else None
                            if (
                                not isinstance(l_ent, Mapping)
                                or c_ev is None
                                or not isinstance(l_rec, Mapping)
                                or not isinstance(l_tkt, Mapping)
                                or l_tkt.get("schema") != TICKET_SCHEMA
                                or l_tkt.get("auth_id") != aid_l
                                or l_tkt.get("authorized_op") != c_ev["authorized_op"]
                                or l_tkt.get("source_thread_id") != prof_b_thread_id
                                or not isinstance(l_mkey, str)
                                or not l_mkey.strip()
                                or derive_auth_id(l_mkey) != aid_l
                                or not _is_hex64(l_edig)
                                or mint_idx.get(l_mkey) != l_edig
                                or l_ent.get("status") != "CONSUMED"
                                or l_ent.get("bound_target_thread_id") != prof_b_thread_id
                                or l_rec.get("auth_id") != aid_l
                                or l_rec.get("export_intent_digest_sha256") != l_edig
                                or l_ent.get("commit_seq") != c_ev["commit_seq"]
                                or l_rec.get("commit_seq") != c_ev["commit_seq"]
                                or l_rec.get("authorized_op") != c_ev["authorized_op"]
                                or l_rec.get("affected_object_ids") != c_ev["affected_object_ids"]
                                or not isinstance(l_idem_ent, Mapping)
                                or l_idem_ent.get("auth_id") != aid_l
                                or l_idem_ent.get("commit_seq") != c_ev["commit_seq"]
                            ):
                                cross_ok = False
                                break
                            try:
                                if compute_export_intent_digest(l_tkt) != l_edig:
                                    cross_ok = False
                                    break
                            except Exception:
                                cross_ok = False
                                break
                            exp_l_cdig = compute_consumption_digest(str(l_edig), prof_b_thread_id)
                            if (
                                l_ent.get("consumption_digest_sha256") != exp_l_cdig
                                or l_rec.get("consumption_digest_sha256") != exp_l_cdig
                                or l_idem_ent.get("consumption_digest_sha256") != exp_l_cdig
                            ):
                                cross_ok = False
                                break
                            expected_mint_keys.add(l_mkey)
                        if cross_ok and set(mint_idx.keys()) != expected_mint_keys:
                            cross_ok = False
                if cross_ok:
                    # P0-R9-3RD-1 + P0-R10-1: UNCONDITIONAL Surface-1 verified_bundle_items <-> consumed_ticket_ids
                    # true 1-to-1 bijection (strict uniqueness, bidirectional set equality, persisted immutable identity parity,
                    # + optional read-only control_root ticket/claim verification)!
                    if verified_bundle_items is not None:
                        consumed_pairs = {
                            (str(aid_k), str(c_v.get("imported_object_id")))
                            for aid_k, c_v in consumed_map.items()
                            if isinstance(c_v, Mapping) and isinstance(c_v.get("imported_object_id"), str)
                        }
                        seen_b_aids: set[str] = set()
                        seen_b_oids: set[str] = set()
                        seen_b_svers: set[str] = set()
                        bundle_pairs: set[tuple[str, str]] = set()
                        ctrl_root_path: Path | None = Path(control_root) if control_root is not None else None
                        if ctrl_root_path is None or not ctrl_root_path.is_dir():
                            cross_ok = False
                        elif len(verified_bundle_items) != len(consumed_map) or len(consumed_pairs) != len(consumed_map):
                            cross_ok = False
                        else:
                            for b_item in verified_bundle_items:
                                b_aid = str(b_item["auth_ref"]["auth_id"])
                                b_oid = str(b_item["object_id"])
                                b_sver = str(b_item["source_version_sha256"])
                                b_edig = str(b_item["auth_ref"]["export_intent_digest_sha256"])
                                if b_aid in seen_b_aids or b_oid in seen_b_oids or b_sver in seen_b_svers:
                                    cross_ok = False
                                    break
                                seen_b_aids.add(b_aid)
                                seen_b_oids.add(b_oid)
                                seen_b_svers.add(b_sver)
                                bundle_pairs.add((b_aid, b_oid))
                                c_ent = consumed_map.get(b_aid)
                                imp_ev = import_evs_by_auth.get(b_aid)
                                imp_obj = objs.get(b_oid) if isinstance(c_ent, Mapping) else None
                                exp_cdig = compute_consumption_digest(b_edig, prof_b_thread_id)
                                if (
                                    not isinstance(c_ent, Mapping)
                                    or imp_ev is None
                                    or not isinstance(imp_obj, Mapping)
                                    or bundle_source_thread_id is None
                                    or c_ent.get("imported_object_id") != b_oid
                                    or c_ent.get("consumption_digest_sha256") != exp_cdig
                                    or imp_ev.get("source_thread_id") != bundle_source_thread_id
                                    or imp_obj.get("source_thread_id") != bundle_source_thread_id
                                    or imp_obj.get("object_type") != b_item["object_type"]
                                    or imp_obj.get("text") != b_item["text"]
                                    or imp_obj.get("content_sha256") != b_item["content_sha256"]
                                    or imp_obj.get("operator_canonical_label") != b_item["operator_canonical_label"]
                                    or imp_obj.get("origin_proof") != b_item["origin_proof"]
                                    or imp_obj.get("export_intent_digest_sha256") != b_edig
                                    or imp_obj.get("consumption_digest_sha256") != exp_cdig
                                    or b_sver == imp_obj.get("version_sha256")
                                ):
                                    cross_ok = False
                                    break
                                try:
                                    b_parsed_op = SegmentOriginProof.from_dict(b_item["origin_proof"])
                                except Exception:
                                    cross_ok = False
                                    break
                                if (
                                    b_parsed_op.source_thread_id != bundle_source_thread_id
                                    or b_parsed_op.proof_digest_sha256() != imp_obj.get("source_provenance_sha256")
                                ):
                                    cross_ok = False
                                    break
                                if ctrl_root_path is not None:
                                    # Strictly read-only ticket & claim verification under <control_root>/tickets/ (0 writes/locks!)
                                    t_path = ctrl_root_path / "tickets" / f"{b_aid}.ticket.json"
                                    cl_path = ctrl_root_path / "tickets" / f"{b_aid}.claim.json"
                                    if not t_path.is_file() or not cl_path.is_file():
                                        cross_ok = False
                                        break
                                    try:
                                        t_doc = json.loads(t_path.read_bytes().decode("utf-8", errors="strict"))
                                        cl_doc = json.loads(cl_path.read_bytes().decode("utf-8", errors="strict"))
                                        t_digest_ok = (
                                            isinstance(t_doc, Mapping)
                                            and compute_export_intent_digest(t_doc) == b_edig
                                        )
                                    except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError, AuthCommitError):
                                        cross_ok = False
                                        break
                                    t_csha_ok = (
                                        t_doc.get("target_content_sha256") == b_item["content_sha256"]
                                        if t_doc.get("operator_canonical_label") is None
                                        else t_doc.get("operator_label_sha256") == b_item["content_sha256"]
                                    )
                                    if (
                                        not t_digest_ok
                                        or not isinstance(cl_doc, Mapping)
                                        or t_doc.get("schema") != TICKET_SCHEMA
                                        or type(t_doc.get("protocol_version")) is not int
                                        or t_doc["protocol_version"] != PROTOCOL_VERSION
                                        or t_doc.get("auth_id") != b_aid
                                        or not isinstance(t_doc.get("mint_idempotency_key"), str)
                                        or derive_auth_id(t_doc["mint_idempotency_key"]) != b_aid
                                        or t_doc.get("authorized_op") != "promote_cross_session"
                                        or t_doc.get("target_object_type") != b_item["object_type"]
                                        or t_doc.get("target_object_id") != b_oid
                                        or t_doc.get("target_version_sha256") != b_sver
                                        or t_doc.get("source_thread_id") != bundle_source_thread_id
                                        or t_doc.get("operator_canonical_label") != b_item["operator_canonical_label"]
                                        or t_doc.get("source_provenance_sha256") != imp_obj.get("source_provenance_sha256")
                                        or not t_csha_ok
                                        or t_doc.get("export_intent_digest_sha256") != b_edig
                                        or cl_doc.get("schema") != CLAIM_SCHEMA
                                        or type(cl_doc.get("protocol_version")) is not int
                                        or cl_doc["protocol_version"] != PROTOCOL_VERSION
                                        or cl_doc.get("auth_id") != b_aid
                                        or cl_doc.get("status") != "CONSUMED"
                                        or cl_doc.get("bound_target_thread_id") != prof_b_thread_id
                                        or cl_doc.get("consumption_digest_sha256") != exp_cdig
                                        or cl_doc.get("idempotency_key") != c_ent.get("idempotency_key")
                                        or cl_doc.get("commit_seq") != c_ent.get("commit_seq")
                                    ):
                                        cross_ok = False
                                        break
                            if cross_ok and (bundle_pairs != consumed_pairs or seen_b_aids != set(consumed_map.keys())):
                                cross_ok = False
                if cross_ok:
                    # P0-R9-3RD-2/3: Closed creation universe for tip["objects"] & tip["pending_requests"]!
                    ev_obj_universe: set[str] = set()
                    ev_req_universe: set[str] = set()
                    for ev_u in tip_j_events:
                        ek_u = ev_u.get("event")
                        if ek_u == "CROSS_SESSION_IMPORT_COMMITTED":
                            ev_obj_universe.add(str(ev_u["object_id"]))
                        elif ek_u == "SIDECAR_PROPOSAL_COMMITTED":
                            ev_obj_universe.update(str(x) for x in ev_u["created_object_ids"])
                            ev_req_universe.update(str(x) for x in ev_u["created_request_ids"])
                        elif ek_u == "CONTROL_AUTH_COMMITTED":
                            ev_obj_universe.update(str(x) for x in ev_u["affected_object_ids"])
                    if set(objs.keys()) != ev_obj_universe or set(preqs.keys()) != ev_req_universe:
                        cross_ok = False
                if cross_ok:
                    # Every dispatch_registry entry must be closed (COMMITTED or REJECTED_NO_OP) & backed by STARTED + terminal event
                    for dk_r, d_ent in dreg_map.items():
                        d_st = d_ent.get("status") if isinstance(d_ent, Mapping) else None
                        d_it = d_ent.get("integrity_tuple") if isinstance(d_ent, Mapping) else None
                        d_rec = d_ent.get("receipt") if isinstance(d_ent, Mapping) else None
                        t_evs = terminal_dkeys.get(dk_r, [])
                        s_seqs = started_dkeys.get(dk_r, [])
                        if (
                            not isinstance(dk_r, str)
                            or not dk_r.strip()
                            or d_st not in ("COMMITTED", "REJECTED_NO_OP")
                            or not isinstance(d_it, Mapping)
                            or not _is_hex64(d_it.get("raw_input_sha256"))
                            or not _is_hex64(d_it.get("segment_catalog_sha256"))
                            or not _is_hex64(d_it.get("alias_snapshot_sha256"))
                            or d_it.get("protocol_version") != PROTOCOL_VERSION
                            or d_it.get("contract_sha256") != PROTOCOL_V3_CONTRACT_SHA256
                            or d_it.get("segmenter_version") != SEGMENTER_VERSION
                            or not isinstance(d_rec, Mapping)
                            or d_rec.get("dispatch_key") != dk_r
                            or len(s_seqs) != 1
                            or len(t_evs) != 1
                            or s_seqs[0] >= t_evs[0]["commit_seq"]
                            or d_rec.get("commit_seq") != t_evs[0]["commit_seq"]
                        ):
                            cross_ok = False
                            break
                        if d_st == "COMMITTED":
                            if (
                                t_evs[0]["event"] != "SIDECAR_PROPOSAL_COMMITTED"
                                or d_rec.get("proposal_sha256") != t_evs[0]["proposal_sha256"]
                                or d_rec.get("created_object_ids") != t_evs[0]["created_object_ids"]
                                or d_rec.get("created_request_ids") != t_evs[0]["created_request_ids"]
                            ):
                                cross_ok = False
                                break
                        else:
                            if (
                                t_evs[0]["event"] != "SIDECAR_PROPOSAL_REJECTED"
                                or d_rec.get("status") != "rejected"
                                or d_rec.get("error_code") != t_evs[0]["error_code"]
                                or d_rec.get("created_object_ids") != []
                                or d_rec.get("created_request_ids") != []
                            ):
                                cross_ok = False
                                break
                    if cross_ok and (set(started_dkeys.keys()) != set(dreg_map.keys()) or set(terminal_dkeys.keys()) != set(dreg_map.keys())):
                        cross_ok = False
                if not cross_ok:
                    v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:tip_state_map_or_bundle_cross_binding_mismatch")
                if state_map_ok and jevs_ok and cross_ok:
                    verified_tip_data = tip_data
        except (OSError, UnicodeDecodeError, ValueError, TypeError):
            v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:corrupt_committed_state_tip")

    if not expected_journal_path.is_file():
        v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:missing_goal_journal")
    else:
        try:
            j_text = expected_journal_path.read_bytes().decode("utf-8", errors="strict")
            j_raw_lines = j_text.splitlines()
            if not j_raw_lines or any(not ln.strip() for ln in j_raw_lines):
                v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:empty_or_blank_line_goal_journal")
            else:
                actual_j_rows: list[Mapping[str, Any]] = []
                j_parse_bad = False
                for j_ln in j_raw_lines:
                    j_row = json.loads(j_ln)
                    if not isinstance(j_row, Mapping):
                        j_parse_bad = True
                        break
                    actual_j_rows.append(j_row)
                if j_parse_bad:
                    v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:non_mapping_goal_journal_row")
                elif verified_tip_data is not None:
                    # Pure in-memory reconstruction matching ProfileCommitCoordinator._sync_derived_journal_locked (ZERO disk writes!)
                    expected_j_rows: list[dict[str, Any]] = []
                    prev_j_sha = ""

                    def _append_expected_j_row(kind: str, payload: Mapping[str, Any], seq: int) -> None:
                        nonlocal prev_j_sha
                        e_row: dict[str, Any] = {
                            "schema": JOURNAL_SCHEMA,
                            "seq": seq,
                            "previous_sha256": prev_j_sha,
                            "kind": kind,
                            "payload": dict(payload),
                        }
                        e_row["sha256"] = _journal_row_digest(e_row)
                        prev_j_sha = e_row["sha256"]
                        expected_j_rows.append(e_row)

                    _append_expected_j_row(
                        "INIT",
                        {
                            "protocol_version": PROTOCOL_VERSION,
                            "thread_id": verified_tip_data["thread_id"],
                            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
                            "segmenter_version": SEGMENTER_VERSION,
                        },
                        1,
                    )
                    for ev_idx, ev_item in enumerate(verified_tip_data["journal_events"], start=2):
                        _append_expected_j_row("EVENT", ev_item, ev_idx)

                    if len(actual_j_rows) != len(expected_j_rows):
                        v3_profile_storage_errors.append(
                            f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:derived_goal_journal_row_count_mismatch:got={len(actual_j_rows)},expected={len(expected_j_rows)}"
                        )
                    else:
                        j_mismatch_idx: int | None = None
                        for r_idx, (act_r, exp_r) in enumerate(zip(actual_j_rows, expected_j_rows)):
                            if (
                                act_r != exp_r
                                or json.dumps(act_r, ensure_ascii=False, sort_keys=True)
                                != json.dumps(exp_r, ensure_ascii=False, sort_keys=True)
                            ):
                                j_mismatch_idx = r_idx
                                break
                        if j_mismatch_idx is not None:
                            v3_profile_storage_errors.append(
                                f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:derived_goal_journal_row_mismatch:row={j_mismatch_idx}"
                            )
        except (OSError, UnicodeDecodeError, ValueError, TypeError):
            v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:corrupt_goal_journal")

    if pb_root.is_dir():
        profile_symlinks = [p for p in sorted(pb_root.rglob("*")) if p.is_symlink()]
        if profile_symlinks:
            v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:unexpected_symlink_in_profile")
        expected_lock_path = expected_v3_dir / "commit.lock"
        extra_locks_or_intents = [
            p
            for p in sorted(pb_root.rglob("*"))
            if p.name in ("commit.lock", "commit_intent.json") and p != expected_lock_path
        ]
        extra_tips = [p for p in sorted(pb_root.rglob("committed_state_tip.json")) if p != expected_tip_path]
        extra_journals = [
            p
            for p in sorted(pb_root.rglob("goal-journal.jsonl"))
            if p != expected_journal_path
            and not _is_legitimate_pilot_rehearsal_shadow_journal(pb_root, p, expected_thread_id=prof_b_thread_id)
        ]
        if extra_tips or extra_journals or extra_locks_or_intents:
            v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:unexpected_extra_v3_profile_files")

        # P0-R5-FIX1: Enforce closed directory contents on pilot.py/study.py shadow rehearsal subtrees
        # (`runs/turn-<id>/profile/` and `runs/turn-<id>/checkpoints/g<NNNN>/`) and reject `profile/` or
        # `checkpoints/` directories anywhere outside `runs/turn-<id>/`.
        for dpath in sorted(pb_root.rglob("*")):
            if dpath.is_symlink() or not dpath.is_dir():
                continue
            if dpath.name not in ("profile", "checkpoints"):
                continue
            parts_d = dpath.relative_to(pb_root).parts
            is_valid_turn_subdir = (
                len(parts_d) == 3
                and parts_d[0] == "runs"
                and bool(_PILOT_REHEARSAL_TURN_DIR_RE.fullmatch(parts_d[1]))
            )
            if not is_valid_turn_subdir:
                v3_profile_storage_errors.append("MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:unexpected_rehearsal_subdir")
                continue
            if dpath.name == "profile":
                prof_entries = list(sorted(dpath.iterdir()))
                has_prof_j = False
                prof_dir_ok = True
                for pe in prof_entries:
                    if pe.is_symlink() or not stat.S_ISREG(pe.lstat().st_mode) or pe.name not in _ALLOWED_PILOT_TURN_PROFILE_FILES:
                        prof_dir_ok = False
                    elif pe.name == "goal-journal.jsonl":
                        has_prof_j = True
                if not prof_dir_ok or not has_prof_j:
                    v3_profile_storage_errors.append(
                        "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:unexpected_rehearsal_profile_entries"
                    )
            else:
                ckpt_entries = list(sorted(dpath.iterdir()))
                ckpt_dir_ok = True
                for ge in ckpt_entries:
                    if ge.is_symlink() or not ge.is_dir() or not _PILOT_REHEARSAL_CHECKPOINT_GEN_RE.fullmatch(ge.name):
                        ckpt_dir_ok = False
                        continue
                    g_items = list(sorted(ge.iterdir()))
                    has_g_j = False
                    for gi in g_items:
                        if gi.is_symlink() or not stat.S_ISREG(gi.lstat().st_mode) or gi.name not in _ALLOWED_PILOT_CHECKPOINT_GEN_FILES:
                            ckpt_dir_ok = False
                        elif gi.name == "goal-journal.jsonl":
                            has_g_j = True
                    if not has_g_j:
                        ckpt_dir_ok = False
                if not ckpt_dir_ok:
                    v3_profile_storage_errors.append(
                        "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:unexpected_rehearsal_checkpoint_entries"
                    )

    for _v3_err in v3_profile_storage_errors:
        s2_violations.append({"error": _v3_err})

    # Collect raw disk (grouped by parent run_dir!) AND explicit proofs / HTTP audits BEFORE join validation
    # (P0-R5-2 + P0-R5-REM-1/2/3/5 + P0-R6-1: zero silent filtering, filename index N==attempt, per-run_dir cohesion, & 1-to-1 auxiliary cross-binding!).
    disk_raw_proofs: list[Mapping[str, Any]] = []
    disk_proofs_by_dir: dict[Path, list[Mapping[str, Any]]] = {}
    disk_proof_sha_by_did: dict[str, str] = {}
    disk_proof_dir_by_did: dict[str, Path] = {}
    disk_corrupt_proof_files: list[str] = []
    _PROOF_FILE_RE = re.compile(r"^projection-proof-([1-9]\d*)\.json$")
    if pb_root.is_dir():
        for pf in sorted(pb_root.rglob("projection-proof-*.json")):
            rel_pf = str(pf.relative_to(pb_root))
            m_pf = _PROOF_FILE_RE.match(pf.name)
            try:
                raw_pf_bytes = pf.read_bytes()
                p_loaded = json.loads(raw_pf_bytes.decode("utf-8", errors="strict"))
                if (
                    not isinstance(p_loaded, Mapping)
                    or not m_pf
                    or not _is_pos_int(p_loaded.get("attempt"))
                    or p_loaded.get("attempt") != int(m_pf.group(1))
                ):
                    disk_corrupt_proof_files.append(rel_pf)
                else:
                    disk_raw_proofs.append(p_loaded)
                    disk_proofs_by_dir.setdefault(pf.parent, []).append(p_loaded)
                    d_pf_raw = p_loaded.get("outbound_dispatch_id")
                    if isinstance(d_pf_raw, str) and d_pf_raw.strip():
                        d_pf_s = d_pf_raw.strip()
                        disk_proof_sha_by_did[d_pf_s] = _sha256_hex(raw_pf_bytes)
                        disk_proof_dir_by_did[d_pf_s] = pf.parent
            except (OSError, UnicodeDecodeError, ValueError):
                disk_corrupt_proof_files.append(rel_pf)

    disk_raw_audit_rows: list[Mapping[str, Any]] = []
    disk_audits_by_dir: dict[Path, list[Mapping[str, Any]]] = {}
    disk_corrupt_audit_files: list[str] = []
    if pb_root.is_dir():
        for af in sorted(pb_root.rglob("model-http-audit.jsonl")):
            rel_af = str(af.relative_to(pb_root))
            try:
                for ln in af.read_text(encoding="utf-8").splitlines():
                    if not ln.strip():
                        continue
                    row = json.loads(ln)
                    if not isinstance(row, Mapping):
                        disk_corrupt_audit_files.append(rel_af)
                    else:
                        disk_raw_audit_rows.append(row)
                        disk_audits_by_dir.setdefault(af.parent, []).append(row)
            except (OSError, ValueError):
                disk_corrupt_audit_files.append(rel_af)

    disk_completions_present_dirs: set[Path] = set()
    disk_completions_by_dir: dict[Path, list[Mapping[str, Any]]] = {}
    disk_telemetry_present_dirs: set[Path] = set()
    disk_telemetry_by_dir: dict[Path, list[Mapping[str, Any]]] = {}
    disk_actual_req_files_by_dir: dict[Path, dict[int, tuple[str, str, Path]]] = {}
    disk_streams_root_dirs: set[Path] = set()
    disk_stream_dirs_by_dir: dict[Path, dict[str, Path]] = {}
    disk_stream_captures_by_dir: dict[Path, dict[str, Mapping[str, Any]]] = {}
    disk_stream_sessions_by_dir: dict[Path, Mapping[str, Any]] = {}
    disk_sidecar_turns_by_dir: dict[Path, set[str]] = {}
    disk_corrupt_aux_by_dir: dict[Path, list[str]] = {}
    _ACTUAL_REQ_RE = re.compile(r"^actual-projected-request-([1-9]\d*)\.json$")
    _ALLOWED_STREAM_SUBDIR_FILES: frozenset[str] = frozenset(
        {"capture.json", "downstream.sse", "upstream.sse", "request.json", "forwarded_request.json"}
    )
    if pb_root.is_dir():
        for cf in sorted(pb_root.rglob("v3-dispatch-completions.jsonl")):
            disk_completions_present_dirs.add(cf.parent)
            rel_cf = str(cf.relative_to(pb_root))
            try:
                for ln in cf.read_text(encoding="utf-8").splitlines():
                    if not ln.strip():
                        continue
                    row = json.loads(ln)
                    if not isinstance(row, Mapping):
                        disk_corrupt_aux_by_dir.setdefault(cf.parent, []).append(rel_cf)
                    else:
                        disk_completions_by_dir.setdefault(cf.parent, []).append(row)
            except (OSError, ValueError):
                disk_corrupt_aux_by_dir.setdefault(cf.parent, []).append(rel_cf)
        for tf in sorted(pb_root.rglob("goal-projection-telemetry.jsonl")):
            disk_telemetry_present_dirs.add(tf.parent)
            rel_tf = str(tf.relative_to(pb_root))
            try:
                for ln in tf.read_text(encoding="utf-8").splitlines():
                    if not ln.strip():
                        continue
                    row = json.loads(ln)
                    if not isinstance(row, Mapping):
                        disk_corrupt_aux_by_dir.setdefault(tf.parent, []).append(rel_tf)
                    else:
                        disk_telemetry_by_dir.setdefault(tf.parent, []).append(row)
            except (OSError, ValueError):
                disk_corrupt_aux_by_dir.setdefault(tf.parent, []).append(rel_tf)
        for arf in sorted(pb_root.rglob("actual-projected-request-*.json")):
            rel_arf = str(arf.relative_to(pb_root))
            m_ar = _ACTUAL_REQ_RE.match(arf.name)
            if not m_ar:
                disk_corrupt_aux_by_dir.setdefault(arf.parent, []).append(rel_arf)
            else:
                ar_idx = int(m_ar.group(1))
                try:
                    raw_arf = arf.read_bytes()
                    parsed_arf = _strict_parse_json_value(raw_arf)
                    if not isinstance(parsed_arf, Mapping):
                        disk_corrupt_aux_by_dir.setdefault(arf.parent, []).append(rel_arf)
                    else:
                        ar_map = disk_actual_req_files_by_dir.setdefault(arf.parent, {})
                        if ar_idx in ar_map:
                            disk_corrupt_aux_by_dir.setdefault(arf.parent, []).append(rel_arf)
                        else:
                            ar_map[ar_idx] = (rel_arf, _sha256_hex(raw_arf), arf)
                except (OSError, UnicodeDecodeError, ValueError):
                    disk_corrupt_aux_by_dir.setdefault(arf.parent, []).append(rel_arf)
        for st_root in sorted(pb_root.rglob("streams")):
            if not st_root.is_dir():
                continue
            run_d = st_root.parent
            rel_st_root = str(st_root.relative_to(pb_root))
            disk_streams_root_dirs.add(run_d)
            dir_st_subdirs: dict[str, Path] = {}
            for child in sorted(st_root.iterdir()):
                rel_ch = str(child.relative_to(pb_root))
                if child.is_dir():
                    dir_req_id = child.name.strip()
                    if not dir_req_id:
                        disk_corrupt_aux_by_dir.setdefault(run_d, []).append(rel_ch)
                        continue
                    disk_stream_dirs_by_dir.setdefault(run_d, {})[dir_req_id] = child
                    dir_st_subdirs[dir_req_id] = child
                    for sub_entry in sorted(child.iterdir()):
                        if not sub_entry.is_file() or sub_entry.name not in _ALLOWED_STREAM_SUBDIR_FILES:
                            disk_corrupt_aux_by_dir.setdefault(run_d, []).append(str(sub_entry.relative_to(pb_root)))
                    cap_f = child / "capture.json"
                    if not cap_f.is_file():
                        disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_ch}/missing_capture.json")
                    else:
                        rel_cap = str(cap_f.relative_to(pb_root))
                        try:
                            cap_obj = json.loads(cap_f.read_text(encoding="utf-8"))
                            if not isinstance(cap_obj, Mapping):
                                disk_corrupt_aux_by_dir.setdefault(run_d, []).append(rel_cap)
                            else:
                                disk_stream_captures_by_dir.setdefault(run_d, {})[dir_req_id] = cap_obj
                        except (OSError, ValueError):
                            disk_corrupt_aux_by_dir.setdefault(run_d, []).append(rel_cap)
                elif child.is_file() and child.name == "session.json":
                    try:
                        sess_obj = json.loads(child.read_text(encoding="utf-8"))
                        if not isinstance(sess_obj, Mapping):
                            disk_corrupt_aux_by_dir.setdefault(run_d, []).append(rel_ch)
                        else:
                            disk_stream_sessions_by_dir[run_d] = sess_obj
                    except (OSError, ValueError):
                        disk_corrupt_aux_by_dir.setdefault(run_d, []).append(rel_ch)
                else:
                    disk_corrupt_aux_by_dir.setdefault(run_d, []).append(rel_ch)
            # P1-R7-REM-2: Global streams/ integrity across ALL directories under prof_b_dir (including non-audited/warmup runs/b0/)!
            sess_g = disk_stream_sessions_by_dir.get(run_d)
            if (
                not isinstance(sess_g, Mapping)
                or type(sess_g.get("requests")) is not int
                or sess_g["requests"] != len(dir_st_subdirs)
                or type(sess_g.get("skipped_callbacks")) is not int
                or sess_g["skipped_callbacks"] != 0
            ):
                disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_st_root}/invalid_or_missing_session.json")
            caps_g = disk_stream_captures_by_dir.get(run_d, {})
            for g_req_id, g_sd in sorted(dir_st_subdirs.items()):
                rel_gsd = str(g_sd.relative_to(pb_root))
                g_ds_p = g_sd / "downstream.sse"
                g_us_p = g_sd / "upstream.sse"
                if not g_ds_p.is_file() or not g_us_p.is_file():
                    disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_gsd}/missing_sse")
                    continue
                try:
                    g_ds_b = g_ds_p.read_bytes()
                    g_us_b = g_us_p.read_bytes()
                except OSError:
                    disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_gsd}/sse_read_error")
                    continue
                if g_ds_b != g_us_b:
                    disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_gsd}/upstream_downstream_mismatch")
                try:
                    g_ds_txt = g_ds_b.decode("utf-8", errors="strict")
                    g_rid, _g_txt, _g_has = _extract_main_model_sse_deliverable(g_ds_txt)
                except UnicodeDecodeError:
                    g_rid = None
                if g_rid is None:
                    disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_gsd}/invalid_sse")
                g_cap = caps_g.get(g_req_id)
                g_tr = g_cap.get("transport") if isinstance(g_cap, Mapping) else None
                g_len = len(g_ds_b)
                g_cap_bad = (
                    not isinstance(g_cap, Mapping)
                    or g_cap.get("request_id") != g_req_id
                    or g_cap.get("finished_callback") is not True
                    or not isinstance(g_tr, Mapping)
                    or g_tr.get("upstream_eof") is not True
                    or "transport_error" not in g_tr
                    or g_tr["transport_error"] is not None
                    or type(g_tr.get("bytes_received")) is not int
                    or g_tr["bytes_received"] != g_len
                    or g_len <= 0
                    or type(g_tr.get("bytes_forwarded")) is not int
                    or g_tr["bytes_forwarded"] != g_len
                )
                if not g_cap_bad and isinstance(g_cap, Mapping):
                    for k_sub in ("downstream", "upstream"):
                        sub_g = g_cap.get(k_sub)
                        if (
                            not isinstance(sub_g, Mapping)
                            or sub_g.get("limit_hit") is not False
                            or "error" not in sub_g
                            or sub_g["error"] is not None
                            or type(sub_g.get("total")) is not int
                            or type(sub_g.get("stored")) is not int
                            or sub_g["total"] != g_len
                            or sub_g["stored"] != g_len
                        ):
                            g_cap_bad = True
                            break
                if g_cap_bad:
                    disk_corrupt_aux_by_dir.setdefault(run_d, []).append(f"{rel_gsd}/invalid_capture_meta")
        # P1-R8-REM-2: Strictly parse ALL on-disk goal-sidecar-v3-{prompt,receipt}.json via _classify_sidecar_artifact (0 silent except!)
        disk_sidecar_prompt_by_dir: dict[Path, dict[str, Any]] = {}
        disk_sidecar_receipt_by_dir: dict[Path, dict[str, Any]] = {}
        disk_sidecar_raw_sse_by_dir: dict[Path, tuple[str, bytes]] = {}
        disk_corrupt_sidecar_files: list[str] = []
        for spf in sorted(pb_root.rglob("goal-sidecar-v3-prompt.json")):
            rel_spf = str(spf.relative_to(pb_root))
            try:
                sp_obj = json.loads(spf.read_bytes().decode("utf-8", errors="strict"))
                sp_kind, sp_info = _classify_sidecar_artifact(sp_obj)
                if sp_kind != "prompt" or sp_info is None:
                    disk_corrupt_sidecar_files.append(f"corrupt_sidecar_prompt:{rel_spf}")
                else:
                    disk_sidecar_prompt_by_dir[spf.parent] = sp_info
                    disk_sidecar_turns_by_dir.setdefault(spf.parent, set()).add(sp_info["turn_id"])
            except (OSError, UnicodeDecodeError, ValueError):
                disk_corrupt_sidecar_files.append(f"corrupt_sidecar_prompt:{rel_spf}")
        for srf in sorted(pb_root.rglob("goal-sidecar-v3-receipt.json")):
            rel_srf = str(srf.relative_to(pb_root))
            try:
                sr_obj = json.loads(srf.read_bytes().decode("utf-8", errors="strict"))
                sr_kind, sr_info = _classify_sidecar_artifact(sr_obj)
                if sr_kind != "receipt" or sr_info is None:
                    disk_corrupt_sidecar_files.append(f"corrupt_sidecar_receipt:{rel_srf}")
                else:
                    disk_sidecar_receipt_by_dir[srf.parent] = sr_info
                    disk_sidecar_turns_by_dir.setdefault(srf.parent, set()).add(sr_info["turn_id"])
            except (OSError, UnicodeDecodeError, ValueError):
                disk_corrupt_sidecar_files.append(f"corrupt_sidecar_receipt:{rel_srf}")
        for srf_raw in sorted(pb_root.rglob(V3_SIDECAR_RAW_RESPONSE_FILENAME)):
            rel_sraw = str(srf_raw.relative_to(pb_root))
            try:
                raw_sse_b = srf_raw.read_bytes()
                disk_sidecar_raw_sse_by_dir[srf_raw.parent] = (_sha256_hex(raw_sse_b), raw_sse_b)
            except OSError:
                disk_corrupt_sidecar_files.append(f"corrupt_sidecar_raw_sse:{rel_sraw}")
    else:
        disk_sidecar_prompt_by_dir = {}
        disk_sidecar_receipt_by_dir = {}
        disk_sidecar_raw_sse_by_dir = {}
        disk_corrupt_sidecar_files = []

    explicit_raw_proofs: list[Mapping[str, Any]] = []
    explicit_proof_parse_errors: list[dict[str, Any]] = []
    if b_on_proofs is not None:
        for p_idx, p_item in enumerate(b_on_proofs):
            if isinstance(p_item, Mapping):
                explicit_raw_proofs.append(p_item)
            else:
                explicit_proof_parse_errors.append({"error": f"INVALID_EXPLICIT_B_ON_PROOF:{p_idx}"})

    explicit_raw_audit_rows: list[Mapping[str, Any]] = []
    explicit_audit_seqs: list[list[Mapping[str, Any]]] = []
    explicit_audit_parse_errors: list[dict[str, Any]] = []
    if b_on_audit_records is not None:
        for s_idx, rec_seq in enumerate(b_on_audit_records):
            if not isinstance(rec_seq, Sequence) or isinstance(rec_seq, (str, bytes, bytearray)):
                explicit_audit_parse_errors.append({"error": f"INVALID_EXPLICIT_HTTP_AUDIT_SEQ:{s_idx}"})
                continue
            seq_rows: list[Mapping[str, Any]] = []
            for r_idx, row in enumerate(rec_seq):
                if isinstance(row, Mapping):
                    explicit_raw_audit_rows.append(row)
                    seq_rows.append(row)
                else:
                    explicit_audit_parse_errors.append({"error": f"INVALID_EXPLICIT_HTTP_AUDIT_ROW:{s_idx}:{r_idx}"})
            explicit_audit_seqs.append(seq_rows)

    # Caller expected_response_ids_by_turn is strictly an ADDITIONAL constraint, NEVER observed HTTP evidence!
    caller_expected_resp_by_turn: dict[str, str] = {}
    caller_expected_resp_errors: list[dict[str, Any]] = []
    if expected_response_ids_by_turn is not None:
        if not isinstance(expected_response_ids_by_turn, Mapping):
            caller_expected_resp_errors.append({"error": "INVALID_EXPECTED_RESPONSE_IDS_BY_TURN"})
        else:
            for tk, rv in expected_response_ids_by_turn.items():
                if isinstance(tk, str) and tk.strip() and isinstance(rv, str) and rv.strip():
                    caller_expected_resp_by_turn[tk.strip()] = rv.strip()
                else:
                    caller_expected_resp_errors.append({"error": f"INVALID_EXPECTED_RESPONSE_ID_ENTRY:{tk!r}:{rv!r}"})

    if pb_root.is_dir():
        for fpath in sorted(pb_root.rglob("*")):
            if not fpath.is_file():
                continue
            s2_scanned += 1
            raw_txt = fpath.read_bytes().decode("utf-8", errors="replace")
            for hit in _scan_text_for_forbidden(raw_txt, clean_forbidden):
                s2_violations.append({"source": str(fpath.relative_to(pb_root)), **hit})
                s2_bytes += hit["matched_bytes"]
    # Note: Surface 2 result is finalized after on-disk audited run_dir & capture completeness verification (P0-R8-1)!

    # Surfaces 3, 4, 5 (P0-R2-1 + P0-R2-REM-1: per-turn structural validation, Session B thread binding,
    # prompt<->receipt cryptographic join, intra-turn grouping, & cross-surface turn_id alignment)
    def _parse_json_payload(elem: Any, txt: str) -> Any:
        if isinstance(elem, Mapping):
            return elem
        if isinstance(elem, Path):
            try:
                raw_bytes = elem.read_bytes()
            except OSError:
                return None
            try:
                text_s = raw_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return None
        elif isinstance(elem, (bytes, bytearray)):
            try:
                text_s = bytes(elem).decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return None
        else:
            text_s = txt
        s = text_s.strip()
        if s and s[0] in "{[":
            try:
                return _strict_parse_json_value(text_s)
            except ValueError:
                return None
        return None

    def _extract_request_turn_identity(
        obj: Any,
    ) -> tuple[bool, str | None, str | None, str | None, str | None, str | None, bool]:
        """Return (valid, turn_level_identity, explicit_turn_id, wire_cur_req_input_id, req_thread_id, req_thread_err, has_b_on_goal_proj).

        - Strictly requires >= 1 structurally valid non-empty role=='user' message item inside input[*] (rejects input:[{}]).
        - Strictly prioritizes TURN-LEVEL identity (turn_id -> input_id / <external_uaea.current_user_request>.input_id
          -> native userMessage.id) and NEVER uses per-attempt outbound_dispatch_id / request_id.
        """
        if not isinstance(obj, Mapping):
            return False, None, None, None, None, None, False
        req = obj.get("request") if isinstance(obj.get("request"), Mapping) else obj
        items = req.get("input")
        if not isinstance(items, list) or len(items) == 0:
            return False, None, None, None, None, None, False

        has_valid_user_msg = any(
            isinstance(m, Mapping)
            and m.get("type", "message") == "message"
            and m.get("role") == "user"
            and any(bool(pt.strip()) for pt in _extract_message_parts(m))
            for m in items
        )
        if not has_valid_user_msg:
            return False, None, None, None, None, None, False

        req_thread_id, req_thread_err = _extract_wire_request_thread_id_strict(obj, req)
        slow_items, slow_err = _extract_v3_slow_spine_items_from_request(req)
        has_b_on_goal_proj = slow_err is None and len(slow_items) > 0

        wire_in_id = _extract_wire_current_user_input_id(req)
        explicit_turn_id: str | None = None
        w_tid = obj.get("turn_id")
        if isinstance(w_tid, str) and w_tid.strip():
            explicit_turn_id = w_tid.strip()
        meta = req.get("metadata")
        if explicit_turn_id is None and isinstance(meta, Mapping):
            m_tid = meta.get("turn_id")
            if isinstance(m_tid, str) and m_tid.strip():
                explicit_turn_id = m_tid.strip()

        # Priority 1: explicit turn_id
        if explicit_turn_id is not None:
            return True, f"turn:{explicit_turn_id}", explicit_turn_id, wire_in_id, req_thread_id, req_thread_err, has_b_on_goal_proj
        # Priority 2: explicit turn-level input_id (wrapper or metadata)
        for k in ("input_id", "runtime_context_input_id"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return True, f"input:{v.strip()}", None, wire_in_id, req_thread_id, req_thread_err, has_b_on_goal_proj
        if isinstance(meta, Mapping):
            for k in ("cpu_input", "input_id"):
                v = meta.get(k)
                if isinstance(v, str) and v.strip():
                    return True, f"input:{v.strip()}", None, wire_in_id, req_thread_id, req_thread_err, has_b_on_goal_proj
        # Priority 3: Host <external_uaea.current_user_request>.input_id
        if wire_in_id is not None:
            return True, f"cur_req:{wire_in_id}", None, wire_in_id, req_thread_id, req_thread_err, has_b_on_goal_proj
        # Priority 4: Latest native userMessage id
        for msg in reversed(items):
            if isinstance(msg, Mapping) and msg.get("role") == "user" and isinstance(msg.get("id"), str) and msg["id"].strip():
                return True, f"user_msg:{msg['id'].strip()}", None, wire_in_id, req_thread_id, req_thread_err, has_b_on_goal_proj
        return False, None, None, None, None, None, False

    def _extract_delivered_output_identity(
        elem: Any, txt: str
    ) -> tuple[bool, str | None, str | None, str | None, str | None, bool, dict[str, Any]]:
        """Return (valid, identity, explicit_turn_id, response_id, thread_id, has_assistant_text, content_meta) for Surface-5 deliverable.

        - NEVER accepts outbound_dispatch_id or input_id alone as a turn identity.
        - Validates raw/embedded SSE via dedicated main-model SSE validator `_extract_main_model_sse_deliverable`.
        - Enforces strict consistency across ALL present text keys (`text`, `output_text`, `delivered_text`, `content`),
          `answers`, and embedded SSE text (`P1-R4-S5-3`), and extracts exact content-binding hashes (`P0-R7-1`).
        """
        _empty_meta: dict[str, Any] = {
            "is_sse_item": False,
            "raw_sse_sha256": None,
            "canonical_text_sha256": None,
            "wrapper_text_raw": None,
            "wrapper_text_stripped": None,
            "wrapper_answers": None,
            "wrapper_answers_joined_nn": None,
            "wrapper_answers_joined_raw": None,
        }
        if not txt.strip():
            return False, None, None, None, None, False, _empty_meta
        parsed = _parse_json_payload(elem, txt)
        if isinstance(parsed, Mapping):
            raw_thr = parsed.get("thread_id")
            out_thread_id: str | None = None
            if "thread_id" in parsed:
                if not isinstance(raw_thr, str) or not raw_thr.strip():
                    return False, None, None, None, None, False, _empty_meta
                out_thread_id = raw_thr.strip()

            explicit_tid: str | None = None
            raw_tid = parsed.get("turn_id")
            if isinstance(raw_tid, str) and raw_tid.strip():
                explicit_tid = raw_tid.strip()

            raw_up_rid = parsed.get("upstream_response_id")
            raw_rid = parsed.get("response_id")
            up_rid_s = raw_up_rid.strip() if isinstance(raw_up_rid, str) and raw_up_rid.strip() else None
            rid_s = raw_rid.strip() if isinstance(raw_rid, str) and raw_rid.strip() else None
            if up_rid_s is not None and rid_s is not None and up_rid_s != rid_s:
                return False, None, None, None, None, False, _empty_meta
            explicit_rid = up_rid_s or rid_s

            # If wrapper contains raw SSE, ALWAYS strictly validate via _extract_main_model_sse_deliverable!
            embedded_sse_rid: str | None = None
            embedded_sse_text: str | None = None
            embedded_sse_raw_str: str | None = None
            sse_has_assistant_text = False
            has_sse_field = False
            for sk in ("sse", "raw_sse"):
                if sk in parsed and parsed.get(sk) is not None:
                    sv = parsed.get(sk)
                    if not isinstance(sv, str) or not sv.strip():
                        return False, None, None, None, None, False, _empty_meta
                    has_sse_field = True
                    cur_sse_rid, cur_sse_text, cur_sse_has_text = _extract_main_model_sse_deliverable(sv)
                    if cur_sse_rid is None:
                        return False, None, None, None, None, False, _empty_meta
                    if embedded_sse_rid is not None and (
                        embedded_sse_rid != cur_sse_rid
                        or embedded_sse_text != cur_sse_text
                        or sse_has_assistant_text != cur_sse_has_text
                        or embedded_sse_raw_str != sv
                    ):
                        return False, None, None, None, None, False, _empty_meta
                    embedded_sse_rid = cur_sse_rid
                    embedded_sse_text = cur_sse_text
                    embedded_sse_raw_str = sv
                    sse_has_assistant_text = cur_sse_has_text

            if explicit_rid is not None and embedded_sse_rid is not None and explicit_rid != embedded_sse_rid:
                return False, None, None, None, None, False, _empty_meta
            final_rid = embedded_sse_rid or explicit_rid

            # P1-R4-S5-3: Every present text key MUST be a non-empty str and ALL present text keys MUST agree!
            explicit_raw_vals: list[str] = []
            explicit_text_vals: list[str] = []
            for ck in ("text", "output_text", "delivered_text", "content"):
                if ck in parsed:
                    cv = parsed[ck]
                    if not isinstance(cv, str) or not cv.strip():
                        return False, None, None, None, None, False, _empty_meta
                    explicit_raw_vals.append(cv)
                    explicit_text_vals.append(cv.strip())
            if explicit_text_vals and len(set(explicit_text_vals)) != 1:
                return False, None, None, None, None, False, _empty_meta
            explicit_raw_val = explicit_raw_vals[0] if explicit_raw_vals else None
            explicit_text_val = explicit_text_vals[0] if explicit_text_vals else None

            if has_sse_field and explicit_text_val is not None:
                if embedded_sse_text is None or explicit_text_val != embedded_sse_text.strip():
                    return False, None, None, None, None, False, _empty_meta

            has_answers = False
            wrapper_answers: list[str] | None = None
            wrapper_answers_joined_nn: str | None = None
            wrapper_answers_joined_raw: str | None = None
            if "answers" in parsed:
                ans = parsed["answers"]
                if not isinstance(ans, list) or len(ans) == 0 or not all(isinstance(a, str) and bool(a.strip()) for a in ans):
                    return False, None, None, None, None, False, _empty_meta
                ans_stripped = [a.strip() for a in ans]
                if has_sse_field and embedded_sse_text is None:
                    return False, None, None, None, None, False, _empty_meta
                ref_text = embedded_sse_text.strip() if embedded_sse_text is not None else explicit_text_val
                if ref_text is not None:
                    if not ("\n\n".join(ans_stripped) == ref_text or (len(ans_stripped) == 1 and ans_stripped[0] == ref_text)):
                        return False, None, None, None, None, False, _empty_meta
                has_answers = True
                wrapper_answers = list(ans)
                wrapper_answers_joined_nn = "\n\n".join(ans_stripped)
                wrapper_answers_joined_raw = "".join(ans)

            has_assistant_text = sse_has_assistant_text or (explicit_text_val is not None) or has_answers
            has_content = has_assistant_text or (has_sse_field and embedded_sse_rid is not None)
            if not has_content:
                return False, None, None, None, None, False, _empty_meta

            # NEVER accept outbound_dispatch_id or input_id alone without verified response_id / turn_id!
            ident: str | None = None
            if explicit_tid is not None:
                ident = f"turn_id:{explicit_tid}"
            elif final_rid is not None:
                ident = f"response_id:{final_rid}"
            if ident is None:
                return False, None, None, None, None, False, _empty_meta
            if has_sse_field and final_rid is None:
                return False, None, None, None, None, False, _empty_meta

            raw_sse_sha: str | None = None
            if has_sse_field and embedded_sse_raw_str is not None:
                try:
                    raw_sse_sha = _sha256_hex(embedded_sse_raw_str.encode("utf-8", errors="strict"))
                except UnicodeEncodeError:
                    return False, None, None, None, None, False, _empty_meta
            canon_txt: str | None = (
                embedded_sse_text.strip()
                if (has_sse_field and embedded_sse_text is not None)
                else (explicit_text_val if explicit_text_val is not None else wrapper_answers_joined_nn)
            )
            canon_txt_sha = _sha256_hex(canon_txt.encode("utf-8")) if canon_txt is not None else None
            c_meta = {
                "is_sse_item": has_sse_field,
                "raw_sse_sha256": raw_sse_sha,
                "canonical_text_sha256": canon_txt_sha,
                "wrapper_text_raw": explicit_raw_val,
                "wrapper_text_stripped": explicit_text_val,
                "wrapper_answers": wrapper_answers,
                "wrapper_answers_joined_nn": wrapper_answers_joined_nn,
                "wrapper_answers_joined_raw": wrapper_answers_joined_raw,
            }
            return True, ident, explicit_tid, final_rid, out_thread_id, has_assistant_text, c_meta

        # Raw SSE stream strictly validated via _extract_main_model_sse_deliverable (exact bytes SHA-256!)
        try:
            if isinstance(elem, Path):
                raw_sse_bytes = elem.read_bytes()
                strict_sse_txt = raw_sse_bytes.decode("utf-8", errors="strict")
            elif isinstance(elem, (bytes, bytearray)):
                raw_sse_bytes = bytes(elem)
                strict_sse_txt = raw_sse_bytes.decode("utf-8", errors="strict")
            elif isinstance(elem, str):
                strict_sse_txt = elem
                raw_sse_bytes = elem.encode("utf-8", errors="strict")
            else:
                return False, None, None, None, None, False, _empty_meta
        except (OSError, UnicodeDecodeError, UnicodeEncodeError):
            return False, None, None, None, None, False, _empty_meta

        sse_rid, sse_text, sse_has_text = _extract_main_model_sse_deliverable(strict_sse_txt)
        if sse_rid is not None:
            c_meta = {
                "is_sse_item": True,
                "raw_sse_sha256": _sha256_hex(raw_sse_bytes),
                "canonical_text_sha256": (
                    _sha256_hex(sse_text.strip().encode("utf-8")) if sse_has_text and sse_text is not None else None
                ),
                "wrapper_text_raw": None,
                "wrapper_text_stripped": None,
                "wrapper_answers": None,
                "wrapper_answers_joined_nn": None,
                "wrapper_answers_joined_raw": None,
            }
            return True, f"sse_response_id:{sse_rid}", None, sse_rid, None, sse_has_text, c_meta
        return False, None, None, None, None, False, _empty_meta

    def _enforce_official_min_turns(raw_val: Any, param_name: str, viols: list[dict[str, Any]]) -> int:
        if type(raw_val) is not int or raw_val < 3:
            viols.append({"error": f"OFFICIAL_M5_MIN_TURNS_BELOW_THREE:{param_name}={raw_val!r}"})
            return 3
        return raw_val

    s3_viols: list[dict[str, Any]] = list(explicit_proof_parse_errors) + [
        {"error": _e} for _e in v3_profile_storage_errors
    ]
    s4_viols: list[dict[str, Any]] = []
    s5_viols: list[dict[str, Any]] = (
        list(caller_expected_resp_errors)
        + list(explicit_audit_parse_errors)
        + [{"error": _e} for _e in v3_profile_storage_errors]
    )
    for _c_sc in disk_corrupt_sidecar_files:
        s2_violations.append({"error": f"CORRUPT_ON_DISK_SIDECAR_ARTIFACT:{_c_sc}"})
        s4_viols.append({"error": f"CORRUPT_ON_DISK_SIDECAR_ARTIFACT:{_c_sc}"})
    for _c_ne in disk_corrupt_native_events_files:
        s2_violations.append({"error": f"CORRUPT_ON_DISK_NATIVE_EVENTS:{_c_ne}"})
        s4_viols.append({"error": f"CORRUPT_ON_DISK_NATIVE_EVENTS:{_c_ne}"})
    s3_min = _enforce_official_min_turns(min_outbound_requests, "min_outbound_requests", s3_viols)
    s4_min = _enforce_official_min_turns(min_sidecar_artifacts, "min_sidecar_artifacts", s4_viols)
    s5_min = _enforce_official_min_turns(min_delivered_outputs, "min_delivered_outputs", s5_viols)

    # Parse Surface 4 first so s4_turn_id_set and s4_dispatch_turn_to_turn_id define the authoritative audited turns!
    s4_bytes = 0
    s4_prompts_by_turn: dict[str, dict[str, Any]] = {}
    s4_receipts_by_turn: dict[str, dict[str, Any]] = {}
    s4_thread_ids: set[str] = set()
    for idx, elem in enumerate(b_sidecar_artifacts):
        txt = _scan_payload_to_text(elem)
        for hit in _scan_text_for_forbidden(txt, clean_forbidden):
            s4_viols.append({"index": idx, **hit})
            s4_bytes += hit["matched_bytes"]
        parsed_sc = _parse_json_payload(elem, txt)
        kind, info = _classify_sidecar_artifact(parsed_sc)
        if kind == "prompt" and info is not None:
            s4_thread_ids.add(info["thread_id"])
            tid_k = info["turn_id"]
            if tid_k in s4_prompts_by_turn:
                s4_viols.append({"index": idx, "error": f"DUPLICATE_SIDECAR_PROMPT_TURN_ID:{tid_k}"})
            else:
                s4_prompts_by_turn[tid_k] = info
        elif kind == "receipt" and info is not None:
            s4_thread_ids.add(info["thread_id"])
            tid_k = info["turn_id"]
            if tid_k in s4_receipts_by_turn:
                s4_viols.append({"index": idx, "error": f"DUPLICATE_SIDECAR_RECEIPT_TURN_ID:{tid_k}"})
            else:
                s4_receipts_by_turn[tid_k] = info
        else:
            s4_viols.append({"index": idx, "error": "INVALID_OR_UNIDENTIFIED_SIDECAR_ARTIFACT"})

    if len(s4_prompts_by_turn) < s4_min:
        s4_viols.append({"error": f"INSUFFICIENT_DISTINCT_SIDECAR_PROMPTS:got={len(s4_prompts_by_turn)},min={s4_min}"})
    if len(s4_receipts_by_turn) < s4_min:
        s4_viols.append({"error": f"INSUFFICIENT_DISTINCT_SIDECAR_RECEIPTS:got={len(s4_receipts_by_turn)},min={s4_min}"})
    if s4_thread_ids:
        if len(s4_thread_ids) != 1:
            s4_viols.append({"error": f"MULTIPLE_SIDECAR_THREAD_IDS:{sorted(s4_thread_ids)}"})
        else:
            s4_tid = next(iter(s4_thread_ids))
            if prof_b_thread_id is not None and s4_tid != prof_b_thread_id:
                s4_viols.append({"error": f"SIDECAR_THREAD_ID_MISMATCH_PROF_B:got={s4_tid},expected={prof_b_thread_id}"})
            if bundle_source_thread_id is not None and s4_tid == bundle_source_thread_id:
                s4_viols.append({"error": f"SIDECAR_THREAD_ID_MATCHES_SESSION_A_SOURCE:{s4_tid}"})
    if set(s4_prompts_by_turn.keys()) != set(s4_receipts_by_turn.keys()):
        s4_viols.append(
            {
                "error": (
                    f"SIDECAR_PROMPT_RECEIPT_TURN_ID_MISMATCH:"
                    f"prompts={sorted(s4_prompts_by_turn.keys())},receipts={sorted(s4_receipts_by_turn.keys())}"
                )
            }
        )
    else:
        for tid_k, p_info in s4_prompts_by_turn.items():
            r_info = s4_receipts_by_turn[tid_k]
            if p_info["thread_id"] != r_info["thread_id"]:
                s4_viols.append({"error": f"SIDECAR_PROMPT_RECEIPT_THREAD_MISMATCH:{tid_k}"})
            if p_info["segment_catalog_sha256"] != r_info["segment_catalog_sha256"]:
                s4_viols.append({"error": f"SIDECAR_PROMPT_RECEIPT_CATALOG_SHA_MISMATCH:{tid_k}"})
            if p_info.get("alias_snapshot_sha256") is not None and p_info["alias_snapshot_sha256"] != r_info["alias_snapshot_sha256"]:
                s4_viols.append({"error": f"SIDECAR_PROMPT_RECEIPT_ALIAS_SHA_MISMATCH:{tid_k}"})
            if not _is_hex64(p_info.get("prompt_sha256")) or not _is_hex64(r_info.get("sidecar_prompt_sha256")) or p_info["prompt_sha256"] != r_info["sidecar_prompt_sha256"]:
                s4_viols.append({"error": f"SIDECAR_PROMPT_SHA256_MISMATCH:{tid_k}"})

    s4_dispatch_turn_to_turn_id: dict[str, str] = {}
    for tid_k, r_info in s4_receipts_by_turn.items():
        dtid_v = r_info.get("dispatch_turn_id")
        if isinstance(dtid_v, str) and dtid_v:
            if dtid_v in s4_dispatch_turn_to_turn_id and s4_dispatch_turn_to_turn_id[dtid_v] != tid_k:
                s4_viols.append({"error": f"DUPLICATE_SIDECAR_DISPATCH_TURN_ID:{dtid_v}"})
            else:
                s4_dispatch_turn_to_turn_id[dtid_v] = tid_k
    s4_turn_id_set = set(s4_receipts_by_turn.keys())

    def _norm_turn(raw_t: str) -> str:
        return s4_dispatch_turn_to_turn_id.get(raw_t, raw_t)

    def _proof_matches_prof_b_thread(p_obj: Mapping[str, Any]) -> bool:
        return prof_b_thread_id is None or p_obj.get("thread_id") == prof_b_thread_id

    # Build active proof SHA pool for Surface 3 matching (from explicit b_on_proofs if supplied, else disk_raw_proofs).
    active_raw_proofs: list[Mapping[str, Any]] = explicit_raw_proofs if b_on_proofs is not None else disk_raw_proofs
    active_raw_audit_rows: list[Mapping[str, Any]] = explicit_raw_audit_rows if b_on_audit_records is not None else disk_raw_audit_rows
    verified_b_on_proof_shas: set[str] = set()
    verified_b_on_proof_by_sha: dict[str, Mapping[str, Any]] = {}
    explicit_proof_shas_required: set[str] = set()
    for p_obj in active_raw_proofs:
        if not _proof_matches_prof_b_thread(p_obj):
            continue
        if p_obj.get("effective_wire_arm") != "on" or p_obj.get("h8_verified") is not True:
            continue
        p_ctid_raw = p_obj.get("current_turn_id")
        if not isinstance(p_ctid_raw, str) or not p_ctid_raw.strip():
            continue
        sha = p_obj.get("final_outbound_sha256")
        if not _is_hex64(sha):
            continue
        sha_s = str(sha)
        verified_b_on_proof_shas.add(sha_s)
        verified_b_on_proof_by_sha[sha_s] = p_obj
        if b_on_proofs is not None:
            explicit_proof_shas_required.add(sha_s)

    # Surface 3: B1..B3 outbound HTTP requests (grouped by turn identity; >= s3_min distinct turns + Session B binding!)
    def _match_s3_proof_sha(
        elem_v: Any, raw_b: bytes | None, parsed_v: Any, sha_pool: set[str]
    ) -> tuple[str | None, str]:
        """Match ANY Surface-3 element type (bytes, bytearray, Path, JSON str, Mapping, wrapper) against verified proof SHAs."""
        candidates: list[str] = []
        if raw_b is not None:
            candidates.append(_sha256_hex(raw_b))
            if isinstance(parsed_v, Mapping) and isinstance(parsed_v.get("request"), Mapping):
                inner_w = parsed_v["request"]
                candidates.append(_sha256_hex(json.dumps(inner_w, ensure_ascii=False).encode("utf-8")))
                candidates.append(_sha256_hex(json.dumps(inner_w, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))
        elif isinstance(elem_v, str):
            candidates.append(_sha256_hex(elem_v.encode("utf-8")))
            if isinstance(parsed_v, Mapping):
                inner_s = parsed_v.get("request") if isinstance(parsed_v.get("request"), Mapping) else parsed_v
                candidates.append(_sha256_hex(json.dumps(inner_s, ensure_ascii=False).encode("utf-8")))
                candidates.append(_sha256_hex(json.dumps(inner_s, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))
        elif isinstance(parsed_v, Mapping):
            inner_m = parsed_v.get("request") if isinstance(parsed_v.get("request"), Mapping) else parsed_v
            candidates.append(_sha256_hex(json.dumps(inner_m, ensure_ascii=False).encode("utf-8")))
            candidates.append(_sha256_hex(json.dumps(inner_m, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))
        for c_sha in candidates:
            if c_sha in sha_pool:
                return c_sha, c_sha[:16]
        return None, (candidates[0][:16] if candidates else "none")

    s3_bytes = 0
    s3_distinct_turns: set[str] = set()
    s3_explicit_turn_ids: set[str] = set()
    s3_distinct_wire_input_ids: set[str] = set()
    s3_matched_proof_shas: set[str] = set()
    saw_any_b_on_gp = False
    require_b_on_projection = prof_b_thread_id is not None and (prof_b_m5_arm == "B_ON" or prof_b_has_confirmed_anchors)
    active_s3_proof_shas = explicit_proof_shas_required if explicit_proof_shas_required else verified_b_on_proof_shas
    for idx, elem in enumerate(b_outbound_requests):
        raw_elem_bytes: bytes | None = None
        if isinstance(elem, Path):
            raw_elem_bytes = elem.read_bytes()
        elif isinstance(elem, (bytes, bytearray)):
            raw_elem_bytes = bytes(elem)
        txt = _scan_payload_to_text(elem)
        for hit in _scan_text_for_forbidden(txt, clean_forbidden):
            s3_viols.append({"index": idx, **hit})
            s3_bytes += hit["matched_bytes"]
        parsed_req = _parse_json_payload(elem, txt)
        ok_req, req_ident, req_exp_tid, req_wire_in_id, req_thr_id, req_thr_err, has_b_on_gp = _extract_request_turn_identity(parsed_req)
        if has_b_on_gp:
            saw_any_b_on_gp = True
        if not ok_req or req_ident is None:
            s3_viols.append({"index": idx, "error": "INVALID_OR_UNIDENTIFIED_OUTBOUND_REQUEST"})
        else:
            if req_thr_err is not None:
                s3_viols.append({"index": idx, "error": req_thr_err})
            elif req_thr_id is not None:
                if prof_b_thread_id is not None and req_thr_id != prof_b_thread_id:
                    s3_viols.append({"index": idx, "error": f"OUTBOUND_REQUEST_THREAD_MISMATCH_PROF_B:got={req_thr_id},expected={prof_b_thread_id}"})
                if bundle_source_thread_id is not None and req_thr_id == bundle_source_thread_id:
                    s3_viols.append({"index": idx, "error": f"OUTBOUND_REQUEST_THREAD_MATCHES_SESSION_A:{req_thr_id}"})
            elif require_b_on_projection:
                s3_viols.append({"index": idx, "error": "OUTBOUND_REQUEST_MISSING_SESSION_B_THREAD_ID"})
            if require_b_on_projection and not has_b_on_gp:
                s3_viols.append({"index": idx, "error": "OUTBOUND_REQUEST_MISSING_B_ON_GOAL_PROJECTION"})
            if active_s3_proof_shas:
                matched_sha, diag_sha = _match_s3_proof_sha(elem, raw_elem_bytes, parsed_req, active_s3_proof_shas)
                if matched_sha is None:
                    err_pfx = "OUTBOUND_REQUEST_SHA_MISMATCH_EXPLICIT_PROOFS" if explicit_proof_shas_required else "OUTBOUND_REQUEST_SHA_NOT_IN_PROF_B_PROOFS"
                    s3_viols.append({"index": idx, "error": f"{err_pfx}:{diag_sha}"})
                else:
                    s3_matched_proof_shas.add(matched_sha)
                    p_obj_m = verified_b_on_proof_by_sha.get(matched_sha)
                    p_ctid_raw = p_obj_m.get("current_turn_id") if isinstance(p_obj_m, Mapping) else None
                    p_ctid_m = p_ctid_raw.strip() if isinstance(p_ctid_raw, str) and p_ctid_raw.strip() else None
                    if p_ctid_m is not None:
                        resolved_p_tid = _norm_turn(p_ctid_m)
                        s3_explicit_turn_ids.add(resolved_p_tid)
                        if req_exp_tid is not None and _norm_turn(req_exp_tid) != resolved_p_tid:
                            s3_viols.append(
                                {
                                    "index": idx,
                                    "error": (
                                        f"OUTBOUND_REQUEST_TURN_ID_MISMATCH_PROOF:"
                                        f"wrapper={req_exp_tid},proof={resolved_p_tid}"
                                    ),
                                }
                            )
            s3_distinct_turns.add(req_ident)
            if req_exp_tid is not None:
                s3_explicit_turn_ids.add(_norm_turn(req_exp_tid))
            if req_wire_in_id is not None:
                s3_distinct_wire_input_ids.add(req_wire_in_id)
    if len(verified_b_on_proof_shas) < s3_min:
        s3_viols.append({"error": f"INSUFFICIENT_VERIFIED_PROF_B_PROOFS:got={len(verified_b_on_proof_shas)},min={s3_min}"})
    if len(s3_distinct_turns) < s3_min:
        s3_viols.append({"error": f"INSUFFICIENT_DISTINCT_OUTBOUND_REQUESTS:got={len(s3_distinct_turns)},min={s3_min}"})
    if s3_distinct_wire_input_ids and len(s3_distinct_wire_input_ids) < s3_min:
        s3_viols.append(
            {"error": f"INSUFFICIENT_DISTINCT_WIRE_INPUT_IDS:got={len(s3_distinct_wire_input_ids)},min={s3_min}"}
        )
    if explicit_proof_shas_required and not explicit_proof_shas_required.issubset(s3_matched_proof_shas):
        s3_viols.append({"error": "MISSING_EXPLICIT_B_ON_PROOF_SHA_COVERAGE"})
    if s3_explicit_turn_ids and len(s3_explicit_turn_ids) < s3_min:
        s3_viols.append({"error": f"INSUFFICIENT_DISTINCT_OUTBOUND_TURN_IDS:got={len(s3_explicit_turn_ids)},min={s3_min}"})
    # P0-R9-REM-1: Active B_ON wire projection MUST be backed by confirmed anchors in committed_state_tip.json!
    if (saw_any_b_on_gp or bool(verified_b_on_proof_shas) or prof_b_m5_arm == "B_ON") and not prof_b_has_confirmed_anchors:
        _err_ca = "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:b_on_projection_without_confirmed_anchors_in_tip"
        s2_violations.append({"error": _err_ca})
        s3_viols.append({"error": _err_ca})
        s5_viols.append({"error": _err_ca})

    # P0-R5-2, P0-R5-3 & P0-R5-REM-1/2/3: Complete Audited-Turn Dispatch Universe Validation (ZERO silent dropping,
    # zero foreign-thread proofs, per-run_dir & per-audit-seq cohesion, separate disk/active orphan checks,
    # exact explicit-vs-disk equality, strict 1..K contiguity, & auxiliary run_dir artifact cross-check)!
    audited_turns: set[str] = set(s4_turn_id_set) if s4_turn_id_set else set(s3_explicit_turn_ids)
    effective_prof_b_tid: str | None = prof_b_thread_id or (next(iter(s4_thread_ids)) if len(s4_thread_ids) == 1 else None)

    if disk_corrupt_proof_files:
        for rel_pf in disk_corrupt_proof_files:
            _err_dpf = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:corrupt_disk_proof:{rel_pf}"
            s2_violations.append({"error": _err_dpf})
            s3_viols.append({"error": _err_dpf})
            s5_viols.append({"error": _err_dpf})
    if disk_corrupt_audit_files:
        for rel_af in disk_corrupt_audit_files:
            _err_daf = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:corrupt_disk_audit:{rel_af}"
            s2_violations.append({"error": _err_daf})
            s5_viols.append({"error": _err_daf})
    # P1-R6-REM-4 + P0-R9-1 Part C: Global corrupt auxiliary fail-closed across ALL directories under prof_b_dir (including Surface 2 status propagation)!
    if disk_corrupt_aux_by_dir:
        for _aux_dir, c_aux_list in sorted(disk_corrupt_aux_by_dir.items()):
            for c_aux in c_aux_list:
                _err_aux = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:corrupt_disk_aux:{c_aux}"
                s2_violations.append({"error": _err_aux})
                s3_viols.append({"error": _err_aux})
                s5_viols.append({"error": _err_aux})

    def _proof_norm_turn(p_obj: Mapping[str, Any]) -> str | None:
        raw_ct = p_obj.get("current_turn_id")
        if not isinstance(raw_ct, str) or not raw_ct.strip():
            return None
        return _norm_turn(raw_ct.strip())

    # P0-R5-REM-1: Zero foreign-thread proofs & zero turn-less proofs on BOTH disk AND explicit inputs!
    for p_src_lbl, p_list in (("disk", disk_raw_proofs), ("explicit", explicit_raw_proofs)):
        for p_chk in p_list:
            if effective_prof_b_tid is not None and p_chk.get("thread_id") != effective_prof_b_tid:
                _err_ftp = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:foreign_thread_proof:{p_src_lbl}:{p_chk.get('thread_id')!r}"
                if p_src_lbl == "disk":
                    s2_violations.append({"error": _err_ftp})
                s3_viols.append({"error": _err_ftp})
                s5_viols.append({"error": _err_ftp})
                continue
            ct_chk = p_chk.get("current_turn_id")
            if not isinstance(ct_chk, str) or not ct_chk.strip():
                _err_mt = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{p_src_lbl}_proof_missing_turn_id"
                if p_src_lbl == "disk":
                    s2_violations.append({"error": _err_mt})
                s3_viols.append({"error": _err_mt})
                s5_viols.append({"error": _err_mt})

    # P1-R8-REM-2: Reject foreign-thread on-disk sidecar prompts/receipts anywhere under prof_b_dir!
    if effective_prof_b_tid is not None:
        for _sc_dir, _sc_p in sorted(disk_sidecar_prompt_by_dir.items()):
            if _sc_p["thread_id"] != effective_prof_b_tid:
                _err_ft = f"FOREIGN_THREAD_ON_DISK_SIDECAR_PROMPT:{_sc_p['thread_id']!r}"
                s2_violations.append({"error": _err_ft})
                s4_viols.append({"error": _err_ft})
        for _sc_dir, _sc_r in sorted(disk_sidecar_receipt_by_dir.items()):
            if _sc_r["thread_id"] != effective_prof_b_tid:
                _err_ft = f"FOREIGN_THREAD_ON_DISK_SIDECAR_RECEIPT:{_sc_r['thread_id']!r}"
                s2_violations.append({"error": _err_ft})
                s4_viols.append({"error": _err_ft})

    # P0-R5-REM-1: Per-run_dir disk turn cohesion (maps every audited run_dir to its exact audited turn; warmup runs/b0/ unaffected!)
    all_disk_run_dirs: set[Path] = (
        set(disk_proofs_by_dir.keys())
        | set(disk_audits_by_dir.keys())
        | disk_completions_present_dirs
        | disk_telemetry_present_dirs
        | set(disk_actual_req_files_by_dir.keys())
        | disk_streams_root_dirs
        | set(disk_sidecar_turns_by_dir.keys())
        | set(disk_sidecar_prompt_by_dir.keys())
        | set(disk_sidecar_receipt_by_dir.keys())
        | set(disk_corrupt_aux_by_dir.keys())
    )
    audited_run_dirs_by_turn: dict[str, set[Path]] = {}
    for run_d in sorted(all_disk_run_dirs):
        dir_turns: set[str] = set()
        for p_d in disk_proofs_by_dir.get(run_d, []):
            nt_d = _proof_norm_turn(p_d)
            if nt_d is not None:
                dir_turns.add(nt_d)
        for t_row in disk_telemetry_by_dir.get(run_d, []):
            t_ct = t_row.get("current_turn_id")
            if isinstance(t_ct, str) and t_ct.strip():
                dir_turns.add(_norm_turn(t_ct.strip()))
        for s_tid in disk_sidecar_turns_by_dir.get(run_d, set()):
            dir_turns.add(_norm_turn(s_tid))
        aud_hits = dir_turns & audited_turns
        if aud_hits:
            rel_rd = str(run_d.relative_to(pb_root)) if run_d != pb_root else "."
            if len(aud_hits) != 1 or dir_turns != aud_hits:
                _err_rtm = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:run_dir_turn_mismatch:{rel_rd}:{sorted(dir_turns)}"
                s2_violations.append({"error": _err_rtm})
                s3_viols.append({"error": _err_rtm})
                s5_viols.append({"error": _err_rtm})
            else:
                aud_t_dir = next(iter(aud_hits))
                audited_run_dirs_by_turn.setdefault(aud_t_dir, set()).add(run_d)

    # P0-R5-REM-1: Explicit b_on_proofs must belong strictly to audited_turns!
    if b_on_proofs is not None:
        for p_exp in explicit_raw_proofs:
            nt_exp = _proof_norm_turn(p_exp)
            if nt_exp is None or nt_exp not in audited_turns:
                s3_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:explicit_proof_outside_audited_turns:{nt_exp!r}"})
                s5_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:explicit_proof_outside_audited_turns:{nt_exp!r}"})

    def _safe_hashable(val: Any) -> Any:
        if val is None or isinstance(val, (str, int, float, bool)):
            return (type(val).__name__, val)
        return ("repr", repr(val))

    _PROOF_INTEGRITY_KEYS: tuple[str, ...] = (
        "thread_id",
        "current_turn_id",
        "outbound_dispatch_id",
        "final_outbound_sha256",
        "linearized_commit_seq",
        "attempt",
        "effective_wire_arm",
        "h8_verified",
    )
    _AUDIT_INTEGRITY_KEYS: tuple[str, ...] = (
        "event",
        "request_id",
        "outbound_dispatch_id",
        "forwarded_bytes_sha256",
        "linearized_commit_seq",
        "sequence",
        "attempt",
        "upstream_response_id",
        "http_status",
        "transport_error",
        "terminal_sse_status",
        "wire_write_state",
        "response_received",
        "complete_delivery",
        "delivery_status",
        "response_complete",
        "http_framing_complete",
        "upstream_eof",
        "bytes_received",
        "bytes_forwarded",
    )

    def _audit_row_fp(row: Mapping[str, Any]) -> tuple[tuple[str, Any], ...]:
        return tuple((k, _safe_hashable(row.get(k))) for k in _AUDIT_INTEGRITY_KEYS)

    # P0-R5-REM-2: Exact Explicit-vs-Disk Proof & Audited-run_dir Audit Equality!
    disk_audited_proofs = [
        p for p in disk_raw_proofs
        if _proof_matches_prof_b_thread(p) and (_proof_norm_turn(p) in audited_turns)
    ]
    exp_audited_proofs = [
        p for p in explicit_raw_proofs
        if _proof_matches_prof_b_thread(p) and (_proof_norm_turn(p) in audited_turns)
    ]
    disk_audited_dids: set[str] = {
        str(p["outbound_dispatch_id"]).strip()
        for p in disk_audited_proofs
        if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
    }
    exp_audited_dids: set[str] = {
        str(p["outbound_dispatch_id"]).strip()
        for p in exp_audited_proofs
        if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
    }
    # P0-R8-1: Official audit_5_surface_zero_leakage UNCONDITIONALLY requires on-disk proofs & HTTP audits under prof_b_dir!
    if not disk_raw_proofs:
        s2_violations.append({"error": "MISSING_ON_DISK_EVIDENCE:no_projection_proofs_under_prof_b_dir"})
        s3_viols.append({"error": "MISSING_ON_DISK_EVIDENCE:no_projection_proofs_under_prof_b_dir"})
        s5_viols.append({"error": "MISSING_ON_DISK_EVIDENCE:no_projection_proofs_under_prof_b_dir"})
    if not disk_raw_audit_rows:
        s2_violations.append({"error": "MISSING_ON_DISK_EVIDENCE:no_http_audit_under_prof_b_dir"})
        s5_viols.append({"error": "MISSING_ON_DISK_EVIDENCE:no_http_audit_under_prof_b_dir"})
    if not audited_turns:
        s2_violations.append({"error": "MISSING_ON_DISK_EVIDENCE:no_audited_turns_resolved"})
    if b_on_proofs is not None and not disk_audited_proofs:
        s2_violations.append({"error": "EXPLICIT_PROOFS_WITHOUT_ON_DISK_EVIDENCE"})
        s3_viols.append({"error": "EXPLICIT_PROOFS_WITHOUT_ON_DISK_EVIDENCE"})
        s5_viols.append({"error": "EXPLICIT_PROOFS_WITHOUT_ON_DISK_EVIDENCE"})
    if b_on_audit_records is not None and not disk_raw_audit_rows:
        s2_violations.append({"error": "EXPLICIT_AUDIT_WITHOUT_ON_DISK_EVIDENCE"})
        s5_viols.append({"error": "EXPLICIT_AUDIT_WITHOUT_ON_DISK_EVIDENCE"})

    if b_on_proofs is not None and disk_audited_proofs:
        disk_audited_shas = {
            str(p["final_outbound_sha256"]) for p in disk_audited_proofs if _is_hex64(p.get("final_outbound_sha256"))
        }
        exp_audited_shas = {
            str(p["final_outbound_sha256"]) for p in exp_audited_proofs if _is_hex64(p.get("final_outbound_sha256"))
        }
        disk_p_by_did = {
            str(p["outbound_dispatch_id"]).strip(): p
            for p in disk_audited_proofs
            if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
        }
        exp_p_by_did = {
            str(p["outbound_dispatch_id"]).strip(): p
            for p in exp_audited_proofs
            if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
        }
        proof_conflict = (
            disk_audited_dids != exp_audited_dids
            or disk_audited_shas != exp_audited_shas
            or len(disk_audited_proofs) != len(exp_audited_proofs)
        )
        if not proof_conflict:
            for d_did, d_p in disk_p_by_did.items():
                e_p = exp_p_by_did.get(d_did)
                if e_p is None or any(_safe_hashable(d_p.get(k)) != _safe_hashable(e_p.get(k)) for k in _PROOF_INTEGRITY_KEYS):
                    proof_conflict = True
                    break
        if proof_conflict:
            s3_viols.append({"error": "EXPLICIT_PROOFS_OMIT_OR_CONFLICT_DISK"})
            s5_viols.append({"error": "EXPLICIT_PROOFS_OMIT_OR_CONFLICT_DISK"})

    all_audited_run_dirs: set[Path] = set()
    for _rds in audited_run_dirs_by_turn.values():
        all_audited_run_dirs.update(_rds)
    all_audited_dids_union = disk_audited_dids | exp_audited_dids
    if b_on_audit_records is not None and disk_raw_audit_rows and (all_audited_run_dirs or all_audited_dids_union):
        _KEY_AUDIT_EVENTS = ("request_prepared", "transport_result", "v3_dispatch_completion_join")

        def _collect_key_audit_fps(rows: Sequence[Mapping[str, Any]]) -> Counter[Any]:
            fps: Counter[Any] = Counter()
            for r in rows:
                if r.get("event") in _KEY_AUDIT_EVENTS:
                    fps[_audit_row_fp(r)] += 1
            return fps

        def _collect_audited_audit_fps(rows: Sequence[Mapping[str, Any]], dids: set[str]) -> Counter[Any]:
            linked_rids: set[str] = set()
            for r in rows:
                ev = r.get("event")
                r_did = r.get("outbound_dispatch_id")
                if ev in ("request_prepared", "v3_dispatch_completion_join") and isinstance(r_did, str) and r_did.strip() in dids:
                    r_req = r.get("request_id")
                    if isinstance(r_req, str) and r_req.strip():
                        linked_rids.add(r_req.strip())
            fps: Counter[Any] = Counter()
            for r in rows:
                ev = r.get("event")
                if ev in ("request_prepared", "v3_dispatch_completion_join"):
                    r_did = r.get("outbound_dispatch_id")
                    if isinstance(r_did, str) and r_did.strip() in dids:
                        fps[_audit_row_fp(r)] += 1
                elif ev == "transport_result":
                    r_req = r.get("request_id")
                    if isinstance(r_req, str) and r_req.strip() in linked_rids:
                        fps[_audit_row_fp(r)] += 1
            return fps

        # Compare ALL rows from every audited turn's on-disk run_dir (unfiltered by proof dids -> catches deleted disk proof H-2B!)
        disk_aud_dir_rows = [r for rd in sorted(all_audited_run_dirs) for r in disk_audits_by_dir.get(rd, [])]
        if disk_aud_dir_rows:
            disk_dir_fps = _collect_key_audit_fps(disk_aud_dir_rows)
            exp_all_fps = _collect_key_audit_fps(explicit_raw_audit_rows)
            if exp_all_fps != disk_dir_fps:
                # Also allow caller passing extra non-audited Turn-0 rows alongside exact audited rows
                exp_aud_fps = _collect_audited_audit_fps(explicit_raw_audit_rows, all_audited_dids_union)
                if exp_aud_fps != disk_dir_fps:
                    s5_viols.append({"error": "EXPLICIT_AUDIT_OMITS_OR_CONFLICTS_DISK"})
        elif all_audited_dids_union:
            disk_audit_fps = _collect_audited_audit_fps(disk_raw_audit_rows, all_audited_dids_union)
            if disk_audit_fps:
                exp_audit_fps = _collect_audited_audit_fps(explicit_raw_audit_rows, all_audited_dids_union)
                if exp_audit_fps != disk_audit_fps:
                    s5_viols.append({"error": "EXPLICIT_AUDIT_OMITS_OR_CONFLICTS_DISK"})

    # P0-R5-REM-2: Run orphan-audit detection SEPARATELY on disk_raw_audit_rows vs disk_only_proof_dids
    # AND separately on explicit_raw_audit_rows vs active_only_proof_dids (NEVER unioning active + disk)!
    def _check_orphan_audit_rows(rows: Sequence[Mapping[str, Any]], proof_dids: set[str], src_lbl: str) -> None:
        known_prep_rids: set[str] = set()
        for r_any in rows:
            if r_any.get("event") == "request_prepared":
                r_did = r_any.get("outbound_dispatch_id")
                r_req = r_any.get("request_id")
                if isinstance(r_did, str) and r_did.strip() in proof_dids and isinstance(r_req, str) and r_req.strip():
                    known_prep_rids.add(r_req.strip())
        for r_any in rows:
            ev_any = r_any.get("event")
            if ev_any in ("request_prepared", "v3_dispatch_completion_join"):
                r_did = r_any.get("outbound_dispatch_id")
                if not isinstance(r_did, str) or not r_did.strip() or r_did.strip() not in proof_dids:
                    _err_oa = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:orphan_audit:{src_lbl}:{ev_any}:{r_did!r}"
                    if src_lbl == "disk" or src_lbl.startswith("disk_dir:"):
                        s2_violations.append({"error": _err_oa})
                    s3_viols.append({"error": _err_oa})
                    s5_viols.append({"error": _err_oa})
            elif ev_any == "transport_result":
                r_req = r_any.get("request_id")
                if not isinstance(r_req, str) or not r_req.strip() or r_req.strip() not in known_prep_rids:
                    _err_ot = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:orphan_transport_result:{src_lbl}:{r_req!r}"
                    if src_lbl == "disk" or src_lbl.startswith("disk_dir:"):
                        s2_violations.append({"error": _err_ot})
                    s5_viols.append({"error": _err_ot})

    disk_only_proof_dids: set[str] = {
        str(p["outbound_dispatch_id"]).strip()
        for p in disk_raw_proofs
        if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
    }
    active_only_proof_dids: set[str] = {
        str(p["outbound_dispatch_id"]).strip()
        for p in active_raw_proofs
        if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
    }
    if disk_raw_audit_rows:
        _check_orphan_audit_rows(disk_raw_audit_rows, disk_only_proof_dids, "disk")
    # P0-R5-REM-5: Local per-run_dir orphan-audit, 1..M attempt contiguity, and proof/audit DID parity!
    for run_d in sorted(all_disk_run_dirs):
        rel_rd = str(run_d.relative_to(pb_root)) if run_d != pb_root else "."
        dir_proofs = disk_proofs_by_dir.get(run_d, [])
        dir_audits = disk_audits_by_dir.get(run_d, [])
        dir_proof_dids: set[str] = {
            str(p["outbound_dispatch_id"]).strip()
            for p in dir_proofs
            if isinstance(p.get("outbound_dispatch_id"), str) and p["outbound_dispatch_id"].strip()
        }
        if dir_audits:
            _check_orphan_audit_rows(dir_audits, dir_proof_dids, f"disk_dir:{rel_rd}")
        if dir_proofs:
            dir_attempts = sorted(p["attempt"] for p in dir_proofs if _is_pos_int(p.get("attempt")))
            if dir_attempts != list(range(1, len(dir_proofs) + 1)):
                _err_nc = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:disk_dir:{rel_rd}:non_contiguous_attempt_seq:{dir_attempts}"
                s2_violations.append({"error": _err_nc})
                s3_viols.append({"error": _err_nc})
                s5_viols.append({"error": _err_nc})
            dir_audit_dids: set[str] = {
                str(r["outbound_dispatch_id"]).strip()
                for r in dir_audits
                if r.get("event") in ("request_prepared", "v3_dispatch_completion_join")
                and isinstance(r.get("outbound_dispatch_id"), str)
                and r["outbound_dispatch_id"].strip()
            }
            if dir_proof_dids != dir_audit_dids:
                _err_pa = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:disk_dir:{rel_rd}:proof_audit_did_mismatch"
                s2_violations.append({"error": _err_pa})
                s3_viols.append({"error": _err_pa})
                s5_viols.append({"error": _err_pa})
    if b_on_audit_records is not None and explicit_raw_audit_rows:
        _check_orphan_audit_rows(explicit_raw_audit_rows, active_only_proof_dids, "explicit")
    elif b_on_proofs is not None and all_audited_run_dirs:
        # When explicit b_on_proofs is passed without explicit audits, verify audited run_dir audit rows against active_only_proof_dids
        aud_dir_rows_chk = [r for rd in sorted(all_audited_run_dirs) for r in disk_audits_by_dir.get(rd, [])]
        if aud_dir_rows_chk:
            _check_orphan_audit_rows(aud_dir_rows_chk, active_only_proof_dids, "audited_run_dir")

    # P0-R5-REM-1: Per-audit-sequence turn cohesion for explicit b_on_audit_records!
    if b_on_audit_records is not None and explicit_audit_seqs:
        active_did_to_turn: dict[str, str] = {}
        for p_a in active_raw_proofs:
            d_a = p_a.get("outbound_dispatch_id")
            nt_a = _proof_norm_turn(p_a)
            if isinstance(d_a, str) and d_a.strip() and nt_a is not None:
                active_did_to_turn[d_a.strip()] = nt_a
        for s_idx, seq_rows in enumerate(explicit_audit_seqs):
            seq_dids = {
                str(r["outbound_dispatch_id"]).strip()
                for r in seq_rows
                if r.get("event") in ("request_prepared", "v3_dispatch_completion_join")
                and isinstance(r.get("outbound_dispatch_id"), str)
                and r["outbound_dispatch_id"].strip()
            }
            seq_turns = {active_did_to_turn.get(d) for d in seq_dids}
            if any(t in audited_turns for t in seq_turns):
                if any(t is None or t not in audited_turns for t in seq_turns):
                    s5_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:explicit_audit_seq_foreign_turn:{s_idx}:{sorted(str(t) for t in seq_turns)}"})

    # Detect duplicate outbound_dispatch_id across active proofs for prof_b_thread_id
    active_prof_b_proofs = [p for p in active_raw_proofs if _proof_matches_prof_b_thread(p)]
    active_did_counts: Counter[str] = Counter()
    for p_obj in active_prof_b_proofs:
        d_raw = p_obj.get("outbound_dispatch_id")
        if isinstance(d_raw, str) and d_raw.strip():
            active_did_counts[d_raw.strip()] += 1
    duplicate_active_dids = {d for d, cnt in active_did_counts.items() if cnt > 1}

    # Validate EVERY join across active_prof_b_proofs to detect global req_id / up_rid collisions AND keep non-audited
    # turns (e.g., Turn-0 warmup) indexed in verified_b_on_turns_by_resp so Turn-0 substitutions fail CROSS_SURFACE_TURN_ID_MISMATCH!
    verified_b_on_response_ids: set[str] = set()
    verified_b_on_resp_by_turn: dict[str, set[str]] = {}
    verified_b_on_turns_by_resp: dict[str, set[str]] = {}
    req_id_to_dids: dict[str, set[str]] = {}
    up_rid_to_dids: dict[str, set[str]] = {}
    raw_join_results_by_did: dict[str, tuple[bool, dict[str, Any], Mapping[str, Any]]] = {}

    for p_obj in active_prof_b_proofs:
        d_raw = p_obj.get("outbound_dispatch_id")
        if not isinstance(d_raw, str) or not d_raw.strip() or d_raw.strip() in duplicate_active_dids:
            continue
        did_s = d_raw.strip()
        p_sha = p_obj.get("final_outbound_sha256")
        if (
            p_obj.get("effective_wire_arm") != "on"
            or p_obj.get("h8_verified") is not True
            or not _is_hex64(p_sha)
            or not _is_pos_int(p_obj.get("attempt"))
            or type(p_obj.get("linearized_commit_seq")) is not int
        ):
            raw_join_results_by_did[did_s] = (False, {"error": "INVALID_PROOF_FIELDS"}, p_obj)
            continue
        join_ok, join_info = _verify_unique_http200_sse_join(
            active_raw_audit_rows,
            did_s,
            str(p_sha),
            p_obj.get("linearized_commit_seq"),
            expected_attempt=p_obj.get("attempt"),
            require_attempt_order=True,
        )
        raw_join_results_by_did[did_s] = (join_ok, join_info, p_obj)
        if join_ok:
            req_id_to_dids.setdefault(str(join_info["request_id"]).strip(), set()).add(did_s)
            up_rid_to_dids.setdefault(str(join_info["upstream_response_id"]).strip(), set()).add(did_s)

    for did_s, (join_ok, join_info, p_obj) in raw_join_results_by_did.items():
        if not join_ok:
            continue
        req_id_v = str(join_info["request_id"]).strip()
        up_rid_v = str(join_info["upstream_response_id"]).strip()
        if len(req_id_to_dids.get(req_id_v, set())) != 1 or len(up_rid_to_dids.get(up_rid_v, set())) != 1:
            continue
        raw_ct = p_obj.get("current_turn_id")
        if isinstance(raw_ct, str) and raw_ct.strip():
            ct_s = raw_ct.strip()
            verified_b_on_response_ids.add(up_rid_v)
            verified_b_on_resp_by_turn.setdefault(ct_s, set()).add(up_rid_v)
            verified_b_on_turns_by_resp.setdefault(up_rid_v, set()).add(ct_s)

    # P1-R10-3: Independent pure-disk dispatch/join integrity verification (STRICTLY over disk_raw_proofs & disk_raw_audit_rows,
    # NEVER overwritten by caller-supplied explicit b_on_proofs / b_on_audit_records)!
    disk_prof_b_proofs = [p for p in disk_raw_proofs if _proof_matches_prof_b_thread(p)]
    disk_did_counts: Counter[str] = Counter()
    for dp_obj in disk_prof_b_proofs:
        dd_raw = dp_obj.get("outbound_dispatch_id")
        if isinstance(dd_raw, str) and dd_raw.strip():
            disk_did_counts[dd_raw.strip()] += 1
    duplicate_disk_dids = {d for d, cnt in disk_did_counts.items() if cnt > 1}
    disk_req_id_to_dids: dict[str, set[str]] = {}
    disk_up_rid_to_dids: dict[str, set[str]] = {}
    disk_raw_join_results_by_did: dict[str, tuple[bool, dict[str, Any], Mapping[str, Any]]] = {}
    for dp_obj in disk_prof_b_proofs:
        dd_raw = dp_obj.get("outbound_dispatch_id")
        if not isinstance(dd_raw, str) or not dd_raw.strip() or dd_raw.strip() in duplicate_disk_dids:
            continue
        dd_s = dd_raw.strip()
        dp_sha = dp_obj.get("final_outbound_sha256")
        if (
            dp_obj.get("effective_wire_arm") != "on"
            or dp_obj.get("h8_verified") is not True
            or not _is_hex64(dp_sha)
            or not _is_pos_int(dp_obj.get("attempt"))
            or type(dp_obj.get("linearized_commit_seq")) is not int
        ):
            disk_raw_join_results_by_did[dd_s] = (False, {"error": "INVALID_PROOF_FIELDS"}, dp_obj)
            continue
        d_join_ok, d_join_info = _verify_unique_http200_sse_join(
            disk_raw_audit_rows,
            dd_s,
            str(dp_sha),
            dp_obj.get("linearized_commit_seq"),
            expected_attempt=dp_obj.get("attempt"),
            require_attempt_order=True,
        )
        disk_raw_join_results_by_did[dd_s] = (d_join_ok, d_join_info, dp_obj)
        if d_join_ok:
            disk_req_id_to_dids.setdefault(str(d_join_info["request_id"]).strip(), set()).add(dd_s)
            disk_up_rid_to_dids.setdefault(str(d_join_info["upstream_response_id"]).strip(), set()).add(dd_s)

    # P1-R10-REM-3: Check ALL pure-disk proofs & HTTP joins globally (including non-audited / warmup runs/b0/)!
    for _dup_dd in sorted(duplicate_disk_dids):
        _err_gdd = f"ON_DISK_DISPATCH_INTEGRITY_ERROR:global:duplicate_dispatch_id:{_dup_dd}"
        s2_violations.append({"error": _err_gdd})
        s3_viols.append({"error": _err_gdd})
        s5_viols.append({"error": _err_gdd})
    for _dp_g in disk_prof_b_proofs:
        _dd_g_raw = _dp_g.get("outbound_dispatch_id")
        if not isinstance(_dd_g_raw, str) or not _dd_g_raw.strip():
            _err_gmd = "ON_DISK_DISPATCH_INTEGRITY_ERROR:global:missing_dispatch_id"
            s2_violations.append({"error": _err_gmd})
            s3_viols.append({"error": _err_gmd})
            s5_viols.append({"error": _err_gmd})
    for _dd_g, (_dj_ok_g, _dj_info_g, _dp_o_g) in sorted(disk_raw_join_results_by_did.items()):
        _g_err_msg: str | None = None
        if not _dj_ok_g:
            _g_err_msg = f"ON_DISK_DISPATCH_INTEGRITY_ERROR:global:{_dd_g}:{_dj_info_g.get('error', 'JOIN_FAILED')}"
        elif (
            len(disk_req_id_to_dids.get(str(_dj_info_g["request_id"]).strip(), set())) != 1
            or len(disk_up_rid_to_dids.get(str(_dj_info_g["upstream_response_id"]).strip(), set())) != 1
        ):
            _g_err_msg = f"ON_DISK_DISPATCH_INTEGRITY_ERROR:global:{_dd_g}:duplicate_req_or_resp_id"
        elif verified_tip_data is not None and (
            type(_dp_o_g.get("linearized_commit_seq")) is not int
            or int(_dp_o_g["linearized_commit_seq"]) < 1
            or int(_dp_o_g["linearized_commit_seq"]) > int(verified_tip_data["commit_seq"])
        ):
            _g_err_msg = f"ON_DISK_DISPATCH_INTEGRITY_ERROR:global:{_dd_g}:commit_seq_out_of_range"
        if _g_err_msg is not None:
            s2_violations.append({"error": _g_err_msg})
            s3_viols.append({"error": _g_err_msg})
            s5_viols.append({"error": _g_err_msg})

    disk_audited_proofs_by_turn: dict[str, list[Mapping[str, Any]]] = {}
    for dp_obj in disk_prof_b_proofs:
        d_nt = _proof_norm_turn(dp_obj)
        if d_nt is not None and d_nt in audited_turns:
            disk_audited_proofs_by_turn.setdefault(d_nt, []).append(dp_obj)

    # Validate EVERY audited turn's complete dispatch universe (ZERO silent dropping!) + P0-R5-3/REM-3 strict 1..K contiguity & auxiliary cross-check!
    audited_proofs_by_turn: dict[str, list[Mapping[str, Any]]] = {}
    for p_obj in active_prof_b_proofs:
        nt = _proof_norm_turn(p_obj)
        if nt is not None and nt in audited_turns:
            audited_proofs_by_turn.setdefault(nt, []).append(p_obj)

    def _parse_sidecar_raw_sse_events(raw_bytes: bytes) -> list[Any]:
        return parse_sidecar_raw_sse_events_strict(raw_bytes)

    def _verify_sidecar_receipt_against_tip(
        r_chk: Mapping[str, Any],
        *,
        prompt_seg_texts: frozenset[str] | None = None,
        prompt_seg_map: Mapping[str, str] | None = None,
        prompt_alias_sha: str | None = None,
        prompt_alias_entries: Sequence[Mapping[str, Any]] | None = None,
        prompt_catalog_payload: Mapping[str, Any] | None = None,
        prompt_metadata: Mapping[str, str] | None = None,
        native_events_bytes_list: Sequence[bytes] | None = None,
        raw_sse_bytes: bytes | None = None,
    ) -> bool:
        if verified_tip_data is None:
            return True
        tip_cseq_v = int(verified_tip_data["commit_seq"])
        tip_dreg = verified_tip_data["dispatch_registry"]
        tip_jevs = verified_tip_data["journal_events"]
        tip_objs = verified_tip_data["objects"]
        tip_preqs = verified_tip_data["pending_requests"]
        tip_local_ledger = verified_tip_data["local_auth_ledger"]
        r_cseq_v = r_chk.get("commit_seq")
        if type(r_cseq_v) is not int or r_cseq_v < 1 or r_cseq_v > tip_cseq_v:
            return False
        dkey_v = r_chk.get("dispatch_key") or f"{r_chk['thread_id']}|{r_chk['turn_id']}|{r_chk['sidecar_channel']}"
        dreg_ent = tip_dreg.get(dkey_v)
        if not isinstance(dreg_ent, Mapping):
            return False
        dreg_it = dreg_ent.get("integrity_tuple")
        dreg_rec = dreg_ent.get("receipt")
        if (
            not isinstance(dreg_it, Mapping)
            or not isinstance(dreg_rec, Mapping)
            or dreg_it.get("raw_input_sha256") != r_chk["raw_input_sha256"]
            or dreg_it.get("segment_catalog_sha256") != r_chk["segment_catalog_sha256"]
            or dreg_it.get("alias_snapshot_sha256") != r_chk["alias_snapshot_sha256"]
            or dreg_it.get("protocol_version") != PROTOCOL_VERSION
            or dreg_it.get("contract_sha256") != PROTOCOL_V3_CONTRACT_SHA256
            or dreg_it.get("segmenter_version") != SEGMENTER_VERSION
            or dreg_rec.get("dispatch_key") != dkey_v
            or dreg_rec.get("commit_seq") != r_cseq_v
            or dreg_rec.get("created_object_ids") != r_chk["created_object_ids"]
            or dreg_rec.get("created_request_ids") != r_chk["created_request_ids"]
        ):
            return False
        start_evs = [
            ev
            for ev in tip_jevs
            if isinstance(ev, Mapping)
            and ev.get("event") == "SIDECAR_DISPATCH_STARTED"
            and ev.get("dispatch_key") == dkey_v
            and type(ev.get("commit_seq")) is int
            and ev["commit_seq"] < r_cseq_v
        ]
        if len(start_evs) != 1:
            return False
        start_seq = int(start_evs[0]["commit_seq"])
        # P0-R11-2 + P0-R11-REM-1: Deterministically reconstruct the exact AliasSnapshot active at start_seq and verify
        # it matches BOTH r_chk["alias_snapshot_sha256"] AND <uaea.v3_alias_snapshot> from goal-sidecar-v3-prompt.json!
        if (
            prompt_alias_sha is None
            or prompt_alias_sha != r_chk["alias_snapshot_sha256"]
            or prompt_alias_entries is None
            or prompt_catalog_payload is None
        ):
            return False
        heads_at_start: list[tuple[str, Mapping[str, Any], str]] = []
        cons_at_start: list[tuple[str, Mapping[str, Any], str]] = []
        shelves_at_start: list[tuple[str, Mapping[str, Any], str]] = []
        for oid_s in sorted(tip_objs.keys()):
            obj_s = tip_objs[oid_s]
            if not isinstance(obj_s, Mapping):
                return False
            op_s = obj_s.get("op")
            conf_seq_s: int | None = None
            if op_s in ("promote_cross_session", "pin_direct", "constraint_replace", "head_supersede", "head_shelve", "shelf_reopen"):
                conf_seq_s = int(obj_s["created_commit_seq"])
            else:
                prom_seqs = [
                    int(l_e["commit_seq"])
                    for l_e in tip_local_ledger.values()
                    if isinstance(l_e, Mapping)
                    and isinstance(l_e.get("ticket"), Mapping)
                    and l_e["ticket"].get("authorized_op") == "promote_session"
                    and l_e["ticket"].get("target_object_id") == oid_s
                ]
                if prom_seqs:
                    conf_seq_s = min(prom_seqs)
            if conf_seq_s is None or conf_seq_s >= start_seq:
                continue
            if obj_s.get("bound_target_thread_id") != prof_b_thread_id:
                continue
            if op_s != "promote_cross_session" and obj_s.get("source_thread_id") != prof_b_thread_id:
                continue
            if obj_s.get("state") == "WITHDRAWN_OR_EXPIRED" and int(obj_s["updated_commit_seq"]) <= start_seq:
                continue
            if int(obj_s["updated_commit_seq"]) < start_seq:
                ver_at_start = str(obj_s["version_sha256"])
            else:
                later_tkts = [
                    (int(l_e["commit_seq"]), l_e["ticket"])
                    for l_e in tip_local_ledger.values()
                    if isinstance(l_e, Mapping)
                    and isinstance(l_e.get("ticket"), Mapping)
                    and type(l_e.get("commit_seq")) is int
                    and int(l_e["commit_seq"]) > start_seq
                    and l_e["ticket"].get("target_object_id") == oid_s
                    and _is_hex64(l_e["ticket"].get("target_version_sha256"))
                ]
                if later_tkts:
                    later_tkts.sort(key=lambda pair: pair[0])
                    ver_at_start = str(later_tkts[0][1]["target_version_sha256"])
                elif (
                    obj_s.get("state") == "WITHDRAWN_OR_EXPIRED"
                    and obj_s.get("withdrawal_reason") in ("turn_horizon_expired", "artifact_scope_closed")
                ):
                    # P1-R11-REM-3: Reconstruct exact pre-expiry version when a confirmed "turn"/"artifact" anchor
                    # was auto-expired after start_seq without a local_auth_ledger ticket!
                    pre_exp = dict(obj_s)
                    pre_exp["state"] = "AUTHORIZED_CROSS_SESSION" if op_s == "promote_cross_session" else "AUTHORIZED_SESSION"
                    pre_exp["projection_eligibility"] = "confirmed_authoritative"
                    pre_exp["withdrawal_reason"] = None
                    pre_exp["updated_commit_seq"] = conf_seq_s
                    ver_at_start = compute_object_version_sha256(pre_exp)
                else:
                    return False
            ot_s = obj_s.get("object_type")
            if ot_s == "head":
                heads_at_start.append((oid_s, obj_s, ver_at_start))
            elif ot_s == "constraint":
                cons_at_start.append((oid_s, obj_s, ver_at_start))
            elif ot_s == "shelf":
                shelves_at_start.append((oid_s, obj_s, ver_at_start))
        # P0-R11-REM-2: Exact _conf_sort_key parity with projection_v3.py:509-515
        # (cross-session anchors first, then created_commit_seq ASC, then object_id ASC)!
        def _snap_sort_key(it: tuple[str, Mapping[str, Any], str]) -> tuple[int, int, str]:
            return (0 if it[1].get("op") == "promote_cross_session" else 1, int(it[1]["created_commit_seq"]), it[0])

        heads_at_start.sort(key=_snap_sort_key)
        cons_at_start.sort(key=_snap_sort_key)
        shelves_at_start.sort(key=_snap_sort_key)
        targets_at_start: list[AliasTarget] = []
        for idx_h, (oid_h, obj_h, ver_h) in enumerate(heads_at_start, start=1):
            targets_at_start.append(
                AliasTarget(
                    alias=f"H{idx_h}",
                    object_type="head",
                    object_id=oid_h,
                    version_sha256=ver_h,
                    projection_eligibility="confirmed_authoritative",
                    lifecycle_horizon=str(obj_h.get("lifecycle_horizon", "open")),
                )
            )
        for idx_c, (oid_c_a, obj_c_a, ver_c_a) in enumerate(cons_at_start, start=1):
            targets_at_start.append(
                AliasTarget(
                    alias=f"C{idx_c}",
                    object_type="constraint",
                    object_id=oid_c_a,
                    version_sha256=ver_c_a,
                    projection_eligibility="confirmed_authoritative",
                    lifecycle_horizon=str(obj_c_a.get("lifecycle_horizon", "open")),
                )
            )
        for idx_s, (oid_s_a, obj_s_a, ver_s_a) in enumerate(shelves_at_start, start=1):
            targets_at_start.append(
                AliasTarget(
                    alias=f"S{idx_s}",
                    object_type="shelf",
                    object_id=oid_s_a,
                    version_sha256=ver_s_a,
                    projection_eligibility="confirmed_authoritative",
                    lifecycle_horizon=str(obj_s_a.get("lifecycle_horizon", "open")),
                )
            )
        reconstructed_snap = AliasSnapshot.from_targets(targets_at_start)
        if reconstructed_snap.alias_snapshot_sha256 != r_chk["alias_snapshot_sha256"]:
            return False
        if prompt_alias_entries is not None:
            expected_prompt_aliases: list[dict[str, Any]] = []
            for a_key in sorted(reconstructed_snap.entries):
                t_ent = reconstructed_snap.entries[a_key]
                o_ent = tip_objs.get(t_ent.object_id)
                exp_a: dict[str, Any] = {
                    "alias": t_ent.alias,
                    "object_type": t_ent.object_type,
                    "lifecycle_horizon": t_ent.lifecycle_horizon,
                }
                if isinstance(o_ent, Mapping) and isinstance(o_ent.get("text"), str):
                    exp_a["text"] = o_ent["text"]
                expected_prompt_aliases.append(exp_a)
            if [dict(x) for x in prompt_alias_entries] != expected_prompt_aliases:
                return False
        oid_to_alias_at_start: dict[str, str] = {
            t_ent.object_id: t_ent.alias for t_ent in reconstructed_snap.entries.values()
        }
        # P0-R10-REM-1 (2C) + P0-R11-REM-1 (2_4) + P0-R11-REM2-1 (4A/4B): Unconditionally require local on-disk
        # app-server-events.jsonl for EVERY sidecar receipt (including total_ops == 0 and status == "rejected"),
        # extract matched raw_user_bytes, run segment_raw_input(raw_user_bytes) in-memory, and verify prompt
        # <uaea.v3_segment_catalog> matches canonical sidecar_v3.py:149-179 payload 100% identically!
        nat_list_v = list(native_events_bytes_list) if native_events_bytes_list else []
        if not nat_list_v:
            return False
        matched_raw_u_bytes: bytes | None = None
        for nb in nat_list_v:
            matched_raw_u_bytes = _find_matching_native_user_bytes(
                nb, r_chk["thread_id"], r_chk["turn_id"], r_chk["raw_input_sha256"]
            )
            if matched_raw_u_bytes is not None:
                break
        if matched_raw_u_bytes is None:
            return False
        try:
            real_cat = segment_raw_input(matched_raw_u_bytes)
        except Exception:
            return False
        if real_cat.segment_catalog_sha256 != r_chk["segment_catalog_sha256"]:
            return False
        expected_cat_payload = {
            "schema": "uaea.v3_segment_catalog",
            "segmenter_version": real_cat.segmenter_version,
            "segment_catalog_sha256": real_cat.segment_catalog_sha256,
            "omitted_middle_count": len(real_cat.segments) - len(real_cat.visible_seg_ids),
            "segments": [
                {
                    "seg_id": seg.seg_id,
                    "paragraph_id": seg.paragraph_id,
                    "segment_kind": seg.segment_kind,
                    "boundary_confidence": seg.boundary_confidence,
                    "byte_length": seg.raw_byte_end - seg.raw_byte_start,
                    "text": seg.text,
                }
                for seg in real_cat.visible_segments()
            ],
        }
        if dict(prompt_catalog_payload) != expected_cat_payload:
            return False
        # P0-PHASE-A-2: Unconditionally bind on-disk goal-sidecar-v3-raw-response.sse bytes + parsed SSE
        # against receipt sidecar_raw_response_sha256, response_id, proposal_sha256 / error_code, & tip!
        if raw_sse_bytes is None or _sha256_hex(raw_sse_bytes) != r_chk["sidecar_raw_response_sha256"]:
            return False
        rec_cap_mode = r_chk.get("raw_response_capture_mode")
        if not allow_synthesized_sidecar_raw_capture and rec_cap_mode not in (None, V3_RAW_CAPTURE_VERBATIM_HTTP):
            return False
        raw_evs = _parse_sidecar_raw_sse_events(raw_sse_bytes)
        raw_gate = validate_sidecar_sse_completion_with_harmony_fallback(raw_evs)
        expected_sse_meta = expected_v3_sidecar_metadata(
            thread_id=r_chk["thread_id"],
            turn_id=r_chk["turn_id"],
            segment_catalog_sha256=r_chk["segment_catalog_sha256"],
            alias_snapshot_sha256=r_chk["alias_snapshot_sha256"],
            sidecar_channel=r_chk["sidecar_channel"],
            grounding_version=(prompt_metadata.get("grounding_version") if isinstance(prompt_metadata, Mapping) else None),
        )
        if r_chk["status"] == "committed":
            if not raw_gate.complete or raw_gate.assistant_text_bytes is None:
                return False
            rec_rid = r_chk.get("response_id")
            if not isinstance(rec_rid, str) or not rec_rid:
                return False
            sse_bind = verify_sidecar_sse_response_binding(
                sse_events=raw_evs,
                expected_metadata=expected_sse_meta,
                expected_response_id=rec_rid,
                require_echoed_metadata=not allow_non_echoing_sidecar_adapter,
            )
            if not sse_bind.valid or sse_bind.response_id != raw_gate.response_id:
                return False
            rec_echo_st = r_chk.get("upstream_metadata_echo_status")
            if sse_bind.upstream_metadata_echo_status == V3_UPSTREAM_METADATA_ECHO_VERIFIED:
                if rec_echo_st is not None and rec_echo_st != V3_UPSTREAM_METADATA_ECHO_VERIFIED:
                    return False
            else:
                if not allow_non_echoing_sidecar_adapter or rec_echo_st != sse_bind.upstream_metadata_echo_status:
                    return False
            raw_val = validate_v3_proposal(
                raw_gate.assistant_text_bytes, catalog=real_cat, alias_snapshot=reconstructed_snap
            )
            if not raw_val.valid or raw_val.proposal_sha256 != r_chk["proposal_sha256"]:
                return False
            if (
                dreg_ent.get("status") != "COMMITTED"
                or dreg_rec.get("proposal_sha256") != r_chk["proposal_sha256"]
                or not any(
                    isinstance(ev, Mapping)
                    and ev.get("event") == "SIDECAR_PROPOSAL_COMMITTED"
                    and ev.get("dispatch_key") == dkey_v
                    and ev.get("commit_seq") == r_cseq_v
                    and ev.get("proposal_sha256") == r_chk["proposal_sha256"]
                    and ev.get("created_object_ids") == r_chk["created_object_ids"]
                    and ev.get("created_request_ids") == r_chk["created_request_ids"]
                    for ev in tip_jevs
                )
            ):
                return False
            # P0-R9-3RD-2/3 + P0-R10-2 + P0-R10-REM-1 + P0-R11-2: Unconditional cryptographic ID derivation, catalog (seg_id, text),
            # target type/version, mandatory on-disk app-server-events.jsonl, full 26-field SegmentOriginProof verification,
            # AND canonical reconstructed proposal_sha256 recomputation matching protocol.py:594-603!
            c_oids = r_chk["created_object_ids"]
            c_rids = r_chk["created_request_ids"]
            if len(set(c_oids)) != len(c_oids) or len(set(c_rids)) != len(c_rids):
                return False
            total_ops = len(c_oids) + len(c_rids)
            if total_ops > MAX_OPS:
                return False
            if total_ops > 0 and not nat_list_v:
                return False
            _ops_need_src = frozenset({"head_supersede", "constraint_replace", "head_shelve"})
            _preq_target_types: dict[str, str] = {
                "head_supersede": "head",
                "head_shelve": "head",
                "constraint_replace": "constraint",
                "constraint_revoke": "constraint",
                "shelf_reopen": "shelf",
            }
            slot_ops: dict[int, dict[str, Any]] = {}
            for oid_c in c_oids:
                obj_c = tip_objs.get(oid_c)
                if not isinstance(obj_c, Mapping):
                    return False
                if obj_c.get("created_commit_seq") != r_cseq_v:
                    return False
                # Sidecar-created objects NEVER carry an operator_canonical_label override!
                if obj_c.get("operator_canonical_label") is not None:
                    return False
                if obj_c.get("state") == "UNCONFIRMED_LOCAL" and obj_c.get("auth_id") is not None:
                    return False
                otype_c = obj_c.get("object_type")
                csha_c = obj_c.get("content_sha256")
                if not isinstance(otype_c, str) or not _is_hex64(csha_c):
                    return False
                matched_oid_idxs = [
                    op_i
                    for op_i in range(total_ops)
                    if oid_c == derive_object_id(f"{otype_c}:{r_chk['thread_id']}:{r_chk['turn_id']}:{op_i}:{csha_c}")
                ]
                if len(matched_oid_idxs) != 1 or matched_oid_idxs[0] in slot_ops:
                    return False
                op_idx_c = matched_oid_idxs[0]
                if prompt_seg_texts is not None and obj_c.get("text") not in prompt_seg_texts:
                    return False
                if obj_c.get("origin_proof") is None:
                    return False
                try:
                    p_op_c = SegmentOriginProof.from_dict(obj_c["origin_proof"])
                except Exception:
                    return False
                if (
                    p_op_c.proof_digest_sha256() != obj_c.get("source_provenance_sha256")
                    or p_op_c.seg_sha256 != csha_c
                    or p_op_c.source_thread_id != r_chk["thread_id"]
                    or (prof_b_thread_id is not None and p_op_c.source_thread_id != prof_b_thread_id)
                    or p_op_c.source_event_turn_id != r_chk["turn_id"]
                    or p_op_c.raw_input_sha256 != r_chk["raw_input_sha256"]
                    or p_op_c.segment_catalog_sha256 != r_chk["segment_catalog_sha256"]
                    or not _verify_local_origin_proof_26_fields(p_op_c, nat_list_v, ctrl_root_path=ctrl_root_global)
                ):
                    return False
                if prompt_seg_map is not None and prompt_seg_map.get(p_op_c.seg_id) != obj_c.get("text"):
                    return False
                # P0-R12-1: Strictly reconstruct protocol-legal ops ONLY (ZERO None-valued optional keys!).
                obj_op_name = obj_c.get("op")
                if obj_op_name == "head_propose" and otype_c == "head":
                    h_val = obj_c.get("lifecycle_horizon")
                    if h_val not in ("turn", "artifact", "open"):
                        return False
                    slot_ops[op_idx_c] = {"op": "head_propose", "horizon": h_val, "source_seg_id": p_op_c.seg_id}
                elif obj_op_name == "constraint_add" and otype_c == "constraint":
                    ps_val = obj_c.get("proposed_scope")
                    if ps_val not in ("turn_only", "session_only", "cross_session"):
                        return False
                    slot_ops[op_idx_c] = {"op": "constraint_add", "source_seg_id": p_op_c.seg_id, "proposed_scope": ps_val}
                elif obj_op_name == "shelve" and otype_c == "shelf":
                    slot_ops[op_idx_c] = {"op": "shelve", "source_seg_id": p_op_c.seg_id}
                else:
                    return False
            for rid_c in c_rids:
                preq_c = tip_preqs.get(rid_c)
                if not isinstance(preq_c, Mapping):
                    return False
                matched_rid_idxs = [
                    op_i
                    for op_i in range(total_ops)
                    if rid_c == "req_" + _sha256_hex(f"{dkey_v}:{op_i}:{r_chk['proposal_sha256']}".encode("utf-8"))[:24]
                ]
                if len(matched_rid_idxs) != 1 or matched_rid_idxs[0] in slot_ops:
                    return False
                op_idx_r = matched_rid_idxs[0]
                p_op_r = preq_c.get("authorized_op")
                exp_tt_r = _preq_target_types.get(p_op_r) if isinstance(p_op_r, str) else None
                tgt_oid_r = preq_c.get("target_object_id")
                tgt_o_r = tip_objs.get(tgt_oid_r) if isinstance(tgt_oid_r, str) else None
                tgt_alias_r = oid_to_alias_at_start.get(tgt_oid_r) if isinstance(tgt_oid_r, str) else None
                tgt_snap_ent = reconstructed_snap.entries.get(tgt_alias_r) if tgt_alias_r is not None else None
                if (
                    preq_c.get("turn_id") != r_chk["turn_id"]
                    or preq_c.get("raw_input_sha256") != r_chk["raw_input_sha256"]
                    or preq_c.get("segment_catalog_sha256") != r_chk["segment_catalog_sha256"]
                    or preq_c.get("proposal_sha256") != r_chk["proposal_sha256"]
                    or preq_c.get("created_commit_seq") != r_cseq_v
                    or exp_tt_r is None
                    or not isinstance(tgt_o_r, Mapping)
                    or tgt_alias_r is None
                    or tgt_snap_ent is None
                    or preq_c.get("target_object_type") != exp_tt_r
                    or tgt_o_r.get("object_type") != exp_tt_r
                    or tgt_snap_ent.object_type != exp_tt_r
                    or not _is_hex64(preq_c.get("target_version_sha256"))
                    or preq_c.get("target_version_sha256") != tgt_snap_ent.version_sha256
                ):
                    return False
                trg_seg = preq_c.get("trigger_seg")
                src_seg = preq_c.get("source_seg")
                if not isinstance(trg_seg, Mapping):
                    return False
                if p_op_r in _ops_need_src and not isinstance(src_seg, Mapping):
                    return False
                if p_op_r not in _ops_need_src and src_seg is not None:
                    return False
                for seg_m in (trg_seg, src_seg):
                    if seg_m is None:
                        continue
                    seg_id_m = seg_m.get("seg_id")
                    if not isinstance(seg_id_m, str) or not seg_id_m.startswith("U"):
                        return False
                    if prompt_seg_map is not None:
                        if prompt_seg_map.get(seg_id_m) != seg_m.get("text"):
                            return False
                    elif prompt_seg_texts is not None and seg_m.get("text") not in prompt_seg_texts:
                        return False
                    if seg_m.get("origin_proof") is None:
                        return False
                    try:
                        p_op_s = SegmentOriginProof.from_dict(seg_m["origin_proof"])
                    except Exception:
                        return False
                    if (
                        p_op_s.proof_digest_sha256() != seg_m.get("source_provenance_sha256")
                        or p_op_s.seg_sha256 != seg_m.get("content_sha256")
                        or p_op_s.seg_id != seg_id_m
                        or p_op_s.source_thread_id != r_chk["thread_id"]
                        or (prof_b_thread_id is not None and p_op_s.source_thread_id != prof_b_thread_id)
                        or p_op_s.source_event_turn_id != r_chk["turn_id"]
                        or p_op_s.raw_input_sha256 != r_chk["raw_input_sha256"]
                        or p_op_s.segment_catalog_sha256 != r_chk["segment_catalog_sha256"]
                        or not _verify_local_origin_proof_26_fields(p_op_s, nat_list_v, ctrl_root_path=ctrl_root_global)
                    ):
                        return False
                if p_op_r == "head_supersede":
                    ph_val = preq_c.get("proposed_horizon")
                    if ph_val not in ("turn", "artifact", "open") or src_seg != trg_seg:
                        return False
                    assert isinstance(src_seg, Mapping)
                    slot_ops[op_idx_r] = {
                        "op": "head_propose",
                        "horizon": ph_val,
                        "source_seg_id": str(src_seg["seg_id"]),
                        "parent_head_alias": tgt_alias_r,
                    }
                elif p_op_r == "constraint_replace":
                    assert isinstance(src_seg, Mapping)
                    slot_ops[op_idx_r] = {
                        "op": "constraint_replace",
                        "target_alias": tgt_alias_r,
                        "source_seg_id": str(src_seg["seg_id"]),
                        "trigger_seg_id": str(trg_seg["seg_id"]),
                    }
                elif p_op_r == "constraint_revoke":
                    slot_ops[op_idx_r] = {
                        "op": "constraint_revoke",
                        "target_alias": tgt_alias_r,
                        "trigger_seg_id": str(trg_seg["seg_id"]),
                    }
                elif p_op_r == "head_shelve":
                    if src_seg != trg_seg:
                        return False
                    assert isinstance(src_seg, Mapping)
                    slot_ops[op_idx_r] = {
                        "op": "shelve",
                        "source_seg_id": str(src_seg["seg_id"]),
                        "target_alias": tgt_alias_r,
                    }
                elif p_op_r == "shelf_reopen":
                    slot_ops[op_idx_r] = {
                        "op": "shelf_reopen",
                        "target_alias": tgt_alias_r,
                        "trigger_seg_id": str(trg_seg["seg_id"]),
                    }
                else:
                    return False
            if set(slot_ops.keys()) != set(range(total_ops)):
                return False
            # P0-R12-1: Validate reconstructed canonical proposal directly through official validate_v3_proposal()
            # against real_cat & reconstructed_snap (100% protocol equivalence; rejects NULL_TOKEN_FORBIDDEN & all illegal ops)!
            reconstructed_ops = [slot_ops[i] for i in range(total_ops)]
            val_res = validate_v3_proposal(
                json.dumps({"version": PROTOCOL_VERSION, "ops": reconstructed_ops}, ensure_ascii=False),
                catalog=real_cat,
                alias_snapshot=reconstructed_snap,
            )
            if not val_res.valid or val_res.proposal_sha256 != r_chk["proposal_sha256"]:
                return False
        else:
            if not raw_gate.complete:
                if r_chk["error_code"] != raw_gate.error_code:
                    return False
                rec_rid_inc = r_chk.get("response_id")
                if rec_rid_inc is not None and rec_rid_inc != raw_gate.response_id:
                    return False
                rec_echo_st = r_chk.get("upstream_metadata_echo_status")
                if rec_echo_st is not None and rec_echo_st != V3_UPSTREAM_METADATA_ECHO_NOT_APPLICABLE:
                    return False
            else:
                rec_rid = r_chk.get("response_id")
                if not isinstance(rec_rid, str) or not rec_rid:
                    return False
                sse_bind = verify_sidecar_sse_response_binding(
                    sse_events=raw_evs,
                    expected_metadata=expected_sse_meta,
                    expected_response_id=rec_rid,
                    require_echoed_metadata=not allow_non_echoing_sidecar_adapter,
                )
                if not sse_bind.valid or sse_bind.response_id != raw_gate.response_id:
                    return False
                rec_echo_st = r_chk.get("upstream_metadata_echo_status")
                if sse_bind.upstream_metadata_echo_status == V3_UPSTREAM_METADATA_ECHO_VERIFIED:
                    if rec_echo_st is not None and rec_echo_st != V3_UPSTREAM_METADATA_ECHO_VERIFIED:
                        return False
                else:
                    if not allow_non_echoing_sidecar_adapter or rec_echo_st != sse_bind.upstream_metadata_echo_status:
                        return False
                raw_val = validate_v3_proposal(
                    raw_gate.assistant_text_bytes or b"", catalog=real_cat, alias_snapshot=reconstructed_snap
                )
                if not raw_val.valid:
                    if raw_val.error_code != r_chk["error_code"] or r_chk.get("proposal_sha256") is not None:
                        return False
                else:
                    if not _is_hex64(r_chk.get("proposal_sha256")) or raw_val.proposal_sha256 != r_chk["proposal_sha256"]:
                        return False
            if (
                dreg_ent.get("status") != "REJECTED_NO_OP"
                or dreg_rec.get("status") != "rejected"
                or dreg_rec.get("error_code") != r_chk["error_code"]
                or not any(
                    isinstance(ev, Mapping)
                    and ev.get("event") == "SIDECAR_PROPOSAL_REJECTED"
                    and ev.get("dispatch_key") == dkey_v
                    and ev.get("commit_seq") == r_cseq_v
                    and ev.get("error_code") == r_chk["error_code"]
                    for ev in tip_jevs
                )
            ):
                return False
        return True

    # Verify ALL on-disk sidecar receipts (including non-audited warmup runs/b0/) against committed_state_tip.json
    # AND verify read-only authoritative_committed_view AliasSnapshot parity for max-commit_seq receipt!
    if verified_tip_data is not None:
        all_checked_receipts: list[Mapping[str, Any]] = []
        disk_dkeys: list[str] = []
        for _sc_dir_all, _sc_rec_all in sorted(disk_sidecar_receipt_by_dir.items()):
            _dk = _sc_rec_all.get("dispatch_key") or f"{_sc_rec_all['thread_id']}|{_sc_rec_all['turn_id']}|{_sc_rec_all['sidecar_channel']}"
            disk_dkeys.append(str(_dk))
            _sc_p_all = disk_sidecar_prompt_by_dir.get(_sc_dir_all)
            _rel_sc_d = str(_sc_dir_all.relative_to(pb_root)) if _sc_dir_all != pb_root else "."
            if (
                not isinstance(_sc_p_all, Mapping)
                or _sc_p_all.get("prompt_sha256") != _sc_rec_all["sidecar_prompt_sha256"]
                or _sc_p_all.get("thread_id") != _sc_rec_all["thread_id"]
                or _sc_p_all.get("turn_id") != _sc_rec_all["turn_id"]
                or _sc_p_all.get("segment_catalog_sha256") != _sc_rec_all["segment_catalog_sha256"]
                or _sc_p_all.get("alias_snapshot_sha256") != _sc_rec_all["alias_snapshot_sha256"]
            ):
                _err_sc_pm = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:on_disk_sidecar_prompt_receipt_mismatch:{_rel_sc_d}"
                s2_violations.append({"error": _err_sc_pm})
                s4_viols.append({"error": _err_sc_pm})
                s5_viols.append({"error": _err_sc_pm})
                continue
            _p_seg_txts = _sc_p_all.get("segment_texts")
            _p_seg_map = _sc_p_all.get("segment_map")
            _p_ali_sha = _sc_p_all.get("alias_snapshot_sha256")
            _p_ali_ents = _sc_p_all.get("alias_entries")
            _p_cat_pay = _sc_p_all.get("catalog_payload")
            _raw_pair_all = disk_sidecar_raw_sse_by_dir.get(_sc_dir_all)
            if _raw_pair_all is None or _raw_pair_all[0] != _sc_rec_all["sidecar_raw_response_sha256"]:
                _err_sc_rs = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:on_disk_sidecar_raw_sse_missing_or_mismatch:{_rel_sc_d}"
                s2_violations.append({"error": _err_sc_rs})
                s4_viols.append({"error": _err_sc_rs})
                s5_viols.append({"error": _err_sc_rs})
                continue
            _nat_pair_all = disk_native_events_by_dir.get(_sc_dir_all)
            # P0-R11-REM2-1 (4C): Strictly require local app-server-events.jsonl in _sc_dir_all (NO cross-dir fallback!).
            _nat_list_all = [_nat_pair_all[1]] if _nat_pair_all is not None else []
            all_checked_receipts.append(_sc_rec_all)
            if not _verify_sidecar_receipt_against_tip(
                _sc_rec_all,
                prompt_seg_texts=_p_seg_txts,
                prompt_seg_map=_p_seg_map,
                prompt_alias_sha=_p_ali_sha,
                prompt_alias_entries=_p_ali_ents,
                prompt_catalog_payload=_p_cat_pay,
                prompt_metadata=_sc_p_all.get("prompt_metadata"),
                native_events_bytes_list=_nat_list_all,
                raw_sse_bytes=_raw_pair_all[1],
            ):
                _err_sc_tip = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:on_disk_sidecar_receipt_tip_mismatch:{_rel_sc_d}"
                s2_violations.append({"error": _err_sc_tip})
                s4_viols.append({"error": _err_sc_tip})
                s5_viols.append({"error": _err_sc_tip})
        for _sc_p_dir in sorted(set(disk_sidecar_prompt_by_dir.keys()) - set(disk_sidecar_receipt_by_dir.keys())):
            _rel_sc_pd = str(_sc_p_dir.relative_to(pb_root)) if _sc_p_dir != pb_root else "."
            _err_sc_op = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:orphan_on_disk_sidecar_prompt:{_rel_sc_pd}"
            s2_violations.append({"error": _err_sc_op})
            s4_viols.append({"error": _err_sc_op})
            s5_viols.append({"error": _err_sc_op})
        for _sc_raw_dir in sorted(set(disk_sidecar_raw_sse_by_dir.keys()) - set(disk_sidecar_receipt_by_dir.keys())):
            _rel_sc_rd = str(_sc_raw_dir.relative_to(pb_root)) if _sc_raw_dir != pb_root else "."
            _err_sc_or = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:orphan_on_disk_sidecar_raw_sse:{_rel_sc_rd}"
            s2_violations.append({"error": _err_sc_or})
            s4_viols.append({"error": _err_sc_or})
            s5_viols.append({"error": _err_sc_or})
        # P0-R11-REM2-1 (4D): Enforce exact 1-to-1 bijection between committed_state_tip.json["dispatch_registry"]
        # and on-disk sidecar receipt directories (blocks warmup runs/b0/ sidecar triple-unlink!).
        if len(disk_dkeys) != len(set(disk_dkeys)) or set(disk_dkeys) != set(verified_tip_data["dispatch_registry"].keys()):
            _err_drb = "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:missing_or_duplicate_on_disk_sidecar_receipt_for_dispatch_registry"
            s2_violations.append({"error": _err_drb})
            s4_viols.append({"error": _err_drb})
            s5_viols.append({"error": _err_drb})
        _disk_rids = [str(r_d["response_id"]) for r_d in disk_sidecar_receipt_by_dir.values() if isinstance(r_d.get("response_id"), str) and r_d["response_id"]]
        if len(_disk_rids) != len(set(_disk_rids)):
            _err_dup_rid = "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:duplicate_sidecar_response_id_across_turns"
            s2_violations.append({"error": _err_dup_rid})
            s4_viols.append({"error": _err_dup_rid})
            s5_viols.append({"error": _err_dup_rid})
        all_checked_receipts.extend(s4_receipts_by_turn.values())
        if all_checked_receipts and prof_b_thread_id is not None:
            max_rec = max(all_checked_receipts, key=lambda r_it: int(r_it["commit_seq"]))
            _NON_SIDECAR_CONFIRMED_EVENTS = frozenset(
                {
                    "CONTROL_AUTH_COMMITTED",
                    "CROSS_SESSION_IMPORT_COMMITTED",
                    "TURN_ADVANCED",
                    "ARTIFACT_SCOPE_CLOSED",
                    "WORKING_MEMORY_MODE_UPDATED",
                }
            )
            has_later_non_sidecar = any(
                ev.get("event") in _NON_SIDECAR_CONFIRMED_EVENTS and int(ev["commit_seq"]) > int(max_rec["commit_seq"])
                for ev in verified_tip_data["journal_events"]
            ) or any(
                isinstance(o, Mapping)
                and o.get("state") == "WITHDRAWN_OR_EXPIRED"
                and o.get("withdrawal_reason") in ("turn_horizon_expired", "artifact_scope_closed")
                and int(o.get("updated_commit_seq", 0)) >= int(max_rec["commit_seq"])
                for o in verified_tip_data["objects"].values()
            )
            if not has_later_non_sidecar:
                try:
                    ro_view = authoritative_committed_view(expected_v3_dir, prof_b_thread_id)
                    ro_snap_sha = ro_view.build_alias_snapshot().alias_snapshot_sha256
                    if ro_snap_sha != max_rec["alias_snapshot_sha256"]:
                        _err_as = "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:alias_snapshot_sha256_mismatch"
                        s2_violations.append({"error": _err_as})
                        s4_viols.append({"error": _err_as})
                        s5_viols.append({"error": _err_as})
                except Exception:
                    _err_as = "MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:alias_snapshot_verification_error"
                    s2_violations.append({"error": _err_as})
                    s4_viols.append({"error": _err_as})
                    s5_viols.append({"error": _err_as})

    terminal_rid_by_audited_turn: dict[str, str] = {}
    captured_deliverable_by_rid: dict[str, dict[str, Any]] = {}
    verified_audited_dispatch_keys: set[tuple[str, str, int, str, str]] = set()
    disk_verified_audited_dispatch_keys: set[tuple[str, str, int, str, str]] = set()
    # P0-R11-3: Reusable pure-disk 6-family auxiliary completeness & field-by-field parity verifier for BOTH
    # audited B1..B3 run_dirs AND all non-audited / warmup on-disk run_dirs (e.g., runs/b0/)!
    def _verify_run_dir_6_families(
        rd_t: Path,
        rd_dispatches: list[dict[str, Any]],
        scope_lbl: str,
        *,
        capture_deliverables: bool,
    ) -> bool:
        dir_bad = False
        rd_by_did: dict[str, dict[str, Any]] = {d["outbound_dispatch_id"]: d for d in rd_dispatches}
        rd_by_attempt: dict[int, dict[str, Any]] = {d["attempt"]: d for d in rd_dispatches}
        rd_by_req_id: dict[str, dict[str, Any]] = {d["request_id"]: d for d in rd_dispatches}
        if (
            len(rd_by_did) != len(rd_dispatches)
            or len(rd_by_attempt) != len(rd_dispatches)
            or len(rd_by_req_id) != len(rd_dispatches)
        ):
            dir_bad = True
            _err_nu = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:non_unique_dispatch_truth_map"
            s2_violations.append({"error": _err_nu})
            s3_viols.append({"error": _err_nu})
            s5_viols.append({"error": _err_nu})

        if disk_corrupt_aux_by_dir.get(rd_t):
            dir_bad = True

        # P0-R8-1 + P0-R11-3: UNCONDITIONALLY require ALL 6 on-disk evidence families in rd_t!
        if len(rd_dispatches) > 0:
            missing_aux_fams: list[str] = []
            if not disk_proofs_by_dir.get(rd_t):
                missing_aux_fams.append("projection-proof")
            if not disk_audits_by_dir.get(rd_t):
                missing_aux_fams.append("model-http-audit.jsonl")
            if rd_t not in disk_completions_present_dirs:
                missing_aux_fams.append("v3-dispatch-completions.jsonl")
            if rd_t not in disk_telemetry_present_dirs:
                missing_aux_fams.append("goal-projection-telemetry.jsonl")
            if not disk_actual_req_files_by_dir.get(rd_t):
                missing_aux_fams.append("actual-projected-request")
            if rd_t not in disk_streams_root_dirs:
                missing_aux_fams.append("streams")
            if missing_aux_fams:
                dir_bad = True
                err_miss = f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{scope_lbl}:{','.join(missing_aux_fams)}"
                s2_violations.append({"error": err_miss})
                s3_viols.append({"error": err_miss})
                s5_viols.append({"error": err_miss})

        # (1) v3-dispatch-completions.jsonl: exact 1-to-1 bijection + mandatory canonical keys (P1-R6-REM-3) + exact per-dispatch parity!
        if rd_t in disk_completions_present_dirs:
            c_rows = disk_completions_by_dir.get(rd_t, [])
            if len(c_rows) != len(rd_dispatches):
                dir_bad = True
                _err_cc = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_completion_count_mismatch:got={len(c_rows)},expected={len(rd_dispatches)}"
                s2_violations.append({"error": _err_cc})
                s3_viols.append({"error": _err_cc})
                s5_viols.append({"error": _err_cc})
            seen_c_dids: set[str] = set()
            seen_c_atts: set[int] = set()
            seen_c_up_rids: set[str] = set()
            seen_c_req_ids: set[str] = set()
            for c_row in c_rows:
                c_did_raw = c_row.get("outbound_dispatch_id")
                c_did = c_did_raw.strip() if isinstance(c_did_raw, str) and c_did_raw.strip() else None
                c_att = c_row.get("attempt")
                c_up_raw = c_row.get("upstream_response_id")
                c_up = c_up_raw.strip() if isinstance(c_up_raw, str) and c_up_raw.strip() else None
                d_ref = rd_by_did.get(c_did) if c_did is not None else None
                opt_bad = False
                exp_wm_prep = "off"
                exp_wm_eff = "off"
                if d_ref is not None:
                    exp_wm_prep = d_ref["prepared_working_memory_wire_arm"] if isinstance(d_ref.get("prepared_working_memory_wire_arm"), str) else "off"
                    exp_wm_eff = d_ref["working_memory_effective_wire_arm"] if isinstance(d_ref.get("working_memory_effective_wire_arm"), str) else exp_wm_prep
                    if "request_id" in c_row:
                        c_req_raw = c_row.get("request_id")
                        c_req = c_req_raw.strip() if isinstance(c_req_raw, str) and c_req_raw.strip() else None
                        if c_req != d_ref["request_id"] or c_req in seen_c_req_ids:
                            opt_bad = True
                        else:
                            seen_c_req_ids.add(c_req)
                    if "thread_id" in c_row and c_row.get("thread_id") != d_ref["thread_id"]:
                        opt_bad = True
                    for tk_opt in ("current_turn_id", "turn_id"):
                        if tk_opt in c_row:
                            tv_opt = c_row.get(tk_opt)
                            if not isinstance(tv_opt, str) or not tv_opt.strip() or _norm_turn(tv_opt.strip()) != d_ref["norm_turn_id"]:
                                opt_bad = True
                    if "proof_sha256" in c_row and c_row.get("proof_sha256") != d_ref["proof_sha256"]:
                        opt_bad = True
                if (
                    d_ref is None
                    or c_did in seen_c_dids
                    or type(c_row.get("protocol_version")) is not int
                    or c_row.get("protocol_version") != PROTOCOL_VERSION
                    or not _is_pos_int(c_att)
                    or c_att != d_ref["attempt"]
                    or c_att in seen_c_atts
                    or c_up is None
                    or c_up != d_ref["upstream_response_id"]
                    or c_up in seen_c_up_rids
                    or not _is_hex64(c_row.get("forwarded_bytes_sha256"))
                    or c_row.get("forwarded_bytes_sha256") != d_ref["forwarded_bytes_sha256"]
                    or type(c_row.get("linearized_commit_seq")) is not int
                    or c_row.get("linearized_commit_seq") != d_ref["linearized_commit_seq"]
                    or c_row.get("complete_delivery") is not True
                    or c_row.get("delivery_status") != "DELIVERED"
                    or c_row.get("http_status") != 200
                    or "transport_error" not in c_row
                    or c_row["transport_error"] is not None
                    or c_row.get("terminal_sse_status") != "completed"
                    or c_row.get("wire_write_state") != "written"
                    or c_row.get("response_received") is not True
                    or c_row.get("transport_failed_after_prepared") is not False
                    or c_row.get("prepared_slow_wire_arm") != "on"
                    or c_row.get("prepared_effective_wire_arm") != "on"
                    or c_row.get("actual_slow_wire_arm") != "on"
                    or c_row.get("actual_effective_wire_arm") != "on"
                    or c_row.get("prepared_working_memory_wire_arm") != exp_wm_prep
                    or c_row.get("actual_working_memory_wire_arm") != exp_wm_prep
                    or c_row.get("working_memory_effective_wire_arm") != exp_wm_eff
                    or opt_bad
                ):
                    dir_bad = True
                    _err_cm = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_completion_mismatch:{c_did!r}:{c_att!r}:{c_up!r}"
                    s2_violations.append({"error": _err_cm})
                    s3_viols.append({"error": _err_cm})
                    s5_viols.append({"error": _err_cm})
                else:
                    assert c_did is not None and c_up is not None
                    seen_c_dids.add(c_did)
                    seen_c_atts.add(c_att)
                    seen_c_up_rids.add(c_up)
            if seen_c_dids != set(rd_by_did.keys()) or seen_c_atts != set(rd_by_attempt.keys()):
                dir_bad = True
                _err_cb = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_completion_bijection_incomplete"
                s2_violations.append({"error": _err_cb})
                s3_viols.append({"error": _err_cb})
                s5_viols.append({"error": _err_cb})

        # (2) goal-projection-telemetry.jsonl: exact 1-to-1 bijection (PREPARED + TERMINAL) + mandatory canonical keys (P1-R6-REM-3)!
        if rd_t in disk_telemetry_present_dirs:
            t_rows = disk_telemetry_by_dir.get(rd_t, [])
            if len(t_rows) != 2 * len(rd_dispatches):
                dir_bad = True
                _err_tc = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_telemetry_count_mismatch:got={len(t_rows)},expected={2 * len(rd_dispatches)}"
                s2_violations.append({"error": _err_tc})
                s3_viols.append({"error": _err_tc})
                s5_viols.append({"error": _err_tc})
            seen_tel_dids_by_stage: dict[str, set[str]] = {"PREPARED": set(), "TERMINAL": set()}
            seen_tel_atts_by_stage: dict[str, set[int]] = {"PREPARED": set(), "TERMINAL": set()}
            for t_row in t_rows:
                t_did_raw = t_row.get("outbound_dispatch_id")
                t_did = t_did_raw.strip() if isinstance(t_did_raw, str) and t_did_raw.strip() else None
                t_att = t_row.get("attempt")
                t_stage = t_row.get("telemetry_stage")
                d_ref = rd_by_did.get(t_did) if t_did is not None else None
                stage_ok = False
                opt_t_bad = False
                if d_ref is not None and t_stage in ("PREPARED", "TERMINAL"):
                    exp_wm_mode = d_ref["working_memory_mode"] if isinstance(d_ref.get("working_memory_mode"), str) else "off"
                    exp_wm_elig = d_ref["working_memory_eligible"] if type(d_ref.get("working_memory_eligible")) is bool else False
                    exp_wm_prep = d_ref["prepared_working_memory_wire_arm"] if isinstance(d_ref.get("prepared_working_memory_wire_arm"), str) else "off"
                    exp_wm_eff = d_ref["working_memory_effective_wire_arm"] if isinstance(d_ref.get("working_memory_effective_wire_arm"), str) else exp_wm_prep
                    exp_proj_mode = d_ref["projection_mode"] if isinstance(d_ref.get("projection_mode"), str) and d_ref["projection_mode"] else "guarded_projection"
                    common_tel_ok = (
                        type(t_row.get("protocol_version")) is int
                        and t_row["protocol_version"] == PROTOCOL_VERSION
                        and t_row.get("effective_wire_arm") == "on"
                        and t_row.get("prepared_effective_wire_arm") == "on"
                        and t_row.get("working_memory_mode") == exp_wm_mode
                        and type(t_row.get("working_memory_eligible")) is bool
                        and t_row["working_memory_eligible"] is exp_wm_elig
                        and t_row.get("prepared_working_memory_wire_arm") == exp_wm_prep
                        and t_row.get("working_memory_effective_wire_arm") == exp_wm_eff
                        and t_row.get("transport_failed_after_prepared") is False
                    )
                    if t_stage == "PREPARED":
                        stage_ok = (
                            common_tel_ok
                            and t_row.get("projection_mode") == exp_proj_mode
                            and t_row.get("delivery_status") == "PREPARED"
                            and "actual_effective_wire_arm" in t_row
                            and t_row["actual_effective_wire_arm"] is None
                            and "actual_working_memory_wire_arm" in t_row
                            and t_row["actual_working_memory_wire_arm"] is None
                        )
                    else:
                        stage_ok = (
                            common_tel_ok
                            and t_row.get("delivery_status") == "DELIVERED"
                            and t_row.get("complete_delivery") is True
                            and t_row.get("response_received") is True
                            and t_row.get("wire_write_state") == "written"
                            and t_row.get("http_status") == 200
                            and "transport_error" in t_row
                            and t_row["transport_error"] is None
                            and t_row.get("terminal_sse_status") == "completed"
                            and t_row.get("prepared_slow_wire_arm") == "on"
                            and t_row.get("actual_slow_wire_arm") == "on"
                            and t_row.get("actual_effective_wire_arm") == "on"
                            and t_row.get("actual_working_memory_wire_arm") == exp_wm_prep
                        )
                    if "forwarded_bytes_sha256" in t_row and t_row.get("forwarded_bytes_sha256") != d_ref["forwarded_bytes_sha256"]:
                        opt_t_bad = True
                    if "request_id" in t_row and t_row.get("request_id") != d_ref["request_id"]:
                        opt_t_bad = True
                    if "upstream_response_id" in t_row and t_row.get("upstream_response_id") != d_ref["upstream_response_id"]:
                        opt_t_bad = True
                    if "thread_id" in t_row and t_row.get("thread_id") != d_ref["thread_id"]:
                        opt_t_bad = True
                    for tk_opt in ("current_turn_id", "turn_id"):
                        if tk_opt in t_row:
                            tv_opt = t_row.get(tk_opt)
                            if not isinstance(tv_opt, str) or not tv_opt.strip() or _norm_turn(tv_opt.strip()) != d_ref["norm_turn_id"]:
                                opt_t_bad = True
                    if "proof_sha256" in t_row and t_row.get("proof_sha256") != d_ref["proof_sha256"]:
                        opt_t_bad = True
                if (
                    d_ref is None
                    or t_stage not in ("PREPARED", "TERMINAL")
                    or not _is_pos_int(t_att)
                    or t_att != d_ref["attempt"]
                    or type(t_row.get("linearized_commit_seq")) is not int
                    or t_row.get("linearized_commit_seq") != d_ref["linearized_commit_seq"]
                    or t_did in seen_tel_dids_by_stage[t_stage]
                    or t_att in seen_tel_atts_by_stage[t_stage]
                    or not stage_ok
                    or opt_t_bad
                ):
                    dir_bad = True
                    _err_tm = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_telemetry_mismatch:{t_stage!r}:{t_did!r}:{t_att!r}"
                    s2_violations.append({"error": _err_tm})
                    s3_viols.append({"error": _err_tm})
                    s5_viols.append({"error": _err_tm})
                else:
                    assert t_did is not None
                    seen_tel_dids_by_stage[t_stage].add(t_did)
                    seen_tel_atts_by_stage[t_stage].add(t_att)
            for st_lbl in ("PREPARED", "TERMINAL"):
                if seen_tel_dids_by_stage[st_lbl] != set(rd_by_did.keys()) or seen_tel_atts_by_stage[st_lbl] != set(rd_by_attempt.keys()):
                    dir_bad = True
                    _err_tbj = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_telemetry_bijection_incomplete:{st_lbl}"
                    s2_violations.append({"error": _err_tbj})
                    s3_viols.append({"error": _err_tbj})
                    s5_viols.append({"error": _err_tbj})

        # (3) actual-projected-request-<N>.json: exact 1..K bijection + exact raw-bytes SHA-256 parity with rd_by_attempt[N]!
        rd_ar_map = disk_actual_req_files_by_dir.get(rd_t, {})
        if rd_ar_map:
            if set(rd_ar_map.keys()) != set(rd_by_attempt.keys()):
                dir_bad = True
                _err_arb = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_actual_request_bijection_mismatch:got={sorted(rd_ar_map.keys())},expected={sorted(rd_by_attempt.keys())}"
                s2_violations.append({"error": _err_arb})
                s3_viols.append({"error": _err_arb})
                s5_viols.append({"error": _err_arb})
            for ar_att, (rel_arf, ar_sha, _arf_path) in sorted(rd_ar_map.items()):
                d_ref = rd_by_attempt.get(ar_att)
                if d_ref is None or ar_sha != d_ref["forwarded_bytes_sha256"]:
                    dir_bad = True
                    _err_ars = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_actual_request_sha_mismatch:{rel_arf}:{ar_att}"
                    s2_violations.append({"error": _err_ars})
                    s3_viols.append({"error": _err_ars})
                    s5_viols.append({"error": _err_ars})

        # (4) streams/<req_id>/: exact 1-to-1 bijection + mandatory session.json + mandatory capture.json + BOTH downstream.sse & upstream.sse!
        if rd_t in disk_streams_root_dirs:
            sess_obj = disk_stream_sessions_by_dir.get(rd_t)
            if (
                not isinstance(sess_obj, Mapping)
                or type(sess_obj.get("requests")) is not int
                or sess_obj["requests"] != len(rd_by_req_id)
                or type(sess_obj.get("skipped_callbacks")) is not int
                or sess_obj["skipped_callbacks"] != 0
            ):
                dir_bad = True
                _err_ss = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_session_mismatch"
                s2_violations.append({"error": _err_ss})
                s3_viols.append({"error": _err_ss})
                s5_viols.append({"error": _err_ss})
            st_dirs_map = disk_stream_dirs_by_dir.get(rd_t, {})
            if set(st_dirs_map.keys()) != set(rd_by_req_id.keys()):
                dir_bad = True
                _err_sb = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_bijection_mismatch:got={len(st_dirs_map)},expected={len(rd_by_req_id)}"
                s2_violations.append({"error": _err_sb})
                s3_viols.append({"error": _err_sb})
                s5_viols.append({"error": _err_sb})
            rd_caps = disk_stream_captures_by_dir.get(rd_t, {})
            for st_rid, sd_path in sorted(st_dirs_map.items()):
                d_ref = rd_by_req_id.get(st_rid)
                if d_ref is None:
                    continue
                cap_obj = rd_caps.get(st_rid)
                tr_c = cap_obj.get("transport") if isinstance(cap_obj, Mapping) else None
                cap_bytes_recv = tr_c.get("bytes_received") if isinstance(tr_c, Mapping) else None
                cap_bytes_fwd = tr_c.get("bytes_forwarded") if isinstance(tr_c, Mapping) else None
                cap_bad = (
                    not isinstance(cap_obj, Mapping)
                    or cap_obj.get("request_id") != st_rid
                    or cap_obj.get("finished_callback") is not True
                    or not isinstance(tr_c, Mapping)
                    or tr_c.get("upstream_eof") is not True
                    or "transport_error" not in tr_c
                    or tr_c["transport_error"] is not None
                    or type(cap_bytes_recv) is not int
                    or cap_bytes_recv <= 0
                    or type(cap_bytes_fwd) is not int
                    or cap_bytes_fwd != cap_bytes_recv
                )
                if not cap_bad and isinstance(cap_obj, Mapping):
                    if type(d_ref.get("tr_bytes_received")) is int and d_ref["tr_bytes_received"] != cap_bytes_recv:
                        cap_bad = True
                    if type(d_ref.get("tr_bytes_forwarded")) is int and d_ref["tr_bytes_forwarded"] != cap_bytes_fwd:
                        cap_bad = True
                    for sk in ("http_status", "status_code"):
                        if sk in cap_obj and cap_obj.get(sk) != 200:
                            cap_bad = True
                    for rk in ("response_id", "upstream_response_id"):
                        if rk in cap_obj and cap_obj.get(rk) != d_ref["upstream_response_id"]:
                            cap_bad = True
                    for sh_k in ("forwarded_bytes_sha256", "request_sha256"):
                        if sh_k in cap_obj and cap_obj.get(sh_k) != d_ref["forwarded_bytes_sha256"]:
                            cap_bad = True
                if cap_bad:
                    dir_bad = True
                    _err_sc = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_capture_mismatch:{st_rid}"
                    s2_violations.append({"error": _err_sc})
                    s3_viols.append({"error": _err_sc})
                    s5_viols.append({"error": _err_sc})
                sse_bytes_by_lbl: dict[str, bytes] = {}
                sse_parsed_by_lbl: dict[str, tuple[str | None, str | None, bool, str | None]] = {}
                for sse_lbl, sse_p, cap_sub_k in (
                    ("downstream", sd_path / "downstream.sse", "downstream"),
                    ("upstream", sd_path / "upstream.sse", "upstream"),
                ):
                    if not sse_p.is_file():
                        dir_bad = True
                        _err_sm = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_missing_{sse_lbl}:{st_rid}"
                        s2_violations.append({"error": _err_sm})
                        s3_viols.append({"error": _err_sm})
                        s5_viols.append({"error": _err_sm})
                        continue
                    sub_m = cap_obj.get(cap_sub_k) if isinstance(cap_obj, Mapping) else None
                    sse_sz = sse_p.stat().st_size
                    if (
                        not isinstance(sub_m, Mapping)
                        or sub_m.get("limit_hit") is not False
                        or "error" not in sub_m
                        or sub_m["error"] is not None
                        or type(sub_m.get("total")) is not int
                        or type(sub_m.get("stored")) is not int
                        or sub_m["total"] != sub_m["stored"]
                        or sub_m["stored"] != sse_sz
                        or (type(cap_bytes_recv) is int and sse_sz != cap_bytes_recv)
                    ):
                        dir_bad = True
                        _err_sms = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_{sse_lbl}_meta_or_size_mismatch:{st_rid}"
                        s2_violations.append({"error": _err_sms})
                        s3_viols.append({"error": _err_sms})
                        s5_viols.append({"error": _err_sms})
                    sse_raw_bytes: bytes | None = None
                    sse_raw_txt: str | None = None
                    sse_rid: str | None = None
                    sse_txt: str | None = None
                    sse_has_txt = False
                    try:
                        sse_raw_bytes = sse_p.read_bytes()
                        sse_bytes_by_lbl[sse_lbl] = sse_raw_bytes
                        sse_raw_txt = sse_raw_bytes.decode("utf-8", errors="strict")
                        sse_rid, sse_txt, sse_has_txt = _extract_main_model_sse_deliverable(sse_raw_txt)
                    except (OSError, UnicodeDecodeError):
                        sse_rid = None
                    sse_parsed_by_lbl[sse_lbl] = (sse_rid, sse_txt, sse_has_txt, sse_raw_txt)
                    if sse_rid is None or sse_rid != d_ref["upstream_response_id"]:
                        dir_bad = True
                        _err_srid = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_{sse_lbl}_response_id_mismatch:{st_rid}:got={sse_rid!r},expected={d_ref['upstream_response_id']!r}"
                        s2_violations.append({"error": _err_srid})
                        s3_viols.append({"error": _err_srid})
                        s5_viols.append({"error": _err_srid})
                # P0-R7-1: Exact byte-for-byte upstream.sse == downstream.sse parity + capture canonical deliverable truth (audited turns only)!
                ds_bytes = sse_bytes_by_lbl.get("downstream")
                us_bytes = sse_bytes_by_lbl.get("upstream")
                if ds_bytes is not None and us_bytes is not None:
                    ds_sha = _sha256_hex(ds_bytes)
                    us_sha = _sha256_hex(us_bytes)
                    if ds_sha != us_sha or ds_bytes != us_bytes:
                        dir_bad = True
                        _err_udm = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_upstream_downstream_mismatch:{st_rid}"
                        s2_violations.append({"error": _err_udm})
                        s3_viols.append({"error": _err_udm})
                        s5_viols.append({"error": _err_udm})
                    if capture_deliverables:
                        ds_rid, ds_txt, ds_has_txt, ds_raw_txt = sse_parsed_by_lbl.get("downstream", (None, None, False, None))
                        if ds_rid is not None and ds_rid == d_ref["upstream_response_id"] and ds_raw_txt is not None:
                            if ds_rid in captured_deliverable_by_rid:
                                dir_bad = True
                                _err_dup = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:duplicate_captured_response_id:{ds_rid}"
                                s2_violations.append({"error": _err_dup})
                                s3_viols.append({"error": _err_dup})
                                s5_viols.append({"error": _err_dup})
                            else:
                                captured_deliverable_by_rid[ds_rid] = {
                                    "upstream_response_id": ds_rid,
                                    "outbound_dispatch_id": d_ref["outbound_dispatch_id"],
                                    "attempt": d_ref["attempt"],
                                    "request_id": st_rid,
                                    "norm_turn_id": scope_lbl,
                                    "raw_sse_sha256": ds_sha,
                                    "raw_sse_bytes_len": len(ds_bytes),
                                    "has_assistant_text": bool(ds_has_txt),
                                    "assistant_text": ds_txt,
                                    "assistant_text_sha256": (
                                        _sha256_hex(ds_txt.encode("utf-8")) if ds_has_txt and ds_txt is not None else None
                                    ),
                                    "assistant_text_stripped_sha256": (
                                        _sha256_hex(ds_txt.strip().encode("utf-8")) if ds_has_txt and ds_txt is not None else None
                                    ),
                                    "raw_sse_text": ds_raw_txt,
                                }
                for req_fn in ("request.json", "forwarded_request.json"):
                    req_fp = sd_path / req_fn
                    if req_fp.is_file():
                        try:
                            if _sha256_hex(req_fp.read_bytes()) != d_ref["forwarded_bytes_sha256"]:
                                dir_bad = True
                                _err_srq = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_request_sha_mismatch:{st_rid}:{req_fn}"
                                s2_violations.append({"error": _err_srq})
                                s3_viols.append({"error": _err_srq})
                                s5_viols.append({"error": _err_srq})
                        except OSError:
                            dir_bad = True
                            _err_sre = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:aux_stream_request_read_error:{st_rid}:{req_fn}"
                            s2_violations.append({"error": _err_sre})
                            s3_viols.append({"error": _err_sre})
                            s5_viols.append({"error": _err_sre})

        # (5) P0-R5-REM-5 + P0-R6-1 + P1-R9-REM-4 + P1-R10-3 + P0-R11-3: Cross-check run_dir HTTP audit rows against pure-disk rd_by_did / rd_by_req_id!
        seen_rd_prep_dids: set[str] = set()
        seen_rd_join_dids: set[str] = set()
        for a_row in disk_audits_by_dir.get(rd_t, []):
            a_ev = a_row.get("event")
            if a_ev in ("request_prepared", "v3_dispatch_completion_join"):
                a_did = a_row.get("outbound_dispatch_id")
                a_req = a_row.get("request_id")
                d_ref = rd_by_did.get(a_did.strip()) if isinstance(a_did, str) and a_did.strip() else None
                if (
                    d_ref is None
                    or not isinstance(a_req, str)
                    or not a_req.strip()
                    or a_req.strip() != d_ref["request_id"]
                    or type(a_row.get("linearized_commit_seq")) is not int
                    or a_row.get("linearized_commit_seq") != d_ref["linearized_commit_seq"]
                    or a_row.get("forwarded_bytes_sha256") != d_ref["forwarded_bytes_sha256"]
                    or (a_ev == "v3_dispatch_completion_join" and a_row.get("upstream_response_id") != d_ref["upstream_response_id"])
                ):
                    dir_bad = True
                    _err_ram = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:run_dir_audit_mismatch:{a_ev}:{a_did!r}:{a_req!r}"
                    s2_violations.append({"error": _err_ram})
                    s3_viols.append({"error": _err_ram})
                    s5_viols.append({"error": _err_ram})
                else:
                    if a_ev == "request_prepared":
                        seen_rd_prep_dids.add(d_ref["outbound_dispatch_id"])
                    else:
                        seen_rd_join_dids.add(d_ref["outbound_dispatch_id"])
            elif a_ev == "transport_result":
                a_req = a_row.get("request_id")
                if not isinstance(a_req, str) or not a_req.strip() or a_req.strip() not in rd_by_req_id:
                    dir_bad = True
                    _err_rtr = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:run_dir_audit_mismatch:transport_result:{a_req!r}"
                    s2_violations.append({"error": _err_rtr})
                    s3_viols.append({"error": _err_rtr})
                    s5_viols.append({"error": _err_rtr})
        if seen_rd_prep_dids != set(rd_by_did.keys()) or seen_rd_join_dids != set(rd_by_did.keys()):
            dir_bad = True
            _err_rab = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{scope_lbl}:run_dir_audit_bijection_incomplete"
            s2_violations.append({"error": _err_rab})
            s3_viols.append({"error": _err_rab})
            s5_viols.append({"error": _err_rab})
        return dir_bad

    for aud_t in sorted(audited_turns):
        # P1-R10-3: Step A — Independent pure-disk dispatch/join/order verification for Surface 2 (NEVER overwritten by explicit arrays!)
        disk_t_proofs = disk_audited_proofs_by_turn.get(aud_t, [])
        disk_turn_dispatches_ok: list[dict[str, Any]] = []
        disk_turn_corrupt = False
        if not disk_t_proofs:
            disk_turn_corrupt = True
            s2_violations.append({"error": f"MISSING_VERIFIED_PROF_B_PROOF_FOR_AUDITED_TURN:{aud_t}"})
        for dp_obj in disk_t_proofs:
            dd_raw = dp_obj.get("outbound_dispatch_id")
            dp_sha = dp_obj.get("final_outbound_sha256")
            if not isinstance(dd_raw, str) or not dd_raw.strip():
                disk_turn_corrupt = True
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:missing_dispatch_id"})
                continue
            dd_s = dd_raw.strip()
            if dd_s in duplicate_disk_dids:
                disk_turn_corrupt = True
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:{dd_s}:duplicate_dispatch_id"})
                continue
            if (
                dp_obj.get("effective_wire_arm") != "on"
                or dp_obj.get("h8_verified") is not True
                or not _is_hex64(dp_sha)
                or type(dp_obj.get("linearized_commit_seq")) is not int
            ):
                disk_turn_corrupt = True
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:{dd_s}:invalid_proof"})
                continue
            if not _is_pos_int(dp_obj.get("attempt")):
                disk_turn_corrupt = True
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:{dd_s}:invalid_proof_attempt"})
                continue
            d_join_ok, d_join_info, _ = disk_raw_join_results_by_did.get(dd_s, (False, {"error": "MISSING_JOIN"}, dp_obj))
            if not d_join_ok:
                disk_turn_corrupt = True
                dj_err = str(d_join_info.get("error", "JOIN_FAILED"))
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:{dd_s}:{dj_err}"})
                continue
            d_req_id_v = str(d_join_info["request_id"]).strip()
            d_up_rid_v = str(d_join_info["upstream_response_id"]).strip()
            if len(disk_req_id_to_dids.get(d_req_id_v, set())) != 1 or len(disk_up_rid_to_dids.get(d_up_rid_v, set())) != 1:
                disk_turn_corrupt = True
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:{dd_s}:duplicate_req_or_resp_id"})
                continue
            disk_turn_dispatches_ok.append(
                {
                    "attempt": int(d_join_info["attempt_seq"]),
                    "linearized_commit_seq": int(d_join_info["linearized_commit_seq"]),
                    "upstream_response_id": d_up_rid_v,
                    "outbound_dispatch_id": dd_s,
                    "request_id": d_req_id_v,
                    "forwarded_bytes_sha256": str(dp_sha),
                    "thread_id": dp_obj.get("thread_id"),
                    "current_turn_id": dp_obj.get("current_turn_id"),
                    "norm_turn_id": aud_t,
                    "effective_wire_arm": dp_obj.get("effective_wire_arm"),
                    "working_memory_mode": dp_obj.get("working_memory_mode"),
                    "working_memory_eligible": dp_obj.get("working_memory_eligible"),
                    "prepared_working_memory_wire_arm": dp_obj.get("prepared_working_memory_wire_arm"),
                    "working_memory_effective_wire_arm": dp_obj.get("working_memory_effective_wire_arm"),
                    "projection_mode": dp_obj.get("projection_mode"),
                    "tr_bytes_received": d_join_info.get("tr_bytes_received"),
                    "tr_bytes_forwarded": d_join_info.get("tr_bytes_forwarded"),
                    "proof_sha256": disk_proof_sha_by_did.get(dd_s),
                    "run_dir": disk_proof_dir_by_did.get(dd_s),
                }
            )
            disk_verified_audited_dispatch_keys.add(
                (aud_t, dd_s, int(d_join_info["attempt_seq"]), d_req_id_v, d_up_rid_v)
            )
        if disk_turn_dispatches_ok:
            d_att_seqs = [d["attempt"] for d in disk_turn_dispatches_ok]
            if len(set(d_att_seqs)) != len(d_att_seqs):
                disk_turn_corrupt = True
                s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:duplicate_attempt_seq"})
            else:
                d_ord = sorted(disk_turn_dispatches_ok, key=lambda d: d["attempt"])
                d_ord_atts = [d["attempt"] for d in d_ord]
                if d_ord_atts != list(range(1, len(d_ord) + 1)):
                    disk_turn_corrupt = True
                    s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:non_contiguous_attempt_seq:{d_ord_atts}"})
                elif any(d_ord[i]["linearized_commit_seq"] < d_ord[i - 1]["linearized_commit_seq"] for i in range(1, len(d_ord))):
                    disk_turn_corrupt = True
                    s2_violations.append({"error": f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{aud_t}:inverted_commit_seq"})

        # Step B — Active (explicit if supplied, else disk) dispatch/join verification for Surfaces 3 & 5 (NEVER falsely blames Surface 2!)
        t_proofs = audited_proofs_by_turn.get(aud_t, [])
        turn_dispatches_ok: list[dict[str, Any]] = []
        turn_corrupt = False
        if not t_proofs:
            turn_corrupt = True
            s3_viols.append({"error": f"MISSING_VERIFIED_PROF_B_PROOF_FOR_AUDITED_TURN:{aud_t}"})
            s5_viols.append({"error": f"MISSING_VERIFIED_HTTP_JOIN_FOR_AUDITED_TURN:{aud_t}"})
        for p_obj in t_proofs:
            d_raw = p_obj.get("outbound_dispatch_id")
            p_sha = p_obj.get("final_outbound_sha256")
            if not isinstance(d_raw, str) or not d_raw.strip():
                turn_corrupt = True
                s3_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:missing_dispatch_id"})
                s5_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:missing_dispatch_id"})
                continue
            did_s = d_raw.strip()
            if did_s in duplicate_active_dids:
                turn_corrupt = True
                s3_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:{did_s}:duplicate_dispatch_id"})
                s5_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:{did_s}:duplicate_dispatch_id"})
                continue
            if (
                p_obj.get("effective_wire_arm") != "on"
                or p_obj.get("h8_verified") is not True
                or not _is_hex64(p_sha)
                or type(p_obj.get("linearized_commit_seq")) is not int
            ):
                turn_corrupt = True
                s3_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:{did_s}:invalid_proof"})
                s5_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:{did_s}:invalid_proof"})
                continue
            if not _is_pos_int(p_obj.get("attempt")):
                turn_corrupt = True
                s5_viols.append({"error": f"AMBIGUOUS_OR_CONFLICTING_DISPATCH_ORDER:{aud_t}:{did_s}:invalid_proof_attempt"})
                continue
            if str(p_sha) not in s3_matched_proof_shas:
                s3_viols.append({"error": f"MISSING_DELIVERED_B_ON_PROOF_SHA_FOR_AUDITED_TURN:{aud_t}:{str(p_sha)[:16]}"})
            join_ok, join_info, _ = raw_join_results_by_did.get(did_s, (False, {"error": "MISSING_JOIN"}, p_obj))
            if not join_ok:
                turn_corrupt = True
                j_err = str(join_info.get("error", "JOIN_FAILED"))
                if "ATTEMPT_SEQUENCE" in j_err:
                    _err_jo = f"AMBIGUOUS_OR_CONFLICTING_DISPATCH_ORDER:{aud_t}:{did_s}:{j_err}"
                else:
                    _err_jo = f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:{did_s}:{j_err}"
                s5_viols.append({"error": _err_jo})
                continue
            req_id_v = str(join_info["request_id"]).strip()
            up_rid_v = str(join_info["upstream_response_id"]).strip()
            if len(req_id_to_dids.get(req_id_v, set())) != 1 or len(up_rid_to_dids.get(up_rid_v, set())) != 1:
                turn_corrupt = True
                s5_viols.append({"error": f"INCOMPLETE_OR_CORRUPT_DISPATCH_FOR_AUDITED_TURN:{aud_t}:{did_s}:duplicate_req_or_resp_id"})
                continue
            turn_dispatches_ok.append(
                {
                    "attempt": int(join_info["attempt_seq"]),
                    "linearized_commit_seq": int(join_info["linearized_commit_seq"]),
                    "upstream_response_id": up_rid_v,
                    "outbound_dispatch_id": did_s,
                    "request_id": req_id_v,
                    "forwarded_bytes_sha256": str(p_sha),
                    "thread_id": p_obj.get("thread_id"),
                    "current_turn_id": p_obj.get("current_turn_id"),
                    "norm_turn_id": aud_t,
                    "effective_wire_arm": p_obj.get("effective_wire_arm"),
                    "working_memory_mode": p_obj.get("working_memory_mode"),
                    "working_memory_eligible": p_obj.get("working_memory_eligible"),
                    "prepared_working_memory_wire_arm": p_obj.get("prepared_working_memory_wire_arm"),
                    "working_memory_effective_wire_arm": p_obj.get("working_memory_effective_wire_arm"),
                    "projection_mode": p_obj.get("projection_mode"),
                    "tr_bytes_received": join_info.get("tr_bytes_received"),
                    "tr_bytes_forwarded": join_info.get("tr_bytes_forwarded"),
                    "proof_sha256": disk_proof_sha_by_did.get(did_s),
                    "run_dir": disk_proof_dir_by_did.get(did_s),
                }
            )
            verified_audited_dispatch_keys.add(
                (aud_t, did_s, int(join_info["attempt_seq"]), req_id_v, up_rid_v)
            )

        # P0-R5-REM-3/5 + P0-R6-1 + P0-R6-REM-1..4 + P0-R8-1 + P1-R10-3: UNCONDITIONALLY require on-disk run_dir + ALL 6 on-disk
        # Bridge artifact families verified against pure-disk truth (zero silent fallback, zero explicit-caller false blame on Surface 2!).
        aud_run_dirs_t = sorted(audited_run_dirs_by_turn.get(aud_t, set()))
        if not aud_run_dirs_t:
            turn_corrupt = True
            disk_turn_corrupt = True
            s2_violations.append({"error": f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{aud_t}:no_run_dir"})
            s3_viols.append({"error": f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{aud_t}:no_run_dir"})
            s4_viols.append({"error": f"MISSING_ON_DISK_SIDECAR_FOR_AUDITED_TURN:{aud_t}:no_run_dir"})
            s5_viols.append({"error": f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{aud_t}:no_run_dir"})
        else:
            # P1-R8-REM-2: Mandatory exact on-disk Surface-4 goal-sidecar-v3-{prompt,receipt}.json parity inside aud_run_dirs_t!
            aud_disk_prompts = [disk_sidecar_prompt_by_dir[rd] for rd in aud_run_dirs_t if rd in disk_sidecar_prompt_by_dir]
            aud_disk_receipts = [disk_sidecar_receipt_by_dir[rd] for rd in aud_run_dirs_t if rd in disk_sidecar_receipt_by_dir]
            s4_p_ref = s4_prompts_by_turn.get(aud_t)
            s4_r_ref = s4_receipts_by_turn.get(aud_t)
            if len(aud_disk_prompts) != 1:
                _err_sp = f"MISSING_OR_DUPLICATE_ON_DISK_SIDECAR_PROMPT:{aud_t}:count={len(aud_disk_prompts)}"
                s2_violations.append({"error": _err_sp})
                s4_viols.append({"error": _err_sp})
            elif s4_p_ref is not None:
                dp = aud_disk_prompts[0]
                if (
                    dp["prompt_sha256"] != s4_p_ref["prompt_sha256"]
                    or dp["segment_catalog_sha256"] != s4_p_ref["segment_catalog_sha256"]
                    or dp["alias_snapshot_sha256"] != s4_p_ref["alias_snapshot_sha256"]
                    or dp["thread_id"] != s4_p_ref["thread_id"]
                    or dp["turn_id"] != s4_p_ref["turn_id"]
                ):
                    _err_spm = f"ON_DISK_SIDECAR_PROMPT_MISMATCH:{aud_t}"
                    s2_violations.append({"error": _err_spm})
                    s4_viols.append({"error": _err_spm})
            if len(aud_disk_receipts) != 1:
                _err_sr = f"MISSING_OR_DUPLICATE_ON_DISK_SIDECAR_RECEIPT:{aud_t}:count={len(aud_disk_receipts)}"
                s2_violations.append({"error": _err_sr})
                s4_viols.append({"error": _err_sr})
            elif s4_r_ref is not None:
                dr = aud_disk_receipts[0]
                if (
                    dr["sidecar_prompt_sha256"] != s4_r_ref["sidecar_prompt_sha256"]
                    or dr["sidecar_raw_response_sha256"] != s4_r_ref["sidecar_raw_response_sha256"]
                    or dr["segment_catalog_sha256"] != s4_r_ref["segment_catalog_sha256"]
                    or dr["raw_input_sha256"] != s4_r_ref["raw_input_sha256"]
                    or dr["thread_id"] != s4_r_ref["thread_id"]
                    or dr["turn_id"] != s4_r_ref["turn_id"]
                    or dr.get("dispatch_turn_id") != s4_r_ref.get("dispatch_turn_id")
                    or dr["status"] != s4_r_ref["status"]
                    or dr["receipt_sha256"] != s4_r_ref["receipt_sha256"]
                ):
                    _err_srm = f"ON_DISK_SIDECAR_RECEIPT_MISMATCH:{aud_t}"
                    s2_violations.append({"error": _err_srm})
                    s4_viols.append({"error": _err_srm})
            # P0-R9-1 Part B.4 + P0-R9-REM-2/3 + P0-R9-3RD-2/3 + P0-R10-2: Unconditionally verify committed_state_tip.json
            # commit_seq / dispatch_registry / integrity_tuple / journal_events / created_*_ids + prompt catalog (seg_id, text)
            # against BOTH committed & rejected sidecar receipts AND audited B_ON dispatches (ZERO commit_seq=0 exemptions!).
            if verified_tip_data is not None:
                tip_cseq_v = int(verified_tip_data["commit_seq"])
                tip_bind_bad = False
                aud_p_seg_txts = aud_disk_prompts[0].get("segment_texts") if len(aud_disk_prompts) == 1 else (
                    s4_p_ref.get("segment_texts") if isinstance(s4_p_ref, Mapping) else None
                )
                aud_p_seg_map = aud_disk_prompts[0].get("segment_map") if len(aud_disk_prompts) == 1 else (
                    s4_p_ref.get("segment_map") if isinstance(s4_p_ref, Mapping) else None
                )
                aud_p_ali_sha = aud_disk_prompts[0].get("alias_snapshot_sha256") if len(aud_disk_prompts) == 1 else (
                    s4_p_ref.get("alias_snapshot_sha256") if isinstance(s4_p_ref, Mapping) else None
                )
                aud_p_ali_ents = aud_disk_prompts[0].get("alias_entries") if len(aud_disk_prompts) == 1 else (
                    s4_p_ref.get("alias_entries") if isinstance(s4_p_ref, Mapping) else None
                )
                aud_p_cat_pay = aud_disk_prompts[0].get("catalog_payload") if len(aud_disk_prompts) == 1 else (
                    s4_p_ref.get("catalog_payload") if isinstance(s4_p_ref, Mapping) else None
                )
                # P0-R11-REM2-1 (4C): Strictly require local app-server-events.jsonl in every aud_run_dirs_t (NO cross-dir fallback!).
                aud_nat_list = (
                    [disk_native_events_by_dir[rd][1] for rd in aud_run_dirs_t]
                    if all(rd in disk_native_events_by_dir for rd in aud_run_dirs_t)
                    else []
                )
                _aud_rec_dirs = [rd for rd in aud_run_dirs_t if rd in disk_sidecar_receipt_by_dir]
                _aud_raw_sse_b = (
                    disk_sidecar_raw_sse_by_dir[_aud_rec_dirs[0]][1]
                    if len(_aud_rec_dirs) == 1 and _aud_rec_dirs[0] in disk_sidecar_raw_sse_by_dir
                    else None
                )
                aud_p_meta = aud_disk_prompts[0].get("prompt_metadata") if len(aud_disk_prompts) == 1 else (
                    s4_p_ref.get("prompt_metadata") if isinstance(s4_p_ref, Mapping) else None
                )
                if not isinstance(s4_r_ref, Mapping) or not _verify_sidecar_receipt_against_tip(
                    s4_r_ref,
                    prompt_seg_texts=aud_p_seg_txts,
                    prompt_seg_map=aud_p_seg_map,
                    prompt_alias_sha=aud_p_ali_sha,
                    prompt_alias_entries=aud_p_ali_ents,
                    prompt_catalog_payload=aud_p_cat_pay,
                    prompt_metadata=aud_p_meta,
                    native_events_bytes_list=aud_nat_list,
                    raw_sse_bytes=_aud_raw_sse_b,
                ):
                    tip_bind_bad = True
                for d_cseq_chk in disk_turn_dispatches_ok:
                    if d_cseq_chk["linearized_commit_seq"] < 1 or d_cseq_chk["linearized_commit_seq"] > tip_cseq_v:
                        tip_bind_bad = True
                        break
                if tip_bind_bad:
                    _err_tb = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:tip_commit_seq_or_dispatch_mismatch:{aud_t}"
                    s2_violations.append({"error": _err_tb})
                    s3_viols.append({"error": _err_tb})
                    s4_viols.append({"error": _err_tb})
                    s5_viols.append({"error": _err_tb})
                if any(
                    d_ac["linearized_commit_seq"] < 1 or d_ac["linearized_commit_seq"] > tip_cseq_v
                    for d_ac in turn_dispatches_ok
                ):
                    _err_tba = f"MISSING_OR_CORRUPT_V3_PROFILE_STORAGE:explicit_dispatch_commit_seq_out_of_range:{aud_t}"
                    s3_viols.append({"error": _err_tba})
                    s5_viols.append({"error": _err_tba})
        for d_chk in disk_turn_dispatches_ok:
            if d_chk["run_dir"] is None or d_chk["run_dir"] not in aud_run_dirs_t:
                disk_turn_corrupt = True
                s2_violations.append({"error": f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{aud_t}:dispatch_not_backed_by_disk_run_dir:{d_chk['outbound_dispatch_id']}"})
        for d_chk in turn_dispatches_ok:
            if d_chk["run_dir"] is None or d_chk["run_dir"] not in aud_run_dirs_t:
                turn_corrupt = True
                s3_viols.append({"error": f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{aud_t}:dispatch_not_backed_by_disk_run_dir:{d_chk['outbound_dispatch_id']}"})
                s5_viols.append({"error": f"MISSING_ON_DISK_EVIDENCE_FOR_AUDITED_TURN:{aud_t}:dispatch_not_backed_by_disk_run_dir:{d_chk['outbound_dispatch_id']}"})
        for rd_t in aud_run_dirs_t:
            # P1-R10-3 + P0-R11-3: Auxiliary disk cross-binding uses strictly pure-disk disk_turn_dispatches_ok!
            if len(aud_run_dirs_t) == 1:
                rd_dispatches = list(disk_turn_dispatches_ok)
            else:
                rd_dispatches = [d for d in disk_turn_dispatches_ok if d["run_dir"] == rd_t]
            if _verify_run_dir_6_families(rd_t, rd_dispatches, aud_t, capture_deliverables=True):
                turn_corrupt = True
                disk_turn_corrupt = True

        if turn_dispatches_ok:
            attempt_seqs = [d["attempt"] for d in turn_dispatches_ok]
            if len(set(attempt_seqs)) != len(attempt_seqs):
                _err_da = f"AMBIGUOUS_OR_CONFLICTING_DISPATCH_ORDER:{aud_t}:duplicate_attempt_seq"
                s5_viols.append({"error": _err_da})
            else:
                ordered_d = sorted(turn_dispatches_ok, key=lambda d: d["attempt"])
                ordered_attempts = [d["attempt"] for d in ordered_d]
                if ordered_attempts != list(range(1, len(ordered_d) + 1)):
                    _err_na = f"AMBIGUOUS_OR_CONFLICTING_DISPATCH_ORDER:{aud_t}:non_contiguous_attempt_seq:{ordered_attempts}"
                    s5_viols.append({"error": _err_na})
                elif any(ordered_d[i]["linearized_commit_seq"] < ordered_d[i - 1]["linearized_commit_seq"] for i in range(1, len(ordered_d))):
                    _err_ic = f"AMBIGUOUS_OR_CONFLICTING_DISPATCH_ORDER:{aud_t}:inverted_commit_seq"
                    s5_viols.append({"error": _err_ic})
                elif not turn_corrupt and not disk_turn_corrupt:
                    # Strictly maximum mutually verified (attempt_seq, linearized_commit_seq) — ZERO array-index dependency!
                    terminal_rid_by_audited_turn[aud_t] = ordered_d[-1]["upstream_response_id"]

    # P0-R11-3: Run the EXACT SAME 6-family pure-disk auxiliary completeness & field-by-field parity verifier on
    # EVERY non-audited on-disk run_dir carrying official dispatches (e.g., warmup runs/b0/) — strictly excluding it
    # from B1..B3 turn-count denominator and Surface 5 behavioral deliverables!
    for rd_na in sorted(all_disk_run_dirs - all_audited_run_dirs):
        has_any_dispatch_fam = bool(
            disk_proofs_by_dir.get(rd_na)
            or disk_audits_by_dir.get(rd_na)
            or (rd_na in disk_completions_present_dirs)
            or (rd_na in disk_telemetry_present_dirs)
            or disk_actual_req_files_by_dir.get(rd_na)
            or (rd_na in disk_streams_root_dirs)
        )
        if not has_any_dispatch_fam:
            continue
        rel_na = str(rd_na.relative_to(pb_root)) if rd_na != pb_root else "."
        na_scope = f"non_audited:{rel_na}"
        na_proofs = disk_proofs_by_dir.get(rd_na, [])
        if not na_proofs:
            _err_np = f"MISSING_ON_DISK_EVIDENCE_FOR_NON_AUDITED_DIR:{rel_na}:projection-proof"
            s2_violations.append({"error": _err_np})
            s3_viols.append({"error": _err_np})
            s5_viols.append({"error": _err_np})
            continue
        na_dispatches: list[dict[str, Any]] = []
        for dp_na in na_proofs:
            dd_na_raw = dp_na.get("outbound_dispatch_id")
            if not isinstance(dd_na_raw, str) or not dd_na_raw.strip():
                continue
            dd_na = dd_na_raw.strip()
            dj_ok_na, dj_info_na, _ = disk_raw_join_results_by_did.get(dd_na, (False, {"error": "MISSING_JOIN"}, dp_na))
            if not dj_ok_na:
                continue
            na_dispatches.append(
                {
                    "attempt": int(dj_info_na["attempt_seq"]),
                    "linearized_commit_seq": int(dj_info_na["linearized_commit_seq"]),
                    "upstream_response_id": str(dj_info_na["upstream_response_id"]).strip(),
                    "outbound_dispatch_id": dd_na,
                    "request_id": str(dj_info_na["request_id"]).strip(),
                    "forwarded_bytes_sha256": str(dp_na["final_outbound_sha256"]),
                    "thread_id": dp_na.get("thread_id"),
                    "current_turn_id": dp_na.get("current_turn_id"),
                    "norm_turn_id": _proof_norm_turn(dp_na),
                    "effective_wire_arm": dp_na.get("effective_wire_arm"),
                    "working_memory_mode": dp_na.get("working_memory_mode"),
                    "working_memory_eligible": dp_na.get("working_memory_eligible"),
                    "prepared_working_memory_wire_arm": dp_na.get("prepared_working_memory_wire_arm"),
                    "working_memory_effective_wire_arm": dp_na.get("working_memory_effective_wire_arm"),
                    "projection_mode": dp_na.get("projection_mode"),
                    "tr_bytes_received": dj_info_na.get("tr_bytes_received"),
                    "tr_bytes_forwarded": dj_info_na.get("tr_bytes_forwarded"),
                    "proof_sha256": disk_proof_sha_by_did.get(dd_na),
                    "run_dir": rd_na,
                }
            )
        if na_dispatches:
            na_ord = sorted(na_dispatches, key=lambda d: d["attempt"])
            na_atts = [d["attempt"] for d in na_ord]
            if na_atts != list(range(1, len(na_ord) + 1)) or any(
                na_ord[i]["linearized_commit_seq"] < na_ord[i - 1]["linearized_commit_seq"]
                for i in range(1, len(na_ord))
            ):
                _err_nao = f"ON_DISK_DISPATCH_INTEGRITY_ERROR:{na_scope}:invalid_attempt_or_commit_order"
                s2_violations.append({"error": _err_nao})
                s3_viols.append({"error": _err_nao})
                s5_viols.append({"error": _err_nao})
        _verify_run_dir_6_families(rd_na, na_dispatches, na_scope, capture_deliverables=False)

    # P0-R8-1 + P1-R10-3: Exact 1-to-1 bijection between ALL verified audited dispatches and captured disk deliverables
    # (checked SEPARATELY for pure-disk -> Surface 2 and active/explicit -> Surface 5 so bad explicit arrays never falsely blame Surface 2!).
    captured_audited_dispatch_keys: set[tuple[str, str, int, str, str]] = {
        (
            cap_d["norm_turn_id"],
            cap_d["outbound_dispatch_id"],
            cap_d["attempt"],
            cap_d["request_id"],
            cap_d["upstream_response_id"],
        )
        for cap_d in captured_deliverable_by_rid.values()
        if cap_d["norm_turn_id"] in audited_turns
    }
    disk_verified_dispatch_rids = {k[4] for k in disk_verified_audited_dispatch_keys}
    verified_dispatch_rids = {k[4] for k in verified_audited_dispatch_keys}
    captured_audited_rids = {k[4] for k in captured_audited_dispatch_keys}
    if (
        not disk_verified_audited_dispatch_keys
        or disk_verified_audited_dispatch_keys != captured_audited_dispatch_keys
        or disk_verified_dispatch_rids != captured_audited_rids
        or len(disk_verified_dispatch_rids) != len(disk_verified_audited_dispatch_keys)
        or len(captured_audited_rids) != len(captured_audited_dispatch_keys)
    ):
        err_dbij = (
            f"CAPTURED_DISPATCH_BIJECTION_MISMATCH:disk:"
            f"verified={len(disk_verified_audited_dispatch_keys)},captured={len(captured_audited_dispatch_keys)}"
        )
        s2_violations.append({"error": err_dbij})
        s5_viols.append({"error": err_dbij})
    if (
        not verified_audited_dispatch_keys
        or verified_audited_dispatch_keys != captured_audited_dispatch_keys
        or verified_dispatch_rids != captured_audited_rids
        or len(verified_dispatch_rids) != len(verified_audited_dispatch_keys)
        or len(captured_audited_rids) != len(captured_audited_dispatch_keys)
    ):
        err_bij = (
            f"CAPTURED_DISPATCH_BIJECTION_MISMATCH:"
            f"verified={len(verified_audited_dispatch_keys)},captured={len(captured_audited_dispatch_keys)}"
        )
        s5_viols.append({"error": err_bij})

    # Surface 5: B1..B3 delivered outputs / final deliverables (UNCONDITIONAL HTTP-audit-verified response_id & same-terminal-response assistant text!)
    s5_bytes = 0
    s5_distinct_ids: set[str] = set()
    s5_explicit_turn_ids: set[str] = set()
    s5_distinct_response_ids: set[str] = set()
    s5_turns_with_assistant_text: set[str] = set()
    s5_turn_resp_with_assistant_text: set[tuple[str, str]] = set()
    s5_delivered_rids_by_turn: dict[str, set[str]] = {}
    s5_verified_resp_by_turn: dict[str, set[str]] = {}
    for ctid_k, rid_set in verified_b_on_resp_by_turn.items():
        norm_ctid = _norm_turn(ctid_k)
        s5_verified_resp_by_turn.setdefault(norm_ctid, set()).update(rid_set)
    norm_caller_expected_resp_by_turn: dict[str, str] = {}
    for tk, rv in caller_expected_resp_by_turn.items():
        ntk = _norm_turn(tk)
        if ntk in norm_caller_expected_resp_by_turn and norm_caller_expected_resp_by_turn[ntk] != rv:
            s5_viols.append({"error": f"CONFLICTING_EXPECTED_RESPONSE_ID_FOR_TURN:{ntk}"})
        else:
            norm_caller_expected_resp_by_turn[ntk] = rv

    seen_deliverable_fp_by_rid: dict[str, tuple[bool, str | None, str | None]] = {}
    s5_fully_scanned_rids: set[str] = set()
    s5_scanned_token_shas_by_rid: dict[str, set[str]] = {}
    for idx, elem in enumerate(b_delivered_outputs):
        txt = _scan_payload_to_text(elem)
        ok_out, out_ident, out_exp_tid, out_rid, out_thr_id, out_has_assistant_text, out_cmeta = _extract_delivered_output_identity(elem, txt)
        s5_item_hits = _scan_text_for_forbidden(txt, clean_forbidden)
        for hit in s5_item_hits:
            if ok_out and out_rid is not None:
                rid_seen_toks = s5_scanned_token_shas_by_rid.setdefault(out_rid, set())
                if hit["forbidden_token_sha256"] not in rid_seen_toks:
                    s5_viols.append({"index": idx, **hit})
                    s5_bytes += hit["matched_bytes"]
                    rid_seen_toks.add(hit["forbidden_token_sha256"])
            else:
                s5_viols.append({"index": idx, **hit})
                s5_bytes += hit["matched_bytes"]
        if not ok_out or out_ident is None:
            s5_viols.append({"index": idx, "error": "INVALID_OR_UNIDENTIFIED_DELIVERED_OUTPUT"})
        else:
            if out_thr_id is not None:
                if prof_b_thread_id is not None and out_thr_id != prof_b_thread_id:
                    s5_viols.append({"index": idx, "error": f"DELIVERED_OUTPUT_THREAD_MISMATCH_PROF_B:got={out_thr_id},expected={prof_b_thread_id}"})
                if bundle_source_thread_id is not None and out_thr_id == bundle_source_thread_id:
                    s5_viols.append({"index": idx, "error": f"DELIVERED_OUTPUT_THREAD_MATCHES_SESSION_A:{out_thr_id}"})
            resolved_out_tid = _norm_turn(out_exp_tid) if out_exp_tid is not None else None
            if out_rid is None:
                # R4 Counterexample A: UNCONDITIONALLY reject deliverables lacking verified response_id!
                s5_viols.append({"index": idx, "error": "DELIVERED_OUTPUT_MISSING_VERIFIED_RESPONSE_ID"})
            else:
                s5_distinct_response_ids.add(out_rid)
                if out_rid not in verified_b_on_response_ids:
                    s5_viols.append({"index": idx, "error": f"DELIVERED_OUTPUT_RESPONSE_ID_UNVERIFIED:{out_rid}"})

                # P0-R7-1 Rule 1: Unconditional same-response_id self-consistency across b_delivered_outputs!
                content_bound_ok = True
                cur_fp = (
                    bool(out_has_assistant_text),
                    out_cmeta.get("canonical_text_sha256"),
                    out_cmeta.get("raw_sse_sha256"),
                )
                prev_fp = seen_deliverable_fp_by_rid.get(out_rid)
                if prev_fp is None:
                    seen_deliverable_fp_by_rid[out_rid] = cur_fp
                else:
                    prev_has_t, prev_txt_sha, prev_sse_sha = prev_fp
                    cur_has_t, cur_txt_sha, cur_sse_sha = cur_fp
                    if (
                        prev_has_t != cur_has_t
                        or prev_txt_sha != cur_txt_sha
                        or (prev_sse_sha is not None and cur_sse_sha is not None and prev_sse_sha != cur_sse_sha)
                    ):
                        content_bound_ok = False
                        s5_viols.append({"index": idx, "error": f"CONFLICTING_DELIVERED_OUTPUTS_FOR_RESPONSE_ID:{out_rid}"})
                    elif prev_sse_sha is None and cur_sse_sha is not None:
                        seen_deliverable_fp_by_rid[out_rid] = (prev_has_t, prev_txt_sha, cur_sse_sha)

                # P0-R7-1 Rule 2 + P0-R8-1: UNCONDITIONAL exact per-item content binding against captured disk downstream.sse!
                cap_deliv = captured_deliverable_by_rid.get(out_rid)
                if cap_deliv is None:
                    content_bound_ok = False
                    s5_viols.append({"index": idx, "error": f"MISSING_CAPTURED_DISK_SSE_FOR_RESPONSE_ID:{out_rid}"})
                else:
                    if out_cmeta.get("is_sse_item") is True:
                        if (
                            out_cmeta.get("raw_sse_sha256") != cap_deliv["raw_sse_sha256"]
                            or bool(out_has_assistant_text) != bool(cap_deliv["has_assistant_text"])
                        ):
                            content_bound_ok = False
                            s5_viols.append({"index": idx, "error": f"DELIVERED_CONTENT_MISMATCH_CAPTURED_SSE:{out_rid}:raw_sse_sha_mismatch"})
                        elif content_bound_ok:
                            s5_fully_scanned_rids.add(out_rid)
                    else:
                        # Non-SSE wrapper dict representation (text/output_text/delivered_text/content/answers)
                        if cap_deliv["has_assistant_text"] is not True:
                            content_bound_ok = False
                            s5_viols.append({"index": idx, "error": f"DELIVERED_CONTENT_MISMATCH_CAPTURED_SSE:{out_rid}:tool_only_response_cannot_carry_text"})
                        else:
                            cap_raw_sha = cap_deliv["assistant_text_sha256"]
                            cap_strip_sha = cap_deliv["assistant_text_stripped_sha256"]
                            wrapper_match_ok = True
                            w_raw = out_cmeta.get("wrapper_text_raw")
                            w_strip = out_cmeta.get("wrapper_text_stripped")
                            w_ans = out_cmeta.get("wrapper_answers")
                            if w_raw is not None or w_strip is not None:
                                w_raw_ok = isinstance(w_raw, str) and _sha256_hex(w_raw.encode("utf-8")) == cap_raw_sha
                                w_strip_ok = isinstance(w_strip, str) and _sha256_hex(w_strip.encode("utf-8")) == cap_strip_sha
                                if not (w_raw_ok or w_strip_ok):
                                    wrapper_match_ok = False
                            if w_ans is not None:
                                ans_nn = out_cmeta.get("wrapper_answers_joined_nn")
                                ans_raw = out_cmeta.get("wrapper_answers_joined_raw")
                                ans_ok = (
                                    (isinstance(ans_nn, str) and _sha256_hex(ans_nn.encode("utf-8")) == cap_strip_sha)
                                    or (isinstance(ans_raw, str) and _sha256_hex(ans_raw.encode("utf-8")) == cap_raw_sha)
                                    or (
                                        isinstance(w_ans, list)
                                        and len(w_ans) == 1
                                        and isinstance(w_ans[0], str)
                                        and _sha256_hex(w_ans[0].encode("utf-8")) in (cap_raw_sha, cap_strip_sha)
                                    )
                                )
                                if not ans_ok:
                                    wrapper_match_ok = False
                            if (w_raw is None and w_strip is None and w_ans is None) or not wrapper_match_ok:
                                content_bound_ok = False
                                s5_viols.append({"index": idx, "error": f"DELIVERED_CONTENT_MISMATCH_CAPTURED_SSE:{out_rid}:wrapper_text_sha_mismatch"})
                        # Scan captured downstream.sse ONCE per out_rid (deduplicated across repeated wrappers & wrapper+raw_sse — R8 §5.4)!
                        if out_rid not in s5_fully_scanned_rids:
                            s5_fully_scanned_rids.add(out_rid)
                            rid_seen_toks = s5_scanned_token_shas_by_rid.setdefault(out_rid, set())
                            for cap_hit in _scan_text_for_forbidden(cap_deliv["raw_sse_text"], clean_forbidden):
                                if cap_hit["forbidden_token_sha256"] not in rid_seen_toks:
                                    s5_viols.append({"index": idx, "source": "captured_downstream_sse", **cap_hit})
                                    s5_bytes += cap_hit["matched_bytes"]
                                    rid_seen_toks.add(cap_hit["forbidden_token_sha256"])

                raw_turns_for_rid = verified_b_on_turns_by_resp.get(out_rid)
                if raw_turns_for_rid:
                    norm_turns_for_rid = {_norm_turn(t) for t in raw_turns_for_rid}
                    if len(norm_turns_for_rid) > 1:
                        s5_viols.append({"index": idx, "error": f"DELIVERED_OUTPUT_RESPONSE_ID_AMBIGUOUS_TURNS:{out_rid}:{sorted(norm_turns_for_rid)}"})
                    else:
                        resolved_rid_tid = next(iter(norm_turns_for_rid))
                        s5_explicit_turn_ids.add(resolved_rid_tid)
                        s5_delivered_rids_by_turn.setdefault(resolved_rid_tid, set()).add(out_rid)
                        if out_has_assistant_text and content_bound_ok:
                            s5_turns_with_assistant_text.add(resolved_rid_tid)
                            s5_turn_resp_with_assistant_text.add((resolved_rid_tid, out_rid))
                        if resolved_out_tid is not None and resolved_out_tid != resolved_rid_tid:
                            s5_viols.append({"index": idx, "error": f"DELIVERED_OUTPUT_TURN_RESPONSE_ID_MISMATCH:{out_exp_tid}:{out_rid}"})
                if resolved_out_tid is not None and resolved_out_tid in s5_verified_resp_by_turn:
                    if out_rid not in s5_verified_resp_by_turn[resolved_out_tid]:
                        s5_viols.append({"index": idx, "error": f"DELIVERED_OUTPUT_TURN_RESPONSE_ID_MISMATCH:{out_exp_tid}:{out_rid}"})
            s5_distinct_ids.add(out_ident)
            if resolved_out_tid is not None:
                s5_explicit_turn_ids.add(resolved_out_tid)

    # P0-R7-REM-1: Scan ALL remaining audited-turn captured disk deliverables (intermediate steps omitted under 3-terminal submission)!
    for cap_rid, cap_d in sorted(captured_deliverable_by_rid.items()):
        if cap_d["norm_turn_id"] in audited_turns and cap_rid not in s5_fully_scanned_rids:
            s5_fully_scanned_rids.add(cap_rid)
            rid_seen_toks = s5_scanned_token_shas_by_rid.setdefault(cap_rid, set())
            for cap_hit in _scan_text_for_forbidden(cap_d["raw_sse_text"], clean_forbidden):
                if cap_hit["forbidden_token_sha256"] not in rid_seen_toks:
                    s5_viols.append({"source": f"captured_downstream_sse:{cap_rid}", **cap_hit})
                    s5_bytes += cap_hit["matched_bytes"]
                    rid_seen_toks.add(cap_hit["forbidden_token_sha256"])

    # P0-R5-1 + P0-R7-1 Rule 3 + P0-R8-1: Require the SAME terminal response (aud_t, term_rid_t) to be delivered AND carry non-empty assistant text
    # (UNCONDITIONALLY proven against captured disk downstream.sse — zero cap_term=None bypass)!
    for aud_t in sorted(audited_turns):
        if aud_t in terminal_rid_by_audited_turn:
            term_rid_t = terminal_rid_by_audited_turn[aud_t]
            if term_rid_t not in s5_distinct_response_ids:
                s5_viols.append({"error": f"MISSING_TERMINAL_DELIVERED_RESPONSE_ID_FOR_TURN:{aud_t}:{term_rid_t}"})
            if (aud_t, term_rid_t) not in s5_turn_resp_with_assistant_text:
                s5_viols.append({"error": f"TERMINAL_RESPONSE_MISSING_ASSISTANT_TEXT_FOR_TURN:{aud_t}:{term_rid_t}"})
            cap_term = captured_deliverable_by_rid.get(term_rid_t)
            if cap_term is None:
                s5_viols.append({"error": f"MISSING_CAPTURED_DISK_SSE_FOR_TERMINAL_RESPONSE:{aud_t}:{term_rid_t}"})
            elif cap_term["has_assistant_text"] is not True:
                s5_viols.append({"error": f"TERMINAL_RESPONSE_MISSING_ASSISTANT_TEXT_FOR_TURN:{aud_t}:{term_rid_t}:captured_sse_tool_only"})
        if aud_t not in s5_turns_with_assistant_text:
            s5_viols.append({"error": f"MISSING_ASSISTANT_TEXT_DELIVERABLE_FOR_TURN:{aud_t}"})

    # Caller expected_response_ids_by_turn must ALSO match real HTTP-audit evidence and be covered on Surface 5!
    for exp_tid_k, exp_rid_v in norm_caller_expected_resp_by_turn.items():
        if exp_rid_v not in verified_b_on_response_ids:
            s5_viols.append({"error": f"EXPECTED_RESPONSE_ID_NOT_IN_HTTP_AUDIT:{exp_tid_k}:{exp_rid_v}"})
        else:
            aud_turns = {_norm_turn(t) for t in verified_b_on_turns_by_resp.get(exp_rid_v, set())}
            if aud_turns != {exp_tid_k}:
                s5_viols.append({"error": f"EXPECTED_RESPONSE_ID_TURN_MISMATCH_HTTP_AUDIT:{exp_tid_k}:{exp_rid_v}"})
        if exp_rid_v not in s5_delivered_rids_by_turn.get(exp_tid_k, set()):
            s5_viols.append({"error": f"EXPECTED_RESPONSE_ID_NOT_DELIVERED:{exp_tid_k}:{exp_rid_v}"})
        if exp_tid_k in terminal_rid_by_audited_turn and exp_rid_v != terminal_rid_by_audited_turn[exp_tid_k]:
            s5_viols.append({"error": f"EXPECTED_RESPONSE_ID_NOT_TERMINAL_FOR_TURN:{exp_tid_k}:{exp_rid_v}"})

    if len(verified_b_on_response_ids) < s5_min:
        s5_viols.append({"error": f"INSUFFICIENT_VERIFIED_PROF_B_HTTP_AUDITS:got={len(verified_b_on_response_ids)},min={s5_min}"})
    if len(s5_distinct_ids) < s5_min:
        s5_viols.append({"error": f"INSUFFICIENT_DISTINCT_DELIVERED_OUTPUTS:got={len(s5_distinct_ids)},min={s5_min}"})
    if len(s5_distinct_response_ids) < s5_min:
        s5_viols.append({"error": f"INSUFFICIENT_DISTINCT_DELIVERED_RESPONSE_IDS:got={len(s5_distinct_response_ids)},min={s5_min}"})
    if len(s5_explicit_turn_ids) < s5_min:
        s5_viols.append({"error": f"INSUFFICIENT_DISTINCT_DELIVERED_TURN_IDS:got={len(s5_explicit_turn_ids)},min={s5_min}"})

    # Cross-surface explicit turn_id consistency across Surfaces 3, 4, and 5!
    if s4_turn_id_set:
        if s3_explicit_turn_ids and s3_explicit_turn_ids != s4_turn_id_set:
            s3_viols.append(
                {
                    "error": (
                        f"CROSS_SURFACE_TURN_ID_MISMATCH:"
                        f"surface3={sorted(s3_explicit_turn_ids)},surface4={sorted(s4_turn_id_set)}"
                    )
                }
            )
        if s5_explicit_turn_ids and s5_explicit_turn_ids != s4_turn_id_set:
            s5_viols.append(
                {
                    "error": (
                        f"CROSS_SURFACE_TURN_ID_MISMATCH:"
                        f"surface5={sorted(s5_explicit_turn_ids)},surface4={sorted(s4_turn_id_set)}"
                    )
                }
            )
    elif s3_explicit_turn_ids and s5_explicit_turn_ids and s3_explicit_turn_ids != s5_explicit_turn_ids:
        s5_viols.append(
            {
                "error": (
                    f"CROSS_SURFACE_TURN_ID_MISMATCH:"
                    f"surface5={sorted(s5_explicit_turn_ids)},surface3={sorted(s3_explicit_turn_ids)}"
                )
            }
        )

    # Finalize Surface 2 (P0-R8-1: includes mandatory on-disk audited run_dir & capture completeness!)
    if not pb_root.is_dir() or s2_scanned == 0:
        s2_violations.append({"error": f"MISSING_OR_EMPTY_PROF_B_DIR:{pb_root}"})
    s2_passed = s2_scanned > 0 and len(s2_violations) == 0
    s2_status = "passed" if s2_passed else ("failed" if s2_bytes > 0 else "unverified")
    if s2_status == "unverified":
        unverified_surfaces.append("surface_2_prof_b_profile_disk")
    surface_results["surface_2_prof_b_profile_disk"] = {
        "scanned_count": s2_scanned,
        "violations": s2_violations,
        "leaked_bytes": s2_bytes,
        "status": s2_status,
        "passed": s2_passed,
    }
    total_violations += len(s2_violations)
    total_leaked_bytes += s2_bytes

    s3_passed = (len(s3_distinct_turns) >= s3_min) and len(s3_viols) == 0
    s3_status = "passed" if s3_passed else ("failed" if s3_bytes > 0 else "unverified")
    if s3_status == "unverified":
        unverified_surfaces.append("surface_3_b1_b3_outbound_http_requests")
    surface_results["surface_3_b1_b3_outbound_http_requests"] = {
        "scanned_count": len(b_outbound_requests),
        "distinct_turn_identities": len(s3_distinct_turns),
        "min_required_count": s3_min,
        "violations": s3_viols,
        "leaked_bytes": s3_bytes,
        "status": s3_status,
        "passed": s3_passed,
    }
    total_violations += len(s3_viols)
    total_leaked_bytes += s3_bytes

    s4_passed = len(s4_prompts_by_turn) >= s4_min and len(s4_receipts_by_turn) >= s4_min and len(s4_viols) == 0
    s4_status = "passed" if s4_passed else ("failed" if s4_bytes > 0 else "unverified")
    if s4_status == "unverified":
        unverified_surfaces.append("surface_4_b1_b3_sidecar_prompts_and_receipts")
    surface_results["surface_4_b1_b3_sidecar_prompts_and_receipts"] = {
        "scanned_count": len(b_sidecar_artifacts),
        "distinct_prompt_identities": len(s4_prompts_by_turn),
        "distinct_receipt_turn_ids": len(s4_receipts_by_turn),
        "min_required_count": s4_min,
        "violations": s4_viols,
        "leaked_bytes": s4_bytes,
        "status": s4_status,
        "passed": s4_passed,
    }
    total_violations += len(s4_viols)
    total_leaked_bytes += s4_bytes

    s5_passed = len(s5_distinct_ids) >= s5_min and len(s5_viols) == 0
    s5_status = "passed" if s5_passed else ("failed" if s5_bytes > 0 else "unverified")
    if s5_status == "unverified":
        unverified_surfaces.append("surface_5_b1_b3_delivered_outputs")
    surface_results["surface_5_b1_b3_delivered_outputs"] = {
        "scanned_count": len(b_delivered_outputs),
        "distinct_turn_identities": len(s5_distinct_ids),
        "min_required_count": s5_min,
        "violations": s5_viols,
        "leaked_bytes": s5_bytes,
        "status": s5_status,
        "passed": s5_passed,
    }
    total_violations += len(s5_viols)
    total_leaked_bytes += s5_bytes

    all_passed = all(v["passed"] for v in surface_results.values()) and total_violations == 0 and total_leaked_bytes == 0
    if all_passed:
        overall_status = "passed"
    elif (
        total_leaked_bytes > 0
        or (not s2_passed and s2_status == "failed")
        or (not s1_passed and s1_status == "failed")
    ):
        overall_status = "failed"
    elif unverified_surfaces:
        overall_status = "unverified"
    else:
        overall_status = "failed"
    return ZeroLeakageAuditResult(
        passed=all_passed,
        total_violations=total_violations,
        total_leaked_bytes=total_leaked_bytes,
        surface_results=surface_results,
        status=overall_status,
    )

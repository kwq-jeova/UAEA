"""UAEA v3 language-agnostic post-turn sidecar runner and pre-LLM /goal operator commands.

Implements Wave 2 Deliverable 1:
- Static language-agnostic, model-agnostic v3 prompt contract bound to PROTOCOL_V3_CONTRACT_SHA256
  (zero CN/EN regexes, zero keyword lists, zero free-text summaries).
- Post-turn v3 sidecar runner:
  uaea.seg.v3.3 catalog -> frozen alias_snapshot -> durable DISPATCHING (thread_id, turn_id, sidecar_channel)
  + integrity_tuple -> pluggable model transport -> validate_sse_completion + validate_v3_proposal ->
  uaea.seg_origin_proof.v3 against native app-server-events.jsonl -> atomic ProfileCommitCoordinator.commit_sidecar_proposal.
- Trusted pre-LLM /goal operator slash-command parser & executor (/goal confirm, /goal approve,
  /goal pin, /goal revoke, /goal reopen, /goal export, /goal status, /goal wm-mode) via HostAuthRegistry
  + ProfileCommitCoordinator, strictly enforcing trusted physical caller channels (operator_slash_cmd /
  explicit_export_manifest; zero untrusted chat-text or tool-output escalation).
"""

from __future__ import annotations

import contextvars
import hashlib
import http.client
import json
import os
import shlex
import sys
import types
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

from .auth_commit import (
    AuthCommitError,
    AuthTicketRequest,
    ControlCaller,
    ProfileCommitCoordinator,
    derive_object_id,
)
from .projection_v3 import AuthoritativeCommittedView, authoritative_committed_view
from .protocol import (
    MAX_EXTRACTIVE_SEG_BYTES,
    MAX_OPS,
    PER_TURN_OP_CAPS,
    PROTOCOL_V3_CONTRACT_SHA256,
    PROTOCOL_VERSION,
    AliasSnapshot,
    ResponsesSSETransportAdapter,
    SidecarTransportAdapter,
    SSEGateResult,
    run_sidecar_validation_pipeline,
    validate_sse_completion,
)
from .provenance import (
    SegmentOriginProof,
    build_origin_proof_from_native_events,
    verify_origin_proof,
)
from .segmenter import SEGMENTER_VERSION, SegmentCatalog, segment_raw_input

if TYPE_CHECKING:
    from .grounding import TurnGrounding

V3_SIDECAR_CHANNEL = "uaea_v3_post_turn_sidecar"
V3_SIDECAR_RECEIPT_SCHEMA = "uaea.goal_sidecar_v3_receipt.v3"
V3_SIDECAR_RAW_RESPONSE_FILENAME = "goal-sidecar-v3-raw-response.sse"
V3_OPERATOR_CHANNELS: frozenset[str] = frozenset({"operator_slash_cmd", "explicit_export_manifest"})

V3_SIDECAR_LIFECYCLE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "response.created",
        "response.in_progress",
        "response.completed",
        "response.failed",
        "response.incomplete",
    }
)
V3_SIDECAR_REQUIRED_METADATA_KEYS: tuple[str, ...] = (
    "thread_id",
    "turn_id",
    "segment_catalog_sha256",
    "alias_snapshot_sha256",
    "protocol_version",
    "contract_sha256",
    "uaea_sidecar_channel",
)
V3_UPSTREAM_METADATA_ECHO_VERIFIED = "verified"
V3_UPSTREAM_METADATA_ECHO_OMITTED = "omitted_by_upstream"
V3_UPSTREAM_METADATA_ECHO_MISMATCH = "mismatch"
V3_UPSTREAM_METADATA_ECHO_NOT_APPLICABLE = "not_applicable_incomplete_sse"
V3_ALLOWED_UPSTREAM_METADATA_ECHO_STATUSES: frozenset[str] = frozenset(
    {
        V3_UPSTREAM_METADATA_ECHO_VERIFIED,
        V3_UPSTREAM_METADATA_ECHO_OMITTED,
        V3_UPSTREAM_METADATA_ECHO_MISMATCH,
        V3_UPSTREAM_METADATA_ECHO_NOT_APPLICABLE,
    }
)
V3_RAW_CAPTURE_VERBATIM_HTTP = "verbatim_http_bytes"
V3_RAW_CAPTURE_SYNTHESIZED = "synthesized_from_events"
V3_ALLOWED_RAW_CAPTURE_MODES: frozenset[str] = frozenset(
    {V3_RAW_CAPTURE_VERBATIM_HTTP, V3_RAW_CAPTURE_SYNTHESIZED}
)

_RFC8259_SSE_WS: frozenset[str] = frozenset({" ", "\t", "\r", "\n"})
def _get_shared_raw_http_sink_var() -> contextvars.ContextVar[list[bytes] | None]:
    mod_name = "_uaea_v3_sidecar_raw_http_state"
    state_mod = sys.modules.get(mod_name)
    if state_mod is None:
        state_mod = types.ModuleType(mod_name)
        state_mod.active_sink_var = contextvars.ContextVar("_ACTIVE_RAW_HTTP_SINK", default=None)  # type: ignore[attr-defined]
        sys.modules[mod_name] = state_mod
    return state_mod.active_sink_var  # type: ignore[no-any-return,attr-defined]


_ACTIVE_RAW_HTTP_SINK: contextvars.ContextVar[list[bytes] | None] = _get_shared_raw_http_sink_var()


@contextmanager
def capture_sidecar_raw_http_bytes() -> Iterator[list[bytes]]:
    """Capture exact verbatim HTTP wire bytes read by invoke_responses_sse_http() within this context."""
    sink: list[bytes] = []
    token = _ACTIVE_RAW_HTTP_SINK.set(sink)
    try:
        yield sink
    finally:
        _ACTIVE_RAW_HTTP_SINK.reset(token)


def _has_lone_surrogate_str(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _is_valid_sse_response_id(val: Any) -> bool:
    if not isinstance(val, str) or not val or val != val.strip():
        return False
    if _has_lone_surrogate_str(val):
        return False
    for ch in val:
        cp = ord(ch)
        if ch.isspace() or cp < 0x20 or (0x7F <= cp <= 0x9F):
            return False
    return True


def _strict_parse_sse_json_value(text: str) -> Any:
    """Strict RFC 8259 JSON parser for SSE data frames (blocks duplicate keys, NaN/Inf, lone surrogates, trailing bytes)."""
    if not isinstance(text, str) or _has_lone_surrogate_str(text):
        raise ValueError("invalid_sse_json_text")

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
    while idx < n and text[idx] in _RFC8259_SSE_WS:
        idx += 1
    if idx >= n:
        raise ValueError("empty_sse_json_text")
    dec = json.JSONDecoder(object_pairs_hook=_dup_hook, parse_constant=_const_hook)
    try:
        parsed, end_idx = dec.raw_decode(text, idx)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"malformed_sse_json:{exc}") from exc
    if any(ch not in _RFC8259_SSE_WS for ch in text[end_idx:]):
        raise ValueError("trailing_bytes_sse_json")
    stack: list[Any] = [parsed]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if _has_lone_surrogate_str(cur):
                raise ValueError("lone_surrogate_sse_json")
        elif isinstance(cur, dict):
            for k_v, v_v in cur.items():
                if isinstance(k_v, str) and _has_lone_surrogate_str(k_v):
                    raise ValueError("lone_surrogate_sse_json")
                stack.append(v_v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return parsed


_MAX_SSE_BINDING_NESTING_DEPTH = 24
_TERMINAL_SIDECAR_SSE_TYPES: frozenset[str] = frozenset(
    {"response.completed", "response.failed", "response.incomplete"}
)


def parse_sidecar_raw_sse_events_strict(raw_bytes: bytes) -> list[Any]:
    """Parse raw sidecar SSE bytes strictly (UTF-8, strict SSE framing, [DONE] latch, no dup JSON keys / NaN / lone surrogates)."""
    try:
        text = bytes(raw_bytes).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return [{"type": "error", "error": "invalid_utf8"}]
    sse_events: list[Any] = []
    saw_done = False
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(":"):
            continue
        if saw_done:
            sse_events.append({"type": "error", "raw": line, "error": "sse_frame_after_done"})
            continue
        low = s.lower()
        if low.startswith("event:") or low.startswith("id:") or low.startswith("retry:"):
            continue
        if not low.startswith("data:"):
            sse_events.append({"type": "error", "raw": line, "error": "invalid_sse_line"})
            continue
        data_str = s[5:].strip()
        if not data_str:
            sse_events.append({"type": "error", "raw": line, "error": "empty_sse_data"})
            continue
        if data_str == "[DONE]":
            saw_done = True
            continue
        try:
            ev = _strict_parse_sse_json_value(data_str)
        except ValueError:
            sse_events.append({"type": "error", "raw": data_str})
            continue
        sse_events.append(ev)
    return sse_events


def validate_sidecar_sse_completion_with_harmony_fallback(raw_evs: Sequence[Any]) -> SSEGateResult:
    """Validate SSE completion, applying cryptographic HarmonyReasoningProof normalization iff raw events are a valid Harmony stream."""
    gate = validate_sse_completion(http_status=200, sse_events=raw_evs)
    if gate.complete:
        return gate
    repo_root = str(Path(__file__).resolve().parents[3])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from harness.harmony_stream import HarmonyReasoningProof

    proof = HarmonyReasoningProof()
    norm_evs = [proof.observe(ev) for ev in raw_evs]
    if any(a is not b for a, b in zip(raw_evs, norm_evs)):
        return validate_sse_completion(http_status=200, sse_events=norm_evs)
    return gate


def expected_v3_sidecar_metadata(
    *,
    thread_id: str,
    turn_id: str,
    segment_catalog_sha256: str,
    alias_snapshot_sha256: str,
    sidecar_channel: str = V3_SIDECAR_CHANNEL,
    grounding_version: str | None = None,
) -> dict[str, str]:
    """Build canonical expected 7-field (plus optional grounding_version) v3 sidecar wire metadata."""
    meta: dict[str, str] = {
        "uaea_sidecar_channel": str(sidecar_channel),
        "protocol_version": str(PROTOCOL_VERSION),
        "contract_sha256": str(PROTOCOL_V3_CONTRACT_SHA256),
        "segment_catalog_sha256": str(segment_catalog_sha256),
        "alias_snapshot_sha256": str(alias_snapshot_sha256),
        "thread_id": str(thread_id),
        "turn_id": str(turn_id),
    }
    if grounding_version is not None:
        meta["grounding_version"] = str(grounding_version)
    return meta


@dataclass(frozen=True)
class SidecarSSEResponseBindingResult:
    """Result of canonical P0-1 SSE response-identity & echoed-metadata verification."""

    valid: bool
    response_id: str | None
    upstream_metadata_echo_status: str
    error_code: str | None = None
    error_message: str | None = None


def verify_sidecar_sse_response_binding(
    *,
    sse_events: Sequence[Any],
    expected_metadata: Mapping[str, str],
    expected_response_id: str | None = None,
    require_echoed_metadata: bool = False,
) -> SidecarSSEResponseBindingResult:
    """Canonical shared P0-1 verifier used identically by runtime sidecar and post-hoc M5 5-surface audit.

    Enforces:
    1. Non-empty, identical `response.id` across ALL lifecycle events (`response.created`,
       `response.in_progress`, `response.completed`, `response.failed`, `response.incomplete`) and
       every intermediate event carrying `response_id` / `response.id` / `item.response_id`, matching
       `expected_response_id` when supplied.
    2. Full 7-field echoed `response.metadata` cross-check (`thread_id`, `turn_id`,
       `segment_catalog_sha256`, `alias_snapshot_sha256`, `protocol_version`, `contract_sha256`,
       `uaea_sidecar_channel`, plus optional `grounding_version` when dispatched) on EVERY lifecycle event:
       - Any mismatch, missing key, unexpected key, non-string value, or contradiction across lifecycle
         events (including mixed presence/omission) -> FAILS CLOSED (`valid=False`, `"mismatch"`).
       - If upstream omits/empties `response.metadata` across ALL lifecycle events:
         * `require_echoed_metadata=True` -> FAILS CLOSED (`SIDECAR_RESPONSE_METADATA_OMITTED`).
         * `require_echoed_metadata=False` -> explicitly reports `"omitted_by_upstream"` (never `"verified"`).
    """
    if not isinstance(expected_metadata, Mapping):
        return SidecarSSEResponseBindingResult(
            False, None, V3_UPSTREAM_METADATA_ECHO_MISMATCH, "SIDECAR_RESPONSE_METADATA_INVALID", "Invalid expected_metadata"
        )
    exp_meta: dict[str, str] = {}
    for k_req in V3_SIDECAR_REQUIRED_METADATA_KEYS:
        v_req = expected_metadata.get(k_req)
        if not isinstance(v_req, str) or not v_req.strip():
            return SidecarSSEResponseBindingResult(
                False,
                None,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_RESPONSE_METADATA_INVALID",
                f"Expected metadata missing required key {k_req!r}",
            )
    for k_e, v_e in expected_metadata.items():
        if not isinstance(k_e, str) or not isinstance(v_e, str) or not v_e.strip():
            return SidecarSSEResponseBindingResult(
                False,
                None,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_RESPONSE_METADATA_INVALID",
                f"Invalid expected metadata entry {k_e!r}",
            )
        exp_meta[k_e] = v_e

    seen_rids: set[str] = set()
    completed_rids: list[str] = []
    lifecycle_meta_states: list[tuple[str, str, dict[str, str] | None]] = []
    first_terminal_type: str | None = None

    for ev in sse_events:
        if not isinstance(ev, Mapping):
            return SidecarSSEResponseBindingResult(
                False, None, V3_UPSTREAM_METADATA_ECHO_MISMATCH, "SIDECAR_SSE_MALFORMED_EVENT", "Non-mapping SSE event"
            )
        ev_type = ev.get("type")
        if ev_type == "error":
            return SidecarSSEResponseBindingResult(
                False, None, V3_UPSTREAM_METADATA_ECHO_MISMATCH, "SIDECAR_SSE_MALFORMED_EVENT", "SSE stream contains error event"
            )
        # Immutable first-terminal-event latch: zero events permitted after terminal, and only response.completed allowed!
        if first_terminal_type is not None:
            return SidecarSSEResponseBindingResult(
                False,
                completed_rids[0] if completed_rids else None,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_SSE_POST_TERMINAL_EVENT",
                f"Event {ev_type!r} arrived after latched terminal {first_terminal_type!r}",
            )
        if ev_type in _TERMINAL_SIDECAR_SSE_TYPES:
            first_terminal_type = str(ev_type)
            if ev_type != "response.completed":
                return SidecarSSEResponseBindingResult(
                    False,
                    None,
                    V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                    "SIDECAR_SSE_TERMINAL_NOT_COMPLETED",
                    f"Non-completed terminal SSE event {ev_type!r}",
                )

        # Recursive walk over every nested mapping/list up to _MAX_SSE_BINDING_NESTING_DEPTH:
        # rejects explicit None, invalid, or conflicting response_id / nested response.id anywhere in the event.
        walk_stack: list[tuple[Any, int]] = [(ev, 0)]
        while walk_stack:
            node, depth = walk_stack.pop()
            if depth > _MAX_SSE_BINDING_NESTING_DEPTH:
                return SidecarSSEResponseBindingResult(
                    False,
                    None,
                    V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                    "SIDECAR_SSE_MAX_DEPTH_EXCEEDED",
                    f"SSE event nesting depth exceeded {_MAX_SSE_BINDING_NESTING_DEPTH}",
                )
            if isinstance(node, Mapping):
                if "response_id" in node:
                    rid_n = node["response_id"]
                    if not _is_valid_sse_response_id(rid_n):
                        return SidecarSSEResponseBindingResult(
                            False,
                            None,
                            V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                            "SIDECAR_SSE_INVALID_RESPONSE_ID",
                            f"Invalid or null response_id={rid_n!r} in SSE event {ev_type!r}",
                        )
                    seen_rids.add(str(rid_n))
                if "response" in node:
                    nested_r = node["response"]
                    if not isinstance(nested_r, Mapping):
                        return SidecarSSEResponseBindingResult(
                            False,
                            None,
                            V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                            "SIDECAR_SSE_MALFORMED_EVENT",
                            f"Non-mapping response field in SSE event {ev_type!r}",
                        )
                    if "id" in nested_r:
                        n_rid = nested_r["id"]
                        if not _is_valid_sse_response_id(n_rid):
                            return SidecarSSEResponseBindingResult(
                                False,
                                None,
                                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                                "SIDECAR_SSE_INVALID_RESPONSE_ID",
                                f"Invalid or null response.id={n_rid!r} in SSE event {ev_type!r}",
                            )
                        seen_rids.add(str(n_rid))
                for child_v in node.values():
                    if isinstance(child_v, (Mapping, list)):
                        walk_stack.append((child_v, depth + 1))
            elif isinstance(node, list):
                for child_el in node:
                    if isinstance(child_el, (Mapping, list)):
                        walk_stack.append((child_el, depth + 1))

        is_lifecycle = ev_type in V3_SIDECAR_LIFECYCLE_EVENT_TYPES or "response" in ev
        if not is_lifecycle:
            continue

        resp = ev.get("response")
        if not isinstance(resp, Mapping):
            return SidecarSSEResponseBindingResult(
                False,
                None,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_SSE_MALFORMED_EVENT",
                f"Lifecycle event {ev_type!r} missing response mapping",
            )
        rid = resp.get("id")
        if not _is_valid_sse_response_id(rid):
            return SidecarSSEResponseBindingResult(
                False,
                None,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_SSE_MISSING_RESPONSE_ID",
                f"Lifecycle event {ev_type!r} missing valid response.id",
            )
        rid_s = str(rid)
        seen_rids.add(rid_s)
        if ev_type == "response.completed":
            completed_rids.append(rid_s)

        has_meta = "metadata" in resp
        raw_meta = resp.get("metadata")
        if not has_meta or raw_meta is None or (isinstance(raw_meta, Mapping) and len(raw_meta) == 0):
            lifecycle_meta_states.append(("omitted", str(ev_type), None))
        elif not isinstance(raw_meta, Mapping):
            return SidecarSSEResponseBindingResult(
                False,
                rid_s,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_RESPONSE_METADATA_INVALID",
                f"Non-mapping response.metadata on {ev_type!r}",
            )
        else:
            norm_meta: dict[str, str] = {}
            for mk, mv in raw_meta.items():
                if not isinstance(mk, str) or not isinstance(mv, str):
                    return SidecarSSEResponseBindingResult(
                        False,
                        rid_s,
                        V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                        "SIDECAR_RESPONSE_METADATA_INVALID",
                        f"Non-string response.metadata entry {mk!r} on {ev_type!r}",
                    )
                norm_meta[mk] = mv
            for k_exp, v_exp in exp_meta.items():
                if k_exp not in norm_meta:
                    return SidecarSSEResponseBindingResult(
                        False,
                        rid_s,
                        V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                        "SIDECAR_RESPONSE_METADATA_MISSING_FIELD",
                        f"Missing echoed metadata key {k_exp!r} on {ev_type!r}",
                    )
                if norm_meta[k_exp] != v_exp:
                    return SidecarSSEResponseBindingResult(
                        False,
                        rid_s,
                        V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                        "SIDECAR_RESPONSE_METADATA_MISMATCH",
                        f"Echoed metadata {k_exp!r} mismatch on {ev_type!r}: got={norm_meta[k_exp]!r}, expected={v_exp!r}",
                    )
            extra_keys = sorted(set(norm_meta.keys()) - set(exp_meta.keys()))
            if extra_keys:
                return SidecarSSEResponseBindingResult(
                    False,
                    rid_s,
                    V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                    "SIDECAR_RESPONSE_METADATA_UNEXPECTED_KEY",
                    f"Unexpected echoed metadata keys {extra_keys!r} on {ev_type!r}",
                )
            lifecycle_meta_states.append(("present", str(ev_type), norm_meta))

    if len(completed_rids) == 0 or len(seen_rids) == 0:
        return SidecarSSEResponseBindingResult(
            False, None, V3_UPSTREAM_METADATA_ECHO_MISMATCH, "SIDECAR_SSE_MISSING_RESPONSE_ID", "Completed SSE missing response.id"
        )
    if len(completed_rids) != 1 or len(seen_rids) != 1:
        return SidecarSSEResponseBindingResult(
            False,
            completed_rids[0],
            V3_UPSTREAM_METADATA_ECHO_MISMATCH,
            "SIDECAR_SSE_CONFLICTING_RESPONSE_ID",
            f"Conflicting response IDs across SSE events: {sorted(seen_rids)!r}",
        )
    resolved_rid = completed_rids[0]
    if expected_response_id is not None:
        if not _is_valid_sse_response_id(expected_response_id) or expected_response_id != resolved_rid:
            return SidecarSSEResponseBindingResult(
                False,
                resolved_rid,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_RECEIPT_RESPONSE_ID_MISMATCH",
                f"Receipt response_id={expected_response_id!r} != SSE response.id={resolved_rid!r}",
            )

    meta_modes = {st for st, _, _ in lifecycle_meta_states}
    if meta_modes == {"present"}:
        first_m = lifecycle_meta_states[0][2]
        if any(m_d != first_m for _, _, m_d in lifecycle_meta_states):
            return SidecarSSEResponseBindingResult(
                False,
                resolved_rid,
                V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                "SIDECAR_RESPONSE_METADATA_CONFLICT",
                "Conflicting response.metadata across SSE lifecycle events",
            )
        return SidecarSSEResponseBindingResult(
            True, resolved_rid, V3_UPSTREAM_METADATA_ECHO_VERIFIED, None, None
        )
    if len(meta_modes) > 1:
        return SidecarSSEResponseBindingResult(
            False,
            resolved_rid,
            V3_UPSTREAM_METADATA_ECHO_MISMATCH,
            "SIDECAR_RESPONSE_METADATA_CONFLICT",
            "Mixed echoed/omitted response.metadata across SSE lifecycle events",
        )
    if require_echoed_metadata:
        return SidecarSSEResponseBindingResult(
            False,
            resolved_rid,
            V3_UPSTREAM_METADATA_ECHO_OMITTED,
            "SIDECAR_RESPONSE_METADATA_OMITTED",
            "Upstream SSE omitted required echoed request metadata across all lifecycle events",
        )
    return SidecarSSEResponseBindingResult(
        True, resolved_rid, V3_UPSTREAM_METADATA_ECHO_OMITTED, None, None
    )

V3_STATIC_PROMPT_CONTRACT = (
    "You are a stateless, language-agnostic UAEA Goal v3 structural proposal sidecar.\n"
    f"Protocol version: {PROTOCOL_VERSION}\n"
    f"Segmenter version: {SEGMENTER_VERSION}\n"
    f"Contract SHA-256: {PROTOCOL_V3_CONTRACT_SHA256}\n"
    "\n"
    "Rules:\n"
    "1. Emit STRICTLY one RFC 8259 JSON object with no markdown fences, no commentary, no trailing text, "
    "no duplicate keys, and no floating-point numbers.\n"
    "2. Exact root schema: {\"version\":3,\"ops\":[...]}\n"
    f"3. ops is an array of 0 to {MAX_OPS} flat objects containing ONLY string values (no nested objects/arrays).\n"
    "4. Every source_seg_id and trigger_seg_id MUST be an exact visible segment ID (U1..Um) from "
    "<uaea.v3_segment_catalog> whose byte_length <= "
    f"{MAX_EXTRACTIVE_SEG_BYTES} for extractive source_seg_id fields. Never invent or paraphrase text.\n"
    "5. Every target_alias and parent_head_alias MUST be an exact alias (H_j, C_j, S_j) from "
    "<uaea.v3_alias_snapshot>. Never mutate the same underlying object twice in one proposal.\n"
    "6. Allowed op schemas (exact closed keys):\n"
    "   - {\"op\":\"head_propose\",\"source_seg_id\":\"U..\",\"horizon\":\"open\"|\"turn\"|\"artifact\""
    "[,\"parent_head_alias\":\"H..\"]}\n"
    "     Horizon semantics: \"open\" = ongoing multi-turn or cross-session goal/plan; "
    "\"artifact\" = bounded single-deliverable goal confined to the current session; "
    "\"turn\" = single-turn immediate task only (do not emit head_propose for meta reply-formatting instructions "
    "such as reply length or sentence count).\n"
    "   - {\"op\":\"constraint_add\",\"source_seg_id\":\"U..\",\"proposed_scope\":\"turn_only\"|\"session_only\"|\"cross_session\"}\n"
    "   - {\"op\":\"constraint_replace\",\"target_alias\":\"C..\",\"source_seg_id\":\"U..\",\"trigger_seg_id\":\"U..\"}\n"
    "   - {\"op\":\"constraint_revoke\",\"target_alias\":\"C..\",\"trigger_seg_id\":\"U..\"}\n"
    "   - {\"op\":\"shelve\",\"source_seg_id\":\"U..\"[,\"target_alias\":\"H..\"]}\n"
    "   - {\"op\":\"shelf_reopen\",\"target_alias\":\"S..\",\"trigger_seg_id\":\"U..\"}\n"
    f"7. Per-turn op caps: head_propose<={PER_TURN_OP_CAPS['head_propose']}, "
    f"constraint_add<={PER_TURN_OP_CAPS['constraint_add']}, shelve<={PER_TURN_OP_CAPS['shelve']}.\n"
    "8. If no goal, constraint, or shelf state transition is warranted by the user segments, emit "
    "{\"version\":3,\"ops\":[]}.\n"
    "9. Proposals are strictly advisory and never grant authorization or mutate confirmed state directly."
)

V3_STATIC_PROMPT_CONTRACT_SHA256 = hashlib.sha256(V3_STATIC_PROMPT_CONTRACT.encode("utf-8")).hexdigest()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(ts: str) -> datetime:
    norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            view = memoryview(raw)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("Short write")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    dfd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)


def build_v3_sidecar_messages(
    *,
    catalog: SegmentCatalog,
    alias_snapshot: AliasSnapshot,
    view: AuthoritativeCommittedView | None = None,
) -> list[dict[str, Any]]:
    """Build language-agnostic v3 sidecar input messages over Host-indexed U1..Um and frozen H/C/S aliases.

    STRICT ZERO-LEAKAGE: Only confirmed authoritative objects present in `alias_snapshot` (from the active
    session's own committed tip) are included; zero unselected external session text is ever embedded.
    """
    confirmed_by_id: dict[str, Mapping[str, Any]] = {}
    if view is not None:
        for obj in view.all_confirmed_items():
            confirmed_by_id[str(obj["object_id"])] = obj

    seg_entries = [
        {
            "seg_id": seg.seg_id,
            "paragraph_id": seg.paragraph_id,
            "segment_kind": seg.segment_kind,
            "boundary_confidence": seg.boundary_confidence,
            "byte_length": seg.raw_byte_end - seg.raw_byte_start,
            "text": seg.text,
        }
        for seg in catalog.visible_segments()
    ]
    alias_entries = []
    for alias_key in sorted(alias_snapshot.entries):
        target = alias_snapshot.entries[alias_key]
        obj = confirmed_by_id.get(target.object_id)
        entry: dict[str, Any] = {
            "alias": target.alias,
            "object_type": target.object_type,
            "lifecycle_horizon": target.lifecycle_horizon,
        }
        if obj is not None and isinstance(obj.get("text"), str):
            entry["text"] = obj["text"]
        alias_entries.append(entry)

    catalog_payload = {
        "schema": "uaea.v3_segment_catalog",
        "segmenter_version": catalog.segmenter_version,
        "segment_catalog_sha256": catalog.segment_catalog_sha256,
        "omitted_middle_count": len(catalog.segments) - len(catalog.visible_seg_ids),
        "segments": seg_entries,
    }
    alias_payload = {
        "schema": "uaea.v3_alias_snapshot",
        "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
        "aliases": alias_entries,
    }

    user_body = (
        "<uaea.v3_alias_snapshot>\n"
        + json.dumps(alias_payload, ensure_ascii=False, separators=(",", ":"))
        + "\n</uaea.v3_alias_snapshot>\n"
        + "<uaea.v3_segment_catalog>\n"
        + json.dumps(catalog_payload, ensure_ascii=False, separators=(",", ":"))
        + "\n</uaea.v3_segment_catalog>"
    )
    return [
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": V3_STATIC_PROMPT_CONTRACT}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": user_body}],
        },
    ]


def build_v3_sidecar_request(
    *,
    catalog: SegmentCatalog,
    alias_snapshot: AliasSnapshot,
    view: AuthoritativeCommittedView | None = None,
    model: str = "uaea-v3-sidecar",
    max_output_tokens: int = 512,
    enable_thinking: bool = False,
    thread_id: str | None = None,
    turn_id: str | None = None,
    sidecar_channel: str = V3_SIDECAR_CHANNEL,
) -> dict[str, Any]:
    """Build a standalone /v1/responses streaming payload for the v3 post-turn sidecar."""
    metadata: dict[str, str] = {
        "uaea_sidecar_channel": str(sidecar_channel),
        "protocol_version": str(PROTOCOL_VERSION),
        "contract_sha256": str(PROTOCOL_V3_CONTRACT_SHA256),
        "segment_catalog_sha256": str(catalog.segment_catalog_sha256),
        "alias_snapshot_sha256": str(alias_snapshot.alias_snapshot_sha256),
    }
    if thread_id is not None:
        metadata["thread_id"] = str(thread_id)
    if turn_id is not None:
        metadata["turn_id"] = str(turn_id)
    req: dict[str, Any] = {
        "model": model,
        "stream": True,
        "tools": [],
        "tool_choice": "none",
        "temperature": 0.0,
        "max_output_tokens": int(max_output_tokens),
        "text": {"format": {"type": "json_object"}},
        "input": build_v3_sidecar_messages(catalog=catalog, alias_snapshot=alias_snapshot, view=view),
        "metadata": metadata,
    }
    if not enable_thinking:
        req["chat_template_kwargs"] = {"enable_thinking": False}
    return req


def invoke_responses_sse_http(
    base_url: str,
    request_payload: Mapping[str, Any],
    *,
    timeout_seconds: float = 120.0,
    raw_output_path: Path | None = None,
    raw_sink: list[bytes] | None = None,
) -> dict[str, Any]:
    """Invoke a loopback /v1/responses SSE endpoint and parse all JSON data events."""
    parsed = urlsplit(base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or not parsed.port:
        raise ValueError(f"v3 sidecar HTTP transport requires loopback http://127.0.0.1:<port>, got {base_url!r}")
    body = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout_seconds)
    try:
        conn.request(
            "POST",
            "/v1/responses",
            body=body,
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        )
        resp = conn.getresponse()
        status = int(resp.status)
        raw_resp = resp.read()
    finally:
        conn.close()

    active_sink = _ACTIVE_RAW_HTTP_SINK.get()
    if active_sink is not None:
        active_sink.append(raw_resp)
    if raw_sink is not None:
        raw_sink.append(raw_resp)
    if raw_output_path is not None:
        _atomic_write_bytes(Path(raw_output_path), raw_resp)

    sse_events: list[Any] = parse_sidecar_raw_sse_events_strict(raw_resp) if status == 200 else []
    return {"http_status": status, "sse_events": sse_events}


def _discover_native_user_message_binding(
    *,
    native_events_path: Path,
    thread_id: str,
    turn_id: str,
    raw_user_text: str,
    source_event_item_id: str | None = None,
    content_part_index: int = 0,
) -> tuple[str, int]:
    """Fail-closed discovery of exact native item/completed userMessage item_id matching (thread, turn, text)."""
    matches: list[tuple[str, int]] = []
    for raw_line in native_events_path.read_bytes().splitlines():
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else row
        if msg.get("method") != "item/completed":
            continue
        params = msg.get("params")
        if not isinstance(params, dict):
            continue
        if params.get("threadId") != thread_id or params.get("turnId") != turn_id:
            continue
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "userMessage":
            continue
        iid = item.get("id")
        if not isinstance(iid, str) or not iid:
            continue
        if source_event_item_id is not None and iid != source_event_item_id:
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        if 0 <= content_part_index < len(content):
            part = content[content_part_index]
            if isinstance(part, dict) and part.get("text") == raw_user_text:
                matches.append((iid, content_part_index))
                continue
        for idx, part in enumerate(content):
            if isinstance(part, dict) and part.get("text") == raw_user_text:
                matches.append((iid, idx))
                break

    if len(matches) != 1:
        raise AuthCommitError(
            "SOURCE_UNVERIFIED",
            f"Expected exactly 1 native userMessage for ({thread_id!r}, {turn_id!r}), found {len(matches)}",
        )
    return matches[0]


def run_v3_post_turn_sidecar(
    *,
    coordinator: ProfileCommitCoordinator,
    turn_id: str,
    user_request_text: str | bytes,
    native_events_path: Path | str | None = None,
    source_journal_input_id: str | None = None,
    source_event_item_id: str | None = None,
    content_part_index: int = 0,
    source_log_ref_id: str | None = None,
    transport_fn: Callable[[dict[str, Any]], Any] | None = None,
    adapter: SidecarTransportAdapter | None = None,
    base_url: str | None = None,
    model: str = "uaea-v3-sidecar",
    sidecar_channel: str = V3_SIDECAR_CHANNEL,
    out_dir: Path | str | None = None,
    now_utc: str | None = None,
    timeout_seconds: float = 120.0,
    enable_thinking: bool = False,
    max_output_tokens: int = 512,
    dispatch_turn_id: str | None = None,
    grounding: TurnGrounding | None = None,
    require_echoed_metadata: bool = True,
) -> dict[str, Any]:
    """Execute full fail-closed UAEA v3 post-turn sidecar flow.

    1. Segment raw user turn via uaea.seg.v3.3.
    2. Read authoritative_committed_view & build frozen alias_snapshot.
    3. Record durable DISPATCHING (thread_id, turn_id, sidecar_channel) + integrity_tuple BEFORE model call.
    4. Invoke pluggable transport (or loopback /v1/responses SSE HTTP).
    5. Run validate_sse_completion + validate_v3_proposal via SidecarTransportAdapter.
    6. Build & verify uaea.seg_origin_proof.v3 against native app-server-events.jsonl (when provided).
    7. Commit atomically via ProfileCommitCoordinator.commit_sidecar_proposal (writer_role='untrusted_sidecar').
    """
    raw_user_text_str = (
        user_request_text.decode("utf-8", errors="strict")
        if isinstance(user_request_text, (bytes, bytearray))
        else str(user_request_text)
    )
    catalog = segment_raw_input(user_request_text)
    source_reg = coordinator.auth_registry.source_registry if coordinator.auth_registry is not None else None
    view = authoritative_committed_view(
        coordinator.profile_dir,
        coordinator.thread_id,
        now_utc=now_utc,
        source_registry=source_reg,
        auth_registry=coordinator.auth_registry,
    )
    if isinstance(dispatch_turn_id, str) and dispatch_turn_id.strip():
        active_dispatch_turn_id: str | None = dispatch_turn_id.strip()
    else:
        raw_active_tid = view.raw_tip.get("active_turn_id")
        # Only inherit active_turn_id automatically when it is an explicit pre-R1 turn_start advance token
        # (never inherit a prior turn's completed sidecar turn_id!).
        active_dispatch_turn_id = (
            raw_active_tid.strip()
            if isinstance(raw_active_tid, str) and raw_active_tid.strip().startswith("turn_start:")
            else None
        )
    alias_snapshot = view.build_alias_snapshot()
    sidecar_request = build_v3_sidecar_request(
        catalog=catalog,
        alias_snapshot=alias_snapshot,
        view=view,
        model=model,
        max_output_tokens=max_output_tokens,
        enable_thinking=enable_thinking,
        thread_id=coordinator.thread_id,
        turn_id=turn_id,
        sidecar_channel=sidecar_channel,
    )
    # Advisory context is outside both the extractive catalog and the frozen alias
    # namespace. The prompt hash covers exactly the variant sent to the transport.
    context = None
    if grounding is not None and source_reg is not None:
        from .grounding import GROUNDING_GUIDANCE
        context = grounding.render(view, turn_id, active_dispatch_turn_id)
        if context is not None:
            developer, user = sidecar_request["input"]
            developer["content"][0]["text"] += GROUNDING_GUIDANCE
            user_part = user["content"][0]
            user_part["text"] = "<uaea.v3_grounding>\n" + context + "\n</uaea.v3_grounding>\n" + user_part["text"]
            sidecar_request["metadata"]["grounding_version"] = "1"
    prompt_bytes = json.dumps(sidecar_request, ensure_ascii=False, sort_keys=True).encode("utf-8")
    prompt_sha = _sha256_hex(prompt_bytes)

    disp = coordinator.begin_sidecar_dispatch(
        turn_id=turn_id,
        sidecar_channel=sidecar_channel,
        catalog=catalog,
        alias_snapshot=alias_snapshot,
        expected_tip_sha256=view.tip_sha256 if context is not None else None,
    )
    if disp["status"] in ("ALREADY_COMMITTED", "ALREADY_REJECTED"):
        prior = dict(disp["receipt"])
        prior["idempotent_replay"] = True
        return prior

    if out_dir is not None:
        _atomic_write_json(Path(out_dir) / "goal-sidecar-v3-prompt.json", sidecar_request)

    dispatch_token = str(disp["dispatch_token"])
    effective_adapter = adapter or ResponsesSSETransportAdapter()

    raw_sse_path = (Path(out_dir) / V3_SIDECAR_RAW_RESPONSE_FILENAME) if out_dir is not None else None
    raw_resp_bytes = b""
    raw_capture_mode = V3_RAW_CAPTURE_SYNTHESIZED
    if transport_fn is not None:
        pre_stat: tuple[bool, int, int] | None = None
        if raw_sse_path is not None:
            try:
                st_pre = raw_sse_path.stat()
                pre_stat = (True, st_pre.st_mtime_ns, st_pre.st_size)
            except OSError:
                pre_stat = (False, 0, 0)
        with capture_sidecar_raw_http_bytes() as http_raw_sink:
            transport_response = transport_fn(sidecar_request)
        fn_updated = False
        if raw_sse_path is not None and pre_stat is not None:
            try:
                st_post = raw_sse_path.stat()
                post_stat = (True, st_post.st_mtime_ns, st_post.st_size)
                fn_updated = post_stat != pre_stat and post_stat[0]
            except OSError:
                fn_updated = False
        if http_raw_sink:
            # P1-2: Preserve exact bit-for-bit HTTP wire bytes read by invoke_responses_sse_http()
            # (including through Harmony rtx5090d_repl.harmony_v3_transport) without mixing normalized events.
            raw_resp_bytes = http_raw_sink[-1]
            raw_capture_mode = V3_RAW_CAPTURE_VERBATIM_HTTP
            if raw_sse_path is not None:
                _atomic_write_bytes(raw_sse_path, raw_resp_bytes)
        elif fn_updated and raw_sse_path is not None:
            raw_resp_bytes = raw_sse_path.read_bytes()
            raw_capture_mode = V3_RAW_CAPTURE_VERBATIM_HTTP
        else:
            rb = transport_response.get("raw_sse_bytes") if isinstance(transport_response, Mapping) else None
            if isinstance(rb, (bytes, bytearray)):
                raw_resp_bytes = bytes(rb)
                raw_capture_mode = V3_RAW_CAPTURE_VERBATIM_HTTP
            elif isinstance(transport_response, Mapping) and isinstance(transport_response.get("sse_events"), list):
                raw_resp_bytes = "".join(
                    f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    for ev in transport_response["sse_events"]
                ).encode("utf-8")
                raw_capture_mode = V3_RAW_CAPTURE_SYNTHESIZED
            else:
                raw_resp_bytes = b""
                raw_capture_mode = V3_RAW_CAPTURE_SYNTHESIZED
            if raw_sse_path is not None:
                _atomic_write_bytes(raw_sse_path, raw_resp_bytes)
    elif base_url is not None:
        raw_sink: list[bytes] = []
        transport_response = invoke_responses_sse_http(
            base_url,
            sidecar_request,
            timeout_seconds=timeout_seconds,
            raw_output_path=raw_sse_path,
            raw_sink=raw_sink,
        )
        raw_resp_bytes = raw_sink[-1] if raw_sink else b""
        raw_capture_mode = V3_RAW_CAPTURE_VERBATIM_HTTP
    else:
        raise ValueError("run_v3_post_turn_sidecar requires either transport_fn or base_url")
    raw_resp_sha = _sha256_hex(raw_resp_bytes)

    gate, validation = run_sidecar_validation_pipeline(
        adapter=effective_adapter,
        transport_response=transport_response,
        catalog=catalog,
        alias_snapshot=alias_snapshot,
    )

    # P0-1: Canonical SSE response-identity & 7-field echoed-metadata cross-check (shared identically with M5 audit).
    expected_wire_meta = dict(sidecar_request["metadata"])
    upstream_metadata_echo_status = V3_UPSTREAM_METADATA_ECHO_NOT_APPLICABLE
    sse_binding_failure: SidecarSSEResponseBindingResult | None = None
    if gate.complete:
        raw_ev_seq = (
            transport_response.get("sse_events", [])
            if isinstance(transport_response, Mapping) and isinstance(transport_response.get("sse_events"), Sequence)
            else []
        )
        sse_bind = verify_sidecar_sse_response_binding(
            sse_events=raw_ev_seq,
            expected_metadata=expected_wire_meta,
            expected_response_id=gate.response_id,
            require_echoed_metadata=require_echoed_metadata,
        )
        if sse_bind.valid and raw_capture_mode == V3_RAW_CAPTURE_VERBATIM_HTTP:
            if not raw_resp_bytes:
                sse_bind = SidecarSSEResponseBindingResult(
                    False,
                    gate.response_id,
                    V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                    "SIDECAR_RAW_RESPONSE_EMPTY",
                    "Verbatim HTTP capture mode requires non-empty raw SSE wire bytes",
                )
            else:
                wire_evs = parse_sidecar_raw_sse_events_strict(raw_resp_bytes)
                wire_bind = verify_sidecar_sse_response_binding(
                    sse_events=wire_evs,
                    expected_metadata=expected_wire_meta,
                    expected_response_id=gate.response_id,
                    require_echoed_metadata=require_echoed_metadata,
                )
                if not wire_bind.valid:
                    sse_bind = wire_bind
                elif wire_bind.upstream_metadata_echo_status != sse_bind.upstream_metadata_echo_status:
                    sse_bind = SidecarSSEResponseBindingResult(
                        False,
                        gate.response_id,
                        V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                        "SIDECAR_RESPONSE_METADATA_CONFLICT",
                        "Wire SSE metadata echo status disagreed with normalized transport events",
                    )
                else:
                    wire_gate = validate_sidecar_sse_completion_with_harmony_fallback(wire_evs)
                    if (
                        not wire_gate.complete
                        or wire_gate.response_id != gate.response_id
                        or wire_gate.assistant_text_bytes != gate.assistant_text_bytes
                    ):
                        sse_bind = SidecarSSEResponseBindingResult(
                            False,
                            gate.response_id,
                            V3_UPSTREAM_METADATA_ECHO_MISMATCH,
                            "SIDECAR_RAW_RESPONSE_PROPOSAL_DIVERGENCE",
                            "Verbatim raw SSE wire payload diverged from normalized transport events",
                        )
        upstream_metadata_echo_status = sse_bind.upstream_metadata_echo_status
        if not sse_bind.valid:
            sse_binding_failure = sse_bind

    if not gate.complete or sse_binding_failure is not None or validation is None or not validation.valid:
        if not gate.complete:
            err_code = gate.error_code
            err_msg = gate.error_message
        elif sse_binding_failure is not None:
            err_code = sse_binding_failure.error_code or "SIDECAR_RESPONSE_METADATA_MISMATCH"
            err_msg = sse_binding_failure.error_message or "Sidecar SSE response identity or metadata verification failed"
        else:
            err_code = validation.error_code if validation else "INVALID_SIDECAR_PROPOSAL"
            err_msg = validation.error_message if validation else "Proposal validation failed"
        rej_receipt = coordinator.record_sidecar_dispatch_terminal_failure(
            turn_id=turn_id,
            sidecar_channel=sidecar_channel,
            expected_dispatch_token=dispatch_token,
            catalog=catalog,
            alias_snapshot=alias_snapshot,
            error_code=str(err_code or "SIDECAR_REJECTED"),
            error_message=str(err_msg or ""),
        )
        full_rej: dict[str, Any] = {
            "schema": V3_SIDECAR_RECEIPT_SCHEMA,
            "protocol_version": PROTOCOL_VERSION,
            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
            "segmenter_version": SEGMENTER_VERSION,
            "status": "rejected",
            "error_code": err_code,
            "error_message": err_msg,
            "thread_id": coordinator.thread_id,
            "turn_id": turn_id,
            "dispatch_turn_id": active_dispatch_turn_id,
            "sidecar_channel": sidecar_channel,
            "response_id": gate.response_id,
            "raw_input_sha256": catalog.raw_input_sha256,
            "segment_catalog_sha256": catalog.segment_catalog_sha256,
            "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
            "sidecar_prompt_sha256": prompt_sha,
            "sidecar_raw_response_sha256": raw_resp_sha,
            "raw_response_capture_mode": raw_capture_mode,
            "upstream_metadata_echo_status": upstream_metadata_echo_status,
            "proposal_sha256": None,
            "commit_seq": rej_receipt["commit_seq"],
            "created_object_ids": [],
            "created_request_ids": [],
        }
        if out_dir is not None:
            _atomic_write_json(Path(out_dir) / "goal-sidecar-v3-receipt.json", full_rej)
        return full_rej

    # Build & verify uaea.seg_origin_proof.v3 for every referenced segment when native_events_path is provided.
    referenced_seg_ids: list[str] = []
    for vop in validation.ops:
        for sid in (vop.source_seg_id, vop.trigger_seg_id):
            if sid is not None and sid not in referenced_seg_ids:
                referenced_seg_ids.append(sid)

    origin_proofs_by_seg: dict[str, SegmentOriginProof] | None = None
    if referenced_seg_ids and coordinator.auth_registry is not None and native_events_path is None:
        rej_receipt = coordinator.record_sidecar_dispatch_terminal_failure(
            turn_id=turn_id,
            sidecar_channel=sidecar_channel,
            expected_dispatch_token=dispatch_token,
            catalog=catalog,
            alias_snapshot=alias_snapshot,
            error_code="SOURCE_UNVERIFIED",
            error_message="native_events_path required for segment-bearing ops when HostAuthRegistry is active",
        )
        full_rej = {
            "schema": V3_SIDECAR_RECEIPT_SCHEMA,
            "protocol_version": PROTOCOL_VERSION,
            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
            "segmenter_version": SEGMENTER_VERSION,
            "status": "rejected",
            "error_code": "SOURCE_UNVERIFIED",
            "error_message": "native_events_path required for segment-bearing ops when HostAuthRegistry is active",
            "thread_id": coordinator.thread_id,
            "turn_id": turn_id,
            "dispatch_turn_id": active_dispatch_turn_id,
            "sidecar_channel": sidecar_channel,
            "response_id": gate.response_id,
            "raw_input_sha256": catalog.raw_input_sha256,
            "segment_catalog_sha256": catalog.segment_catalog_sha256,
            "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
            "sidecar_prompt_sha256": prompt_sha,
            "sidecar_raw_response_sha256": raw_resp_sha,
            "raw_response_capture_mode": raw_capture_mode,
            "upstream_metadata_echo_status": upstream_metadata_echo_status,
            "proposal_sha256": validation.proposal_sha256,
            "commit_seq": rej_receipt["commit_seq"],
            "created_object_ids": [],
            "created_request_ids": [],
        }
        if out_dir is not None:
            _atomic_write_json(Path(out_dir) / "goal-sidecar-v3-receipt.json", full_rej)
        return full_rej

    if native_events_path is not None and referenced_seg_ids:
        native_path = Path(native_events_path)
        try:
            resolved_item_id, resolved_part_idx = _discover_native_user_message_binding(
                native_events_path=native_path,
                thread_id=coordinator.thread_id,
                turn_id=turn_id,
                raw_user_text=raw_user_text_str,
                source_event_item_id=source_event_item_id,
                content_part_index=content_part_index,
            )
            eff_input_id = source_journal_input_id or f"input_{_sha256_hex(f'{coordinator.thread_id}:{turn_id}:{resolved_item_id}'.encode('utf-8'))[:24]}"
            eff_ref_id = source_log_ref_id or f"native_{_sha256_hex(f'{coordinator.thread_id}:{turn_id}:{resolved_item_id}'.encode('utf-8'))[:24]}"
            origin_proofs_by_seg = {}
            for sid in referenced_seg_ids:
                proof, _seg_rec = build_origin_proof_from_native_events(
                    native_events_path=native_path,
                    source_log_ref_id=eff_ref_id,
                    source_journal_input_id=eff_input_id,
                    source_thread_id=coordinator.thread_id,
                    source_event_turn_id=turn_id,
                    source_event_item_id=resolved_item_id,
                    content_part_index=resolved_part_idx,
                    seg_id=sid,
                    registry=source_reg,
                )
                if source_reg is not None:
                    vres = verify_origin_proof(proof, registry=source_reg)
                    if not vres.verified:
                        raise AuthCommitError(vres.failure_code or "SOURCE_UNVERIFIED", f"Origin proof verify failed for {sid}")
                origin_proofs_by_seg[sid] = proof
        except Exception as exc:
            err_code = getattr(exc, "code", "SOURCE_UNVERIFIED")
            rej_receipt = coordinator.record_sidecar_dispatch_terminal_failure(
                turn_id=turn_id,
                sidecar_channel=sidecar_channel,
                expected_dispatch_token=dispatch_token,
                catalog=catalog,
                alias_snapshot=alias_snapshot,
                error_code=str(err_code),
                error_message=str(exc),
            )
            full_rej = {
                "schema": V3_SIDECAR_RECEIPT_SCHEMA,
                "protocol_version": PROTOCOL_VERSION,
                "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
                "segmenter_version": SEGMENTER_VERSION,
                "status": "rejected",
                "error_code": str(err_code),
                "error_message": str(exc),
                "thread_id": coordinator.thread_id,
                "turn_id": turn_id,
                "sidecar_channel": sidecar_channel,
                "response_id": gate.response_id,
                "raw_input_sha256": catalog.raw_input_sha256,
                "segment_catalog_sha256": catalog.segment_catalog_sha256,
                "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
                "sidecar_prompt_sha256": prompt_sha,
                "sidecar_raw_response_sha256": raw_resp_sha,
                "raw_response_capture_mode": raw_capture_mode,
                "upstream_metadata_echo_status": upstream_metadata_echo_status,
                "proposal_sha256": validation.proposal_sha256,
                "commit_seq": rej_receipt["commit_seq"],
                "created_object_ids": [],
                "created_request_ids": [],
            }
            if out_dir is not None:
                _atomic_write_json(Path(out_dir) / "goal-sidecar-v3-receipt.json", full_rej)
            return full_rej

    commit_receipt = coordinator.commit_sidecar_proposal(
        turn_id=turn_id,
        sidecar_channel=sidecar_channel,
        validation=validation,
        catalog=catalog,
        alias_snapshot=alias_snapshot,
        origin_proofs_by_seg_id=origin_proofs_by_seg,
        writer_role="untrusted_sidecar",
        expected_dispatch_token=dispatch_token,
    )

    full_receipt: dict[str, Any] = {
        "schema": V3_SIDECAR_RECEIPT_SCHEMA,
        "protocol_version": PROTOCOL_VERSION,
        "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
        "segmenter_version": SEGMENTER_VERSION,
        "status": "committed",
        "error_code": None,
        "error_message": None,
        "thread_id": coordinator.thread_id,
        "turn_id": turn_id,
        "dispatch_turn_id": active_dispatch_turn_id,
        "sidecar_channel": sidecar_channel,
        "dispatch_key": commit_receipt["dispatch_key"],
        "response_id": gate.response_id,
        "raw_input_sha256": catalog.raw_input_sha256,
        "segment_catalog_sha256": catalog.segment_catalog_sha256,
        "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
        "sidecar_prompt_sha256": prompt_sha,
        "sidecar_raw_response_sha256": raw_resp_sha,
        "raw_response_capture_mode": raw_capture_mode,
        "upstream_metadata_echo_status": upstream_metadata_echo_status,
        "proposal_sha256": commit_receipt["proposal_sha256"],
        "commit_seq": commit_receipt["commit_seq"],
        "created_object_ids": list(commit_receipt["created_object_ids"]),
        "created_request_ids": list(commit_receipt["created_request_ids"]),
        "ops_count": len(validation.ops),
    }
    if out_dir is not None:
        _atomic_write_json(Path(out_dir) / "goal-sidecar-v3-receipt.json", full_receipt)
    return full_receipt


# ---------------------------------------------------------------------------
# Trusted Pre-LLM /goal Operator Slash-Command Parser & Executor
# ---------------------------------------------------------------------------


def build_operator_alias_table(
    *,
    coordinator: ProfileCommitCoordinator,
    now_utc: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build deterministic operator alias table over confirmed (H/C/S) AND unconfirmed (UH/UC/US) objects."""
    source_reg = coordinator.auth_registry.source_registry if coordinator.auth_registry is not None else None
    view = authoritative_committed_view(
        coordinator.profile_dir,
        coordinator.thread_id,
        now_utc=now_utc,
        source_registry=source_reg,
        auth_registry=coordinator.auth_registry,
    )
    tip = view.raw_tip
    confirmed_snap = view.build_alias_snapshot()
    confirmed_aliases: dict[str, str] = {alias: target.object_id for alias, target in confirmed_snap.entries.items()}

    unconfirmed_heads = sorted(
        (o for o in tip.get("objects", {}).values() if o.get("state") == "UNCONFIRMED_LOCAL" and o.get("object_type") == "head"),
        key=lambda o: (int(o.get("created_commit_seq", 0)), str(o.get("object_id", ""))),
    )
    unconfirmed_constraints = sorted(
        (o for o in tip.get("objects", {}).values() if o.get("state") == "UNCONFIRMED_LOCAL" and o.get("object_type") == "constraint"),
        key=lambda o: (int(o.get("created_commit_seq", 0)), str(o.get("object_id", ""))),
    )
    unconfirmed_shelves = sorted(
        (o for o in tip.get("objects", {}).values() if o.get("state") == "UNCONFIRMED_LOCAL" and o.get("object_type") == "shelf"),
        key=lambda o: (int(o.get("created_commit_seq", 0)), str(o.get("object_id", ""))),
    )
    unconfirmed_aliases: dict[str, str] = {}
    for idx, o in enumerate(unconfirmed_heads, start=1):
        unconfirmed_aliases[f"UH{idx}"] = o["object_id"]
    for idx, o in enumerate(unconfirmed_constraints, start=1):
        unconfirmed_aliases[f"UC{idx}"] = o["object_id"]
    for idx, o in enumerate(unconfirmed_shelves, start=1):
        unconfirmed_aliases[f"US{idx}"] = o["object_id"]

    return {
        "confirmed": confirmed_aliases,
        "unconfirmed": unconfirmed_aliases,
        "all": {**unconfirmed_aliases, **confirmed_aliases},
    }


def parse_v3_goal_slash_command(raw_line: str) -> dict[str, Any] | None:
    """Parse a direct pre-LLM CLI `/goal ...` operator command. Returns None if not a `/goal` command."""
    if not isinstance(raw_line, str):
        return None
    stripped = raw_line.strip()
    if not stripped.startswith("/goal"):
        return None
    if len(stripped) > 5 and not stripped[5].isspace():
        return None

    rest = stripped[5:].strip()
    if not rest:
        return {"action": "status"}

    # Handle `/goal pin <text> [--type ...] [--lease-ttl ...]` preserving raw text cleanly
    first_tok = rest.split(None, 1)[0].lower()
    if first_tok == "pin":
        pin_rest = rest[len(first_tok) :].strip()
        if not pin_rest:
            return {"action": "error", "message": "Usage: /goal pin <text> [--type head|constraint|shelf] [--lease-ttl SEC]"}
        try:
            tokens = shlex.split(pin_rest)
        except ValueError:
            tokens = pin_rest.split()
        obj_type = "constraint"
        lease_ttl: int | None = None
        text_parts: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--type" and i + 1 < len(tokens):
                obj_type = tokens[i + 1].strip().lower()
                i += 2
            elif tok == "--lease-ttl" and i + 1 < len(tokens):
                try:
                    lease_ttl = int(tokens[i + 1])
                except ValueError:
                    return {"action": "error", "message": f"Invalid --lease-ttl: {tokens[i + 1]!r}"}
                i += 2
            else:
                text_parts.append(tok)
                i += 1
        if obj_type not in ("head", "constraint", "shelf"):
            return {"action": "error", "message": f"Invalid --type {obj_type!r}; expected head|constraint|shelf"}
        text_val = " ".join(text_parts).strip()
        if not text_val:
            return {"action": "error", "message": "Empty text for /goal pin"}
        return {"action": "pin", "text": text_val, "object_type": obj_type, "lease_ttl_sec": lease_ttl}

    try:
        tokens = shlex.split(rest)
    except ValueError as exc:
        return {"action": "error", "message": f"Malformed /goal command syntax: {exc}"}

    sub = tokens[0].lower()
    args = tokens[1:]

    if sub == "status":
        if args:
            return {"action": "error", "message": "Usage: /goal status"}
        return {"action": "status"}

    if sub == "wm-mode":
        if len(args) != 1 or args[0] not in ("off", "open_hypotheses", "soft_reference"):
            return {"action": "error", "message": "Usage: /goal wm-mode <off|open_hypotheses|soft_reference>"}
        return {"action": "wm_mode", "mode": args[0]}

    if sub in ("confirm", "approve", "revoke", "reopen"):
        if not args:
            return {"action": "error", "message": f"Usage: /goal {sub} <target>"}
        target = args[0]
        ack_non_plain = False
        ack_parent: str | None = None
        lease_ttl = None
        i = 1
        while i < len(args):
            tok = args[i]
            if tok == "--ack-non-plain":
                ack_non_plain = True
                i += 1
            elif tok == "--parent" and i + 1 < len(args):
                ack_parent = args[i + 1]
                i += 2
            elif tok == "--lease-ttl" and i + 1 < len(args):
                try:
                    lease_ttl = int(args[i + 1])
                except ValueError:
                    return {"action": "error", "message": f"Invalid --lease-ttl: {args[i + 1]!r}"}
                i += 2
            else:
                return {"action": "error", "message": f"Unexpected argument {tok!r} for /goal {sub}"}
        return {
            "action": sub,
            "target": target,
            "ack_non_plain": ack_non_plain,
            "ack_parent": ack_parent,
            "lease_ttl_sec": lease_ttl,
        }

    if sub == "export":
        if not args:
            return {"action": "error", "message": "Usage: /goal export <bundle_path> --authorize-ids <id1,id2,...>"}
        bundle_path = args[0]
        authorize_ids: list[str] = []
        target_binding_mode = "single_claim_on_bind"
        target_thread: str | None = None
        consumption_ttl = 3600
        lease_ttl = None
        i = 1
        while i < len(args):
            tok = args[i]
            if tok == "--authorize-ids" and i + 1 < len(args):
                for part in args[i + 1].split(","):
                    p = part.strip()
                    if p:
                        authorize_ids.append(p)
                i += 2
            elif tok == "--target-binding-mode" and i + 1 < len(args):
                target_binding_mode = args[i + 1].strip()
                i += 2
            elif tok == "--target-thread" and i + 1 < len(args):
                target_thread = args[i + 1].strip()
                i += 2
            elif tok == "--consumption-ttl" and i + 1 < len(args):
                try:
                    consumption_ttl = int(args[i + 1])
                except ValueError:
                    return {"action": "error", "message": f"Invalid --consumption-ttl: {args[i + 1]!r}"}
                i += 2
            elif tok == "--lease-ttl" and i + 1 < len(args):
                try:
                    lease_ttl = int(args[i + 1])
                except ValueError:
                    return {"action": "error", "message": f"Invalid --lease-ttl: {args[i + 1]!r}"}
                i += 2
            else:
                return {"action": "error", "message": f"Unexpected argument {tok!r} for /goal export"}
        if not authorize_ids:
            return {"action": "error", "message": "/goal export requires non-empty --authorize-ids <id1,id2,...>"}
        return {
            "action": "export",
            "bundle_path": bundle_path,
            "authorize_ids": authorize_ids,
            "target_binding_mode": target_binding_mode,
            "target_thread": target_thread,
            "consumption_ttl_sec": consumption_ttl,
            "lease_ttl_sec": lease_ttl,
        }

    return {"action": "error", "message": f"Unknown /goal v3 subcommand: {sub!r}"}


def _resolve_target_object(
    *,
    tip: Mapping[str, Any],
    alias_table: Mapping[str, Mapping[str, str]],
    target: str,
    prefer_unconfirmed: bool = False,
) -> dict[str, Any]:
    objects = tip.get("objects", {})
    if target in objects:
        return dict(objects[target])
    if prefer_unconfirmed and target in alias_table["unconfirmed"]:
        oid = alias_table["unconfirmed"][target]
        if oid in objects:
            return dict(objects[oid])
    if target in alias_table["confirmed"]:
        oid = alias_table["confirmed"][target]
        if oid in objects:
            return dict(objects[oid])
    if target in alias_table["all"]:
        oid = alias_table["all"][target]
        if oid in objects:
            return dict(objects[oid])
    raise AuthCommitError("TARGET_NOT_FOUND", f"Target alias or object_id {target!r} not found")


def execute_v3_goal_slash_command(
    *,
    raw_line: str,
    coordinator: ProfileCommitCoordinator,
    caller: ControlCaller,
    now_utc: str | None = None,
    default_consumption_ttl_sec: int = 3600,
    idempotency_nonce: str | None = None,
) -> dict[str, Any]:
    """Execute a parsed pre-LLM `/goal` operator slash command via trusted Host control channels ONLY.

    Hard security invariant: Rejects ANY caller whose channel is not in
    {'operator_slash_cmd', 'explicit_export_manifest'}. Untrusted chat/tool/model text can NEVER call this
    to mint CONTROL_AUTH.
    """
    if not isinstance(caller, ControlCaller) or caller.channel not in V3_OPERATOR_CHANNELS:
        raise AuthCommitError(
            "UNAUTHORIZED_CONTROL_CALLER",
            f"Pre-LLM /goal execution requires operator_slash_cmd or explicit_export_manifest, got {getattr(caller, 'channel', None)!r}",
        )
    if coordinator.auth_registry is not None:
        coordinator.auth_registry.authorize_caller(caller)

    parsed = parse_v3_goal_slash_command(raw_line)
    if parsed is None:
        raise AuthCommitError("NOT_A_SLASH_COMMAND", "Input is not a /goal operator slash command")
    action = parsed["action"]
    if action == "error":
        return {"ok": False, "action": "error", "error": parsed["message"]}

    eff_now = now_utc or _utc_now_iso()
    now_dt = _parse_utc(eff_now)
    exp_dt = now_dt + timedelta(seconds=max(1, int(default_consumption_ttl_sec)))
    default_exp_utc = exp_dt.isoformat().replace("+00:00", "Z")
    nonce = idempotency_nonce or uuid.uuid4().hex[:16]

    tip = coordinator.read_committed_tip()
    alias_table = build_operator_alias_table(coordinator=coordinator, now_utc=eff_now)

    if action == "status":
        pending = {
            rid: {
                "authorized_op": req.get("authorized_op"),
                "target_object_id": req.get("target_object_id"),
                "state": req.get("state"),
            }
            for rid, req in tip.get("pending_requests", {}).items()
            if req.get("state") == "PENDING_CHANGE_REQUEST"
        }
        return {
            "ok": True,
            "action": "status",
            "protocol_version": PROTOCOL_VERSION,
            "thread_id": coordinator.thread_id,
            "commit_seq": int(tip["commit_seq"]),
            "working_memory_mode": str(tip.get("working_memory_mode", "off")),
            "confirmed_aliases": alias_table["confirmed"],
            "unconfirmed_aliases": alias_table["unconfirmed"],
            "pending_requests": pending,
        }

    if action == "wm_mode":
        if tip.get("consumed_ticket_ids") and parsed["mode"] != "off":
            raise AuthCommitError(
                "CROSS_SESSION_WORKING_MEMORY_FORBIDDEN",
                "Cross-session imported profile (M5 Session B) is locked to working_memory_mode=='off'",
            )
        if (tip.get("m5_arm") in ("B_ON", "B_OFF") or coordinator.m5_arm in ("B_ON", "B_OFF")) and parsed["mode"] != "off":
            raise AuthCommitError(
                "M5_WORKING_MEMORY_FORBIDDEN",
                f"M5 profile (arm={tip.get('m5_arm') or coordinator.m5_arm!r}) is locked to working_memory_mode=='off'",
            )
        res = coordinator.set_working_memory_mode(caller=caller, mode=parsed["mode"])
        return {"ok": True, "action": "wm_mode", "mode": parsed["mode"], "receipt": res}

    def _lease_utc(ttl_sec: int | None) -> str | None:
        if ttl_sec is None:
            return None
        if ttl_sec <= 0:
            raise AuthCommitError("INVALID_TIMESTAMP", "lease_ttl_sec must be positive")
        return (now_dt + timedelta(seconds=int(ttl_sec))).isoformat().replace("+00:00", "Z")

    if action == "confirm":
        obj = _resolve_target_object(tip=tip, alias_table=alias_table, target=parsed["target"], prefer_unconfirmed=True)
        mint_key = f"slash_confirm:{coordinator.thread_id}:{obj['object_id']}:{obj['version_sha256']}:{nonce}"
        req = AuthTicketRequest(
            origin="operator_direct",
            pending_request_id=None,
            proposal_sha256=None,
            authorized_op="promote_session",
            target_object_type=obj["object_type"],
            target_object_id=obj["object_id"],
            target_version_sha256=obj["version_sha256"],
            target_content_sha256=obj["content_sha256"],
            replacement_candidate_id=None,
            replacement_version_sha256=None,
            replacement_content_sha256=None,
            operator_canonical_label=None,
            source_provenance_sha256=obj.get("source_provenance_sha256"),
            acknowledge_non_plain_or_ambiguous_source=bool(parsed["ack_non_plain"]),
            acknowledged_structural_parent_id=parsed["ack_parent"],
            authorized_propagation_scope="session_only",
            source_thread_id=coordinator.thread_id,
            target_binding_mode="same_thread",
            pre_pinned_target_thread_id=None,
            minted_at_utc=eff_now,
            auth_consumption_expires_at_utc=default_exp_utc,
            object_lease_expires_at_utc=_lease_utc(parsed["lease_ttl_sec"]),
            mint_idempotency_key=mint_key,
        )
        receipt = coordinator.commit_intra_session_auth(caller=caller, request=req, now_utc=eff_now)
        return {"ok": True, "action": "confirm", "object_id": obj["object_id"], "receipt": receipt}

    if action == "approve":
        req_id = parsed["target"]
        pending = tip.get("pending_requests", {}).get(req_id)
        if not isinstance(pending, dict) or pending.get("state") != "PENDING_CHANGE_REQUEST":
            raise AuthCommitError("PROPOSAL_BINDING_MISMATCH", f"Pending request {req_id!r} not found or already resolved")
        target_obj = tip.get("objects", {}).get(pending["target_object_id"])
        if target_obj is None:
            raise AuthCommitError("STALE_TARGET_VERSION", f"Target object {pending['target_object_id']!r} not found")
        src_seg = pending.get("source_seg")
        trig_seg = pending.get("trigger_seg")
        src_prov = (src_seg or {}).get("source_provenance_sha256") or (trig_seg or {}).get("source_provenance_sha256") or target_obj.get("source_provenance_sha256")
        mint_key = f"slash_approve:{coordinator.thread_id}:{req_id}:{pending['proposal_sha256']}:{nonce}"
        req = AuthTicketRequest(
            origin="proposal_approval",
            pending_request_id=req_id,
            proposal_sha256=pending["proposal_sha256"],
            authorized_op=pending["authorized_op"],
            target_object_type=pending["target_object_type"],
            target_object_id=pending["target_object_id"],
            target_version_sha256=pending["target_version_sha256"],
            target_content_sha256=target_obj["content_sha256"],
            replacement_candidate_id=None,
            replacement_version_sha256=None,
            replacement_content_sha256=(src_seg or {}).get("content_sha256"),
            operator_canonical_label=None,
            source_provenance_sha256=src_prov,
            acknowledge_non_plain_or_ambiguous_source=bool(parsed["ack_non_plain"]),
            acknowledged_structural_parent_id=parsed["ack_parent"],
            authorized_propagation_scope="session_only",
            source_thread_id=coordinator.thread_id,
            target_binding_mode="same_thread",
            pre_pinned_target_thread_id=None,
            minted_at_utc=eff_now,
            auth_consumption_expires_at_utc=default_exp_utc,
            object_lease_expires_at_utc=_lease_utc(parsed["lease_ttl_sec"]),
            mint_idempotency_key=mint_key,
        )
        receipt = coordinator.commit_intra_session_auth(caller=caller, request=req, now_utc=eff_now)
        return {"ok": True, "action": "approve", "pending_request_id": req_id, "receipt": receipt}

    if action == "pin":
        text_val = parsed["text"]
        obj_type = parsed["object_type"]
        text_sha = _sha256_hex(text_val.encode("utf-8"))
        obj_id = derive_object_id(f"pin:{coordinator.thread_id}:{obj_type}:{text_sha}:{nonce}")
        mint_key = f"slash_pin:{coordinator.thread_id}:{obj_id}:{nonce}"
        req = AuthTicketRequest(
            origin="operator_direct",
            pending_request_id=None,
            proposal_sha256=None,
            authorized_op="pin_direct",
            target_object_type=obj_type,
            target_object_id=obj_id,
            target_version_sha256=None,
            target_content_sha256=text_sha,
            replacement_candidate_id=None,
            replacement_version_sha256=None,
            replacement_content_sha256=None,
            operator_canonical_label=text_val,
            source_provenance_sha256=None,
            acknowledge_non_plain_or_ambiguous_source=False,
            acknowledged_structural_parent_id=None,
            authorized_propagation_scope="session_only",
            source_thread_id=coordinator.thread_id,
            target_binding_mode="same_thread",
            pre_pinned_target_thread_id=None,
            minted_at_utc=eff_now,
            auth_consumption_expires_at_utc=default_exp_utc,
            object_lease_expires_at_utc=_lease_utc(parsed["lease_ttl_sec"]),
            mint_idempotency_key=mint_key,
        )
        receipt = coordinator.commit_intra_session_auth(
            caller=caller,
            request=req,
            now_utc=eff_now,
            replacement_text=text_val,
        )
        return {"ok": True, "action": "pin", "object_id": obj_id, "object_type": obj_type, "receipt": receipt}

    if action == "revoke":
        obj = _resolve_target_object(tip=tip, alias_table=alias_table, target=parsed["target"], prefer_unconfirmed=False)
        if obj.get("object_type") != "constraint":
            raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"/goal revoke requires a constraint target, got {obj.get('object_type')!r}")
        mint_key = f"slash_revoke:{coordinator.thread_id}:{obj['object_id']}:{obj['version_sha256']}:{nonce}"
        req = AuthTicketRequest(
            origin="operator_direct",
            pending_request_id=None,
            proposal_sha256=None,
            authorized_op="constraint_revoke",
            target_object_type="constraint",
            target_object_id=obj["object_id"],
            target_version_sha256=obj["version_sha256"],
            target_content_sha256=obj["content_sha256"],
            replacement_candidate_id=None,
            replacement_version_sha256=None,
            replacement_content_sha256=None,
            operator_canonical_label=None,
            source_provenance_sha256=obj.get("source_provenance_sha256"),
            acknowledge_non_plain_or_ambiguous_source=bool(parsed["ack_non_plain"]),
            acknowledged_structural_parent_id=parsed["ack_parent"],
            authorized_propagation_scope="session_only",
            source_thread_id=coordinator.thread_id,
            target_binding_mode="same_thread",
            pre_pinned_target_thread_id=None,
            minted_at_utc=eff_now,
            auth_consumption_expires_at_utc=default_exp_utc,
            object_lease_expires_at_utc=None,
            mint_idempotency_key=mint_key,
        )
        receipt = coordinator.commit_intra_session_auth(caller=caller, request=req, now_utc=eff_now)
        return {"ok": True, "action": "revoke", "object_id": obj["object_id"], "receipt": receipt}

    if action == "reopen":
        obj = _resolve_target_object(tip=tip, alias_table=alias_table, target=parsed["target"], prefer_unconfirmed=False)
        if obj.get("object_type") != "shelf":
            raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"/goal reopen requires a shelf target, got {obj.get('object_type')!r}")
        mint_key = f"slash_reopen:{coordinator.thread_id}:{obj['object_id']}:{obj['version_sha256']}:{nonce}"
        req = AuthTicketRequest(
            origin="operator_direct",
            pending_request_id=None,
            proposal_sha256=None,
            authorized_op="shelf_reopen",
            target_object_type="shelf",
            target_object_id=obj["object_id"],
            target_version_sha256=obj["version_sha256"],
            target_content_sha256=obj["content_sha256"],
            replacement_candidate_id=None,
            replacement_version_sha256=None,
            replacement_content_sha256=None,
            operator_canonical_label=None,
            source_provenance_sha256=obj.get("source_provenance_sha256"),
            acknowledge_non_plain_or_ambiguous_source=bool(parsed["ack_non_plain"]),
            acknowledged_structural_parent_id=parsed["ack_parent"],
            authorized_propagation_scope="session_only",
            source_thread_id=coordinator.thread_id,
            target_binding_mode="same_thread",
            pre_pinned_target_thread_id=None,
            minted_at_utc=eff_now,
            auth_consumption_expires_at_utc=default_exp_utc,
            object_lease_expires_at_utc=None,
            mint_idempotency_key=mint_key,
        )
        receipt = coordinator.commit_intra_session_auth(caller=caller, request=req, now_utc=eff_now)
        return {"ok": True, "action": "reopen", "object_id": obj["object_id"], "receipt": receipt}

    if action == "export":
        resolved_ids: list[str] = []
        for raw_id in parsed["authorize_ids"]:
            obj = _resolve_target_object(tip=tip, alias_table=alias_table, target=raw_id, prefer_unconfirmed=False)
            if obj["object_id"] not in resolved_ids:
                resolved_ids.append(obj["object_id"])
        export_exp_utc = (now_dt + timedelta(seconds=max(1, int(parsed["consumption_ttl_sec"])))).isoformat().replace("+00:00", "Z")
        export_caller = ControlCaller(
            channel="explicit_export_manifest" if caller.channel == "explicit_export_manifest" else "operator_slash_cmd",
            principal=caller.principal,
            capability_secret=caller.capability_secret,
        )
        bundle = coordinator.export_minimal_bundle(
            caller=export_caller,
            selected_object_ids=resolved_ids,
            mint_idempotency_prefix=f"slash_export:{coordinator.thread_id}:{nonce}",
            minted_at_utc=eff_now,
            auth_consumption_expires_at_utc=export_exp_utc,
            object_lease_expires_at_utc=_lease_utc(parsed["lease_ttl_sec"]),
            target_binding_mode=parsed["target_binding_mode"],
            pre_pinned_target_thread_id=parsed["target_thread"],
        )
        out_path = Path(parsed["bundle_path"])
        _atomic_write_json(out_path, bundle)
        return {
            "ok": True,
            "action": "export",
            "bundle_path": str(out_path.resolve()),
            "bundle_sha256": _sha256_hex(out_path.read_bytes()),
            "exported_object_ids": resolved_ids,
            "item_count": len(bundle["items"]),
        }

    raise AuthCommitError("INVALID_AUTHORIZED_OP", f"Unhandled /goal action: {action!r}")

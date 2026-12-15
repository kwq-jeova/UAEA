"""Authoritative committed view, compact <uaea.goal_working_memory> Tier-0 admission,
exact outer-boundary parser, non-circular H8 outbound verifier, and P0-3a dual-channel lock re-verify.

Implements Rev 3-v2 §2, §7 + Rev 3-v3 §2, §3.1, §4 + Rev 3-v4 §1.1, §2 (P0-2, P0-3a, P1-1, P1-4):
- ZERO edits to locked daily_cf3_projection.py (imports _render_host_block_item and
  measure_host_recovery_wire_bytes read-only).
- Single authoritative_committed_view reader over <profile>/committed_state_tip.json.
- Compact <uaea.goal_working_memory> JSON body with 3-step whole-item fallback ladder
  ([newest, second_newest] -> [newest] -> [] at <= 512 B body, <= 720 B full-array wire delta,
  and <= 24,000 B full-array CF3 residual headroom with baseline equality assertion).
- Explicit telemetry split: working_memory_eligible (bool) vs working_memory_effective_wire_arm ("on"|"off").
- Exact outer-boundary envelope parser closing the literal </uaea.goal_projection> regex bug.
- Non-circular pre-trim expected_content_sha256 H8 verifier.
- P0-3a dual-channel lock re-verification (Slow Spine verifies CONSUMED CONTROL_AUTH; Fast Working
  Memory verifies live working_memory_mode, structural/horizon/provenance/budget WITHOUT ever
  requiring or forging object-level CONSUMED CONTROL_AUTH).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .auth_commit import (
    ALLOWED_WORKING_MEMORY_MODES,
    COMMITTED_TIP_SCHEMA,
    AuthCommitError,
    HostAuthRegistry,
    ProfileCommitCoordinator,
    acquire_commit_locks,
    compute_tip_sha256,
)
from .protocol import PROTOCOL_VERSION, AliasSnapshot, AliasTarget
from .provenance import HostSourceRegistry, verify_origin_proof

GOAL_PROJECTION_TAG = "uaea.goal_projection"
GOAL_WORKING_MEMORY_TAG = "uaea.goal_working_memory"

MAX_WORKING_MEM_BODY_BYTES = 512
MAX_WORKING_MEM_WIRE_DELTA_BYTES = 720
DEFAULT_MAX_HOST_RECOVERY_BYTES = 24_000
MAX_GOAL_PROJECTION_BYTES = 1_600

_RFC8259_WS = " \t\r\n"


class ProjectionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _load_locked_cf3_module() -> Any:
    """Import locked scripts/research/daily/daily_cf3_projection.py read-only."""
    mod_name = "daily_cf3_projection"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    cf3_path = Path(__file__).resolve().parent.parent / "daily" / "daily_cf3_projection.py"
    if not cf3_path.is_file():
        raise ProjectionError("CF3_MODULE_MISSING", f"Locked daily_cf3_projection.py not found at {cf3_path}")
    spec = importlib.util.spec_from_file_location(mod_name, str(cf3_path))
    if spec is None or spec.loader is None:
        raise ProjectionError("CF3_MODULE_LOAD_ERROR", f"Cannot build module spec for {cf3_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_utc(ts: str) -> datetime:
    norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _has_lone_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _strict_parse_json_object(text: str) -> dict[str, Any]:
    if _has_lone_surrogate(text):
        raise ProjectionError("LONE_SURROGATE_FORBIDDEN", "Envelope JSON contains lone surrogate")

    def _dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ProjectionError("DUPLICATE_JSON_KEY", f"Duplicate JSON key in envelope: {k!r}")
            out[k] = v
        return out

    def _const(tok: str) -> Any:
        raise ProjectionError("NON_FINITE_JSON_CONSTANT", f"Non-finite constant in envelope: {tok!r}")

    idx = 0
    n = len(text)
    while idx < n and text[idx] in _RFC8259_WS:
        idx += 1
    if idx >= n:
        raise ProjectionError("EMPTY_ENVELOPE_BODY", "Empty envelope JSON body")
    dec = json.JSONDecoder(object_pairs_hook=_dup, parse_constant=_const)
    try:
        parsed, end_idx = dec.raw_decode(text, idx)
    except ProjectionError:
        raise
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProjectionError("MALFORMED_ENVELOPE_JSON", f"Malformed or excessively nested envelope JSON: {exc}") from exc
    if any(ch not in _RFC8259_WS for ch in text[end_idx:]):
        raise ProjectionError("TRAILING_BYTES_FORBIDDEN", "Trailing bytes after envelope JSON object")
    if not isinstance(parsed, dict):
        raise ProjectionError("MALFORMED_ENVELOPE_JSON", "Envelope JSON root must be an object")

    # Iterative depth + lone-surrogate check (never recurses, closing 2,700-deep RecursionError crash).
    max_envelope_depth = 16
    stack: list[tuple[Any, int]] = [(parsed, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_envelope_depth:
            raise ProjectionError("MALFORMED_ENVELOPE_JSON", f"Envelope JSON depth exceeded {max_envelope_depth}")
        if isinstance(node, str):
            if _has_lone_surrogate(node):
                raise ProjectionError("LONE_SURROGATE_FORBIDDEN", "Envelope JSON string contains lone surrogate")
        elif isinstance(node, dict):
            for kk, vv in node.items():
                if isinstance(kk, str) and _has_lone_surrogate(kk):
                    raise ProjectionError("LONE_SURROGATE_FORBIDDEN", "Envelope JSON key contains lone surrogate")
                stack.append((vv, depth + 1))
        elif isinstance(node, list):
            for el in node:
                stack.append((el, depth + 1))

    return parsed


# ---------------------------------------------------------------------------
# 1. Exact Outer-Boundary Envelope Parser (Closes literal </uaea.goal_projection> bug)
# ---------------------------------------------------------------------------


def parse_host_envelope_item(item: Mapping[str, Any], expected_tag: str) -> dict[str, Any]:
    """Parse dedicated Host role='user' envelope using exact outer-boundary checks (zero regex)."""
    if expected_tag not in (GOAL_PROJECTION_TAG, GOAL_WORKING_MEMORY_TAG):
        raise ProjectionError("UNSUPPORTED_ENVELOPE_TAG", f"Unsupported tag: {expected_tag!r}")
    if not isinstance(item, Mapping) or item.get("type", "message") != "message":
        raise ProjectionError("INVALID_ENVELOPE_ITEM", "Host envelope item must be a message dict")
    if item.get("role") != "user":
        raise ProjectionError("FORBIDDEN_ENVELOPE_ROLE", f"Host goal envelope must have role=='user', got {item.get('role')!r}")
    content = item.get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], Mapping):
        raise ProjectionError("INVALID_ENVELOPE_CONTENT", "Host envelope must have exactly 1 content part")
    part = content[0]
    if part.get("type") not in ("input_text", "text") or not isinstance(part.get("text"), str):
        raise ProjectionError("INVALID_ENVELOPE_CONTENT", "Host envelope content[0] must be text/input_text")

    raw_text = part["text"]
    prefix = f"<{expected_tag}>\n"
    suffix = f"\n</{expected_tag}>"
    if not (raw_text.startswith(prefix) and raw_text.endswith(suffix)):
        raise ProjectionError("ENVELOPE_BOUNDARY_MISMATCH", f"Envelope missing exact outer <{expected_tag}> boundaries")
    interior = raw_text[len(prefix) : len(raw_text) - len(suffix)]
    return _strict_parse_json_object(interior)


# ---------------------------------------------------------------------------
# 2. Single Authoritative Committed View Reader (P1-4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthoritativeCommittedView:
    thread_id: str
    commit_seq: int
    tip_sha256: str
    working_memory_mode: str
    confirmed_heads: tuple[dict[str, Any], ...]
    confirmed_constraints: tuple[dict[str, Any], ...]
    confirmed_shelves: tuple[dict[str, Any], ...]
    working_memory_candidates: tuple[dict[str, Any], ...]
    omitted_confirmed: tuple[dict[str, Any], ...]
    expected_content_sha256_by_id: Mapping[str, str]
    expected_version_sha256_by_id: Mapping[str, str]
    raw_tip: Mapping[str, Any]

    def all_confirmed_items(self) -> tuple[dict[str, Any], ...]:
        return self.confirmed_heads + self.confirmed_constraints + self.confirmed_shelves

    def build_alias_snapshot(self) -> AliasSnapshot:
        targets: list[AliasTarget] = []
        for idx, h in enumerate(self.confirmed_heads, start=1):
            targets.append(
                AliasTarget(
                    alias=f"H{idx}",
                    object_type="head",
                    object_id=h["object_id"],
                    version_sha256=h["version_sha256"],
                    projection_eligibility=h["projection_eligibility"],
                    lifecycle_horizon=h.get("lifecycle_horizon", "open"),
                )
            )
        for idx, c in enumerate(self.confirmed_constraints, start=1):
            targets.append(
                AliasTarget(
                    alias=f"C{idx}",
                    object_type="constraint",
                    object_id=c["object_id"],
                    version_sha256=c["version_sha256"],
                    projection_eligibility=c["projection_eligibility"],
                    lifecycle_horizon=c.get("lifecycle_horizon", "open"),
                )
            )
        for idx, s in enumerate(self.confirmed_shelves, start=1):
            targets.append(
                AliasTarget(
                    alias=f"S{idx}",
                    object_type="shelf",
                    object_id=s["object_id"],
                    version_sha256=s["version_sha256"],
                    projection_eligibility=s["projection_eligibility"],
                    lifecycle_horizon=s.get("lifecycle_horizon", "open"),
                )
            )
        return AliasSnapshot.from_targets(targets)


def _verify_confirmed_object_ticket_and_provenance(
    *,
    obj_id: str,
    obj: Mapping[str, Any],
    tip: Mapping[str, Any],
    thread_id: str,
    source_registry: HostSourceRegistry,
    auth_registry: HostAuthRegistry | None = None,
) -> tuple[bool, str | None]:
    """Ticket-bound provenance & canonical-label verifier closing P0-W1-R2-1 (1a/1b/1c).

    Never trusts obj["operator_canonical_label"] or obj["op"]=="pin_direct" directly from
    committed_state_tip.json without checking the authoritative CONTROL_AUTH ticket!
    """
    state = obj.get("state")
    aid = obj.get("auth_id")
    if not isinstance(aid, str) or not aid:
        return False, "MISSING_AUTH_ID"
    obj_text = obj.get("text")
    if not isinstance(obj_text, str):
        return False, "INVALID_OBJECT_TEXT"
    text_sha = _sha256_hex(obj_text.encode("utf-8"))
    if text_sha != obj.get("content_sha256"):
        return False, "CONTENT_SHA256_MISMATCH"

    if state == "AUTHORIZED_CROSS_SESSION":
        # Cross-session objects NEVER allow is_direct_without_seg; must be promote_cross_session + origin_proof!
        if obj.get("op") != "promote_cross_session" or obj.get("origin_proof") is None:
            return False, "CROSS_SESSION_PROOF_REQUIRED"
        reg_for_tickets = auth_registry if auth_registry is not None else HostAuthRegistry(source_registry.control_root)
        try:
            ticket = reg_for_tickets.load_trusted_ticket(aid)
        except AuthCommitError as exc:
            return False, exc.code
        if (
            ticket.get("authorized_op") != "promote_cross_session"
            or ticket.get("target_object_id") != obj_id
            or ticket.get("target_object_type") != obj.get("object_type")
            or ticket.get("operator_canonical_label") != obj.get("operator_canonical_label")
        ):
            return False, "TICKET_BINDING_MISMATCH"
        trusted_label = ticket.get("operator_canonical_label")
        vres = verify_origin_proof(
            obj["origin_proof"],
            registry=source_registry,
            operator_canonical_label=trusted_label,
        )
        if not vres.verified or vres.proof_digest_sha256 != ticket.get("source_provenance_sha256"):
            return False, vres.failure_code or "PROVENANCE_DIGEST_MISMATCH"
        if vres.authorized_seg_text_or_label != obj_text:
            return False, "PROVENANCE_TEXT_MISMATCH"
        if trusted_label is None:
            if text_sha != ticket.get("target_content_sha256"):
                return False, "TARGET_CONTENT_SHA256_MISMATCH"
        else:
            if text_sha != ticket.get("operator_label_sha256"):
                return False, "OPERATOR_LABEL_SHA256_MISMATCH"
        return True, None

    if state == "AUTHORIZED_SESSION":
        led = tip.get("local_auth_ledger", {}).get(aid)
        if not isinstance(led, Mapping):
            return False, "LOCAL_AUTH_NOT_FOUND"
        affected = led.get("receipt", {}).get("affected_object_ids", ()) if isinstance(led.get("receipt"), Mapping) else ()
        led_ticket = led.get("ticket")
        if (
            led.get("status") != "CONSUMED"
            or led.get("bound_target_thread_id") != thread_id
            or obj_id not in affected
            or not isinstance(led_ticket, Mapping)
        ):
            return False, "LOCAL_AUTH_NOT_CONSUMED"

        auth_op = led_ticket.get("authorized_op")
        obj_op = obj.get("op")
        op_matches = (auth_op == obj_op) or (
            auth_op == "promote_session" and obj_op in ("head_propose", "constraint_add", "shelve")
        )
        if not op_matches:
            return False, "LOCAL_AUTH_OP_MISMATCH"
        if led_ticket.get("operator_canonical_label") != obj.get("operator_canonical_label"):
            return False, "LOCAL_AUTH_LABEL_MISMATCH"

        trusted_label = led_ticket.get("operator_canonical_label")
        is_direct_without_seg = (
            obj.get("origin_proof") is None
            and led_ticket.get("origin") == "operator_direct"
            and obj_op in ("pin_direct", "constraint_replace", "head_supersede", "head_shelve")
            and (
                (trusted_label is not None and trusted_label == obj_text)
                or (
                    obj_op == "head_shelve"
                    and trusted_label is None
                    and isinstance(tip.get("objects", {}).get(obj.get("shelved_from_object_id")), Mapping)
                    and tip["objects"][obj["shelved_from_object_id"]].get("text") == obj_text
                )
            )
        )
        if is_direct_without_seg:
            return True, None

        if obj.get("origin_proof") is None:
            return False, "MISSING_ORIGIN_PROOF"
        vres = verify_origin_proof(
            obj["origin_proof"],
            registry=source_registry,
            operator_canonical_label=trusted_label,
        )
        if not vres.verified or vres.authorized_seg_text_or_label != obj_text:
            return False, vres.failure_code or "PROVENANCE_TEXT_MISMATCH"
        if led_ticket.get("source_provenance_sha256") is not None and vres.proof_digest_sha256 != led_ticket.get("source_provenance_sha256"):
            return False, "PROVENANCE_DIGEST_MISMATCH"
        return True, None

    return False, "UNEXPECTED_OBJECT_STATE"


def authoritative_committed_view(
    profile_dir: Path | str,
    thread_id: str,
    *,
    now_utc: str | None = None,
    source_registry: HostSourceRegistry | None = None,
    auth_registry: HostAuthRegistry | None = None,
    working_memory_mode_override: str | None = None,
    current_turn_id: str | None = None,
) -> AuthoritativeCommittedView:
    """Single authoritative reader over <profile>/committed_state_tip.json."""
    pdir = Path(profile_dir)
    if (pdir / "commit_intent.json").exists():
        raise ProjectionError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present; cannot build projection view")
    tip_path = pdir / "committed_state_tip.json"
    if not tip_path.is_file():
        raise ProjectionError("COMMITTED_TIP_MISSING", f"Missing {tip_path}")

    tip = json.loads(tip_path.read_text(encoding="utf-8"))
    if not isinstance(tip, dict) or tip.get("schema") != COMMITTED_TIP_SCHEMA:
        raise ProjectionError("COMMITTED_TIP_INTEGRITY_VIOLATION", "Invalid committed_state_tip.json schema")
    if type(tip.get("protocol_version")) is not int or tip["protocol_version"] != PROTOCOL_VERSION:
        raise ProjectionError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "Tip protocol_version must be 3")
    if tip.get("tip_sha256") != compute_tip_sha256(tip):
        raise ProjectionError("COMMITTED_TIP_INTEGRITY_VIOLATION", "Tip SHA-256 verification failed")
    disk_tid = tip.get("thread_id")
    if not isinstance(disk_tid, str) or not disk_tid or disk_tid != thread_id:
        raise ProjectionError(
            "THREAD_ID_MISMATCH",
            f"committed_state_tip.json thread_id {disk_tid!r} != requested thread_id {thread_id!r}",
        )

    wmode = working_memory_mode_override if working_memory_mode_override is not None else str(tip.get("working_memory_mode", "off"))
    if wmode not in ALLOWED_WORKING_MEMORY_MODES:
        raise ProjectionError("INVALID_WORKING_MEMORY_MODE", f"Unknown working_memory_mode: {wmode!r}")
    if tip.get("consumed_ticket_ids") and (wmode != "off" or str(tip.get("working_memory_mode", "off")) != "off"):
        raise ProjectionError(
            "CROSS_SESSION_WORKING_MEMORY_FORBIDDEN",
            "Cross-session imported profile forbids non-'off' working_memory_mode",
        )
    if tip.get("m5_arm") in ("B_ON", "B_OFF") and (wmode != "off" or str(tip.get("working_memory_mode", "off")) != "off"):
        raise ProjectionError(
            "M5_WORKING_MEMORY_FORBIDDEN",
            f"M5 profile (arm={tip.get('m5_arm')!r}) forbids non-'off' working_memory_mode",
        )
    if tip.get("m5_arm") == "B_OFF" and bool(tip.get("consumed_ticket_ids")):
        raise ProjectionError(
            "M5_B_OFF_IMPORT_FORBIDDEN",
            "M5 B_OFF profile forbids carrying cross-session consumed_ticket_ids",
        )

    active_turn = current_turn_id if current_turn_id is not None else tip.get("active_turn_id")
    artifact_open = bool(tip.get("artifact_scope_open", True))
    now_dt = _parse_utc(now_utc) if now_utc is not None else _utc_now()

    confirmed_heads: list[dict[str, Any]] = []
    confirmed_constraints: list[dict[str, Any]] = []
    confirmed_shelves: list[dict[str, Any]] = []
    wm_candidates: list[dict[str, Any]] = []
    omitted_confirmed: list[dict[str, Any]] = []
    expected_content_sha: dict[str, str] = {}
    expected_version_sha: dict[str, str] = {}

    for obj_id in sorted(tip.get("objects", {}).keys()):
        obj = tip["objects"][obj_id]
        state = obj.get("state")
        elig = obj.get("projection_eligibility")
        otype = obj.get("object_type")
        horizon = obj.get("lifecycle_horizon")

        # Slow spine: confirmed_authoritative only
        if state in ("AUTHORIZED_SESSION", "AUTHORIZED_CROSS_SESSION") and elig == "confirmed_authoritative":
            # Thread exposure gate
            if obj.get("bound_target_thread_id") != thread_id:
                omitted_confirmed.append({"object_id": obj_id, "reason": "target_thread_mismatch"})
                continue
            if state == "AUTHORIZED_SESSION" and obj.get("source_thread_id") != thread_id:
                omitted_confirmed.append({"object_id": obj_id, "reason": "session_thread_mismatch"})
                continue
            # Lifecycle horizon gates: turn / turn_only expires at t+1; artifact requires artifact_scope_open
            if (horizon == "turn" or obj.get("proposed_scope") == "turn_only") and active_turn is not None and obj.get("created_turn_id") is not None and obj.get("created_turn_id") != active_turn:
                omitted_confirmed.append({"object_id": obj_id, "reason": "turn_horizon_expired"})
                continue
            if horizon == "artifact" and not artifact_open:
                omitted_confirmed.append({"object_id": obj_id, "reason": "artifact_scope_closed"})
                continue
            # Optional object lease check (separated from consumption TTL!)
            lease = obj.get("object_lease_expires_at_utc")
            if lease is not None and now_dt > _parse_utc(lease):
                omitted_confirmed.append({"object_id": obj_id, "reason": "object_lease_expired"})
                continue
            # Source provenance & ticket-bound canonical-label check when source_registry is supplied:
            eff_source_reg = source_registry or (auth_registry.source_registry if auth_registry is not None else None)
            if eff_source_reg is not None:
                ok_prov, _prov_err = _verify_confirmed_object_ticket_and_provenance(
                    obj_id=obj_id,
                    obj=obj,
                    tip=tip,
                    thread_id=thread_id,
                    source_registry=eff_source_reg,
                    auth_registry=auth_registry,
                )
                if not ok_prov:
                    omitted_confirmed.append({"object_id": obj_id, "reason": "source_unverified"})
                    continue

            expected_content_sha[obj_id] = str(obj["content_sha256"])
            expected_version_sha[obj_id] = str(obj["version_sha256"])
            if otype == "head":
                confirmed_heads.append(copy.deepcopy(obj))
            elif otype == "constraint":
                confirmed_constraints.append(copy.deepcopy(obj))
            elif otype == "shelf":
                confirmed_shelves.append(copy.deepcopy(obj))
            continue

        # Fast working memory: UNCONFIRMED_LOCAL head_propose ONLY, plain_text + high + !unresolved + same thread!
        if (
            wmode in ("open_hypotheses", "soft_reference")
            and state == "UNCONFIRMED_LOCAL"
            and elig == "working_reference_visible"
            and obj.get("op") == "head_propose"
            and otype == "head"
            and obj.get("source_thread_id") == thread_id
            and obj.get("bound_target_thread_id") == thread_id
            and obj.get("segment_kind") == "plain_text"
            and (not bool(obj.get("contains_unresolved_structure")))
            and obj.get("boundary_confidence") == "high"
        ):
            allowed_h = ("open",) if wmode == "open_hypotheses" else (("open", "artifact") if artifact_open else ("open",))
            if horizon in allowed_h:
                if source_registry is not None:
                    if obj.get("origin_proof") is None:
                        continue
                    vres = verify_origin_proof(obj["origin_proof"], registry=source_registry)
                    if (
                        not vres.verified
                        or vres.authorized_seg_text_or_label != obj.get("text")
                        or _sha256_hex(str(obj.get("text", "")).encode("utf-8")) != obj.get("content_sha256")
                    ):
                        continue
                expected_content_sha[obj_id] = str(obj["content_sha256"])
                expected_version_sha[obj_id] = str(obj["version_sha256"])
                wm_candidates.append(copy.deepcopy(obj))

    # Deterministic ordering:
    # Confirmed: cross-session anchors first, then by created_commit_seq ASC, object_id ASC
    def _conf_sort_key(o: Mapping[str, Any]) -> tuple[int, int, str]:
        scope_rank = 0 if o.get("state") == "AUTHORIZED_CROSS_SESSION" else 1
        return (scope_rank, int(o.get("created_commit_seq", 0)), str(o["object_id"]))

    confirmed_heads.sort(key=_conf_sort_key)
    confirmed_constraints.sort(key=_conf_sort_key)
    confirmed_shelves.sort(key=_conf_sort_key)

    # Working memory candidates: newest-first (updated_commit_seq DESC, object_id ASC)
    wm_candidates.sort(key=lambda o: (-int(o.get("updated_commit_seq", 0)), str(o["object_id"])))

    return AuthoritativeCommittedView(
        thread_id=thread_id,
        commit_seq=int(tip["commit_seq"]),
        tip_sha256=str(tip["tip_sha256"]),
        working_memory_mode=wmode,
        confirmed_heads=tuple(confirmed_heads),
        confirmed_constraints=tuple(confirmed_constraints),
        confirmed_shelves=tuple(confirmed_shelves),
        working_memory_candidates=tuple(wm_candidates),
        omitted_confirmed=tuple(omitted_confirmed),
        expected_content_sha256_by_id=expected_content_sha,
        expected_version_sha256_by_id=expected_version_sha,
        raw_tip=tip,
    )


# ---------------------------------------------------------------------------
# 3. Compact <uaea.goal_working_memory> Builder & Full-Array CF3 Tier-0 Admission (P1-1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkingMemoryBuildResult:
    emitted: bool
    item: dict[str, Any] | None
    body_json: str | None
    body_bytes: int
    wire_delta_bytes: int
    total_host_recovery_bytes: int
    selected_object_ids: tuple[str, ...]
    dropped_object_ids: tuple[str, ...]
    working_memory_eligible: bool
    working_memory_effective_wire_arm: str  # "on" | "off"
    omitted_reason: str | None


def render_compact_working_memory_body(
    *,
    mode: str,
    items: Sequence[Mapping[str, Any]],
) -> str:
    """Render Rev 3-v3 §4.1 compact single-line RFC 8259 working-memory body."""
    if mode not in ("open_hypotheses", "soft_reference"):
        raise ProjectionError("INVALID_WORKING_MEMORY_MODE", f"Cannot render working memory for mode={mode!r}")
    payload = {
        "v": PROTOCOL_VERSION,
        "tag": "unconfirmed_working_ref",
        "mode": mode,
        "items": [
            {
                "id": str(obj["object_id"]),
                "h": str(obj["lifecycle_horizon"]),
                "text": str(obj["text"]),
            }
            for obj in items
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def measure_working_memory_wire_delta(wm_item: Mapping[str, Any]) -> int:
    """Exact full-array serialized delta inside daily_cf3_projection.measure_host_recovery_wire_bytes.

    Includes role='user' message wrapper, XML tags, inner JSON escaping, and +2 B separator/brackets.
    """
    return len(json.dumps(wm_item, ensure_ascii=False).encode("utf-8")) + 2


def build_and_admit_working_memory_tier0(
    *,
    q_try: Mapping[str, Any],
    cf3_meta: Mapping[str, Any],
    cf3_recovery_obj_ids: set[int],
    view: AuthoritativeCommittedView,
    goal_sidecar_enabled: bool = True,
    goal_policy_mode: str = "guarded_projection",
    goal_lock_mode: str = "guarded_projection",
    is_compact: bool = False,
    turn_suppressions: Sequence[str] = (),
    max_recovery_bytes: int = DEFAULT_MAX_HOST_RECOVERY_BYTES,
) -> tuple[dict[str, Any], WorkingMemoryBuildResult]:
    """Post-CF3 Tier-0 working-memory admission with exact 3-step ladder & CF3 baseline assertion.

    Returns (updated_q_try, WorkingMemoryBuildResult) without mutating input q_try in place.
    """
    cf3 = _load_locked_cf3_module()
    input_items = list(q_try.get("input", []))

    # Mandatory P1-1 per-request CF3 baseline identity assertion (forbidding host_owned_item_indices substitution!).
    baseline_bytes = cf3.measure_host_recovery_wire_bytes(input_items, host_item_obj_ids=cf3_recovery_obj_ids)
    expected_baseline = int(cf3_meta.get("final_host_recovery_bytes", 0))
    if baseline_bytes != expected_baseline:
        raise ProjectionError(
            "CF3_BASELINE_IDENTITY_MISMATCH",
            f"measure_host_recovery_wire_bytes(cf3_recovery_obj_ids)={baseline_bytes} != "
            f"cf3_meta['final_host_recovery_bytes']={expected_baseline}",
        )

    mode = view.working_memory_mode
    policy_allows = (
        goal_sidecar_enabled
        and mode in ("open_hypotheses", "soft_reference")
        and goal_policy_mode == "guarded_projection"
        and goal_lock_mode != "shadow_capture"
        and (not is_compact)
        and (len(turn_suppressions) == 0)
    )

    max_items = 2 if mode == "soft_reference" else (1 if mode == "open_hypotheses" else 0)
    pool = list(view.working_memory_candidates[:max_items]) if policy_allows else []
    eligible = bool(policy_allows and len(pool) >= 1)

    q_out = copy.deepcopy(dict(q_try))

    if not eligible:
        reason = None
        if mode == "off":
            reason = "working_memory_mode_off"
        elif not policy_allows:
            reason = "policy_gate_disabled"
        else:
            reason = "no_eligible_working_memory_items"
        return q_out, WorkingMemoryBuildResult(
            emitted=False,
            item=None,
            body_json=None,
            body_bytes=0,
            wire_delta_bytes=0,
            total_host_recovery_bytes=baseline_bytes,
            selected_object_ids=(),
            dropped_object_ids=(),
            working_memory_eligible=False,
            working_memory_effective_wire_arm="off",
            omitted_reason=reason,
        )

    # 3-step whole-item fallback ladder (0 character slicing!):
    # [newest, second_newest] -> [newest] -> [] (working_memory_wire_budget_exceeded)
    ladder: list[list[dict[str, Any]]] = []
    if mode == "soft_reference" and len(pool) >= 2:
        ladder.append([pool[0], pool[1]])
    ladder.append([pool[0]])

    chosen_items: list[dict[str, Any]] | None = None
    chosen_body: str | None = None
    chosen_body_bytes = 0
    chosen_wire_delta = 0
    chosen_wm_item: dict[str, Any] | None = None

    for candidate_subset in ladder:
        body_json = render_compact_working_memory_body(mode=mode, items=candidate_subset)
        body_bytes = len(body_json.encode("utf-8"))
        wm_item = cf3._render_host_block_item(GOAL_WORKING_MEMORY_TAG, body_json, role="user")
        wire_delta = measure_working_memory_wire_delta(wm_item)
        if body_bytes <= MAX_WORKING_MEM_BODY_BYTES and wire_delta <= MAX_WORKING_MEM_WIRE_DELTA_BYTES:
            chosen_items = candidate_subset
            chosen_body = body_json
            chosen_body_bytes = body_bytes
            chosen_wire_delta = wire_delta
            chosen_wm_item = wm_item
            break

    if chosen_items is None or chosen_wm_item is None:
        return q_out, WorkingMemoryBuildResult(
            emitted=False,
            item=None,
            body_json=None,
            body_bytes=0,
            wire_delta_bytes=0,
            total_host_recovery_bytes=baseline_bytes,
            selected_object_ids=(),
            dropped_object_ids=tuple(o["object_id"] for o in pool),
            working_memory_eligible=True,
            working_memory_effective_wire_arm="off",
            omitted_reason="working_memory_wire_budget_exceeded",
        )

    # Full-array CF3 residual headroom check (Tier 0 drop BEFORE any Tier 1..4 or confirmed Goal trim!).
    trimmed_keys = cf3_meta.get("budget_trimmed_keys") or []
    candidate_input = list(input_items) + [chosen_wm_item]
    total_with_wm = cf3.measure_host_recovery_wire_bytes(
        candidate_input,
        host_item_obj_ids=cf3_recovery_obj_ids | {id(chosen_wm_item)},
    )
    if trimmed_keys or total_with_wm > max_recovery_bytes:
        return q_out, WorkingMemoryBuildResult(
            emitted=False,
            item=None,
            body_json=None,
            body_bytes=0,
            wire_delta_bytes=0,
            total_host_recovery_bytes=baseline_bytes,
            selected_object_ids=(),
            dropped_object_ids=tuple(o["object_id"] for o in pool),
            working_memory_eligible=True,
            working_memory_effective_wire_arm="off",
            omitted_reason="tier0_host_recovery_budget",
        )

    # Emit into trailing role='user' Host cluster on q_out["input"].
    q_out["input"] = list(q_out.get("input", [])) + [chosen_wm_item]
    selected_ids = tuple(o["object_id"] for o in chosen_items)
    dropped_ids = tuple(o["object_id"] for o in pool if o["object_id"] not in selected_ids)

    return q_out, WorkingMemoryBuildResult(
        emitted=True,
        item=chosen_wm_item,
        body_json=chosen_body,
        body_bytes=chosen_body_bytes,
        wire_delta_bytes=chosen_wire_delta,
        total_host_recovery_bytes=total_with_wm,
        selected_object_ids=selected_ids,
        dropped_object_ids=dropped_ids,
        working_memory_eligible=True,
        working_memory_effective_wire_arm="on",
        omitted_reason=None,
    )


def build_goal_projection_envelope_item(view: AuthoritativeCommittedView) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Build Slow Spine <uaea.goal_projection> envelope via unmodified daily_cf3_projection._render_host_block_item."""
    confirmed = view.all_confirmed_items()
    if not confirmed:
        return None, {"projected_ids": [], "omitted_ids": [o["object_id"] for o in view.omitted_confirmed]}

    cf3 = _load_locked_cf3_module()
    # Two-level whole-item trim priority within <= 1,600 B:
    # Drop older AUTHORIZED_SESSION (artifact first, then commit_seq ASC) strictly before AUTHORIZED_CROSS_SESSION & shelves.
    active = list(confirmed)
    omitted_budget: list[dict[str, Any]] = []

    def _serialize(items: Sequence[Mapping[str, Any]]) -> str:
        payload = {
            "schema": "uaea.goal_projection.v3",
            "protocol_version": PROTOCOL_VERSION,
            "active_goal_id": "",
            "adoption_eligible": False,
            "commit_seq": view.commit_seq,
            "items": [
                {
                    "object_type": o["object_type"],
                    "object_id": o["object_id"],
                    "version_sha256": o["version_sha256"],
                    "content_sha256": o["content_sha256"],
                    "scope": o["propagation_scope"],
                    "text": o["text"],
                }
                for o in items
            ],
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def _drop_priority(o: Mapping[str, Any]) -> tuple[int, int, int, str]:
        # Smaller tuple = dropped FIRST (0 = drop earliest)
        is_cross = 1 if o.get("state") == "AUTHORIZED_CROSS_SESSION" else 0
        is_shelf = 1 if o.get("object_type") == "shelf" else 0
        is_open = 1 if o.get("lifecycle_horizon") == "open" else 0
        return (is_cross, is_shelf, is_open, str(o.get("created_commit_seq", 0)).zfill(12) + ":" + o["object_id"])

    while active:
        body = _serialize(active)
        if len(body.encode("utf-8")) <= MAX_GOAL_PROJECTION_BYTES:
            item = cf3._render_host_block_item(GOAL_PROJECTION_TAG, body, role="user")
            return item, {
                "projected_ids": [o["object_id"] for o in active],
                "omitted_ids": [o["object_id"] for o in view.omitted_confirmed] + [o["object_id"] for o in omitted_budget],
                "omitted_details": list(view.omitted_confirmed) + omitted_budget,
                "body_bytes": len(body.encode("utf-8")),
            }
        # Drop lowest-priority whole item (0 character slicing)
        victim = min(active, key=_drop_priority)
        active.remove(victim)
        omitted_budget.append({"object_id": victim["object_id"], "reason": "goal_projection_budget_trimmed"})

    return None, {
        "projected_ids": [],
        "omitted_ids": [o["object_id"] for o in view.omitted_confirmed] + [o["object_id"] for o in omitted_budget],
        "omitted_details": list(view.omitted_confirmed) + omitted_budget,
        "body_bytes": 0,
    }


# ---------------------------------------------------------------------------
# 4. Non-Circular Pre-Trim H8 Outbound Verifier (Rev 3-v2 §7.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboundH8Result:
    passed: bool
    projected_slow_ids: tuple[str, ...]
    projected_working_ids: tuple[str, ...]
    error_code: str | None = None
    error_message: str | None = None


_OUTER_ENVELOPE_OPEN_RE = re.compile(r"^<([A-Za-z0-9_.-]+)>\n")
_ALLOWED_USER_ECHO_TAG_RE = re.compile(r"^(?:external_uaea\.[A-Za-z0-9_.-]+|uaea\.semantic_state_projection)$")
_GOAL_TAG_TOKENS: tuple[str, ...] = (
    f"<{GOAL_PROJECTION_TAG}",
    f"</{GOAL_PROJECTION_TAG}>",
    f"<{GOAL_WORKING_MEMORY_TAG}",
    f"</{GOAL_WORKING_MEMORY_TAG}>",
)


def _extract_message_parts(msg: Mapping[str, Any]) -> list[str]:
    content = msg.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, Mapping) and isinstance(p.get("text"), str):
                parts.append(p["text"])
            elif isinstance(p, str):
                parts.append(p)
        return parts
    return []


def _extract_message_text(msg: Mapping[str, Any]) -> str:
    return "".join(_extract_message_parts(msg))


def _contains_goal_envelope_tag(text: str) -> bool:
    return any(tok in text for tok in _GOAL_TAG_TOKENS)


def _is_canonical_single_part_host_envelope(msg: Mapping[str, Any], tag: str) -> bool:
    if msg.get("id"):
        return False
    content = msg.get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], Mapping):
        return False
    part = content[0]
    if part.get("type") not in ("input_text", "text") or not isinstance(part.get("text"), str):
        return False
    txt = part["text"]
    return txt.startswith(f"<{tag}>\n") and txt.endswith(f"\n</{tag}>")


def _is_allowed_user_echo_wrapper(text: str) -> bool:
    m = _OUTER_ENVELOPE_OPEN_RE.match(text)
    if not m:
        return False
    outer_tag = m.group(1)
    if not _ALLOWED_USER_ECHO_TAG_RE.match(outer_tag):
        return False
    return text.endswith(f"\n</{outer_tag}>")


def verify_outbound_projection_h8(
    *,
    final_request: Mapping[str, Any],
    view: AuthoritativeCommittedView,
    effective_arm: str,  # "on" | "off" | "shadow"
    expected_omitted_confirmed_ids: Sequence[str] = (),
) -> OutboundH8Result:
    """Non-circular pre-trim H8 verifier comparing outbound bytes against committed_state_tip.json hashes."""
    # H1 invariant: 0 B mutable goal blocks in top-level `instructions`.
    instructions = final_request.get("instructions")
    if isinstance(instructions, str) and _contains_goal_envelope_tag(instructions):
        return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Mutable goal block found in top-level instructions")

    items = final_request.get("input", [])
    if not isinstance(items, list):
        return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Request input must be a list")

    slow_items_found: list[dict[str, Any]] = []
    wm_items_found: list[dict[str, Any]] = []

    for msg in items:
        if not isinstance(msg, Mapping) or msg.get("type", "message") != "message":
            continue
        role = msg.get("role")
        parts = _extract_message_parts(msg)

        # H1 invariant: 0 B mutable goal blocks in ANY non-user role (developer, system, assistant, etc.).
        if role != "user":
            if any(_contains_goal_envelope_tag(p) for p in parts):
                return OutboundH8Result(
                    False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Mutable goal block found in non-user role={role!r}"
                )
            continue

        # role == "user": accept canonical single-part Host envelopes without "id"
        if _is_canonical_single_part_host_envelope(msg, GOAL_PROJECTION_TAG):
            slow_items_found.append(dict(msg))
            continue
        if _is_canonical_single_part_host_envelope(msg, GOAL_WORKING_MEMORY_TAG):
            wm_items_found.append(dict(msg))
            continue

        # Inspect every content part individually across ALL arms (on, off, shadow)!
        is_native_user_prose = bool(msg.get("id"))
        for part_text in parts:
            stripped = part_text.lstrip()
            if stripped.startswith(f"<{GOAL_PROJECTION_TAG}") or stripped.startswith(f"<{GOAL_WORKING_MEMORY_TAG}"):
                return OutboundH8Result(
                    False,
                    (),
                    (),
                    "H8_OUTBOUND_PROOF_FAILED",
                    "Non-canonical, whitespace-prefixed, multi-part, or id-bearing Host goal envelope in role='user'",
                )
            if _contains_goal_envelope_tag(part_text):
                # Allow mid-string goal tag mentions ONLY inside native user prose (with rollout "id")
                # OR inside a known Host user-echo wrapper (<external_uaea.*> / <uaea.semantic_state_projection>).
                is_user_echo = (len(parts) == 1) and _is_allowed_user_echo_wrapper(part_text)
                if not (is_native_user_prose or is_user_echo):
                    return OutboundH8Result(
                        False,
                        (),
                        (),
                        "H8_OUTBOUND_PROOF_FAILED",
                        "Prefixed or multi-part unverified Host goal tag found in non-echo role='user' item",
                    )

    if effective_arm in ("off", "shadow"):
        if slow_items_found or wm_items_found:
            return OutboundH8Result(
                False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Non-zero goal envelopes in effective_arm={effective_arm!r}"
            )
        return OutboundH8Result(True, (), ())

    if len(slow_items_found) > 1 or len(wm_items_found) > 1:
        return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Duplicate Host goal envelope blocks on wire")

    proj_slow_ids: list[str] = []
    proj_wm_ids: list[str] = []
    confirmed_by_id = {o["object_id"]: o for o in view.all_confirmed_items()}

    # Verify Slow Spine <uaea.goal_projection>
    if slow_items_found:
        try:
            parsed_slow = parse_host_envelope_item(slow_items_found[0], GOAL_PROJECTION_TAG)
        except ProjectionError as exc:
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", exc.message)
        expected_slow_root_keys = {
            "schema",
            "protocol_version",
            "active_goal_id",
            "adoption_eligible",
            "commit_seq",
            "items",
        }
        if set(parsed_slow.keys()) != expected_slow_root_keys:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"Unapproved/missing root keys in goal_projection: {sorted(parsed_slow.keys())}",
            )
        if parsed_slow["schema"] != "uaea.goal_projection.v3":
            return OutboundH8Result(
                False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Invalid goal_projection schema: {parsed_slow['schema']!r}"
            )
        if type(parsed_slow["protocol_version"]) is not int or parsed_slow["protocol_version"] != PROTOCOL_VERSION:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"Invalid goal_projection protocol_version: {parsed_slow['protocol_version']!r}",
            )
        if type(parsed_slow["commit_seq"]) is not int or parsed_slow["commit_seq"] != view.commit_seq:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"goal_projection commit_seq {parsed_slow['commit_seq']!r} != view.commit_seq {view.commit_seq}",
            )
        if parsed_slow.get("active_goal_id") != "" or parsed_slow.get("adoption_eligible") is not False:
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Boundary law violation in goal_projection")
        raw_slow_text = _extract_message_text(slow_items_found[0])
        slow_prefix = f"<{GOAL_PROJECTION_TAG}>\n"
        slow_suffix = f"\n</{GOAL_PROJECTION_TAG}>"
        slow_body_bytes = len(raw_slow_text[len(slow_prefix) : len(raw_slow_text) - len(slow_suffix)].encode("utf-8"))
        if slow_body_bytes > MAX_GOAL_PROJECTION_BYTES:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"goal_projection body bytes {slow_body_bytes}B exceeds MAX_GOAL_PROJECTION_BYTES ({MAX_GOAL_PROJECTION_BYTES}B)",
            )
        raw_entries = parsed_slow.get("items")
        if not isinstance(raw_entries, list):
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "goal_projection items must be list")

        allowed_keys = {"object_type", "object_id", "version_sha256", "content_sha256", "scope", "text"}
        seen: set[str] = set()
        for entry in raw_entries:
            if not isinstance(entry, dict) or set(entry.keys()) != allowed_keys:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Unapproved/missing fields in slow spine item")
            oid = entry["object_id"]
            if not isinstance(oid, str) or oid in seen:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Duplicate or invalid object_id {oid!r} on wire")
            seen.add(oid)
            committed_obj = confirmed_by_id.get(oid)
            expected_csha = view.expected_content_sha256_by_id.get(oid)
            expected_vsha = view.expected_version_sha256_by_id.get(oid)
            if committed_obj is None or expected_csha is None or expected_vsha is None:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Uncommitted/unauthorized object {oid!r} on wire")
            if not isinstance(entry["text"], str):
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Non-string text for slow spine object {oid!r}")
            if entry["object_type"] != committed_obj.get("object_type"):
                return OutboundH8Result(
                    False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Tampered object_type for {oid!r}: {entry['object_type']!r}"
                )
            if entry["scope"] != committed_obj.get("propagation_scope"):
                return OutboundH8Result(
                    False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Tampered scope for {oid!r}: {entry['scope']!r}"
                )
            actual_text_sha = _sha256_hex(entry["text"].encode("utf-8"))
            if entry["content_sha256"] != expected_csha or actual_text_sha != expected_csha or entry["version_sha256"] != expected_vsha:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Pre-trim content/version hash mismatch for {oid!r}")
            proj_slow_ids.append(oid)

        # Deterministic ordering invariant over projected slow-spine items.
        expected_slow_order = [o["object_id"] for o in view.all_confirmed_items() if o["object_id"] in seen]
        if proj_slow_ids != expected_slow_order:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"Slow spine ordering mismatch: wire={proj_slow_ids} vs expected={expected_slow_order}",
            )

    # Exact projected_ids ⊎ omitted_ids closure over all confirmed objects in committed tip
    expected_all_confirmed = {o["object_id"] for o in view.all_confirmed_items()} | {o["object_id"] for o in view.omitted_confirmed}
    proj_set = set(proj_slow_ids)
    omit_set = set(expected_omitted_confirmed_ids) | {o["object_id"] for o in view.omitted_confirmed}
    if proj_set & omit_set:
        return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "projected_ids and omitted_ids overlap")
    if (proj_set | omit_set) != expected_all_confirmed:
        return OutboundH8Result(
            False,
            (),
            (),
            "H8_OUTBOUND_PROOF_FAILED",
            f"projected_ids U omitted_ids ({sorted(proj_set | omit_set)}) != committed confirmed set ({sorted(expected_all_confirmed)})",
        )

    # Verify Fast Working Memory <uaea.goal_working_memory>
    if wm_items_found:
        if view.working_memory_mode == "off":
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Working memory emitted while mode=='off'")
        try:
            parsed_wm = parse_host_envelope_item(wm_items_found[0], GOAL_WORKING_MEMORY_TAG)
        except ProjectionError as exc:
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", exc.message)
        if set(parsed_wm.keys()) != {"v", "tag", "mode", "items"}:
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Unapproved keys in goal_working_memory")
        if type(parsed_wm["v"]) is not int or parsed_wm["v"] != PROTOCOL_VERSION or parsed_wm["tag"] != "unconfirmed_working_ref" or parsed_wm["mode"] != view.working_memory_mode:
            return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Header mismatch in goal_working_memory")

        # Enforce compact body (<= 512 B) and full-array wire delta (<= 720 B) caps on outbound envelope.
        raw_wm_text = _extract_message_text(wm_items_found[0])
        wm_prefix = f"<{GOAL_WORKING_MEMORY_TAG}>\n"
        wm_suffix = f"\n</{GOAL_WORKING_MEMORY_TAG}>"
        wm_body_bytes = len(raw_wm_text[len(wm_prefix) : len(raw_wm_text) - len(wm_suffix)].encode("utf-8"))
        wm_wire_delta = measure_working_memory_wire_delta(wm_items_found[0])
        if wm_body_bytes > MAX_WORKING_MEM_BODY_BYTES or wm_wire_delta > MAX_WORKING_MEM_WIRE_DELTA_BYTES:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"Working memory wire cap exceeded: body={wm_body_bytes}B wire_delta={wm_wire_delta}B",
            )

        wm_entries = parsed_wm["items"]
        max_wm_items = 1 if view.working_memory_mode == "open_hypotheses" else 2
        if not isinstance(wm_entries, list) or not wm_entries or len(wm_entries) > max_wm_items:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"Invalid working_memory item count for mode={view.working_memory_mode!r}: {len(wm_entries) if isinstance(wm_entries, list) else None}",
            )

        artifact_open = bool(view.raw_tip.get("artifact_scope_open", True))
        allowed_horizons = {"open"} if view.working_memory_mode == "open_hypotheses" else ({"open", "artifact"} if artifact_open else {"open"})
        tip_objs = view.raw_tip.get("objects", {})
        seen_wm: set[str] = set()
        for entry in wm_entries:
            if not isinstance(entry, dict) or set(entry.keys()) != {"id", "h", "text"}:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", "Unapproved keys in working_memory item")
            oid = entry["id"]
            if not isinstance(oid, str) or oid in seen_wm:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Duplicate or invalid working_memory id {oid!r}")
            if not isinstance(entry["text"], str) or not isinstance(entry["h"], str):
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Non-string text/h in working_memory item {oid!r}")
            seen_wm.add(oid)
            src_obj = tip_objs.get(oid)
            if src_obj is None:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Unknown working_memory object {oid!r}")
            # Strictly enforce zero constraint_add/shelve/PENDING_CHANGE_REQUEST/non-plain_text/cross-session & exact horizon!
            if (
                src_obj.get("state") != "UNCONFIRMED_LOCAL"
                or src_obj.get("op") != "head_propose"
                or src_obj.get("object_type") != "head"
                or src_obj.get("projection_eligibility") != "working_reference_visible"
                or src_obj.get("segment_kind") != "plain_text"
                or bool(src_obj.get("contains_unresolved_structure"))
                or src_obj.get("boundary_confidence") != "high"
                or src_obj.get("source_thread_id") != view.thread_id
                or src_obj.get("bound_target_thread_id") != view.thread_id
                or entry["h"] != src_obj.get("lifecycle_horizon")
                or entry["h"] not in allowed_horizons
            ):
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Forbidden object or tampered horizon for {oid!r} in goal_working_memory")
            expected_csha = view.expected_content_sha256_by_id.get(oid)
            if _sha256_hex(entry["text"].encode("utf-8")) != expected_csha:
                return OutboundH8Result(False, (), (), "H8_OUTBOUND_PROOF_FAILED", f"Working memory content hash mismatch for {oid!r}")
            proj_wm_ids.append(oid)

        # Deterministic newest-first ordering invariant over projected working-memory items.
        expected_wm_order = [o["object_id"] for o in view.working_memory_candidates if o["object_id"] in seen_wm]
        if proj_wm_ids != expected_wm_order:
            return OutboundH8Result(
                False,
                (),
                (),
                "H8_OUTBOUND_PROOF_FAILED",
                f"Working memory ordering mismatch: wire={proj_wm_ids} vs expected={expected_wm_order}",
            )

    return OutboundH8Result(True, tuple(proj_slow_ids), tuple(proj_wm_ids))


# ---------------------------------------------------------------------------
# 5. Dual-Channel Per-Item Re-Verification Under <profile>/commit.lock (P0-3a)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LockReverifyResult:
    action: str  # "DISPATCH_OK" | "REPROJECT_COMMIT_ADVANCED" | "REPROJECT_LEASE_EXPIRED" | "REPROJECT_MODE_CHANGED"
    linearized_commit_seq: int
    committed_tip_sha256: str
    detail: str | None = None


def reverify_under_commit_lock_p03a(
    *,
    coordinator: ProfileCommitCoordinator,
    proj_commit_seq: int,
    proj_tip_sha256: str,
    projected_slow_items: Sequence[Mapping[str, Any]],
    projected_working_items: Sequence[Mapping[str, Any]],
    prepared_working_memory_mode: str,
    working_memory_body_bytes: int,
    working_memory_wire_delta_bytes: int,
    total_host_recovery_bytes: int,
    cf3_budget_trimmed_keys: Sequence[str],
    dispatch_now_utc: str,
    live_working_memory_mode_fn: Callable[[], str] | None = None,
    auth_registry: HostAuthRegistry | None = None,
    max_recovery_bytes: int = DEFAULT_MAX_HOST_RECOVERY_BYTES,
    host_current_thread_id: str | None = None,
    request_thread_id: str | None = None,
    current_turn_id: str | None = None,
    _already_locked: bool = False,
) -> LockReverifyResult:
    """Enforce Rev 3-v4 §1.1 P0-3a dual-channel per-item re-verification under <profile>/commit.lock.

    CRITICAL: NEVER requires, expects, or forges object-level CONSUMED CONTROL_AUTH for
    <uaea.goal_working_memory> items!
    """
    if coordinator.status != "READY":
        raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Coordinator in UNKNOWN/POISONED state")

    now_dt = _parse_utc(dispatch_now_utc)
    reg = auth_registry or coordinator.auth_registry

    lock_cm = (
        contextlib.nullcontext()
        if _already_locked
        else acquire_commit_locks(control_root=None, profile_dir=coordinator.profile_dir, need_control_lock=False)
    )
    with lock_cm:
        if coordinator.intent_path.exists():
            raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present during dispatch")

        disk_tip = coordinator._load_and_verify_disk_tip()
        if host_current_thread_id is not None and host_current_thread_id != coordinator.thread_id:
            raise AuthCommitError(
                "THREAD_ID_MISMATCH",
                f"Host runtime thread_id {host_current_thread_id!r} != coordinator thread_id {coordinator.thread_id!r}",
            )
        if request_thread_id is not None and request_thread_id != "" and request_thread_id != coordinator.thread_id:
            raise AuthCommitError(
                "THREAD_ID_MISMATCH",
                f"Request thread_id {request_thread_id!r} != coordinator thread_id {coordinator.thread_id!r}",
            )
        latest_seq = int(disk_tip["commit_seq"])
        latest_sha = str(disk_tip["tip_sha256"])

        if latest_seq < proj_commit_seq or (latest_seq == proj_commit_seq and latest_sha != proj_tip_sha256):
            coordinator._enter_unknown("COMMITTED_TIP_INTEGRITY_VIOLATION")
            raise AuthCommitError(
                "COMMITTED_TIP_INTEGRITY_VIOLATION",
                f"Tip regression/tamper: disk=({latest_seq}, {latest_sha}) vs prep=({proj_commit_seq}, {proj_tip_sha256})",
            )
        if latest_seq > proj_commit_seq:
            return LockReverifyResult(
                action="REPROJECT_COMMIT_ADVANCED",
                linearized_commit_seq=latest_seq,
                committed_tip_sha256=latest_sha,
                detail=f"Disk commit_seq advanced {proj_commit_seq} -> {latest_seq}",
            )

        objects = disk_tip.get("objects", {})
        local_ledger = disk_tip.get("local_auth_ledger", {})
        consumed_tickets = disk_tip.get("consumed_ticket_ids", {})
        active_turn = current_turn_id if current_turn_id is not None else disk_tip.get("active_turn_id")
        artifact_open = bool(disk_tip.get("artifact_scope_open", True))

        # Channel 1: Slow Spine (<uaea.goal_projection>) -> strictly requires CONSUMED CONTROL_AUTH
        for item in projected_slow_items:
            oid = str(item["object_id"])
            live_obj = objects.get(oid)
            if live_obj is None or live_obj.get("projection_eligibility") != "confirmed_authoritative":
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine object {oid!r} no longer confirmed_authoritative")
            if live_obj.get("version_sha256") != item.get("version_sha256"):
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine version mismatch for {oid!r}")
            if live_obj.get("bound_target_thread_id") != coordinator.thread_id:
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine thread mismatch for {oid!r}")
            if "object_type" in item and item["object_type"] != live_obj.get("object_type"):
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine object_type mismatch for {oid!r}")
            if "text" in item and (not isinstance(item["text"], str) or item["text"] != live_obj.get("text")):
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine text mismatch for {oid!r}")
            if (live_obj.get("lifecycle_horizon") == "turn" or live_obj.get("proposed_scope") == "turn_only") and active_turn is not None and live_obj.get("created_turn_id") is not None and live_obj.get("created_turn_id") != active_turn:
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine object {oid!r} turn horizon expired")
            if live_obj.get("lifecycle_horizon") == "artifact" and not artifact_open:
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine object {oid!r} artifact scope closed")

            # Verify live CONSUMED CONTROL_AUTH bound to exact oid!
            aid = live_obj.get("auth_id")
            if not isinstance(aid, str) or not aid:
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Slow spine object {oid!r} lacks CONTROL_AUTH auth_id")
            if live_obj.get("state") == "AUTHORIZED_SESSION":
                led = local_ledger.get(aid)
                affected = led.get("receipt", {}).get("affected_object_ids", ()) if isinstance(led, dict) else ()
                if (
                    not isinstance(led, dict)
                    or led.get("status") != "CONSUMED"
                    or led.get("bound_target_thread_id") != coordinator.thread_id
                    or oid not in affected
                ):
                    raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Local CONTROL_AUTH {aid!r} not CONSUMED/bound for {oid!r}")
            elif live_obj.get("state") == "AUTHORIZED_CROSS_SESSION":
                cons = consumed_tickets.get(aid)
                if (
                    not isinstance(cons, dict)
                    or cons.get("bound_target_thread_id") != coordinator.thread_id
                    or cons.get("imported_object_id") != oid
                ):
                    raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Cross-session CONTROL_AUTH {aid!r} not CONSUMED/bound for {oid!r}")
                if reg is not None:
                    claim = reg.load_claim(aid)
                    if claim is None or claim.get("status") != "CONSUMED" or claim.get("bound_target_thread_id") != coordinator.thread_id:
                        raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Cross-session claim {aid!r} not CONSUMED")
            else:
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Unexpected slow spine state for {oid!r}")

            # Check optional object lease at dispatch_now_utc
            lease = live_obj.get("object_lease_expires_at_utc")
            if lease is not None and now_dt > _parse_utc(lease):
                return LockReverifyResult(
                    action="REPROJECT_LEASE_EXPIRED",
                    linearized_commit_seq=latest_seq,
                    committed_tip_sha256=latest_sha,
                    detail=f"Object {oid!r} lease expired at {lease}",
                )

            # Verify ticket-bound source provenance & canonical label when registry is configured (P0-W1-R2-1):
            if reg is not None:
                ok_prov, prov_err = _verify_confirmed_object_ticket_and_provenance(
                    obj_id=oid,
                    obj=live_obj,
                    tip=disk_tip,
                    thread_id=coordinator.thread_id,
                    source_registry=reg.source_registry,
                    auth_registry=reg,
                )
                if not ok_prov:
                    raise AuthCommitError(
                        "SOURCE_UNVERIFIED",
                        f"Slow spine source/ticket provenance failed for {oid!r}: {prov_err}",
                    )

        # Channel 2: Fast Working Memory (<uaea.goal_working_memory>)
        # Re-read live trusted Host working_memory_mode under lock!
        live_mode = live_working_memory_mode_fn() if live_working_memory_mode_fn is not None else str(disk_tip.get("working_memory_mode", "off"))
        if disk_tip.get("consumed_ticket_ids") and (
            live_mode != "off"
            or prepared_working_memory_mode != "off"
            or str(disk_tip.get("working_memory_mode", "off")) != "off"
            or bool(projected_working_items)
        ):
            raise ProjectionError(
                "CROSS_SESSION_WORKING_MEMORY_FORBIDDEN",
                "Cross-session imported profile forbids non-'off' working_memory_mode or working_memory wire items",
            )
        if (disk_tip.get("m5_arm") == "B_OFF" or coordinator.m5_arm == "B_OFF") and (
            bool(projected_slow_items) or bool(projected_working_items)
        ):
            raise ProjectionError(
                "M5_B_OFF_PROJECTION_FORBIDDEN",
                "M5 B_OFF profile forbids projecting any Slow Spine or Working Memory items onto wire",
            )
        if (disk_tip.get("m5_arm") in ("B_ON", "B_OFF") or coordinator.m5_arm in ("B_ON", "B_OFF")) and (
            live_mode != "off"
            or prepared_working_memory_mode != "off"
            or str(disk_tip.get("working_memory_mode", "off")) != "off"
            or bool(projected_working_items)
        ):
            raise ProjectionError(
                "M5_WORKING_MEMORY_FORBIDDEN",
                f"M5 profile (arm={disk_tip.get('m5_arm') or coordinator.m5_arm!r}) forbids non-'off' working_memory_mode or working_memory wire items",
            )
        if projected_working_items:
            if live_mode == "off" or live_mode != prepared_working_memory_mode:
                return LockReverifyResult(
                    action="REPROJECT_MODE_CHANGED",
                    linearized_commit_seq=latest_seq,
                    committed_tip_sha256=latest_sha,
                    detail=f"working_memory_mode changed {prepared_working_memory_mode!r} -> {live_mode!r} after lock-free prep",
                )

            max_wm_items = 1 if live_mode == "open_hypotheses" else 2
            if len(projected_working_items) > max_wm_items:
                raise AuthCommitError(
                    "H8_OUTBOUND_PROOF_FAILED",
                    f"Working memory item count {len(projected_working_items)} exceeds cap {max_wm_items} for mode={live_mode!r}",
                )

            allowed_horizons = {"open"} if live_mode == "open_hypotheses" else ({"open", "artifact"} if artifact_open else {"open"})
            if (
                working_memory_body_bytes > MAX_WORKING_MEM_BODY_BYTES
                or working_memory_wire_delta_bytes > MAX_WORKING_MEM_WIRE_DELTA_BYTES
                or total_host_recovery_bytes > max_recovery_bytes
                or len(cf3_budget_trimmed_keys) > 0
            ):
                raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", "Working memory budget invariant violated under lock")

            for item in projected_working_items:
                oid = str(item.get("id") or item.get("object_id"))
                live_obj = objects.get(oid)
                if live_obj is None:
                    raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Working memory object {oid!r} missing")
                if not isinstance(item.get("text"), str) or item["text"] != live_obj.get("text"):
                    raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Working memory text mismatch for {oid!r}")
                item_h = item.get("h") if "h" in item else item.get("lifecycle_horizon")
                if item_h != live_obj.get("lifecycle_horizon"):
                    raise AuthCommitError("H8_OUTBOUND_PROOF_FAILED", f"Working memory horizon mismatch for {oid!r}")
                # Notice: STRICTLY NO object-level CONSUMED CONTROL_AUTH check here (P0-3a Hard Prohibition)!
                if (
                    live_obj.get("source_thread_id") != coordinator.thread_id
                    or live_obj.get("bound_target_thread_id") != coordinator.thread_id
                    or live_obj.get("state") != "UNCONFIRMED_LOCAL"
                    or live_obj.get("projection_eligibility") != "working_reference_visible"
                    or live_obj.get("op") != "head_propose"
                    or live_obj.get("object_type") != "head"
                    or live_obj.get("lifecycle_horizon") not in allowed_horizons
                    or live_obj.get("segment_kind") != "plain_text"
                    or bool(live_obj.get("contains_unresolved_structure"))
                    or live_obj.get("boundary_confidence") != "high"
                ):
                    raise AuthCommitError(
                        "H8_OUTBOUND_PROOF_FAILED",
                        f"Working memory object {oid!r} failed live structural/eligibility verification",
                    )
                if reg is not None:
                    if live_obj.get("origin_proof") is None:
                        raise AuthCommitError("SOURCE_UNVERIFIED", f"Working memory object {oid!r} missing origin_proof")
                    vres = verify_origin_proof(live_obj["origin_proof"], registry=reg.source_registry)
                    if (
                        not vres.verified
                        or vres.authorized_seg_text_or_label != live_obj.get("text")
                        or _sha256_hex(str(live_obj.get("text", "")).encode("utf-8")) != live_obj.get("content_sha256")
                    ):
                        raise AuthCommitError("SOURCE_UNVERIFIED", f"Working memory provenance failed for {oid!r}: {vres.failure_code or 'TEXT_MISMATCH'}")

        return LockReverifyResult(
            action="DISPATCH_OK",
            linearized_commit_seq=latest_seq,
            committed_tip_sha256=latest_sha,
        )

"""HostAuthRegistry, 3-axis Goal state machine, lock-ordered atomic commit, and cross-session binding.

Implements Rev 3-v2 §1, §3, §6 + Rev 3-v3 §1, §3 + Rev 3-v4 §1 (P0-1, P0-3, P1-3):
- Trust-Domain matrix (Domain 1 Same-Host <control_root> supported; Domain 2 fails closed
  UNSUPPORTED_CROSS_HOST_REDEMPTION_SERVICE; Domain 3 offline cross-host single_claim_on_bind
  hard-forbidden OFFLINE_CROSS_HOST_SINGLE_CLAIM_FORBIDDEN; cross-host tickets fail closed in
  single-host build unless explicitly configured pre_pinned_target binding BOTH target_host_id
  and pre_pinned_target_thread_id).
- Physical channel isolation (operator_slash_cmd, explicit_export_manifest, harness_control_rpc
  with verified principal + capability secret; writer_role=="untrusted_sidecar" barred from
  local_auth_ledger, consumed_ticket_ids, and AUTHORIZED_* via SIDE_CHANNEL_AUTH_FORBIDDEN).
- Mint idempotency (auth_id = "auth_" + sha256(mint_idempotency_key)[:32]), origin partition
  ("proposal_approval" vs "operator_direct"), immutable export_intent_digest_sha256, claim-time
  consumption_digest_sha256, separated auth_consumption_expires_at_utc vs object_lease_expires_at_utc,
  and uniform non-plain/ambiguous structural acknowledgment gate across all ops.
- 3-axis orthogonal state model & complete per-op default/transition matrix (constraint_replace
  defaults replacement to session_only and NEVER silently inherits prior cross-session permission).
- Deadlock-free global lock order: <control_root>/commit.lock FIRST -> <profile>/commit.lock SECOND.
- 4-step atomic commit with pre-replace <profile>/commit_intent.json, zero-write EIO -> UNKNOWN,
  AND mandatory lock-guarded cold-startup/reload() reconciliation EVEN WHEN commit_intent.json
  is absent (P0-3b), rolling lagging CLAIMING .claim.json -> CONSUMED and syncing goal-journal.jsonl.
- Dispatch-key vs integrity-tuple binding (INPUT_IDENTITY_MISMATCH / UNKNOWN).
- Two-phase Session B target binding & uaea.cross_session_minimal_bundle.v3 exporter/importer
  (rejecting uaea.research_audit_bundle.v3, 0 B unselected Session A segments).
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import hmac
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .protocol import (
    PROTOCOL_V3_CONTRACT_SHA256,
    PROTOCOL_VERSION,
    AliasSnapshot,
    ProposalValidationResult,
)
from .provenance import (
    HostSourceRegistry,
    SegmentOriginProof,
    assert_no_bundle_path_injection,
    verify_origin_proof,
)
from .segmenter import SEGMENTER_VERSION, SegmentCatalog, SegmentRecord

COMMITTED_TIP_SCHEMA = "uaea.goal_committed_state_tip.v3"
COMMIT_INTENT_SCHEMA = "uaea.goal_commit_intent.v3"
TICKET_SCHEMA = "uaea.control_auth_ticket.v3"
CLAIM_SCHEMA = "uaea.control_auth_claim.v3"
MINT_INDEX_SCHEMA = "uaea.control_auth_mint_index.v3"
MINIMAL_BUNDLE_SCHEMA = "uaea.cross_session_minimal_bundle.v3"
JOURNAL_SCHEMA = "uaea.research_goal_continuity.v1"

ALLOWED_MINT_CHANNELS: frozenset[str] = frozenset(
    {"operator_slash_cmd", "explicit_export_manifest", "harness_control_rpc"}
)
ALLOWED_TARGET_BINDING_MODES: frozenset[str] = frozenset(
    {"same_thread", "pre_pinned_target", "single_claim_on_bind"}
)
ALLOWED_ORIGINS: frozenset[str] = frozenset({"proposal_approval", "operator_direct"})
ALLOWED_TRUST_DOMAINS: frozenset[str] = frozenset(
    {"same_host_shared_control_root", "cross_host_online_service", "cross_host_offline"}
)
ALLOWED_AUTH_OPS: frozenset[str] = frozenset(
    {
        "promote_session",
        "promote_cross_session",
        "constraint_replace",
        "constraint_revoke",
        "head_supersede",
        "head_shelve",
        "shelf_reopen",
        "pin_direct",
    }
)
ALLOWED_PROPAGATION_SCOPES: frozenset[str] = frozenset({"none", "session_only", "single_target_cross_session"})
ALLOWED_AUTH_PROP_SCOPES: frozenset[str] = frozenset({"session_only", "cross_session"})
ALLOWED_WORKING_MEMORY_MODES: frozenset[str] = frozenset({"off", "open_hypotheses", "soft_reference"})
ALLOWED_M5_ARMS: frozenset[str | None] = frozenset({None, "B_ON", "B_OFF"})


def _require_strict_bool(val: Any, field_name: str) -> bool:
    if type(val) is not bool:
        raise AuthCommitError(
            "INVALID_BOOLEAN_FLAG",
            f"{field_name} must be strict bool, got {type(val).__name__} ({val!r})",
        )
    return val


class AuthCommitError(RuntimeError):
    """Fail-closed authorization, CAS, or commit-durability error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CommitStorageIO:
    """POSIX file/dir I/O primitives with explicit phase names for deterministic EIO fault injection."""

    def write_and_fsync_file(self, path: Path, data: bytes, *, phase: str) -> None:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("Short write")
                written += n
            self.fsync_fd(fd, phase=phase)
        finally:
            os.close(fd)

    def fsync_existing_file(self, path: Path, *, phase: str) -> None:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            self.fsync_fd(fd, phase=phase)
        finally:
            os.close(fd)

    def fsync_fd(self, fd: int, *, phase: str) -> None:
        os.fsync(fd)

    def replace(self, src: Path, dst: Path, *, phase: str) -> None:
        os.replace(str(src), str(dst))

    def unlink(self, path: Path, *, phase: str) -> None:
        os.unlink(str(path))

    def fsync_dir(self, directory: Path, *, phase: str) -> None:
        dir_fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def after_claim_before_tip_replace(self, auth_id: str) -> None:
        """Hook invoked immediately after durable CLAIMING write and before tip os.replace."""
        return None


@dataclass(frozen=True)
class ControlCaller:
    channel: str
    principal: str
    capability_secret: str | None = None


@dataclass(frozen=True)
class AuthTicketRequest:
    origin: str  # "proposal_approval" | "operator_direct"
    pending_request_id: str | None
    proposal_sha256: str | None
    authorized_op: str
    target_object_type: str  # "head" | "constraint" | "shelf"
    target_object_id: str
    target_version_sha256: str | None
    target_content_sha256: str | None
    replacement_candidate_id: str | None
    replacement_version_sha256: str | None
    replacement_content_sha256: str | None
    operator_canonical_label: str | None
    source_provenance_sha256: str | None
    acknowledge_non_plain_or_ambiguous_source: bool
    acknowledged_structural_parent_id: str | None
    authorized_propagation_scope: str  # "session_only" | "cross_session"
    source_thread_id: str
    target_binding_mode: str  # "same_thread" | "pre_pinned_target" | "single_claim_on_bind"
    pre_pinned_target_thread_id: str | None
    minted_at_utc: str
    auth_consumption_expires_at_utc: str
    object_lease_expires_at_utc: str | None
    mint_idempotency_key: str
    trust_domain: str = "same_host_shared_control_root"
    target_host_id: str | None = None
    ed25519_signature_hex: str | None = None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _parse_utc(ts: str) -> datetime:
    if not isinstance(ts, str) or not ts:
        raise AuthCommitError("INVALID_TIMESTAMP", f"Invalid UTC timestamp: {ts!r}")
    norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def derive_auth_id(mint_idempotency_key: str) -> str:
    if not isinstance(mint_idempotency_key, str) or not mint_idempotency_key:
        raise AuthCommitError("INVALID_MINT_IDEMPOTENCY_KEY", "mint_idempotency_key must be non-empty str")
    return "auth_" + _sha256_hex(mint_idempotency_key.encode("utf-8"))[:32]


def derive_object_id(seed: str) -> str:
    """Produce exact 39-char goal-candidate:<24hex> identifier matching P1-1 byte math."""
    return "goal-candidate:" + _sha256_hex(seed.encode("utf-8"))[:24]


def compute_export_intent_digest(fields: Mapping[str, Any]) -> str:
    """Compute immutable Rev 3-v2 §1.3 export_intent_digest_sha256."""
    op_label = fields.get("operator_canonical_label")
    op_label_sha = _sha256_hex(op_label.encode("utf-8")) if isinstance(op_label, str) else None
    payload = {
        "origin": fields["origin"],
        "pending_request_id": fields["pending_request_id"],
        "proposal_sha256": fields["proposal_sha256"],
        "authorized_op": fields["authorized_op"],
        "target_object_type": fields["target_object_type"],
        "target_object_id": fields["target_object_id"],
        "target_version_sha256": fields["target_version_sha256"],
        "target_content_sha256": fields["target_content_sha256"],
        "replacement_candidate_id": fields["replacement_candidate_id"],
        "replacement_version_sha256": fields["replacement_version_sha256"],
        "replacement_content_sha256": fields["replacement_content_sha256"],
        "operator_canonical_label": op_label,
        "operator_label_sha256": op_label_sha,
        "source_provenance_sha256": fields["source_provenance_sha256"],
        "acknowledge_non_plain_or_ambiguous_source": _require_strict_bool(
            fields["acknowledge_non_plain_or_ambiguous_source"],
            "acknowledge_non_plain_or_ambiguous_source",
        ),
        "acknowledged_structural_parent_id": fields["acknowledged_structural_parent_id"],
        "authorized_propagation_scope": fields["authorized_propagation_scope"],
        "source_thread_id": fields["source_thread_id"],
        "target_binding_mode": fields["target_binding_mode"],
        "pre_pinned_target_thread_id": fields["pre_pinned_target_thread_id"],
        "minted_at_utc": fields["minted_at_utc"],
        "auth_consumption_expires_at_utc": fields["auth_consumption_expires_at_utc"],
        "object_lease_expires_at_utc": fields["object_lease_expires_at_utc"],
        "mint_idempotency_key": fields["mint_idempotency_key"],
    }
    if fields.get("trust_domain") and fields["trust_domain"] != "same_host_shared_control_root":
        payload["trust_domain"] = fields["trust_domain"]
        payload["target_host_id"] = fields.get("target_host_id")
    return _sha256_hex(_canonical_json_bytes(payload))


def compute_consumption_digest(export_intent_digest_sha256: str, bound_target_thread_id: str) -> str:
    return _sha256_hex(f"{export_intent_digest_sha256}:{bound_target_thread_id}".encode("utf-8"))


def compute_tip_sha256(tip: Mapping[str, Any]) -> str:
    body = {k: v for k, v in tip.items() if k != "tip_sha256"}
    return _sha256_hex(_canonical_json_bytes(body))


def compute_intent_sha256(intent: Mapping[str, Any]) -> str:
    body = {k: v for k, v in intent.items() if k != "intent_sha256"}
    return _sha256_hex(_canonical_json_bytes(body))


def compute_object_version_sha256(obj: Mapping[str, Any]) -> str:
    body = {k: v for k, v in obj.items() if k != "version_sha256"}
    return _sha256_hex(_canonical_json_bytes(body))


def _is_forbidden_target_token(val: str | None) -> bool:
    if val is None:
        return False
    low = val.strip().lower()
    return low in ("", "global", "*", "all", "any")


def _check_non_plain_structural_gate(
    *,
    seg_metas: Sequence[Mapping[str, Any]],
    acknowledge_non_plain_or_ambiguous_source: bool,
    acknowledged_structural_parent_id: str | None,
) -> None:
    """Enforce Rev 3-v2 §4.2 uniform structural acknowledgment gate across ALL intra/cross-session ops."""
    ack_bool = _require_strict_bool(
        acknowledge_non_plain_or_ambiguous_source,
        "acknowledge_non_plain_or_ambiguous_source",
    )
    for meta in seg_metas:
        seg_kind = meta.get("segment_kind", "plain_text")
        unresolved = bool(meta.get("contains_unresolved_structure", False))
        conf = meta.get("boundary_confidence", "high")
        needs_ack = (seg_kind != "plain_text") or unresolved or (conf == "ambiguous")
        if needs_ack:
            if ack_bool is not True:
                raise AuthCommitError(
                    "AMBIGUOUS_OR_QUOTED_SOURCE_UNACKNOWLEDGED",
                    f"Segment {meta.get('seg_id')!r} (kind={seg_kind}, conf={conf}, unresolved={unresolved}) "
                    "requires acknowledge_non_plain_or_ambiguous_source=True",
                )
            if acknowledged_structural_parent_id != meta.get("structural_parent_id"):
                raise AuthCommitError(
                    "AMBIGUOUS_OR_QUOTED_SOURCE_UNACKNOWLEDGED",
                    f"acknowledged_structural_parent_id {acknowledged_structural_parent_id!r} != "
                    f"segment structural_parent_id {meta.get('structural_parent_id')!r}",
                )


def _is_seg_plain_high(seg: SegmentRecord | Mapping[str, Any]) -> bool:
    if isinstance(seg, SegmentRecord):
        return (
            seg.segment_kind == "plain_text"
            and (not seg.contains_unresolved_structure)
            and seg.boundary_confidence == "high"
        )
    return (
        seg.get("segment_kind") == "plain_text"
        and (not bool(seg.get("contains_unresolved_structure")))
        and seg.get("boundary_confidence") == "high"
    )


def _journal_row_digest(row_without_sha: Mapping[str, Any]) -> str:
    """Match harness.goal_integration.digest / goal_continuity.py canonical SHA-256."""
    return _sha256_hex(json.dumps(row_without_sha, ensure_ascii=False, sort_keys=True).encode("utf-8"))


@contextlib.contextmanager
def acquire_commit_locks(
    *,
    control_root: Path | None,
    profile_dir: Path | None,
    need_control_lock: bool,
) -> Iterator[None]:
    """Deadlock-free global lock order: <control_root>/commit.lock FIRST -> <profile>/commit.lock SECOND."""
    fds: list[int] = []
    try:
        if need_control_lock:
            if control_root is None:
                raise AuthCommitError("MISSING_CONTROL_ROOT", "control_root required for cross-session lock")
            control_root.mkdir(parents=True, exist_ok=True)
            c_fd = os.open(str(control_root / "commit.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(c_fd, fcntl.LOCK_EX)
            fds.append(c_fd)
        if profile_dir is not None:
            profile_dir.mkdir(parents=True, exist_ok=True)
            p_fd = os.open(str(profile_dir / "commit.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(p_fd, fcntl.LOCK_EX)
            fds.append(p_fd)
        yield
    finally:
        for fd in reversed(fds):
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _validate_ticket_request_fields(req: AuthTicketRequest) -> dict[str, Any]:
    if req.trust_domain not in ALLOWED_TRUST_DOMAINS:
        raise AuthCommitError("INVALID_TRUST_DOMAIN", f"Unsupported trust_domain: {req.trust_domain!r}")
    if req.trust_domain == "cross_host_online_service":
        raise AuthCommitError(
            "UNSUPPORTED_CROSS_HOST_REDEMPTION_SERVICE",
            "Cross-host online redemption service is out of scope for v3 single-host build",
        )
    if req.trust_domain == "cross_host_offline" and req.target_binding_mode == "single_claim_on_bind":
        raise AuthCommitError(
            "OFFLINE_CROSS_HOST_SINGLE_CLAIM_FORBIDDEN",
            "Offline cross-host single_claim_on_bind is hard-forbidden; use pre_pinned_target",
        )
    if req.origin not in ALLOWED_ORIGINS:
        raise AuthCommitError("PROPOSAL_BINDING_MISMATCH", f"Unknown origin: {req.origin!r}")
    if req.origin == "proposal_approval":
        if not req.pending_request_id or not req.proposal_sha256:
            raise AuthCommitError(
                "PROPOSAL_BINDING_MISMATCH",
                "origin=='proposal_approval' requires non-null pending_request_id and proposal_sha256",
            )
    else:
        if req.pending_request_id is not None or req.proposal_sha256 is not None:
            raise AuthCommitError(
                "PROPOSAL_BINDING_MISMATCH",
                "origin=='operator_direct' requires pending_request_id===None and proposal_sha256===None",
            )
    if req.authorized_op not in ALLOWED_AUTH_OPS:
        raise AuthCommitError("INVALID_AUTHORIZED_OP", f"Unsupported authorized_op: {req.authorized_op!r}")
    if req.authorized_propagation_scope not in ALLOWED_AUTH_PROP_SCOPES:
        raise AuthCommitError(
            "INVALID_PROPAGATION_SCOPE", f"Unsupported authorized_propagation_scope: {req.authorized_propagation_scope!r}"
        )
    if req.target_binding_mode not in ALLOWED_TARGET_BINDING_MODES:
        raise AuthCommitError("INVALID_TARGET_BINDING_MODE", f"Unsupported target_binding_mode: {req.target_binding_mode!r}")
    if _is_forbidden_target_token(req.source_thread_id):
        raise AuthCommitError("GLOBAL_OR_WILDCARD_TARGET_FORBIDDEN", "Invalid source_thread_id")
    if req.target_binding_mode == "pre_pinned_target":
        if not req.pre_pinned_target_thread_id or _is_forbidden_target_token(req.pre_pinned_target_thread_id):
            raise AuthCommitError("GLOBAL_OR_WILDCARD_TARGET_FORBIDDEN", "pre_pinned_target requires concrete target_thread_id")
    elif req.pre_pinned_target_thread_id is not None and _is_forbidden_target_token(req.pre_pinned_target_thread_id):
        raise AuthCommitError("GLOBAL_OR_WILDCARD_TARGET_FORBIDDEN", "Wildcard pre_pinned_target_thread_id forbidden")

    # Parse timestamps strictly
    minted_dt = _parse_utc(req.minted_at_utc)
    exp_dt = _parse_utc(req.auth_consumption_expires_at_utc)
    if exp_dt < minted_dt:
        raise AuthCommitError("INVALID_TIMESTAMP", "auth_consumption_expires_at_utc precedes minted_at_utc")
    if req.object_lease_expires_at_utc is not None:
        _parse_utc(req.object_lease_expires_at_utc)

    op_label_sha = (
        _sha256_hex(req.operator_canonical_label.encode("utf-8"))
        if isinstance(req.operator_canonical_label, str)
        else None
    )
    record: dict[str, Any] = {
        "schema": TICKET_SCHEMA,
        "protocol_version": PROTOCOL_VERSION,
        "auth_id": derive_auth_id(req.mint_idempotency_key),
        "origin": req.origin,
        "pending_request_id": req.pending_request_id,
        "proposal_sha256": req.proposal_sha256,
        "authorized_op": req.authorized_op,
        "target_object_type": req.target_object_type,
        "target_object_id": req.target_object_id,
        "target_version_sha256": req.target_version_sha256,
        "target_content_sha256": req.target_content_sha256,
        "replacement_candidate_id": req.replacement_candidate_id,
        "replacement_version_sha256": req.replacement_version_sha256,
        "replacement_content_sha256": req.replacement_content_sha256,
        "operator_canonical_label": req.operator_canonical_label,
        "operator_label_sha256": op_label_sha,
        "source_provenance_sha256": req.source_provenance_sha256,
        "acknowledge_non_plain_or_ambiguous_source": _require_strict_bool(
            req.acknowledge_non_plain_or_ambiguous_source,
            "acknowledge_non_plain_or_ambiguous_source",
        ),
        "acknowledged_structural_parent_id": req.acknowledged_structural_parent_id,
        "authorized_propagation_scope": req.authorized_propagation_scope,
        "source_thread_id": req.source_thread_id,
        "target_binding_mode": req.target_binding_mode,
        "pre_pinned_target_thread_id": req.pre_pinned_target_thread_id,
        "minted_at_utc": req.minted_at_utc,
        "auth_consumption_expires_at_utc": req.auth_consumption_expires_at_utc,
        "object_lease_expires_at_utc": req.object_lease_expires_at_utc,
        "mint_idempotency_key": req.mint_idempotency_key,
        "trust_domain": req.trust_domain,
        "target_host_id": req.target_host_id,
        "ed25519_signature_hex": req.ed25519_signature_hex,
    }
    record["export_intent_digest_sha256"] = compute_export_intent_digest(record)
    return record


class HostAuthRegistry:
    """Authoritative out-of-profile control trust root at <control_root>/tickets/ + mint_index.json."""

    def __init__(
        self,
        control_root: Path | str,
        *,
        rpc_capability_secret: str | None = None,
        allowed_rpc_principals: frozenset[str] = frozenset({"uaea_harness"}),
        local_trusted_host_id: str = "local-single-host",
        allow_cross_host_offline_pre_pinned: bool = False,
        offline_ed25519_verifier: Callable[[bytes, str], bool] | None = None,
        io: CommitStorageIO | None = None,
    ) -> None:
        self.control_root = Path(control_root)
        self.tickets_dir = self.control_root / "tickets"
        self.mint_index_path = self.control_root / "mint_index.json"
        self.rpc_capability_secret = rpc_capability_secret
        self.allowed_rpc_principals = allowed_rpc_principals
        self.local_trusted_host_id = local_trusted_host_id
        self.allow_cross_host_offline_pre_pinned = allow_cross_host_offline_pre_pinned
        self.offline_ed25519_verifier = offline_ed25519_verifier
        self.io = io or CommitStorageIO()
        self.source_registry = HostSourceRegistry(self.control_root)

    def authorize_caller(self, caller: ControlCaller) -> None:
        if not isinstance(caller, ControlCaller) or caller.channel not in ALLOWED_MINT_CHANNELS:
            raise AuthCommitError(
                "UNAUTHORIZED_CONTROL_CALLER",
                f"Channel {getattr(caller, 'channel', None)!r} cannot mint CONTROL_AUTH",
            )
        if not caller.principal:
            raise AuthCommitError("UNAUTHORIZED_CONTROL_CALLER", "Missing caller principal")
        if caller.channel == "harness_control_rpc":
            if (
                not self.rpc_capability_secret
                or not isinstance(caller.capability_secret, str)
                or caller.principal not in self.allowed_rpc_principals
                or not hmac.compare_digest(caller.capability_secret, self.rpc_capability_secret)
            ):
                raise AuthCommitError("UNAUTHORIZED_CONTROL_CALLER", "Invalid harness_control_rpc principal or secret")

    def ticket_path(self, auth_id: str) -> Path:
        return self.tickets_dir / f"{auth_id}.ticket.json"

    def claim_path(self, auth_id: str) -> Path:
        return self.tickets_dir / f"{auth_id}.claim.json"

    def _load_mint_index(self) -> dict[str, Any]:
        if not self.mint_index_path.exists():
            return {"schema": MINT_INDEX_SCHEMA, "protocol_version": PROTOCOL_VERSION, "by_idempotency_key": {}}
        return json.loads(self.mint_index_path.read_text(encoding="utf-8"))

    def _save_mint_index_locked(self, data: dict[str, Any]) -> None:
        self.control_root.mkdir(parents=True, exist_ok=True)
        tmp = self.control_root / f"mint_index.json.tmp.{os.getpid()}"
        self.io.write_and_fsync_file(tmp, _canonical_json_bytes(data) + b"\n", phase="ticket")
        self.io.replace(tmp, self.mint_index_path, phase="ticket")
        self.io.fsync_dir(self.control_root, phase="ticket_dir")

    def mint_cross_session_ticket(
        self,
        *,
        caller: ControlCaller,
        request: AuthTicketRequest,
        _already_locked: bool = False,
    ) -> dict[str, Any]:
        """Mint immutable cross-session ticket in <control_root>/tickets/ with idempotent retry protection."""
        self.authorize_caller(caller)
        if request.trust_domain == "cross_host_offline" and not self.allow_cross_host_offline_pre_pinned:
            raise AuthCommitError(
                "UNSUPPORTED_CROSS_HOST_TICKET_IN_SINGLE_HOST_BUILD",
                "Cross-host tickets fail closed in single-host v3 build",
            )
        ticket = _validate_ticket_request_fields(request)
        ticket["minted_by_channel"] = caller.channel
        ticket["minted_by_principal"] = caller.principal
        auth_id = ticket["auth_id"]

        def _do_mint() -> dict[str, Any]:
            self.tickets_dir.mkdir(parents=True, exist_ok=True)
            tpath = self.ticket_path(auth_id)
            mindex = self._load_mint_index()
            existing_digest = mindex["by_idempotency_key"].get(request.mint_idempotency_key)
            if existing_digest is not None or tpath.exists():
                if not tpath.exists():
                    raise AuthCommitError("MINT_IDEMPOTENCY_KEY_CONFLICT", f"Index exists without ticket for {auth_id}")
                existing = json.loads(tpath.read_text(encoding="utf-8"))
                if existing.get("export_intent_digest_sha256") == ticket["export_intent_digest_sha256"]:
                    return existing
                raise AuthCommitError(
                    "MINT_IDEMPOTENCY_KEY_CONFLICT",
                    f"mint_idempotency_key already bound to different export_intent_digest_sha256 ({auth_id})",
                )
            tmp = self.tickets_dir / f"{auth_id}.ticket.json.tmp.{os.getpid()}"
            self.io.write_and_fsync_file(tmp, _canonical_json_bytes(ticket) + b"\n", phase="ticket")
            self.io.replace(tmp, tpath, phase="ticket")
            self.io.fsync_dir(self.tickets_dir, phase="ticket_dir")
            mindex["by_idempotency_key"][request.mint_idempotency_key] = ticket["export_intent_digest_sha256"]
            self._save_mint_index_locked(mindex)
            return ticket

        if _already_locked:
            return _do_mint()
        with acquire_commit_locks(control_root=self.control_root, profile_dir=None, need_control_lock=True):
            return _do_mint()

    def verify_trust_domain_ticket(
        self,
        *,
        ticket: Mapping[str, Any],
        bound_target_thread_id: str,
    ) -> None:
        """Enforce Rev 3-v3 §1 P0-1 Trust-Domain matrix."""
        td = ticket.get("trust_domain", "same_host_shared_control_root")
        mode = ticket.get("target_binding_mode")
        if td == "cross_host_online_service":
            raise AuthCommitError(
                "UNSUPPORTED_CROSS_HOST_REDEMPTION_SERVICE",
                "Cross-host online redemption service not supported in v3 single-host build",
            )
        if td == "cross_host_offline":
            if mode == "single_claim_on_bind":
                raise AuthCommitError(
                    "OFFLINE_CROSS_HOST_SINGLE_CLAIM_FORBIDDEN",
                    "Offline cross-host single_claim_on_bind is hard-forbidden",
                )
            if not self.allow_cross_host_offline_pre_pinned:
                raise AuthCommitError(
                    "UNSUPPORTED_CROSS_HOST_TICKET_IN_SINGLE_HOST_BUILD",
                    "Cross-host ticket rejected in single-host build",
                )
            if mode != "pre_pinned_target":
                raise AuthCommitError("OFFLINE_CROSS_HOST_SINGLE_CLAIM_FORBIDDEN", "Offline cross-host requires pre_pinned_target")
            if not ticket.get("target_host_id") or ticket.get("target_host_id") != self.local_trusted_host_id:
                raise AuthCommitError(
                    "CROSS_HOST_TARGET_HOST_MISMATCH",
                    f"target_host_id {ticket.get('target_host_id')!r} != local_trusted_host_id {self.local_trusted_host_id!r}",
                )
            if ticket.get("pre_pinned_target_thread_id") != bound_target_thread_id:
                raise AuthCommitError(
                    "PRE_PINNED_TARGET_MISMATCH",
                    f"pre_pinned_target_thread_id {ticket.get('pre_pinned_target_thread_id')!r} != {bound_target_thread_id!r}",
                )
            sig = ticket.get("ed25519_signature_hex")
            if self.offline_ed25519_verifier is None or not isinstance(sig, str) or not sig:
                raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", "Missing out-of-band Ed25519 verifier/signature")
            if not self.offline_ed25519_verifier(ticket["export_intent_digest_sha256"].encode("utf-8"), sig):
                raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", "Invalid Ed25519 ticket signature")
            return
        if td != "same_host_shared_control_root":
            raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", f"Unknown trust_domain: {td!r}")
        if mode == "pre_pinned_target" and ticket.get("pre_pinned_target_thread_id") != bound_target_thread_id:
            raise AuthCommitError(
                "PRE_PINNED_TARGET_MISMATCH",
                f"pre_pinned_target_thread_id {ticket.get('pre_pinned_target_thread_id')!r} != {bound_target_thread_id!r}",
            )

    def load_trusted_ticket(self, auth_id: str) -> dict[str, Any]:
        tpath = self.ticket_path(auth_id)
        if not tpath.is_file():
            raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", f"Ticket {auth_id!r} not found in Host control_root")
        data = json.loads(tpath.read_text(encoding="utf-8"))
        if data.get("schema") != TICKET_SCHEMA or data.get("auth_id") != auth_id:
            raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", f"Corrupt ticket {auth_id!r}")
        _require_strict_bool(
            data.get("acknowledge_non_plain_or_ambiguous_source"),
            "acknowledge_non_plain_or_ambiguous_source",
        )
        if compute_export_intent_digest(data) != data.get("export_intent_digest_sha256"):
            raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", f"Digest tampered in ticket {auth_id!r}")
        return data

    def load_claim(self, auth_id: str) -> dict[str, Any] | None:
        cpath = self.claim_path(auth_id)
        if not cpath.exists():
            return None
        return json.loads(cpath.read_text(encoding="utf-8"))

    def write_claim_locked(self, auth_id: str, claim: dict[str, Any], *, phase: str) -> None:
        self.tickets_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.tickets_dir / f"{auth_id}.claim.json.tmp.{os.getpid()}"
        self.io.write_and_fsync_file(tmp, _canonical_json_bytes(claim) + b"\n", phase=phase)
        self.io.replace(tmp, self.claim_path(auth_id), phase=phase)
        self.io.fsync_dir(self.tickets_dir, phase="ticket_dir")


class ProfileCommitCoordinator:
    """Authoritative v3 profile state coordinator with 4-step commit_intent.json & P0-3b cold recovery."""

    def __init__(
        self,
        profile_dir: Path | str,
        *,
        thread_id: str,
        auth_registry: HostAuthRegistry | None = None,
        working_memory_mode: str = "off",
        m5_arm: str | None = None,
        io: CommitStorageIO | None = None,
    ) -> None:
        if working_memory_mode not in ALLOWED_WORKING_MEMORY_MODES:
            raise AuthCommitError("INVALID_WORKING_MEMORY_MODE", f"Unknown mode: {working_memory_mode!r}")
        if m5_arm not in ALLOWED_M5_ARMS:
            raise AuthCommitError("INVALID_M5_ARM", f"Unsupported m5_arm: {m5_arm!r}")
        if m5_arm in ("B_ON", "B_OFF") and working_memory_mode != "off":
            raise AuthCommitError(
                "M5_WORKING_MEMORY_FORBIDDEN",
                f"M5 arm {m5_arm!r} strictly requires working_memory_mode=='off'",
            )
        self.profile_dir = Path(profile_dir)
        self.thread_id = thread_id
        self.auth_registry = auth_registry
        self.working_memory_mode = working_memory_mode
        self.m5_arm = m5_arm
        self.io = io or (auth_registry.io if auth_registry is not None else CommitStorageIO())

        self.tip_path = self.profile_dir / "committed_state_tip.json"
        self.intent_path = self.profile_dir / "commit_intent.json"
        self.journal_path = self.profile_dir / "goal-journal.jsonl"

        self.status: str = "READY"  # "READY" | "UNKNOWN"
        self.poison_reason: str | None = None
        self.commit_seq: int = 0
        self.tip_sha256: str = ""
        self._cached_tip: dict[str, Any] | None = None

    def _control_root(self) -> Path | None:
        return self.auth_registry.control_root if self.auth_registry is not None else None

    def _require_not_unknown(self) -> None:
        if self.status != "READY":
            raise AuthCommitError(
                "POISONED_IO_UNKNOWN",
                f"Coordinator in UNKNOWN state ({self.poison_reason}); writes and outbound projections blocked until cold reload()",
            )

    def _enter_unknown(self, reason: str) -> None:
        self.status = "UNKNOWN"
        self.poison_reason = reason

    def _make_initial_tip(self) -> dict[str, Any]:
        tip: dict[str, Any] = {
            "schema": COMMITTED_TIP_SCHEMA,
            "protocol_version": PROTOCOL_VERSION,
            "thread_id": self.thread_id,
            "working_memory_mode": self.working_memory_mode,
            "m5_arm": self.m5_arm,
            "active_turn_id": None,
            "turn_seq": 0,
            "artifact_scope_open": True,
            "commit_seq": 0,
            "objects": {},
            "pending_requests": {},
            "local_auth_ledger": {},
            "mint_idempotency_index": {},
            "consumed_ticket_ids": {},
            "idempotency_index": {},
            "dispatch_registry": {},
            "journal_events": [],
        }
        tip["tip_sha256"] = compute_tip_sha256(tip)
        return tip

    def _has_existing_profile_state_without_tip(self) -> bool:
        if self.journal_path.exists() or self.intent_path.exists():
            return True
        if self.profile_dir.is_dir():
            for entry in self.profile_dir.iterdir():
                name = entry.name
                if name.startswith("committed_state_tip.json.tmp.") and not name.startswith("committed_state_tip.json.tmp.init."):
                    return True
                if name.startswith("goal-journal.jsonl") or name.startswith("commit_intent.json"):
                    return True
        return False

    def _load_and_verify_disk_tip(self) -> dict[str, Any]:
        if not self.tip_path.exists():
            if self._has_existing_profile_state_without_tip():
                raise AuthCommitError(
                    "MISSING_COMMITTED_TIP_WITH_EXISTING_STATE",
                    "committed_state_tip.json is missing while existing goal-journal.jsonl or commit state exists; refusing to reset seq=0",
                )
            return self._make_initial_tip()
        raw = self.tip_path.read_bytes()
        tip = json.loads(raw.decode("utf-8", errors="strict"))
        if not isinstance(tip, dict) or tip.get("schema") != COMMITTED_TIP_SCHEMA:
            raise AuthCommitError("COMMITTED_TIP_INTEGRITY_VIOLATION", "Invalid committed_state_tip.json schema")
        if type(tip.get("protocol_version")) is not int or tip["protocol_version"] != PROTOCOL_VERSION:
            raise AuthCommitError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "Tip missing protocol_version == 3")
        expected = compute_tip_sha256(tip)
        if tip.get("tip_sha256") != expected:
            raise AuthCommitError("COMMITTED_TIP_INTEGRITY_VIOLATION", "committed_state_tip.json tip_sha256 mismatch")
        disk_tid = tip.get("thread_id")
        if not isinstance(disk_tid, str) or not disk_tid or disk_tid != self.thread_id:
            raise AuthCommitError(
                "THREAD_ID_MISMATCH",
                f"committed_state_tip.json thread_id {disk_tid!r} != coordinator thread_id {self.thread_id!r}",
            )
        disk_arm = tip.get("m5_arm")
        if disk_arm not in ALLOWED_M5_ARMS:
            raise AuthCommitError("COMMITTED_TIP_INTEGRITY_VIOLATION", f"Invalid m5_arm in tip: {disk_arm!r}")
        if self.m5_arm is not None and disk_arm is not None and disk_arm != self.m5_arm:
            raise AuthCommitError(
                "M5_ARM_MISMATCH",
                f"committed_state_tip.json m5_arm {disk_arm!r} != coordinator m5_arm {self.m5_arm!r}",
            )
        if (disk_arm in ("B_ON", "B_OFF") or self.m5_arm in ("B_ON", "B_OFF")) and str(tip.get("working_memory_mode", "off")) != "off":
            raise AuthCommitError(
                "M5_WORKING_MEMORY_FORBIDDEN",
                f"M5 profile (arm={disk_arm or self.m5_arm!r}) has non-'off' working_memory_mode={tip.get('working_memory_mode')!r}",
            )
        if (disk_arm == "B_OFF" or self.m5_arm == "B_OFF") and bool(tip.get("consumed_ticket_ids")):
            raise AuthCommitError(
                "M5_B_OFF_IMPORT_FORBIDDEN",
                "M5 B_OFF profile forbids carrying cross-session consumed_ticket_ids",
            )
        return tip

    def _sync_derived_journal_locked(self, tip: Mapping[str, Any], *, phase: str = "journal") -> None:
        """Deterministically derive <profile>/goal-journal.jsonl from committed_state_tip.json."""
        rows: list[bytes] = []
        previous = ""

        def _append(kind: str, payload: Mapping[str, Any], seq: int) -> None:
            nonlocal previous
            row: dict[str, Any] = {
                "schema": JOURNAL_SCHEMA,
                "seq": seq,
                "previous_sha256": previous,
                "kind": kind,
                "payload": dict(payload),
            }
            row["sha256"] = _journal_row_digest(row)
            previous = row["sha256"]
            rows.append((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))

        _append(
            "INIT",
            {
                "protocol_version": PROTOCOL_VERSION,
                "thread_id": tip["thread_id"],
                "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
                "segmenter_version": SEGMENTER_VERSION,
            },
            1,
        )
        for idx, ev in enumerate(tip.get("journal_events", []), start=2):
            if type(ev.get("protocol_version")) is not int or ev["protocol_version"] != PROTOCOL_VERSION:
                raise AuthCommitError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "Journal event missing protocol_version == 3")
            _append("EVENT", ev, idx)

        tmp_j = self.profile_dir / f"goal-journal.jsonl.tmp.{os.getpid()}"
        self.io.write_and_fsync_file(tmp_j, b"".join(rows), phase=phase)
        self.io.replace(tmp_j, self.journal_path, phase=phase)

    def _reconcile_cross_session_claims_locked(
        self,
        tip: Mapping[str, Any],
        *,
        is_recovery: bool,
    ) -> bool:
        """Roll any lagging CLAIMING .claim.json forward to CONSUMED for tickets in consumed_ticket_ids."""
        consumed_map = tip.get("consumed_ticket_ids", {})
        if not consumed_map:
            return False
        if self.auth_registry is None:
            raise AuthCommitError("COMMIT_STATE_UNKNOWN", "consumed_ticket_ids present without HostAuthRegistry")
        touched_tickets = False
        idem_index = tip.get("idempotency_index", {})
        for auth_id, entry in consumed_map.items():
            # Support both rich dict entry and strict cross-field verification against tip & .claim.json
            bound_tid = entry["bound_target_thread_id"] if isinstance(entry, dict) else entry
            expected_cons_digest = entry.get("consumption_digest_sha256") if isinstance(entry, dict) else None
            entry_idem_key = entry.get("idempotency_key") if isinstance(entry, dict) else None
            entry_commit_seq = entry.get("commit_seq") if isinstance(entry, dict) else None
            if bound_tid != tip.get("thread_id"):
                raise AuthCommitError(
                    "COMMITTED_TIP_INTEGRITY_VIOLATION",
                    f"Consumed ticket {auth_id} bound_target_thread_id {bound_tid!r} != tip thread_id {tip.get('thread_id')!r}",
                )
            ticket = self.auth_registry.load_trusted_ticket(auth_id)
            claim = self.auth_registry.load_claim(auth_id)
            calc_cons_digest = compute_consumption_digest(ticket["export_intent_digest_sha256"], bound_tid)
            if expected_cons_digest is not None and expected_cons_digest != calc_cons_digest:
                raise AuthCommitError("COMMITTED_TIP_INTEGRITY_VIOLATION", f"Consumption digest mismatch for {auth_id}")
            if isinstance(entry, dict):
                if not isinstance(entry_idem_key, str) or not entry_idem_key:
                    raise AuthCommitError("COMMITTED_TIP_INTEGRITY_VIOLATION", f"Missing idempotency_key in consumed_ticket_ids for {auth_id}")
                if type(entry_commit_seq) is not int or entry_commit_seq <= 0:
                    raise AuthCommitError("COMMITTED_TIP_INTEGRITY_VIOLATION", f"Invalid commit_seq in consumed_ticket_ids for {auth_id}")
                idem_rec = idem_index.get(entry_idem_key) if isinstance(idem_index, Mapping) else None
                if (
                    not isinstance(idem_rec, Mapping)
                    or idem_rec.get("auth_id") != auth_id
                    or idem_rec.get("consumption_digest_sha256") != calc_cons_digest
                    or idem_rec.get("commit_seq") != entry_commit_seq
                ):
                    raise AuthCommitError(
                        "COMMITTED_TIP_INTEGRITY_VIOLATION",
                        f"idempotency_index mismatch for consumed ticket {auth_id} ({entry_idem_key!r})",
                    )
            resolved_commit_seq = entry_commit_seq if type(entry_commit_seq) is int else int(tip["commit_seq"])
            if claim is None:
                if is_recovery:
                    raise AuthCommitError("COMMIT_STATE_UNKNOWN", f"Missing claim file for consumed ticket {auth_id}")
                claim = {
                    "schema": CLAIM_SCHEMA,
                    "protocol_version": PROTOCOL_VERSION,
                    "auth_id": auth_id,
                    "bound_target_thread_id": bound_tid,
                    "consumption_digest_sha256": calc_cons_digest,
                    "idempotency_key": entry_idem_key,
                    "status": "CONSUMED",
                    "commit_seq": resolved_commit_seq,
                }
                self.auth_registry.write_claim_locked(auth_id, claim, phase="claim_consumed")
                touched_tickets = True
            else:
                if (
                    not isinstance(claim, Mapping)
                    or claim.get("schema") != CLAIM_SCHEMA
                    or type(claim.get("protocol_version")) is not int
                    or claim["protocol_version"] != PROTOCOL_VERSION
                    or claim.get("auth_id") != auth_id
                    or claim.get("bound_target_thread_id") != bound_tid
                    or claim.get("consumption_digest_sha256") != calc_cons_digest
                    or not isinstance(claim.get("idempotency_key"), str)
                    or not claim.get("idempotency_key")
                    or (entry_idem_key is not None and claim.get("idempotency_key") != entry_idem_key)
                ):
                    raise AuthCommitError(
                        "COMMITTED_TIP_INTEGRITY_VIOLATION",
                        f"Claim file metadata for {auth_id} failed cross-verification against committed tip",
                    )
                if claim.get("status") == "CLAIMING":
                    if claim.get("commit_seq") is not None:
                        raise AuthCommitError(
                            "COMMITTED_TIP_INTEGRITY_VIOLATION",
                            f"Lagging CLAIMING file for {auth_id} has non-null commit_seq {claim.get('commit_seq')!r}",
                        )
                    updated = dict(claim)
                    updated["status"] = "CONSUMED"
                    updated["commit_seq"] = resolved_commit_seq
                    self.auth_registry.write_claim_locked(
                        auth_id, updated, phase="recovery_claim" if is_recovery else "claim_consumed"
                    )
                    touched_tickets = True
                elif claim.get("status") == "CONSUMED":
                    if type(claim.get("commit_seq")) is not int or claim["commit_seq"] != resolved_commit_seq:
                        raise AuthCommitError(
                            "COMMITTED_TIP_INTEGRITY_VIOLATION",
                            f"CONSUMED claim commit_seq {claim.get('commit_seq')!r} != expected {resolved_commit_seq!r} for {auth_id}",
                        )
                else:
                    raise AuthCommitError("COMMIT_STATE_UNKNOWN", f"Unexpected claim status for {auth_id}: {claim.get('status')!r}")
        return touched_tickets

    def initialize_if_missing(self) -> dict[str, Any]:
        """Ensure initial seq=0 committed_state_tip.json + goal-journal.jsonl exist durably.

        P0-W1-4: Whenever tip or commit_intent already exists (including after a race),
        ALWAYS delegates to self.reload() so <control_root>/commit.lock -> <profile>/commit.lock
        ordering is preserved and .claim.json is NEVER mutated without <control_root>/commit.lock.
        P0-3: If committed_state_tip.json is missing while goal-journal.jsonl or residual state exists,
        FAIL CLOSED into UNKNOWN without truncating or overwriting goal-journal.jsonl!
        """
        if self.tip_path.exists() or self.intent_path.exists():
            return self.reload()
        if self._has_existing_profile_state_without_tip():
            self._enter_unknown("MISSING_COMMITTED_TIP_WITH_EXISTING_STATE")
            raise AuthCommitError(
                "MISSING_COMMITTED_TIP_WITH_EXISTING_STATE",
                "committed_state_tip.json is missing while existing goal-journal.jsonl or profile state exists; refusing to reset seq=0",
            )
        raced = False
        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.tip_path.exists() or self.intent_path.exists():
                raced = True
            elif self._has_existing_profile_state_without_tip():
                self._enter_unknown("MISSING_COMMITTED_TIP_WITH_EXISTING_STATE")
                raise AuthCommitError(
                    "MISSING_COMMITTED_TIP_WITH_EXISTING_STATE",
                    "committed_state_tip.json is missing while existing goal-journal.jsonl or profile state exists; refusing to reset seq=0",
                )
            else:
                tip = self._make_initial_tip()
                staging = self.profile_dir / f"committed_state_tip.json.tmp.init.{os.getpid()}"
                self.io.write_and_fsync_file(staging, _canonical_json_bytes(tip) + b"\n", phase="staging")
                self.io.replace(staging, self.tip_path, phase="tip_replace")
                self._sync_derived_journal_locked(tip, phase="journal")
                self.io.fsync_dir(self.profile_dir, phase="tip_replace_dir")
                self.commit_seq = 0
                self.tip_sha256 = tip["tip_sha256"]
                self._cached_tip = tip
                self.status = "READY"
                self.poison_reason = None
                return copy.deepcopy(tip)
        if raced:
            return self.reload()
        raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unexpected initialize_if_missing state")

    def reload(self) -> dict[str, Any]:
        """Mandatory lock-guarded cold startup / reload() reconciliation (Rev 3-v4 §1.2 P0-3b).

        Runs full reconciliation EVEN WHEN commit_intent.json is absent!
        Eliminates pre-lock probe race: if <profile>/commit.lock reveals commit_intent.json or
        consumed_ticket_ids without <control_root>/commit.lock held, releases <profile>/commit.lock
        and re-acquires in global order (<control_root>/commit.lock -> <profile>/commit.lock).
        """
        need_ctrl = False
        if self.auth_registry is not None:
            if self.intent_path.exists():
                need_ctrl = True
            elif self.tip_path.exists():
                try:
                    probe = json.loads(self.tip_path.read_text(encoding="utf-8"))
                    if probe.get("consumed_ticket_ids"):
                        need_ctrl = True
                except Exception:
                    need_ctrl = True

        while True:
            upgrade_to_ctrl = False
            with acquire_commit_locks(
                control_root=self._control_root(),
                profile_dir=self.profile_dir,
                need_control_lock=need_ctrl,
            ):
                if not need_ctrl and self.auth_registry is not None:
                    if self.intent_path.exists():
                        upgrade_to_ctrl = True
                    elif self.tip_path.exists():
                        try:
                            locked_probe = json.loads(self.tip_path.read_text(encoding="utf-8"))
                            if locked_probe.get("consumed_ticket_ids"):
                                upgrade_to_ctrl = True
                        except Exception:
                            upgrade_to_ctrl = True
                if not upgrade_to_ctrl:
                    return self._reload_locked(need_control_lock=need_ctrl)
            need_ctrl = True

    def _reload_locked(self, *, need_control_lock: bool) -> dict[str, Any]:
        try:
            if self.intent_path.exists():
                intent_raw = self.intent_path.read_bytes()
                intent = json.loads(intent_raw.decode("utf-8", errors="strict"))
                if (
                    not isinstance(intent, dict)
                    or intent.get("schema") != COMMIT_INTENT_SCHEMA
                    or compute_intent_sha256(intent) != intent.get("intent_sha256")
                ):
                    self._enter_unknown("CORRUPT_COMMIT_INTENT")
                    raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Corrupt commit_intent.json during reload()")

                disk_tip = self._load_and_verify_disk_tip()
                disk_sha = disk_tip["tip_sha256"]
                staging_path = self.profile_dir / str(intent["staging_filename"])

                if disk_sha == intent["target_tip_sha256"]:
                    # Step 3 replace succeeded before crash/EIO -> complete followers & durability.
                    self.io.fsync_existing_file(self.tip_path, phase="recovery_tip")
                    touched_tickets = self._reconcile_cross_session_claims_locked(disk_tip, is_recovery=True)
                    self._sync_derived_journal_locked(disk_tip, phase="recovery_journal")
                    if staging_path.exists():
                        self.io.unlink(staging_path, phase="recovery_cleanup")
                    self.io.unlink(self.intent_path, phase="recovery_unlink_intent")
                    self.io.fsync_dir(self.profile_dir, phase="recovery_profile_dir")
                    if touched_tickets and self.auth_registry is not None:
                        self.io.fsync_dir(self.auth_registry.tickets_dir, phase="recovery_tickets_dir")
                elif disk_sha == intent["prev_tip_sha256"]:
                    # Step 3 replace never landed -> roll back cleanly, keeping any cross-session CLAIMING locked.
                    if staging_path.exists():
                        self.io.unlink(staging_path, phase="recovery_cleanup")
                    if self.tip_path.exists():
                        self.io.fsync_existing_file(self.tip_path, phase="recovery_tip")
                    self._sync_derived_journal_locked(disk_tip, phase="recovery_journal")
                    self.io.unlink(self.intent_path, phase="recovery_unlink_intent")
                    self.io.fsync_dir(self.profile_dir, phase="recovery_profile_dir")
                else:
                    self._enter_unknown("AMBIGUOUS_COMMIT_INTENT_TIP_MISMATCH")
                    raise AuthCommitError(
                        "COMMIT_STATE_UNKNOWN",
                        "Disk tip matches neither prev_tip_sha256 nor target_tip_sha256 in commit_intent.json",
                    )
            else:
                # Mandatory P0-3b no-intent cold reconciliation!
                disk_tip = self._load_and_verify_disk_tip()
                if self.tip_path.exists():
                    self.io.fsync_existing_file(self.tip_path, phase="recovery_tip")
                touched_tickets = self._reconcile_cross_session_claims_locked(disk_tip, is_recovery=True)
                self._sync_derived_journal_locked(disk_tip, phase="recovery_journal")
                self.io.fsync_dir(self.profile_dir, phase="recovery_profile_dir")
                if (touched_tickets or bool(disk_tip.get("consumed_ticket_ids"))) and self.auth_registry is not None and self.auth_registry.tickets_dir.exists():
                    self.io.fsync_dir(self.auth_registry.tickets_dir, phase="recovery_tickets_dir")

            # P0-REM-3: Persist explicit m5_arm ("B_ON"|"B_OFF") atomically onto pre-existing m5_arm=None tip under lock.
            if self.m5_arm in ("B_ON", "B_OFF") and disk_tip.get("m5_arm") is None:
                if str(disk_tip.get("working_memory_mode", "off")) != "off":
                    raise AuthCommitError(
                        "M5_WORKING_MEMORY_FORBIDDEN",
                        f"Cannot bind M5 arm {self.m5_arm!r} onto tip with working_memory_mode={disk_tip.get('working_memory_mode')!r}",
                    )
                if self.m5_arm == "B_OFF" and bool(disk_tip.get("consumed_ticket_ids")):
                    raise AuthCommitError(
                        "M5_B_OFF_IMPORT_FORBIDDEN",
                        "M5 B_OFF profile forbids binding onto a tip carrying consumed_ticket_ids",
                    )
                nxt_arm = copy.deepcopy(disk_tip)
                nxt_arm["m5_arm"] = self.m5_arm
                next_arm_seq = int(disk_tip["commit_seq"]) + 1
                nxt_arm["journal_events"].append(
                    {
                        "protocol_version": PROTOCOL_VERSION,
                        "event": "M5_ARM_BOUND",
                        "m5_arm": self.m5_arm,
                        "commit_seq": next_arm_seq,
                    }
                )
                disk_tip = self._execute_4step_commit_locked(
                    prev_tip=disk_tip,
                    next_tip=nxt_arm,
                    tx_id=f"m5arm-{os.getpid()}-{next_arm_seq}",
                )

            self.commit_seq = int(disk_tip["commit_seq"])
            self.tip_sha256 = str(disk_tip["tip_sha256"])
            self.working_memory_mode = str(disk_tip.get("working_memory_mode", self.working_memory_mode))
            if disk_tip.get("m5_arm") is not None:
                self.m5_arm = disk_tip["m5_arm"]
            self._cached_tip = disk_tip
            self.status = "READY"
            self.poison_reason = None
            return copy.deepcopy(disk_tip)
        except AuthCommitError:
            self._enter_unknown("COLD_RECOVERY_FAILED")
            raise
        except OSError as exc:
            self._enter_unknown(f"COLD_RECOVERY_IO_ERROR:{exc}")
            raise AuthCommitError("POISONED_IO_UNKNOWN", f"Cold recovery fsync/IO failed: {exc}") from exc
        except Exception as exc:
            self._enter_unknown(f"COLD_RECOVERY_CORRUPT:{exc}")
            raise AuthCommitError("COMMIT_STATE_UNKNOWN", f"Cold recovery failed: {exc}") from exc

    def _execute_4step_commit_locked(
        self,
        *,
        prev_tip: Mapping[str, Any],
        next_tip: dict[str, Any],
        tx_id: str,
        cross_session_auth_id: str | None = None,
        idempotency_key: str | None = None,
        consumption_digest_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Execute Rev 3-v3 §3.2 + Rev 3-v4 §1.2 4-step commit_intent.json protocol under lock."""
        if type(next_tip.get("protocol_version")) is not int or next_tip["protocol_version"] != PROTOCOL_VERSION:
            raise AuthCommitError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "All new v3 commits require protocol_version == 3")
        next_tip["commit_seq"] = int(prev_tip["commit_seq"]) + 1
        next_tip["tip_sha256"] = compute_tip_sha256(next_tip)

        staging_filename = f"committed_state_tip.json.tmp.{tx_id}"
        staging_path = self.profile_dir / staging_filename
        intent_tmp = self.profile_dir / f"commit_intent.json.tmp.{tx_id}"

        # Step 1: write & fsync staging file. Failure here aborts BEFORE os.replace without poisoning!
        try:
            self.io.write_and_fsync_file(staging_path, _canonical_json_bytes(next_tip) + b"\n", phase="staging")
        except OSError as exc:
            with contextlib.suppress(OSError):
                if staging_path.exists():
                    self.io.unlink(staging_path, phase="staging_cleanup")
            raise AuthCommitError("STORAGE_FSYNC_FAILED", f"Pre-replace fsync(staging) failed: {exc}") from exc

        intent: dict[str, Any] = {
            "schema": COMMIT_INTENT_SCHEMA,
            "protocol_version": PROTOCOL_VERSION,
            "tx_id": tx_id,
            "prev_commit_seq": int(prev_tip["commit_seq"]),
            "prev_tip_sha256": str(prev_tip["tip_sha256"]),
            "target_commit_seq": int(next_tip["commit_seq"]),
            "target_tip_sha256": str(next_tip["tip_sha256"]),
            "staging_filename": staging_filename,
            "cross_session_auth_id": cross_session_auth_id,
            "idempotency_key": idempotency_key,
            "consumption_digest_sha256": consumption_digest_sha256,
        }
        intent["intent_sha256"] = compute_intent_sha256(intent)

        # Steps 2..4: ANY OSError/EIO immediately enters in-memory UNKNOWN without publishing or writing marker files.
        try:
            # Step 2: durable pre-replace commit_intent.json
            self.io.write_and_fsync_file(intent_tmp, _canonical_json_bytes(intent) + b"\n", phase="commit_intent")
            self.io.replace(intent_tmp, self.intent_path, phase="commit_intent")
            self.io.fsync_dir(self.profile_dir, phase="commit_intent_dir")

            # Step 3: single atomic os.replace of committed_state_tip.json + dir fsync + followers
            self.io.replace(staging_path, self.tip_path, phase="tip_replace")
            self.io.fsync_dir(self.profile_dir, phase="tip_replace_dir")
            if cross_session_auth_id is not None:
                self._reconcile_cross_session_claims_locked(next_tip, is_recovery=False)
            self._sync_derived_journal_locked(next_tip, phase="journal")

            # Step 4: unlink commit_intent.json + dir fsync (EIO here MUST NOT publish target_commit_seq!)
            self.io.unlink(self.intent_path, phase="unlink_intent")
            self.io.fsync_dir(self.profile_dir, phase="unlink_intent_dir")
        except OSError as exc:
            self._enter_unknown(f"COMMIT_STEP_EIO:{exc}")
            raise AuthCommitError(
                "POISONED_IO_UNKNOWN",
                f"Commit step EIO encountered ({exc}); state is UNKNOWN until cold reload()",
            ) from exc

        # Publish in memory ONLY after Step 4 completes cleanly.
        self.commit_seq = int(next_tip["commit_seq"])
        self.tip_sha256 = str(next_tip["tip_sha256"])
        self._cached_tip = next_tip
        return copy.deepcopy(next_tip)

    def read_committed_tip(self) -> dict[str, Any]:
        """Read current on-disk committed_state_tip.json (rejecting if coordinator UNKNOWN or commit_intent exists)."""
        self._require_not_unknown()
        if self.intent_path.exists():
            raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present; run reload()")
        return self._load_and_verify_disk_tip()

    def _withdraw_expired_turn_objects_in_place(self, nxt: dict[str, Any], *, new_turn_id: str, next_seq: int) -> list[str]:
        """Expire all prior-turn lifecycle_horizon=='turn' objects on advance to t+1 (Rev 3-v2 §6.1)."""
        expired_ids: list[str] = []
        if nxt.get("active_turn_id") != new_turn_id:
            nxt["active_turn_id"] = new_turn_id
            nxt["turn_seq"] = int(nxt.get("turn_seq", 0)) + 1
            for oid, obj in nxt["objects"].items():
                if (
                    obj.get("lifecycle_horizon") == "turn"
                    and obj.get("state") != "WITHDRAWN_OR_EXPIRED"
                    and obj.get("created_turn_id") is not None
                    and obj.get("created_turn_id") != new_turn_id
                ):
                    obj["state"] = "WITHDRAWN_OR_EXPIRED"
                    obj["projection_eligibility"] = "withdrawn_or_expired"
                    obj["withdrawal_reason"] = "turn_horizon_expired"
                    obj["updated_commit_seq"] = next_seq
                    obj["version_sha256"] = compute_object_version_sha256(obj)
                    expired_ids.append(oid)
        return expired_ids

    def advance_turn(self, *, turn_id: str) -> dict[str, Any]:
        """Explicitly advance session turn to t+1, withdrawing prior-turn lifecycle_horizon=='turn' objects."""
        self._require_not_unknown()
        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()
            if prev.get("active_turn_id") == turn_id:
                return copy.deepcopy(prev)
            nxt = copy.deepcopy(prev)
            next_seq = int(prev["commit_seq"]) + 1
            expired = self._withdraw_expired_turn_objects_in_place(nxt, new_turn_id=turn_id, next_seq=next_seq)
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "TURN_ADVANCED",
                    "active_turn_id": turn_id,
                    "turn_seq": nxt["turn_seq"],
                    "expired_turn_object_ids": expired,
                    "commit_seq": next_seq,
                }
            )
            return self._execute_4step_commit_locked(
                prev_tip=prev, next_tip=nxt, tx_id=f"turn-{os.getpid()}-{next_seq}"
            )

    def close_artifact_scope(self, *, caller: ControlCaller) -> dict[str, Any]:
        """Explicitly close session artifact scope, withdrawing all lifecycle_horizon=='artifact' objects."""
        if self.auth_registry is not None:
            self.auth_registry.authorize_caller(caller)
        elif caller.channel not in ALLOWED_MINT_CHANNELS:
            raise AuthCommitError("UNAUTHORIZED_CONTROL_CALLER", "Unauthorized close_artifact_scope caller")
        self._require_not_unknown()
        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()
            nxt = copy.deepcopy(prev)
            next_seq = int(prev["commit_seq"]) + 1
            nxt["artifact_scope_open"] = False
            withdrawn_ids: list[str] = []
            for oid, obj in nxt["objects"].items():
                if obj.get("lifecycle_horizon") == "artifact" and obj.get("state") != "WITHDRAWN_OR_EXPIRED":
                    obj["state"] = "WITHDRAWN_OR_EXPIRED"
                    obj["projection_eligibility"] = "withdrawn_or_expired"
                    obj["withdrawal_reason"] = "artifact_scope_closed"
                    obj["updated_commit_seq"] = next_seq
                    obj["version_sha256"] = compute_object_version_sha256(obj)
                    withdrawn_ids.append(oid)
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "ARTIFACT_SCOPE_CLOSED",
                    "withdrawn_artifact_object_ids": withdrawn_ids,
                    "commit_seq": next_seq,
                }
            )
            return self._execute_4step_commit_locked(
                prev_tip=prev, next_tip=nxt, tx_id=f"artclose-{os.getpid()}-{next_seq}"
            )

    def set_working_memory_mode(self, *, caller: ControlCaller, mode: str) -> dict[str, Any]:
        """Host-trusted profile configuration update for working_memory_mode."""
        if mode not in ALLOWED_WORKING_MEMORY_MODES:
            raise AuthCommitError("INVALID_WORKING_MEMORY_MODE", f"Unknown mode: {mode!r}")
        if self.auth_registry is not None:
            self.auth_registry.authorize_caller(caller)
        elif caller.channel not in ALLOWED_MINT_CHANNELS:
            raise AuthCommitError("UNAUTHORIZED_CONTROL_CALLER", "Unauthorized working_memory_mode caller")
        self._require_not_unknown()
        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()
            if prev.get("consumed_ticket_ids") and mode != "off":
                raise AuthCommitError(
                    "CROSS_SESSION_WORKING_MEMORY_FORBIDDEN",
                    "Cross-session imported profile (M5 Session B) is locked to working_memory_mode=='off'",
                )
            if (prev.get("m5_arm") in ("B_ON", "B_OFF") or self.m5_arm in ("B_ON", "B_OFF")) and mode != "off":
                raise AuthCommitError(
                    "M5_WORKING_MEMORY_FORBIDDEN",
                    f"M5 profile (arm={prev.get('m5_arm') or self.m5_arm!r}) is locked to working_memory_mode=='off'",
                )
            nxt = copy.deepcopy(prev)
            nxt["working_memory_mode"] = mode
            artifact_open = bool(nxt.get("artifact_scope_open", True))
            # Re-evaluate UNCONFIRMED_LOCAL head_propose visibility deterministically.
            for obj in nxt["objects"].values():
                if obj.get("state") == "UNCONFIRMED_LOCAL" and obj.get("op") == "head_propose":
                    plain_high = _is_seg_plain_high(obj)
                    h = obj.get("lifecycle_horizon")
                    if plain_high and (
                        (mode == "open_hypotheses" and h == "open")
                        or (mode == "soft_reference" and (h == "open" or (h == "artifact" and artifact_open)))
                    ):
                        obj["projection_eligibility"] = "working_reference_visible"
                    else:
                        obj["projection_eligibility"] = "retained_only"
                    obj["version_sha256"] = compute_object_version_sha256(obj)
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "WORKING_MEMORY_MODE_UPDATED",
                    "mode": mode,
                    "commit_seq": int(prev["commit_seq"]) + 1,
                }
            )
            res = self._execute_4step_commit_locked(prev_tip=prev, next_tip=nxt, tx_id=f"wmmode-{os.getpid()}-{prev['commit_seq']+1}")
            self.working_memory_mode = mode
            return res

    # ------------------------------------------------------------------
    # Sidecar Proposal Commit (writer_role == "untrusted_sidecar")
    # ------------------------------------------------------------------

    def begin_sidecar_dispatch(
        self,
        *,
        turn_id: str,
        sidecar_channel: str,
        catalog: SegmentCatalog,
        alias_snapshot: AliasSnapshot,
        expected_tip_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Durably record DISPATCHING (thread_id, turn_id, sidecar_channel) + integrity_tuple BEFORE model call.

        Crash-safety invariant: If the process crashes while status=='DISPATCHING', any re-entry fails closed
        with INPUT_IDENTITY_MISMATCH / UNKNOWN instead of silently auto-redispatching.
        """
        self._require_not_unknown()
        dispatch_key = f"{self.thread_id}|{turn_id}|{sidecar_channel}"
        integrity_tuple = {
            "raw_input_sha256": catalog.raw_input_sha256,
            "segment_catalog_sha256": catalog.segment_catalog_sha256,
            "segmenter_version": catalog.segmenter_version,
            "protocol_version": PROTOCOL_VERSION,
            "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
        }
        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()
            existing = prev["dispatch_registry"].get(dispatch_key)
            if existing is not None:
                if existing.get("status") == "COMMITTED" and existing.get("integrity_tuple") == integrity_tuple:
                    return {
                        "status": "ALREADY_COMMITTED",
                        "dispatch_key": dispatch_key,
                        "receipt": copy.deepcopy(existing["receipt"]),
                    }
                if existing.get("status") == "REJECTED_NO_OP" and existing.get("integrity_tuple") == integrity_tuple:
                    return {
                        "status": "ALREADY_REJECTED",
                        "dispatch_key": dispatch_key,
                        "receipt": copy.deepcopy(existing["receipt"]),
                    }
                self._enter_unknown("INPUT_IDENTITY_MISMATCH")
                raise AuthCommitError(
                    "INPUT_IDENTITY_MISMATCH",
                    f"Dispatch {dispatch_key!r} integrity mismatch or crashed DISPATCHING state",
                )

            if expected_tip_sha256 is not None and prev["tip_sha256"] != expected_tip_sha256:
                raise AuthCommitError("STALE_TARGET_VERSION", "Grounding view changed before dispatch")
            nxt = copy.deepcopy(prev)
            next_seq = int(prev["commit_seq"]) + 1
            dispatch_token = "disp_" + uuid.uuid4().hex
            nxt["dispatch_registry"][dispatch_key] = {
                "status": "DISPATCHING",
                "dispatch_token": dispatch_token,
                "integrity_tuple": integrity_tuple,
                "started_at_utc": _utc_now_iso(),
            }
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "SIDECAR_DISPATCH_STARTED",
                    "dispatch_key": dispatch_key,
                    "commit_seq": next_seq,
                }
            )
            self._execute_4step_commit_locked(
                prev_tip=prev,
                next_tip=nxt,
                tx_id=f"sidecar-disp-{os.getpid()}-{next_seq}",
            )
            return {
                "status": "DISPATCHING",
                "dispatch_key": dispatch_key,
                "dispatch_token": dispatch_token,
                "integrity_tuple": integrity_tuple,
                "commit_seq": next_seq,
            }

    def record_sidecar_dispatch_terminal_failure(
        self,
        *,
        turn_id: str,
        sidecar_channel: str,
        expected_dispatch_token: str,
        catalog: SegmentCatalog,
        alias_snapshot: AliasSnapshot,
        error_code: str,
        error_message: str,
    ) -> dict[str, Any]:
        """Close an active in-flight DISPATCHING slot as REJECTED_NO_OP when validation/SSE fails cleanly."""
        self._require_not_unknown()
        dispatch_key = f"{self.thread_id}|{turn_id}|{sidecar_channel}"
        integrity_tuple = {
            "raw_input_sha256": catalog.raw_input_sha256,
            "segment_catalog_sha256": catalog.segment_catalog_sha256,
            "segmenter_version": catalog.segmenter_version,
            "protocol_version": PROTOCOL_VERSION,
            "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
        }
        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()
            existing = prev["dispatch_registry"].get(dispatch_key)
            if (
                existing is None
                or existing.get("status") != "DISPATCHING"
                or existing.get("dispatch_token") != expected_dispatch_token
                or existing.get("integrity_tuple") != integrity_tuple
            ):
                self._enter_unknown("INPUT_IDENTITY_MISMATCH")
                raise AuthCommitError(
                    "INPUT_IDENTITY_MISMATCH",
                    f"Cannot close dispatch {dispatch_key!r}: token/integrity/status mismatch",
                )
            nxt = copy.deepcopy(prev)
            next_seq = int(prev["commit_seq"]) + 1
            receipt = {
                "dispatch_key": dispatch_key,
                "status": "rejected",
                "error_code": error_code,
                "error_message": error_message,
                "commit_seq": next_seq,
                "created_object_ids": [],
                "created_request_ids": [],
            }
            nxt["dispatch_registry"][dispatch_key] = {
                "status": "REJECTED_NO_OP",
                "integrity_tuple": integrity_tuple,
                "receipt": receipt,
            }
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "SIDECAR_PROPOSAL_REJECTED",
                    "dispatch_key": dispatch_key,
                    "error_code": error_code,
                    "commit_seq": next_seq,
                }
            )
            self._execute_4step_commit_locked(
                prev_tip=prev,
                next_tip=nxt,
                tx_id=f"sidecar-rej-{os.getpid()}-{next_seq}",
            )
            return receipt

    def commit_sidecar_proposal(
        self,
        *,
        turn_id: str,
        sidecar_channel: str,
        validation: ProposalValidationResult,
        catalog: SegmentCatalog,
        alias_snapshot: AliasSnapshot,
        origin_proofs_by_seg_id: Mapping[str, SegmentOriginProof] | None = None,
        writer_role: str = "untrusted_sidecar",
        attempted_auth_mutation: bool = False,
        expected_dispatch_token: str | None = None,
    ) -> dict[str, Any]:
        """Commit validated v3 sidecar proposal strictly as UNCONFIRMED_LOCAL / PENDING_CHANGE_REQUEST."""
        self._require_not_unknown()
        if writer_role == "untrusted_sidecar" and attempted_auth_mutation:
            raise AuthCommitError(
                "SIDE_CHANNEL_AUTH_FORBIDDEN",
                "untrusted_sidecar is barred from touching local_auth_ledger, consumed_ticket_ids, or AUTHORIZED_*",
            )
        if not validation.valid or validation.protocol_version != PROTOCOL_VERSION:
            raise AuthCommitError(
                "INVALID_SIDECAR_PROPOSAL",
                f"Cannot commit rejected proposal: {validation.error_code}",
            )

        dispatch_key = f"{self.thread_id}|{turn_id}|{sidecar_channel}"
        integrity_tuple = {
            "raw_input_sha256": catalog.raw_input_sha256,
            "segment_catalog_sha256": catalog.segment_catalog_sha256,
            "segmenter_version": catalog.segmenter_version,
            "protocol_version": PROTOCOL_VERSION,
            "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
        }

        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()

            existing_dispatch = prev["dispatch_registry"].get(dispatch_key)
            if existing_dispatch is not None:
                if existing_dispatch.get("status") == "COMMITTED" and existing_dispatch.get("integrity_tuple") == integrity_tuple:
                    return copy.deepcopy(existing_dispatch["receipt"])
                if not (
                    expected_dispatch_token is not None
                    and existing_dispatch.get("status") == "DISPATCHING"
                    and existing_dispatch.get("dispatch_token") == expected_dispatch_token
                    and existing_dispatch.get("integrity_tuple") == integrity_tuple
                ):
                    self._enter_unknown("INPUT_IDENTITY_MISMATCH")
                    raise AuthCommitError(
                        "INPUT_IDENTITY_MISMATCH",
                        f"Dispatch {dispatch_key!r} integrity mismatch or crashed DISPATCHING state",
                    )

            nxt = copy.deepcopy(prev)
            wmode = str(nxt.get("working_memory_mode", self.working_memory_mode))
            artifact_open = bool(nxt.get("artifact_scope_open", True))
            next_seq = int(prev["commit_seq"]) + 1
            # Advance turn automatically & expire prior-turn lifecycle_horizon=="turn" objects!
            self._withdraw_expired_turn_objects_in_place(nxt, new_turn_id=turn_id, next_seq=next_seq)
            cur_turn_seq = int(nxt.get("turn_seq", 0))
            created_object_ids: list[str] = []
            created_request_ids: list[str] = []

            def _seg_meta(seg_id: str) -> dict[str, Any]:
                seg = catalog.get(seg_id)
                assert seg is not None
                proof = origin_proofs_by_seg_id.get(seg_id) if origin_proofs_by_seg_id else None
                if proof is not None:
                    # P0-W1-2: Bind supplied origin_proof strictly to exact seg, catalog, and thread_id!
                    if (
                        proof.source_thread_id != self.thread_id
                        or proof.segment_catalog_sha256 != catalog.segment_catalog_sha256
                        or proof.raw_input_sha256 != catalog.raw_input_sha256
                        or proof.raw_input_byte_length != catalog.raw_input_byte_length
                        or proof.seg_id != seg.seg_id
                        or proof.paragraph_id != seg.paragraph_id
                        or proof.raw_byte_start != seg.raw_byte_start
                        or proof.raw_byte_end != seg.raw_byte_end
                        or proof.seg_sha256 != seg.seg_sha256
                        or proof.segment_kind != seg.segment_kind
                        or proof.structural_parent_id != seg.structural_parent_id
                        or proof.boundary_confidence != seg.boundary_confidence
                        or proof.contains_unresolved_structure != seg.contains_unresolved_structure
                    ):
                        raise AuthCommitError(
                            "ORIGIN_PROOF_SEGMENT_MISMATCH",
                            f"Supplied origin_proof for {seg_id!r} does not match catalog/segment metadata or thread_id",
                        )
                    if self.auth_registry is not None:
                        vres = verify_origin_proof(proof, registry=self.auth_registry.source_registry)
                        if not vres.verified or vres.authorized_seg_text_or_label != seg.text:
                            raise AuthCommitError(
                                vres.failure_code or "SOURCE_UNVERIFIED",
                                f"Origin proof verification failed for {seg_id!r}",
                            )
                return {
                    "seg_id": seg.seg_id,
                    "text": seg.text,
                    "content_sha256": seg.seg_sha256,
                    "segment_kind": seg.segment_kind,
                    "structural_parent_id": seg.structural_parent_id,
                    "boundary_confidence": seg.boundary_confidence,
                    "contains_unresolved_structure": seg.contains_unresolved_structure,
                    "origin_proof": proof.to_dict() if proof is not None else None,
                    "source_provenance_sha256": proof.proof_digest_sha256() if proof is not None else None,
                }

            for op_idx, vop in enumerate(validation.ops):
                if vop.op == "head_propose":
                    assert vop.source_seg_id is not None and vop.horizon is not None
                    smeta = _seg_meta(vop.source_seg_id)
                    plain_high = _is_seg_plain_high(smeta)

                    if vop.resolved_target is not None:
                        # Targeting confirmed parent head -> PENDING_CHANGE_REQUEST(head_supersede)
                        live_target = nxt["objects"].get(vop.resolved_target.object_id)
                        if live_target is None or live_target.get("version_sha256") != vop.resolved_target.version_sha256:
                            raise AuthCommitError("STALE_TARGET_VERSION", f"Target head {vop.resolved_target.object_id!r} version changed")
                        req_id = "req_" + _sha256_hex(f"{dispatch_key}:{op_idx}:{validation.proposal_sha256}".encode("utf-8"))[:24]
                        nxt["pending_requests"][req_id] = {
                            "pending_request_id": req_id,
                            "protocol_version": PROTOCOL_VERSION,
                            "state": "PENDING_CHANGE_REQUEST",
                            "authorized_op": "head_supersede",
                            "target_object_type": "head",
                            "target_object_id": live_target["object_id"],
                            "target_version_sha256": live_target["version_sha256"],
                            "proposal_sha256": validation.proposal_sha256,
                            "turn_id": turn_id,
                            "raw_input_sha256": catalog.raw_input_sha256,
                            "segment_catalog_sha256": catalog.segment_catalog_sha256,
                            "proposed_horizon": vop.horizon,
                            "source_seg": smeta,
                            "trigger_seg": smeta,
                            "propagation_scope": "none",
                            "projection_eligibility": "retained_only",
                            "created_commit_seq": next_seq,
                        }
                        created_request_ids.append(req_id)
                    else:
                        obj_id = derive_object_id(f"head:{self.thread_id}:{turn_id}:{op_idx}:{smeta['content_sha256']}")
                        esc_policy = (
                            "source_forbids_widening"
                            if vop.horizon in ("turn", "artifact")
                            else ("operator_promotable" if plain_high else "unreviewed_candidate")
                        )
                        proj_elig = (
                            "working_reference_visible"
                            if (
                                plain_high
                                and (
                                    (wmode == "open_hypotheses" and vop.horizon == "open")
                                    or (wmode == "soft_reference" and (vop.horizon == "open" or (vop.horizon == "artifact" and artifact_open)))
                                )
                            )
                            else "retained_only"
                        )
                        obj: dict[str, Any] = {
                            "object_id": obj_id,
                            "object_type": "head",
                            "protocol_version": PROTOCOL_VERSION,
                            "op": "head_propose",
                            "state": "UNCONFIRMED_LOCAL",
                            "lifecycle_horizon": vop.horizon,
                            "created_turn_id": turn_id,
                            "created_turn_seq": cur_turn_seq,
                            "propagation_scope": "none",
                            "source_escalation_policy": esc_policy,
                            "projection_eligibility": proj_elig,
                            "text": smeta["text"],
                            "operator_canonical_label": None,
                            "content_sha256": smeta["content_sha256"],
                            "source_thread_id": self.thread_id,
                            "bound_target_thread_id": self.thread_id,
                            "segment_kind": smeta["segment_kind"],
                            "structural_parent_id": smeta["structural_parent_id"],
                            "boundary_confidence": smeta["boundary_confidence"],
                            "contains_unresolved_structure": smeta["contains_unresolved_structure"],
                            "origin_proof": smeta["origin_proof"],
                            "source_provenance_sha256": smeta["source_provenance_sha256"],
                            "auth_id": None,
                            "object_lease_expires_at_utc": None,
                            "withdrawal_reason": None,
                            "created_commit_seq": next_seq,
                            "updated_commit_seq": next_seq,
                        }
                        obj["version_sha256"] = compute_object_version_sha256(obj)
                        nxt["objects"][obj_id] = obj
                        created_object_ids.append(obj_id)

                elif vop.op == "constraint_add":
                    assert vop.source_seg_id is not None and vop.proposed_scope is not None
                    smeta = _seg_meta(vop.source_seg_id)
                    plain_high = _is_seg_plain_high(smeta)
                    obj_id = derive_object_id(f"constraint:{self.thread_id}:{turn_id}:{op_idx}:{smeta['content_sha256']}")
                    horizon = "turn" if vop.proposed_scope == "turn_only" else "open"
                    esc_policy = (
                        "source_forbids_widening"
                        if vop.proposed_scope == "turn_only"
                        else ("operator_promotable" if plain_high else "unreviewed_candidate")
                    )
                    obj = {
                        "object_id": obj_id,
                        "object_type": "constraint",
                        "protocol_version": PROTOCOL_VERSION,
                        "op": "constraint_add",
                        "state": "UNCONFIRMED_LOCAL",
                        "lifecycle_horizon": horizon,
                        "created_turn_id": turn_id,
                        "created_turn_seq": cur_turn_seq,
                        "proposed_scope": vop.proposed_scope,
                        "propagation_scope": "none",
                        "source_escalation_policy": esc_policy,
                        # Strictly retained_only (0 B wire) across ALL 3 working_memory_modes!
                        "projection_eligibility": "retained_only",
                        "text": smeta["text"],
                        "operator_canonical_label": None,
                        "content_sha256": smeta["content_sha256"],
                        "source_thread_id": self.thread_id,
                        "bound_target_thread_id": self.thread_id,
                        "segment_kind": smeta["segment_kind"],
                        "structural_parent_id": smeta["structural_parent_id"],
                        "boundary_confidence": smeta["boundary_confidence"],
                        "contains_unresolved_structure": smeta["contains_unresolved_structure"],
                        "origin_proof": smeta["origin_proof"],
                        "source_provenance_sha256": smeta["source_provenance_sha256"],
                        "auth_id": None,
                        "object_lease_expires_at_utc": None,
                        "withdrawal_reason": None,
                        "created_commit_seq": next_seq,
                        "updated_commit_seq": next_seq,
                    }
                    obj["version_sha256"] = compute_object_version_sha256(obj)
                    nxt["objects"][obj_id] = obj
                    created_object_ids.append(obj_id)

                elif vop.op == "constraint_replace":
                    assert vop.resolved_target is not None and vop.source_seg_id is not None and vop.trigger_seg_id is not None
                    live_target = nxt["objects"].get(vop.resolved_target.object_id)
                    if live_target is None or live_target.get("version_sha256") != vop.resolved_target.version_sha256:
                        raise AuthCommitError("STALE_TARGET_VERSION", f"Target constraint {vop.resolved_target.object_id!r} version changed")
                    smeta = _seg_meta(vop.source_seg_id)
                    tmeta = _seg_meta(vop.trigger_seg_id)
                    req_id = "req_" + _sha256_hex(f"{dispatch_key}:{op_idx}:{validation.proposal_sha256}".encode("utf-8"))[:24]
                    nxt["pending_requests"][req_id] = {
                        "pending_request_id": req_id,
                        "protocol_version": PROTOCOL_VERSION,
                        "state": "PENDING_CHANGE_REQUEST",
                        "authorized_op": "constraint_replace",
                        "target_object_type": "constraint",
                        "target_object_id": live_target["object_id"],
                        "target_version_sha256": live_target["version_sha256"],
                        "proposal_sha256": validation.proposal_sha256,
                        "turn_id": turn_id,
                        "raw_input_sha256": catalog.raw_input_sha256,
                        "segment_catalog_sha256": catalog.segment_catalog_sha256,
                        "source_seg": smeta,
                        "trigger_seg": tmeta,
                        "propagation_scope": "none",
                        "projection_eligibility": "retained_only",
                        "created_commit_seq": next_seq,
                    }
                    created_request_ids.append(req_id)

                elif vop.op == "constraint_revoke":
                    assert vop.resolved_target is not None and vop.trigger_seg_id is not None
                    live_target = nxt["objects"].get(vop.resolved_target.object_id)
                    if live_target is None or live_target.get("version_sha256") != vop.resolved_target.version_sha256:
                        raise AuthCommitError("STALE_TARGET_VERSION", f"Target constraint {vop.resolved_target.object_id!r} version changed")
                    tmeta = _seg_meta(vop.trigger_seg_id)
                    req_id = "req_" + _sha256_hex(f"{dispatch_key}:{op_idx}:{validation.proposal_sha256}".encode("utf-8"))[:24]
                    nxt["pending_requests"][req_id] = {
                        "pending_request_id": req_id,
                        "protocol_version": PROTOCOL_VERSION,
                        "state": "PENDING_CHANGE_REQUEST",
                        "authorized_op": "constraint_revoke",
                        "target_object_type": "constraint",
                        "target_object_id": live_target["object_id"],
                        "target_version_sha256": live_target["version_sha256"],
                        "proposal_sha256": validation.proposal_sha256,
                        "turn_id": turn_id,
                        "raw_input_sha256": catalog.raw_input_sha256,
                        "segment_catalog_sha256": catalog.segment_catalog_sha256,
                        "source_seg": None,
                        "trigger_seg": tmeta,
                        "propagation_scope": "none",
                        "projection_eligibility": "retained_only",
                        "created_commit_seq": next_seq,
                    }
                    created_request_ids.append(req_id)

                elif vop.op == "shelve":
                    assert vop.source_seg_id is not None
                    smeta = _seg_meta(vop.source_seg_id)
                    plain_high = _is_seg_plain_high(smeta)
                    if vop.resolved_target is not None:
                        live_target = nxt["objects"].get(vop.resolved_target.object_id)
                        if live_target is None or live_target.get("version_sha256") != vop.resolved_target.version_sha256:
                            raise AuthCommitError("STALE_TARGET_VERSION", f"Target head {vop.resolved_target.object_id!r} version changed")
                        req_id = "req_" + _sha256_hex(f"{dispatch_key}:{op_idx}:{validation.proposal_sha256}".encode("utf-8"))[:24]
                        nxt["pending_requests"][req_id] = {
                            "pending_request_id": req_id,
                            "protocol_version": PROTOCOL_VERSION,
                            "state": "PENDING_CHANGE_REQUEST",
                            "authorized_op": "head_shelve",
                            "target_object_type": "head",
                            "target_object_id": live_target["object_id"],
                            "target_version_sha256": live_target["version_sha256"],
                            "proposal_sha256": validation.proposal_sha256,
                            "turn_id": turn_id,
                            "raw_input_sha256": catalog.raw_input_sha256,
                            "segment_catalog_sha256": catalog.segment_catalog_sha256,
                            "source_seg": smeta,
                            "trigger_seg": smeta,
                            "propagation_scope": "none",
                            "projection_eligibility": "retained_only",
                            "created_commit_seq": next_seq,
                        }
                        created_request_ids.append(req_id)
                    else:
                        obj_id = derive_object_id(f"shelf:{self.thread_id}:{turn_id}:{op_idx}:{smeta['content_sha256']}")
                        obj = {
                            "object_id": obj_id,
                            "object_type": "shelf",
                            "protocol_version": PROTOCOL_VERSION,
                            "op": "shelve",
                            "state": "UNCONFIRMED_LOCAL",
                            "lifecycle_horizon": "open",
                            "created_turn_id": turn_id,
                            "created_turn_seq": cur_turn_seq,
                            "propagation_scope": "none",
                            "source_escalation_policy": "operator_promotable" if plain_high else "unreviewed_candidate",
                            # Strictly retained_only (0 B wire) across ALL 3 working_memory_modes!
                            "projection_eligibility": "retained_only",
                            "text": smeta["text"],
                            "operator_canonical_label": None,
                            "content_sha256": smeta["content_sha256"],
                            "source_thread_id": self.thread_id,
                            "bound_target_thread_id": self.thread_id,
                            "segment_kind": smeta["segment_kind"],
                            "structural_parent_id": smeta["structural_parent_id"],
                            "boundary_confidence": smeta["boundary_confidence"],
                            "contains_unresolved_structure": smeta["contains_unresolved_structure"],
                            "origin_proof": smeta["origin_proof"],
                            "source_provenance_sha256": smeta["source_provenance_sha256"],
                            "auth_id": None,
                            "object_lease_expires_at_utc": None,
                            "withdrawal_reason": None,
                            "created_commit_seq": next_seq,
                            "updated_commit_seq": next_seq,
                        }
                        obj["version_sha256"] = compute_object_version_sha256(obj)
                        nxt["objects"][obj_id] = obj
                        created_object_ids.append(obj_id)

                elif vop.op == "shelf_reopen":
                    assert vop.resolved_target is not None and vop.trigger_seg_id is not None
                    live_target = nxt["objects"].get(vop.resolved_target.object_id)
                    if live_target is None or live_target.get("version_sha256") != vop.resolved_target.version_sha256:
                        raise AuthCommitError("STALE_TARGET_VERSION", f"Target shelf {vop.resolved_target.object_id!r} version changed")
                    tmeta = _seg_meta(vop.trigger_seg_id)
                    req_id = "req_" + _sha256_hex(f"{dispatch_key}:{op_idx}:{validation.proposal_sha256}".encode("utf-8"))[:24]
                    nxt["pending_requests"][req_id] = {
                        "pending_request_id": req_id,
                        "protocol_version": PROTOCOL_VERSION,
                        "state": "PENDING_CHANGE_REQUEST",
                        "authorized_op": "shelf_reopen",
                        "target_object_type": "shelf",
                        "target_object_id": live_target["object_id"],
                        "target_version_sha256": live_target["version_sha256"],
                        "proposal_sha256": validation.proposal_sha256,
                        "turn_id": turn_id,
                        "raw_input_sha256": catalog.raw_input_sha256,
                        "segment_catalog_sha256": catalog.segment_catalog_sha256,
                        "source_seg": None,
                        "trigger_seg": tmeta,
                        "propagation_scope": "none",
                        "projection_eligibility": "retained_only",
                        "created_commit_seq": next_seq,
                    }
                    created_request_ids.append(req_id)

            receipt = {
                "dispatch_key": dispatch_key,
                "commit_seq": next_seq,
                "proposal_sha256": validation.proposal_sha256,
                "created_object_ids": created_object_ids,
                "created_request_ids": created_request_ids,
            }
            nxt["dispatch_registry"][dispatch_key] = {
                "status": "COMMITTED",
                "integrity_tuple": integrity_tuple,
                "receipt": receipt,
            }
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "SIDECAR_PROPOSAL_COMMITTED",
                    "dispatch_key": dispatch_key,
                    "proposal_sha256": validation.proposal_sha256,
                    "created_object_ids": created_object_ids,
                    "created_request_ids": created_request_ids,
                    "commit_seq": next_seq,
                }
            )
            self._execute_4step_commit_locked(
                prev_tip=prev,
                next_tip=nxt,
                tx_id=f"sidecar-{os.getpid()}-{next_seq}",
            )
            return receipt

    # ------------------------------------------------------------------
    # Intra-Session CONTROL_AUTH Commit (CAS + Idempotency + 3-Axis Rules)
    # ------------------------------------------------------------------

    def commit_intra_session_auth(
        self,
        *,
        caller: ControlCaller,
        request: AuthTicketRequest,
        now_utc: str | None = None,
        writer_role: str = "host_coordinator",
        replacement_text: str | None = None,
        replacement_seg_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically mint & consume same-thread CONTROL_AUTH inside <profile>/committed_state_tip.json."""
        self._require_not_unknown()
        if self.m5_arm == "B_OFF":
            raise AuthCommitError(
                "M5_B_OFF_AUTHORIZATION_FORBIDDEN",
                "M5 B_OFF arm forbids minting or consuming intra-session CONTROL_AUTH",
            )
        if writer_role == "untrusted_sidecar":
            raise AuthCommitError(
                "SIDE_CHANNEL_AUTH_FORBIDDEN",
                "untrusted_sidecar cannot invoke commit_intra_session_auth",
            )
        if self.auth_registry is not None:
            self.auth_registry.authorize_caller(caller)
        elif caller.channel not in ALLOWED_MINT_CHANNELS:
            raise AuthCommitError("UNAUTHORIZED_CONTROL_CALLER", f"Unauthorized mint channel: {caller.channel!r}")

        if (
            request.target_binding_mode != "same_thread"
            or request.source_thread_id != self.thread_id
            or request.authorized_propagation_scope != "session_only"
        ):
            raise AuthCommitError(
                "AUTH_EFFECT_MISMATCH",
                "Intra-session CONTROL_AUTH requires target_binding_mode=='same_thread', matching source_thread_id, and authorized_propagation_scope=='session_only'",
            )
        ticket = _validate_ticket_request_fields(request)
        auth_id = ticket["auth_id"]
        export_digest = ticket["export_intent_digest_sha256"]
        cons_digest = compute_consumption_digest(export_digest, self.thread_id)
        now_dt = _parse_utc(now_utc or _utc_now_iso())

        with acquire_commit_locks(control_root=None, profile_dir=self.profile_dir, need_control_lock=False):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present")
            prev = self._load_and_verify_disk_tip()
            if prev.get("m5_arm") == "B_OFF" or self.m5_arm == "B_OFF":
                raise AuthCommitError(
                    "M5_B_OFF_AUTHORIZATION_FORBIDDEN",
                    "M5 B_OFF profile forbids minting or consuming intra-session CONTROL_AUTH",
                )

            # Mint-retry idempotency check
            existing_mint_digest = prev["mint_idempotency_index"].get(request.mint_idempotency_key)
            existing_ledger = prev["local_auth_ledger"].get(auth_id)
            if existing_mint_digest is not None or existing_ledger is not None:
                if (
                    existing_mint_digest == export_digest
                    and existing_ledger is not None
                    and existing_ledger.get("consumption_digest_sha256") == cons_digest
                    and existing_ledger.get("status") == "CONSUMED"
                ):
                    return copy.deepcopy(existing_ledger["receipt"])
                raise AuthCommitError(
                    "MINT_IDEMPOTENCY_KEY_CONFLICT",
                    f"mint_idempotency_key or auth_id {auth_id!r} already bound to different intent",
                )

            # Check consumption TTL ONLY on MINTED_UNCONSUMED -> CONSUMED!
            if now_dt > _parse_utc(ticket["auth_consumption_expires_at_utc"]):
                raise AuthCommitError(
                    "AUTH_TICKET_EXPIRED",
                    f"Ticket {auth_id!r} expired at {ticket['auth_consumption_expires_at_utc']}",
                )

            nxt = copy.deepcopy(prev)
            next_seq = int(prev["commit_seq"]) + 1
            op = ticket["authorized_op"]

            pending_req: dict[str, Any] | None = None
            if ticket["origin"] == "proposal_approval":
                pending_req = nxt["pending_requests"].get(ticket["pending_request_id"])
                if (
                    pending_req is None
                    or pending_req.get("state") != "PENDING_CHANGE_REQUEST"
                    or pending_req.get("proposal_sha256") != ticket["proposal_sha256"]
                    or pending_req.get("authorized_op") != op
                    or pending_req.get("target_object_id") != ticket["target_object_id"]
                ):
                    raise AuthCommitError("PROPOSAL_BINDING_MISMATCH", "Pending request does not match CONTROL_AUTH binding")

            affected_ids: list[str] = []

            if op == "promote_session":
                target = nxt["objects"].get(ticket["target_object_id"])
                if target is None:
                    raise AuthCommitError("STALE_TARGET_VERSION", f"Target {ticket['target_object_id']!r} not found")
                if target.get("object_type") != ticket["target_object_type"]:
                    raise AuthCommitError(
                        "AUTH_EFFECT_MISMATCH",
                        f"Target object_type {target.get('object_type')!r} != ticket {ticket['target_object_type']!r}",
                    )
                if not ticket.get("target_version_sha256") or target.get("version_sha256") != ticket["target_version_sha256"]:
                    raise AuthCommitError("STALE_TARGET_VERSION", "CAS target_version_sha256 required and must match")
                if target.get("state") != "UNCONFIRMED_LOCAL":
                    raise AuthCommitError(
                        "STALE_TARGET_VERSION",
                        f"promote_session requires target state=='UNCONFIRMED_LOCAL', got {target.get('state')!r}",
                    )
                _check_non_plain_structural_gate(
                    seg_metas=[target],
                    acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                    acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                )
                target["state"] = "AUTHORIZED_SESSION"
                target["propagation_scope"] = "session_only"
                target["projection_eligibility"] = "confirmed_authoritative"
                target["auth_id"] = auth_id
                target["object_lease_expires_at_utc"] = ticket["object_lease_expires_at_utc"]
                target["updated_commit_seq"] = next_seq
                target["version_sha256"] = compute_object_version_sha256(target)
                affected_ids.append(target["object_id"])

            elif op == "pin_direct":
                if ticket["origin"] != "operator_direct":
                    raise AuthCommitError("PROPOSAL_BINDING_MISMATCH", "pin_direct requires origin=='operator_direct'")
                obj_id = ticket["target_object_id"]
                if obj_id in nxt["objects"]:
                    raise AuthCommitError(
                        "OBJECT_ID_ALREADY_EXISTS",
                        f"pin_direct cannot overwrite existing object_id {obj_id!r}",
                    )
                seg_metas = [replacement_seg_meta] if replacement_seg_meta is not None else []
                _check_non_plain_structural_gate(
                    seg_metas=seg_metas,
                    acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                    acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                )
                text_val = ticket["operator_canonical_label"] or replacement_text or ""
                if not text_val:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", "pin_direct requires non-empty text/label")
                obj = {
                    "object_id": obj_id,
                    "object_type": ticket["target_object_type"],
                    "protocol_version": PROTOCOL_VERSION,
                    "op": "pin_direct",
                    "state": "AUTHORIZED_SESSION",
                    "lifecycle_horizon": "open",
                    "created_turn_id": nxt.get("active_turn_id"),
                    "created_turn_seq": int(nxt.get("turn_seq", 0)),
                    "propagation_scope": "session_only",
                    "source_escalation_policy": "operator_promotable",
                    "projection_eligibility": "confirmed_authoritative",
                    "text": text_val,
                    "operator_canonical_label": ticket["operator_canonical_label"],
                    "content_sha256": _sha256_hex(text_val.encode("utf-8")),
                    "source_thread_id": self.thread_id,
                    "bound_target_thread_id": self.thread_id,
                    "segment_kind": (replacement_seg_meta or {}).get("segment_kind", "plain_text"),
                    "structural_parent_id": (replacement_seg_meta or {}).get("structural_parent_id"),
                    "boundary_confidence": (replacement_seg_meta or {}).get("boundary_confidence", "high"),
                    "contains_unresolved_structure": bool((replacement_seg_meta or {}).get("contains_unresolved_structure", False)),
                    "origin_proof": (replacement_seg_meta or {}).get("origin_proof"),
                    "source_provenance_sha256": ticket["source_provenance_sha256"],
                    "auth_id": auth_id,
                    "object_lease_expires_at_utc": ticket["object_lease_expires_at_utc"],
                    "withdrawal_reason": None,
                    "created_commit_seq": next_seq,
                    "updated_commit_seq": next_seq,
                }
                obj["version_sha256"] = compute_object_version_sha256(obj)
                nxt["objects"][obj_id] = obj
                affected_ids.append(obj_id)

            elif op == "constraint_replace":
                target = nxt["objects"].get(ticket["target_object_id"])
                if target is None or target.get("object_type") != "constraint":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target constraint not found")
                if target.get("version_sha256") != ticket["target_version_sha256"]:
                    raise AuthCommitError("STALE_TARGET_VERSION", "CAS conflict: target constraint already mutated")
                if target.get("state") == "WITHDRAWN_OR_EXPIRED":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target constraint already withdrawn")

                smeta = (pending_req or {}).get("source_seg") or replacement_seg_meta
                tmeta = (pending_req or {}).get("trigger_seg")
                metas_to_check = [m for m in (smeta, tmeta) if m is not None]
                _check_non_plain_structural_gate(
                    seg_metas=metas_to_check,
                    acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                    acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                )
                # Withdraw prior constraint
                target["state"] = "WITHDRAWN_OR_EXPIRED"
                target["projection_eligibility"] = "withdrawn_or_expired"
                target["withdrawal_reason"] = "replaced_by_control_auth"
                target["updated_commit_seq"] = next_seq
                target["version_sha256"] = compute_object_version_sha256(target)

                # Create replacement constraint: NEVER silently inherits prior cross-session permission!
                rep_text = ticket["operator_canonical_label"] or (smeta or {}).get("text") or replacement_text or ""
                if not rep_text:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", "Replacement constraint text missing")
                rep_id = ticket["replacement_candidate_id"] or derive_object_id(f"replace:{target['object_id']}:{next_seq}:{rep_text}")
                if rep_id in nxt["objects"]:
                    raise AuthCommitError("OBJECT_ID_ALREADY_EXISTS", f"Replacement object_id {rep_id!r} already exists")
                rep_obj = {
                    "object_id": rep_id,
                    "object_type": "constraint",
                    "protocol_version": PROTOCOL_VERSION,
                    "op": "constraint_replace",
                    "state": "AUTHORIZED_SESSION",
                    "lifecycle_horizon": "open",
                    "created_turn_id": nxt.get("active_turn_id"),
                    "created_turn_seq": int(nxt.get("turn_seq", 0)),
                    # Explicitly defaults to session_only; never inherits cross-session scope silently!
                    "propagation_scope": "session_only",
                    "source_escalation_policy": "operator_promotable",
                    "projection_eligibility": "confirmed_authoritative",
                    "text": rep_text,
                    "operator_canonical_label": ticket["operator_canonical_label"],
                    "content_sha256": _sha256_hex(rep_text.encode("utf-8")),
                    "source_thread_id": self.thread_id,
                    "bound_target_thread_id": self.thread_id,
                    "segment_kind": (smeta or {}).get("segment_kind", "plain_text"),
                    "structural_parent_id": (smeta or {}).get("structural_parent_id"),
                    "boundary_confidence": (smeta or {}).get("boundary_confidence", "high"),
                    "contains_unresolved_structure": bool((smeta or {}).get("contains_unresolved_structure", False)),
                    "origin_proof": (smeta or {}).get("origin_proof"),
                    "source_provenance_sha256": (smeta or {}).get("source_provenance_sha256") or ticket["source_provenance_sha256"],
                    "auth_id": auth_id,
                    "object_lease_expires_at_utc": ticket["object_lease_expires_at_utc"],
                    "withdrawal_reason": None,
                    "replaces_object_id": target["object_id"],
                    "created_commit_seq": next_seq,
                    "updated_commit_seq": next_seq,
                }
                rep_obj["version_sha256"] = compute_object_version_sha256(rep_obj)
                nxt["objects"][rep_id] = rep_obj
                affected_ids.extend([target["object_id"], rep_id])

            elif op == "constraint_revoke":
                target = nxt["objects"].get(ticket["target_object_id"])
                if target is None or target.get("object_type") != "constraint":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target constraint not found")
                if target.get("version_sha256") != ticket["target_version_sha256"]:
                    raise AuthCommitError("STALE_TARGET_VERSION", "CAS conflict: target constraint already mutated")
                if target.get("state") == "WITHDRAWN_OR_EXPIRED":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target constraint already withdrawn")
                tmeta = (pending_req or {}).get("trigger_seg")
                if tmeta is not None:
                    _check_non_plain_structural_gate(
                        seg_metas=[tmeta],
                        acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                        acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                    )
                target["state"] = "WITHDRAWN_OR_EXPIRED"
                target["projection_eligibility"] = "withdrawn_or_expired"
                target["withdrawal_reason"] = "revoked_by_control_auth"
                target["updated_commit_seq"] = next_seq
                target["version_sha256"] = compute_object_version_sha256(target)
                affected_ids.append(target["object_id"])

            elif op == "head_supersede":
                target = nxt["objects"].get(ticket["target_object_id"])
                if target is None or target.get("object_type") != "head":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target head not found")
                if target.get("version_sha256") != ticket["target_version_sha256"]:
                    raise AuthCommitError("STALE_TARGET_VERSION", "CAS conflict: target head already mutated")
                smeta = (pending_req or {}).get("source_seg") or replacement_seg_meta
                if smeta is not None:
                    _check_non_plain_structural_gate(
                        seg_metas=[smeta],
                        acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                        acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                    )
                target["state"] = "WITHDRAWN_OR_EXPIRED"
                target["projection_eligibility"] = "withdrawn_or_expired"
                target["withdrawal_reason"] = "superseded_by_control_auth"
                target["updated_commit_seq"] = next_seq
                target["version_sha256"] = compute_object_version_sha256(target)

                rep_text = ticket["operator_canonical_label"] or (smeta or {}).get("text") or replacement_text or ""
                rep_id = ticket["replacement_candidate_id"] or derive_object_id(f"head_super:{target['object_id']}:{next_seq}:{rep_text}")
                if rep_id in nxt["objects"]:
                    raise AuthCommitError("OBJECT_ID_ALREADY_EXISTS", f"Replacement head object_id {rep_id!r} already exists")
                rep_obj = {
                    "object_id": rep_id,
                    "object_type": "head",
                    "protocol_version": PROTOCOL_VERSION,
                    "op": "head_supersede",
                    "state": "AUTHORIZED_SESSION",
                    "lifecycle_horizon": (pending_req or {}).get("proposed_horizon", "open"),
                    "created_turn_id": nxt.get("active_turn_id"),
                    "created_turn_seq": int(nxt.get("turn_seq", 0)),
                    # Never silently inherits target head's cross-session scope!
                    "propagation_scope": "session_only",
                    "source_escalation_policy": "operator_promotable",
                    "projection_eligibility": "confirmed_authoritative",
                    "text": rep_text,
                    "operator_canonical_label": ticket["operator_canonical_label"],
                    "content_sha256": _sha256_hex(rep_text.encode("utf-8")),
                    "source_thread_id": self.thread_id,
                    "bound_target_thread_id": self.thread_id,
                    "segment_kind": (smeta or {}).get("segment_kind", "plain_text"),
                    "structural_parent_id": (smeta or {}).get("structural_parent_id"),
                    "boundary_confidence": (smeta or {}).get("boundary_confidence", "high"),
                    "contains_unresolved_structure": bool((smeta or {}).get("contains_unresolved_structure", False)),
                    "origin_proof": (smeta or {}).get("origin_proof"),
                    "source_provenance_sha256": (smeta or {}).get("source_provenance_sha256") or ticket["source_provenance_sha256"],
                    "auth_id": auth_id,
                    "object_lease_expires_at_utc": ticket["object_lease_expires_at_utc"],
                    "withdrawal_reason": None,
                    "supersedes_object_id": target["object_id"],
                    "created_commit_seq": next_seq,
                    "updated_commit_seq": next_seq,
                }
                rep_obj["version_sha256"] = compute_object_version_sha256(rep_obj)
                nxt["objects"][rep_id] = rep_obj
                affected_ids.extend([target["object_id"], rep_id])

            elif op == "head_shelve":
                target = nxt["objects"].get(ticket["target_object_id"])
                if target is None or target.get("object_type") != "head":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target head not found")
                if target.get("version_sha256") != ticket["target_version_sha256"]:
                    raise AuthCommitError("STALE_TARGET_VERSION", "CAS conflict: target head already mutated")
                smeta = (pending_req or {}).get("source_seg") or replacement_seg_meta
                if smeta is not None:
                    _check_non_plain_structural_gate(
                        seg_metas=[smeta],
                        acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                        acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                    )
                elif target.get("origin_proof") is not None:
                    _check_non_plain_structural_gate(
                        seg_metas=[target],
                        acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                        acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                    )
                target["state"] = "WITHDRAWN_OR_EXPIRED"
                target["projection_eligibility"] = "withdrawn_or_expired"
                target["withdrawal_reason"] = "shelved_by_control_auth"
                target["updated_commit_seq"] = next_seq
                target["version_sha256"] = compute_object_version_sha256(target)

                meta_src = smeta if smeta is not None else target
                shelf_text = ticket["operator_canonical_label"] or (smeta or {}).get("text") or target["text"]
                shelf_id = ticket["replacement_candidate_id"] or derive_object_id(f"shelved:{target['object_id']}:{next_seq}")
                if shelf_id in nxt["objects"]:
                    raise AuthCommitError("OBJECT_ID_ALREADY_EXISTS", f"Shelf object_id {shelf_id!r} already exists")
                shelf_obj = {
                    "object_id": shelf_id,
                    "object_type": "shelf",
                    "protocol_version": PROTOCOL_VERSION,
                    "op": "head_shelve",
                    "state": "AUTHORIZED_SESSION",
                    "lifecycle_horizon": "open",
                    "created_turn_id": nxt.get("active_turn_id"),
                    "created_turn_seq": int(nxt.get("turn_seq", 0)),
                    "propagation_scope": "session_only",
                    "source_escalation_policy": "operator_promotable",
                    "projection_eligibility": "confirmed_authoritative",
                    "text": shelf_text,
                    "operator_canonical_label": ticket["operator_canonical_label"],
                    "content_sha256": _sha256_hex(shelf_text.encode("utf-8")),
                    "source_thread_id": self.thread_id,
                    "bound_target_thread_id": self.thread_id,
                    "segment_kind": meta_src.get("segment_kind", "plain_text"),
                    "structural_parent_id": meta_src.get("structural_parent_id"),
                    "boundary_confidence": meta_src.get("boundary_confidence", "high"),
                    "contains_unresolved_structure": bool(meta_src.get("contains_unresolved_structure", False)),
                    "origin_proof": copy.deepcopy(meta_src.get("origin_proof")),
                    "source_provenance_sha256": meta_src.get("source_provenance_sha256") or ticket["source_provenance_sha256"],
                    "auth_id": auth_id,
                    "object_lease_expires_at_utc": ticket["object_lease_expires_at_utc"],
                    "withdrawal_reason": None,
                    "shelved_from_object_id": target["object_id"],
                    "created_commit_seq": next_seq,
                    "updated_commit_seq": next_seq,
                }
                shelf_obj["version_sha256"] = compute_object_version_sha256(shelf_obj)
                nxt["objects"][shelf_id] = shelf_obj
                affected_ids.extend([target["object_id"], shelf_id])

            elif op == "shelf_reopen":
                target = nxt["objects"].get(ticket["target_object_id"])
                if target is None or target.get("object_type") != "shelf":
                    raise AuthCommitError("STALE_TARGET_VERSION", "Target shelf not found")
                if target.get("version_sha256") != ticket["target_version_sha256"]:
                    raise AuthCommitError("STALE_TARGET_VERSION", "CAS conflict: target shelf already mutated")
                tmeta = (pending_req or {}).get("trigger_seg")
                if tmeta is not None:
                    _check_non_plain_structural_gate(
                        seg_metas=[tmeta],
                        acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                        acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                    )
                target["state"] = "WITHDRAWN_OR_EXPIRED"
                target["projection_eligibility"] = "withdrawn_or_expired"
                target["withdrawal_reason"] = "reopened_by_control_auth"
                target["updated_commit_seq"] = next_seq
                target["version_sha256"] = compute_object_version_sha256(target)
                affected_ids.append(target["object_id"])

            else:
                raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Op {op!r} is not an intra-session op")

            if pending_req is not None:
                pending_req["state"] = "APPROVED"
                pending_req["approved_by_auth_id"] = auth_id
                pending_req["approved_commit_seq"] = next_seq

            receipt = {
                "auth_id": auth_id,
                "authorized_op": op,
                "commit_seq": next_seq,
                "export_intent_digest_sha256": export_digest,
                "consumption_digest_sha256": cons_digest,
                "affected_object_ids": affected_ids,
            }
            nxt["local_auth_ledger"][auth_id] = {
                "status": "CONSUMED",
                "ticket": ticket,
                "bound_target_thread_id": self.thread_id,
                "consumption_digest_sha256": cons_digest,
                "commit_seq": next_seq,
                "receipt": receipt,
            }
            nxt["mint_idempotency_index"][request.mint_idempotency_key] = export_digest
            nxt["idempotency_index"][request.mint_idempotency_key] = {
                "auth_id": auth_id,
                "commit_seq": next_seq,
                "consumption_digest_sha256": cons_digest,
            }
            nxt["journal_events"].append(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "event": "CONTROL_AUTH_COMMITTED",
                    "auth_id": auth_id,
                    "authorized_op": op,
                    "affected_object_ids": affected_ids,
                    "commit_seq": next_seq,
                }
            )
            self._execute_4step_commit_locked(
                prev_tip=prev,
                next_tip=nxt,
                tx_id=f"auth-{os.getpid()}-{next_seq}",
                idempotency_key=request.mint_idempotency_key,
                consumption_digest_sha256=cons_digest,
            )
            return receipt

    # ------------------------------------------------------------------
    # Two-Phase Cross-Session Minimal Bundle Export (Phase 1) & Import (Phase 2)
    # ------------------------------------------------------------------

    def export_minimal_bundle(
        self,
        *,
        caller: ControlCaller,
        selected_object_ids: Sequence[str],
        mint_idempotency_prefix: str,
        minted_at_utc: str,
        auth_consumption_expires_at_utc: str,
        object_lease_expires_at_utc: str | None = None,
        target_binding_mode: str = "single_claim_on_bind",
        pre_pinned_target_thread_id: str | None = None,
        acknowledge_non_plain_by_id: Mapping[str, tuple[bool, str | None]] | None = None,
        operator_labels_by_id: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Phase 1 (Session A): Mint 1:1 cross-session tickets & build zero-leakage minimal bundle."""
        self._require_not_unknown()
        if self.auth_registry is None:
            raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", "HostAuthRegistry required for cross-session export")
        self.auth_registry.authorize_caller(caller)
        if target_binding_mode not in ("single_claim_on_bind", "pre_pinned_target"):
            raise AuthCommitError("INVALID_TARGET_BINDING_MODE", f"Invalid cross-session binding mode: {target_binding_mode!r}")

        tip = self.read_committed_tip()
        ack_map = acknowledge_non_plain_by_id or {}
        label_map = operator_labels_by_id or {}
        exported_items: list[dict[str, Any]] = []

        with acquire_commit_locks(control_root=self.auth_registry.control_root, profile_dir=None, need_control_lock=True):
            for obj_id in selected_object_ids:
                obj = tip["objects"].get(obj_id)
                if obj is None:
                    raise AuthCommitError("STALE_TARGET_VERSION", f"Selected object {obj_id!r} not found in Session A")
                if obj.get("state") not in ("UNCONFIRMED_LOCAL", "AUTHORIZED_SESSION"):
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Object {obj_id!r} in state {obj.get('state')!r} cannot be exported")
                if obj.get("lifecycle_horizon") != "open":
                    raise AuthCommitError("SOURCE_FORBIDS_WIDENING", f"Object {obj_id!r} horizon {obj.get('lifecycle_horizon')!r} != 'open'")
                if obj.get("source_escalation_policy") == "source_forbids_widening":
                    raise AuthCommitError("SOURCE_FORBIDS_WIDENING", f"Object {obj_id!r} forbids cross-session widening")
                if obj.get("origin_proof") is None:
                    raise AuthCommitError("SOURCE_UNVERIFIED", f"Object {obj_id!r} lacks uaea.seg_origin_proof.v3")

                ack_flag, ack_parent = ack_map.get(obj_id, (False, None))
                ack_flag = _require_strict_bool(ack_flag, "acknowledge_non_plain_or_ambiguous_source")
                _check_non_plain_structural_gate(
                    seg_metas=[obj],
                    acknowledge_non_plain_or_ambiguous_source=ack_flag,
                    acknowledged_structural_parent_id=ack_parent,
                )

                op_label = label_map.get(obj_id)
                mint_key = f"{mint_idempotency_prefix}:{obj_id}:{obj['version_sha256']}"
                req = AuthTicketRequest(
                    origin="operator_direct",
                    pending_request_id=None,
                    proposal_sha256=None,
                    authorized_op="promote_cross_session",
                    target_object_type=obj["object_type"],
                    target_object_id=obj["object_id"],
                    target_version_sha256=obj["version_sha256"],
                    target_content_sha256=obj["content_sha256"],
                    replacement_candidate_id=None,
                    replacement_version_sha256=None,
                    replacement_content_sha256=None,
                    operator_canonical_label=op_label,
                    source_provenance_sha256=obj["source_provenance_sha256"],
                    acknowledge_non_plain_or_ambiguous_source=ack_flag,
                    acknowledged_structural_parent_id=ack_parent,
                    authorized_propagation_scope="cross_session",
                    source_thread_id=self.thread_id,
                    target_binding_mode=target_binding_mode,
                    pre_pinned_target_thread_id=pre_pinned_target_thread_id,
                    minted_at_utc=minted_at_utc,
                    auth_consumption_expires_at_utc=auth_consumption_expires_at_utc,
                    object_lease_expires_at_utc=object_lease_expires_at_utc,
                    mint_idempotency_key=mint_key,
                )
                ticket = self.auth_registry.mint_cross_session_ticket(caller=caller, request=req, _already_locked=True)
                exported_items.append(
                    {
                        "object_type": obj["object_type"],
                        "object_id": obj["object_id"],
                        "source_version_sha256": obj["version_sha256"],
                        "text": op_label if op_label is not None else obj["text"],
                        "content_sha256": _sha256_hex((op_label if op_label is not None else obj["text"]).encode("utf-8")),
                        "operator_canonical_label": op_label,
                        "origin_proof": copy.deepcopy(obj["origin_proof"]),
                        "auth_ref": {
                            "auth_id": ticket["auth_id"],
                            "export_intent_digest_sha256": ticket["export_intent_digest_sha256"],
                        },
                    }
                )

        bundle: dict[str, Any] = {
            "schema": MINIMAL_BUNDLE_SCHEMA,
            "protocol_version": PROTOCOL_VERSION,
            "source_thread_id": self.thread_id,
            "items": exported_items,
        }
        assert_no_bundle_path_injection(bundle)
        return bundle

    def import_minimal_bundle(
        self,
        *,
        bundle: Mapping[str, Any],
        import_idempotency_key: str,
        now_utc: str | None = None,
        writer_role: str = "host_coordinator",
    ) -> dict[str, Any]:
        """Phase 2 (Session B startup pre-Turn-B1): Atomically validate ALL items, claim 1:1 tickets, & commit into <prof_b>."""
        self._require_not_unknown()
        if writer_role == "untrusted_sidecar":
            raise AuthCommitError("SIDE_CHANNEL_AUTH_FORBIDDEN", "untrusted_sidecar cannot import cross-session bundles")
        if self.auth_registry is None:
            raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", "HostAuthRegistry required for bundle import")
        if not isinstance(bundle, Mapping) or bundle.get("schema") != MINIMAL_BUNDLE_SCHEMA:
            raise AuthCommitError(
                "UNSUPPORTED_BUNDLE_SCHEMA",
                f"Expected {MINIMAL_BUNDLE_SCHEMA!r}, got {bundle.get('schema') if isinstance(bundle, Mapping) else type(bundle).__name__!r}",
            )
        if type(bundle.get("protocol_version")) is not int or bundle["protocol_version"] != PROTOCOL_VERSION:
            raise AuthCommitError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "Bundle missing protocol_version == 3")
        assert_no_bundle_path_injection(bundle)

        # P1-W1-7: Enforce closed root bundle schema & non-wildcard source_thread_id.
        expected_bundle_keys = {"schema", "protocol_version", "source_thread_id", "items"}
        if set(bundle.keys()) != expected_bundle_keys:
            raise AuthCommitError("UNSUPPORTED_BUNDLE_SCHEMA", f"Unexpected/missing bundle keys: {sorted(bundle.keys())}")
        bundle_source_tid = bundle.get("source_thread_id")
        if not isinstance(bundle_source_tid, str) or _is_forbidden_target_token(bundle_source_tid):
            raise AuthCommitError("GLOBAL_OR_WILDCARD_TARGET_FORBIDDEN", f"Invalid bundle source_thread_id: {bundle_source_tid!r}")

        items = bundle.get("items")
        if not isinstance(items, list) or not items:
            raise AuthCommitError("EMPTY_BUNDLE_ITEMS", "Minimal bundle must contain >= 1 authorized item")

        expected_item_keys = {
            "object_type",
            "object_id",
            "source_version_sha256",
            "text",
            "content_sha256",
            "operator_canonical_label",
            "origin_proof",
            "auth_ref",
        }
        now_dt = _parse_utc(now_utc or _utc_now_iso())

        # Strict deadlock-free global lock order: <control_root>/commit.lock FIRST -> <prof_b>/commit.lock SECOND.
        with acquire_commit_locks(
            control_root=self.auth_registry.control_root,
            profile_dir=self.profile_dir,
            need_control_lock=True,
        ):
            if self.intent_path.exists():
                raise AuthCommitError("COMMIT_STATE_UNKNOWN", "Unclosed commit_intent.json present in target profile")
            prev = self._load_and_verify_disk_tip()
            if prev.get("m5_arm") == "B_OFF" or self.m5_arm == "B_OFF":
                raise AuthCommitError(
                    "M5_B_OFF_IMPORT_FORBIDDEN",
                    "M5 B_OFF profile forbids importing cross-session minimal bundles",
                )
            if str(prev.get("working_memory_mode", "off")) != "off" or self.working_memory_mode != "off":
                raise AuthCommitError(
                    "CROSS_SESSION_WORKING_MEMORY_FORBIDDEN",
                    "Cross-session minimal bundle import requires target profile working_memory_mode=='off'",
                )

            # PHASE A: Pre-validate 100% of items BEFORE writing ANY .claim.json or committing to <prof_b>!
            seen_auth_ids: set[str] = set()
            seen_object_ids: set[str] = set()
            idempotent_entries: list[tuple[str, str]] = []
            pending_imports: list[dict[str, Any]] = []

            for item in items:
                if not isinstance(item, Mapping) or set(item.keys()) != expected_item_keys:
                    raise AuthCommitError("UNSUPPORTED_BUNDLE_SCHEMA", "Bundle item failed closed schema check")
                auth_ref = item.get("auth_ref")
                if not isinstance(auth_ref, Mapping) or set(auth_ref.keys()) != {"auth_id", "export_intent_digest_sha256"}:
                    raise AuthCommitError("UNTRUSTED_OR_UNKNOWN_AUTH_ROOT", "Bundle auth_ref may contain only auth_id & export_intent_digest_sha256")
                auth_id = str(auth_ref["auth_id"])
                if auth_id in seen_auth_ids:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Duplicate auth_id {auth_id!r} in bundle")
                seen_auth_ids.add(auth_id)

                ticket = self.auth_registry.load_trusted_ticket(auth_id)
                if ticket["export_intent_digest_sha256"] != auth_ref["export_intent_digest_sha256"]:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Bundle digest disagrees with trusted ticket {auth_id}")
                if ticket["source_thread_id"] != bundle_source_tid:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", "Bundle source_thread_id disagrees with trusted ticket")
                if ticket["source_thread_id"] == self.thread_id:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", "Cross-session bound_target_thread_id must differ from source_thread_id")

                # Verify every closed bundle item field matches the trusted ticket!
                if (
                    item["object_id"] != ticket["target_object_id"]
                    or item["object_type"] != ticket["target_object_type"]
                    or item["source_version_sha256"] != ticket["target_version_sha256"]
                    or item["operator_canonical_label"] != ticket["operator_canonical_label"]
                    or not isinstance(item["text"], str)
                    or item["content_sha256"] != _sha256_hex(item["text"].encode("utf-8"))
                ):
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Bundle item fields tampered relative to trusted ticket {auth_id}")

                obj_id = ticket["target_object_id"]
                if obj_id in seen_object_ids:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Duplicate target object_id {obj_id!r} in bundle")
                seen_object_ids.add(obj_id)

                # Enforce Trust-Domain matrix (P0-1)
                self.auth_registry.verify_trust_domain_ticket(ticket=ticket, bound_target_thread_id=self.thread_id)

                cons_digest = compute_consumption_digest(ticket["export_intent_digest_sha256"], self.thread_id)
                item_idem_key = f"{import_idempotency_key}:{auth_id}"

                # Reconcile prior claim against SOLE LOGICAL COMMIT ANCHOR (<prof_b>/committed_state_tip.json)
                existing_consumed = prev["consumed_ticket_ids"].get(auth_id)
                prior_claim = self.auth_registry.load_claim(auth_id)

                if existing_consumed is not None:
                    if (
                        isinstance(existing_consumed, dict)
                        and existing_consumed.get("bound_target_thread_id") == self.thread_id
                        and existing_consumed.get("consumption_digest_sha256") == cons_digest
                        and existing_consumed.get("idempotency_key") == item_idem_key
                    ):
                        idempotent_entries.append((existing_consumed["imported_object_id"], auth_id))
                        continue
                    raise AuthCommitError("AUTH_ALREADY_CONSUMED", f"Ticket {auth_id!r} already consumed in target profile")

                if prior_claim is not None:
                    c_status = prior_claim.get("status")
                    if c_status == "CONSUMED":
                        raise AuthCommitError("AUTH_ALREADY_CONSUMED", f"Ticket {auth_id!r} already CONSUMED by {prior_claim.get('bound_target_thread_id')!r}")
                    if c_status == "CLAIMING":
                        if prior_claim.get("bound_target_thread_id") != self.thread_id:
                            raise AuthCommitError(
                                "AUTH_CLAIM_LOCKED_TO_OTHER_TARGET",
                                f"Ticket {auth_id!r} currently locked in CLAIMING by {prior_claim.get('bound_target_thread_id')!r}",
                            )
                        if (
                            prior_claim.get("idempotency_key") != item_idem_key
                            or prior_claim.get("consumption_digest_sha256") != cons_digest
                        ):
                            raise AuthCommitError(
                                "AUTH_EFFECT_MISMATCH",
                                f"Retry CLAIMING parameters mismatch for ticket {auth_id!r}",
                            )
                    else:
                        raise AuthCommitError("COMMIT_STATE_UNKNOWN", f"Corrupt claim status for {auth_id!r}")

                if now_dt > _parse_utc(ticket["auth_consumption_expires_at_utc"]):
                    raise AuthCommitError("AUTH_TICKET_EXPIRED", f"Cross-session ticket {auth_id!r} expired")

                # Verify dual-coordinate origin proof strictly via Host source_registry (0 fallback!)
                origin_res = verify_origin_proof(
                    item["origin_proof"],
                    registry=self.auth_registry.source_registry,
                    operator_canonical_label=ticket.get("operator_canonical_label"),
                )
                if not origin_res.verified or origin_res.authorized_seg_text_or_label is None:
                    raise AuthCommitError(origin_res.failure_code or "SOURCE_UNVERIFIED", f"Origin verification failed for {auth_id}")
                if origin_res.proof_digest_sha256 != ticket["source_provenance_sha256"]:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", "Origin proof digest mismatches ticket source_provenance_sha256")

                auth_text = origin_res.authorized_seg_text_or_label
                auth_text_sha = _sha256_hex(auth_text.encode("utf-8"))
                if auth_text != item["text"]:
                    raise AuthCommitError("AUTH_EFFECT_MISMATCH", f"Bundle text disagrees with verified origin text for {auth_id}")
                if ticket.get("operator_canonical_label") is None:
                    if auth_text_sha != ticket["target_content_sha256"]:
                        raise AuthCommitError(
                            "AUTH_EFFECT_MISMATCH",
                            f"Verified segment content hash disagrees with ticket target_content_sha256 for {auth_id}",
                        )
                else:
                    if auth_text_sha != ticket["operator_label_sha256"]:
                        raise AuthCommitError(
                            "AUTH_EFFECT_MISMATCH",
                            f"Authorized canonical label hash disagrees with ticket operator_label_sha256 for {auth_id}",
                        )

                _check_non_plain_structural_gate(
                    seg_metas=[item["origin_proof"]],
                    acknowledge_non_plain_or_ambiguous_source=ticket["acknowledge_non_plain_or_ambiguous_source"],
                    acknowledged_structural_parent_id=ticket["acknowledged_structural_parent_id"],
                )

                pending_imports.append(
                    {
                        "auth_id": auth_id,
                        "ticket": ticket,
                        "item": item,
                        "cons_digest": cons_digest,
                        "item_idem_key": item_idem_key,
                        "auth_text": auth_text,
                        "auth_text_sha": auth_text_sha,
                        "proof_digest": origin_res.proof_digest_sha256,
                    }
                )

            imported_ids = [oid for oid, _ in idempotent_entries]
            consumed_auth_ids = [aid for _, aid in idempotent_entries]

            if idempotent_entries and not pending_imports:
                self._reconcile_cross_session_claims_locked(prev, is_recovery=False)
                return {
                    "bound_target_thread_id": self.thread_id,
                    "commit_seq": int(prev["commit_seq"]),
                    "imported_object_ids": imported_ids,
                    "consumed_auth_ids": consumed_auth_ids,
                }

            # PHASE B: All items pre-validated -> write CLAIMING locks, then commit ALL items in ONE atomic 4-step tip replace!
            for p in pending_imports:
                claiming_doc = {
                    "schema": CLAIM_SCHEMA,
                    "protocol_version": PROTOCOL_VERSION,
                    "auth_id": p["auth_id"],
                    "status": "CLAIMING",
                    "bound_target_thread_id": self.thread_id,
                    "idempotency_key": p["item_idem_key"],
                    "consumption_digest_sha256": p["cons_digest"],
                    "commit_seq": None,
                }
                self.auth_registry.write_claim_locked(p["auth_id"], claiming_doc, phase="claim_claiming")
                self.io.after_claim_before_tip_replace(p["auth_id"])

            nxt = copy.deepcopy(prev)
            next_seq = int(prev["commit_seq"]) + 1
            for p in pending_imports:
                ticket = p["ticket"]
                item = p["item"]
                auth_id = p["auth_id"]
                obj_id = ticket["target_object_id"]
                imported_obj: dict[str, Any] = {
                    "object_id": obj_id,
                    "object_type": ticket["target_object_type"],
                    "protocol_version": PROTOCOL_VERSION,
                    "op": "promote_cross_session",
                    "state": "AUTHORIZED_CROSS_SESSION",
                    "lifecycle_horizon": "open",
                    "created_turn_id": nxt.get("active_turn_id"),
                    "created_turn_seq": int(nxt.get("turn_seq", 0)),
                    "propagation_scope": "single_target_cross_session",
                    "source_escalation_policy": "operator_promotable",
                    "projection_eligibility": "confirmed_authoritative",
                    "text": p["auth_text"],
                    "operator_canonical_label": ticket.get("operator_canonical_label"),
                    "content_sha256": p["auth_text_sha"],
                    "source_thread_id": ticket["source_thread_id"],
                    "bound_target_thread_id": self.thread_id,
                    "segment_kind": item["origin_proof"]["segment_kind"],
                    "structural_parent_id": item["origin_proof"]["structural_parent_id"],
                    "boundary_confidence": item["origin_proof"]["boundary_confidence"],
                    "contains_unresolved_structure": bool(item["origin_proof"]["contains_unresolved_structure"]),
                    "origin_proof": copy.deepcopy(item["origin_proof"]),
                    "source_provenance_sha256": p["proof_digest"],
                    "auth_id": auth_id,
                    "export_intent_digest_sha256": ticket["export_intent_digest_sha256"],
                    "consumption_digest_sha256": p["cons_digest"],
                    "object_lease_expires_at_utc": ticket["object_lease_expires_at_utc"],
                    "withdrawal_reason": None,
                    "created_commit_seq": next_seq,
                    "updated_commit_seq": next_seq,
                }
                imported_obj["version_sha256"] = compute_object_version_sha256(imported_obj)
                nxt["objects"][obj_id] = imported_obj
                nxt["consumed_ticket_ids"][auth_id] = {
                    "bound_target_thread_id": self.thread_id,
                    "idempotency_key": p["item_idem_key"],
                    "consumption_digest_sha256": p["cons_digest"],
                    "imported_object_id": obj_id,
                    "commit_seq": next_seq,
                }
                nxt["idempotency_index"][p["item_idem_key"]] = {
                    "auth_id": auth_id,
                    "commit_seq": next_seq,
                    "consumption_digest_sha256": p["cons_digest"],
                }
                nxt["journal_events"].append(
                    {
                        "protocol_version": PROTOCOL_VERSION,
                        "event": "CROSS_SESSION_IMPORT_COMMITTED",
                        "auth_id": auth_id,
                        "object_id": obj_id,
                        "source_thread_id": ticket["source_thread_id"],
                        "bound_target_thread_id": self.thread_id,
                        "commit_seq": next_seq,
                    }
                )
                imported_ids.append(obj_id)
                consumed_auth_ids.append(auth_id)

            self._execute_4step_commit_locked(
                prev_tip=prev,
                next_tip=nxt,
                tx_id=f"ximport-{os.getpid()}-{next_seq}",
                cross_session_auth_id=pending_imports[0]["auth_id"],
                idempotency_key=import_idempotency_key,
                consumption_digest_sha256=pending_imports[0]["cons_digest"],
            )

        return {
            "bound_target_thread_id": self.thread_id,
            "commit_seq": self.commit_seq,
            "imported_object_ids": imported_ids,
            "consumed_auth_ids": consumed_auth_ids,
        }

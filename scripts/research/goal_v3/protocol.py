"""UAEA v3 flat 100%-extractive sidecar protocol validator, SSE gate, and transport adapter.

Design invariants (Rev 3-v2 §6, §8):
- Strict RFC 8259 JSON parsing with pre-parse guards:
  * Strict UTF-8 + zero lone surrogates (U+D800..U+DFFF in raw bytes AND decoded strings).
  * <= 16,384 bytes, max nesting depth <= 4, max 64 fields, max 256 B per string.
  * Single root JSON object (raw_decode with zero trailing non-whitespace bytes).
  * Rejects duplicate keys at any depth (DUPLICATE_JSON_KEY).
  * Rejects NaN / Infinity / -Infinity (NON_FINITE_JSON_CONSTANT).
  * Rejects ALL float / exponent tokens via parse_float (FLOAT_TOKEN_FORBIDDEN, blocking [1e400]).
  * Permits NO numbers anywhere except exact root `type(version) is int and version == 3` (bool rejected).
- Closed root schema {"version": 3, "ops": [...]} (0 <= len(ops) <= 8).
- Closed flat scalar schemas for all 6 ops:
  head_propose, constraint_add, constraint_replace, constraint_revoke, shelve, shelf_reopen.
- Per-turn caps (<= 2 head_propose, <= 4 constraint_add, <= 2 shelve),
  frozen alias_snapshot resolution, max 1 mutation per underlying object_id
  (DUPLICATE_TARGET_OBJECT_MUTATION), same-partition check (CROSS_PARTITION_GAP_FORBIDDEN),
  CONFLICTING_SAME_SEGMENT_OPS, ILLEGAL_HORIZON_DOWNGRADE, atomic whole-proposal rejection.
- SSE completeness gate + pluggable SidecarTransportAdapter interface.
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .segmenter import SEGMENTER_VERSION, SegmentCatalog

PROTOCOL_VERSION = 3
MAX_RAW_PAYLOAD_BYTES = 16_384
MAX_JSON_DEPTH = 4
MAX_JSON_FIELDS = 64
MAX_STRING_BYTES = 256
MAX_OPS = 8
MAX_EXTRACTIVE_SEG_BYTES = 240

PER_TURN_OP_CAPS: dict[str, int] = {
    "head_propose": 2,
    "constraint_add": 4,
    "shelve": 2,
}

VALID_OPS: frozenset[str] = frozenset(
    {
        "head_propose",
        "constraint_add",
        "constraint_replace",
        "constraint_revoke",
        "shelve",
        "shelf_reopen",
    }
)

VALID_HORIZONS: frozenset[str] = frozenset({"open", "turn", "artifact"})
VALID_PROPOSED_SCOPES: frozenset[str] = frozenset({"turn_only", "session_only", "cross_session"})

_RFC8259_WS = " \t\r\n"

_CONTRACT_DESCRIPTOR: dict[str, Any] = {
    "protocol_version": PROTOCOL_VERSION,
    "segmenter_version": SEGMENTER_VERSION,
    "ops": sorted(VALID_OPS),
    "horizons": sorted(VALID_HORIZONS),
    "proposed_scopes": sorted(VALID_PROPOSED_SCOPES),
    "max_ops": MAX_OPS,
    "per_turn_caps": PER_TURN_OP_CAPS,
    "max_raw_payload_bytes": MAX_RAW_PAYLOAD_BYTES,
    "max_json_depth": MAX_JSON_DEPTH,
    "max_json_fields": MAX_JSON_FIELDS,
    "max_string_bytes": MAX_STRING_BYTES,
    "max_extractive_seg_bytes": MAX_EXTRACTIVE_SEG_BYTES,
}

PROTOCOL_V3_CONTRACT_SHA256: str = hashlib.sha256(
    json.dumps(_CONTRACT_DESCRIPTOR, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
).hexdigest()


class StrictJSONError(ValueError):
    """Raised on any RFC 8259 / resource-cap / token violation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ProposalValidationError(ValueError):
    """Raised when atomic v3 proposal validation rejects a payload."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AliasTarget:
    alias: str
    object_type: str  # "head" | "constraint" | "shelf"
    object_id: str
    version_sha256: str
    projection_eligibility: str
    lifecycle_horizon: str = "open"

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "version_sha256": self.version_sha256,
            "projection_eligibility": self.projection_eligibility,
            "lifecycle_horizon": self.lifecycle_horizon,
        }


@dataclass(frozen=True)
class AliasSnapshot:
    entries: Mapping[str, AliasTarget]
    alias_snapshot_sha256: str

    @classmethod
    def from_targets(cls, targets: Sequence[AliasTarget]) -> "AliasSnapshot":
        mapping: dict[str, AliasTarget] = {}
        for t in targets:
            if t.alias in mapping:
                raise ValueError(f"Duplicate alias in snapshot: {t.alias}")
            mapping[t.alias] = t
        ordered = [mapping[k].to_canonical_dict() for k in sorted(mapping)]
        digest = hashlib.sha256(
            json.dumps(ordered, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return cls(entries=mapping, alias_snapshot_sha256=digest)

    def get(self, alias: str) -> AliasTarget | None:
        return self.entries.get(alias)


@dataclass(frozen=True)
class ValidatedOp:
    op: str
    raw_op: Mapping[str, str]
    source_seg_id: str | None = None
    trigger_seg_id: str | None = None
    horizon: str | None = None
    proposed_scope: str | None = None
    target_alias: str | None = None
    parent_head_alias: str | None = None
    resolved_target: AliasTarget | None = None


@dataclass(frozen=True)
class ProposalValidationResult:
    valid: bool
    protocol_version: int | None
    ops: tuple[ValidatedOp, ...]
    proposal_sha256: str | None
    error_code: str | None = None
    error_message: str | None = None


def _has_lone_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _reject_float(token: str) -> Any:
    raise StrictJSONError("FLOAT_TOKEN_FORBIDDEN", f"Float/exponent JSON token forbidden: {token!r}")


def _reject_constant(token: str) -> Any:
    raise StrictJSONError("NON_FINITE_JSON_CONSTANT", f"Non-finite JSON constant forbidden: {token!r}")


def _strict_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise StrictJSONError("DUPLICATE_JSON_KEY", f"Duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def _enforce_tree_guards(node: Any, *, depth: int, field_counter: list[int], allow_root_version: bool = False) -> None:
    if depth > MAX_JSON_DEPTH:
        raise StrictJSONError("MAX_DEPTH_EXCEEDED", f"JSON nesting depth exceeded {MAX_JSON_DEPTH}")

    if isinstance(node, dict):
        field_counter[0] += len(node)
        if field_counter[0] > MAX_JSON_FIELDS:
            raise StrictJSONError("MAX_FIELDS_EXCEEDED", f"Total JSON fields exceeded {MAX_JSON_FIELDS}")
        for k, v in node.items():
            if not isinstance(k, str):
                raise StrictJSONError("INVALID_JSON_KEY", "JSON object key must be a string")
            if _has_lone_surrogate(k):
                raise StrictJSONError("LONE_SURROGATE_FORBIDDEN", "JSON key contains lone surrogate")
            if len(k.encode("utf-8")) > MAX_STRING_BYTES:
                raise StrictJSONError("STRING_TOO_LONG", f"JSON key exceeds {MAX_STRING_BYTES} bytes")
            if allow_root_version and depth == 1 and k == "version":
                if type(v) is not int or v != PROTOCOL_VERSION:
                    raise StrictJSONError(
                        "INVALID_PROTOCOL_VERSION",
                        f"Root version must be exact int {PROTOCOL_VERSION}, got {v!r} ({type(v).__name__})",
                    )
                continue
            _enforce_tree_guards(v, depth=depth + 1, field_counter=field_counter, allow_root_version=False)
        return

    if isinstance(node, list):
        for el in node:
            _enforce_tree_guards(el, depth=depth + 1, field_counter=field_counter, allow_root_version=False)
        return

    if isinstance(node, str):
        if _has_lone_surrogate(node):
            raise StrictJSONError("LONE_SURROGATE_FORBIDDEN", "JSON string contains lone surrogate")
        if len(node.encode("utf-8")) > MAX_STRING_BYTES:
            raise StrictJSONError("STRING_TOO_LONG", f"JSON string exceeds {MAX_STRING_BYTES} bytes")
        return

    if isinstance(node, bool):
        raise StrictJSONError("BOOLEAN_TOKEN_FORBIDDEN", "Boolean values are forbidden in v3 proposal payload")

    if isinstance(node, int):
        raise StrictJSONError("NUMBER_TOKEN_FORBIDDEN", f"Numeric value forbidden outside root version: {node!r}")

    if node is None:
        raise StrictJSONError("NULL_TOKEN_FORBIDDEN", "Null values are forbidden in v3 proposal payload")

    raise StrictJSONError("UNSUPPORTED_JSON_TYPE", f"Unsupported JSON value type: {type(node).__name__}")


def parse_strict_v3_json(raw_payload: bytes | str) -> dict[str, Any]:
    """Parse raw v3 sidecar proposal bytes with all Rev 3-v2 §8 pre-parse & token guards."""
    if isinstance(raw_payload, str):
        if _has_lone_surrogate(raw_payload):
            raise StrictJSONError("LONE_SURROGATE_FORBIDDEN", "Payload string contains lone surrogate")
        raw_bytes = raw_payload.encode("utf-8", errors="strict")
        text = raw_payload
    elif isinstance(raw_payload, (bytes, bytearray)):
        raw_bytes = bytes(raw_payload)
        if len(raw_bytes) > MAX_RAW_PAYLOAD_BYTES:
            raise StrictJSONError("PAYLOAD_TOO_LARGE", f"Payload size {len(raw_bytes)} exceeds {MAX_RAW_PAYLOAD_BYTES}")
        try:
            text = raw_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise StrictJSONError("INVALID_UTF8", f"Payload is not valid strict UTF-8: {exc}") from exc
        if _has_lone_surrogate(text):
            raise StrictJSONError("LONE_SURROGATE_FORBIDDEN", "Decoded payload contains lone surrogate")
    else:
        raise StrictJSONError("INVALID_PAYLOAD_TYPE", f"Expected bytes or str, got {type(raw_payload).__name__}")

    if len(raw_bytes) > MAX_RAW_PAYLOAD_BYTES:
        raise StrictJSONError("PAYLOAD_TOO_LARGE", f"Payload size {len(raw_bytes)} exceeds {MAX_RAW_PAYLOAD_BYTES}")

    idx = 0
    n = len(text)
    while idx < n and text[idx] in _RFC8259_WS:
        idx += 1
    if idx >= n:
        raise StrictJSONError("EMPTY_JSON_PAYLOAD", "Empty JSON payload")

    decoder = json.JSONDecoder(
        object_pairs_hook=_strict_object_pairs_hook,
        parse_float=_reject_float,
        parse_constant=_reject_constant,
    )
    try:
        parsed, end_idx = decoder.raw_decode(text, idx)
    except StrictJSONError:
        raise
    except json.JSONDecodeError as exc:
        raise StrictJSONError("INVALID_JSON_SYNTAX", f"Malformed RFC 8259 JSON: {exc}") from exc
    except ValueError as exc:
        raise StrictJSONError("INVALID_JSON_NUMBER_LENGTH", f"JSON numeric token rejected by parser limits: {exc}") from exc
    except RecursionError as exc:
        raise StrictJSONError("MAX_DEPTH_EXCEEDED", f"JSON nesting depth exceeded parser recursion limit: {exc}") from exc

    rem = text[end_idx:]
    if any(ch not in _RFC8259_WS for ch in rem):
        raise StrictJSONError("TRAILING_BYTES_FORBIDDEN", "Non-whitespace trailing content after root JSON object")

    if not isinstance(parsed, dict):
        raise StrictJSONError("ROOT_MUST_BE_OBJECT", f"Root JSON value must be object, got {type(parsed).__name__}")

    _enforce_tree_guards(parsed, depth=1, field_counter=[0], allow_root_version=True)
    return parsed


def _require_visible_seg(
    catalog: SegmentCatalog,
    seg_id: str,
    *,
    enforce_max_bytes: bool,
) -> Any:
    if seg_id not in catalog.visible_seg_ids:
        raise ProposalValidationError("SEGMENT_NOT_VISIBLE", f"Segment {seg_id!r} is missing or outside visible_seg_ids")
    seg = catalog.get(seg_id)
    if seg is None:
        raise ProposalValidationError("SEGMENT_NOT_FOUND", f"Segment {seg_id!r} not in catalog")
    if enforce_max_bytes and len(seg.text.encode("utf-8")) > MAX_EXTRACTIVE_SEG_BYTES:
        raise ProposalValidationError(
            "SEGMENT_EXCEEDS_MAX_BYTES",
            f"Segment {seg_id!r} exceeds {MAX_EXTRACTIVE_SEG_BYTES} UTF-8 bytes",
        )
    return seg


def _check_op_keys(op_dict: Mapping[str, Any], *, required: frozenset[str], optional: frozenset[str] = frozenset()) -> None:
    keys = set(op_dict.keys())
    missing = required - keys
    if missing:
        raise ProposalValidationError("MISSING_OP_KEY", f"Missing required keys for {op_dict.get('op')!r}: {sorted(missing)}")
    extra = keys - (required | optional)
    if extra:
        raise ProposalValidationError("UNEXPECTED_OP_KEY", f"Unexpected keys for {op_dict.get('op')!r}: {sorted(extra)}")
    for k, v in op_dict.items():
        if not isinstance(v, str) or not v:
            raise ProposalValidationError("INVALID_OP_SCALAR", f"Field {k!r} must be a non-empty string")


def validate_v3_proposal(
    raw_payload: bytes | str,
    *,
    catalog: SegmentCatalog,
    alias_snapshot: AliasSnapshot,
) -> ProposalValidationResult:
    """Atomically validate a v3 sidecar proposal. Invalid payloads NEVER degrade to ops=[]."""
    try:
        parsed = parse_strict_v3_json(raw_payload)
    except StrictJSONError as exc:
        return ProposalValidationResult(
            valid=False,
            protocol_version=None,
            ops=(),
            proposal_sha256=None,
            error_code=exc.code,
            error_message=exc.message,
        )

    try:
        root_keys = set(parsed.keys())
        if root_keys != {"version", "ops"}:
            missing = {"version", "ops"} - root_keys
            extra = root_keys - {"version", "ops"}
            if missing:
                raise ProposalValidationError("MISSING_ROOT_KEY", f"Missing root keys: {sorted(missing)}")
            raise ProposalValidationError("UNEXPECTED_ROOT_KEY", f"Unexpected root keys: {sorted(extra)}")

        version = parsed["version"]
        if type(version) is not int or version != PROTOCOL_VERSION:
            raise ProposalValidationError("INVALID_PROTOCOL_VERSION", f"Expected version == 3, got {version!r}")

        raw_ops = parsed["ops"]
        if not isinstance(raw_ops, list):
            raise ProposalValidationError("INVALID_OPS_TYPE", "Root 'ops' must be a JSON array")
        if len(raw_ops) > MAX_OPS:
            raise ProposalValidationError("MAX_OPS_EXCEEDED", f"ops count {len(raw_ops)} exceeds max {MAX_OPS}")

        op_counts: dict[str, int] = {}
        mutated_object_ids: set[str] = set()
        used_source_segs: set[str] = set()
        validated_ops: list[ValidatedOp] = []

        for item in raw_ops:
            if not isinstance(item, dict):
                raise ProposalValidationError("INVALID_OP_ENTRY", "Each element of 'ops' must be a JSON object")
            op_name = item.get("op")
            if not isinstance(op_name, str) or op_name not in VALID_OPS:
                raise ProposalValidationError("UNKNOWN_OP", f"Unknown op: {op_name!r}")

            op_counts[op_name] = op_counts.get(op_name, 0) + 1
            cap = PER_TURN_OP_CAPS.get(op_name)
            if cap is not None and op_counts[op_name] > cap:
                raise ProposalValidationError("OP_CAP_EXCEEDED", f"Op {op_name!r} count exceeded per-turn cap {cap}")

            if op_name == "head_propose":
                _check_op_keys(
                    item,
                    required=frozenset({"op", "horizon", "source_seg_id"}),
                    optional=frozenset({"parent_head_alias"}),
                )
                horizon = item["horizon"]
                if horizon not in VALID_HORIZONS:
                    raise ProposalValidationError("INVALID_HORIZON", f"Invalid horizon: {horizon!r}")
                src_seg = _require_visible_seg(catalog, item["source_seg_id"], enforce_max_bytes=True)
                if src_seg.seg_id in used_source_segs:
                    raise ProposalValidationError(
                        "CONFLICTING_SAME_SEGMENT_OPS",
                        f"Segment {src_seg.seg_id!r} referenced as source by multiple ops",
                    )
                used_source_segs.add(src_seg.seg_id)

                parent_alias = item.get("parent_head_alias")
                resolved: AliasTarget | None = None
                if parent_alias is not None:
                    resolved = alias_snapshot.get(parent_alias)
                    if resolved is None or resolved.object_type != "head":
                        raise ProposalValidationError("UNKNOWN_TARGET_ALIAS", f"Unknown head alias: {parent_alias!r}")
                    if resolved.projection_eligibility != "confirmed_authoritative":
                        raise ProposalValidationError(
                            "TARGET_NOT_CONFIRMED_AUTHORITATIVE",
                            f"Target alias {parent_alias!r} has eligibility {resolved.projection_eligibility!r}, not 'confirmed_authoritative'",
                        )
                    if resolved.lifecycle_horizon == "open" and horizon in {"turn", "artifact"}:
                        raise ProposalValidationError(
                            "ILLEGAL_HORIZON_DOWNGRADE",
                            f"Cannot downgrade open parent head {parent_alias!r} to horizon {horizon!r}",
                        )
                    if resolved.object_id in mutated_object_ids:
                        raise ProposalValidationError(
                            "DUPLICATE_TARGET_OBJECT_MUTATION",
                            f"Duplicate mutation targeting object_id {resolved.object_id!r}",
                        )
                    mutated_object_ids.add(resolved.object_id)

                validated_ops.append(
                    ValidatedOp(
                        op=op_name,
                        raw_op=dict(item),
                        source_seg_id=src_seg.seg_id,
                        horizon=horizon,
                        parent_head_alias=parent_alias,
                        resolved_target=resolved,
                    )
                )

            elif op_name == "constraint_add":
                _check_op_keys(item, required=frozenset({"op", "source_seg_id", "proposed_scope"}))
                scope = item["proposed_scope"]
                if scope not in VALID_PROPOSED_SCOPES:
                    raise ProposalValidationError("INVALID_PROPOSED_SCOPE", f"Invalid proposed_scope: {scope!r}")
                src_seg = _require_visible_seg(catalog, item["source_seg_id"], enforce_max_bytes=True)
                if src_seg.seg_id in used_source_segs:
                    raise ProposalValidationError(
                        "CONFLICTING_SAME_SEGMENT_OPS",
                        f"Segment {src_seg.seg_id!r} referenced as source by multiple ops",
                    )
                used_source_segs.add(src_seg.seg_id)
                validated_ops.append(
                    ValidatedOp(
                        op=op_name,
                        raw_op=dict(item),
                        source_seg_id=src_seg.seg_id,
                        proposed_scope=scope,
                    )
                )

            elif op_name == "constraint_replace":
                _check_op_keys(item, required=frozenset({"op", "target_alias", "source_seg_id", "trigger_seg_id"}))
                target_alias = item["target_alias"]
                resolved = alias_snapshot.get(target_alias)
                if resolved is None or resolved.object_type != "constraint":
                    raise ProposalValidationError("UNKNOWN_TARGET_ALIAS", f"Unknown constraint alias: {target_alias!r}")
                if resolved.projection_eligibility != "confirmed_authoritative":
                    raise ProposalValidationError(
                        "TARGET_NOT_CONFIRMED_AUTHORITATIVE",
                        f"Target alias {target_alias!r} has eligibility {resolved.projection_eligibility!r}, not 'confirmed_authoritative'",
                    )
                if resolved.object_id in mutated_object_ids:
                    raise ProposalValidationError(
                        "DUPLICATE_TARGET_OBJECT_MUTATION",
                        f"Duplicate mutation targeting object_id {resolved.object_id!r}",
                    )
                mutated_object_ids.add(resolved.object_id)

                src_seg = _require_visible_seg(catalog, item["source_seg_id"], enforce_max_bytes=True)
                trig_seg = _require_visible_seg(catalog, item["trigger_seg_id"], enforce_max_bytes=False)
                if src_seg.window_partition != trig_seg.window_partition:
                    raise ProposalValidationError(
                        "CROSS_PARTITION_GAP_FORBIDDEN",
                        f"source_seg_id {src_seg.seg_id!r} ({src_seg.window_partition}) and "
                        f"trigger_seg_id {trig_seg.seg_id!r} ({trig_seg.window_partition}) span an omitted gap",
                    )
                if src_seg.seg_id in used_source_segs:
                    raise ProposalValidationError(
                        "CONFLICTING_SAME_SEGMENT_OPS",
                        f"Segment {src_seg.seg_id!r} referenced as source by multiple ops",
                    )
                used_source_segs.add(src_seg.seg_id)

                validated_ops.append(
                    ValidatedOp(
                        op=op_name,
                        raw_op=dict(item),
                        source_seg_id=src_seg.seg_id,
                        trigger_seg_id=trig_seg.seg_id,
                        target_alias=target_alias,
                        resolved_target=resolved,
                    )
                )

            elif op_name == "constraint_revoke":
                _check_op_keys(item, required=frozenset({"op", "target_alias", "trigger_seg_id"}))
                target_alias = item["target_alias"]
                resolved = alias_snapshot.get(target_alias)
                if resolved is None or resolved.object_type != "constraint":
                    raise ProposalValidationError("UNKNOWN_TARGET_ALIAS", f"Unknown constraint alias: {target_alias!r}")
                if resolved.projection_eligibility != "confirmed_authoritative":
                    raise ProposalValidationError(
                        "TARGET_NOT_CONFIRMED_AUTHORITATIVE",
                        f"Target alias {target_alias!r} has eligibility {resolved.projection_eligibility!r}, not 'confirmed_authoritative'",
                    )
                if resolved.object_id in mutated_object_ids:
                    raise ProposalValidationError(
                        "DUPLICATE_TARGET_OBJECT_MUTATION",
                        f"Duplicate mutation targeting object_id {resolved.object_id!r}",
                    )
                mutated_object_ids.add(resolved.object_id)
                trig_seg = _require_visible_seg(catalog, item["trigger_seg_id"], enforce_max_bytes=False)
                validated_ops.append(
                    ValidatedOp(
                        op=op_name,
                        raw_op=dict(item),
                        trigger_seg_id=trig_seg.seg_id,
                        target_alias=target_alias,
                        resolved_target=resolved,
                    )
                )

            elif op_name == "shelve":
                _check_op_keys(
                    item,
                    required=frozenset({"op", "source_seg_id"}),
                    optional=frozenset({"target_alias"}),
                )
                src_seg = _require_visible_seg(catalog, item["source_seg_id"], enforce_max_bytes=True)
                if src_seg.seg_id in used_source_segs:
                    raise ProposalValidationError(
                        "CONFLICTING_SAME_SEGMENT_OPS",
                        f"Segment {src_seg.seg_id!r} referenced as source by multiple ops",
                    )
                used_source_segs.add(src_seg.seg_id)

                target_alias = item.get("target_alias")
                resolved = None
                if target_alias is not None:
                    resolved = alias_snapshot.get(target_alias)
                    if resolved is None or resolved.object_type != "head":
                        raise ProposalValidationError("UNKNOWN_TARGET_ALIAS", f"Unknown head alias: {target_alias!r}")
                    if resolved.projection_eligibility != "confirmed_authoritative":
                        raise ProposalValidationError(
                            "TARGET_NOT_CONFIRMED_AUTHORITATIVE",
                            f"Target alias {target_alias!r} has eligibility {resolved.projection_eligibility!r}, not 'confirmed_authoritative'",
                        )
                    if resolved.object_id in mutated_object_ids:
                        raise ProposalValidationError(
                            "DUPLICATE_TARGET_OBJECT_MUTATION",
                            f"Duplicate mutation targeting object_id {resolved.object_id!r}",
                        )
                    mutated_object_ids.add(resolved.object_id)

                validated_ops.append(
                    ValidatedOp(
                        op=op_name,
                        raw_op=dict(item),
                        source_seg_id=src_seg.seg_id,
                        target_alias=target_alias,
                        resolved_target=resolved,
                    )
                )

            elif op_name == "shelf_reopen":
                _check_op_keys(item, required=frozenset({"op", "target_alias", "trigger_seg_id"}))
                target_alias = item["target_alias"]
                resolved = alias_snapshot.get(target_alias)
                if resolved is None or resolved.object_type != "shelf":
                    raise ProposalValidationError("UNKNOWN_TARGET_ALIAS", f"Unknown shelf alias: {target_alias!r}")
                if resolved.projection_eligibility != "confirmed_authoritative":
                    raise ProposalValidationError(
                        "TARGET_NOT_CONFIRMED_AUTHORITATIVE",
                        f"Target alias {target_alias!r} has eligibility {resolved.projection_eligibility!r}, not 'confirmed_authoritative'",
                    )
                if resolved.object_id in mutated_object_ids:
                    raise ProposalValidationError(
                        "DUPLICATE_TARGET_OBJECT_MUTATION",
                        f"Duplicate mutation targeting object_id {resolved.object_id!r}",
                    )
                mutated_object_ids.add(resolved.object_id)
                trig_seg = _require_visible_seg(catalog, item["trigger_seg_id"], enforce_max_bytes=False)
                validated_ops.append(
                    ValidatedOp(
                        op=op_name,
                        raw_op=dict(item),
                        trigger_seg_id=trig_seg.seg_id,
                        target_alias=target_alias,
                        resolved_target=resolved,
                    )
                )

        # Canonical digest of validated proposal bound to catalog + alias snapshot.
        canonical_proposal = {
            "version": PROTOCOL_VERSION,
            "contract_sha256": PROTOCOL_V3_CONTRACT_SHA256,
            "segment_catalog_sha256": catalog.segment_catalog_sha256,
            "alias_snapshot_sha256": alias_snapshot.alias_snapshot_sha256,
            "ops": [dict(v.raw_op) for v in validated_ops],
        }
        proposal_sha = hashlib.sha256(
            json.dumps(canonical_proposal, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        return ProposalValidationResult(
            valid=True,
            protocol_version=PROTOCOL_VERSION,
            ops=tuple(validated_ops),
            proposal_sha256=proposal_sha,
        )

    except ProposalValidationError as exc:
        return ProposalValidationResult(
            valid=False,
            protocol_version=None,
            ops=(),
            proposal_sha256=None,
            error_code=exc.code,
            error_message=exc.message,
        )


# ---------------------------------------------------------------------------
# SSE Completeness Gate & Pluggable Sidecar Transport Adapter
# ---------------------------------------------------------------------------

_TOOL_CALL_ITEM_TYPES: frozenset[str] = frozenset(
    {
        "function_call",
        "tool_call",
        "custom_tool_call",
        "mcp_call",
        "web_search_call",
        "file_search_call",
        "code_interpreter_call",
        "computer_call",
        "local_shell_call",
        "image_generation_call",
    }
)

_FORBIDDEN_TOOL_EVENT_TOKENS: tuple[str, ...] = (
    "function_call",
    "tool_call",
    "mcp_call",
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "computer_call",
    "local_shell_call",
    "image_generation_call",
)


@dataclass(frozen=True)
class SSEGateResult:
    complete: bool
    response_id: str | None
    assistant_text_bytes: bytes | None
    error_code: str | None = None
    error_message: str | None = None


_TERMINAL_SSE_EVENT_TYPES: frozenset[str] = frozenset(
    {"response.completed", "response.failed", "response.incomplete", "error"}
)


MAX_SSE_NESTING_DEPTH = 24


def _collect_explicit_response_ids(root: Any, out: set[str]) -> bool:
    """Iteratively collect ALL explicit response_id / response.id fields across nested SSE objects.

    Returns True iff nesting depth exceeds MAX_SSE_NESTING_DEPTH (fail-closed, never silently skipping subtrees!).
    """
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_SSE_NESTING_DEPTH:
            return True
        if isinstance(node, Mapping):
            rid = node.get("response_id")
            if isinstance(rid, str) and rid:
                out.add(rid)
            resp = node.get("response")
            if isinstance(resp, Mapping):
                resp_id = resp.get("id")
                if isinstance(resp_id, str) and resp_id:
                    out.add(resp_id)
                resp_rid = resp.get("response_id")
                if isinstance(resp_rid, str) and resp_rid:
                    out.add(resp_rid)
            for v in node.values():
                if isinstance(v, (Mapping, list, tuple)):
                    stack.append((v, depth + 1))
        elif isinstance(node, (list, tuple)):
            for el in node:
                if isinstance(el, (Mapping, list, tuple)):
                    stack.append((el, depth + 1))
    return False


def validate_sse_completion(
    *,
    http_status: int,
    sse_events: Sequence[Mapping[str, Any]],
) -> SSEGateResult:
    """Enforce Rev 3-v2 §8.3 + P1-R2-1 SSE completeness gate prior to v3 JSON validation.

    Requires:
    - HTTP 200.
    - First terminal SSE event is immutable and strictly `response.completed` (rejecting any
      conflicting/trailing terminal or non-terminal event such as failed->completed,
      incomplete->completed, or completed->created).
    - Unique non-empty response_id matching final response.id across EVERY nested response /
      item / output[*] / output[*].content[*] field.
    - Explicit `status == "completed"` on EVERY terminal assistant message item in final output
      (and no output item with status != "completed").
    - Authoritative assistant output text (agreeing with streamed deltas if present),
      0 tool calls, 0 truncation/incomplete_details. Fails closed with UPSTREAM_SSE_INCOMPLETE.
    """
    if http_status != 200:
        return SSEGateResult(
            complete=False,
            response_id=None,
            assistant_text_bytes=None,
            error_code="UPSTREAM_SSE_INCOMPLETE",
            error_message=f"Expected HTTP 200, got {http_status}",
        )

    seen_response_ids: set[str] = set()
    first_terminal_type: str | None = None
    completed_event: Mapping[str, Any] | None = None
    text_chunks: list[str] = []

    for ev in sse_events:
        if not isinstance(ev, Mapping):
            if first_terminal_type is not None:
                return SSEGateResult(
                    False,
                    None,
                    None,
                    "UPSTREAM_SSE_INCOMPLETE",
                    f"SSE_EVENT_AFTER_COMPLETED: non-mapping event {type(ev).__name__!r} after {first_terminal_type!r}",
                )
            return SSEGateResult(
                False,
                None,
                None,
                "UPSTREAM_SSE_INCOMPLETE",
                f"UPSTREAM_SSE_MALFORMED_EVENT: non-mapping SSE event {type(ev).__name__!r}",
            )
        ev_type = ev.get("type")

        # First-terminal-event latch: immutable! Reject any conflicting or trailing event.
        if first_terminal_type is not None:
            if ev_type in _TERMINAL_SSE_EVENT_TYPES:
                return SSEGateResult(
                    False,
                    None,
                    None,
                    "UPSTREAM_SSE_INCOMPLETE",
                    f"CONFLICTING_TERMINAL_SSE_EVENT: {ev_type!r} arrived after latched terminal {first_terminal_type!r}",
                )
            return SSEGateResult(
                False,
                None,
                None,
                "UPSTREAM_SSE_INCOMPLETE",
                f"POST_TERMINAL_SSE_EVENT: {ev_type!r} arrived after latched terminal {first_terminal_type!r}",
            )

        if _collect_explicit_response_ids(ev, seen_response_ids):
            return SSEGateResult(
                False,
                None,
                None,
                "UPSTREAM_SSE_INCOMPLETE",
                f"SSE_NESTING_DEPTH_EXCEEDED: SSE event nesting depth exceeds {MAX_SSE_NESTING_DEPTH}",
            )

        if ev_type in ("response.failed", "response.incomplete", "error"):
            first_terminal_type = str(ev_type)
            return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", f"Terminal failure event: {ev_type}")

        # Reject ANY tool-call SSE event prefix/token or tool-call item (even without an item dict!).
        if isinstance(ev_type, str) and any(tok in ev_type for tok in _FORBIDDEN_TOOL_EVENT_TOKENS):
            return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", f"Forbidden tool-call SSE event: {ev_type}")
        item = ev.get("item")
        if isinstance(item, Mapping) and item.get("type") in _TOOL_CALL_ITEM_TYPES:
            return SSEGateResult(
                False, None, None, "UPSTREAM_SSE_INCOMPLETE", f"Forbidden tool-call item type: {item.get('type')!r}"
            )

        if ev_type == "response.output_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str):
                text_chunks.append(delta)
        elif ev_type == "response.completed":
            first_terminal_type = "response.completed"
            completed_event = ev

    if first_terminal_type != "response.completed" or completed_event is None:
        return SSEGateResult(
            False,
            None,
            None,
            "UPSTREAM_SSE_INCOMPLETE",
            f"Expected terminal response.completed event, saw {first_terminal_type!r}",
        )

    final_resp = completed_event.get("response")
    if not isinstance(final_resp, Mapping):
        return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", "Missing response object in response.completed")
    final_rid = final_resp.get("id")
    if not isinstance(final_rid, str) or not final_rid:
        return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", "Missing or empty final response.id in response.completed")
    if seen_response_ids != {final_rid}:
        return SSEGateResult(
            False,
            None,
            None,
            "UPSTREAM_SSE_INCOMPLETE",
            f"Expected unique response_id matching final response.id {final_rid!r}, saw {sorted(seen_response_ids)}",
        )
    if final_resp.get("status") != "completed":
        return SSEGateResult(
            False, None, None, "UPSTREAM_SSE_INCOMPLETE", f"Response status is {final_resp.get('status')!r}, not 'completed'"
        )
    if final_resp.get("incomplete_details") is not None:
        return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", "Response reports non-null incomplete_details")

    output_items = final_resp.get("output")
    if not isinstance(output_items, list) or not output_items:
        return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", "Missing or empty authoritative final response.output")

    extracted_final_texts: list[str] = []
    for out_item in output_items:
        if not isinstance(out_item, Mapping):
            return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", "Malformed non-mapping output item")
        if out_item.get("type") in _TOOL_CALL_ITEM_TYPES:
            return SSEGateResult(
                False,
                None,
                None,
                "UPSTREAM_SSE_INCOMPLETE",
                f"Forbidden tool call in final output: {out_item.get('type')!r}",
            )
        if out_item.get("type") == "message" and out_item.get("role") == "assistant":
            # P1-R2-1: Explicit status == "completed" is REQUIRED on every terminal assistant message item!
            if out_item.get("status") != "completed":
                return SSEGateResult(
                    False,
                    None,
                    None,
                    "UPSTREAM_SSE_INCOMPLETE",
                    f"Assistant output message status is {out_item.get('status')!r}, expected explicit 'completed'",
                )
            content = out_item.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") in ("output_text", "text"):
                        t = part.get("text")
                        if isinstance(t, str):
                            extracted_final_texts.append(t)
        elif "status" in out_item and out_item.get("status") != "completed":
            return SSEGateResult(
                False,
                None,
                None,
                "UPSTREAM_SSE_INCOMPLETE",
                f"Output item status is {out_item.get('status')!r}, not 'completed'",
            )

    if not extracted_final_texts:
        return SSEGateResult(
            False, None, None, "UPSTREAM_SSE_INCOMPLETE", "No authoritative assistant text in final response.output"
        )

    assistant_text = "".join(extracted_final_texts)
    if text_chunks and "".join(text_chunks) != assistant_text:
        return SSEGateResult(
            False,
            None,
            None,
            "UPSTREAM_SSE_INCOMPLETE",
            "Streamed response.output_text.delta chunks disagree with final response.output",
        )

    try:
        assistant_bytes = assistant_text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        return SSEGateResult(False, None, None, "UPSTREAM_SSE_INCOMPLETE", f"Invalid UTF-8 in assistant text: {exc}")

    return SSEGateResult(
        complete=True,
        response_id=final_rid,
        assistant_text_bytes=assistant_bytes,
    )


class SidecarTransportAdapter(ABC):
    """Pluggable model-transport adapter feeding raw assistant_text_bytes into the single Host v3 validator."""

    @abstractmethod
    def extract_assistant_text_bytes(self, transport_response: Any) -> SSEGateResult:
        """Validate transport completeness and extract raw UTF-8 assistant_text_bytes."""


class ResponsesSSETransportAdapter(SidecarTransportAdapter):
    """Default OpenAI/vLLM Responses SSE adapter."""

    def extract_assistant_text_bytes(self, transport_response: Mapping[str, Any]) -> SSEGateResult:
        http_status = int(transport_response.get("http_status", 0))
        events = transport_response.get("sse_events", ())
        return validate_sse_completion(http_status=http_status, sse_events=events)


def run_sidecar_validation_pipeline(
    *,
    adapter: SidecarTransportAdapter,
    transport_response: Any,
    catalog: SegmentCatalog,
    alias_snapshot: AliasSnapshot,
) -> tuple[SSEGateResult, ProposalValidationResult | None]:
    """Unified Host entry point: transport adapter -> SSE completeness gate -> single v3 validator."""
    gate = adapter.extract_assistant_text_bytes(transport_response)
    if not gate.complete or gate.assistant_text_bytes is None:
        return gate, None
    validation = validate_v3_proposal(
        gate.assistant_text_bytes,
        catalog=catalog,
        alias_snapshot=alias_snapshot,
    )
    return gate, validation

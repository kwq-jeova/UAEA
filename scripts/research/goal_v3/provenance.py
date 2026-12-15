"""Dual-coordinate segment origin proof (uaea.seg_origin_proof.v3) & Host Source Registry.

Design invariants (Rev 3-v2 §5, Closes P0-R3-2A):
- Coordinate System 1 (JSONL file bytes):
  * Prefix-locked native Codex app-server-events.jsonl slice [source_event_line_byte_start, source_event_line_byte_end)
    inside file[:source_native_events_bytes] (sha256 == source_native_events_sha256).
  * Strictly one single JSONL line (interior newline -> MULTI_EVENT_SLICE_FORBIDDEN).
  * Exact source_event_line_sha256 + strict RFC 8259 JSON parse (duplicate keys / NaN / Infinity / lone surrogates rejected).
- Native Codex Event Binding:
  * Exclusively native fields inside the JSONL row:
    message.method == "item/completed", params.threadId == source_thread_id,
    params.turnId == source_event_turn_id, params.item.type == "userMessage",
    params.item.id == source_event_item_id.
  * UAEA internal source_journal_input_id verified via Host-owned <control_root>/source_registry.json
    (never inside raw Codex JSONL).
  * content_part_map_sha256 verified across params.item.content[*]; selects single content[content_part_index]
    (type in {"text", "input_text"}; spanning parts -> CROSS_CONTENT_PART_SPAN_FORBIDDEN).
- Coordinate System 2 (Decoded raw_input_bytes):
  * raw_input_bytes = part["text"].encode("utf-8"), verified against raw_input_byte_length & raw_input_sha256.
  * Slice [raw_byte_start:raw_byte_end] (INVALID_SEGMENT_BYTE_SLICE on OOB/invalid UTF-8), verify seg_sha256.
  * Re-run uaea.seg.v3.3 on raw_input_bytes and assert segment_catalog_sha256 and exact U_k metadata match.
- Source Registry & 3-Layer Zero-Leakage Privacy:
  * Bundles/proofs forbid filesystem paths (BUNDLE_PATH_INJECTION_FORBIDDEN), carrying only opaque source_log_ref_id.
  * Trusted verifier returns ONLY (verified, authorized_seg_text_or_label, proof_digest_sha256, failure_code).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from .segmenter import SEGMENTER_VERSION, SegmentRecord, segment_raw_input

ORIGIN_PROOF_SCHEMA = "uaea.seg_origin_proof.v3"
SOURCE_REGISTRY_SCHEMA = "uaea.host_source_registry.v3"

_OPAQUE_REF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,95}$")
_FORBIDDEN_PATH_KEYS: frozenset[str] = frozenset(
    {
        "source_log_path",
        "log_path",
        "file_path",
        "filepath",
        "path",
        "events_path",
        "native_events_path",
        "profile_path",
        "session_a_path",
    }
)
_RFC8259_WS = " \t\r\n"


class ProvenanceError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SegmentOriginProof:
    schema: str
    source_log_ref_id: str
    source_thread_id: str
    source_journal_input_id: str
    source_native_events_bytes: int
    source_native_events_sha256: str
    source_event_line_byte_start: int
    source_event_line_byte_end: int
    source_event_line_sha256: str
    source_event_turn_id: str
    source_event_item_id: str
    content_part_index: int
    content_part_map_sha256: str
    raw_input_byte_length: int
    raw_input_sha256: str
    segmenter_version: str
    segment_catalog_sha256: str
    seg_id: str
    paragraph_id: int
    raw_byte_start: int
    raw_byte_end: int
    seg_sha256: str
    segment_kind: str
    structural_parent_id: str | None
    boundary_confidence: str
    contains_unresolved_structure: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def proof_digest_sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SegmentOriginProof":
        assert_no_bundle_path_injection(data)
        expected_fields = set(cls.__dataclass_fields__.keys())
        actual_fields = set(data.keys())
        if actual_fields != expected_fields:
            raise ProvenanceError(
                "INVALID_ORIGIN_PROOF_SCHEMA",
                f"Origin proof fields mismatch: missing={sorted(expected_fields - actual_fields)}, "
                f"extra={sorted(actual_fields - expected_fields)}",
            )
        if data["schema"] != ORIGIN_PROOF_SCHEMA:
            raise ProvenanceError("INVALID_ORIGIN_PROOF_SCHEMA", f"Unexpected schema: {data['schema']!r}")
        if not isinstance(data["source_log_ref_id"], str) or not _is_safe_opaque_ref_id(data["source_log_ref_id"]):
            raise ProvenanceError(
                "BUNDLE_PATH_INJECTION_FORBIDDEN",
                f"Invalid or path-like source_log_ref_id: {data['source_log_ref_id']!r}",
            )
        # Strict int checks (rejecting bools / lists / slices)
        if type(data["content_part_index"]) is not int:
            raise ProvenanceError(
                "CROSS_CONTENT_PART_SPAN_FORBIDDEN",
                f"content_part_index must be a single int, got {type(data['content_part_index']).__name__}",
            )
        for int_key in (
            "source_native_events_bytes",
            "source_event_line_byte_start",
            "source_event_line_byte_end",
            "raw_input_byte_length",
            "paragraph_id",
            "raw_byte_start",
            "raw_byte_end",
        ):
            if type(data[int_key]) is not int:
                raise ProvenanceError("INVALID_ORIGIN_PROOF_FIELD", f"{int_key} must be int")
        if type(data["contains_unresolved_structure"]) is not bool:
            raise ProvenanceError("INVALID_ORIGIN_PROOF_FIELD", "contains_unresolved_structure must be bool")
        if data["structural_parent_id"] is not None and not isinstance(data["structural_parent_id"], str):
            raise ProvenanceError("INVALID_ORIGIN_PROOF_FIELD", "structural_parent_id must be str or None")
        for str_key in (
            "source_thread_id",
            "source_journal_input_id",
            "source_native_events_sha256",
            "source_event_line_sha256",
            "source_event_turn_id",
            "source_event_item_id",
            "content_part_map_sha256",
            "raw_input_sha256",
            "segmenter_version",
            "segment_catalog_sha256",
            "seg_id",
            "seg_sha256",
            "segment_kind",
            "boundary_confidence",
        ):
            if not isinstance(data[str_key], str) or not data[str_key]:
                raise ProvenanceError("INVALID_ORIGIN_PROOF_FIELD", f"{str_key} must be non-empty str")

        return cls(**{k: data[k] for k in expected_fields})


@dataclass(frozen=True)
class VerifiedOriginResult:
    """Zero-leakage return tuple from trusted Host provenance verifier."""

    verified: bool
    authorized_seg_text_or_label: str | None
    proof_digest_sha256: str | None
    failure_code: str | None = None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _has_lone_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _is_safe_opaque_ref_id(ref_id: str) -> bool:
    if not isinstance(ref_id, str) or not ref_id:
        return False
    if "/" in ref_id or "\\" in ref_id or ".." in ref_id or ":" in ref_id:
        return False
    return bool(_OPAQUE_REF_ID_RE.match(ref_id))


def assert_no_bundle_path_injection(obj: Any) -> None:
    """Recursively reject forbidden filesystem path fields or path-like ref IDs in bundles/proofs."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in _FORBIDDEN_PATH_KEYS:
                raise ProvenanceError("BUNDLE_PATH_INJECTION_FORBIDDEN", f"Forbidden path field in bundle/proof: {k!r}")
            if k == "source_log_ref_id" and (not isinstance(v, str) or not _is_safe_opaque_ref_id(v)):
                raise ProvenanceError("BUNDLE_PATH_INJECTION_FORBIDDEN", f"Unsafe source_log_ref_id: {v!r}")
            assert_no_bundle_path_injection(v)
    elif isinstance(obj, (list, tuple)):
        for el in obj:
            assert_no_bundle_path_injection(el)


def _strict_parse_native_jsonl_line(line_bytes: bytes) -> dict[str, Any]:
    """Strict RFC 8259 parser for native Codex JSONL rows (rejecting dup keys, NaN/Inf, lone surrogates)."""
    try:
        text = line_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ProvenanceError("INVALID_NATIVE_EVENT_UTF8", f"Native event line is not valid UTF-8: {exc}") from exc
    if _has_lone_surrogate(text):
        raise ProvenanceError("LONE_SURROGATE_FORBIDDEN", "Native event line contains lone surrogate")

    def _dup_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ProvenanceError("DUPLICATE_JSON_KEY", f"Duplicate JSON key in native event: {k!r}")
            out[k] = v
        return out

    def _const_hook(tok: str) -> Any:
        raise ProvenanceError("NON_FINITE_JSON_CONSTANT", f"Non-finite constant in native event: {tok!r}")

    idx = 0
    n = len(text)
    while idx < n and text[idx] in _RFC8259_WS:
        idx += 1
    if idx >= n:
        raise ProvenanceError("EMPTY_NATIVE_EVENT_LINE", "Empty native event line")

    decoder = json.JSONDecoder(object_pairs_hook=_dup_hook, parse_constant=_const_hook)
    try:
        parsed, end_idx = decoder.raw_decode(text, idx)
    except ProvenanceError:
        raise
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProvenanceError("INVALID_NATIVE_EVENT_JSON", f"Malformed native event JSON: {exc}") from exc

    if any(ch not in _RFC8259_WS for ch in text[end_idx:]):
        raise ProvenanceError("TRAILING_BYTES_FORBIDDEN", "Trailing non-whitespace data in native event line")
    if not isinstance(parsed, dict):
        raise ProvenanceError("INVALID_NATIVE_EVENT_JSON", "Native event line root must be an object")

    # Iterative lone-surrogate scan (never recurses on deeply nested JSON).
    stack: list[Any] = [parsed]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if _has_lone_surrogate(node):
                raise ProvenanceError("LONE_SURROGATE_FORBIDDEN", "Decoded native event string contains lone surrogate")
        elif isinstance(node, dict):
            for kk, vv in node.items():
                if isinstance(kk, str) and _has_lone_surrogate(kk):
                    raise ProvenanceError("LONE_SURROGATE_FORBIDDEN", "Decoded native event key contains lone surrogate")
                stack.append(vv)
        elif isinstance(node, list):
            stack.extend(node)

    return parsed


def compute_content_part_map_sha256(content_parts: list[Any]) -> str:
    """Compute canonical digest over params.item.content[*] without leaking raw text."""
    summary: list[dict[str, Any]] = []
    for idx, part in enumerate(content_parts):
        if not isinstance(part, Mapping):
            raise ProvenanceError("INVALID_CONTENT_PART", f"content[{idx}] is not a JSON object")
        ptype = part.get("type")
        text_val = part.get("text")
        if isinstance(text_val, str):
            tb = text_val.encode("utf-8", errors="strict")
            summary.append(
                {
                    "index": idx,
                    "type": ptype,
                    "text_bytes": len(tb),
                    "text_sha256": _sha256_hex(tb),
                }
            )
        else:
            part_sha = _sha256_hex(
                json.dumps(part, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            summary.append(
                {
                    "index": idx,
                    "type": ptype,
                    "part_sha256": part_sha,
                }
            )
    return _sha256_hex(json.dumps(summary, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class HostSourceRegistry:
    """Host-owned authoritative mapping at <control_root>/source_registry.json.

    Maps opaque source_log_ref_id -> local native events path, source_thread_id,
    and registered UAEA source_journal_input_id bindings. Never exposed in bundles.
    """

    def __init__(self, control_root: Path | str) -> None:
        self.control_root = Path(control_root)
        self.registry_path = self.control_root / "source_registry.json"

    def _load_data(self) -> dict[str, Any]:
        if not self.registry_path.exists():
            return {"schema": SOURCE_REGISTRY_SCHEMA, "refs": {}}
        raw = self.registry_path.read_bytes()
        data = _strict_parse_native_jsonl_line(raw)
        if data.get("schema") != SOURCE_REGISTRY_SCHEMA or not isinstance(data.get("refs"), dict):
            raise ProvenanceError("CORRUPT_SOURCE_REGISTRY", "Invalid source_registry.json schema")
        return data

    def _save_atomic(self, data: dict[str, Any]) -> None:
        self.control_root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        tmp_path = self.control_root / f"source_registry.json.tmp.{os.getpid()}"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp_path), str(self.registry_path))
        dir_fd = os.open(str(self.control_root), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def register_source_input(
        self,
        *,
        source_log_ref_id: str,
        native_events_path: Path | str,
        source_thread_id: str,
        source_journal_input_id: str,
        source_event_turn_id: str,
        source_event_item_id: str,
        source_native_events_bytes: int,
        source_native_events_sha256: str,
        _already_locked: bool = False,
    ) -> dict[str, Any]:
        """Register an opaque source_log_ref_id and its UAEA source_journal_input_id binding under <control_root>/commit.lock."""
        if not _is_safe_opaque_ref_id(source_log_ref_id):
            raise ProvenanceError("BUNDLE_PATH_INJECTION_FORBIDDEN", f"Unsafe source_log_ref_id: {source_log_ref_id!r}")
        resolved_path = str(Path(native_events_path).resolve())

        def _do_register() -> dict[str, Any]:
            data = self._load_data()
            refs = data["refs"]
            entry = refs.get(source_log_ref_id)
            if entry is None:
                entry = {
                    "native_events_path": resolved_path,
                    "source_thread_id": source_thread_id,
                    "inputs": {},
                }
                refs[source_log_ref_id] = entry
            else:
                if entry["native_events_path"] != resolved_path or entry["source_thread_id"] != source_thread_id:
                    raise ProvenanceError(
                        "SOURCE_REGISTRY_CONFLICT",
                        f"source_log_ref_id {source_log_ref_id!r} already bound to different path/thread",
                    )

            binding = {
                "source_event_turn_id": source_event_turn_id,
                "source_event_item_id": source_event_item_id,
                "source_native_events_bytes": source_native_events_bytes,
                "source_native_events_sha256": source_native_events_sha256,
            }
            existing_binding = entry["inputs"].get(source_journal_input_id)
            if existing_binding is not None and existing_binding != binding:
                raise ProvenanceError(
                    "SOURCE_REGISTRY_INPUT_CONFLICT",
                    f"source_journal_input_id {source_journal_input_id!r} already bound to different event metadata",
                )
            entry["inputs"][source_journal_input_id] = binding
            self._save_atomic(data)
            return entry

        if _already_locked:
            return _do_register()
        self.control_root.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(self.control_root / "commit.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            return _do_register()
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def resolve_source_binding(
        self,
        *,
        source_log_ref_id: str,
        source_thread_id: str,
        source_journal_input_id: str,
    ) -> tuple[Path, dict[str, Any]]:
        if not _is_safe_opaque_ref_id(source_log_ref_id):
            raise ProvenanceError("BUNDLE_PATH_INJECTION_FORBIDDEN", f"Unsafe source_log_ref_id: {source_log_ref_id!r}")
        data = self._load_data()
        entry = data["refs"].get(source_log_ref_id)
        if not isinstance(entry, dict):
            raise ProvenanceError("UNREGISTERED_SOURCE_LOG_REF", f"Unknown source_log_ref_id: {source_log_ref_id!r}")
        if entry.get("source_thread_id") != source_thread_id:
            raise ProvenanceError("SOURCE_THREAD_MISMATCH", "Registered source_thread_id does not match proof")
        binding = entry.get("inputs", {}).get(source_journal_input_id)
        if not isinstance(binding, dict):
            raise ProvenanceError(
                "UNREGISTERED_SOURCE_JOURNAL_INPUT",
                f"Unknown source_journal_input_id: {source_journal_input_id!r}",
            )
        return Path(entry["native_events_path"]), binding


def build_origin_proof_from_native_events(
    *,
    native_events_path: Path | str,
    source_log_ref_id: str,
    source_journal_input_id: str,
    source_thread_id: str,
    source_event_turn_id: str,
    source_event_item_id: str,
    content_part_index: int,
    seg_id: str,
    registry: HostSourceRegistry | None = None,
) -> tuple[SegmentOriginProof, SegmentRecord]:
    """Read-only builder constructing a valid uaea.seg_origin_proof.v3 from native Codex app-server-events.jsonl."""
    if not _is_safe_opaque_ref_id(source_log_ref_id):
        raise ProvenanceError("BUNDLE_PATH_INJECTION_FORBIDDEN", f"Unsafe source_log_ref_id: {source_log_ref_id!r}")
    if type(content_part_index) is not int or content_part_index < 0:
        raise ProvenanceError("CROSS_CONTENT_PART_SPAN_FORBIDDEN", "content_part_index must be non-negative int")

    ev_path = Path(native_events_path)
    full_bytes = ev_path.read_bytes()
    prefix_len = len(full_bytes)
    prefix_sha = _sha256_hex(full_bytes)

    offset = 0
    matched_line: tuple[int, int, bytes, dict[str, Any]] | None = None
    for raw_line in full_bytes.splitlines(keepends=True):
        start = offset
        end = offset + len(raw_line)
        offset = end
        if not raw_line.strip():
            continue
        try:
            row = _strict_parse_native_jsonl_line(raw_line)
        except ProvenanceError:
            continue
        msg = row.get("message")
        if not isinstance(msg, dict) or msg.get("method") != "item/completed":
            continue
        params = msg.get("params")
        if not isinstance(params, dict):
            continue
        item = params.get("item")
        if not isinstance(item, dict):
            continue
        if (
            params.get("threadId") == source_thread_id
            and params.get("turnId") == source_event_turn_id
            and item.get("type") == "userMessage"
            and item.get("id") == source_event_item_id
        ):
            matched_line = (start, end, raw_line, row)
            break

    if matched_line is None:
        raise ProvenanceError("NATIVE_EVENT_NOT_FOUND", "Matching item/completed userMessage event not found")

    line_start, line_end, line_bytes, row = matched_line
    content = row["message"]["params"]["item"].get("content")
    if not isinstance(content, list) or content_part_index >= len(content):
        raise ProvenanceError("INVALID_CONTENT_PART_INDEX", f"content_part_index {content_part_index} out of range")
    part = content[content_part_index]
    if not isinstance(part, dict) or part.get("type") not in ("text", "input_text") or not isinstance(part.get("text"), str):
        raise ProvenanceError("INVALID_CONTENT_PART", f"content[{content_part_index}] is not text/input_text")

    part_map_sha = compute_content_part_map_sha256(content)
    raw_input_bytes = part["text"].encode("utf-8", errors="strict")
    catalog = segment_raw_input(raw_input_bytes)
    seg = catalog.get(seg_id)
    if seg is None:
        raise ProvenanceError("SEGMENT_NOT_FOUND", f"Segment {seg_id!r} not found in segmented input")

    proof = SegmentOriginProof(
        schema=ORIGIN_PROOF_SCHEMA,
        source_log_ref_id=source_log_ref_id,
        source_thread_id=source_thread_id,
        source_journal_input_id=source_journal_input_id,
        source_native_events_bytes=prefix_len,
        source_native_events_sha256=prefix_sha,
        source_event_line_byte_start=line_start,
        source_event_line_byte_end=line_end,
        source_event_line_sha256=_sha256_hex(line_bytes),
        source_event_turn_id=source_event_turn_id,
        source_event_item_id=source_event_item_id,
        content_part_index=content_part_index,
        content_part_map_sha256=part_map_sha,
        raw_input_byte_length=len(raw_input_bytes),
        raw_input_sha256=_sha256_hex(raw_input_bytes),
        segmenter_version=SEGMENTER_VERSION,
        segment_catalog_sha256=catalog.segment_catalog_sha256,
        seg_id=seg.seg_id,
        paragraph_id=seg.paragraph_id,
        raw_byte_start=seg.raw_byte_start,
        raw_byte_end=seg.raw_byte_end,
        seg_sha256=seg.seg_sha256,
        segment_kind=seg.segment_kind,
        structural_parent_id=seg.structural_parent_id,
        boundary_confidence=seg.boundary_confidence,
        contains_unresolved_structure=seg.contains_unresolved_structure,
    )

    if registry is not None:
        registry.register_source_input(
            source_log_ref_id=source_log_ref_id,
            native_events_path=ev_path,
            source_thread_id=source_thread_id,
            source_journal_input_id=source_journal_input_id,
            source_event_turn_id=source_event_turn_id,
            source_event_item_id=source_event_item_id,
            source_native_events_bytes=prefix_len,
            source_native_events_sha256=prefix_sha,
        )

    return proof, seg


def verify_origin_proof(
    proof_or_dict: SegmentOriginProof | Mapping[str, Any],
    *,
    registry: HostSourceRegistry,
    operator_canonical_label: str | None = None,
) -> VerifiedOriginResult:
    """Trusted Host provenance verifier returning ONLY zero-leakage VerifiedOriginResult."""
    try:
        if isinstance(proof_or_dict, SegmentOriginProof):
            proof = proof_or_dict
            assert_no_bundle_path_injection(proof.to_dict())
        elif isinstance(proof_or_dict, Mapping):
            proof = SegmentOriginProof.from_dict(proof_or_dict)
        else:
            return VerifiedOriginResult(False, None, None, "INVALID_ORIGIN_PROOF_SCHEMA")

        if proof.segmenter_version != SEGMENTER_VERSION:
            return VerifiedOriginResult(False, None, None, "UNSUPPORTED_SEGMENTER_VERSION")

        # 1. Resolve opaque source_log_ref_id strictly via Host-owned source_registry.json (zero fallback).
        events_path, binding = registry.resolve_source_binding(
            source_log_ref_id=proof.source_log_ref_id,
            source_thread_id=proof.source_thread_id,
            source_journal_input_id=proof.source_journal_input_id,
        )
        if (
            binding.get("source_event_turn_id") != proof.source_event_turn_id
            or binding.get("source_event_item_id") != proof.source_event_item_id
            or binding.get("source_native_events_bytes") != proof.source_native_events_bytes
            or binding.get("source_native_events_sha256") != proof.source_native_events_sha256
        ):
            return VerifiedOriginResult(False, None, None, "SOURCE_REGISTRY_BINDING_MISMATCH")

        if not events_path.is_file():
            return VerifiedOriginResult(False, None, None, "SOURCE_EVENTS_FILE_MISSING")

        # 2. Coordinate System 1: prefix-locked JSONL file slice.
        if proof.source_native_events_bytes <= 0:
            return VerifiedOriginResult(False, None, None, "INVALID_NATIVE_EVENTS_PREFIX")
        with events_path.open("rb") as fh:
            prefix = fh.read(proof.source_native_events_bytes)
        if len(prefix) != proof.source_native_events_bytes:
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENTS_PREFIX_TRUNCATED")
        if _sha256_hex(prefix) != proof.source_native_events_sha256:
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENTS_PREFIX_SHA256_MISMATCH")

        l_start = proof.source_event_line_byte_start
        l_end = proof.source_event_line_byte_end
        if not (0 <= l_start < l_end <= proof.source_native_events_bytes):
            return VerifiedOriginResult(False, None, None, "INVALID_EVENT_LINE_BYTE_SLICE")
        if l_start > 0 and prefix[l_start - 1 : l_start] != b"\n":
            return VerifiedOriginResult(False, None, None, "EVENT_SLICE_NOT_LINE_ALIGNED")

        line_bytes = prefix[l_start:l_end]
        # Reject any interior newline (strictly single JSONL line).
        stripped_eol = line_bytes[:-2] if line_bytes.endswith(b"\r\n") else (line_bytes[:-1] if line_bytes.endswith(b"\n") else line_bytes)
        if b"\n" in stripped_eol or b"\r" in stripped_eol:
            return VerifiedOriginResult(False, None, None, "MULTI_EVENT_SLICE_FORBIDDEN")
        if l_end < proof.source_native_events_bytes and not line_bytes.endswith(b"\n") and prefix[l_end : l_end + 1] not in (b"\n", b"\r"):
            return VerifiedOriginResult(False, None, None, "EVENT_SLICE_NOT_LINE_ALIGNED")

        if _sha256_hex(line_bytes) != proof.source_event_line_sha256:
            return VerifiedOriginResult(False, None, None, "EVENT_LINE_SHA256_MISMATCH")

        row = _strict_parse_native_jsonl_line(line_bytes)

        # 3. Assert exclusively native Codex app-server-events.jsonl fields.
        msg = row.get("message")
        if not isinstance(msg, dict) or msg.get("method") != "item/completed":
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_METHOD_MISMATCH")
        params = msg.get("params")
        if not isinstance(params, dict):
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_PARAMS_INVALID")
        if params.get("threadId") != proof.source_thread_id:
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_THREAD_MISMATCH")
        if params.get("turnId") != proof.source_event_turn_id:
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_TURN_MISMATCH")
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "userMessage":
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_ITEM_TYPE_MISMATCH")
        if item.get("id") != proof.source_event_item_id:
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_ITEM_ID_MISMATCH")

        content = item.get("content")
        if not isinstance(content, list):
            return VerifiedOriginResult(False, None, None, "NATIVE_EVENT_CONTENT_INVALID")
        if compute_content_part_map_sha256(content) != proof.content_part_map_sha256:
            return VerifiedOriginResult(False, None, None, "CONTENT_PART_MAP_SHA256_MISMATCH")
        if not (0 <= proof.content_part_index < len(content)):
            return VerifiedOriginResult(False, None, None, "CROSS_CONTENT_PART_SPAN_FORBIDDEN")

        part = content[proof.content_part_index]
        if not isinstance(part, dict) or part.get("type") not in ("text", "input_text") or not isinstance(part.get("text"), str):
            return VerifiedOriginResult(False, None, None, "INVALID_CONTENT_PART_TYPE")

        # 4. Coordinate System 2: decoded raw_input_bytes + segmenter re-verification.
        raw_input_bytes = part["text"].encode("utf-8", errors="strict")
        if len(raw_input_bytes) != proof.raw_input_byte_length:
            return VerifiedOriginResult(False, None, None, "RAW_INPUT_LENGTH_MISMATCH")
        if _sha256_hex(raw_input_bytes) != proof.raw_input_sha256:
            return VerifiedOriginResult(False, None, None, "RAW_INPUT_SHA256_MISMATCH")

        if not (0 <= proof.raw_byte_start < proof.raw_byte_end <= proof.raw_input_byte_length):
            return VerifiedOriginResult(False, None, None, "INVALID_SEGMENT_BYTE_SLICE")
        seg_bytes = raw_input_bytes[proof.raw_byte_start : proof.raw_byte_end]
        try:
            seg_text = seg_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return VerifiedOriginResult(False, None, None, "INVALID_SEGMENT_BYTE_SLICE")
        if _has_lone_surrogate(seg_text):
            return VerifiedOriginResult(False, None, None, "LONE_SURROGATE_FORBIDDEN")
        if _sha256_hex(seg_bytes) != proof.seg_sha256:
            return VerifiedOriginResult(False, None, None, "SEG_SHA256_MISMATCH")

        catalog = segment_raw_input(raw_input_bytes)
        if catalog.segment_catalog_sha256 != proof.segment_catalog_sha256:
            return VerifiedOriginResult(False, None, None, "SEGMENT_CATALOG_SHA256_MISMATCH")
        seg = catalog.get(proof.seg_id)
        if seg is None:
            return VerifiedOriginResult(False, None, None, "SEGMENT_ID_MISMATCH")
        if (
            seg.paragraph_id != proof.paragraph_id
            or seg.raw_byte_start != proof.raw_byte_start
            or seg.raw_byte_end != proof.raw_byte_end
            or seg.seg_sha256 != proof.seg_sha256
            or seg.segment_kind != proof.segment_kind
            or seg.structural_parent_id != proof.structural_parent_id
            or seg.boundary_confidence != proof.boundary_confidence
            or seg.contains_unresolved_structure != proof.contains_unresolved_structure
        ):
            return VerifiedOriginResult(False, None, None, "SEGMENT_METADATA_MISMATCH")

        authorized_text = operator_canonical_label if operator_canonical_label is not None else seg_text
        return VerifiedOriginResult(
            verified=True,
            authorized_seg_text_or_label=authorized_text,
            proof_digest_sha256=proof.proof_digest_sha256(),
            failure_code=None,
        )

    except ProvenanceError as exc:
        return VerifiedOriginResult(False, None, None, exc.code)
    except Exception:
        return VerifiedOriginResult(False, None, None, "SOURCE_UNVERIFIED")

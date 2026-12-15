"""Sealed-lineage read-only historical version recognizer across all 850 archive journals (P1-2).

Implements Rev 3-v3 §5 + Rev 3-v4 §3:
- Exact closed whitelists for all 4 real historical cohorts (NEVER open-ended >= 29 keys):
  * v2_20261210_41k (m5_p01_a, live-smoke-20261211): exact 41-key Route-B v2 schema
  * v2_20261208_29k (step2_s02, step2a_s01/s02): exact 29-key pre-2026-12-10 Route-B schema
  * v2_20261209_32k (step2_s03, step2_s06): exact 32-key = 29k + ONLY
    {effective_summary: str, raw_proposed_summary: str, summary_preserved_prior: bool}
  * step1_tool_21k (Nov-2026 / CPU fixtures): exact 21-key Step-1 goal_hypothesis tool schema
- 5-field sealed_historical_v2_journals.json manifest:
  (canonical_relpath, file_bytes, file_sha256, journal_tip_sha256, legacy_schema_variant).
- Enforces exact full-file sha256(raw_journal_bytes) == file_sha256 on BOTH archive paths
  (preserving exact canonical_relpath identity even across duplicate-content groups!) AND
  /tmp replay copies (rejecting same-size, same-tip key-reordered / whitespace-altered copies).
- Never infers a sealed protocol variant from an empty keyset (journals with 0 Goal version
  records are handled cleanly without stamping any variant).
- Routes unsealed missing-version records (including unregistered step1_tool_21k unless
  allow_unsealed_offline_forensics=True) to UNKNOWN (UNRECOGNIZED_UNSEALED_LEGACY_RECORD),
  contradictory protocol_version/contract to PROTOCOL_CONTRACT_CONTRADICTION, and unversioned
  new live writes to MISSING_NEW_RECORD_PROTOCOL_VERSION.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .protocol import PROTOCOL_V3_CONTRACT_SHA256, PROTOCOL_VERSION
from .segmenter import SEGMENTER_VERSION

SEALED_MANIFEST_SCHEMA = "uaea.sealed_historical_v2_journals.v3"
JOURNAL_ROW_SCHEMA = "uaea.research_goal_continuity.v1"

DEFAULT_SEALED_MANIFEST_PATH = Path(
    "/home/wqkan_wsl/uaea-n1x/archive/maintenance-records/"
    "step2-goal-counterfactual-20261208/v3-sealed-lineage-20261214/"
    "sealed_historical_v2_journals.json"
)


def _derive_default_archive_root(manifest_path: Path) -> Path:
    for parent in manifest_path.resolve().parents:
        if parent.name == "archive":
            return parent.parent
    return Path("/home/wqkan_wsl/uaea-n1x")


DEFAULT_ARCHIVE_ROOT = _derive_default_archive_root(DEFAULT_SEALED_MANIFEST_PATH)
SEALED_HISTORICAL_V2_MANIFEST_SHA256 = "ee2b1213ad46e75e7c82fa084d9be43bb2de961ad4d25f62bb000b8f1aba28cf"
_SEALED_MANIFEST_ENTRY_KEYS: frozenset[str] = frozenset(
    {
        "canonical_relpath",
        "file_bytes",
        "file_sha256",
        "journal_tip_sha256",
        "legacy_schema_variant",
    }
)

SEALED_V2_PRIMARY_CONTRACT_SHA256 = "3dfe544fc38b4f251b4ab6742c8c4a5bfd282a4430eaa8aeb79abeecf6ded104"
SEALED_V2_PREREG_CONTRACT_SHA256 = "1e07fa4400e360cc1b556eaf176ce827c22ba8ec7db7d5ad669a6752ed38fa2f"
SEALED_V2_CONTRACT_SHAS: frozenset[str] = frozenset(
    {SEALED_V2_PRIMARY_CONTRACT_SHA256, SEALED_V2_PREREG_CONTRACT_SHA256}
)
SEALED_V2_VALIDATOR_VERSION = "route_b_validator.v2_20261210"
ROUTE_B_SIDECAR_CHANNEL = "route_b_post_turn_sidecar"

VALID_LEGACY_VARIANTS: frozenset[str] = frozenset(
    {"v2_20261210_41k", "v2_20261208_29k", "v2_20261209_32k", "step1_tool_21k"}
)

# Exact closed metadata keysets verified across all 850 historical non-checkpoint goal-journal.jsonl files.
LEGACY_21K_KEYS: frozenset[str] = frozenset(
    {
        "adoption_eligible",
        "asserted_support_input_ids",
        "authority_level",
        "basis_input_status_at_proposal",
        "basis_input_versions",
        "evidence_ids",
        "hypothesis",
        "input_id",
        "new_independent_external_evidence",
        "operation",
        "previous_candidate_id",
        "proposal",
        "quote_verified",
        "reference_validation",
        "request_sha256",
        "research_only",
        "semantic_correctness",
        "source_kind",
        "submitted_proposal",
        "thread_id",
        "turn_id",
    }
)

LEGACY_29K_KEYS: frozenset[str] = LEGACY_21K_KEYS | frozenset(
    {
        "horizon",
        "shelve_summary",
        "shelved_topic",
        "sidecar_channel",
        "sidecar_operation",
        "sidecar_parent_id",
        "standing_constraint",
        "standing_constraints",
    }
)

LEGACY_32K_EXTRA_KEYS: frozenset[str] = frozenset(
    {
        "effective_summary",
        "raw_proposed_summary",
        "summary_preserved_prior",
    }
)

LEGACY_32K_KEYS: frozenset[str] = LEGACY_29K_KEYS | LEGACY_32K_EXTRA_KEYS

LEGACY_41K_KEYS: frozenset[str] = LEGACY_32K_KEYS | frozenset(
    {
        "constraint_decision",
        "proposal_contract_sha256",
        "proposal_provenance",
        "quote_anchor",
        "raw_model_verbatim_quote",
        "reopened_shelved",
        "session_constraint_clauses",
        "validator_contract_sha256",
        "validator_version",
    }
)

assert len(LEGACY_21K_KEYS) == 21
assert len(LEGACY_29K_KEYS) == 29
assert len(LEGACY_32K_KEYS) == 32
assert len(LEGACY_41K_KEYS) == 41

# Keys strictly belonging to v3 (must NEVER appear in v2/step1 historical records).
V3_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "segmenter_version",
        "segment_catalog_sha256",
        "alias_snapshot_sha256",
        "ops",
        "origin_proof",
        "source_log_ref_id",
        "export_intent_digest_sha256",
        "consumption_digest_sha256",
        "projection_eligibility",
        "source_escalation_policy",
        "lifecycle_horizon",
        "propagation_scope",
    }
)

V2_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "proposal_contract_sha256",
        "validator_contract_sha256",
        "validator_version",
        "sidecar_operation",
        "quote_anchor",
        "raw_model_verbatim_quote",
        "summary_preserved_prior",
    }
)


class LegacyLineageError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SealedJournalEntry:
    canonical_relpath: str
    file_bytes: int
    file_sha256: str
    journal_tip_sha256: str
    legacy_schema_variant: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LineageClassification:
    status: str  # "V3_ACTIVE" | "V2_READ_ONLY" | "STEP1_TOOL_READ_ONLY" | "EMPTY_NO_GOAL_VERSIONS" | "OFFLINE_FORENSIC_ONLY" | "UNKNOWN" | "REJECTED"
    reader_mode: str  # "v3_rw" | "v2_readonly" | "step1_readonly" | "empty_readonly" | "offline_forensic_readonly" | "blocked"
    legacy_schema_variant: str | None
    canonical_relpath: str | None
    file_bytes: int
    file_sha256: str
    journal_tip_sha256: str | None
    goal_version_count: int
    error_code: str | None = None
    error_message: str | None = None
    path_ambiguity: bool = False
    ambiguous_duplicate_relpaths: tuple[str, ...] = ()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _goal_continuity_digest(row_without_sha: Mapping[str, Any]) -> str:
    """Exact match to harness/goal_integration.py:L43-44 digest()."""
    return _sha256_hex(json.dumps(row_without_sha, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _verify_journal_hash_chain(raw_bytes: bytes) -> tuple[list[dict[str, Any]], str]:
    """Verify unbroken uaea.research_goal_continuity.v1 (seq, previous_sha256, sha256) chain from INIT."""
    if not raw_bytes or not raw_bytes.endswith(b"\n"):
        raise LegacyLineageError("CORRUPT_JOURNAL_CHAIN", "Journal is empty or lacks trailing newline")
    rows: list[dict[str, Any]] = []
    previous = ""
    for seq, raw_line in enumerate(raw_bytes.splitlines(), start=1):
        try:
            row = json.loads(raw_line.decode("utf-8", errors="strict"))
        except Exception as exc:
            raise LegacyLineageError("CORRUPT_JOURNAL_CHAIN", f"Malformed JSON at line {seq}: {exc}") from exc
        if not isinstance(row, dict):
            raise LegacyLineageError("CORRUPT_JOURNAL_CHAIN", f"Row {seq} is not a JSON object")
        expected_sha = row.get("sha256")
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            raise LegacyLineageError("CORRUPT_JOURNAL_CHAIN", f"Row {seq} missing valid sha256")
        body = {k: v for k, v in row.items() if k != "sha256"}
        if (
            body.get("schema") != JOURNAL_ROW_SCHEMA
            or type(body.get("seq")) is not int
            or body.get("seq") != seq
            or body.get("previous_sha256") != previous
            or _goal_continuity_digest(body) != expected_sha
        ):
            raise LegacyLineageError("CORRUPT_JOURNAL_CHAIN", f"Hash/seq chain mismatch at line {seq}")
        rows.append(row)
        previous = expected_sha

    if not rows or rows[0].get("kind") != "INIT":
        raise LegacyLineageError("CORRUPT_JOURNAL_CHAIN", "Journal does not begin with INIT row")
    return rows, previous


def _extract_goal_version_metadatas(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Extract all Goal version metadata dicts from EVENT, IMPORT, and CROSS_SESSION_IMPORT rows."""
    metas: list[dict[str, Any]] = []

    def _from_event_envelope(ev_wrapper: Any) -> None:
        if not isinstance(ev_wrapper, Mapping):
            return
        # Restrict strictly to committed RESEARCH_GOAL_VERSION records (exclude RESEARCH_GOAL_REJECTED).
        if ev_wrapper.get("event") != "RESEARCH_GOAL_VERSION":
            return
        inner = ev_wrapper.get("payload")
        if not isinstance(inner, Mapping):
            return
        rec = inner.get("record")
        if not isinstance(rec, Mapping):
            return
        md = rec.get("metadata")
        if isinstance(md, dict) and md:
            metas.append(md)

    for row in rows:
        kind = row.get("kind")
        pl = row.get("payload")
        if not isinstance(pl, Mapping):
            continue
        if kind == "EVENT":
            _from_event_envelope(pl.get("event"))
        elif kind in ("IMPORT", "CROSS_SESSION_IMPORT"):
            evs = pl.get("events")
            if isinstance(evs, list):
                for item in evs:
                    if isinstance(item, Mapping):
                        _from_event_envelope(item.get("event"))
    return metas


def _match_closed_legacy_metadata_variant(
    md: Mapping[str, Any],
    *,
    allowed_v2_contract_shas: frozenset[str] = SEALED_V2_CONTRACT_SHAS,
) -> str | None:
    """Strictly classify one missing-protocol_version metadata dict against the 4 closed cohorts.

    Returns variant name or None if it does not match any closed whitelist.
    """
    keys = frozenset(md.keys())
    if keys & V3_ONLY_KEYS:
        return None
    if md.get("adoption_eligible") is not False:
        return None
    if md.get("research_only") is not True:
        return None

    # Rule 3a: v2_20261210_41k
    if keys == LEGACY_41K_KEYS:
        pcs = md.get("proposal_contract_sha256")
        vcs = md.get("validator_contract_sha256")
        if (
            isinstance(pcs, str)
            and pcs == vcs
            and pcs in allowed_v2_contract_shas
            and md.get("validator_version") == SEALED_V2_VALIDATOR_VERSION
            and md.get("sidecar_channel") == ROUTE_B_SIDECAR_CHANNEL
            and md.get("quote_verified") is True
            and isinstance(md.get("quote_anchor"), dict)
            and isinstance(md.get("sidecar_operation"), str)
            and bool(md.get("sidecar_operation"))
            and isinstance(md.get("effective_summary"), str)
            and isinstance(md.get("raw_proposed_summary"), str)
            and type(md.get("summary_preserved_prior")) is bool
        ):
            return "v2_20261210_41k"
        return None

    # Rule 3b-32: v2_20261209_32k (exact 29k + ONLY 3 strictly typed summary fields)
    if keys == LEGACY_32K_KEYS:
        if (
            md.get("sidecar_channel") == ROUTE_B_SIDECAR_CHANNEL
            and md.get("quote_verified") is True
            and isinstance(md.get("sidecar_operation"), str)
            and bool(md.get("sidecar_operation"))
            and isinstance(md.get("proposal"), dict)
            and isinstance(md["proposal"].get("quote"), str)
            and isinstance(md.get("effective_summary"), str)
            and isinstance(md.get("raw_proposed_summary"), str)
            and type(md.get("summary_preserved_prior")) is bool
        ):
            return "v2_20261209_32k"
        return None

    # Rule 3b-29: v2_20261208_29k (exact 29-key closed whitelist)
    if keys == LEGACY_29K_KEYS:
        if (
            md.get("sidecar_channel") == ROUTE_B_SIDECAR_CHANNEL
            and md.get("quote_verified") is True
            and isinstance(md.get("sidecar_operation"), str)
            and bool(md.get("sidecar_operation"))
            and isinstance(md.get("proposal"), dict)
            and isinstance(md["proposal"].get("quote"), str)
        ):
            return "v2_20261208_29k"
        return None

    # Rule 3c: step1_tool_21k (exact 21-key Step-1 tool whitelist, sidecar_channel absent / None)
    if keys == LEGACY_21K_KEYS:
        if md.get("sidecar_channel") is None:
            return "step1_tool_21k"
        return None

    return None


def classify_record_protocol_version(
    record: Mapping[str, Any],
    *,
    allowed_v2_contract_shas: frozenset[str] = SEALED_V2_CONTRACT_SHAS,
) -> tuple[str, str | None]:
    """Classify a single record carrying explicit protocol_version (Rules 1, 2, 5 in Rev 3-v3 §5).

    Returns (status_code, error_code):
    - ("V3_ACTIVE", None) for valid protocol_version == 3
    - ("V2_READ_ONLY", None) for valid protocol_version == 2
    - ("MISSING_PROTOCOL_VERSION", None) if protocol_version absent (must be checked via sealed journal manifest)
    - ("REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION") on any contradiction/bool/float/unknown int.
    """
    if "protocol_version" not in record:
        return "MISSING_PROTOCOL_VERSION", None

    pv = record["protocol_version"]
    if type(pv) is not int or pv not in (2, 3):
        return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"

    keys = frozenset(record.keys())
    if pv == 3:
        if keys & V2_ONLY_KEYS:
            return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
        if record.get("validator_version") == SEALED_V2_VALIDATOR_VERSION:
            return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
        if record.get("proposal_contract_sha256") in allowed_v2_contract_shas:
            return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
        csha = record.get("contract_sha256")
        if csha is not None and csha != PROTOCOL_V3_CONTRACT_SHA256:
            return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
        sver = record.get("segmenter_version")
        if sver is not None and sver != SEGMENTER_VERSION:
            return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
        return "V3_ACTIVE", None

    # pv == 2: Require matching sealed v2 contract SHA, validator_version, adoption_eligible===False, research_only===True, zero v3 keys.
    if keys & V3_ONLY_KEYS:
        return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
    pcs = record.get("proposal_contract_sha256")
    if not isinstance(pcs, str) or pcs not in allowed_v2_contract_shas:
        return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
    vver = record.get("validator_version")
    if vver != SEALED_V2_VALIDATOR_VERSION:
        return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
    if record.get("adoption_eligible") is not False or record.get("research_only") is not True:
        return "REJECTED", "PROTOCOL_CONTRACT_CONTRADICTION"
    return "V2_READ_ONLY", None


def validate_new_record_write(record: Mapping[str, Any]) -> None:
    """Rule 6: Hard-reject any newly written live record lacking protocol_version == 3 pre-commit."""
    if not isinstance(record, Mapping):
        raise LegacyLineageError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "Record must be a mapping")
    if "protocol_version" not in record:
        raise LegacyLineageError("MISSING_NEW_RECORD_PROTOCOL_VERSION", "New live write lacks protocol_version == 3")
    pv = record["protocol_version"]
    if type(pv) is not int or pv != PROTOCOL_VERSION:
        if pv == 2 or (isinstance(pv, (bool, float, int)) and pv != 3):
            raise LegacyLineageError(
                "PROTOCOL_CONTRACT_CONTRADICTION",
                f"New live write has non-v3 protocol_version: {pv!r}",
            )
        raise LegacyLineageError("MISSING_NEW_RECORD_PROTOCOL_VERSION", f"Invalid protocol_version: {pv!r}")
    status, err = classify_record_protocol_version(record)
    if status != "V3_ACTIVE":
        raise LegacyLineageError(err or "PROTOCOL_CONTRACT_CONTRADICTION", "New v3 record contradicts v3 contract")


def build_sealed_historical_manifest(
    root_dir: Path | str,
    *,
    scan_subdirs: Sequence[str] = ("research-records", "archive"),
    exclude_path_substring: str = "/checkpoints/",
    allowed_v2_contract_shas: frozenset[str] = SEALED_V2_CONTRACT_SHAS,
) -> dict[str, Any]:
    """Read-only scan building the 5-field sealed_historical_v2_journals.json manifest.

    External Audit P1-2 invariants strictly enforced:
    1. Journals with 0 Goal version records are NEVER stamped with a legacy variant
       (counted in zero_goal_version_files; excluded from sealed_entries).
    2. Duplicate-content groups with distinct paths preserve EVERY distinct canonical_relpath
       entry individually (never deduplicating paths by file_sha256 alone!).
    3. Zero writes to scanned files.
    """
    root = Path(root_dir)
    entries: list[dict[str, Any]] = []
    zero_goal_relpaths: list[str] = []
    unrecognized_relpaths: list[dict[str, Any]] = []
    variant_counts: dict[str, int] = {v: 0 for v in sorted(VALID_LEGACY_VARIANTS)}

    candidate_paths: list[tuple[str, Path]] = []
    for sub in scan_subdirs:
        base = root / sub
        if not base.exists():
            continue
        for fp in sorted(base.rglob("goal-journal.jsonl")):
            rel = fp.relative_to(root).as_posix()
            if exclude_path_substring and exclude_path_substring in f"/{rel}":
                continue
            candidate_paths.append((rel, fp))

    for rel, fp in candidate_paths:
        raw = fp.read_bytes()
        fbytes = len(raw)
        fsha = _sha256_hex(raw)
        try:
            rows, tip_sha = _verify_journal_hash_chain(raw)
        except LegacyLineageError as exc:
            unrecognized_relpaths.append({"canonical_relpath": rel, "error_code": exc.code, "error": exc.message})
            continue

        metas = _extract_goal_version_metadatas(rows)
        if not metas:
            # NEVER infer a sealed protocol variant from an empty keyset!
            zero_goal_relpaths.append(rel)
            continue

        variants_seen: set[str] = set()
        failed = False
        for md in metas:
            v = _match_closed_legacy_metadata_variant(md, allowed_v2_contract_shas=allowed_v2_contract_shas)
            if v is None:
                failed = True
                break
            variants_seen.add(v)

        if failed or len(variants_seen) != 1:
            unrecognized_relpaths.append(
                {
                    "canonical_relpath": rel,
                    "error_code": "UNRECOGNIZED_UNSEALED_LEGACY_RECORD",
                    "variants_seen": sorted(variants_seen),
                }
            )
            continue

        variant = next(iter(variants_seen))
        entry = SealedJournalEntry(
            canonical_relpath=rel,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=tip_sha,
            legacy_schema_variant=variant,
        )
        entries.append(entry.to_dict())
        variant_counts[variant] = variant_counts.get(variant, 0) + 1

    entries.sort(key=lambda e: e["canonical_relpath"])
    return {
        "schema": SEALED_MANIFEST_SCHEMA,
        "total_scanned_journals": len(candidate_paths),
        "sealed_entry_count": len(entries),
        "zero_goal_version_count": len(zero_goal_relpaths),
        "unrecognized_count": len(unrecognized_relpaths),
        "variant_counts": variant_counts,
        "entries": entries,
        "zero_goal_version_relpaths": sorted(zero_goal_relpaths),
        "unrecognized": unrecognized_relpaths,
    }


def _load_and_verify_manifest_file(
    manifest_path: Path | str,
    *,
    expected_sha256: str,
) -> dict[str, Any]:
    """Internal helper loading a manifest file and verifying sha256(manifest_bytes) == expected_sha256."""
    mp = Path(manifest_path)
    if not mp.is_file():
        raise LegacyLineageError("SEALED_MANIFEST_MISSING", f"Sealed historical manifest not found: {mp}")
    raw = mp.read_bytes()
    actual_sha = _sha256_hex(raw)
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64 or actual_sha != expected_sha256:
        raise LegacyLineageError(
            "SEALED_MANIFEST_HASH_MISMATCH",
            f"Manifest SHA-256 {actual_sha} != pinned {expected_sha256!r}",
        )
    try:
        data = json.loads(raw.decode("utf-8", errors="strict"))
    except Exception as exc:
        raise LegacyLineageError("SEALED_MANIFEST_CORRUPT", f"Invalid UTF-8/JSON in sealed manifest: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SEALED_MANIFEST_SCHEMA:
        raise LegacyLineageError("SEALED_MANIFEST_CORRUPT", "Invalid sealed manifest schema")
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise LegacyLineageError("SEALED_MANIFEST_CORRUPT", "Sealed manifest entries must be a list")
    for idx, ent in enumerate(entries):
        if (
            not isinstance(ent, Mapping)
            or frozenset(ent.keys()) != _SEALED_MANIFEST_ENTRY_KEYS
            or not isinstance(ent["canonical_relpath"], str)
            or not ent["canonical_relpath"]
            or type(ent["file_bytes"]) is not int
            or ent["file_bytes"] <= 0
            or not isinstance(ent["file_sha256"], str)
            or len(ent["file_sha256"]) != 64
            or not isinstance(ent["journal_tip_sha256"], str)
            or len(ent["journal_tip_sha256"]) != 64
            or ent["legacy_schema_variant"] not in VALID_LEGACY_VARIANTS
        ):
            raise LegacyLineageError("SEALED_MANIFEST_CORRUPT", f"Invalid sealed manifest entry at index {idx}")
    return data


def load_and_verify_sealed_manifest() -> dict[str, Any]:
    """Official runtime loader strictly pinned to DEFAULT_SEALED_MANIFEST_PATH & SEALED_HISTORICAL_V2_MANIFEST_SHA256.

    Caller overrides are forbidden on the official runtime entrypoint (P1-R2-3).
    """
    return _load_and_verify_manifest_file(
        DEFAULT_SEALED_MANIFEST_PATH,
        expected_sha256=SEALED_HISTORICAL_V2_MANIFEST_SHA256,
    )


def _classify_journal_internal(
    journal_path: Path | str,
    *,
    manifest: Mapping[str, Any] | None,
    manifest_path: Path | str | None,
    expected_manifest_sha256: str | None,
    archive_root: Path | str | None,
    allow_unsealed_offline_forensics: bool,
    allowed_v2_contract_shas: frozenset[str],
    offline_forensic_mode: bool,
) -> LineageClassification:
    """Verify & classify a goal-journal.jsonl file per Rev 3-v3 §5 + Rev 3-v4 §3 P1-2.

    - Enforces exact full-file sha256(raw_bytes) == file_sha256 on BOTH archive paths AND /tmp replay copies!
    - Preserves exact canonical_relpath identity when path resides under archive_root (even across
      duplicate-content groups!).
    - Refuses to stamp a sealed variant on journals with 0 Goal version records.
    """
    jpath = Path(journal_path)
    raw = jpath.read_bytes()
    fbytes = len(raw)
    fsha = _sha256_hex(raw)

    try:
        rows, tip_sha = _verify_journal_hash_chain(raw)
    except LegacyLineageError as exc:
        return LineageClassification(
            status="UNKNOWN",
            reader_mode="blocked",
            legacy_schema_variant=None,
            canonical_relpath=None,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=None,
            goal_version_count=0,
            error_code=exc.code,
            error_message=exc.message,
        )

    # Check if journal is explicitly protocol_version == 3 or == 2 via INIT or records.
    init_raw_payload = rows[0].get("payload")
    if not isinstance(init_raw_payload, Mapping):
        return LineageClassification(
            status="REJECTED",
            reader_mode="blocked",
            legacy_schema_variant=None,
            canonical_relpath=None,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=tip_sha,
            goal_version_count=0,
            error_code="PROTOCOL_CONTRACT_CONTRADICTION",
            error_message="INIT payload must be a mapping",
        )
    init_payload = init_raw_payload
    if "protocol_version" in init_payload:
        st, err = classify_record_protocol_version(init_payload, allowed_v2_contract_shas=allowed_v2_contract_shas)
        if st == "REJECTED":
            return LineageClassification(
                status="REJECTED",
                reader_mode="blocked",
                legacy_schema_variant=None,
                canonical_relpath=None,
                file_bytes=fbytes,
                file_sha256=fsha,
                journal_tip_sha256=tip_sha,
                goal_version_count=0,
                error_code=err,
                error_message="INIT protocol_version contradicts contract/schema",
            )
        if st == "V3_ACTIVE":
            if (
                init_payload.get("contract_sha256") != PROTOCOL_V3_CONTRACT_SHA256
                or init_payload.get("segmenter_version") != SEGMENTER_VERSION
            ):
                return LineageClassification(
                    status="REJECTED",
                    reader_mode="blocked",
                    legacy_schema_variant=None,
                    canonical_relpath=None,
                    file_bytes=fbytes,
                    file_sha256=fsha,
                    journal_tip_sha256=tip_sha,
                    goal_version_count=0,
                    error_code="PROTOCOL_CONTRACT_CONTRADICTION",
                    error_message="v3 INIT missing required contract_sha256 or segmenter_version",
                )
            for r in rows[1:]:
                rp = r.get("payload")
                if not isinstance(rp, Mapping):
                    return LineageClassification(
                        status="REJECTED",
                        reader_mode="blocked",
                        legacy_schema_variant=None,
                        canonical_relpath=None,
                        file_bytes=fbytes,
                        file_sha256=fsha,
                        journal_tip_sha256=tip_sha,
                        goal_version_count=len(rows) - 1,
                        error_code="PROTOCOL_CONTRACT_CONTRADICTION",
                        error_message="Non-mapping payload row inside v3 journal",
                    )
                rst, rerr = classify_record_protocol_version(rp, allowed_v2_contract_shas=allowed_v2_contract_shas)
                if rst != "V3_ACTIVE":
                    return LineageClassification(
                        status="REJECTED",
                        reader_mode="blocked",
                        legacy_schema_variant=None,
                        canonical_relpath=None,
                        file_bytes=fbytes,
                        file_sha256=fsha,
                        journal_tip_sha256=tip_sha,
                        goal_version_count=len(rows) - 1,
                        error_code=rerr or "PROTOCOL_CONTRACT_CONTRADICTION",
                        error_message="Non-v3 or contradictory record inside v3 journal",
                    )
            return LineageClassification(
                status="V3_ACTIVE",
                reader_mode="v3_rw",
                legacy_schema_variant=None,
                canonical_relpath=None,
                file_bytes=fbytes,
                file_sha256=fsha,
                journal_tip_sha256=tip_sha,
                goal_version_count=len(rows) - 1,
            )
        # Any non-v3 explicit protocol_version on INIT (e.g., v2 INIT):
        # 0-version unsealed journals MUST NEVER be stamped V2_READ_ONLY; with metas, enforce closed 41k + protocol_version
        # parity AND route strictly through 5-field sealed manifest verification (P1-R2-REM-4: ZERO unsealed V2_READ_ONLY!).
        if st == "V2_READ_ONLY":
            metas_v2 = _extract_goal_version_metadatas(rows)
            if not metas_v2:
                return LineageClassification(
                    status="REJECTED",
                    reader_mode="blocked",
                    legacy_schema_variant=None,
                    canonical_relpath=None,
                    file_bytes=fbytes,
                    file_sha256=fsha,
                    journal_tip_sha256=tip_sha,
                    goal_version_count=0,
                    error_code="PROTOCOL_CONTRACT_CONTRADICTION",
                    error_message="Unsealed 0-version journal declaring protocol_version == 2 on INIT rejected",
                )
            closed_v2_explicit_keys = LEGACY_41K_KEYS | {"protocol_version"}
            for md in metas_v2:
                mst, merr = classify_record_protocol_version(md, allowed_v2_contract_shas=allowed_v2_contract_shas)
                if mst != "V2_READ_ONLY" or frozenset(md.keys()) != closed_v2_explicit_keys:
                    return LineageClassification(
                        status="REJECTED",
                        reader_mode="blocked",
                        legacy_schema_variant=None,
                        canonical_relpath=None,
                        file_bytes=fbytes,
                        file_sha256=fsha,
                        journal_tip_sha256=tip_sha,
                        goal_version_count=len(metas_v2),
                        error_code=merr or "PROTOCOL_CONTRACT_CONTRADICTION",
                        error_message="v2 INIT journal contains non-v2 or non-closed-schema metadata record",
                    )
            # Fall through to mandatory 5-field sealed manifest verification below (NEVER bypass manifest!).
            metas = metas_v2
            variant = "v2_20261210_41k"
        else:
            metas = _extract_goal_version_metadatas(rows)
            variant = None
    else:
        metas = _extract_goal_version_metadatas(rows)
        variant = None

    # Check explicit protocol_version inside any metadata record (Rule 1, 2, 5)
    if variant is None:
        explicit_pvs: set[int] = set()
        for md in metas:
            if "protocol_version" in md:
                st, err = classify_record_protocol_version(md, allowed_v2_contract_shas=allowed_v2_contract_shas)
                if st == "REJECTED":
                    return LineageClassification(
                        status="REJECTED",
                        reader_mode="blocked",
                        legacy_schema_variant=None,
                        canonical_relpath=None,
                        file_bytes=fbytes,
                        file_sha256=fsha,
                        journal_tip_sha256=tip_sha,
                        goal_version_count=len(metas),
                        error_code=err,
                        error_message="Metadata protocol_version contradicts contract/schema",
                    )
                explicit_pvs.add(int(md["protocol_version"]))

        if explicit_pvs:
            if explicit_pvs == {3} and len(metas) == sum(1 for m in metas if "protocol_version" in m):
                # When INIT lacked protocol_version == 3, EVERY metadata record MUST explicitly bind v3 contract & segmenter!
                if all(
                    m.get("contract_sha256") == PROTOCOL_V3_CONTRACT_SHA256
                    and m.get("segmenter_version") == SEGMENTER_VERSION
                    for m in metas
                ):
                    return LineageClassification(
                        status="V3_ACTIVE",
                        reader_mode="v3_rw",
                        legacy_schema_variant=None,
                        canonical_relpath=None,
                        file_bytes=fbytes,
                        file_sha256=fsha,
                        journal_tip_sha256=tip_sha,
                        goal_version_count=len(metas),
                    )
                return LineageClassification(
                    status="REJECTED",
                    reader_mode="blocked",
                    legacy_schema_variant=None,
                    canonical_relpath=None,
                    file_bytes=fbytes,
                    file_sha256=fsha,
                    journal_tip_sha256=tip_sha,
                    goal_version_count=len(metas),
                    error_code="PROTOCOL_CONTRACT_CONTRADICTION",
                    error_message="v3 metadata records missing required contract_sha256 or segmenter_version without v3 INIT",
                )
            if explicit_pvs == {2} and len(metas) == sum(1 for m in metas if "protocol_version" in m):
                closed_v2_explicit_keys = LEGACY_41K_KEYS | {"protocol_version"}
                if all(frozenset(m.keys()) == closed_v2_explicit_keys for m in metas):
                    # P1-R2-REM-4: Fall through to mandatory 5-field sealed manifest verification (NEVER bypass manifest!).
                    variant = "v2_20261210_41k"
                else:
                    return LineageClassification(
                        status="REJECTED",
                        reader_mode="blocked",
                        legacy_schema_variant=None,
                        canonical_relpath=None,
                        file_bytes=fbytes,
                        file_sha256=fsha,
                        journal_tip_sha256=tip_sha,
                        goal_version_count=len(metas),
                        error_code="PROTOCOL_CONTRACT_CONTRADICTION",
                        error_message="Unsealed explicit protocol_version == 2 metadata failed closed 41k keyset parity",
                    )
            else:
                return LineageClassification(
                    status="REJECTED",
                    reader_mode="blocked",
                    legacy_schema_variant=None,
                    canonical_relpath=None,
                    file_bytes=fbytes,
                    file_sha256=fsha,
                    journal_tip_sha256=tip_sha,
                    goal_version_count=len(metas),
                    error_code="PROTOCOL_CONTRACT_CONTRADICTION",
                    error_message="Mixed or contradictory explicit protocol_version records in journal",
                )

    # Empty-keyset guard: NEVER infer a sealed historical variant when 0 Goal version records exist!
    if not metas:
        return LineageClassification(
            status="EMPTY_NO_GOAL_VERSIONS",
            reader_mode="empty_readonly",
            legacy_schema_variant=None,
            canonical_relpath=None,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=tip_sha,
            goal_version_count=0,
            error_code=None,
            error_message="Journal contains 0 Goal version records; no sealed variant inferred",
        )

    # Match every Goal version metadata record strictly against the 4 closed cohorts (when not explicit pv==2).
    if variant is None:
        variants_seen: set[str] = set()
        for md in metas:
            v = _match_closed_legacy_metadata_variant(md, allowed_v2_contract_shas=allowed_v2_contract_shas)
            if v is None:
                return LineageClassification(
                    status="UNKNOWN",
                    reader_mode="blocked",
                    legacy_schema_variant=None,
                    canonical_relpath=None,
                    file_bytes=fbytes,
                    file_sha256=fsha,
                    journal_tip_sha256=tip_sha,
                    goal_version_count=len(metas),
                    error_code="UNRECOGNIZED_UNSEALED_LEGACY_RECORD",
                    error_message="Goal version metadata does not match any closed legacy whitelist",
                )
            variants_seen.add(v)

        if len(variants_seen) != 1:
            return LineageClassification(
                status="UNKNOWN",
                reader_mode="blocked",
                legacy_schema_variant=None,
                canonical_relpath=None,
                file_bytes=fbytes,
                file_sha256=fsha,
                journal_tip_sha256=tip_sha,
                goal_version_count=len(metas),
                error_code="UNRECOGNIZED_UNSEALED_LEGACY_RECORD",
                error_message=f"Mixed legacy variants in single journal: {sorted(variants_seen)}",
            )

        variant = next(iter(variants_seen))

    # Determine whether journal_path resides under archive_root (or DEFAULT_ARCHIVE_ROOT when archive_root is None),
    # enforcing exact 5-field (canonical_relpath, file_bytes, file_sha256, journal_tip_sha256, legacy_schema_variant)
    # identity on ALL 432 real archive files under default classify_and_verify_journal(path)! (P1-R2-3 R3)
    relpath_under_archive: str | None = None
    eff_archive_root = Path(archive_root) if archive_root is not None else DEFAULT_ARCHIVE_ROOT
    try:
        rel_cand = jpath.resolve().relative_to(eff_archive_root.resolve()).as_posix()
        if archive_root is not None or rel_cand.startswith(("archive/", "research-records/")):
            relpath_under_archive = rel_cand
    except ValueError:
        relpath_under_archive = None

    # Enforce 5-field manifest verification (exact file_sha256 on BOTH archive paths AND /tmp replay copies!)
    # Official runtime path ALWAYS loads and verifies the pinned built-in manifest on disk (P1-R2-3).
    eff_manifest = manifest if offline_forensic_mode else None
    if eff_manifest is None:
        try:
            if offline_forensic_mode and manifest_path is not None:
                eff_sha = expected_manifest_sha256 if expected_manifest_sha256 is not None else SEALED_HISTORICAL_V2_MANIFEST_SHA256
                eff_manifest = _load_and_verify_manifest_file(manifest_path, expected_sha256=eff_sha)
            else:
                eff_manifest = load_and_verify_sealed_manifest()
        except LegacyLineageError as exc:
            return LineageClassification(
                status="UNKNOWN",
                reader_mode="blocked",
                legacy_schema_variant=None,
                canonical_relpath=relpath_under_archive,
                file_bytes=fbytes,
                file_sha256=fsha,
                journal_tip_sha256=tip_sha,
                goal_version_count=len(metas),
                error_code=exc.code,
                error_message=exc.message,
            )

    matching_entries: list[Mapping[str, Any]] = []
    if eff_manifest is not None:
        manifest_entries = eff_manifest.get("entries", [])
        if relpath_under_archive is not None:
            # Archive path: MUST match exact canonical_relpath + all 4 remaining fields!
            for ent in manifest_entries:
                if ent.get("canonical_relpath") == relpath_under_archive:
                    if (
                        ent.get("file_bytes") == fbytes
                        and ent.get("file_sha256") == fsha
                        and ent.get("journal_tip_sha256") == tip_sha
                        and ent.get("legacy_schema_variant") == variant
                    ):
                        matching_entries.append(ent)
                    break
        else:
            # /tmp or external replay copy: collect ALL matching entries (never silently pick first on duplicates!)
            for ent in manifest_entries:
                if (
                    ent.get("file_bytes") == fbytes
                    and ent.get("file_sha256") == fsha
                    and ent.get("journal_tip_sha256") == tip_sha
                    and ent.get("legacy_schema_variant") == variant
                ):
                    matching_entries.append(ent)

    if not matching_entries:
        if offline_forensic_mode and allow_unsealed_offline_forensics and variant == "step1_tool_21k":
            return LineageClassification(
                status="OFFLINE_FORENSIC_ONLY",
                reader_mode="offline_forensic_readonly",
                legacy_schema_variant=variant,
                canonical_relpath=relpath_under_archive,
                file_bytes=fbytes,
                file_sha256=fsha,
                journal_tip_sha256=tip_sha,
                goal_version_count=len(metas),
            )
        return LineageClassification(
            status="UNKNOWN",
            reader_mode="blocked",
            legacy_schema_variant=None,
            canonical_relpath=relpath_under_archive,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=tip_sha,
            goal_version_count=len(metas),
            error_code="UNRECOGNIZED_UNSEALED_LEGACY_RECORD",
            error_message=f"Missing/unsealed 5-field manifest match for variant={variant!r} (file_sha256={fsha[:16]}...)",
        )

    if relpath_under_archive is not None:
        resolved_rel: str | None = relpath_under_archive
        path_ambiguity = False
        ambiguous_relpaths: tuple[str, ...] = ()
    elif len(matching_entries) == 1:
        resolved_rel = str(matching_entries[0]["canonical_relpath"])
        path_ambiguity = False
        ambiguous_relpaths = ()
    else:
        # External /tmp copy matching a duplicate-content group: NEVER silently pick the first path!
        resolved_rel = None
        path_ambiguity = True
        ambiguous_relpaths = tuple(sorted(str(e["canonical_relpath"]) for e in matching_entries))

    if offline_forensic_mode:
        # Offline forensic helper NEVER grants official sealed V2_READ_ONLY certification!
        return LineageClassification(
            status="OFFLINE_FORENSIC_ONLY",
            reader_mode="offline_forensic_readonly",
            legacy_schema_variant=variant,
            canonical_relpath=resolved_rel,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=tip_sha,
            goal_version_count=len(metas),
            path_ambiguity=path_ambiguity,
            ambiguous_duplicate_relpaths=ambiguous_relpaths,
        )

    if variant == "step1_tool_21k":
        return LineageClassification(
            status="STEP1_TOOL_READ_ONLY",
            reader_mode="step1_readonly",
            legacy_schema_variant=variant,
            canonical_relpath=resolved_rel,
            file_bytes=fbytes,
            file_sha256=fsha,
            journal_tip_sha256=tip_sha,
            goal_version_count=len(metas),
            path_ambiguity=path_ambiguity,
            ambiguous_duplicate_relpaths=ambiguous_relpaths,
        )

    return LineageClassification(
        status="V2_READ_ONLY",
        reader_mode="v2_readonly",
        legacy_schema_variant=variant,
        canonical_relpath=resolved_rel,
        file_bytes=fbytes,
        file_sha256=fsha,
        journal_tip_sha256=tip_sha,
        goal_version_count=len(metas),
        path_ambiguity=path_ambiguity,
        ambiguous_duplicate_relpaths=ambiguous_relpaths,
    )


def classify_and_verify_journal(
    journal_path: Path | str,
    *,
    archive_root: Path | str | None = None,
    allowed_v2_contract_shas: frozenset[str] = SEALED_V2_CONTRACT_SHAS,
) -> LineageClassification:
    """Official runtime verifier locked strictly to pinned DEFAULT_SEALED_MANIFEST_PATH & SEALED_HISTORICAL_V2_MANIFEST_SHA256.

    Caller-supplied in-memory manifests, custom manifest paths, expected SHA-256 overrides, and unsealed
    forensics flags are strictly forbidden here (P1-R2-3). Use `inspect_journal_offline_forensics(...)`
    for non-authoritative offline forensic inspection.
    """
    return _classify_journal_internal(
        journal_path,
        manifest=None,
        manifest_path=None,
        expected_manifest_sha256=None,
        archive_root=archive_root,
        allow_unsealed_offline_forensics=False,
        allowed_v2_contract_shas=allowed_v2_contract_shas,
        offline_forensic_mode=False,
    )


def inspect_journal_offline_forensics(
    journal_path: Path | str,
    *,
    manifest: Mapping[str, Any] | None = None,
    manifest_path: Path | str | None = None,
    expected_manifest_sha256: str | None = None,
    archive_root: Path | str | None = None,
    allow_unsealed_offline_forensics: bool = True,
    allowed_v2_contract_shas: frozenset[str] = SEALED_V2_CONTRACT_SHAS,
) -> LineageClassification:
    """Isolated offline-only forensic journal inspector (P1-R2-3).

    Supports custom/test/trimmed manifests and unsealed step1_tool_21k offline inspection, but
    NEVER grants official sealed `V2_READ_ONLY` certification (returns `status='OFFLINE_FORENSIC_ONLY'`
    with `reader_mode='offline_forensic_readonly'`, or `UNKNOWN`/`REJECTED`).
    """
    return _classify_journal_internal(
        journal_path,
        manifest=manifest,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
        archive_root=archive_root,
        allow_unsealed_offline_forensics=allow_unsealed_offline_forensics,
        allowed_v2_contract_shas=allowed_v2_contract_shas,
        offline_forensic_mode=True,
    )

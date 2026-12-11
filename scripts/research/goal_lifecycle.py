"""Deterministic non-authoritative Goal lifecycle, projection gate & read-only telemetry.

Non-Engine contract (Path A):
- Pure structural fields and monotonic integer counters only.
- Zero Bayesian/S1/probabilistic scorers, zero semantic similarity, zero silent fallbacks.
- Never mutates immutable journal history, never touches ActiveGoal, never rewrites summaries.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any

from harness.goal_integration import digest
from research.goal_hypothesis import candidate_head

PROJECTION_MODES = ("off", "shadow_capture", "guarded_projection")
HORIZONS = ("open", "turn", "artifact")
HORIZON_ALIASES = {
    None: "open",
    "": "open",
    "open": "open",
    "d": "open",
    "turn": "turn",
    "turn(t)": "turn",
    "x": "turn",
    "artifact": "artifact",
    "artifact(t-1)": "artifact",
    "r": "artifact",
}
LIFECYCLE_ACTIONS = ("pause", "withdraw", "reaffirm", "set_horizon")
INCOMPLETE_OUTCOME_CLASSIFICATIONS = frozenset({
    "task_incomplete",
    "budget_stop",
    "external_interrupt",
    "external_web_outage",
    "execution_failure",
    "resource_stop",
    "stage_answer",
    "unknown",
})


def normalize_horizon(value: Any) -> str:
    """Normalize explicit horizon token; fail-closed on unknown values."""
    if value is None:
        return "open"
    if not isinstance(value, str):
        raise ValueError(f"Invalid horizon type: {type(value).__name__}")
    key = value.strip().casefold()
    if key in HORIZON_ALIASES:
        return HORIZON_ALIASES[key]
    raise ValueError(f"Unsupported horizon: {value!r}")


def validate_projection_mode(mode: str) -> str:
    if not isinstance(mode, str) or mode not in PROJECTION_MODES:
        raise ValueError(f"Unsupported goal projection mode: {mode!r}")
    return mode


@dataclass(frozen=True)
class GuardedProjectionPolicy:
    """Explicit deterministic projection gate thresholds (zero probabilistic scoring)."""
    mode: str = "shadow_capture"
    max_unconfirmed_age_turns: int = 4
    max_unconfirmed_compactions: int = 1
    include_paused_notice: bool = False

    def __post_init__(self) -> None:
        validate_projection_mode(self.mode)
        if type(self.max_unconfirmed_age_turns) is not int or self.max_unconfirmed_age_turns < 0:
            raise ValueError("max_unconfirmed_age_turns must be a non-negative integer")
        if type(self.max_unconfirmed_compactions) is not int or self.max_unconfirmed_compactions < 1:
            raise ValueError("max_unconfirmed_compactions must be an integer >= 1")
        if type(self.include_paused_notice) is not bool:
            raise ValueError("include_paused_notice must be bool")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "max_unconfirmed_age_turns": self.max_unconfirmed_age_turns,
            "max_unconfirmed_compactions": self.max_unconfirmed_compactions,
            "include_paused_notice": self.include_paused_notice,
        }


STAGE_ANSWER_CLASSIFICATION = "stage_answer"
HOST_STAGE_RESUME_VERIFIED_KEY = "host_stage_resume_verified"


def prior_turn_incomplete_reason(prior_entry_outcome: dict[str, Any] | None) -> str | None:
    """Return explicit fail-closed reason if previous turn ended in non-complete state.

    `stage_answer` is exempt ONLY when the Host call chain actually resumed that very
    same-thread `stage_answer` checkpoint (Host-set `host_stage_resume_verified is True`,
    never read from `entry-outcome.json`) AND the record is `state_recoverable`. An
    abandoned `stage_answer` (resume from an older checkpoint) never carries the flag.
    All other incomplete classifications stay fail-closed.
    """
    if not prior_entry_outcome:
        return None
    if not isinstance(prior_entry_outcome, dict):
        return "prior_turn_incomplete:invalid_outcome_record"
    cls = str(prior_entry_outcome.get("classification") or "unknown")
    if (
        cls == STAGE_ANSWER_CLASSIFICATION
        and prior_entry_outcome.get(HOST_STAGE_RESUME_VERIFIED_KEY) is True
        and prior_entry_outcome.get("state_recoverable") is True
    ):
        return None
    advance = prior_entry_outcome.get("advance_allowed")
    delivered = prior_entry_outcome.get("delivery_complete")
    if advance is False or delivered is False or cls in INCOMPLETE_OUTCOME_CLASSIFICATIONS:
        return f"prior_turn_incomplete:{cls}"
    return None


SIDECAR_CHANNEL = "route_b_post_turn_sidecar"
CONSTRAINT_CLAUSE_SPLIT_RE = re.compile(r"[；;。\n]+")
EXCLUDED_LIFECYCLE_STATUSES = frozenset({
    "source_unverified", "withdrawn", "artifact_excluded", "expired_turn", "superseded", "reopened_cleared",
    "cross_session_excluded", "revoked",
})


def cross_session_item_gate(
    store: Any,
    thread_id: str,
    item_id: str,
    origin_thread: str | None,
    item_class: str,
) -> tuple[bool, bool, str | None]:
    """Per-item cross-session scope/target/revocation check (zero thread-wide bypass).

    Returns (is_imported, eligible, exclusion_reason).
    """
    is_imported = bool(origin_thread is not None and origin_thread != thread_id)
    if hasattr(store, "is_item_revoked"):
        if store.is_item_revoked(thread_id, item_id, item_class):
            return is_imported, False, "cross_session_item_revoked"
    else:
        revoked = getattr(store, "revoked_items", {}) or {}
        rev = revoked.get(item_id)
        if isinstance(rev, dict) and rev.get("thread_id") == thread_id and rev.get("item_class") == item_class:
            return is_imported, False, "cross_session_item_revoked"
    if not is_imported:
        return False, True, None
    scopes = getattr(store, "item_scopes", {}) or {}
    sc = scopes.get(item_id)
    if not isinstance(sc, dict):
        return True, False, "cross_session_scope_session_only"
    if sc.get("item_class") != item_class:
        return True, False, "cross_session_scope_session_only"
    if sc.get("target_thread_id") != thread_id:
        return True, False, "cross_session_target_thread_mismatch"
    if sc.get("transferable_scope") != "cross_session_eligible":
        return True, False, "cross_session_scope_session_only"
    return True, True, None


def classify_candidate_lifecycle(
    *,
    record_status: Any,
    operator_status: Any,
    horizon: str,
    current_turn: int,
    last_reaffirmed_turn: int,
    sidecar_operation: Any = None,
    is_head: bool = True,
    sources_verified: bool = True,
    reopened: bool = False,
) -> tuple[str, list[str]]:
    """Single canonical lifecycle precedence shared by ALL lifecycle entrypoints.

    Step A (exclude first): source verification failure -> explicit withdrawn (operator
    withdraw, or withdrawn record that is not a sidecar shelve) -> artifact (unconditional,
    including creation turn) -> expired turn(t) -> superseded -> reopened shelve.
    Step B (route eligible): sidecar shelve -> `shelved`; operator pause -> `paused`;
    otherwise `active_candidate`. `open` never self-silences on compactions or `noop`s.
    """
    if not sources_verified:
        return "source_unverified", ["source_verification_failed_fail_closed"]
    shelve_record = sidecar_operation == "shelve"
    if operator_status == "withdrawn" or (record_status == "withdrawn" and not shelve_record):
        return "withdrawn", ["status_withdrawn"]
    if horizon == "artifact":
        return "artifact_excluded", ["horizon_artifact_excluded"]
    if horizon == "turn" and int(current_turn) > int(last_reaffirmed_turn):
        return "expired_turn", ["horizon_turn_expired"]
    if not is_head:
        return "superseded", ["superseded_by_newer_version"]
    if shelve_record and reopened:
        return "reopened_cleared", ["shelved_topic_reopened_by_user"]
    if shelve_record:
        return "shelved", ["shelved_do_not_resume"]
    if operator_status == "paused":
        return "paused", ["status_paused_non_active"]
    return "active_candidate", []


def _record_sources_verified(store: Any, rec: dict[str, Any], *, native_fallback: Any = None) -> bool:
    meta = rec.get("metadata") or {}
    primary = meta.get("input_id")
    if not isinstance(primary, str) or not primary:
        return False
    for iid in dict.fromkeys([primary] + list(meta.get("asserted_support_input_ids") or [])):
        if store.source_status(iid, native_fallback=native_fallback) != "original_native_prefix_verified":
            return False
    return True


def reopened_shelve_targets(
    store: Any,
    thread_id: str,
    *,
    verify_sources: bool = False,
    native_fallback: Any = None,
) -> dict[str, int]:
    """Map shelved target id -> journal version index of the latest Host-validated reopen record.

    When `verify_sources=True`, any `source_unverified` reopen record is excluded so an unverified
    reopen record can NEVER suppress a verified original shelved reminder.
    """
    out: dict[str, int] = {}
    for idx, rec in enumerate(store.visible(thread_id)):
        if verify_sources and not _record_sources_verified(store, rec, native_fallback=native_fallback):
            continue
        for ro in (rec.get("metadata") or {}).get("reopened_shelved") or []:
            tgt = ro.get("target_candidate_id") if isinstance(ro, dict) else None
            if isinstance(tgt, str) and tgt:
                out[tgt] = max(out.get(tgt, -1), idx)
    return out


def reopened_shelve_topics(
    store: Any,
    thread_id: str,
    *,
    verify_sources: bool = False,
    native_fallback: Any = None,
) -> dict[str, int]:
    """Map normalized shelved topic -> journal version index of the latest Host-validated reopen record."""
    out: dict[str, int] = {}
    for idx, rec in enumerate(store.visible(thread_id)):
        if verify_sources and not _record_sources_verified(store, rec, native_fallback=native_fallback):
            continue
        for ro in (rec.get("metadata") or {}).get("reopened_shelved") or []:
            top = ro.get("target_topic") if isinstance(ro, dict) else None
            if isinstance(top, str) and top.strip():
                k = top.strip()
                out[k] = max(out.get(k, -1), idx)
    return out


def split_constraint_clauses(text: Any) -> list[str]:
    """Split a standing-constraint string at explicit top-level delimiters into whole atomic clauses."""
    if not isinstance(text, str):
        return []
    return [c.strip() for c in CONSTRAINT_CLAUSE_SPLIT_RE.split(text) if c.strip()]


def constraint_clause_id(source_candidate_id: str, clause_index: int) -> str:
    tail = source_candidate_id.split(":", 1)[-1]
    return f"sc:{tail[:8]}:C{int(clause_index)}"


def session_constraint_clauses(
    store: Any,
    thread_id: str,
    *,
    current_turn: int | None = None,
    native_fallback: Any = None,
    verify_sources: bool = False,
) -> list[dict[str, Any]]:
    """Session-scoped standing constraints carried by the newest Route B sidecar version.

    Ordered newest-turn-first while preserving intra-turn clause document order. New-contract
    versions carry explicit `session_constraint_clauses`; legacy versions are interpreted from
    their inherited `standing_constraints` strings (`legacy_interpretation=True`).
    """
    versions = [r for r in store.visible(thread_id)
                if (r.get("metadata") or {}).get("sidecar_channel") == SIDECAR_CHANNEL]
    if not versions:
        return []
    order = {r["object_id"]: i for i, r in enumerate(versions)}
    newest_meta = versions[-1].get("metadata") or {}
    clauses: list[dict[str, Any]] = []
    if isinstance(newest_meta.get("session_constraint_clauses"), list):
        for c in newest_meta["session_constraint_clauses"]:
            if isinstance(c, dict) and isinstance(c.get("text"), str) and c["text"].strip():
                clauses.append(deepcopy(c))
    else:
        for s in list(newest_meta.get("standing_constraints") or []):
            if not isinstance(s, str) or not s.strip():
                continue
            birth = versions[-1]["object_id"]
            for r in versions:
                m = r.get("metadata") or {}
                if s in (m.get("standing_constraints") or []) or m.get("standing_constraint") == s:
                    birth = r["object_id"]
                    break
            for k, ctext in enumerate(split_constraint_clauses(s), 1):
                clauses.append({
                    "constraint_id": constraint_clause_id(birth, k),
                    "text": ctext,
                    "source_candidate_id": birth,
                    "clause_index": k,
                    "legacy_interpretation": True,
                })
    t_idx = store.current_turn_index(thread_id) if current_turn is None else int(current_turn)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in clauses:
        cid_sc = c.get("constraint_id")
        src = c.get("source_candidate_id")
        if cid_sc in seen:
            continue
        src_rec = store.versions.get(src) if isinstance(src, str) else None
        src_thread = (src_rec.get("metadata") or {}).get("thread_id") if isinstance(src_rec, dict) else None
        _is_imp, _elig, _exc_reason = cross_session_item_gate(
            store, thread_id, str(cid_sc or ""), src_thread, "standing_constraint_clause")
        if not _elig:
            continue
        if verify_sources and (src_rec is None
                               or not _record_sources_verified(store, src_rec, native_fallback=native_fallback)):
            continue
        cm = getattr(store, "candidate_meta", {}).get(src) or {}
        c["birth_turn"] = int(cm.get("created_turn", t_idx))
        c["age_turns"] = max(0, t_idx - c["birth_turn"])
        c["origin_thread"] = src_thread
        c["imported_cross_session"] = _is_imp
        c["_order"] = order.get(src, -1)
        seen.add(cid_sc)
        out.append(c)
    out.sort(key=lambda c: (-c["_order"], int(c.get("clause_index") or 0)))
    for c in out:
        c.pop("_order", None)
    return out


def _collect_excluded_cross_session_clauses_and_shelves(
    store: Any,
    thread_id: str,
    *,
    native_fallback: Any = None,
    verify_sources: bool = True,
) -> list[dict[str, Any]]:
    """Collect deterministic exclusion reasons for imported clauses & derived shelves."""
    reasons: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    versions = store.visible(thread_id)
    for rec in reversed(versions):
        meta = rec.get("metadata") or {}
        if meta.get("sidecar_operation") != "refine":
            continue
        topic = meta.get("shelved_topic")
        if not isinstance(topic, str) or not topic.strip():
            continue
        cid = rec["object_id"]
        sid = f"{cid}:shelved"
        origin_thread = meta.get("thread_id")
        is_imp, elig, exc = cross_session_item_gate(store, thread_id, sid, origin_thread, "shelved_head")
        if not elig and (sid, "shelved_head") not in seen:
            seen.add((sid, "shelved_head"))
            reasons.append({"item_id": sid, "item_class": "shelved_head", "reason": exc})
        elif is_imp and verify_sources and not _record_sources_verified(store, rec, native_fallback=native_fallback):
            if (sid, "shelved_head") not in seen:
                seen.add((sid, "shelved_head"))
                reasons.append({"item_id": sid, "item_class": "shelved_head", "reason": "source_unverified"})

    rb_versions = [r for r in versions if (r.get("metadata") or {}).get("sidecar_channel") == SIDECAR_CHANNEL]
    if rb_versions:
        newest_meta = rb_versions[-1].get("metadata") or {}
        raw_clauses: list[dict[str, Any]] = []
        if isinstance(newest_meta.get("session_constraint_clauses"), list):
            raw_clauses = [c for c in newest_meta["session_constraint_clauses"]
                           if isinstance(c, dict) and isinstance(c.get("text"), str) and c["text"].strip()]
        else:
            for s in list(newest_meta.get("standing_constraints") or []):
                if not isinstance(s, str) or not s.strip():
                    continue
                birth = rb_versions[-1]["object_id"]
                for r in rb_versions:
                    m = r.get("metadata") or {}
                    if s in (m.get("standing_constraints") or []) or m.get("standing_constraint") == s:
                        birth = r["object_id"]
                        break
                for k, ctext in enumerate(split_constraint_clauses(s), 1):
                    raw_clauses.append({
                        "constraint_id": constraint_clause_id(birth, k),
                        "text": ctext,
                        "source_candidate_id": birth,
                    })
        for c in raw_clauses:
            cid_sc = str(c.get("constraint_id") or "")
            src = c.get("source_candidate_id")
            src_rec = store.versions.get(src) if isinstance(src, str) else None
            src_thread = (src_rec.get("metadata") or {}).get("thread_id") if isinstance(src_rec, dict) else None
            is_imp, elig, exc = cross_session_item_gate(
                store, thread_id, cid_sc, src_thread, "standing_constraint_clause")
            if not elig and (cid_sc, "standing_constraint_clause") not in seen:
                seen.add((cid_sc, "standing_constraint_clause"))
                reasons.append({"item_id": cid_sc, "item_class": "standing_constraint_clause", "reason": exc})
            elif is_imp and verify_sources and (
                src_rec is None or not _record_sources_verified(store, src_rec, native_fallback=native_fallback)
            ):
                if (cid_sc, "standing_constraint_clause") not in seen:
                    seen.add((cid_sc, "standing_constraint_clause"))
                    reasons.append({"item_id": cid_sc, "item_class": "standing_constraint_clause",
                                    "reason": "source_unverified"})
    return reasons


def derived_refine_shelved_topics(
    store: Any,
    thread_id: str,
    *,
    current_turn: int | None = None,
    native_fallback: Any = None,
    verify_sources: bool = False,
) -> list[dict[str, Any]]:
    """`refine + shelved_topic` sub-topic tombstones (evaluated separately from the active mainline).

    Evaluates the carrying version's Step A exclusions (source verification, operator withdraw,
    effective horizon `artifact` / expired `turn(t)`) AND later Host-validated reopen records
    (`reopened_shelved`); newest first, topic-deduplicated.
    """
    versions = store.visible(thread_id)
    reopened = reopened_shelve_targets(
        store, thread_id, verify_sources=verify_sources, native_fallback=native_fallback)
    reopened_topics = reopened_shelve_topics(
        store, thread_id, verify_sources=verify_sources, native_fallback=native_fallback)
    t_idx = store.current_turn_index(thread_id) if current_turn is None else int(current_turn)
    out: list[dict[str, Any]] = []
    seen_topics: set[str] = set()
    for idx in range(len(versions) - 1, -1, -1):
        rec = versions[idx]
        meta = rec.get("metadata") or {}
        if meta.get("sidecar_operation") != "refine":
            continue
        topic = meta.get("shelved_topic")
        if not isinstance(topic, str) or not topic.strip() or topic.strip() in seen_topics:
            continue
        cid = rec["object_id"]
        sid = f"{cid}:shelved"
        origin_thread = meta.get("thread_id")
        is_imp, elig, _exc = cross_session_item_gate(store, thread_id, sid, origin_thread, "shelved_head")
        if not elig:
            continue
        if reopened.get(sid, -1) > idx or reopened_topics.get(topic.strip(), -1) > idx:
            seen_topics.add(topic.strip())
            continue
        sources_ok = (not verify_sources) or _record_sources_verified(store, rec, native_fallback=native_fallback)
        cmeta = store.candidate_lifecycle_meta(cid, current_turn=t_idx)
        eff_status, _ = classify_candidate_lifecycle(
            record_status=rec.get("status"),
            operator_status=cmeta["operator_status"],
            horizon=cmeta["horizon"],
            current_turn=t_idx,
            last_reaffirmed_turn=cmeta["last_reaffirmed_turn"],
            sidecar_operation=None,
            is_head=True,
            sources_verified=sources_ok,
            reopened=False,
        )
        if eff_status in EXCLUDED_LIFECYCLE_STATUSES:
            continue
        seen_topics.add(topic.strip())
        out.append({"candidate_id": sid, "source_candidate_id": cid, "shelved_topic": topic.strip(),
                    "version_index": idx, "origin_thread": origin_thread,
                    "imported_cross_session": is_imp})
    return out


def evaluate_candidates(
    store: Any,
    thread_id: str,
    *,
    policy: GuardedProjectionPolicy,
    budget: int = 4200,
    compact: bool = False,
    prior_entry_outcome: dict[str, Any] | None = None,
    current_turn: int | None = None,
    current_compactions: int | None = None,
    native_fallback: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate L1-L4 deterministic lifecycle & 3-mode Projection gate.

    Returns (guarded_dossier, evaluation_telemetry).
    Never mutates store or historical journal entries.
    """
    turn_idx = store.current_turn_index(thread_id) if current_turn is None else int(current_turn)
    comp_idx = store.current_compaction_count(thread_id) if current_compactions is None else int(current_compactions)

    turn_suppressions: list[str] = []
    if policy.mode == "off":
        turn_suppressions.append("mode_off")
    elif policy.mode == "shadow_capture":
        turn_suppressions.append("mode_shadow_capture_no_projection")
    if compact:
        turn_suppressions.append("native_compaction_request")
    inc_reason = prior_turn_incomplete_reason(prior_entry_outcome)
    if inc_reason:
        turn_suppressions.append(inc_reason)

    raw_heads = store.raw_heads(thread_id) if hasattr(store, "raw_heads") else store.heads(thread_id)
    chosen = list(reversed(raw_heads))  # latest first; no semantic preference inferred
    reopened_targets = reopened_shelve_targets(
        store, thread_id, verify_sources=True, native_fallback=native_fallback)
    version_order = {r["object_id"]: i for i, r in enumerate(store.visible(thread_id))}

    projected_records: list[tuple[dict[str, Any], dict[str, Any]]] = []
    projected_meta: list[dict[str, Any]] = []
    suppressed_meta: list[dict[str, Any]] = []
    paused_notices: list[dict[str, Any]] = []
    shelved_meta: list[dict[str, Any]] = []
    excluded_cross_session_reasons: list[dict[str, Any]] = []
    source_thread_ids_set: set[str] = set()

    for rec in chosen:
        cid = rec["object_id"]
        origin_thread = (rec.get("metadata") or {}).get("thread_id")
        icls_head = "shelved_head" if (rec.get("metadata") or {}).get("sidecar_operation") == "shelve" else "active_head"
        is_imported, cs_eligible, cs_exc_reason = cross_session_item_gate(
            store, thread_id, cid, origin_thread, icls_head)
        if is_imported and isinstance(origin_thread, str) and origin_thread:
            source_thread_ids_set.add(origin_thread)
        meta = store.candidate_lifecycle_meta(cid, current_turn=turn_idx, current_compactions=comp_idx)
        horizon = meta["horizon"]
        created_turn = meta["created_turn"]
        last_reaffirmed_turn = meta["last_reaffirmed_turn"]
        age_turns = meta["age_turns"]
        compactions_crossed = meta["compactions_crossed"]
        op_status = meta["operator_status"]

        # Verify all required input sources fail-closed
        req_inputs = [rec["metadata"]["input_id"]] + list(rec["metadata"].get("asserted_support_input_ids", []))
        src_statuses = {
            iid: store.source_status(iid, native_fallback=native_fallback)
            for iid in dict.fromkeys(req_inputs)
        }
        sources_verified = all(v == "original_native_prefix_verified" for v in src_statuses.values())

        paused_flag = False
        needs_reaffirm = False
        if not cs_eligible:
            eff_status = "revoked" if cs_exc_reason == "cross_session_item_revoked" else "cross_session_excluded"
            suppression_reasons = [str(cs_exc_reason)]
            excluded_cross_session_reasons.append({
                "item_id": cid, "item_class": icls_head, "reason": str(cs_exc_reason),
            })
        else:
            eff_status, suppression_reasons = classify_candidate_lifecycle(
                record_status=rec.get("status"),
                operator_status=op_status,
                horizon=horizon,
                current_turn=turn_idx,
                last_reaffirmed_turn=last_reaffirmed_turn,
                sidecar_operation=(rec.get("metadata") or {}).get("sidecar_operation"),
                is_head=True,
                sources_verified=sources_verified,
                reopened=reopened_targets.get(cid, -1) > version_order.get(cid, -1),
            )
            if is_imported and not sources_verified:
                excluded_cross_session_reasons.append({
                    "item_id": cid, "item_class": icls_head, "reason": "source_unverified",
                })
        if eff_status == "paused":
            paused_flag = True

        entry_summary = {
            "candidate_id": cid,
            "horizon": horizon,
            "horizon_source": meta.get("horizon_source", "default_legacy_open"),
            "status": eff_status,
            "created_turn": created_turn,
            "last_reaffirmed_turn": last_reaffirmed_turn,
            "age_turns": age_turns,
            "compactions_crossed": compactions_crossed,
            "sources_verified": sources_verified,
            "source_statuses": src_statuses,
            "paused_do_not_resume": paused_flag,
            "needs_operator_reaffirmation": needs_reaffirm,
            "origin_thread": origin_thread,
            "imported_cross_session": is_imported,
            "suppression_reasons": list(suppression_reasons),
        }

        if eff_status == "paused" and policy.include_paused_notice:
            paused_notices.append({
                "candidate_id": cid,
                "status": "paused",
                "paused_do_not_resume": True,
                "hypothesis": rec["metadata"]["hypothesis"]["hypothesis"],
                "note": "Explicitly paused by operator; DO NOT resume unless operator reopens.",
            })

        if eff_status in ("shelved", "paused"):
            if not turn_suppressions:
                shelved_meta.append(entry_summary)
            all_reasons = list(turn_suppressions) + list(suppression_reasons)
            suppressed_meta.append({**entry_summary, "suppression_reasons": all_reasons})
        elif not turn_suppressions and not suppression_reasons and len(projected_records) < 3:
            projected_records.append((rec, entry_summary))
            projected_meta.append(entry_summary)
        else:
            all_reasons = list(turn_suppressions) + list(suppression_reasons)
            if not turn_suppressions and not suppression_reasons and len(projected_records) >= 3:
                all_reasons.append("head_slot_cap_3")
            suppressed_entry = {**entry_summary, "suppression_reasons": all_reasons}
            suppressed_meta.append(suppressed_entry)

    # Build bounded dossier strictly preserving all non-authority invariants
    dossier: dict[str, Any] = {
        "interpretations_only": True,
        "semantic_correctness": "not_established",
        "is_source_evidence": False,
        "versions_immutable": True,
        "active_goal_adoption_disabled": True,
        "active_goal_id": "",
        "goal_is_not_authorization": True,
        "restored_history_is_not_new_observation": True,
        "projection_mode": policy.mode,
        "current_thread_id": thread_id,
        "heads": [],
        "history": [],
        "sources": [],
        "omitted_heads": 0,
        "omitted_history": 0,
        "omitted_sources": 0,
    }
    if not turn_suppressions and policy.include_paused_notice and paused_notices:
        dossier["paused_non_active_notices"] = deepcopy(paused_notices)

    for rec, meta_info in projected_records:
        h = candidate_head(rec)
        root = store.families[rec["object_id"]]
        h.update(
            origin_thread=rec["metadata"]["thread_id"],
            scope_binding=store.bindings[root],
            current_interpretation_applicable=True,
            horizon=meta_info["horizon"],
            lifecycle_status=meta_info["status"],
            created_turn=meta_info["created_turn"],
            last_reaffirmed_turn=meta_info["last_reaffirmed_turn"],
            age_turns=meta_info["age_turns"],
            compactions_crossed=meta_info["compactions_crossed"],
        )
        dossier["heads"].append(h)

    dossier["omitted_heads"] = max(0, len(raw_heads) - len(dossier["heads"]))
    selected = {h["candidate_id"] for h in dossier["heads"]}
    required: list[str] = []
    for cid in sorted(selected):
        chain = cid
        while chain:
            r = store.versions[chain]
            m = r["metadata"]
            for iid in [m["input_id"]] + m["asserted_support_input_ids"]:
                if iid not in required:
                    required.append(iid)
            if chain != cid:
                dossier["history"].append({
                    "candidate_id": chain,
                    "current": False,
                    "candidate_sha256": digest(r),
                    "hypothesis": m["hypothesis"]["hypothesis"],
                })
            chain = m["previous_candidate_id"]

    for iid in required:
        r = store.inputs[iid]
        text = r["metadata"]["text"]
        dossier["sources"].append({
            "input_id": iid,
            "origin_thread": r["metadata"]["provenance"]["thread_id"],
            "text": text[:600],
            "text_complete": len(text) <= 600,
            "sha256": r["metadata"]["raw_text_sha256"],
            "source_status": store.source_status(iid, native_fallback=native_fallback),
            "CURRENT_requires_current_registered_request": True,
        })

    while len(json.dumps(dossier, ensure_ascii=False)) > budget:
        if dossier["history"]:
            dossier["history"].pop()
            dossier["omitted_history"] += 1
        elif dossier["sources"]:
            dossier["sources"].pop()
            dossier["omitted_sources"] += 1
        elif dossier.get("paused_non_active_notices"):
            dossier["paused_non_active_notices"].pop()
        elif dossier["heads"]:
            dropped = dossier["heads"].pop()
            dossier["omitted_heads"] += 1
            dropped_id = dropped["candidate_id"]
            for idx, pm in enumerate(projected_meta):
                if pm["candidate_id"] == dropped_id:
                    suppressed_meta.append({**pm, "suppression_reasons": ["budget_evicted"]})
                    projected_meta.pop(idx)
                    break
        else:
            raise ValueError("Continuity view cannot fit mandatory identity budget")

    derived_shelved: list[dict[str, Any]] = []
    constraints: list[dict[str, Any]] = []
    if not turn_suppressions:
        derived_shelved = derived_refine_shelved_topics(
            store, thread_id, current_turn=turn_idx, native_fallback=native_fallback, verify_sources=True)
        constraints = session_constraint_clauses(
            store, thread_id, current_turn=turn_idx, native_fallback=native_fallback, verify_sources=True)
    for ds in derived_shelved:
        try:
            dmeta = store.candidate_lifecycle_meta(ds["source_candidate_id"], current_turn=turn_idx,
                                                   current_compactions=comp_idx)
            ds_age = int(dmeta["age_turns"])
        except Exception:
            ds_age = 0
        if ds.get("imported_cross_session") and isinstance(ds.get("origin_thread"), str):
            source_thread_ids_set.add(ds["origin_thread"])
        shelved_meta.append({"candidate_id": ds["candidate_id"], "status": "shelved", "horizon": "open",
                             "age_turns": ds_age, "derived_from_refine": ds["source_candidate_id"],
                             "origin_thread": ds.get("origin_thread"),
                             "imported_cross_session": bool(ds.get("imported_cross_session")),
                             "suppression_reasons": ["shelved_do_not_resume"]})
    for c in constraints:
        if c.get("imported_cross_session") and isinstance(c.get("origin_thread"), str):
            source_thread_ids_set.add(c["origin_thread"])
    excluded_cross_session_reasons.extend(
        _collect_excluded_cross_session_clauses_and_shelves(
            store, thread_id, native_fallback=native_fallback, verify_sources=True)
    )
    sidecar_projectable = bool(dossier["heads"]) or bool(shelved_meta) or bool(constraints)
    effective_wire_arm = (
        "on"
        if (policy.mode == "guarded_projection" and not turn_suppressions and bool(dossier["heads"]))
        else "off"
    )
    sidecar_effective_wire_arm = (
        "on"
        if (policy.mode == "guarded_projection" and not turn_suppressions and sidecar_projectable)
        else "off"
    )
    if not turn_suppressions and policy.mode == "guarded_projection" and not dossier["heads"]:
        turn_suppressions.append("no_eligible_active_candidates")
    eligible_ages = ([int(m.get("age_turns") or 0) for m in projected_meta]
                     + [int(m.get("age_turns") or 0) for m in shelved_meta]
                     + [int(c.get("age_turns") or 0) for c in constraints])
    max_eligible_item_age_turns = max(eligible_ages) if (eligible_ages and sidecar_effective_wire_arm == "on") else 0
    local_ages = ([int(m.get("age_turns") or 0) for m in projected_meta if not m.get("imported_cross_session")]
                  + [int(m.get("age_turns") or 0) for m in shelved_meta if not m.get("imported_cross_session")]
                  + [int(c.get("age_turns") or 0) for c in constraints if not c.get("imported_cross_session")])
    local_max_eligible_item_age_turns = max(local_ages) if (local_ages and sidecar_effective_wire_arm == "on") else 0
    cs_eligible_ids = {
        "active": [m["candidate_id"] for m in projected_meta if m.get("imported_cross_session")] if sidecar_effective_wire_arm == "on" else [],
        "shelved": [m["candidate_id"] for m in shelved_meta if m.get("imported_cross_session")] if sidecar_effective_wire_arm == "on" else [],
        "constraint": [c["constraint_id"] for c in constraints if c.get("imported_cross_session")] if sidecar_effective_wire_arm == "on" else [],
    }
    local_eligible_ids = {
        "active": [m["candidate_id"] for m in projected_meta if not m.get("imported_cross_session")] if sidecar_effective_wire_arm == "on" else [],
        "shelved": [m["candidate_id"] for m in shelved_meta if not m.get("imported_cross_session")] if sidecar_effective_wire_arm == "on" else [],
        "constraint": [c["constraint_id"] for c in constraints if not c.get("imported_cross_session")] if sidecar_effective_wire_arm == "on" else [],
    }

    telemetry = {
        "schema": "uaea.goal_projection_telemetry.v1",
        "projection_mode": policy.mode,
        "policy": policy.to_dict(),
        "effective_wire_arm": effective_wire_arm,
        "sidecar_effective_wire_arm": sidecar_effective_wire_arm,
        "compact": bool(compact),
        "turn_index": turn_idx,
        "compactions_total": comp_idx,
        "prior_entry_outcome": (
            {
                "classification": prior_entry_outcome.get("classification"),
                "advance_allowed": prior_entry_outcome.get("advance_allowed"),
                "delivery_complete": prior_entry_outcome.get("delivery_complete"),
            }
            if isinstance(prior_entry_outcome, dict)
            else None
        ),
        "turn_suppression_reasons": list(turn_suppressions),
        "projected_heads": projected_meta,
        "projected_shelved_heads": shelved_meta if sidecar_effective_wire_arm == "on" else [],
        "projected_session_constraint_ids": (
            [c["constraint_id"] for c in constraints] if sidecar_effective_wire_arm == "on" else []
        ),
        "cross_session_eligible_ids": cs_eligible_ids,
        "local_eligible_ids": local_eligible_ids,
        "excluded_cross_session_reasons": excluded_cross_session_reasons,
        "source_thread_ids": sorted(source_thread_ids_set),
        "target_thread_id": thread_id,
        "max_eligible_item_age_turns": max_eligible_item_age_turns,
        "local_max_eligible_item_age_turns": local_max_eligible_item_age_turns,
        "lifecycle_contract": "open_survives_compaction_and_noop_v2",
        "suppressed_heads": suppressed_meta,
        "event_counts": store.event_counts(thread_id),
        "invariants": {
            "active_goal_adoption_disabled": True,
            "active_goal_id": "",
            "goal_is_not_authorization": True,
            "interpretations_only": True,
        },
    }
    return dossier, telemetry


_GOAL_CMD_RE = re.compile(r"^\s*/goal(?:\s+(?P<rest>.*))?$", re.S)


def parse_goal_operator_command(text: str) -> tuple[str, dict[str, Any]] | None:
    """Explicit L4 operator terminal control parser (isomorphic to /web on|off).

    Returns None if text is not a /goal command.
    Returns (action, payload) on valid command, or ('error', {'message': ...}) fail-closed.
    Never guesses intent from natural language and never fabricates dialogue history.
    """
    if not isinstance(text, str):
        return None
    m = _GOAL_CMD_RE.match(text)
    if not m:
        return None
    rest = (m.group("rest") or "").strip()
    if not rest:
        return ("error", {"message": "用法：/goal status | /goal mode <off|shadow_capture|guarded_projection> | /goal <pause|withdraw|reaffirm> <candidate_id> [原因] | /goal horizon <candidate_id> <open|turn|artifact> [原因]"})
    parts = rest.split(None, 2)
    sub = parts[0].casefold()
    if sub == "status":
        if len(parts) > 1:
            return ("error", {"message": "/goal status 不接受额外参数；命令未执行。"})
        return ("status", {})
    if sub == "mode":
        if len(parts) != 2 or parts[1].casefold() not in PROJECTION_MODES:
            return ("error", {"message": f"/goal mode 仅支持 {' | '.join(PROJECTION_MODES)}；命令未执行。"})
        return ("set_mode", {"mode": parts[1].casefold()})
    if sub in ("pause", "withdraw", "reaffirm"):
        if len(parts) < 2 or not parts[1].strip():
            return ("error", {"message": f"/goal {sub} 需要明确的 <candidate_id>；命令未执行。"})
        cid = parts[1].strip()
        basis = parts[2].strip() if len(parts) == 3 and parts[2].strip() else f"explicit operator /goal {sub}"
        return (sub, {"candidate_id": cid, "basis": basis})
    if sub == "horizon":
        hparts = rest.split(None, 3)
        if len(hparts) < 3:
            return ("error", {"message": "/goal horizon 需要 <candidate_id> <open|turn|artifact> [原因]；命令未执行。"})
        cid = hparts[1].strip()
        try:
            hz = normalize_horizon(hparts[2])
        except ValueError:
            return ("error", {"message": "/goal horizon 仅支持 open | turn | artifact；命令未执行。"})
        basis = hparts[3].strip() if len(hparts) == 4 and hparts[3].strip() else f"explicit operator /goal horizon {hz}"
        return ("set_horizon", {"candidate_id": cid, "horizon": hz, "basis": basis})
    return ("error", {"message": f"未知 /goal 子命令：{sub}。仅支持 status | mode | pause | withdraw | reaffirm | horizon。"})


CODEX_COMPACTION_HANDOFF_PREFIX = (
    "Another language model started to solve this problem and produced a summary of its thinking process."
)


def evaluate_lifecycle(
    store: Any,
    thread_id: str,
    *,
    policy: GuardedProjectionPolicy | None = None,
    current_turn: int | None = None,
    current_compactions: int | None = None,
    native_fallback: Any = None,
) -> dict[str, dict[str, Any]]:
    """Formally evaluate L1-L3 lifecycle status for every visible candidate (heads & superseded).

    Enforces the exact same source verification as `evaluate_candidates()` and strict extraction.
    """
    pol = policy or GuardedProjectionPolicy(mode="guarded_projection")
    t_idx = store.current_turn_index(thread_id) if current_turn is None else int(current_turn)
    c_idx = store.current_compaction_count(thread_id) if current_compactions is None else int(current_compactions)
    head_ids = {r["object_id"] for r in (store.raw_heads(thread_id) if hasattr(store, "raw_heads") else store.heads(thread_id))}
    reopened_targets = reopened_shelve_targets(
        store, thread_id, verify_sources=True, native_fallback=native_fallback)
    version_order = {r["object_id"]: i for i, r in enumerate(store.visible(thread_id))}
    result: dict[str, dict[str, Any]] = {}
    for rec in store.visible(thread_id):
        cid = rec["object_id"]
        origin_thread = (rec.get("metadata") or {}).get("thread_id")
        icls_head = "shelved_head" if (rec.get("metadata") or {}).get("sidecar_operation") == "shelve" else "active_head"
        is_imported, cs_eligible, cs_exc_reason = cross_session_item_gate(
            store, thread_id, cid, origin_thread, icls_head)
        meta = store.candidate_lifecycle_meta(cid, current_turn=t_idx, current_compactions=c_idx)
        horizon = meta["horizon"]
        horizon_source = meta.get("horizon_source", "default_legacy_open")
        op_status = meta["operator_status"]
        age_turns = meta["age_turns"]
        comp_crossed = meta["compactions_crossed"]
        last_reaf = meta["last_reaffirmed_turn"]
        is_head = cid in head_ids
        sources_verified = _record_sources_verified(store, rec, native_fallback=native_fallback)

        if not cs_eligible:
            eff_status = "revoked" if cs_exc_reason == "cross_session_item_revoked" else "cross_session_excluded"
        else:
            eff_status, _reasons = classify_candidate_lifecycle(
                record_status=rec.get("status"),
                operator_status=op_status,
                horizon=horizon,
                current_turn=t_idx,
                last_reaffirmed_turn=last_reaf,
                sidecar_operation=(rec.get("metadata") or {}).get("sidecar_operation"),
                is_head=is_head,
                sources_verified=sources_verified,
                reopened=reopened_targets.get(cid, -1) > version_order.get(cid, -1),
            )

        result[cid] = {
            "candidate_id": cid,
            "is_head": is_head,
            "horizon": horizon,
            "horizon_source": horizon_source,
            "status": eff_status,
            "sources_verified": sources_verified,
            "created_turn": meta["created_turn"],
            "last_reaffirmed_turn": last_reaf,
            "age_turns": age_turns,
            "compactions_crossed": comp_crossed,
            "origin_thread": origin_thread,
            "imported_cross_session": is_imported,
        }
    return result


def extract_raw_compaction_summary(
    native_rows: list[dict[str, Any]],
    thread_id: str,
    *,
    turn_id: str | None = None,
    item_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Extract verbatim compaction summary strictly bound to (thread_id, turn_id, item_id).
    Never falls back to an older compaction event when the current event has no summary.
    """
    for idx in range(len(native_rows) - 1, -1, -1):
        row = native_rows[idx]
        msg = row.get("message") or {}
        if msg.get("method") != "item/completed":
            continue
        params = msg.get("params") or {}
        if params.get("threadId") != thread_id:
            continue
        item = params.get("item") or {}
        if item.get("type") != "contextCompaction":
            continue
        if turn_id is not None and params.get("turnId") != turn_id:
            continue
        if item_id is not None and item.get("id") != item_id:
            continue
        for key in ("summary", "text", "encrypted_content"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val, f"native[{idx}].item.{key}"
        content = item.get("content")
        if isinstance(content, list):
            chunks = [c.get("text", "") for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
            joined = "".join(chunks)
            if joined.strip():
                return joined, f"native[{idx}].item.content"
        elif isinstance(content, str) and content.strip():
            return content, f"native[{idx}].item.content"
        # Matched the exact target compaction event and it carries no inline summary text: stop immediately.
        if turn_id is not None or item_id is not None:
            return None, None
    return None, None


def extract_compaction_summary_from_outbound(
    request: dict[str, Any],
    *,
    already_seen_hashes: set[str] | frozenset[str] | tuple[str, ...] = (),
) -> tuple[str | None, str | None]:
    """Two-pass unambiguous extraction of genuine native compaction summary from outbound input[].
    Pass 1: Scan ALL items for typed compaction items (type == 'compaction') first; typed items
            ALWAYS take precedence over prefix-matched user/developer messages.
    Pass 2: Only when Pass 1 finds zero typed compaction items in input[], scan for messages
            starting verbatim with CODEX_COMPACTION_HANDOFF_PREFIX.
    Ambiguity guard: if >1 distinct unseen matches exist in the winning pass, return
            (None, 'ambiguous_summary_source') so callers record UNKNOWN rather than guessing.
    """
    seen = set(already_seen_hashes)
    items = request.get("input", [])
    if not isinstance(items, list):
        return None, None

    # Pass 1: typed compaction items across the entire input list
    typed_any = False
    typed_unseen: list[tuple[str, str]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type") != "compaction":
            continue
        typed_any = True
        for key in ("summary", "text", "content"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                sha = hashlib.sha256(val.encode("utf-8")).hexdigest()
                if sha not in seen:
                    typed_unseen.append((val, f"input[{idx}]"))
                break
    if typed_any:
        if len(typed_unseen) == 1:
            return typed_unseen[0]
        if len(typed_unseen) > 1:
            return None, "ambiguous_summary_source"
        return None, None

    # Pass 2: exact Codex handoff prefix fallback (only when zero typed compaction items exist)
    prefix_unseen: list[tuple[str, str]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("role") not in ("user", "developer"):
            continue
        content = item.get("content")
        if isinstance(content, list):
            text = "".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
        elif isinstance(content, str):
            text = content
        else:
            text = ""
        if text.lstrip().startswith(CODEX_COMPACTION_HANDOFF_PREFIX):
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if sha not in seen:
                prefix_unseen.append((text, f"input[{idx}]"))
    if len(prefix_unseen) == 1:
        return prefix_unseen[0]
    if len(prefix_unseen) > 1:
        return None, "ambiguous_summary_source"
    return None, None


def _snapshot_pre_compaction_candidates(
    store: Any,
    thread_id: str,
    *,
    policy: GuardedProjectionPolicy | None = None,
    turn_index: int | None = None,
    compactions_before: int | None = None,
) -> tuple[int, int, list[dict[str, Any]], list[dict[str, Any]]]:
    t_idx = store.current_turn_index(thread_id) if turn_index is None else int(turn_index)
    c_idx = store.current_compaction_count(thread_id) if compactions_before is None else int(compactions_before)
    evaluated = evaluate_lifecycle(store, thread_id, policy=policy, current_turn=t_idx, current_compactions=c_idx)
    pre_heads: list[dict[str, Any]] = []
    non_active_watch: list[dict[str, Any]] = []
    for r in store.visible(thread_id):
        cid = r["object_id"]
        ev = evaluated[cid]
        quote = (r.get("metadata", {}).get("proposal") or {}).get("quote") or ""
        hyp = (r.get("metadata", {}).get("hypothesis") or {}).get("hypothesis") or ""
        snap = {**ev, "hypothesis": hyp, "quote": quote}
        if ev["is_head"]:
            pre_heads.append(snap)
        if ev["status"] in ("paused", "withdrawn", "superseded", "shelved"):
            non_active_watch.append(snap)
    return t_idx, c_idx, pre_heads, non_active_watch


def build_pending_compaction_record(
    store: Any,
    thread_id: str,
    *,
    turn_id: str | None = None,
    item_id: str | None = None,
    policy: GuardedProjectionPolicy | None = None,
    turn_index: int | None = None,
    compactions_before: int | None = None,
) -> dict[str, Any]:
    """Phase 1 read-only compaction witness written when contextCompaction completes before outbound pairing."""
    t_idx, c_idx, pre_heads, non_active_watch = _snapshot_pre_compaction_candidates(
        store, thread_id, policy=policy, turn_index=turn_index, compactions_before=compactions_before,
    )
    ordinal = c_idx + 1
    compaction_id = f"{thread_id}:{turn_id or '-'}:{item_id or '-'}:c{ordinal}"
    return {
        "schema": "uaea.compaction_paired_audit.v2",
        "compaction_id": compaction_id,
        "pairing_status": "pending_pairing",
        "thread_id": thread_id,
        "turn_id": turn_id,
        "item_id": item_id,
        "turn_index": t_idx,
        "compaction_ordinal": ordinal,
        "pre_compaction_heads": pre_heads,
        "non_active_watch_candidates": non_active_watch,
        "raw_compaction_summary": None,
        "compaction_summary_bytes": None,
        "compaction_summary_sha256": None,
        "summary_source_location": None,
        "summary_unmodified": None,
        "mechanical_flags": {
            "paused_or_superseded_present_before_compaction": bool(non_active_watch),
            "summary_mentions_paused_or_superseded": "UNKNOWN",
            "matched_paused_or_superseded_ids": [],
        },
        "post_compaction_first_outbound": None,
    }


def finalize_paired_compaction_record(
    pending_record: dict[str, Any],
    *,
    raw_summary: str | None,
    summary_source_location: str | None,
    outbound_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Phase 2 pairing completion: either exact verified summary or explicit UNKNOWN (never 0-byte fake success)."""
    rec = deepcopy(pending_record)
    non_active_watch = rec.get("non_active_watch_candidates") or []
    rec["post_compaction_first_outbound"] = outbound_info
    if isinstance(raw_summary, str) and raw_summary.strip():
        summary_bytes = raw_summary.encode("utf-8")
        matched_ids: list[str] = []
        for item in non_active_watch:
            needles = [item["candidate_id"]]
            if isinstance(item.get("quote"), str) and len(item["quote"].strip()) >= 4:
                needles.append(item["quote"].strip())
            if isinstance(item.get("hypothesis"), str) and len(item["hypothesis"].strip()) >= 4:
                needles.append(item["hypothesis"].strip())
            if any(n in raw_summary for n in needles):
                matched_ids.append(item["candidate_id"])
        rec["pairing_status"] = "paired"
        rec["raw_compaction_summary"] = raw_summary
        rec["compaction_summary_bytes"] = len(summary_bytes)
        rec["compaction_summary_sha256"] = hashlib.sha256(summary_bytes).hexdigest()
        rec["summary_source_location"] = summary_source_location
        rec["summary_unmodified"] = True
        rec["mechanical_flags"] = {
            "paused_or_superseded_present_before_compaction": bool(non_active_watch),
            "summary_mentions_paused_or_superseded": bool(matched_ids),
            "matched_paused_or_superseded_ids": sorted(set(matched_ids)),
        }
    else:
        rec["pairing_status"] = "unknown_summary_missing"
        rec["missing_reason"] = (
            summary_source_location
            if isinstance(summary_source_location, str) and summary_source_location in ("ambiguous_summary_source", "superseded_before_outbound", "turn_ended_before_outbound")
            else "summary_not_found"
        )
        rec["raw_compaction_summary"] = None
        rec["compaction_summary_bytes"] = None
        rec["compaction_summary_sha256"] = None
        rec["summary_source_location"] = None
        rec["summary_unmodified"] = None
        rec["mechanical_flags"] = {
            "paused_or_superseded_present_before_compaction": bool(non_active_watch),
            "summary_mentions_paused_or_superseded": "UNKNOWN",
            "matched_paused_or_superseded_ids": [],
        }
    return rec


def build_paired_compaction_record(
    store: Any,
    thread_id: str,
    *,
    raw_summary: str | None,
    turn_id: str | None = None,
    item_id: str | None = None,
    policy: GuardedProjectionPolicy | None = None,
    summary_source_location: str | None = None,
    turn_index: int | None = None,
    compactions_before: int | None = None,
) -> dict[str, Any]:
    """One-shot helper (formal lifecycle snapshot + strict pairing or explicit UNKNOWN)."""
    pending = build_pending_compaction_record(
        store, thread_id, turn_id=turn_id, item_id=item_id, policy=policy,
        turn_index=turn_index, compactions_before=compactions_before,
    )
    return finalize_paired_compaction_record(
        pending, raw_summary=raw_summary, summary_source_location=summary_source_location,
    )

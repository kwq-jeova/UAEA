"""UAEA v3 production runtime projection, CF3 Tier-0 admission, and commit-fenced dispatch helpers.

Keeps surgical runtime edits in `harness/responses_bridge.py`, `scripts/research/daily/study.py`,
and `scripts/research/daily/pilot.py` minimal while enforcing every Rev 3-v2/v3/v4 invariant:
- Exact P1-1 per-request `cf3_recovery_obj_ids` baseline identity assertion against locked
  `daily_cf3_projection.py` (NEVER substituting `host_owned_item_indices`).
- Post-CF3 Slow Spine `<uaea.goal_projection>` + Tier 0 `<uaea.goal_working_memory>` admission
  with split `working_memory_eligible` / `working_memory_effective_wire_arm` telemetry.
- Non-circular pre-trim H8 verification (`verify_outbound_projection_h8`) aborting send on failure.
- Lock-fenced dispatch (`P0-3` / `P0-3a` / `RC-V3-4`): single canonical `forwarded_bytes`,
  pre-send `fsync` of `projection-proof-{attempt}.json` & `actual-projected-request-{attempt}.json`,
  and release of `<profile>/commit.lock` in `finally:` strictly BEFORE `connection.getresponse()`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .auth_commit import (
    AuthCommitError,
    HostAuthRegistry,
    ProfileCommitCoordinator,
    acquire_commit_locks,
)
from .projection_v3 import (
    DEFAULT_MAX_HOST_RECOVERY_BYTES,
    GOAL_PROJECTION_TAG,
    GOAL_WORKING_MEMORY_TAG,
    AuthoritativeCommittedView,
    OutboundH8Result,
    ProjectionError,
    WorkingMemoryBuildResult,
    _extract_message_text,
    _is_canonical_single_part_host_envelope,
    authoritative_committed_view,
    build_and_admit_working_memory_tier0,
    build_goal_projection_envelope_item,
    measure_working_memory_wire_delta,
    parse_host_envelope_item,
    reverify_under_commit_lock_p03a,
    verify_outbound_projection_h8,
)
from .protocol import PROTOCOL_VERSION


class V3DispatchBlockedError(ValueError):
    """Fail-closed outbound dispatch block (H8 violation, retry exhaustion, or UNKNOWN state)."""

    uaea_v3_dispatch_blocked = True

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def fsync_atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomic POSIX write + fsync(file) + os.replace + fsync(dir)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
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
    dfd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def fsync_atomic_write_json(path: Path, obj: Any) -> None:
    raw = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fsync_atomic_write_bytes(path, raw)


def identify_cf3_recovery_obj_ids(
    items: Sequence[Mapping[str, Any]],
    *,
    cf3_meta: Mapping[str, Any],
    pre_cf3_obj_ids: set[int],
    host_injected_external_obj_ids: set[int],
    cf3_module: Any,
) -> set[int]:
    """Identify the exact object-id set that locked daily_cf3_projection counted in final_host_recovery_bytes.

    In daily_cf3_projection.py:
      host_owned_item_indices = {idx | id(it) in host_obj_ids or it.role == 'developer'}
    Therefore:
    - Every non-developer item in host_owned_item_indices is in host_obj_ids (exact bijection, surviving
      daily_cf3_projection's internal deepcopy of base_items).
    - Every developer item in host_obj_ids is strictly <uaea.host_mutable_contract> or a static_head_key
      (explicitly excluding developer <skills_instructions>, <permissions instructions>, and system prompts).
    NEVER substitutes `cf3_meta["host_owned_item_indices"]`, and asserts exact byte-for-byte equality
    with `cf3_meta["final_host_recovery_bytes"]` (P1-1).
    """
    static_keys = set(cf3_meta.get("static_head_keys") or ())
    goal_indices = set(cf3_meta.get("goal_projection_item_indices") or ())
    host_owned = set(cf3_meta.get("host_owned_item_indices") or ())
    out: set[int] = set()
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        oid = id(it)
        if idx in goal_indices:
            out.add(oid)
            continue
        if idx not in host_owned:
            continue
        role = it.get("role")
        if role != "developer":
            out.add(oid)
        else:
            tag = cf3_module._item_tag(it)
            if tag == cf3_module.HOST_MUTABLE_CONTRACT_KEY or tag in static_keys:
                out.add(oid)

    measured = cf3_module.measure_host_recovery_wire_bytes(list(items), host_item_obj_ids=out)
    expected = int(cf3_meta.get("final_host_recovery_bytes", 0))
    if measured != expected:
        raise ProjectionError(
            "CF3_BASELINE_IDENTITY_MISMATCH",
            f"measure_host_recovery_wire_bytes(cf3_recovery_obj_ids)={measured} != cf3_meta['final_host_recovery_bytes']={expected}",
        )
    return out


def _insert_into_trailing_user_host_cluster(
    items: list[dict[str, Any]],
    new_item: dict[str, Any],
    *,
    host_external_obj_ids: set[int],
    cf3_module: Any,
    native_index: Any = None,
) -> list[dict[str, Any]]:
    """Insert a role='user' Host envelope into CF3's trailing user Host cluster (never in developer)."""
    out = list(items)

    def _is_suffix(it: dict[str, Any]) -> bool:
        if not cf3_module._is_trailing_host_user_item(it):
            return False
        if cf3_module._item_text(it).strip().startswith(cf3_module._HOST_RULE_PREFIX):
            return not cf3_module._is_user_provenance_item(it, native_index)
        return id(it) in host_external_obj_ids

    suffix_start = len(out)
    while suffix_start > 0 and _is_suffix(out[suffix_start - 1]):
        suffix_start -= 1
    if suffix_start < len(out):
        return out[:suffix_start] + [new_item] + out[suffix_start:]
    if out and isinstance(out[-1], dict) and out[-1].get("type", "message") == "message" and out[-1].get("role") == "user":
        return out[:-1] + [new_item, out[-1]]
    return out + [new_item]


def _drop_priority_slow(o: Mapping[str, Any]) -> tuple[int, int, int, str]:
    is_cross = 1 if o.get("state") == "AUTHORIZED_CROSS_SESSION" else 0
    is_shelf = 1 if o.get("object_type") == "shelf" else 0
    is_open = 1 if o.get("lifecycle_horizon") == "open" else 0
    return (is_cross, is_shelf, is_open, str(o.get("created_commit_seq", 0)).zfill(12) + ":" + str(o["object_id"]))


def _render_v3_slow_spine_item_for_subset(
    items_subset: Sequence[Mapping[str, Any]],
    *,
    commit_seq: int,
    cf3_module: Any,
) -> tuple[dict[str, Any], int]:
    payload = {
        "schema": "uaea.goal_projection.v3",
        "protocol_version": PROTOCOL_VERSION,
        "active_goal_id": "",
        "adoption_eligible": False,
        "commit_seq": commit_seq,
        "items": [
            {
                "object_type": o["object_type"],
                "object_id": o["object_id"],
                "version_sha256": o["version_sha256"],
                "content_sha256": o["content_sha256"],
                "scope": o["propagation_scope"],
                "text": o["text"],
            }
            for o in items_subset
        ],
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return cf3_module._render_host_block_item(GOAL_PROJECTION_TAG, body, role="user"), len(body.encode("utf-8"))


def project_v3_request_pure(
    *,
    base_request: Mapping[str, Any],
    base_host_ext_indices: set[int],
    surviving_host_blocks: Mapping[str, Any],
    recovery_omitted_keys: set[str],
    session_skill_root: Path | None,
    active_skills_sources: Path | None,
    native_index: Any,
    coordinator: ProfileCommitCoordinator,
    auth_registry: HostAuthRegistry | None,
    working_memory_mode_override: str | None,
    now_utc: str,
    goal_sidecar_enabled: bool,
    goal_policy_mode: str,
    goal_lock_mode: str | None,
    is_compact: bool,
    turn_suppressions: Sequence[str],
    max_recovery_bytes: int,
    cf3_module: Any,
    cf3_enabled: bool = True,
    host_current_thread_id: str | None = None,
    request_thread_id: str | None = None,
    current_turn_id: str | None = None,
    precomputed_cf3: tuple[Mapping[str, Any], Mapping[str, Any], set[int]] | None = None,
) -> dict[str, Any]:
    """Pure side-effect-free in-memory v3 projection pass (safe for P0-3 retries).

    Performs ZERO disk writes, ZERO attempt counter increments, ZERO budget mutations.
    """
    if host_current_thread_id is not None and host_current_thread_id != coordinator.thread_id:
        raise V3DispatchBlockedError(
            "THREAD_ID_MISMATCH",
            f"Host runtime thread_id {host_current_thread_id!r} != coordinator thread_id {coordinator.thread_id!r}",
        )
    if request_thread_id is not None and request_thread_id != "" and request_thread_id != coordinator.thread_id:
        raise V3DispatchBlockedError(
            "THREAD_ID_MISMATCH",
            f"HTTP request thread-id {request_thread_id!r} != coordinator thread_id {coordinator.thread_id!r}",
        )
    q_try = copy.deepcopy(dict(base_request))
    input_list = q_try.get("input", [])
    retry_host_ext_indices = {i for i in base_host_ext_indices if 0 <= i < len(input_list)}
    retry_host_ext_obj_ids = {id(input_list[i]) for i in retry_host_ext_indices}

    source_reg = auth_registry.source_registry if auth_registry is not None else None
    view = authoritative_committed_view(
        coordinator.profile_dir,
        coordinator.thread_id,
        now_utc=now_utc,
        source_registry=source_reg,
        auth_registry=auth_registry,
        working_memory_mode_override=working_memory_mode_override,
        current_turn_id=current_turn_id,
    )

    is_m5_b_off = coordinator.m5_arm == "B_OFF" or view.raw_tip.get("m5_arm") == "B_OFF"
    policy_allows = (
        (not is_compact)
        and (not is_m5_b_off)
        and bool(goal_sidecar_enabled)
        and goal_policy_mode == "guarded_projection"
        and goal_lock_mode != "shadow_capture"
        and len(turn_suppressions) == 0
    )
    effective_arm_v3 = (
        "off"
        if is_m5_b_off
        else (
            "on"
            if policy_allows
            else ("shadow" if (goal_policy_mode == "shadow_capture" or goal_lock_mode == "shadow_capture") else "off")
        )
    )

    if is_compact or not cf3_enabled:
        cf3_meta: dict[str, Any] = {
            "schema": "uaea.cf3_projection.v1",
            "applied": False,
            "reason": "compact_request" if is_compact else "disabled",
            "final_host_recovery_bytes": 0,
            "budget_trimmed_keys": [],
            "host_owned_item_indices": [],
            "goal_projection_item_indices": [],
        }
        cf3_meta_eff = dict(cf3_meta)
        cf3_recovery_obj_ids: set[int] = set()
        slow_projected_ids: list[str] = []
        slow_projected_items: list[dict[str, Any]] = []
        slow_omitted_ids: list[str] = [o["object_id"] for o in view.all_confirmed_items()] + [o["object_id"] for o in view.omitted_confirmed]
        slow_omitted_details: list[dict[str, Any]] = list(view.omitted_confirmed) + [
            {"object_id": o["object_id"], "reason": "compact_or_cf3_disabled"} for o in view.all_confirmed_items()
        ]
        wm_res = WorkingMemoryBuildResult(
            emitted=False,
            item=None,
            body_json=None,
            body_bytes=0,
            wire_delta_bytes=0,
            total_host_recovery_bytes=0,
            selected_object_ids=(),
            dropped_object_ids=(),
            working_memory_eligible=False,
            working_memory_effective_wire_arm="off",
            omitted_reason="compact_or_cf3_disabled",
        )
        projected_working_items: list[dict[str, Any]] = []
    else:
        # Step 1 & 2: Reuse once-per-HTTP-attempt precomputed CF3 projection (zero skill-whitelist
        # disk writes during retries!) OR run unmodified daily_cf3_projection.project_request_cf3 directly.
        if precomputed_cf3 is not None:
            pre_q, pre_meta, pre_rec_indices = precomputed_cf3
            q_try = copy.deepcopy(dict(pre_q))
            cf3_meta = copy.deepcopy(dict(pre_meta))
            q_items = q_try.get("input", [])
            cf3_recovery_obj_ids = {id(q_items[i]) for i in pre_rec_indices if 0 <= i < len(q_items)}
            measured_pre = cf3_module.measure_host_recovery_wire_bytes(list(q_items), host_item_obj_ids=cf3_recovery_obj_ids)
            expected_pre = int(cf3_meta.get("final_host_recovery_bytes", 0))
            if measured_pre != expected_pre:
                raise ProjectionError(
                    "CF3_BASELINE_IDENTITY_MISMATCH",
                    f"Precomputed CF3 baseline {measured_pre} != cf3_meta['final_host_recovery_bytes']={expected_pre}",
                )
        else:
            pre_cf3_obj_ids = {id(it) for it in q_try.get("input", [])}
            q_try, cf3_meta = cf3_module.project_request_cf3(
                q_try,
                host_blocks=surviving_host_blocks,
                session_skill_root=session_skill_root,
                active_skills_sources=active_skills_sources,
                native_index=native_index,
                already_omitted_keys=recovery_omitted_keys,
                host_byte_limit=max_recovery_bytes,
                host_injected_external_indices=retry_host_ext_indices,
                goal_projection_payload=None,
            )
            cf3_recovery_obj_ids = identify_cf3_recovery_obj_ids(
                q_try.get("input", []),
                cf3_meta=cf3_meta,
                pre_cf3_obj_ids=pre_cf3_obj_ids,
                host_injected_external_obj_ids=retry_host_ext_obj_ids,
                cf3_module=cf3_module,
            )
        cf3_meta_eff = copy.deepcopy(cf3_meta)
        cf3_meta_eff["pre_slow_spine_host_recovery_bytes"] = int(cf3_meta["final_host_recovery_bytes"])

        # Step 3: Build & admit Slow Spine <uaea.goal_projection> (v3) within <= 1,600 B and <= max_recovery_bytes.
        slow_projected_ids = []
        slow_projected_items = []
        slow_omitted_details = list(view.omitted_confirmed)
        slow_omitted_ids = [o["object_id"] for o in view.omitted_confirmed]

        if policy_allows:
            slow_item, slow_meta = build_goal_projection_envelope_item(view)
            slow_omitted_details = list(slow_meta.get("omitted_details") or view.omitted_confirmed)
            slow_omitted_ids = list(slow_meta.get("omitted_ids") or [o["object_id"] for o in view.omitted_confirmed])
            # P0-W2-2: Propagate 1,600 B Slow-Spine trims into cf3_meta_eff["budget_trimmed_keys"]
            # so Tier 0 <uaea.goal_working_memory> drops (0 B) strictly BEFORE any confirmed Goal trim!
            for _om in slow_omitted_details:
                if isinstance(_om, Mapping) and _om.get("reason") == "goal_projection_budget_trimmed":
                    cf3_meta_eff.setdefault("budget_trimmed_keys", []).append(
                        f"uaea.goal_projection:{_om.get('object_id')}"
                    )
            active_subset = [o for o in view.all_confirmed_items() if o["object_id"] in set(slow_meta.get("projected_ids") or ())]
            chosen_slow_item: dict[str, Any] | None = slow_item
            chosen_slow_body_bytes = int(slow_meta.get("body_bytes") or 0)

            while chosen_slow_item is not None and active_subset:
                cand_input = _insert_into_trailing_user_host_cluster(
                    q_try.get("input", []),
                    chosen_slow_item,
                    host_external_obj_ids=retry_host_ext_obj_ids,
                    cf3_module=cf3_module,
                    native_index=native_index,
                )
                with_slow_bytes = cf3_module.measure_host_recovery_wire_bytes(
                    cand_input,
                    host_item_obj_ids=cf3_recovery_obj_ids | {id(chosen_slow_item)},
                )
                if with_slow_bytes <= max_recovery_bytes:
                    q_try["input"] = cand_input
                    cf3_recovery_obj_ids = cf3_recovery_obj_ids | {id(chosen_slow_item)}
                    cf3_meta_eff["final_host_recovery_bytes"] = with_slow_bytes
                    cf3_meta_eff["goal_projection_block_count"] = 1
                    cf3_meta_eff["goal_projection_included"] = True
                    cf3_meta_eff["goal_projection_bytes"] = chosen_slow_body_bytes
                    parsed_slow = parse_host_envelope_item(chosen_slow_item, GOAL_PROJECTION_TAG)
                    slow_projected_items = list(parsed_slow["items"])
                    slow_projected_ids = [str(it["object_id"]) for it in slow_projected_items]
                    break
                # Drop lowest-priority whole confirmed item due to host recovery budget
                victim = min(active_subset, key=_drop_priority_slow)
                active_subset.remove(victim)
                slow_omitted_ids.append(victim["object_id"])
                slow_omitted_details.append({"object_id": victim["object_id"], "reason": "cf3_host_recovery_budget"})
                cf3_meta_eff.setdefault("budget_trimmed_keys", []).append(f"uaea.goal_projection:{victim['object_id']}")
                if active_subset:
                    chosen_slow_item, chosen_slow_body_bytes = _render_v3_slow_spine_item_for_subset(
                        active_subset, commit_seq=view.commit_seq, cf3_module=cf3_module
                    )
                else:
                    chosen_slow_item = None
        else:
            for o in view.all_confirmed_items():
                slow_omitted_ids.append(o["object_id"])
                slow_omitted_details.append({"object_id": o["object_id"], "reason": f"policy_arm_{effective_arm_v3}"})

        # Step 4: Post-CF3 Tier 0 <uaea.goal_working_memory> admission (P0-2, P1-1, P0-REM-3).
        q_try, wm_res = build_and_admit_working_memory_tier0(
            q_try=q_try,
            cf3_meta=cf3_meta_eff,
            cf3_recovery_obj_ids=cf3_recovery_obj_ids,
            view=view,
            goal_sidecar_enabled=(goal_sidecar_enabled and not is_m5_b_off),
            goal_policy_mode=goal_policy_mode,
            goal_lock_mode=goal_lock_mode or "guarded_projection",
            is_compact=is_compact,
            turn_suppressions=turn_suppressions,
            max_recovery_bytes=max_recovery_bytes,
        )
        projected_working_items = []
        if wm_res.emitted and wm_res.item is not None:
            parsed_wm = parse_host_envelope_item(wm_res.item, GOAL_WORKING_MEMORY_TAG)
            projected_working_items = list(parsed_wm["items"])

    # Step 5: Non-circular pre-trim H8 outbound verifier (abort send on failure!).
    h8: OutboundH8Result = verify_outbound_projection_h8(
        final_request=q_try,
        view=view,
        effective_arm=effective_arm_v3,
        expected_omitted_confirmed_ids=slow_omitted_ids if effective_arm_v3 == "on" else (),
    )
    if not h8.passed:
        raise V3DispatchBlockedError(
            h8.error_code or "H8_OUTBOUND_PROOF_FAILED",
            h8.error_message or "H8 outbound projection verification failed",
        )

    return {
        "q": q_try,
        "view": view,
        "cf3_meta": cf3_meta,
        "cf3_meta_eff": cf3_meta_eff,
        "effective_arm_v3": effective_arm_v3,
        "slow_projected_ids": slow_projected_ids,
        "slow_projected_items": slow_projected_items,
        "slow_omitted_ids": slow_omitted_ids,
        "slow_omitted_details": slow_omitted_details,
        "wm_res": wm_res,
        "projected_working_items": projected_working_items,
        "h8": h8,
    }


def _measure_wire_host_recovery_bytes(
    canonical_wire_obj: Mapping[str, Any],
    *,
    cf3_module: Any = None,
    native_index: Any = None,
) -> int:
    """Re-measure exact CF3 Host recovery wire bytes directly from parsed immutable forwarded_bytes (P0-R2-REM-2)."""
    items = canonical_wire_obj.get("input")
    if not isinstance(items, list):
        return 0
    mod = cf3_module
    if mod is None:
        from research.daily import daily_cf3_projection as mod  # type: ignore[no-redef]
    host_items: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type", "message") != "message":
            continue
        role = item.get("role")
        tag = mod._item_tag(item)
        if not tag:
            continue
        if role == "developer" and (tag == mod.HOST_MUTABLE_CONTRACT_KEY or tag.startswith("uaea.")):
            if not mod._is_user_provenance_item(item, native_index):
                host_items.append(item)
        elif role == "user" and (
            tag in mod.MUTABLE_HOST_KEY_SET
            or tag == GOAL_PROJECTION_TAG
            or tag == GOAL_WORKING_MEMORY_TAG
            or tag.startswith("uaea.")
            or tag.startswith("external_uaea.")
        ):
            if not mod._is_user_provenance_item(item, native_index):
                host_items.append(item)
    if not host_items:
        return 0
    return len(json.dumps(host_items, ensure_ascii=False).encode("utf-8"))


def dispatch_v3_with_commit_fence(
    *,
    coordinator: ProfileCommitCoordinator,
    auth_registry: HostAuthRegistry | None,
    out_dir: Path,
    attempt: int,
    build_candidate_fn: Callable[[int, str], dict[str, Any]],
    build_proof_extra_fn: Callable[[dict[str, Any]], dict[str, Any]] | None,
    on_winning_commit_fn: Callable[[dict[str, Any], dict[str, Any], bytes], None] | None,
    record_fn: Callable[[], int],
    audit_request_fn: Callable[[bytes, int, dict[str, Any]], str | None],
    send_request_fn: Callable[[bytes], None],
    now_utc_fn: Callable[[], str] | None = None,
    live_working_memory_mode_fn: Callable[[], str] | None = None,
    before_commit_lock_hook: Callable[[int, dict[str, Any]], None] | None = None,
    max_recovery_bytes: int = DEFAULT_MAX_HOST_RECOVERY_BYTES,
    max_commit_retries: int = 2,
    max_lease_or_mode_retries: int = 1,
    host_current_thread_id: str | None = None,
    request_thread_id: str | None = None,
    current_turn_id: str | None = None,
    cf3_module: Any = None,
    native_index: Any = None,
) -> tuple[str | None, dict[str, Any]]:
    """Execute P0-3 / P0-3a / RC-V3-4 lock-fenced dispatch loop.

    Lock discipline:
    - Lock-free pure projection retry loop (<= 2 commit_seq retries, <= 1 lease/mode retry).
    - Single `<profile>/commit.lock` critical section covering:
      on-disk P0-3a dual-channel re-verify -> single canonical forwarded_bytes ->
      mint outbound_dispatch_id -> fsync PREPARED projection-proof-{attempt}.json &
      actual-projected-request-{attempt}.json -> winning side-effect hooks ->
      owner._record -> owner.audit.request -> connection.request(body=forwarded_bytes).
    - Releases `<profile>/commit.lock` in `finally:` IMMEDIATELY before returning (before getresponse()).
    """
    commit_retries = 0
    lease_or_mode_retries = 0
    retry_idx = 0

    while True:
        try:
            prep_now = now_utc_fn() if now_utc_fn is not None else _utc_now_iso()
            cand = build_candidate_fn(retry_idx, prep_now)
            # Snapshot pre-hook expectations BEFORE before_commit_lock_hook so post-prep mutation cannot spoof them!
            pre_hook_total_host_recovery_bytes = int(cand["wm_res"].total_host_recovery_bytes)
            pre_hook_cf3_applied = bool(cand["cf3_meta_eff"].get("applied"))
            pre_hook_slow_ids = list(cand["slow_projected_ids"])
            pre_hook_wm_ids = list(cand["wm_res"].selected_object_ids)
            if before_commit_lock_hook is not None:
                before_commit_lock_hook(retry_idx, cand)

            view: AuthoritativeCommittedView = cand["view"]
            wm_res: WorkingMemoryBuildResult = cand["wm_res"]
            cf3_meta_eff: dict[str, Any] = cand["cf3_meta_eff"]

            with acquire_commit_locks(control_root=None, profile_dir=coordinator.profile_dir, need_control_lock=False):
                dispatch_now = now_utc_fn() if now_utc_fn is not None else _utc_now_iso()
                reverify = reverify_under_commit_lock_p03a(
                    coordinator=coordinator,
                    proj_commit_seq=view.commit_seq,
                    proj_tip_sha256=view.tip_sha256,
                    projected_slow_items=cand["slow_projected_items"],
                    projected_working_items=cand["projected_working_items"],
                    prepared_working_memory_mode=view.working_memory_mode,
                    working_memory_body_bytes=wm_res.body_bytes,
                    working_memory_wire_delta_bytes=wm_res.wire_delta_bytes,
                    total_host_recovery_bytes=wm_res.total_host_recovery_bytes,
                    cf3_budget_trimmed_keys=cf3_meta_eff.get("budget_trimmed_keys") or (),
                    dispatch_now_utc=dispatch_now,
                    live_working_memory_mode_fn=live_working_memory_mode_fn,
                    auth_registry=auth_registry,
                    max_recovery_bytes=max_recovery_bytes,
                    host_current_thread_id=host_current_thread_id,
                    request_thread_id=request_thread_id,
                    current_turn_id=current_turn_id,
                    _already_locked=True,
                )

                if reverify.action == "REPROJECT_COMMIT_ADVANCED":
                    commit_retries += 1
                    retry_idx += 1
                    if commit_retries > max_commit_retries:
                        raise V3DispatchBlockedError(
                            "DISPATCH_REPROJECTION_RETRY_EXHAUSTED",
                            f"Exceeded {max_commit_retries} commit_seq re-projection retries ({reverify.detail})",
                        )
                    continue

                if reverify.action in ("REPROJECT_LEASE_EXPIRED", "REPROJECT_MODE_CHANGED"):
                    lease_or_mode_retries += 1
                    retry_idx += 1
                    if lease_or_mode_retries > max_lease_or_mode_retries:
                        raise V3DispatchBlockedError(
                            "DISPATCH_REPROJECTION_RETRY_EXHAUSTED",
                            f"Exceeded {max_lease_or_mode_retries} lease/mode re-projection retries ({reverify.detail})",
                        )
                    continue

                if reverify.action != "DISPATCH_OK":
                    raise V3DispatchBlockedError("H8_OUTBOUND_PROOF_FAILED", f"Unexpected lock reverify action: {reverify.action!r}")

                # P0-R2-2: Single immutable serialization INSIDE <profile>/commit.lock (AFTER before_commit_lock_hook
                # and reverify_under_commit_lock_p03a), followed by direct H8 verification & proof measurement over
                # that EXACT immutable byte object (ZERO mutable gap between H8 verification and wire transmission!).
                forwarded_bytes = json.dumps(cand["q"], ensure_ascii=False).encode("utf-8")
                forwarded_sha = _sha256_hex(forwarded_bytes)
                try:
                    canonical_wire_obj = json.loads(forwarded_bytes.decode("utf-8", errors="strict"))
                except (UnicodeDecodeError, ValueError) as parse_exc:
                    raise V3DispatchBlockedError(
                        "H8_OUTBOUND_PROOF_FAILED",
                        f"Final forwarded_bytes failed strict UTF-8/JSON re-parse: {parse_exc}",
                    ) from parse_exc

                final_h8: OutboundH8Result = verify_outbound_projection_h8(
                    final_request=canonical_wire_obj,
                    view=view,
                    effective_arm=cand["effective_arm_v3"],
                    expected_omitted_confirmed_ids=(
                        cand["slow_omitted_ids"] if cand["effective_arm_v3"] == "on" else ()
                    ),
                )
                if not final_h8.passed:
                    raise V3DispatchBlockedError(
                        final_h8.error_code or "H8_OUTBOUND_PROOF_FAILED",
                        final_h8.error_message or "Final locked H8 verification failed on forwarded_bytes",
                    )

                # Measure exact envelope byte sizes directly from canonical_wire_obj (derived from forwarded_bytes)
                wire_slow_body_bytes = 0
                wire_slow_block_count = 0
                wire_wm_body_bytes = 0
                wire_wm_delta_bytes = 0
                for _wmsg in canonical_wire_obj.get("input", []):
                    if not isinstance(_wmsg, Mapping) or _wmsg.get("role") != "user":
                        continue
                    if _is_canonical_single_part_host_envelope(_wmsg, GOAL_PROJECTION_TAG):
                        _raw_s = _extract_message_text(_wmsg)
                        _sp = f"<{GOAL_PROJECTION_TAG}>\n"
                        _ss = f"\n</{GOAL_PROJECTION_TAG}>"
                        wire_slow_body_bytes = len(_raw_s[len(_sp) : len(_raw_s) - len(_ss)].encode("utf-8"))
                        wire_slow_block_count += 1
                    elif _is_canonical_single_part_host_envelope(_wmsg, GOAL_WORKING_MEMORY_TAG):
                        _raw_w = _extract_message_text(_wmsg)
                        _wp = f"<{GOAL_WORKING_MEMORY_TAG}>\n"
                        _ws = f"\n</{GOAL_WORKING_MEMORY_TAG}>"
                        wire_wm_body_bytes = len(_raw_w[len(_wp) : len(_raw_w) - len(_ws)].encode("utf-8"))
                        wire_wm_delta_bytes = measure_working_memory_wire_delta(_wmsg)

                wire_slow_ids = list(final_h8.projected_slow_ids)
                wire_wm_ids = list(final_h8.projected_working_ids)
                if wire_slow_ids != pre_hook_slow_ids or wire_wm_ids != pre_hook_wm_ids:
                    raise V3DispatchBlockedError(
                        "H8_OUTBOUND_PROOF_FAILED",
                        "Post-prep mutation changed projected slow/working IDs relative to P0-3a lock-verified items",
                    )

                # P0-R2-REM-2: Re-measure exact wire CF3 Host recovery bytes directly from parsed canonical_wire_obj!
                wire_total_host_recovery_bytes = (
                    _measure_wire_host_recovery_bytes(
                        canonical_wire_obj, cf3_module=cf3_module, native_index=native_index
                    )
                    if pre_hook_cf3_applied or wire_wm_ids or wire_slow_ids
                    else 0
                )
                if pre_hook_cf3_applied and wire_total_host_recovery_bytes != pre_hook_total_host_recovery_bytes:
                    raise V3DispatchBlockedError(
                        "H8_OUTBOUND_PROOF_FAILED",
                        f"Post-prep Host recovery wire bytes drifted: wire={wire_total_host_recovery_bytes}B != verified={pre_hook_total_host_recovery_bytes}B",
                    )
                if (wire_wm_ids or pre_hook_cf3_applied) and wire_total_host_recovery_bytes > max_recovery_bytes:
                    raise V3DispatchBlockedError(
                        "H8_OUTBOUND_PROOF_FAILED",
                        f"Final wire Host recovery bytes {wire_total_host_recovery_bytes}B exceeds max_recovery_bytes {max_recovery_bytes}B",
                    )

                outbound_dispatch_id = f"disp_{uuid.uuid4().hex}"
                prep_slow_arm = "on" if wire_slow_ids else "off"
                prep_wm_arm = "on" if wire_wm_ids else "off"

                proof: dict[str, Any] = {
                    "schema": "uaea.goal_v3_projection_proof.v3",
                    "protocol_version": PROTOCOL_VERSION,
                    "thread_id": coordinator.thread_id,
                    "current_turn_id": current_turn_id,
                    "attempt": int(attempt),
                    "stage": "final_outbound",
                    "dispatch_status": "PREPARED",
                    "wire_write_state": "not_sent",
                    "response_received": False,
                    "complete_delivery": False,
                    "coordinator_status": coordinator.status,
                    "outbound_dispatch_id": outbound_dispatch_id,
                    "linearized_commit_seq": int(reverify.linearized_commit_seq),
                    "committed_tip_sha256": str(reverify.committed_tip_sha256),
                    "reprojection_retry_count": int(commit_retries + lease_or_mode_retries),
                    "commit_seq_retries": int(commit_retries),
                    "lease_or_mode_retries": int(lease_or_mode_retries),
                    "body_sha256": forwarded_sha,
                    "final_outbound_sha256": forwarded_sha,
                    "prepared_slow_wire_arm": prep_slow_arm,
                    "prepared_effective_wire_arm": prep_slow_arm,
                    "effective_wire_arm": prep_slow_arm,
                    "actual_slow_wire_arm": None,
                    "actual_effective_wire_arm": None,
                    "goal_projection_block_count": int(wire_slow_block_count),
                    "projected_goal_bytes": int(wire_slow_body_bytes),
                    "projected_slow_ids": wire_slow_ids,
                    "omitted_confirmed_ids": list(cand["slow_omitted_ids"]),
                    "omitted_confirmed_details": list(cand["slow_omitted_details"]),
                    "working_memory_mode": view.working_memory_mode,
                    "working_memory_eligible": bool(wm_res.working_memory_eligible),
                    "prepared_working_memory_wire_arm": prep_wm_arm,
                    "working_memory_effective_wire_arm": prep_wm_arm,
                    "actual_working_memory_wire_arm": None,
                    "transport_failed_after_prepared": False,
                    "working_memory_selected_ids": wire_wm_ids,
                    "working_memory_dropped_ids": list(wm_res.dropped_object_ids),
                    "working_memory_body_bytes": int(wire_wm_body_bytes),
                    "working_memory_wire_delta_bytes": int(wire_wm_delta_bytes),
                    "working_memory_omitted_reason": wm_res.omitted_reason,
                    "total_host_recovery_bytes": int(wire_total_host_recovery_bytes),
                    "cf3_baseline_host_recovery_bytes": int(cand["cf3_meta"].get("final_host_recovery_bytes", 0)),
                    "cf3_projection": cf3_meta_eff,
                    "h8_verified": bool(final_h8.passed),
                    "h8_projected_slow_ids": wire_slow_ids,
                    "h8_projected_working_ids": wire_wm_ids,
                    "valid": True,
                }
                if build_proof_extra_fn is not None:
                    extra_proof = build_proof_extra_fn(cand)
                    if isinstance(extra_proof, dict):
                        for k, v in extra_proof.items():
                            if k not in proof or proof[k] is None:
                                proof[k] = v

                # Durable pre-send fsync of BOTH projection-proof-{attempt}.json AND actual-projected-request-{attempt}.json!
                fsync_atomic_write_json(out_dir / f"projection-proof-{attempt}.json", proof)
                fsync_atomic_write_bytes(out_dir / f"actual-projected-request-{attempt}.json", forwarded_bytes)

                if on_winning_commit_fn is not None:
                    on_winning_commit_fn(cand, proof, forwarded_bytes)

                sequence = record_fn()
                audit_extra = {
                    "protocol_version": PROTOCOL_VERSION,
                    "outbound_dispatch_id": outbound_dispatch_id,
                    "linearized_commit_seq": int(reverify.linearized_commit_seq),
                    "committed_tip_sha256": str(reverify.committed_tip_sha256),
                    "reprojection_retry_count": int(commit_retries + lease_or_mode_retries),
                }
                audit_id = audit_request_fn(forwarded_bytes, sequence, audit_extra)

                dispatch_meta = {
                    "protocol_version": PROTOCOL_VERSION,
                    "thread_id": coordinator.thread_id,
                    "current_turn_id": proof.get("current_turn_id"),
                    "attempt": int(attempt),
                    "outbound_dispatch_id": outbound_dispatch_id,
                    "forwarded_bytes_sha256": forwarded_sha,
                    "linearized_commit_seq": int(reverify.linearized_commit_seq),
                    "committed_tip_sha256": str(reverify.committed_tip_sha256),
                    "reprojection_retry_count": int(commit_retries + lease_or_mode_retries),
                    "prepared_slow_wire_arm": prep_slow_arm,
                    "prepared_effective_wire_arm": prep_slow_arm,
                    "prepared_working_memory_wire_arm": prep_wm_arm,
                    "working_memory_mode": proof["working_memory_mode"],
                    "working_memory_eligible": proof["working_memory_eligible"],
                    "wire_write_state": "not_sent",
                    "proof_path": str(out_dir / f"projection-proof-{attempt}.json"),
                }

                # Send EXACT verified immutable forwarded_bytes BEFORE releasing <profile>/commit.lock!
                # P0-W2-1 & P1-R2-2: Preserve (audit_id, dispatch_meta, wire_write_state) on send error so
                # responses_bridge finally: deterministically records exact 4-stage delivery accounting!
                try:
                    send_request_fn(forwarded_bytes)
                except BaseException as send_exc:
                    exc_write_state = getattr(send_exc, "uaea_v3_wire_write_state", None)
                    if exc_write_state not in ("not_sent", "written", "unknown"):
                        exc_write_state = "not_sent" if isinstance(send_exc, ConnectionRefusedError) else "unknown"
                    dispatch_meta["wire_write_state"] = exc_write_state
                    try:
                        setattr(send_exc, "uaea_v3_audit_id", audit_id)
                        setattr(send_exc, "uaea_v3_dispatch_meta", dispatch_meta)
                        setattr(send_exc, "uaea_v3_wire_write_state", exc_write_state)
                    except Exception:
                        pass
                    raise

                dispatch_meta["wire_write_state"] = "written"
                return audit_id, dispatch_meta
        except AuthCommitError as exc:
            raise V3DispatchBlockedError(exc.code, exc.message) from exc
        except ProjectionError as exc:
            raise V3DispatchBlockedError(exc.code, exc.message) from exc

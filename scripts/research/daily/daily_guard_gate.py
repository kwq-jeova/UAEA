"""Official Daily Guard binding, thermal recovery, queue-empty verification, and Tri-ID SSE/cancel helpers.

Shared by pilot.py (normal & rehearsal entries) and acceptance verification suites.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

EXPECTED_CG_COMPILATION_CONFIG: Dict[str, Any] = {
    "mode": 0,
    "cudagraph_mode": "FULL_DECODE_ONLY",
    "cudagraph_capture_sizes": [1],
}
EXPECTED_CONTEXT_LEN = 65536
EXPECTED_FIXED_KV_BYTES = 1073741824
MAX_SUPPORTED_FIXED_KV_BYTES = 8 * (1 << 30)
MIN_FP32_SSM_FIXED_KV_BYTES = 2 * (1 << 30)
DEFAULT_MAMBA_SSM_CACHE_DTYPE = "bfloat16"
MAMBA_SSM_BLOCK_SIZES: Dict[str, int] = {
    "bfloat16": 2112,
    "float32": 4160,
}
RECOVERY_T_LIMIT_GT_C = 12.0
RECOVERY_CORE_LT_C = 80.0
MAX_THERMAL_AGE_S = 3.0
# v5 Warn-First + 60.0s Rolling-Window Accumulation Backstop (mirrors guard.ps1):
#   Class I instant hard limits (0s): Guard stop_reason, hw thermal slowdown, invalid/stale telemetry, run_id mismatch.
#   Single-point core >= 88C / T.Limit <= 0C, transient SW_THERMAL_SLOWDOWN (hw == 0), and positive-margin excursions
#   emit warnings only; Guard owns the exact trailing 60.0s (>= 30.0s) rolling-window stops
#   (GPU_T_LIMIT_LE_0C_ROLLING60_30S / GPU_CORE_TEMP_GE_88C_ROLLING60_30S / SW_THERMAL_SLOWDOWN_ROLLING60_30S).
THERMAL_POLICY_V4 = "warn_first_rolling60s_tl0_30s_core88_30s_v4"
THERMAL_POLICY_V5 = "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5"
DEFAULT_THERMAL_POLICY = THERMAL_POLICY_V5
ROLLING_WINDOW_S = 60.0
ROLLING_STOP_S = 30.0
WARN_CORE_GE_88C = 88.0
WARN_CORE_GE_85C = 85.0
WARN_T_LIMIT_LE_0C = 0.0
WARN_T_LIMIT_LE_5C = 5.0
WARN_T_LIMIT_LE_12C = 12.0


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def is_valid_server_resp_id(value: Any) -> bool:
    """True only for genuine server-issued Responses API IDs (e.g. resp_...), never bridge UUIDs."""
    return isinstance(value, str) and value.startswith("resp_") and len(value) > 5


def iter_response_lines_read1(
    resp: Any,
    *,
    abort_check_fn: Callable[[], bool] = lambda: False,
    read_size: int = 4096,
) -> Iterator[str]:
    buf = bytearray()
    use_read1 = hasattr(resp, "read1")
    while not abort_check_fn():
        chunk = resp.read1(read_size) if use_read1 else resp.read(read_size)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            yield raw_line.decode("utf-8", errors="replace")
    if buf and not abort_check_fn():
        raw_line = bytes(buf)
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        yield raw_line.decode("utf-8", errors="replace")


_TERMINAL_EVENT_TO_STATUS: Dict[str, str] = {
    "response.completed": "completed",
    "response.incomplete": "incomplete",
    "response.failed": "failed",
    "response.cancelled": "cancelled",
    "error": "failed",
}


def parse_sse_tri_id_stream(
    resp: Any,
    *,
    abort_check_fn: Callable[[], bool] = lambda: False,
) -> Dict[str, Any]:
    """Parse SSE stream via read1(), capturing real server_resp_id (resp_*) and detecting ID/terminal contradictions."""
    state: Dict[str, Any] = {
        "server_resp_id": None,
        "observed_response_ids": [],
        "response_id_conflict": False,
        "server_terminal_observed": False,
        "server_terminal_event": None,
        "server_terminal_status": None,
        "terminal_events": [],
        "terminal_contradiction": False,
        "terminal_contradiction_reasons": [],
        "incomplete_details": None,
        "usage": {},
    }
    data_lines: List[str] = []
    event_type: Optional[str] = None

    def _flush() -> None:
        nonlocal data_lines, event_type
        if not data_lines:
            event_type = None
            return
        raw = "\n".join(data_lines).strip()
        data_lines = []
        ev = event_type
        event_type = None
        if not raw or raw == "[DONE]":
            return
        try:
            obj = json.loads(raw)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        json_type = obj.get("type") if isinstance(obj.get("type"), str) else ""
        sse_ev = ev if isinstance(ev, str) else ""
        t = json_type or sse_ev
        resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else None
        cand_id = None
        if resp_obj and isinstance(resp_obj.get("id"), str):
            cand_id = resp_obj["id"]
        elif isinstance(obj.get("response_id"), str):
            cand_id = obj["response_id"]
        if isinstance(cand_id, str) and cand_id:
            if cand_id not in state["observed_response_ids"]:
                state["observed_response_ids"].append(cand_id)
            if is_valid_server_resp_id(cand_id):
                if state["server_resp_id"] is None:
                    state["server_resp_id"] = cand_id
                elif cand_id != state["server_resp_id"]:
                    state["response_id_conflict"] = True
            if len(state["observed_response_ids"]) > 1:
                state["response_id_conflict"] = True

        is_terminal = (t in _TERMINAL_EVENT_TO_STATUS) or (sse_ev in _TERMINAL_EVENT_TO_STATUS)
        if json_type and sse_ev and json_type != sse_ev and is_terminal:
            state["terminal_contradiction"] = True
            state["terminal_contradiction_reasons"].append(
                f"sse_event_type_mismatch:event={sse_ev},type={json_type}"
            )
        if is_terminal:
            ev_key = t if t in _TERMINAL_EVENT_TO_STATUS else sse_ev
            expected_status = _TERMINAL_EVENT_TO_STATUS[ev_key]
            inner_status = (
                resp_obj.get("status")
                if (resp_obj and isinstance(resp_obj.get("status"), str) and resp_obj.get("status"))
                else None
            )
            state["terminal_events"].append(
                {"event": ev_key, "inner_status": inner_status, "response_id": cand_id}
            )
            if len(state["terminal_events"]) > 1:
                state["terminal_contradiction"] = True
                state["terminal_contradiction_reasons"].append(
                    f"multiple_terminal_events:{[e['event'] for e in state['terminal_events']]}"
                )
            if inner_status is not None and inner_status != expected_status:
                state["terminal_contradiction"] = True
                state["terminal_contradiction_reasons"].append(
                    f"terminal_event_status_contradiction:event={ev_key},inner_status={inner_status}"
                )
            state["server_terminal_observed"] = True
            if state["server_terminal_event"] is None:
                state["server_terminal_event"] = ev_key
            if state["terminal_contradiction"]:
                state["server_terminal_status"] = "contradictory"
            elif state["response_id_conflict"]:
                state["server_terminal_status"] = "id_conflict"
            else:
                state["server_terminal_status"] = expected_status
            if resp_obj:
                state["incomplete_details"] = resp_obj.get("incomplete_details")
                if isinstance(resp_obj.get("usage"), dict):
                    state["usage"] = resp_obj["usage"]

    for line in iter_response_lines_read1(resp, abort_check_fn=abort_check_fn):
        if line == "":
            _flush()
            continue
        if line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    _flush()
    if state["terminal_contradiction"] and state["server_terminal_status"] == "completed":
        state["server_terminal_status"] = "contradictory"
    if state["response_id_conflict"] and state["server_terminal_status"] == "completed":
        state["server_terminal_status"] = "id_conflict"
    return state


def extract_server_resp_id_from_sse_file(sse_path: Path) -> Dict[str, Any]:
    if not sse_path.is_file():
        return {
            "server_resp_id": None,
            "observed_response_ids": [],
            "response_id_conflict": False,
            "server_terminal_observed": False,
            "server_terminal_event": None,
            "server_terminal_status": None,
            "terminal_events": [],
            "terminal_contradiction": False,
            "terminal_contradiction_reasons": [],
            "incomplete_details": None,
            "usage": {},
        }
    with sse_path.open("rb") as fh:
        return parse_sse_tri_id_stream(fh)


def correlate_http_audit_to_host_attempts(turn_dir: Path) -> List[Dict[str, Any]]:
    """Correlate HTTP audit entries to actual-projected-request-<k>.json strictly by forwarded_bytes_sha256."""
    by_sha: Dict[str, List[int]] = {}
    for p in sorted(turn_dir.glob("actual-projected-request-*.json")):
        stem = p.stem.rsplit("-", 1)[-1]
        if not stem.isdigit():
            continue
        attempt = int(stem)
        obj = json.loads(p.read_text(encoding="utf-8"))
        # Matches responses_bridge.py:133 exact wire serialization before RequestAudit hashing
        sha = hashlib.sha256(json.dumps(obj, ensure_ascii=False).encode("utf-8")).hexdigest()
        by_sha.setdefault(sha, []).append(attempt)

    used_attempts: set[int] = set()
    records: List[Dict[str, Any]] = []
    audit_path = turn_dir / "model-http-audit.jsonl"
    if not audit_path.is_file():
        return records

    for line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("event") != "request_prepared":
            continue
        http_seq = ev.get("sequence")
        http_uuid = ev.get("request_id")
        fwd_sha = ev.get("forwarded_bytes_sha256")
        matched_attempt = None
        for cand in by_sha.get(fwd_sha or "", []):
            if cand not in used_attempts:
                matched_attempt = cand
                used_attempts.add(cand)
                break
        sse_info = extract_server_resp_id_from_sse_file(turn_dir / "streams" / str(http_uuid) / "upstream.sse")
        records.append({
            "http_sequence": http_seq,
            "http_audit_uuid": http_uuid,
            "host_attempt": matched_attempt,
            "forwarded_bytes_sha256": fwd_sha,
            "sha256_matched": matched_attempt is not None,
            "server_resp_id": sse_info["server_resp_id"],
            "server_terminal_observed": sse_info["server_terminal_observed"],
            "server_terminal_status": sse_info["server_terminal_status"],
        })
    return records


def send_cancel_resp_id(endpoint: str, server_resp_id: Optional[str]) -> Dict[str, Any]:
    """Cancel ONLY a verified server_resp_id (resp_*), never a bridge http_audit_uuid."""
    if not is_valid_server_resp_id(server_resp_id):
        return {
            "sent": False,
            "server_resp_id": server_resp_id,
            "http_status": None,
            "reason": "missing_or_invalid_server_resp_id",
        }
    parsed = urllib.parse.urlsplit(endpoint)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 8003, timeout=10.0)
    try:
        conn.request("POST", f"{parsed.path.rstrip('/')}/{server_resp_id}/cancel")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")[:300]
        return {"sent": True, "server_resp_id": server_resp_id, "http_status": resp.status, "body": body}
    except Exception as exc:
        return {"sent": True, "server_resp_id": server_resp_id, "http_status": None, "error": f"{type(exc).__name__}:{exc}"}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def fetch_vllm_metrics(url: str) -> Dict[str, Any]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8003
    conn = http.client.HTTPConnection(host, port, timeout=5.0)
    try:
        conn.request("GET", "/metrics")
        resp = conn.getresponse()
        status = resp.status
        body = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return {
            "metrics_ok": False, "http_status": None,
            "running": None, "waiting": None, "kv_cache_usage_perc": None,
            "error": f"{type(exc).__name__}:{exc}",
        }
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if status != 200:
        return {
            "metrics_ok": False, "http_status": status,
            "running": None, "waiting": None, "kv_cache_usage_perc": None,
            "error": f"http_{status}",
        }
    running = waiting = kv = None
    for ln in body.splitlines():
        if ln.startswith("vllm:num_requests_running"):
            try:
                running = _finite_float(float(ln.split()[-1]))
            except Exception:
                running = None
        elif ln.startswith("vllm:num_requests_waiting"):
            try:
                waiting = _finite_float(float(ln.split()[-1]))
            except Exception:
                waiting = None
        elif ln.startswith("vllm:kv_cache_usage_perc"):
            try:
                kv = _finite_float(float(ln.split()[-1]))
            except Exception:
                kv = None
    return {
        "metrics_ok": True, "http_status": status,
        "running": running, "waiting": waiting, "kv_cache_usage_perc": kv, "error": None,
    }


def verify_vllm_queue_empty_2x(
    url: str,
    *,
    max_wait_s: float = 30.0,
    poll_interval_s: float = 1.0,
    metrics_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    fn = metrics_fn or (lambda: fetch_vllm_metrics(url))
    t0 = float(clock_fn())
    consec = 0
    polls: List[Dict[str, Any]] = []
    while True:
        m = fn()
        el = round(float(clock_fn()) - t0, 3)
        r = _finite_float(m.get("running"))
        w = _finite_float(m.get("waiting"))
        kv = _finite_float(m.get("kv_cache_usage_perc"))
        ok = (
            m.get("metrics_ok") is True
            and r is not None and r == 0.0
            and w is not None and w == 0.0
            and kv is not None and kv == 0.0
        )
        consec = (consec + 1) if ok else 0
        polls.append({"elapsed_s": el, **m, "queue_empty": ok, "consecutive": consec})
        if consec >= 2:
            return {"queue_empty_verified": True, "after_s": el, "polls": polls}
        if el >= max_wait_s:
            return {"queue_empty_verified": False, "after_s": el, "polls": polls}
        sleep_fn(poll_interval_s)


def _read_proc_cmdline(pid: int) -> Optional[List[str]]:
    p = Path(f"/proc/{pid}/cmdline")
    if not p.is_file():
        return None
    try:
        return [x for x in p.read_bytes().decode("utf-8", errors="replace").split("\x00") if x]
    except OSError:
        return None


def _single_flag_value(argv: List[str], flag: str) -> Optional[str]:
    if flag not in argv:
        return None
    if argv.count(flag) != 1:
        raise RuntimeError(f"live service passed duplicate {flag} flags")
    idx = argv.index(flag)
    if idx + 1 >= len(argv):
        raise RuntimeError(f"live service {flag} missing value")
    return argv[idx + 1]


def resolve_expected_cache_binding(
    cfg: Dict[str, Any],
    *,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Validate and resolve configured KV/Mamba cache binding expectations (fail-closed, zero silent fallback).

    Mirrors service.py/start.sh selection when cfg['allow_b1_dtype_env_override'] is True
    (Path B1 bundle), while strictly ignoring B1 env overrides for the legacy 1 GiB bundle.
    """
    raw_kv = cfg.get("fixed_kv_bytes", EXPECTED_FIXED_KV_BYTES)
    if isinstance(raw_kv, bool) or not isinstance(raw_kv, int) or raw_kv <= 0 or raw_kv > MAX_SUPPORTED_FIXED_KV_BYTES:
        raise ValueError(
            f"Invalid configured fixed_kv_bytes: {raw_kv!r} (must be integer in 1..{MAX_SUPPORTED_FIXED_KV_BYTES})"
        )

    env_map = os.environ if env is None else env
    allow_override = bool(cfg.get("allow_b1_dtype_env_override", False))
    env_dtype = env_map.get("UAEA_B1_MAMBA_SSM_DTYPE", "").strip() if allow_override else ""
    env_retention = env_map.get("UAEA_B1_RETENTION_INTERVAL", "").strip() if allow_override else ""

    dtype_explicit = "mamba_ssm_cache_dtype" in cfg and cfg["mamba_ssm_cache_dtype"] is not None
    raw_dtype = cfg["mamba_ssm_cache_dtype"] if dtype_explicit else DEFAULT_MAMBA_SSM_CACHE_DTYPE
    if env_dtype:
        raw_dtype = env_dtype
        dtype_explicit = True
    if not isinstance(raw_dtype, str) or raw_dtype not in MAMBA_SSM_BLOCK_SIZES:
        raise ValueError(
            f"Unsupported configured mamba_ssm_cache_dtype: {raw_dtype!r} (expected one of {sorted(MAMBA_SSM_BLOCK_SIZES)})"
        )
    block_size = MAMBA_SSM_BLOCK_SIZES[raw_dtype]

    if raw_dtype == "float32" and raw_kv < MIN_FP32_SSM_FIXED_KV_BYTES:
        raise ValueError(
            f"float32 mamba_ssm_cache_dtype requires fixed_kv_bytes >= {MIN_FP32_SSM_FIXED_KV_BYTES} for 64K context; got {raw_kv}"
        )

    raw_retention: Any
    if env_retention != "":
        if not env_retention.isascii() or not env_retention.isdecimal():
            raise ValueError(f"Invalid UAEA_B1_RETENTION_INTERVAL: {env_retention!r}")
        raw_retention = int(env_retention)
    elif env_dtype != "":
        raw_retention = block_size
    elif "prefix_cache_retention_interval" in cfg and cfg["prefix_cache_retention_interval"] is not None:
        raw_retention = cfg["prefix_cache_retention_interval"]
    else:
        raw_retention = block_size

    if isinstance(raw_retention, bool) or not isinstance(raw_retention, int) or raw_retention < 0:
        raise ValueError(f"Invalid configured prefix_cache_retention_interval: {raw_retention!r}")
    if raw_retention != 0 and raw_retention % block_size != 0:
        raise ValueError(
            f"Configured prefix_cache_retention_interval ({raw_retention}) is incompatible with "
            f"mamba_ssm_cache_dtype={raw_dtype!r} (must be 0 or divisible by {block_size})"
        )

    return {
        "fixed_kv_bytes": raw_kv,
        "mamba_ssm_cache_dtype": raw_dtype,
        "mamba_ssm_cache_dtype_explicit": dtype_explicit,
        "prefix_cache_retention_interval": raw_retention,
        "scheduler_block_size": block_size,
    }


def resolve_persisted_service_reference_cache_regime(ref: Dict[str, Any]) -> Tuple[int, str, int]:
    """Deterministically resolve (fixed_kv_bytes, mamba_ssm_cache_dtype, prefix_cache_retention_interval)
    from an existing persisted service-reference.json, failing loudly on corrupt or ambiguous records.
    """
    if not isinstance(ref, dict):
        raise RuntimeError("Existing service-reference.json must be a JSON object")
    kv = ref.get("fixed_kv_bytes")
    if isinstance(kv, bool) or not isinstance(kv, int) or kv <= 0 or kv > MAX_SUPPORTED_FIXED_KV_BYTES:
        raise RuntimeError(f"Existing service-reference.json has invalid or missing fixed_kv_bytes: {kv!r}")
    retention = ref.get("prefix_cache_retention_interval")
    if isinstance(retention, bool) or not isinstance(retention, int) or retention < 0:
        raise RuntimeError(
            f"Existing service-reference.json has invalid or missing prefix_cache_retention_interval: {retention!r}"
        )
    if "mamba_ssm_cache_dtype" in ref and ref["mamba_ssm_cache_dtype"] is not None:
        dtype = ref["mamba_ssm_cache_dtype"]
        if not isinstance(dtype, str) or dtype not in MAMBA_SSM_BLOCK_SIZES:
            raise RuntimeError(
                f"Existing service-reference.json has unsupported mamba_ssm_cache_dtype: {dtype!r}"
            )
    else:
        # Legacy pre-B1 service-reference.json (e.g. e2b52a2 step1a_s11) omitted mamba_ssm_cache_dtype.
        # Only the exact frozen 1 GiB / align / 2112 regime resolves deterministically to bfloat16.
        mode = ref.get("mamba_cache_mode")
        if kv == EXPECTED_FIXED_KV_BYTES and retention == 2112 and mode in (None, "align"):
            dtype = "bfloat16"
        else:
            raise RuntimeError(
                "Existing service-reference.json lacks mamba_ssm_cache_dtype and does not match the "
                f"deterministic legacy 1 GiB/2112 regime (kv={kv!r}, retention={retention!r}, mode={mode!r})"
            )
    block_size = MAMBA_SSM_BLOCK_SIZES[dtype]
    if retention != 0 and retention % block_size != 0:
        raise RuntimeError(
            f"Existing service-reference.json has misaligned cache regime (dtype={dtype!r}, retention={retention})"
        )
    return (kv, dtype, retention)


def verify_session_service_reference_compatibility(home: Path, binding: Any) -> None:
    """Guard existing session resume against silently switching KV/Mamba cache regime BEFORE writing service-reference.json.

    - Brand-new profiles (no service-reference.json, no latest.json, no runs/turn-*) are allowed freely.
    - Existing sessions must match persisted (fixed_kv_bytes, mamba_ssm_cache_dtype, prefix_cache_retention_interval).
    - Same-regime restarts (new guard/run_id/service_pid) are allowed to refresh service-reference.json.
    """
    svc_ref_path = home / "service-reference.json"
    latest_path = home / "latest.json"
    runs_dir = home / "runs"
    has_runs = runs_dir.is_dir() and any(p.is_dir() and p.name.startswith("turn-") for p in runs_dir.iterdir())
    is_existing_session = svc_ref_path.exists() or latest_path.exists() or has_runs
    if not is_existing_session:
        return

    _cache_keys = ("fixed_kv_bytes", "mamba_ssm_cache_dtype", "prefix_cache_retention_interval")
    binding_has_cache = isinstance(binding, dict) and any(k in binding for k in _cache_keys)
    is_real_user = home.parent.name == "real-user"

    if not svc_ref_path.is_file():
        if is_real_user or binding_has_cache:
            raise RuntimeError(
                f"Existing session at {home} has persisted turns/latest.json but lacks service-reference.json; "
                "refusing unverified service regime bind"
            )
        return
    try:
        prev_ref = json.loads(svc_ref_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Existing service-reference.json at {svc_ref_path} is unreadable/corrupt: {exc}") from exc

    prev_has_cache = isinstance(prev_ref, dict) and any(k in prev_ref for k in _cache_keys)
    if not is_real_user and not prev_has_cache and not binding_has_cache:
        return

    prev_regime = resolve_persisted_service_reference_cache_regime(prev_ref)

    if not isinstance(binding, dict):
        raise RuntimeError("Live service binding metadata missing while resuming existing session")
    cur_kv = binding.get("fixed_kv_bytes")
    cur_dtype = binding.get("mamba_ssm_cache_dtype")
    cur_retention = binding.get("prefix_cache_retention_interval")
    if (
        isinstance(cur_kv, bool) or not isinstance(cur_kv, int)
        or not isinstance(cur_dtype, str) or cur_dtype not in MAMBA_SSM_BLOCK_SIZES
        or isinstance(cur_retention, bool) or not isinstance(cur_retention, int)
    ):
        raise RuntimeError(
            "Live service binding lacks verified cache regime fields while resuming existing session: "
            f"(kv={cur_kv!r}, dtype={cur_dtype!r}, retention={cur_retention!r})"
        )
    cur_regime = (cur_kv, cur_dtype, cur_retention)
    if prev_regime != cur_regime:
        raise RuntimeError(
            f"Refusing to resume existing session {home.name!r} under incompatible service cache regime: "
            f"session requires (fixed_kv_bytes={prev_regime[0]}, mamba_ssm_cache_dtype={prev_regime[1]!r}, "
            f"prefix_cache_retention_interval={prev_regime[2]}), "
            f"but live service provides (fixed_kv_bytes={cur_regime[0]}, mamba_ssm_cache_dtype={cur_regime[1]!r}, "
            f"prefix_cache_retention_interval={cur_regime[2]})"
        )


def verify_ready_and_service_binding(
    guard: Path,
    cfg: Dict[str, Any],
    *,
    cmdline_fn: Callable[[int], Optional[List[str]]] = _read_proc_cmdline,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Verify official Guard ready.json & live service process bind run_id, PID, 65536, FULL_DECODE_ONLY/[1], and configured KV/Mamba cache args."""
    expected_cache = resolve_expected_cache_binding(cfg, env=env)
    exp_kv = expected_cache["fixed_kv_bytes"]
    exp_dtype = expected_cache["mamba_ssm_cache_dtype"]
    exp_retention = expected_cache["prefix_cache_retention_interval"]

    manifest = json.loads((guard / "service/manifest.json").read_text(encoding="utf-8"))
    ready = json.loads((guard / "service/ready.json").read_text(encoding="utf-8"))
    exp_url = f"http://127.0.0.1:{cfg['port']}"
    if ready.get("ready") is not True:
        raise RuntimeError("guarded service ready.json is not ready")
    if ready.get("url") != exp_url or ready.get("model") != cfg["model"] or ready.get("context") != cfg["context"]:
        raise RuntimeError("wrong guarded service")
    if ready.get("run_id") != manifest.get("run_id"):
        raise RuntimeError("ready.json run_id disagrees with Guard manifest run_id")
    if ready.get("fixed_kv_bytes") != exp_kv:
        raise RuntimeError(
            f"ready.json fixed_kv_bytes mismatch: got {ready.get('fixed_kv_bytes')!r}, expected {exp_kv}"
        )
    if "mamba_ssm_cache_dtype" in ready and ready.get("mamba_ssm_cache_dtype") != exp_dtype:
        raise RuntimeError(
            f"ready.json mamba_ssm_cache_dtype mismatch: got {ready.get('mamba_ssm_cache_dtype')!r}, expected {exp_dtype!r}"
        )
    if (
        "prefix_cache_retention_interval" in ready
        and ready.get("prefix_cache_retention_interval") != exp_retention
    ):
        raise RuntimeError(
            f"ready.json prefix_cache_retention_interval mismatch: got {ready.get('prefix_cache_retention_interval')!r}, expected {exp_retention}"
        )
    if ready.get("enforce_eager") is not False:
        raise RuntimeError("guarded service must not run --enforce-eager")
    if ready.get("compilation_config") != EXPECTED_CG_COMPILATION_CONFIG:
        raise RuntimeError(f"unexpected compilation_config in ready.json: {ready.get('compilation_config')}")
    spid = ready.get("service_pid")
    if not isinstance(spid, int) or isinstance(spid, bool) or spid <= 0:
        raise RuntimeError("ready.json missing valid service_pid")

    cmdline = cmdline_fn(spid)
    if cmdline is None:
        raise RuntimeError(f"live guarded service PID {spid} not found in /proc")
    if "--enforce-eager" in cmdline:
        raise RuntimeError("live service process unexpectedly running --enforce-eager")
    if _single_flag_value(cmdline, "--max-model-len") != str(cfg["context"]):
        raise RuntimeError("live service --max-model-len mismatch")
    if _single_flag_value(cmdline, "--kv-cache-memory-bytes") != str(exp_kv):
        raise RuntimeError(
            f"live service --kv-cache-memory-bytes mismatch: got {_single_flag_value(cmdline, '--kv-cache-memory-bytes')!r}, expected {exp_kv}"
        )
    live_cc_raw = _single_flag_value(cmdline, "--compilation-config")
    if live_cc_raw is None:
        raise RuntimeError("live service missing --compilation-config")
    live_cc = json.loads(live_cc_raw)
    if live_cc != EXPECTED_CG_COMPILATION_CONFIG:
        raise RuntimeError(f"live service --compilation-config mismatch: {live_cc}")
    if "--no-enable-prefix-caching" in cmdline or "--enable-prefix-caching" not in cmdline:
        raise RuntimeError("live service missing --enable-prefix-caching (or passed --no-enable-prefix-caching)")
    if _single_flag_value(cmdline, "--mamba-cache-mode") != "align":
        raise RuntimeError("live service --mamba-cache-mode must be align")
    live_dtype = _single_flag_value(cmdline, "--mamba-ssm-cache-dtype")
    if live_dtype is None:
        if expected_cache["mamba_ssm_cache_dtype_explicit"] or exp_dtype != DEFAULT_MAMBA_SSM_CACHE_DTYPE:
            raise RuntimeError(f"live service missing --mamba-ssm-cache-dtype (expected {exp_dtype!r})")
    elif live_dtype != exp_dtype:
        raise RuntimeError(
            f"live service --mamba-ssm-cache-dtype mismatch: got {live_dtype!r}, expected {exp_dtype!r}"
        )
    live_retention = _single_flag_value(cmdline, "--prefix-cache-retention-interval")
    if live_retention != str(exp_retention):
        raise RuntimeError(
            f"live service --prefix-cache-retention-interval mismatch: got {live_retention!r}, expected {exp_retention}"
        )

    return {
        "verified": True,
        "run_id": manifest["run_id"],
        "service_pid": spid,
        "context": cfg["context"],
        "fixed_kv_bytes": exp_kv,
        "compilation_config": live_cc,
        "enforce_eager": False,
        "enable_prefix_caching": True,
        "mamba_cache_mode": "align",
        "mamba_ssm_cache_dtype": exp_dtype,
        "prefix_cache_retention_interval": exp_retention,
    }


_WATERMARK_INT_FIELDS_V4 = (
    "thermal_warn_seq",
    "warn_tl12_samples",
    "warn_tl5_samples",
    "warn_tl0_samples",
    "warn_core85_samples",
    "warn_core88_samples",
)
_WATERMARK_FLOAT_FIELDS_V4 = (
    "max_tl0_rolling60_s",
    "max_core88_rolling60_s",
)
_WATERMARK_INT_FIELDS = _WATERMARK_INT_FIELDS_V4 + ("warn_sw_samples",)
_WATERMARK_FLOAT_FIELDS = _WATERMARK_FLOAT_FIELDS_V4 + ("max_sw_rolling60_s",)


def _watermark_fields_for_policy(policy: Optional[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return required watermark fields for the active/archived policy (v4 archive-compatible; v5 strict)."""
    if policy == THERMAL_POLICY_V4:
        return _WATERMARK_INT_FIELDS_V4, _WATERMARK_FLOAT_FIELDS_V4
    return _WATERMARK_INT_FIELDS, _WATERMARK_FLOAT_FIELDS


def _validate_watermark_dict(
    st: Any,
    *,
    prefix: str = "",
    expected_policy: Optional[str] = DEFAULT_THERMAL_POLICY,
) -> tuple[Dict[str, Any], List[str]]:
    """Strictly validate all required monotonic watermark fields and exact types without silent defaults."""
    pfx = f"{prefix}:" if prefix else ""
    errors: List[str] = []
    if not isinstance(st, dict):
        return (
            {
                "valid": False,
                "errors": [f"{pfx}watermark_missing_or_not_dict"],
                "run_id": None,
                "thermal_policy": None,
            },
            [f"{pfx}watermark_missing_or_not_dict"],
        )
    if st.get("valid") is False and isinstance(st.get("errors"), list) and st["errors"]:
        preserved = [f"{pfx}{e}" if (pfx and not str(e).startswith(pfx)) else str(e) for e in st["errors"]]
        return (dict(st), preserved)

    rid = st.get("run_id")
    if not isinstance(rid, str) or not rid.strip():
        errors.append(f"{pfx}invalid_or_missing:run_id")

    pol = st.get("thermal_policy")
    if not isinstance(pol, str) or not pol.strip():
        errors.append(f"{pfx}invalid_or_missing:thermal_policy")
    elif expected_policy is not None and pol != expected_policy:
        errors.append(f"{pfx}thermal_policy_mismatch:expected={expected_policy}:actual={pol}")

    schema_policy = expected_policy if expected_policy is not None else (pol if isinstance(pol, str) else DEFAULT_THERMAL_POLICY)
    int_fields, float_fields = _watermark_fields_for_policy(schema_policy)

    out: Dict[str, Any] = {
        "run_id": rid if isinstance(rid, str) else None,
        "thermal_policy": pol if isinstance(pol, str) else None,
    }
    for k in int_fields:
        if k not in st:
            errors.append(f"{pfx}missing_field:{k}")
            out[k] = None
            continue
        v = st[k]
        if isinstance(v, bool) or not isinstance(v, int):
            errors.append(f"{pfx}invalid_type:{k}:{type(v).__name__}")
            out[k] = None
            continue
        if v < 0:
            errors.append(f"{pfx}negative_value:{k}:{v}")
            out[k] = None
            continue
        out[k] = v

    for k in float_fields:
        if k not in st:
            errors.append(f"{pfx}missing_field:{k}")
            out[k] = None
            continue
        v = st[k]
        f = _finite_float(v)
        if f is None:
            errors.append(f"{pfx}invalid_type:{k}:{type(v).__name__}")
            out[k] = None
            continue
        if f < 0.0:
            errors.append(f"{pfx}negative_value:{k}:{f}")
            out[k] = None
            continue
        out[k] = round(f, 3)

    out["valid"] = len(errors) == 0
    out["errors"] = list(errors)
    return out, errors


def extract_thermal_watermark(
    st: Any,
    *,
    expected_policy: Optional[str] = DEFAULT_THERMAL_POLICY,
) -> Dict[str, Any]:
    """Extract and strictly validate monotonic per-run thermal warning watermarks from thermal-status.json."""
    wm, _ = _validate_watermark_dict(st, expected_policy=expected_policy)
    return wm


def read_guard_thermal_watermark(
    guard: Path,
    *,
    expected_policy: Optional[str] = DEFAULT_THERMAL_POLICY,
) -> Optional[Dict[str, Any]]:
    """Read current thermal-status.json watermark snapshot if readable; returns None if unreadable."""
    th_path = guard / "thermal-status.json"
    if not th_path.is_file():
        return None
    try:
        st = json.loads(th_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    return extract_thermal_watermark(st, expected_policy=expected_policy)


def diff_thermal_watermarks(
    pre: Optional[Dict[str, Any]],
    post: Optional[Dict[str, Any]],
    *,
    expected_policy: Optional[str] = DEFAULT_THERMAL_POLICY,
) -> Dict[str, Any]:
    """Strictly validate and diff post-turn vs pre-turn monotonic watermarks on the same Guard run_id and policy."""
    errors: List[str] = []
    if pre is None:
        errors.append("pre:missing_watermark")
        pre_v = None
    else:
        pre_v, pre_errs = _validate_watermark_dict(pre, prefix="pre", expected_policy=expected_policy)
        errors.extend(pre_errs)

    if post is None:
        errors.append("post:missing_watermark")
        post_v = None
    else:
        post_v, post_errs = _validate_watermark_dict(post, prefix="post", expected_policy=expected_policy)
        errors.extend(post_errs)

    pre_rid = pre_v.get("run_id") if isinstance(pre_v, dict) else None
    post_rid = post_v.get("run_id") if isinstance(post_v, dict) else None
    same_run = bool(isinstance(pre_rid, str) and pre_rid and pre_rid == post_rid)
    if pre_v is not None and post_v is not None and not same_run:
        errors.append(f"run_id_mismatch:pre={pre_rid}:post={post_rid}")

    pre_pol = pre_v.get("thermal_policy") if isinstance(pre_v, dict) else None
    post_pol = post_v.get("thermal_policy") if isinstance(post_v, dict) else None
    if not errors and pre_v is not None and post_v is not None and pre_pol != post_pol:
        errors.append(f"thermal_policy_mismatch:pre={pre_pol}:post={post_pol}")

    schema_policy = expected_policy if expected_policy is not None else (post_pol if isinstance(post_pol, str) else DEFAULT_THERMAL_POLICY)
    int_fields, float_fields = _watermark_fields_for_policy(schema_policy)

    if not errors and pre_v is not None and post_v is not None:
        for k in int_fields:
            if post_v[k] < pre_v[k]:
                errors.append(f"watermark_regression:{k}:pre={pre_v[k]}:post={post_v[k]}")
        for k in float_fields:
            if post_v[k] + 1e-9 < pre_v[k]:
                errors.append(f"watermark_regression:{k}:pre={pre_v[k]}:post={post_v[k]}")

    if errors:
        return {
            "comparable": False,
            "evidence_integrity_ok": False,
            "integrity_errors": errors,
            "same_run_id": same_run,
            "has_warnings": False,
            "reason": errors[0],
            "run_id": post_rid or pre_rid,
            "pre_run_id": pre_rid,
            "post_run_id": post_rid,
            "thermal_policy": post_v.get("thermal_policy") if isinstance(post_v, dict) else None,
            "delta_thermal_warn_seq": 0,
            "delta_warn_tl12_samples": 0,
            "delta_warn_tl5_samples": 0,
            "delta_warn_tl0_samples": 0,
            "delta_warn_core85_samples": 0,
            "delta_warn_core88_samples": 0,
            "delta_warn_sw_samples": 0,
            "delta_max_tl0_rolling60_s": 0.0,
            "delta_max_core88_rolling60_s": 0.0,
            "delta_max_sw_rolling60_s": 0.0,
            "max_tl0_rolling60_s": (post_v.get("max_tl0_rolling60_s") if isinstance(post_v, dict) else None),
            "max_core88_rolling60_s": (post_v.get("max_core88_rolling60_s") if isinstance(post_v, dict) else None),
            "max_sw_rolling60_s": (post_v.get("max_sw_rolling60_s") if isinstance(post_v, dict) else None),
            "warning_codes": [],
            "message": None,
            "pre": pre_v,
            "post": post_v,
        }

    assert pre_v is not None and post_v is not None
    d_seq = post_v["thermal_warn_seq"] - pre_v["thermal_warn_seq"]
    d_tl12 = post_v["warn_tl12_samples"] - pre_v["warn_tl12_samples"]
    d_tl5 = post_v["warn_tl5_samples"] - pre_v["warn_tl5_samples"]
    d_tl0 = post_v["warn_tl0_samples"] - pre_v["warn_tl0_samples"]
    d_c85 = post_v["warn_core85_samples"] - pre_v["warn_core85_samples"]
    d_c88 = post_v["warn_core88_samples"] - pre_v["warn_core88_samples"]
    has_sw_schema = ("warn_sw_samples" in int_fields and "max_sw_rolling60_s" in float_fields)
    d_sw = (post_v["warn_sw_samples"] - pre_v["warn_sw_samples"]) if has_sw_schema else 0
    post_tl0_max = post_v["max_tl0_rolling60_s"]
    pre_tl0_max = pre_v["max_tl0_rolling60_s"]
    post_c88_max = post_v["max_core88_rolling60_s"]
    pre_c88_max = pre_v["max_core88_rolling60_s"]
    post_sw_max = post_v["max_sw_rolling60_s"] if has_sw_schema else None
    pre_sw_max = pre_v["max_sw_rolling60_s"] if has_sw_schema else None
    codes: List[str] = []
    if d_sw > 0:
        codes.append("SW_THERMAL_SLOWDOWN_WARN")
    if d_tl0 > 0:
        codes.append("GPU_T_LIMIT_LE_0C_WARNING")
    if d_c88 > 0:
        codes.append("GPU_CORE_TEMP_GE_88C_WARNING")
    if d_tl5 > 0:
        codes.append("GPU_T_LIMIT_LE_5C_WARNING")
    if d_c85 > 0:
        codes.append("GPU_CORE_TEMP_GE_85C_TRANSIENT")
    if d_tl12 > 0:
        codes.append("GPU_T_LIMIT_LE_12C_WARNING")
    total_delta = d_tl12 + d_tl5 + d_tl0 + d_c85 + d_c88 + d_sw
    has_warnings = (d_seq > 0) or (total_delta > 0)
    message = None
    if has_warnings:
        sw_part = (
            f" sw=+{d_sw} max_sw_rolling60_s={post_sw_max:.3f}s"
            if (has_sw_schema and post_sw_max is not None)
            else ""
        )
        message = (
            f"[THERMAL-WARN] run_id={post_rid} delta_warn_seq=+{d_seq} "
            f"tl12=+{d_tl12} tl5=+{d_tl5} tl0=+{d_tl0} core85=+{d_c85} core88=+{d_c88} "
            f"max_tl0_rolling60_s={post_tl0_max:.3f}s max_core88_rolling60_s={post_c88_max:.3f}s"
            f"{sw_part} "
            f"codes={','.join(codes) if codes else 'THERMAL_WARN'}"
        )
    return {
        "comparable": True,
        "evidence_integrity_ok": True,
        "integrity_errors": [],
        "same_run_id": True,
        "has_warnings": has_warnings,
        "reason": None,
        "run_id": post_rid,
        "thermal_policy": post_v["thermal_policy"],
        "delta_thermal_warn_seq": d_seq,
        "delta_warn_tl12_samples": d_tl12,
        "delta_warn_tl5_samples": d_tl5,
        "delta_warn_tl0_samples": d_tl0,
        "delta_warn_core85_samples": d_c85,
        "delta_warn_core88_samples": d_c88,
        "delta_warn_sw_samples": d_sw,
        "delta_max_tl0_rolling60_s": round(max(0.0, post_tl0_max - pre_tl0_max), 3),
        "delta_max_core88_rolling60_s": round(max(0.0, post_c88_max - pre_c88_max), 3),
        "delta_max_sw_rolling60_s": (
            round(max(0.0, post_sw_max - pre_sw_max), 3)
            if (post_sw_max is not None and pre_sw_max is not None)
            else 0.0
        ),
        "max_tl0_rolling60_s": post_tl0_max,
        "max_core88_rolling60_s": post_c88_max,
        "max_sw_rolling60_s": post_sw_max,
        "warning_codes": codes,
        "message": message,
        "pre": pre_v,
        "post": post_v,
    }


def verify_guard_thermal_ready(
    guard: Path,
    *,
    max_wait_s: float = 60.0,
    require_recovery: bool = True,
    require_seq_advance: bool = True,
    max_age_s: float = MAX_THERMAL_AGE_S,
    clock_fn: Callable[[], float] = time.monotonic,
    now_utc_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    tolerate_transient_tl_le5: bool = True,
    expected_policy: Optional[str] = DEFAULT_THERMAL_POLICY,
    fail_on_sw_slowdown: bool = False,
) -> Dict[str, Any]:
    """Verify live Guard thermal-status.json bound to Guard run_id, exact expected thermal_policy, fresh (<=3.0s),
    with advancing seq, and optionally recovered (T.Limit > 12C & core < 80C & sw == 0).

    v5 Warn-First + Rolling-60s alignment:
    - Records Guard's ACTUAL published thermal_policy (never silently stamping THERMAL_POLICY_V5) and fails
      closed when expected_policy is set and actual_policy is missing, non-string, or mismatched.
    - Never independently kills on single-point core >= 88C, T.Limit <= 0C, or transient SW_THERMAL_SLOWDOWN
      (hw == 0) while Guard stop_reason is None; Guard owns the 60.0s rolling-window >= 30.0s stops
      (GPU_T_LIMIT_LE_0C_ROLLING60_30S, GPU_CORE_TEMP_GE_88C_ROLLING60_30S, SW_THERMAL_SLOWDOWN_ROLLING60_30S).
    - Immediately fails closed on: any non-null Guard stop_reason, hw != 0, thermal_valid != True,
      stale telemetry (> 3.0s), thermal_policy mismatch, or run_id mismatch (plus sw != 0 under legacy v4).
    - With require_recovery=True (pre-turn and post-turn cooldown), waits gracefully up to unrounded
      max_wait_s (60.0s) for core < 80.0C & T.Limit > 12.0C & sw == 0 without prematurely aborting on transient samples."""
    manifest = json.loads((guard / "service/manifest.json").read_text(encoding="utf-8"))
    run_id = manifest["run_id"]
    t0 = float(clock_fn())
    fresh_deadline = min(float(max_wait_s), float(max_age_s))
    initial_seq: Optional[int] = None
    last_seq: Optional[int] = None
    last_age_s: Optional[float] = None
    last_temp_c: Optional[float] = None
    last_tl_c: Optional[float] = None
    last_policy: Any = None
    last_watermark: Optional[Dict[str, Any]] = None
    last_reason = "thermal_status_unavailable"
    transient_tl_le5_samples = 0
    transient_tl_le0_samples = 0
    transient_core_ge85_samples = 0
    transient_core_ge88_samples = 0
    transient_sw_slowdown_samples = 0
    tolerate_transient_sw = (expected_policy != THERMAL_POLICY_V4) and (not fail_on_sw_slowdown)

    def _policy_fields() -> Dict[str, Any]:
        return {
            "thermal_policy": last_policy,
            "expected_thermal_policy": expected_policy,
            "transient_tl_le5_tolerated": True,
            "transient_tl_le5_samples": transient_tl_le5_samples,
            "transient_tl_le0_samples": transient_tl_le0_samples,
            "transient_core_ge85_tolerated": True,
            "transient_core_ge85_samples": transient_core_ge85_samples,
            "transient_core_ge88_samples": transient_core_ge88_samples,
            "transient_sw_slowdown_tolerated": tolerate_transient_sw,
            "transient_sw_slowdown_samples": transient_sw_slowdown_samples,
            "thermal_watermark": last_watermark,
        }

    def _fail(reason: str) -> Dict[str, Any]:
        return {
            "thermal_ready": False,
            "run_id": run_id,
            "reason": reason,
            "waited_s": round(float(clock_fn()) - t0, 3),
            "age_s": last_age_s,
            "initial_seq": initial_seq,
            "observed_seq": last_seq,
            "seq_advanced": (initial_seq is not None and last_seq is not None and last_seq > initial_seq),
            "gpu_temp_c": last_temp_c,
            "gpu_t_limit_c": last_tl_c,
            "recovery_checked": require_recovery,
            **_policy_fields(),
        }

    while True:
        elapsed = round(float(clock_fn()) - t0, 3)
        th_path = guard / "thermal-status.json"
        if not th_path.is_file():
            last_reason = "thermal_status_missing"
            if elapsed >= fresh_deadline:
                return _fail(last_reason)
            sleep_fn(0.1)
            continue
        try:
            st = json.loads(th_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            last_reason = f"thermal_status_unreadable:{type(exc).__name__}"
            if elapsed >= fresh_deadline:
                return _fail(last_reason)
            sleep_fn(0.1)
            continue

        if st.get("run_id") != run_id:
            return _fail("thermal_status_run_id_mismatch")
        last_policy = st.get("thermal_policy")
        last_watermark = extract_thermal_watermark(st, expected_policy=expected_policy)
        if st.get("stop_reason"):
            return _fail(f"guard_thermal_redline_active:{st.get('stop_reason')}")
        if expected_policy is not None and (not isinstance(last_policy, str) or last_policy != expected_policy):
            return _fail(f"thermal_policy_mismatch:expected={expected_policy}:actual={last_policy!r}")

        seq_raw = st.get("seq")
        seq = seq_raw if (isinstance(seq_raw, int) and not isinstance(seq_raw, bool) and seq_raw >= 1) else None
        if seq is not None:
            if initial_seq is None:
                initial_seq = seq
            last_seq = seq

        utc_v = _finite_float(st.get("utc"))
        if utc_v is None:
            last_age_s = None
            last_reason = "thermal_status_missing_utc"
            if elapsed >= fresh_deadline:
                return _fail(last_reason)
            sleep_fn(0.1)
            continue

        age_s = round(float(now_utc_fn()) - utc_v, 3)
        last_age_s = age_s
        if age_s > float(max_age_s):
            last_reason = f"thermal_status_stale:age_s={age_s}>{max_age_s}s"
            if elapsed >= fresh_deadline:
                return _fail(last_reason)
            sleep_fn(0.1)
            continue
        if age_s < -5.0:
            last_reason = f"thermal_status_future_clock_skew:age_s={age_s}s"
            if elapsed >= fresh_deadline:
                return _fail(last_reason)
            sleep_fn(0.1)
            continue

        if st.get("valid") is not True:
            last_reason = "thermal_status_invalid"
            if elapsed >= fresh_deadline:
                return _fail(last_reason)
            sleep_fn(0.1)
            continue

        if require_seq_advance:
            if seq is None:
                last_reason = "thermal_status_missing_seq"
                if elapsed >= fresh_deadline:
                    return _fail(last_reason)
                sleep_fn(0.1)
                continue
            if seq <= initial_seq:
                last_reason = f"thermal_status_seq_not_advancing:seq={seq}"
                if elapsed >= fresh_deadline:
                    return _fail(last_reason)
                sleep_fn(0.1)
                continue

        temp_c = _finite_float(st.get("gpu_temp_c"))
        tl_c = _finite_float(st.get("gpu_t_limit_c"))
        last_temp_c = temp_c
        last_tl_c = tl_c
        hw = st.get("hw_thermal_slowdown")
        sw = st.get("sw_thermal_slowdown")
        if temp_c is None or tl_c is None:
            return _fail("thermal_status_missing_temp_or_tlimit")
        if hw not in (0, False):
            return _fail(f"guard_thermal_slowdown_active:hw={hw},sw={sw}")
        if sw not in (0, 1, False, True):
            return _fail(f"thermal_status_invalid_slowdown_flag:hw={hw},sw={sw}")
        sw_active = bool(sw)
        if sw_active and not tolerate_transient_sw:
            return _fail(f"guard_thermal_slowdown_active:hw={hw},sw={sw}")

        if tl_c <= WARN_T_LIMIT_LE_5C:
            transient_tl_le5_samples += 1
        if tl_c <= WARN_T_LIMIT_LE_0C:
            transient_tl_le0_samples += 1
        if temp_c >= WARN_CORE_GE_85C:
            transient_core_ge85_samples += 1
        if temp_c >= WARN_CORE_GE_88C:
            transient_core_ge88_samples += 1
        if sw_active:
            transient_sw_slowdown_samples += 1

        if not require_recovery or (tl_c > RECOVERY_T_LIMIT_GT_C and temp_c < RECOVERY_CORE_LT_C and not sw_active):
            # Unrounded monotonic deadline is checked BEFORE declaring success: a recovery first observed
            # after max_wait_s (e.g. 60.05s) is a timeout, never a pass.
            elapsed_exact = float(clock_fn()) - t0
            if elapsed_exact > float(max_wait_s):
                return _fail(
                    f"thermal_recovery_timeout:recovered_after_deadline:elapsed={elapsed_exact:.3f}s>{float(max_wait_s)}s,"
                    f"temp={temp_c}C,t_limit={tl_c}C"
                )
            return {
                "thermal_ready": True,
                "run_id": run_id,
                "reason": None,
                "waited_s": elapsed,
                "age_s": age_s,
                "initial_seq": initial_seq,
                "observed_seq": seq,
                "seq_advanced": (initial_seq is not None and seq is not None and seq > initial_seq),
                "gpu_temp_c": temp_c,
                "gpu_t_limit_c": tl_c,
                "hw_thermal_slowdown": bool(hw),
                "sw_thermal_slowdown": bool(sw),
                "recovery_checked": require_recovery,
                **_policy_fields(),
            }
        sw_note = ",sw_thermal_slowdown=1(need=0)" if sw_active else ""
        last_reason = (
            f"thermal_recovery_timeout:temp={temp_c}C(need<{RECOVERY_CORE_LT_C}C),"
            f"t_limit={tl_c}C(need>{RECOVERY_T_LIMIT_GT_C}C){sw_note}"
        )
        if elapsed >= float(max_wait_s):
            return _fail(last_reason)
        sleep_fn(0.5)


def closeout_turn_guard_gate(
    turn_dir: Path,
    guard: Path,
    url: str,
    *,
    turn_exception: Optional[BaseException] = None,
    pre_thermal_watermark: Optional[Dict[str, Any]] = None,
    expected_policy: Optional[str] = DEFAULT_THERMAL_POLICY,
    cancel_fn: Optional[Callable[[str, Optional[str]], Dict[str, Any]]] = None,
    queue_verify_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    thermal_verify_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Post-turn closeout gate for normal pilot.py:
    1) Runs Tri-ID byte-SHA-256 correlation (host_attempt / http_audit_uuid / server_resp_id).
    2) On abnormal exit or missing server terminal, cancels ONLY captured server_resp_id (resp_*),
       preserving server_terminal_state='UNKNOWN' when absent.
    3) Independently verifies 2x strict /metrics queue-empty (kv==0.0) and fresh Guard thermal recovery
       (bounded 60.0s cooldown to core < 80C & T.Limit > 12C, deferring rolling-60s 30s stops to Guard).
    4) Diffs post-turn vs pre-turn monotonic thermal warning watermarks strictly for the same Guard run_id."""
    tri_records = correlate_http_audit_to_host_attempts(turn_dir) if turn_dir.is_dir() else []
    last_rec = tri_records[-1] if tri_records else None
    host_attempt = last_rec["host_attempt"] if last_rec else None
    http_audit_uuid = last_rec["http_audit_uuid"] if last_rec else None
    server_resp_id = last_rec["server_resp_id"] if last_rec else None
    sha256_matched = bool(last_rec["sha256_matched"]) if last_rec else None
    server_terminal_observed = bool(last_rec and last_rec.get("server_terminal_observed"))
    server_terminal_state = (
        last_rec["server_terminal_status"] if (last_rec and server_terminal_observed) else "UNKNOWN"
    )
    missing_terminal = (last_rec is not None and not server_terminal_observed)
    abnormal = (turn_exception is not None) or missing_terminal

    c_fn = cancel_fn or send_cancel_resp_id
    cancel_receipt = None
    if abnormal:
        if is_valid_server_resp_id(server_resp_id):
            cancel_receipt = c_fn(f"{url.rstrip('/')}/v1/responses", server_resp_id)
        else:
            cancel_receipt = {
                "sent": False,
                "server_resp_id": None,
                "http_status": None,
                "reason": "missing_server_resp_id",
            }

    q_fn = queue_verify_fn or (lambda: verify_vllm_queue_empty_2x(url))
    th_fn = thermal_verify_fn or (lambda: verify_guard_thermal_ready(
        guard, max_wait_s=60.0, require_recovery=True, tolerate_transient_tl_le5=True,
        expected_policy=expected_policy))

    reasons: List[str] = []
    if turn_exception is not None:
        reasons.append(f"turn_exception:{type(turn_exception).__name__}")
    if missing_terminal:
        reasons.append("missing_server_terminal_event")

    try:
        post_q = q_fn()
    except Exception as exc:
        post_q = {"queue_empty_verified": False, "error": f"{type(exc).__name__}:{exc}"}
    if not post_q.get("queue_empty_verified"):
        reasons.append("queue_empty_verification_failed")

    try:
        post_th = th_fn()
    except Exception as exc:
        post_th = {"thermal_ready": False, "reason": f"{type(exc).__name__}:{exc}"}
    if not post_th.get("thermal_ready"):
        reasons.append(f"thermal_not_ready:{post_th.get('reason') or 'unknown'}")

    post_wm = (
        post_th.get("thermal_watermark")
        if isinstance(post_th.get("thermal_watermark"), dict)
        else read_guard_thermal_watermark(guard, expected_policy=expected_policy)
    )
    thermal_warnings = diff_thermal_watermarks(
        pre_thermal_watermark, post_wm, expected_policy=expected_policy
    )
    if not thermal_warnings.get("evidence_integrity_ok"):
        err_str = ";".join(thermal_warnings.get("integrity_errors") or [str(thermal_warnings.get("reason") or "unknown")])
        reasons.append(f"thermal_watermark_integrity_failed:{err_str}")

    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "tri_id": {
            "host_attempt": host_attempt,
            "http_audit_uuid": http_audit_uuid,
            "server_resp_id": server_resp_id,
            "sha256_matched": sha256_matched,
            "server_terminal_observed": server_terminal_observed,
            "server_terminal_state": server_terminal_state,
            "correlated_requests_count": len(tri_records),
        },
        "cancel_receipt": cancel_receipt,
        "queue_empty": post_q,
        "thermal": post_th,
        "thermal_warnings": thermal_warnings,
    }

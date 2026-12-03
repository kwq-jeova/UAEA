"""Official Daily Guard binding, thermal recovery, queue-empty verification, and Tri-ID SSE/cancel helpers.

Shared by pilot.py (normal & rehearsal entries) and acceptance verification suites.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

EXPECTED_CG_COMPILATION_CONFIG: Dict[str, Any] = {
    "mode": 0,
    "cudagraph_mode": "FULL_DECODE_ONLY",
    "cudagraph_capture_sizes": [1],
}
EXPECTED_CONTEXT_LEN = 65536
EXPECTED_FIXED_KV_BYTES = 1073741824
RECOVERY_T_LIMIT_GT_C = 12.0
RECOVERY_CORE_LT_C = 80.0
MAX_THERMAL_AGE_S = 3.0
# Continuous-window thermal policy (mirrors guard.ps1):
#   instant hard limits: core >= 88C, T.Limit <= 0C, hw/sw slowdown, Guard stop_reason;
#   core >= 85C and T.Limit <= 5C are monotonic transient windows that Guard stops when sustained >= 15s.
HARD_CORE_GE_C = 88.0
TRANSIENT_CORE_GE_C = 85.0
SUSTAINED_CORE_GE_85C_WINDOW_S = 15.0
HARD_T_LIMIT_LE_C = 0.0
TRANSIENT_T_LIMIT_LE_C = 5.0
SUSTAINED_T_LIMIT_LE_5C_WINDOW_S = 15.0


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


def verify_ready_and_service_binding(
    guard: Path,
    cfg: Dict[str, Any],
    *,
    cmdline_fn: Callable[[int], Optional[List[str]]] = _read_proc_cmdline,
) -> Dict[str, Any]:
    """Verify official Guard ready.json & live service process bind run_id, PID, 65536, FULL_DECODE_ONLY/[1], 1 GiB KV."""
    manifest = json.loads((guard / "service/manifest.json").read_text(encoding="utf-8"))
    ready = json.loads((guard / "service/ready.json").read_text(encoding="utf-8"))
    exp_url = f"http://127.0.0.1:{cfg['port']}"
    if ready.get("ready") is not True:
        raise RuntimeError("guarded service ready.json is not ready")
    if ready.get("url") != exp_url or ready.get("model") != cfg["model"] or ready.get("context") != cfg["context"]:
        raise RuntimeError("wrong guarded service")
    if ready.get("run_id") != manifest.get("run_id"):
        raise RuntimeError("ready.json run_id disagrees with Guard manifest run_id")
    if ready.get("fixed_kv_bytes") != cfg.get("fixed_kv_bytes", EXPECTED_FIXED_KV_BYTES):
        raise RuntimeError("ready.json fixed_kv_bytes mismatch")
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
    if "--max-model-len" not in cmdline or cmdline[cmdline.index("--max-model-len") + 1] != str(cfg["context"]):
        raise RuntimeError("live service --max-model-len mismatch")
    if "--kv-cache-memory-bytes" not in cmdline or cmdline[cmdline.index("--kv-cache-memory-bytes") + 1] != str(cfg.get("fixed_kv_bytes", EXPECTED_FIXED_KV_BYTES)):
        raise RuntimeError("live service --kv-cache-memory-bytes mismatch")
    if "--compilation-config" not in cmdline:
        raise RuntimeError("live service missing --compilation-config")
    live_cc = json.loads(cmdline[cmdline.index("--compilation-config") + 1])
    if live_cc != EXPECTED_CG_COMPILATION_CONFIG:
        raise RuntimeError(f"live service --compilation-config mismatch: {live_cc}")

    return {
        "verified": True,
        "run_id": manifest["run_id"],
        "service_pid": spid,
        "context": cfg["context"],
        "fixed_kv_bytes": cfg.get("fixed_kv_bytes", EXPECTED_FIXED_KV_BYTES),
        "compilation_config": live_cc,
        "enforce_eager": False,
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
    tolerate_transient_tl_le5: bool = False,
) -> Dict[str, Any]:
    """Verify live Guard thermal-status.json bound to Guard run_id, fresh (<=3.0s), with advancing seq,
    and optionally recovered (T.Limit > 12C & core < 80C). Never returns thermal_ready=True on stale or static seq.

    tolerate_transient_tl_le5=False (default; strict pre-turn dispatch): any core >= 85C or T.Limit <= 5C
    fails immediately, and require_recovery=True strictly enforces core < 80C & T.Limit > 12C.
    tolerate_transient_tl_le5=True (post-turn closeout / in-flight liveness): while Guard has NOT published a
    stop_reason, transient 0C < T.Limit <= 5C or 85C <= core < 88C (hw/sw == 0) is tolerated in-flight and
    with require_recovery=True enters the bounded 60s recovery wait (core < 80C & T.Limit > 12C).
    core >= 88C, T.Limit <= 0C, hw/sw slowdown and any Guard stop_reason always fail immediately."""
    manifest = json.loads((guard / "service/manifest.json").read_text(encoding="utf-8"))
    run_id = manifest["run_id"]
    t0 = float(clock_fn())
    fresh_deadline = min(float(max_wait_s), float(max_age_s))
    initial_seq: Optional[int] = None
    last_seq: Optional[int] = None
    last_age_s: Optional[float] = None
    last_temp_c: Optional[float] = None
    last_tl_c: Optional[float] = None
    last_reason = "thermal_status_unavailable"
    transient_tl_le5_samples = 0
    transient_core_ge85_samples = 0

    def _policy_fields() -> Dict[str, Any]:
        if not tolerate_transient_tl_le5:
            return {}
        return {
            "transient_tl_le5_tolerated": True,
            "transient_tl_le5_samples": transient_tl_le5_samples,
            "transient_core_ge85_tolerated": True,
            "transient_core_ge85_samples": transient_core_ge85_samples,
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
        if st.get("stop_reason"):
            return _fail(f"guard_thermal_redline_active:{st.get('stop_reason')}")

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
        if hw not in (0, False) or sw not in (0, False):
            return _fail(f"guard_thermal_slowdown_active:hw={hw},sw={sw}")
        if tolerate_transient_tl_le5:
            if temp_c >= HARD_CORE_GE_C or tl_c <= HARD_T_LIMIT_LE_C:
                return _fail(f"guard_thermal_hard_redline:temp={temp_c}C,t_limit={tl_c}C")
            if tl_c <= TRANSIENT_T_LIMIT_LE_C:
                transient_tl_le5_samples += 1
            if temp_c >= TRANSIENT_CORE_GE_C:
                transient_core_ge85_samples += 1
        elif temp_c >= TRANSIENT_CORE_GE_C or tl_c <= TRANSIENT_T_LIMIT_LE_C:
            return _fail(f"guard_thermal_hard_redline:temp={temp_c}C,t_limit={tl_c}C")

        if not require_recovery or (tl_c > RECOVERY_T_LIMIT_GT_C and temp_c < RECOVERY_CORE_LT_C):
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
        last_reason = (
            f"thermal_recovery_timeout:temp={temp_c}C(need<{RECOVERY_CORE_LT_C}C),"
            f"t_limit={tl_c}C(need>{RECOVERY_T_LIMIT_GT_C}C)"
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
    cancel_fn: Optional[Callable[[str, Optional[str]], Dict[str, Any]]] = None,
    queue_verify_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    thermal_verify_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Post-turn closeout gate for normal pilot.py:
    1) Runs Tri-ID byte-SHA-256 correlation (host_attempt / http_audit_uuid / server_resp_id).
    2) On abnormal exit or missing server terminal, cancels ONLY captured server_resp_id (resp_*),
       preserving server_terminal_state='UNKNOWN' when absent.
    3) Independently verifies 2x strict /metrics queue-empty (kv==0.0) and fresh Guard thermal recovery.
       When Guard has not stopped (stop_reason is None), a transient T.Limit <= 5C enters the bounded 60s
       recovery wait (core < 80C & T.Limit > 12C) instead of failing immediately (v2.6)."""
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
        guard, max_wait_s=60.0, require_recovery=True, tolerate_transient_tl_le5=True))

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
    }

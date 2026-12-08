"""Protected 64K Bolt vLLM launcher service with fail-closed startup warmup gate.

Runs strictly under Guard supervision (`guard.ps1` -> `guard_ctl.py` -> `run-service.sh`).
Between `/health` + `/proc/<pid>/cmdline` verification and atomic publication of
`service/ready.json`, executes the sealed 2,771-token neutral warmup exactly once per
Guard `run_id`, guarded by pre- and post-warmup fresh advancing Guard thermal checks and
2x consecutive empty `/metrics` queue checks.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

EXPECTED_CG_CC: Dict[str, Any] = {
    "mode": 0,
    "cudagraph_mode": "FULL_DECODE_ONLY",
    "cudagraph_capture_sizes": [1],
}
MAMBA_SSM_BLOCK_SIZES: Dict[str, int] = {
    "bfloat16": 2112,
    "float32": 4160,
}
MAX_SUPPORTED_FIXED_KV_BYTES = 8 * (1 << 30)
MIN_FP32_SSM_FIXED_KV_BYTES = 2 * (1 << 30)


def resolve_service_cache_expectations(
    config: Dict[str, Any],
    *,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Resolve & strictly validate fixed KV, Mamba SSM dtype, and retention alignment."""
    fixed_kv = config.get("fixed_kv_bytes")
    if isinstance(fixed_kv, bool) or not isinstance(fixed_kv, int) or fixed_kv <= 0 or fixed_kv > MAX_SUPPORTED_FIXED_KV_BYTES:
        raise ValueError(f"Invalid fixed_kv_bytes in launch config: {fixed_kv!r}")

    env_map = os.environ if env is None else env
    allow_override = bool(config.get("allow_b1_dtype_env_override", False))

    dtype_raw = config.get("mamba_ssm_cache_dtype", "bfloat16")
    dtype_explicit = "mamba_ssm_cache_dtype" in config and config["mamba_ssm_cache_dtype"] is not None
    if allow_override and env_map.get("UAEA_B1_MAMBA_SSM_DTYPE"):
        dtype_raw = env_map["UAEA_B1_MAMBA_SSM_DTYPE"].strip()
        dtype_explicit = True
    if not isinstance(dtype_raw, str) or dtype_raw not in MAMBA_SSM_BLOCK_SIZES:
        raise ValueError(
            f"Unsupported mamba_ssm_cache_dtype {dtype_raw!r}; expected one of {sorted(MAMBA_SSM_BLOCK_SIZES)}"
        )
    block_size = MAMBA_SSM_BLOCK_SIZES[dtype_raw]

    if dtype_raw == "float32" and fixed_kv < MIN_FP32_SSM_FIXED_KV_BYTES:
        raise ValueError(
            f"mamba_ssm_cache_dtype='float32' requires fixed_kv_bytes >= {MIN_FP32_SSM_FIXED_KV_BYTES} for 64K context; got {fixed_kv}"
        )

    retention_raw: Any
    if allow_override and env_map.get("UAEA_B1_RETENTION_INTERVAL", "") != "":
        raw_str = env_map["UAEA_B1_RETENTION_INTERVAL"].strip()
        if not raw_str.isascii() or not raw_str.isdecimal():
            raise ValueError(f"Invalid UAEA_B1_RETENTION_INTERVAL: {raw_str!r}")
        retention_raw = int(raw_str)
    elif allow_override and env_map.get("UAEA_B1_MAMBA_SSM_DTYPE"):
        retention_raw = block_size
    elif "prefix_cache_retention_interval" in config and config["prefix_cache_retention_interval"] is not None:
        retention_raw = config["prefix_cache_retention_interval"]
    else:
        retention_raw = block_size

    if isinstance(retention_raw, bool) or not isinstance(retention_raw, int) or retention_raw < 0:
        raise ValueError(f"Invalid prefix_cache_retention_interval: {retention_raw!r}")
    if retention_raw != 0 and retention_raw % block_size != 0:
        raise ValueError(
            f"prefix_cache_retention_interval ({retention_raw}) is incompatible with "
            f"mamba_ssm_cache_dtype={dtype_raw!r} (must be 0 or divisible by {block_size})"
        )

    return {
        "fixed_kv_bytes": fixed_kv,
        "mamba_ssm_cache_dtype": dtype_raw,
        "mamba_ssm_cache_dtype_explicit": dtype_explicit,
        "prefix_cache_retention_interval": retention_raw,
        "scheduler_block_size": block_size,
    }
WARMUP_PAYLOAD_FILENAME = "startup-warmup-payload.json"
WARMUP_RECEIPT_FILENAME = "warmup-receipt.json"
THERMAL_READY_LOCK_FILENAME = "thermal-ready.lock"
THERMAL_CONTENDED_FILENAME = "thermal-status.contended.json"
READY_DECISION_FILENAME = "ready-decision.json"
EXPECTED_WARMUP_PAYLOAD_SHA256 = (
    "1875b273fbef6a06b06f6e7b9683401744a4a827ae9583dd60a145e0bd8018e9"
)
EXPECTED_WARMUP_PAYLOAD_BYTES = 15919
EXPECTED_WARMUP_INPUT_TOKENS = 2771
# Thermal separation of duties. Startup warmup intentionally keeps its own STRICTER single-sample gate:
# pre-/post-warmup admission requires a fresh (<=3.0s), advancing, same-run_id sample with core < 80C & T.Limit > 12C,
# and any single-sample T.Limit <= 5C / core >= 85C / hw-sw slowdown / Guard stop aborts warmup fail-closed.
# Normal runtime Guard (guard.ps1) uses owner-registered warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5.
STARTUP_WARMUP_THERMAL_POLICY_NOTE = (
    "startup warmup enforces its own stricter single-sample warmup gate (pre/post core < 80C & T.Limit > 12C, "
    "fresh advancing same-run_id sample; single-sample core >= 85C or T.Limit <= 5C aborts warmup); normal runtime "
    "uses owner-registered warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5 (zero single-point temp/T.Limit/sw stops; "
    "exact 60.0s rolling-window >= 30.0s backstop on T.Limit <= 0C, core >= 88C, or SW_THERMAL_SLOWDOWN plus instant Class I hw/stall/memory stops)"
)


class _GuardTerminated(RuntimeError):
    """Raised when Guard SIGTERM interrupts startup warmup."""


_DGG_MODULE = None


def _load_daily_guard_gate():
    """Load daily_guard_gate.py explicitly so python -I isolated mode always resolves it."""
    global _DGG_MODULE
    if _DGG_MODULE is not None:
        return _DGG_MODULE
    dgg_path = Path(__file__).resolve().parents[2] / "daily_guard_gate.py"
    if not dgg_path.is_file():
        raise RuntimeError(f"Missing daily_guard_gate.py at {dgg_path}")
    spec = importlib.util.spec_from_file_location("_uaea_service_daily_guard_gate", dgg_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load daily_guard_gate spec from {dgg_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _DGG_MODULE = mod
    return mod


def save_atomic_json(directory: Path, name: str, value: Any) -> Path:
    p = directory / name
    t = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp")
    t.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    t.replace(p)
    return p


def _try_reap_provably_dead_wsl_lock(lock_path: Path) -> bool:
    """Reap thermal-ready.lock ONLY if it parses as a WSL-owned lock whose PID is provably dead (ESRCH).
    NEVER reap a live holder by age, NEVER reap a cross-host Windows lock, and NEVER reap unparsed files."""
    try:
        st_before = os.stat(lock_path)
        raw = lock_path.read_text(encoding="utf-8")
        obj = json.loads(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(obj, dict):
        return False
    if obj.get("host") != "wsl":
        return False
    pid = obj.get("pid")
    token = obj.get("token")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not isinstance(token, str) or not token.strip():
        return False
    try:
        os.kill(pid, 0)
        return False  # Process is alive -> NEVER reap!
    except ProcessLookupError:
        pass  # ESRCH: owning WSL process is provably dead
    except PermissionError:
        return False  # Process exists under another user -> alive
    except OSError:
        return False
    # Re-verify inode + token immediately before unlinking so a brand-new successor lock is never deleted.
    try:
        st_after = os.stat(lock_path)
        obj_after = json.loads(lock_path.read_text(encoding="utf-8"))
        if (
            (st_after.st_dev, st_after.st_ino) == (st_before.st_dev, st_before.st_ino)
            and isinstance(obj_after, dict)
            and obj_after.get("token") == token
        ):
            lock_path.unlink(missing_ok=True)
            return True
    except (OSError, ValueError):
        return False
    return False


def _read_ready_decision_with_retry(decision_path: Path, *, max_wait_s: float = 0.05) -> Optional[Dict[str, Any]]:
    """Read an existing ready-decision.json (retrying briefly up to 50ms if Windows is still flushing bytes)."""
    deadline = time.monotonic() + float(max_wait_s)
    while True:
        try:
            raw = decision_path.read_text(encoding="utf-8")
            if raw.strip():
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return obj
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.005)


def _write_all_and_fsync(fd: int, raw: bytes) -> int:
    """Write all bytes on fd via a strict POSIX short-write loop and fsync before returning."""
    view = memoryview(raw)
    written = 0
    total = len(raw)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(f"short_write_zero_progress:written={written}/{total}")
        written += n
    if written != total:
        raise OSError(f"short_write_incomplete:written={written}/{total}")
    os.fsync(fd)
    return written


def _try_claim_ready_decision(
    out_dir: Path,
    payload: Dict[str, Any],
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """One-shot kernel-atomic decision claim on <run_dir>/ready-decision.json (O_CREAT | O_EXCL).

    Returns:
      - ("won", payload, None) ONLY after all len(raw) bytes are written in a POSIX short-write loop and fsynced.
      - ("already_exists", existing_obj_or_None, None) if ready-decision.json already existed.
      - ("write_failed", detail_dict, error_str) if short write / OSError / fsync failed; keeps claimed file on disk."""
    decision_path = out_dir / READY_DECISION_FILENAME
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    try:
        fd = os.open(str(decision_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return "already_exists", _read_ready_decision_with_retry(decision_path), None
    try:
        _write_all_and_fsync(fd, raw)
    except OSError as exc:
        err = f"{type(exc).__name__}:{exc}"
        return (
            "write_failed",
            {"path": str(decision_path), "expected_bytes": len(raw), "error": err},
            err,
        )
    finally:
        os.close(fd)
    return "won", payload, None


def _inspect_contended_thermal(out_dir: Path, expected_run_id: Optional[str]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Check whether guard.ps1 preserved a lock-contended thermal frame; any matching/unreadable contention fails closed."""
    contended_path = out_dir / THERMAL_CONTENDED_FILENAME
    if not contended_path.is_file():
        return None
    try:
        obj = json.loads(contended_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return (
            f"thermal_ready_guard_lock_contention:unreadable_contended_artifact:{type(exc).__name__}",
            {"path": str(contended_path), "unreadable": True},
        )
    if not isinstance(obj, dict):
        return (
            "thermal_ready_guard_lock_contention:invalid_contended_artifact",
            {"path": str(contended_path), "invalid": True},
        )
    c_run = obj.get("run_id")
    if expected_run_id is not None and isinstance(c_run, str) and c_run and c_run != expected_run_id:
        return None
    reason = (
        f"thermal_ready_guard_lock_contention:"
        f"seq={obj.get('seq')},sw={obj.get('sw_thermal_slowdown')},"
        f"warn_sw_samples={obj.get('warn_sw_samples')},"
        f"contention_count={obj.get('contention_count')}"
    )
    return reason, obj


@contextlib.contextmanager
def _acquire_thermal_ready_lock(
    out_dir: Path,
    *,
    timeout_s: float = 1.0,
    poll_s: float = 0.01,
):
    """Cross-OS token-owned atomic exclusive-create lock serializing guard.ps1 thermal-status.json publish
    against service.py's final warmup SW-latch check, warmup-receipt.json commit, and ready.json publish.

    Live-PID & token safety invariants:
    - NEVER reaps a live lock holder by age (nor cross-host Windows locks); only reaps provably dead WSL PIDs (ESRCH).
    - Release verifies BOTH (st_dev, st_ino) AND JSON owner token match this acquisition before unlinking."""
    lock_path = out_dir / THERMAL_READY_LOCK_FILENAME
    my_token = uuid.uuid4().hex
    owner_payload = json.dumps(
        {"token": my_token, "host": "wsl", "pid": os.getpid(), "created_utc": time.time()},
        separators=(",", ":"),
    ).encode("utf-8")
    deadline = time.monotonic() + float(timeout_s)
    acquired = False
    my_dev_ino: Optional[Tuple[int, int]] = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                st_fd = os.fstat(fd)
                my_dev_ino = (st_fd.st_dev, st_fd.st_ino)
                _write_all_and_fsync(fd, owner_payload)
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            if _try_reap_provably_dead_wsl_lock(lock_path):
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"thermal_ready_lock_timeout:{lock_path}")
            time.sleep(float(poll_s))
    try:
        yield lock_path
    finally:
        if acquired and my_dev_ino is not None:
            try:
                cur_st = os.stat(lock_path)
                cur_obj = json.loads(lock_path.read_text(encoding="utf-8"))
                if (
                    (cur_st.st_dev, cur_st.st_ino) == my_dev_ino
                    and isinstance(cur_obj, dict)
                    and cur_obj.get("token") == my_token
                ):
                    lock_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass


def sha256_bytes(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()
    assert len(h) == 64
    return h


def load_sealed_warmup_payload(payload_path: Path, expected_model: str) -> Tuple[bytes, str]:
    """Load sealed neutral warmup payload and fail closed on any byte/SHA-256/model mismatch."""
    if not payload_path.is_file():
        raise ValueError(f"warmup_payload_missing:{payload_path}")
    raw = payload_path.read_bytes()
    actual_sha = sha256_bytes(raw)
    if len(raw) != EXPECTED_WARMUP_PAYLOAD_BYTES:
        raise ValueError(
            f"warmup_payload_size_mismatch:got={len(raw)},expected={EXPECTED_WARMUP_PAYLOAD_BYTES}"
        )
    if actual_sha != EXPECTED_WARMUP_PAYLOAD_SHA256:
        raise ValueError(
            f"warmup_payload_sha256_mismatch:got={actual_sha},expected={EXPECTED_WARMUP_PAYLOAD_SHA256}"
        )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"warmup_payload_invalid_json:{type(exc).__name__}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("warmup_payload_not_object")
    if parsed.get("model") != expected_model:
        raise ValueError(
            f"warmup_payload_model_mismatch:got={parsed.get('model')!r},expected={expected_model!r}"
        )
    if parsed.get("stream") is not True:
        raise ValueError("warmup_payload_stream_not_true")
    return raw, actual_sha


def _inspect_guard_abort(
    out_dir: Path,
    service_dir: Path,
    run_id: Optional[str],
    proc: Any,
    terminated_flag: List[bool],
    *,
    baseline_warn_sw_samples: Optional[int] = None,
) -> Optional[str]:
    """Check whether Guard redline, cancel.json, SIGTERM, or vLLM exit has aborted warmup."""
    if terminated_flag and terminated_flag[0]:
        return _enrich_abort_with_thermal(out_dir, "guard_sigterm_during_warmup")
    if proc is not None and proc.poll() is not None:
        return _enrich_abort_with_thermal(out_dir, f"vllm_exited_during_warmup:rc={proc.returncode}")
    if (service_dir / "cancel.json").exists():
        return _enrich_abort_with_thermal(out_dir, "guard_cancel_during_warmup")
    th_path = out_dir / "thermal-status.json"
    if th_path.is_file():
        try:
            st = json.loads(th_path.read_text(encoding="utf-8"))
        except Exception:
            st = None
        if isinstance(st, dict):
            if run_id is not None and st.get("run_id") != run_id:
                return "guard_thermal_run_id_mismatch_during_warmup"
            stop_reason = st.get("stop_reason")
            if stop_reason:
                return f"guard_thermal_redline_during_warmup:{stop_reason}"
            hw = st.get("hw_thermal_slowdown")
            sw = st.get("sw_thermal_slowdown")
            if hw not in (None, 0, False) or sw not in (None, 0, False):
                return f"guard_thermal_slowdown_during_warmup:hw={hw},sw={sw}"
            if baseline_warn_sw_samples is not None:
                wsw = st.get("warn_sw_samples")
                if isinstance(wsw, bool) or not isinstance(wsw, int) or wsw < baseline_warn_sw_samples:
                    return (
                        f"guard_thermal_warn_sw_invalid_or_regressed_during_warmup:"
                        f"baseline={baseline_warn_sw_samples},actual={wsw!r}"
                    )
                if wsw > baseline_warn_sw_samples:
                    return (
                        f"startup_warmup_sw_thermal_slowdown_observed:"
                        f"pre_warn_sw={baseline_warn_sw_samples},post_warn_sw={wsw}"
                    )
            tc = st.get("gpu_temp_c")
            tl = st.get("gpu_t_limit_c")
            if (isinstance(tc, (int, float)) and not isinstance(tc, bool) and tc >= 85.0) or (
                isinstance(tl, (int, float)) and not isinstance(tl, bool) and tl <= 5.0
            ):
                return f"guard_thermal_hard_redline_during_warmup:temp={tc},t_limit={tl}"
    return None


def _enrich_abort_with_thermal(out_dir: Path, base_reason: str) -> str:
    th_path = out_dir / "thermal-status.json"
    if th_path.is_file():
        try:
            st = json.loads(th_path.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("stop_reason"):
                return f"{base_reason}:{st['stop_reason']}"
        except Exception:
            pass
    return base_reason


def _verify_pre_post_thermal_snapshot(
    out_dir: Path,
    run_id: str,
    *,
    min_seq: Optional[int],
    max_age_s: float,
    now_utc_fn: Callable[[], float],
    baseline_warn_sw_samples: Optional[int] = None,
) -> Dict[str, Any]:
    """Re-verify the latest thermal-status.json immediately after 2x queue-empty and strictly before POST."""
    dgg = _load_daily_guard_gate()
    th_path = out_dir / "thermal-status.json"
    base: Dict[str, Any] = {
        "thermal_ready": False,
        "run_id": run_id,
        "min_seq": min_seq,
        "observed_seq": None,
        "age_s": None,
        "gpu_temp_c": None,
        "gpu_t_limit_c": None,
        "recovery_ok": None,
        "warn_sw_samples": None,
        "stop_reason": None,
        "reason": None,
    }
    if not th_path.is_file():
        base["reason"] = "pre_post_thermal_status_missing"
        return base
    try:
        st = json.loads(th_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        base["reason"] = f"pre_post_thermal_status_unreadable:{type(exc).__name__}"
        return base
    if not isinstance(st, dict):
        base["reason"] = "pre_post_thermal_status_not_object"
        return base

    base["stop_reason"] = st.get("stop_reason")
    base["recovery_ok"] = st.get("recovery_ok")
    if st.get("run_id") != run_id:
        base["reason"] = "pre_post_thermal_run_id_mismatch"
        return base
    if st.get("stop_reason"):
        base["reason"] = f"pre_post_guard_thermal_redline_active:{st.get('stop_reason')}"
        return base
    if st.get("valid") is not True:
        base["reason"] = "pre_post_thermal_status_invalid"
        return base

    seq_raw = st.get("seq")
    seq = seq_raw if (isinstance(seq_raw, int) and not isinstance(seq_raw, bool) and seq_raw >= 1) else None
    base["observed_seq"] = seq
    if seq is None:
        base["reason"] = "pre_post_thermal_missing_seq"
        return base
    if min_seq is not None and seq < min_seq:
        base["reason"] = f"pre_post_thermal_seq_regressed:seq={seq}<min_seq={min_seq}"
        return base

    utc_v = dgg._finite_float(st.get("utc"))
    if utc_v is None:
        base["reason"] = "pre_post_thermal_missing_utc"
        return base
    age_s = round(float(now_utc_fn()) - utc_v, 3)
    base["age_s"] = age_s
    if age_s > float(max_age_s):
        base["reason"] = f"pre_post_thermal_stale:age_s={age_s}>{max_age_s}s"
        return base
    if age_s < -5.0:
        base["reason"] = f"pre_post_thermal_future_clock_skew:age_s={age_s}s"
        return base

    temp_c = dgg._finite_float(st.get("gpu_temp_c"))
    tl_c = dgg._finite_float(st.get("gpu_t_limit_c"))
    base["gpu_temp_c"] = temp_c
    base["gpu_t_limit_c"] = tl_c
    if temp_c is None or tl_c is None:
        base["reason"] = "pre_post_thermal_missing_temp_or_tlimit"
        return base

    hw = st.get("hw_thermal_slowdown")
    sw = st.get("sw_thermal_slowdown")
    if hw not in (0, False) or sw not in (0, False):
        base["reason"] = f"pre_post_guard_thermal_slowdown_active:hw={hw},sw={sw}"
        return base
    wsw = st.get("warn_sw_samples")
    base["warn_sw_samples"] = wsw
    if baseline_warn_sw_samples is not None:
        if isinstance(wsw, bool) or not isinstance(wsw, int) or wsw < baseline_warn_sw_samples:
            base["reason"] = (
                f"pre_post_thermal_warn_sw_invalid_or_regressed:"
                f"baseline={baseline_warn_sw_samples},actual={wsw!r}"
            )
            return base
        if wsw > baseline_warn_sw_samples:
            base["reason"] = (
                f"startup_warmup_sw_thermal_slowdown_observed:"
                f"pre_warn_sw={baseline_warn_sw_samples},post_warn_sw={wsw}"
            )
            return base
    if temp_c >= 85.0 or tl_c <= 5.0:
        base["reason"] = f"pre_post_guard_thermal_hard_redline:temp={temp_c}C,t_limit={tl_c}C"
        return base
    if "recovery_ok" in st and st.get("recovery_ok") is not True:
        base["reason"] = (
            f"pre_post_thermal_recovery_ok_false:temp={temp_c}C,t_limit={tl_c}C,recovery_ok={st.get('recovery_ok')!r}"
        )
        return base
    if not (tl_c > dgg.RECOVERY_T_LIMIT_GT_C and temp_c < dgg.RECOVERY_CORE_LT_C):
        base["reason"] = (
            f"pre_post_thermal_not_recovered:temp={temp_c}C(need<{dgg.RECOVERY_CORE_LT_C}C),"
            f"t_limit={tl_c}C(need>{dgg.RECOVERY_T_LIMIT_GT_C}C)"
        )
        return base

    base["thermal_ready"] = True
    return base


def _shutdown_connection_socket(conn: http.client.HTTPConnection) -> None:
    """Best-effort immediate unblock of a blocked HTTPConnection read/getresponse."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _default_read_cmdline(pid: int) -> List[str]:
    raw = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
    return [x for x in raw.split("\x00") if x]


def _default_check_gpu_idle() -> None:
    pids = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
        text=True,
        timeout=3,
    ).strip()
    if pids:
        raise RuntimeError("Existing GPU compute process; refusing simultaneous model load")


def run_startup_warmup(
    *,
    out_dir: Path,
    service_dir: Path,
    url: str,
    model: str,
    run_id: Optional[str],
    service_pid: int,
    proc: Any,
    payload_path: Path,
    warmup_timeout_s: float = 180.0,
    stream_poll_s: float = 0.5,
    thermal_max_wait_s: float = 60.0,
    thermal_max_age_s: float = 3.0,
    queue_max_wait_s: float = 30.0,
    queue_poll_interval_s: float = 1.0,
    clock_fn: Callable[[], float] = time.monotonic,
    now_utc_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    terminated_flag: Optional[List[bool]] = None,
    defer_success_receipt_write: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """Execute fail-closed startup warmup gate strictly once per Guard run_id.

    Always atomically writes `service/warmup-receipt.json` before returning (both on
    success and on failure) and returns `(receipt, receipt_sha256)`.
    """
    dgg = _load_daily_guard_gate()
    term_flag = terminated_flag if terminated_flag is not None else [False]
    failure_reasons: List[str] = []
    receipt: Dict[str, Any] = {
        "schema": "uaea.n1x.service_startup_warmup.v1",
        "ok": False,
        "run_id": run_id,
        "service_pid": service_pid,
        "model": model,
        "url": url,
        "payload_file": payload_path.name,
        "payload_bytes": None,
        "payload_sha256": None,
        "expected_payload_sha256": EXPECTED_WARMUP_PAYLOAD_SHA256,
        "expected_input_tokens": EXPECTED_WARMUP_INPUT_TOKENS,
        "thermal_policy_note": STARTUP_WARMUP_THERMAL_POLICY_NOTE,
        "pre_warmup_gate": None,
        "warmup_request": {
            "sent": False,
            "http_status": None,
            "server_resp_id": None,
            "observed_response_ids": [],
            "response_id_conflict": False,
            "server_terminal_observed": False,
            "server_terminal_event": None,
            "server_terminal_status": None,
            "terminal_events": [],
            "terminal_contradiction": False,
            "terminal_contradiction_reasons": [],
            "input_tokens": None,
            "usage": {},
            "wall_s": None,
            "utc_start": None,
            "utc_end": None,
            "error": None,
        },
        "post_warmup_gate": None,
        "failure_reasons": failure_reasons,
        "excluded_from_user_history_and_formal_denominator": True,
    }

    receipt_path = service_dir / WARMUP_RECEIPT_FILENAME

    # Single warmup per run_id guard: refuse duplicate execution without sending any request.
    if receipt_path.is_file():
        try:
            existing = json.loads(receipt_path.read_text(encoding="utf-8"))
        except Exception:
            existing = None
        if isinstance(existing, dict) and existing.get("run_id") == run_id:
            failure_reasons.append("duplicate_warmup_attempt_for_run_id")
            return receipt, sha256_bytes(receipt_path.read_bytes())

    def _finish() -> Tuple[Dict[str, Any], str]:
        receipt["ok"] = len(failure_reasons) == 0
        if receipt["ok"] and defer_success_receipt_write:
            draft_bytes = json.dumps(receipt, indent=2, ensure_ascii=False).encode("utf-8")
            return receipt, sha256_bytes(draft_bytes)
        written = save_atomic_json(service_dir, WARMUP_RECEIPT_FILENAME, receipt)
        return receipt, sha256_bytes(written.read_bytes())

    try:
        if not isinstance(run_id, str) or not run_id.strip():
            failure_reasons.append("missing_manifest_run_id")
            return _finish()

        try:
            payload_bytes, payload_sha = load_sealed_warmup_payload(payload_path, model)
            receipt["payload_bytes"] = len(payload_bytes)
            receipt["payload_sha256"] = payload_sha
        except ValueError as exc:
            failure_reasons.append(f"warmup_payload_integrity_failed:{exc}")
            return _finish()

        abort_reason = _inspect_guard_abort(out_dir, service_dir, run_id, proc, term_flag)
        if abort_reason:
            failure_reasons.append(abort_reason)
            return _finish()

        # 1. Pre-warmup gate: fresh advancing same-run_id thermal (strict sw=0) + 2x empty /metrics queue
        pre_th = dgg.verify_guard_thermal_ready(
            out_dir,
            max_wait_s=thermal_max_wait_s,
            require_recovery=True,
            require_seq_advance=True,
            max_age_s=thermal_max_age_s,
            clock_fn=clock_fn,
            now_utc_fn=now_utc_fn,
            sleep_fn=sleep_fn,
            fail_on_sw_slowdown=True,
        )
        pre_wm = (
            pre_th.get("thermal_watermark")
            if isinstance(pre_th.get("thermal_watermark"), dict)
            else dgg.read_guard_thermal_watermark(out_dir)
        )
        pre_warn_sw_samples = (
            pre_wm.get("warn_sw_samples")
            if (
                isinstance(pre_wm, dict)
                and pre_wm.get("valid") is True
                and not isinstance(pre_wm.get("warn_sw_samples"), bool)
                and isinstance(pre_wm.get("warn_sw_samples"), int)
            )
            else None
        )
        pre_q = dgg.verify_vllm_queue_empty_2x(
            url,
            max_wait_s=queue_max_wait_s,
            poll_interval_s=queue_poll_interval_s,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
        )
        # Re-verify latest same-run_id thermal-status.json strictly AFTER 2x queue-empty and BEFORE POST.
        pre_th_recheck = _verify_pre_post_thermal_snapshot(
            out_dir,
            run_id,
            min_seq=pre_th.get("observed_seq"),
            max_age_s=thermal_max_age_s,
            now_utc_fn=now_utc_fn,
            baseline_warn_sw_samples=pre_warn_sw_samples,
        )
        receipt["pre_warmup_gate"] = {
            "thermal": pre_th,
            "thermal_watermark": pre_wm,
            "queue_empty": pre_q,
            "thermal_recheck": pre_th_recheck,
        }

        if not pre_th.get("thermal_ready") or not pre_th.get("seq_advanced") or pre_th.get("run_id") != run_id:
            failure_reasons.append(f"pre_warmup_thermal_gate_failed:{pre_th.get('reason') or 'not_ready'}")
        elif pre_warn_sw_samples is None:
            failure_reasons.append("pre_warmup_thermal_watermark_invalid")
        if not pre_q.get("queue_empty_verified"):
            failure_reasons.append("pre_warmup_queue_empty_gate_failed")
        if not pre_th_recheck.get("thermal_ready"):
            failure_reasons.append(
                f"pre_warmup_thermal_recheck_failed:{pre_th_recheck.get('reason') or 'not_ready'}"
            )
        abort_reason = _inspect_guard_abort(
            out_dir, service_dir, run_id, proc, term_flag, baseline_warn_sw_samples=pre_warn_sw_samples
        )
        if abort_reason:
            failure_reasons.append(abort_reason)
        if failure_reasons:
            return _finish()

        # 2. Single warmup request via /v1/responses using chunk-safe read1() SSE parser
        parsed_url = urllib.parse.urlsplit(url)
        host = parsed_url.hostname or "127.0.0.1"
        port = parsed_url.port or 8003
        abort_holder: List[Optional[str]] = [None]

        def _abort_check() -> bool:
            if abort_holder[0] is not None:
                return True
            why = _inspect_guard_abort(
                out_dir, service_dir, run_id, proc, term_flag, baseline_warn_sw_samples=pre_warn_sw_samples
            )
            if why is not None:
                abort_holder[0] = why
                return True
            return False

        req_rec = receipt["warmup_request"]
        req_rec["utc_start"] = float(now_utc_fn())
        t0 = float(clock_fn())
        deadline = t0 + float(warmup_timeout_s)
        conn = http.client.HTTPConnection(host, port, timeout=float(warmup_timeout_s))
        watchdog_stop = threading.Event()
        watchdog_timed_out = [False]
        poll_interval = max(0.05, float(stream_poll_s))

        def _watchdog() -> None:
            while not watchdog_stop.wait(poll_interval):
                if _abort_check():
                    _shutdown_connection_socket(conn)
                    return
                if float(clock_fn()) >= deadline:
                    watchdog_timed_out[0] = True
                    _shutdown_connection_socket(conn)
                    return

        wd_thread = threading.Thread(target=_watchdog, daemon=True)
        wd_thread.start()
        try:
            req_rec["sent"] = True
            conn.request(
                "POST",
                "/v1/responses",
                body=payload_bytes,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            req_rec["http_status"] = resp.status
            tri = dgg.parse_sse_tri_id_stream(resp, abort_check_fn=_abort_check)
            usage = tri.get("usage") if isinstance(tri.get("usage"), dict) else {}
            req_rec["server_resp_id"] = tri.get("server_resp_id")
            req_rec["observed_response_ids"] = list(tri.get("observed_response_ids") or [])
            req_rec["response_id_conflict"] = bool(tri.get("response_id_conflict"))
            req_rec["server_terminal_observed"] = bool(tri.get("server_terminal_observed"))
            req_rec["server_terminal_event"] = tri.get("server_terminal_event")
            req_rec["server_terminal_status"] = tri.get("server_terminal_status")
            req_rec["terminal_events"] = list(tri.get("terminal_events") or [])
            req_rec["terminal_contradiction"] = bool(tri.get("terminal_contradiction"))
            req_rec["terminal_contradiction_reasons"] = list(tri.get("terminal_contradiction_reasons") or [])
            req_rec["usage"] = usage
            req_rec["input_tokens"] = usage.get("input_tokens")
        except _GuardTerminated:
            term_flag[0] = True
            why = _inspect_guard_abort(out_dir, service_dir, run_id, proc, term_flag) or "guard_sigterm_during_warmup"
            abort_holder[0] = why
            req_rec["error"] = why
            failure_reasons.append(why)
        except (TimeoutError, socket.timeout) as exc:
            req_rec["error"] = f"{type(exc).__name__}:{exc}"
            failure_reasons.append("warmup_request_timeout")
        except (http.client.HTTPException, OSError) as exc:
            if watchdog_timed_out[0]:
                req_rec["error"] = "TimeoutError:warmup_stream_timeout"
                failure_reasons.append("warmup_request_timeout")
            elif abort_holder[0] is not None:
                req_rec["error"] = abort_holder[0]
            else:
                req_rec["error"] = f"{type(exc).__name__}:{exc}"
                failure_reasons.append(f"warmup_stream_transport_error:{type(exc).__name__}")
        finally:
            watchdog_stop.set()
            wd_thread.join(timeout=2.0)
            req_rec["wall_s"] = round(float(clock_fn()) - t0, 3)
            req_rec["utc_end"] = float(now_utc_fn())
            try:
                conn.close()
            except Exception:
                pass

        if watchdog_timed_out[0] and "warmup_request_timeout" not in failure_reasons:
            req_rec["error"] = req_rec["error"] or "TimeoutError:warmup_stream_timeout"
            failure_reasons.append("warmup_request_timeout")
        if abort_holder[0] is not None and abort_holder[0] not in failure_reasons:
            failure_reasons.append(abort_holder[0])
        post_stream_abort = _inspect_guard_abort(
            out_dir, service_dir, run_id, proc, term_flag, baseline_warn_sw_samples=pre_warn_sw_samples
        )
        if post_stream_abort and post_stream_abort not in failure_reasons:
            failure_reasons.append(post_stream_abort)

        if not failure_reasons:
            if req_rec["http_status"] != 200:
                failure_reasons.append(f"warmup_http_status_not_200:{req_rec['http_status']}")
            if not dgg.is_valid_server_resp_id(req_rec["server_resp_id"]):
                failure_reasons.append(f"warmup_invalid_server_resp_id:{req_rec['server_resp_id']!r}")
            if req_rec["response_id_conflict"]:
                failure_reasons.append(
                    f"warmup_response_id_conflict:ids={req_rec['observed_response_ids']}"
                )
            if req_rec["terminal_contradiction"]:
                detail = ";".join(req_rec["terminal_contradiction_reasons"]) or "contradictory_terminal"
                failure_reasons.append(f"warmup_terminal_contradiction:{detail}")
            if (
                not req_rec["server_terminal_observed"]
                or req_rec["server_terminal_event"] != "response.completed"
                or req_rec["server_terminal_status"] != "completed"
            ):
                failure_reasons.append(
                    f"warmup_missing_server_completed:observed={req_rec['server_terminal_observed']},"
                    f"event={req_rec['server_terminal_event']!r},status={req_rec['server_terminal_status']!r}"
                )
            inp_toks = req_rec["input_tokens"]
            if type(inp_toks) is not int or inp_toks != EXPECTED_WARMUP_INPUT_TOKENS:
                failure_reasons.append(
                    f"warmup_input_tokens_mismatch:got={inp_toks!r},expected={EXPECTED_WARMUP_INPUT_TOKENS}"
                )

        if failure_reasons:
            return _finish()

        # 3. Post-warmup gate: 2x empty /metrics queue + fresh advancing same-run_id thermal (strict sw=0 + monotonic latch)
        post_q = dgg.verify_vllm_queue_empty_2x(
            url,
            max_wait_s=queue_max_wait_s,
            poll_interval_s=queue_poll_interval_s,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
        )
        post_th = dgg.verify_guard_thermal_ready(
            out_dir,
            max_wait_s=thermal_max_wait_s,
            require_recovery=True,
            require_seq_advance=True,
            max_age_s=thermal_max_age_s,
            clock_fn=clock_fn,
            now_utc_fn=now_utc_fn,
            sleep_fn=sleep_fn,
            fail_on_sw_slowdown=True,
        )
        post_wm = (
            post_th.get("thermal_watermark")
            if isinstance(post_th.get("thermal_watermark"), dict)
            else dgg.read_guard_thermal_watermark(out_dir)
        )
        wm_diff = dgg.diff_thermal_watermarks(pre_wm, post_wm)
        receipt["post_warmup_gate"] = {
            "thermal": post_th,
            "thermal_watermark": post_wm,
            "thermal_warnings": wm_diff,
            "queue_empty": post_q,
        }

        if not post_q.get("queue_empty_verified"):
            failure_reasons.append("post_warmup_queue_empty_gate_failed")
        if not post_th.get("thermal_ready") or not post_th.get("seq_advanced") or post_th.get("run_id") != run_id:
            failure_reasons.append(f"post_warmup_thermal_gate_failed:{post_th.get('reason') or 'not_ready'}")
        if not wm_diff.get("evidence_integrity_ok"):
            err_str = ";".join(wm_diff.get("integrity_errors") or [str(wm_diff.get("reason") or "unknown")])
            failure_reasons.append(f"post_warmup_thermal_watermark_integrity_failed:{err_str}")
        elif (
            wm_diff.get("delta_warn_sw_samples", 0) > 0
            or wm_diff.get("delta_max_sw_rolling60_s", 0.0) > 0.0
            or (post_th.get("transient_sw_slowdown_samples") or 0) > 0
        ):
            post_wsw = post_wm.get("warn_sw_samples") if isinstance(post_wm, dict) else None
            failure_reasons.append(
                f"startup_warmup_sw_thermal_slowdown_observed:"
                f"pre_warn_sw={pre_warn_sw_samples},post_warn_sw={post_wsw},"
                f"delta_warn_sw={wm_diff.get('delta_warn_sw_samples')},"
                f"max_sw_rolling60_s={wm_diff.get('max_sw_rolling60_s')}"
            )
        final_abort = _inspect_guard_abort(
            out_dir, service_dir, run_id, proc, term_flag, baseline_warn_sw_samples=pre_warn_sw_samples
        )
        if final_abort and final_abort not in failure_reasons:
            failure_reasons.append(final_abort)
        return _finish()
    except _GuardTerminated:
        term_flag[0] = True
        why = _inspect_guard_abort(out_dir, service_dir, run_id, proc, term_flag) or "guard_sigterm_during_warmup"
        if why not in failure_reasons:
            failure_reasons.append(why)
        return _finish()


def run_service(
    out_dir: Path,
    case: str,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    serve_args_path: Optional[Path] = None,
    payload_path: Optional[Path] = None,
    gpu_check_fn: Callable[[], None] = _default_check_gpu_idle,
    validate_model_shards: bool = True,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    cmdline_fn: Callable[[int], List[str]] = _default_read_cmdline,
    health_timeout_s: float = 900.0,
    health_poll_s: float = 1.0,
    warmup_timeout_s: float = 180.0,
    stream_poll_s: float = 0.5,
    thermal_max_wait_s: float = 60.0,
    thermal_max_age_s: float = 3.0,
    queue_max_wait_s: float = 30.0,
    queue_poll_interval_s: float = 1.0,
    clock_fn: Callable[[], float] = time.monotonic,
    now_utc_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    smoke_sleep_s: float = 100.0,
    on_ready_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    before_ready_publish_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    inside_ready_lock_fn: Optional[Callable[[Path], None]] = None,
    before_ready_decision_fn: Optional[Callable[[Path], None]] = None,
    ready_lock_timeout_s: float = 1.0,
) -> int:
    """Formal Guard-supervised service entrypoint."""
    launch_dir = Path(__file__).resolve().parent
    config = cfg if cfg is not None else json.loads((launch_dir / "config.json").read_text(encoding="utf-8"))
    root = Path(config["linux_root"]).resolve()
    out = out_dir.resolve()
    assert out.is_relative_to(root / "records") and out.is_dir()
    assert case in ("service", "guard_smoke_limit", "guard_smoke_stale")
    service_dir = out / case

    if case != "service":
        child = subprocess.Popen([sys.executable, "-B", "-c", f"import time; time.sleep({float(smoke_sleep_s)})"])
        try:
            save_atomic_json(
                service_dir,
                "phase.json",
                {"ready": True, "simulation": True, "pid": os.getpid(), "child": child.pid},
            )
            sleep_fn(smoke_sleep_s)
            return 0
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)

    lock_path = root / "launch/service.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = lock_path.open("a")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        url = "http://127.0.0.1:" + str(config["port"])
        for port in (*config["conflicting_ports"], config["port"]):
            with socket.socket() as s:
                s.settimeout(1)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError(f"Port {port} occupied; refusing simultaneous service")
        gpu_check_fn()

        cache_exp = resolve_service_cache_expectations(config)
        exp_dtype = cache_exp["mamba_ssm_cache_dtype"]
        exp_retention = cache_exp["prefix_cache_retention_interval"]
        if serve_args_path is not None:
            args_file = serve_args_path
        elif config.get("allow_b1_dtype_env_override") and exp_dtype == "float32":
            args_file = launch_dir / "bolt-serve-args.fp32.json"
        else:
            args_file = launch_dir / "bolt-serve-args.json"
        args = list(json.loads(args_file.read_text(encoding="utf-8")))
        if config.get("allow_b1_dtype_env_override") and os.environ.get("UAEA_B1_RETENTION_INTERVAL", "") != "":
            idx_ret = args.index("--prefix-cache-retention-interval")
            args[idx_ret + 1] = str(exp_retention)
        assert "--exclude-tools-when-tool-choice-none" in args
        assert "--enforce-eager" not in args, "Official 64K CG launch must not pass --enforce-eager"
        assert "--compilation-config" in args, "Missing --compilation-config"
        assert json.loads(args[args.index("--compilation-config") + 1]) == EXPECTED_CG_CC
        assert args[args.index("--kv-cache-memory-bytes") + 1] == str(cache_exp["fixed_kv_bytes"])
        assert args[args.index("--max-model-len") + 1] == str(config["context"])
        assert "--enable-prefix-caching" in args and "--no-enable-prefix-caching" not in args, "Expected --enable-prefix-caching"
        assert "--mamba-cache-mode" in args and args[args.index("--mamba-cache-mode") + 1] == "align", "Expected --mamba-cache-mode align"
        if "--mamba-ssm-cache-dtype" in args or cache_exp["mamba_ssm_cache_dtype_explicit"]:
            assert "--mamba-ssm-cache-dtype" in args and args[args.index("--mamba-ssm-cache-dtype") + 1] == exp_dtype, (
                f"Expected --mamba-ssm-cache-dtype {exp_dtype}"
            )
        assert "--prefix-cache-retention-interval" in args and args[args.index("--prefix-cache-retention-interval") + 1] == str(exp_retention), (
            f"Expected --prefix-cache-retention-interval {exp_retention}"
        )
        if validate_model_shards:
            model_dir = Path(args[0])
            index = json.loads((model_dir / "model.safetensors.index.json").read_text(encoding="utf-8"))
            shards = set(index["weight_map"].values())
            assert len(shards) == 90 and all(
                (model_dir / f).is_file() and (model_dir / f).stat().st_size > 0 for f in shards
            )

        cmd = [str(root / "venv/bin/vllm"), "serve", *args]
        with (out / "model-attempt.json").open("x", encoding="utf-8") as f:
            json.dump({"utc": now_utc_fn(), "command": cmd, "retry": False}, f, indent=2)

        started = float(clock_fn())
        p = None
        terminated_flag = [False]
        prev_sigterm = None
        is_main_thread = threading.current_thread() is threading.main_thread()

        def _handle_sigterm(signum, frame):
            terminated_flag[0] = True
            raise _GuardTerminated("SIGTERM received during startup")

        try:
            with (service_dir / "vllm.stdout.log").open("w", encoding="utf-8") as out_f, (
                service_dir / "vllm.stderr.log"
            ).open("w", encoding="utf-8") as err_f:
                p = popen_fn(cmd, stdout=out_f, stderr=err_f)
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline = float(clock_fn()) + float(health_timeout_s)
            while p.poll() is None:
                try:
                    with client.open(url + "/health", timeout=1) as response:
                        if response.status == 200:
                            break
                except (OSError, ValueError):
                    pass
                if float(clock_fn()) > deadline:
                    raise TimeoutError("Service readiness timeout; no retry")
                sleep_fn(health_poll_s)
            if p.poll() is not None:
                raise RuntimeError(f"vLLM exited before readiness: {p.returncode}")

            manifest_run_id = (
                json.loads((service_dir / "manifest.json").read_text(encoding="utf-8")).get("run_id")
                if (service_dir / "manifest.json").is_file()
                else None
            )
            live_cmd = cmdline_fn(p.pid)
            assert "--enforce-eager" not in live_cmd
            live_cc = json.loads(live_cmd[live_cmd.index("--compilation-config") + 1])
            assert live_cc == EXPECTED_CG_CC
            assert live_cmd[live_cmd.index("--max-model-len") + 1] == str(config["context"])
            assert live_cmd[live_cmd.index("--kv-cache-memory-bytes") + 1] == str(cache_exp["fixed_kv_bytes"])
            assert "--enable-prefix-caching" in live_cmd and "--no-enable-prefix-caching" not in live_cmd
            assert "--mamba-cache-mode" in live_cmd and live_cmd[live_cmd.index("--mamba-cache-mode") + 1] == "align"
            if "--mamba-ssm-cache-dtype" in live_cmd or cache_exp["mamba_ssm_cache_dtype_explicit"]:
                assert "--mamba-ssm-cache-dtype" in live_cmd and live_cmd[live_cmd.index("--mamba-ssm-cache-dtype") + 1] == exp_dtype
            assert "--prefix-cache-retention-interval" in live_cmd and live_cmd[live_cmd.index("--prefix-cache-retention-interval") + 1] == str(exp_retention)

            if is_main_thread:
                prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            try:
                warmup_receipt, warmup_receipt_sha256 = run_startup_warmup(
                    out_dir=out,
                    service_dir=service_dir,
                    url=url,
                    model=config["model"],
                    run_id=manifest_run_id,
                    service_pid=p.pid,
                    proc=p,
                    payload_path=payload_path or (launch_dir / WARMUP_PAYLOAD_FILENAME),
                    warmup_timeout_s=warmup_timeout_s,
                    stream_poll_s=stream_poll_s,
                    thermal_max_wait_s=thermal_max_wait_s,
                    thermal_max_age_s=thermal_max_age_s,
                    queue_max_wait_s=queue_max_wait_s,
                    queue_poll_interval_s=queue_poll_interval_s,
                    clock_fn=clock_fn,
                    now_utc_fn=now_utc_fn,
                    sleep_fn=sleep_fn,
                    terminated_flag=terminated_flag,
                    defer_success_receipt_write=True,
                )
            finally:
                if is_main_thread and prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                    prev_sigterm = None

            if not warmup_receipt.get("ok"):
                reasons_str = ", ".join(warmup_receipt.get("failure_reasons") or ["unknown"])
                raise RuntimeError(f"Startup warmup failed closed (ready.json not published): {reasons_str}")

            if before_ready_publish_fn is not None:
                before_ready_publish_fn(warmup_receipt)

            # Serialize final SW-latch check, final warmup-receipt.json commit, and ready.json publish
            # under the cross-OS thermal-ready.lock shared with guard.ps1's thermal-status.json publish.
            dgg = _load_daily_guard_gate()
            pre_wm = (
                warmup_receipt.get("pre_warmup_gate", {}).get("thermal_watermark")
                if isinstance(warmup_receipt.get("pre_warmup_gate"), dict)
                else None
            )
            pre_warn_sw_samples = (
                pre_wm.get("warn_sw_samples")
                if (
                    isinstance(pre_wm, dict)
                    and pre_wm.get("valid") is True
                    and not isinstance(pre_wm.get("warn_sw_samples"), bool)
                    and isinstance(pre_wm.get("warn_sw_samples"), int)
                )
                else None
            )
            def _fail_ready_publish(
                latch_reasons_list: List[str],
                *,
                locked_flag: bool,
                seq_val: Optional[int] = None,
                wm_val: Optional[Dict[str, Any]] = None,
                diff_val: Optional[Dict[str, Any]] = None,
                contended_val: Optional[Dict[str, Any]] = None,
                decision_val: Optional[Dict[str, Any]] = None,
                claim_reject_decision: bool = True,
            ) -> None:
                if claim_reject_decision:
                    _try_claim_ready_decision(
                        out,
                        {
                            "schema": "uaea.n1x.ready_decision.v1",
                            "decision": "reject_latch",
                            "host": "wsl",
                            "run_id": manifest_run_id,
                            "seq": seq_val,
                            "reason": latch_reasons_list[0] if latch_reasons_list else "unknown",
                            "decided_at_utc": time.time(),
                        },
                    )
                post_gate_local = warmup_receipt.setdefault("post_warmup_gate", {})
                warmup_receipt["ok"] = False
                for r_item in latch_reasons_list:
                    if r_item not in warmup_receipt["failure_reasons"]:
                        warmup_receipt["failure_reasons"].append(r_item)
                latch_entry: Dict[str, Any] = {
                    "ok": False,
                    "locked": locked_flag,
                    "seq": seq_val,
                    "reason": latch_reasons_list[0] if latch_reasons_list else "unknown",
                    "reasons": list(latch_reasons_list),
                    "thermal_watermark": wm_val,
                    "thermal_warnings": diff_val,
                }
                if contended_val is not None:
                    latch_entry["contended_frame"] = contended_val
                if decision_val is not None:
                    latch_entry["ready_decision"] = decision_val
                post_gate_local["ready_publish_latch"] = latch_entry
                try:
                    save_atomic_json(service_dir, WARMUP_RECEIPT_FILENAME, warmup_receipt)
                except OSError:
                    pass
                reasons_str = ", ".join(warmup_receipt.get("failure_reasons") or ["unknown"])
                raise RuntimeError(f"Startup warmup failed closed (ready.json not published): {reasons_str}")

            try:
                lock_cm = _acquire_thermal_ready_lock(out, timeout_s=ready_lock_timeout_s)
                lock_cm.__enter__()
            except TimeoutError:
                _fail_ready_publish(["thermal_ready_lock_timeout"], locked_flag=False)
                raise  # unreachable

            lock_exc: Any = (None, None, None)
            try:
                if inside_ready_lock_fn is not None:
                    inside_ready_lock_fn(out)

                latch_reasons: List[str] = []
                final_wm: Optional[Dict[str, Any]] = None
                final_diff: Optional[Dict[str, Any]] = None
                final_seq: Optional[int] = None
                contended_obj: Optional[Dict[str, Any]] = None

                contended_pre = _inspect_contended_thermal(out, manifest_run_id)
                if contended_pre is not None:
                    c_reason, contended_obj = contended_pre
                    latch_reasons.append(c_reason)

                th_path = out / "thermal-status.json"
                st_final: Any = None
                if not th_path.is_file():
                    latch_reasons.append("ready_publish_thermal_status_missing")
                else:
                    try:
                        st_final = json.loads(th_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as exc:
                        latch_reasons.append(f"ready_publish_thermal_status_unreadable:{type(exc).__name__}")
                if isinstance(st_final, dict):
                    final_seq = st_final.get("seq")
                    if manifest_run_id is not None and st_final.get("run_id") != manifest_run_id:
                        latch_reasons.append("ready_publish_thermal_run_id_mismatch")
                    if st_final.get("valid") is not True:
                        latch_reasons.append("ready_publish_thermal_status_invalid")
                    if st_final.get("stop_reason"):
                        latch_reasons.append(f"guard_thermal_redline_at_ready_publish:{st_final.get('stop_reason')}")
                    hw_f = st_final.get("hw_thermal_slowdown")
                    sw_f = st_final.get("sw_thermal_slowdown")
                    if hw_f not in (0, False):
                        latch_reasons.append(f"guard_thermal_hw_slowdown_at_ready_publish:hw={hw_f}")
                    if sw_f not in (0, False):
                        latch_reasons.append(
                            f"startup_warmup_sw_thermal_slowdown_observed:"
                            f"stage=ready_publish,sw={sw_f},pre_warn_sw={pre_warn_sw_samples},"
                            f"post_warn_sw={st_final.get('warn_sw_samples')!r}"
                        )
                    tc_f = dgg._finite_float(st_final.get("gpu_temp_c"))
                    tl_f = dgg._finite_float(st_final.get("gpu_t_limit_c"))
                    if (tc_f is not None and tc_f >= 85.0) or (tl_f is not None and tl_f <= 5.0):
                        latch_reasons.append(f"guard_thermal_hard_redline_at_ready_publish:temp={tc_f},t_limit={tl_f}")
                    final_wm = dgg.extract_thermal_watermark(st_final)
                    final_diff = dgg.diff_thermal_watermarks(pre_wm, final_wm)
                    if not final_diff.get("evidence_integrity_ok"):
                        err_str = ";".join(
                            final_diff.get("integrity_errors") or [str(final_diff.get("reason") or "unknown")]
                        )
                        latch_reasons.append(f"ready_publish_thermal_watermark_integrity_failed:{err_str}")
                    elif (
                        final_diff.get("delta_warn_sw_samples", 0) > 0
                        or final_diff.get("delta_max_sw_rolling60_s", 0.0) > 0.0
                    ):
                        msg = (
                            f"startup_warmup_sw_thermal_slowdown_observed:"
                            f"stage=ready_publish,pre_warn_sw={pre_warn_sw_samples},"
                            f"post_warn_sw={final_wm.get('warn_sw_samples')},"
                            f"delta_warn_sw={final_diff.get('delta_warn_sw_samples')},"
                            f"max_sw_rolling60_s={final_diff.get('max_sw_rolling60_s')}"
                        )
                        if not any("startup_warmup_sw_thermal_slowdown_observed" in r for r in latch_reasons):
                            latch_reasons.append(msg)
                elif not latch_reasons:
                    latch_reasons.append("ready_publish_thermal_status_not_object")

                locked_abort = _inspect_guard_abort(
                    out,
                    service_dir,
                    manifest_run_id,
                    p,
                    terminated_flag,
                    baseline_warn_sw_samples=pre_warn_sw_samples,
                )
                if locked_abort and not any(locked_abort in r for r in latch_reasons):
                    if not (
                        "startup_warmup_sw_thermal_slowdown_observed" in locked_abort
                        and any("startup_warmup_sw_thermal_slowdown_observed" in r for r in latch_reasons)
                    ):
                        latch_reasons.append(locked_abort)

                if latch_reasons:
                    _fail_ready_publish(
                        latch_reasons,
                        locked_flag=True,
                        seq_val=final_seq,
                        wm_val=final_wm,
                        diff_val=final_diff,
                        contended_val=contended_obj,
                    )

                # Prepare candidate ok=True receipt in memory ONLY; do NOT persist warmup-receipt.json
                # or ready.json until this call linearly wins the one-shot O_CREAT|O_EXCL ready-decision.json!
                post_gate = warmup_receipt.setdefault("post_warmup_gate", {})
                post_gate["ready_publish_latch"] = {
                    "ok": True,
                    "locked": True,
                    "seq": final_seq,
                    "decision": "allow_ready",
                    "decision_file": READY_DECISION_FILENAME,
                    "reason": None,
                    "reasons": [],
                    "thermal_watermark": final_wm,
                    "thermal_warnings": final_diff,
                }
                candidate_receipt_text = json.dumps(warmup_receipt, indent=2, ensure_ascii=False)
                warmup_receipt_sha256 = sha256_bytes(candidate_receipt_text.encode("utf-8"))

                if before_ready_decision_fn is not None:
                    before_ready_decision_fn(out)

                # SINGLE ONE-SHOT ATOMIC LINEARIZATION POINT shared with guard.ps1's CreateNew reject_contention!
                decision_payload = {
                    "schema": "uaea.n1x.ready_decision.v1",
                    "decision": "allow_ready",
                    "host": "wsl",
                    "run_id": manifest_run_id,
                    "seq": final_seq,
                    "warmup_receipt_sha256": warmup_receipt_sha256,
                    "decided_at_utc": time.time(),
                }
                claim_status, existing_decision, write_err = _try_claim_ready_decision(out, decision_payload)
                if claim_status == "write_failed":
                    _fail_ready_publish(
                        [f"ready_decision_short_write:{write_err}"],
                        locked_flag=True,
                        seq_val=final_seq,
                        wm_val=final_wm,
                        diff_val=final_diff,
                        decision_val=existing_decision,
                        claim_reject_decision=False,
                    )
                if claim_status != "won":
                    contended_after = _inspect_contended_thermal(out, manifest_run_id)
                    c_obj_after = contended_after[1] if contended_after is not None else None
                    dec_kind = (
                        existing_decision.get("decision")
                        if isinstance(existing_decision, dict)
                        else "unknown_existing_decision"
                    )
                    dec_seq = existing_decision.get("seq") if isinstance(existing_decision, dict) else None
                    dec_sw = (
                        existing_decision.get("sw_thermal_slowdown")
                        if isinstance(existing_decision, dict)
                        else None
                    )
                    dec_wsw = (
                        existing_decision.get("warn_sw_samples")
                        if isinstance(existing_decision, dict)
                        else None
                    )
                    _fail_ready_publish(
                        [
                            f"thermal_ready_guard_lock_contention_decision:"
                            f"decision={dec_kind},seq={dec_seq},sw={dec_sw},warn_sw_samples={dec_wsw}"
                        ],
                        locked_flag=True,
                        seq_val=final_seq,
                        wm_val=final_wm,
                        diff_val=final_diff,
                        contended_val=c_obj_after,
                        decision_val=existing_decision,
                        claim_reject_decision=False,
                    )

                # Service linearly won ready-decision.json -> commit final ok=True receipt & ready.json atomically!
                receipt_p = service_dir / WARMUP_RECEIPT_FILENAME
                receipt_tmp = receipt_p.with_name(
                    f".{receipt_p.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
                )
                receipt_tmp.write_text(candidate_receipt_text, encoding="utf-8")
                receipt_tmp.replace(receipt_p)
                assert sha256_bytes(receipt_p.read_bytes()) == warmup_receipt_sha256

                ready_payload = {
                    "ready": True,
                    "model": config["model"],
                    "url": url,
                    "context": config["context"],
                    "fixed_kv_bytes": cache_exp["fixed_kv_bytes"],
                    "mamba_ssm_cache_dtype": exp_dtype,
                    "prefix_cache_retention_interval": exp_retention,
                    "compilation_config": live_cc,
                    "enforce_eager": False,
                    "run_id": manifest_run_id,
                    "service_pid": p.pid,
                    "verified_cmdline_args": {
                        "max_model_len": config["context"],
                        "kv_cache_memory_bytes": cache_exp["fixed_kv_bytes"],
                        "mamba_ssm_cache_dtype": exp_dtype,
                        "prefix_cache_retention_interval": exp_retention,
                        "compilation_config": live_cc,
                        "enforce_eager": False,
                    },
                    "warmup": {
                        "completed": True,
                        "receipt_file": WARMUP_RECEIPT_FILENAME,
                        "receipt_sha256": warmup_receipt_sha256,
                        "payload_sha256": warmup_receipt["payload_sha256"],
                        "server_resp_id": warmup_receipt["warmup_request"]["server_resp_id"],
                        "server_terminal_status": warmup_receipt["warmup_request"]["server_terminal_status"],
                        "input_tokens": warmup_receipt["warmup_request"]["input_tokens"],
                        "wall_s": warmup_receipt["warmup_request"]["wall_s"],
                    },
                    "seconds": float(clock_fn()) - started,
                }
                save_atomic_json(service_dir, "ready.json", ready_payload)
            except BaseException:
                lock_exc = sys.exc_info()
                raise
            finally:
                lock_cm.__exit__(*lock_exc)
            print("READY", url, config["model"], flush=True)
            if on_ready_fn is not None:
                on_ready_fn(ready_payload)
            code = p.wait()
            save_atomic_json(service_dir, "outcome.json", {"exit_code": code, "seconds": float(clock_fn()) - started})
            return int(code)
        finally:
            if is_main_thread and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=3)
    finally:
        lock.close()


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        raise SystemExit("Usage: service.py <OUT_DIR> <CASE>")
    return run_service(Path(args[0]), args[1])


if __name__ == "__main__":
    raise SystemExit(main())

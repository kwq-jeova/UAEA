"""Pure-CPU verification suite for formal Route B startup warmup wiring in bolt-64k-launch.

Exercises the formal startup entrypoint (`bolt-64k-launch/isolated-launch/service.py`),
`launcher_service.py`, `guard_ctl.py`, `guard.ps1` structural contracts, and `daily_guard_gate.py`
strictly over loopback fake HTTP transports (ephemeral `127.0.0.1:0` ports; NEVER `:8003`,
ZERO live GPU launches, ZERO mutations to `real-user/` or sealed archives).
"""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import patch

DAILY_DIR = Path(__file__).resolve().parent
LAUNCH_DIR = DAILY_DIR / "bolt-64k-launch" / "isolated-launch"
SERVICE_PY = LAUNCH_DIR / "service.py"
GUARD_PS1 = LAUNCH_DIR / "guard.ps1"
GUARD_CTL_PY = LAUNCH_DIR / "guard_ctl.py"
START_SH = DAILY_DIR / "bolt-64k-launch" / "start.sh"
PAYLOAD_PATH = LAUNCH_DIR / "startup-warmup-payload.json"

if str(DAILY_DIR) not in sys.path:
    sys.path.insert(0, str(DAILY_DIR))

import daily_guard_gate as dgg  # noqa: E402
import launcher_service  # noqa: E402


def _load_service_module():
    spec = importlib.util.spec_from_file_location("_test_bolt_isolated_service", SERVICE_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


svc_mod = _load_service_module()


def _atomic_write_json(path: Path, obj: Any) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


class _ThermalTicker:
    """Background fixture emulating Guard's per-second `thermal-status.json` publication."""

    def __init__(
        self,
        guard_dir: Path,
        run_id: str,
        *,
        interval_s: float = 0.04,
        temp_c: float = 58.0,
        t_limit_c: float = 36.0,
        hw: int = 0,
        sw: int = 0,
        stop_reason: Optional[str] = None,
        advance_seq: bool = True,
        age_offset_s: float = 0.0,
        valid: bool = True,
    ) -> None:
        self.guard_dir = guard_dir
        self.run_id = run_id
        self.interval_s = interval_s
        self.lock = threading.Lock()
        self.seq = 10
        self.temp_c = temp_c
        self.t_limit_c = t_limit_c
        self.hw = hw
        self.sw = sw
        self.stop_reason = stop_reason
        self.advance_seq = advance_seq
        self.age_offset_s = age_offset_s
        self.valid = valid
        self.thermal_warn_seq = 0
        self.warn_sw_samples = 0
        self.max_sw_rolling60_s = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def write_once(self) -> None:
        with self.lock:
            if self._stop.is_set() or not self.guard_dir.is_dir():
                return
            if self.advance_seq:
                self.seq += 1
            payload = {
                "schema": "uaea.n1x.guard_thermal_status.v1",
                "run_id": self.run_id,
                "seq": self.seq,
                "case": "service",
                "valid": self.valid,
                "utc": time.time() - self.age_offset_s,
                "gpu_temp_c": self.temp_c,
                "gpu_t_limit_c": self.t_limit_c,
                "hw_thermal_slowdown": self.hw,
                "sw_thermal_slowdown": self.sw,
                "recovery_ok": (
                    self.t_limit_c > 12.0
                    and self.temp_c < 80.0
                    and self.hw == 0
                    and self.sw == 0
                    and self.stop_reason is None
                ),
                "stop_reason": self.stop_reason,
                "thermal_policy": "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5",
                "thermal_warn_seq": self.thermal_warn_seq,
                "warn_tl12_samples": 0,
                "warn_tl5_samples": 0,
                "warn_tl0_samples": 0,
                "warn_core85_samples": 0,
                "warn_core88_samples": 0,
                "warn_sw_samples": self.warn_sw_samples,
                "max_tl0_rolling60_s": 0.0,
                "max_core88_rolling60_s": 0.0,
                "max_sw_rolling60_s": self.max_sw_rolling60_s,
            }
            _atomic_write_json(self.guard_dir / "thermal-status.json", payload)

    def start(self) -> None:
        self.write_once()
        self._thread.start()

    def update(self, **kwargs: Any) -> None:
        with self.lock:
            for k, v in kwargs.items():
                setattr(self, k, v)
        self.write_once()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self.write_once()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)


class _FakeVllmServer:
    """Loopback fake vLLM server bound to ephemeral port 127.0.0.1:0 (never :8003)."""

    def __init__(
        self,
        *,
        metrics_provider: Optional[Callable[[int], Tuple[int, str]]] = None,
        responses_handler: Optional[Callable[[http.server.BaseHTTPRequestHandler, bytes, int], None]] = None,
    ) -> None:
        self.lock = threading.Lock()
        self.health_calls = 0
        self.metrics_calls = 0
        self.response_bodies: List[bytes] = []
        self.response_timestamps: List[float] = []
        self.in_warmup_event = threading.Event()
        self._metrics_provider = metrics_provider
        self._responses_handler = responses_handler
        self._server = self._build_server()
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @staticmethod
    def default_clean_metrics() -> str:
        return (
            "vllm:num_requests_running 0.0\n"
            "vllm:num_requests_waiting 0.0\n"
            "vllm:kv_cache_usage_perc 0.0\n"
        )

    @staticmethod
    def sse_completed_chunks(
        resp_id: str = "resp_warmup_fixture_001",
        input_tokens: int = 2771,
        output_tokens: int = 12,
    ) -> List[bytes]:
        ev_created = {
            "type": "response.created",
            "response": {"id": resp_id, "status": "in_progress"},
        }
        ev_delta = {
            "type": "response.output_text.delta",
            "delta": "- Bullet 1\n",
        }
        ev_done = {
            "type": "response.completed",
            "response": {
                "id": resp_id,
                "status": "completed",
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                },
            },
        }
        return [
            f"event: response.created\ndata: {json.dumps(ev_created)}\n\n".encode("utf-8"),
            f"event: response.output_text.delta\ndata: {json.dumps(ev_delta)}\n\n".encode("utf-8"),
            f"event: response.completed\ndata: {json.dumps(ev_done)}\n\n".encode("utf-8"),
            b"data: [DONE]\n\n",
        ]

    def _build_server(self) -> http.server.ThreadingHTTPServer:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/health":
                    with outer.lock:
                        outer.health_calls += 1
                    body = b""
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/metrics":
                    with outer.lock:
                        outer.metrics_calls += 1
                        call_idx = outer.metrics_calls
                    if outer._metrics_provider is not None:
                        status, text = outer._metrics_provider(call_idx)
                    else:
                        status, text = 200, outer.default_clean_metrics()
                    raw = text.encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                if self.path == "/v1/responses":
                    with outer.lock:
                        outer.response_bodies.append(body)
                        outer.response_timestamps.append(time.monotonic())
                        call_idx = len(outer.response_bodies)
                    outer.in_warmup_event.set()
                    if outer._responses_handler is not None:
                        outer._responses_handler(self, body, call_idx)
                        return
                    chunks = outer.sse_completed_chunks()
                    total = sum(len(c) for c in chunks)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    for ch in chunks:
                        self.wfile.write(ch)
                        self.wfile.flush()
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        return server

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class _ServiceFixture:
    """Self-contained temp Guard + fake vLLM harness driving `service.run_service()`."""

    def __init__(self, tmp_root: Path, port: int, run_id: str = "11111111-2222-3333-4444-555555555555") -> None:
        self.root = tmp_root
        self.records = self.root / "records"
        self.launch = self.root / "launch"
        self.guard_dir = self.records / "manual-cpu-warmup-fixture"
        self.service_dir = self.guard_dir / "service"
        for d in (self.records, self.launch, self.service_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.port = port
        self.cfg: Dict[str, Any] = {
            "schema": "uaea.n1x.bolt_manual_launch.v1",
            "linux_root": str(self.root),
            "model": "nemotron-bolt-n1x",
            "port": port,
            "context": 65536,
            "fixed_kv_bytes": 1073741824,
            "conflicting_ports": [],
            "controller_linux": "guard_ctl.py",
        }
        self.serve_args_path = self.root / "bolt-serve-args.json"
        self.serve_args = json.loads((LAUNCH_DIR / "bolt-serve-args.json").read_text(encoding="utf-8"))
        self.serve_args_path.write_text(json.dumps(self.serve_args, indent=2), encoding="utf-8")
        _atomic_write_json(
            self.service_dir / "manifest.json",
            {
                "case": "service",
                "supervisor": os.getpid(),
                "pgid": os.getpgrp(),
                "run_id": self.run_id,
                "lifecycle_mode": "manual",
            },
        )
        _atomic_write_json(self.guard_dir / "run-policy.json", {"mode": "manual", "telemetry_protocol": "single_clock_v1"})
        _atomic_write_json(
            self.guard_dir / "host-metrics.json",
            {
                "valid": True,
                "run_id": self.run_id,
                "commit_limit": 48 * 2**30,
                "commit_used": 12 * 2**30,
                "gpu_shared_usage": 1 * 2**30,
                "gpu_dedicated_usage": 4 * 2**30,
            },
        )
        self.spawned_procs: List[subprocess.Popen] = []

    def fake_popen(self, cmd, stdout=None, stderr=None):
        # Launch a tiny CPU-only sleeper subprocess representing vLLM so PID/wait/terminate are real.
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", "import time; time.sleep(60)"],
            stdout=stdout,
            stderr=stderr,
        )
        self.spawned_procs.append(proc)
        return proc

    def fake_cmdline(self, pid: int) -> List[str]:
        return [str(self.root / "venv/bin/vllm"), "serve", *self.serve_args]

    def run(self, **overrides: Any) -> int:
        # Note: pass a free port check hook by binding fake server only after port pre-check?
        # Wait: service.run_service checks if `port` is occupied BEFORE launching vLLM.
        # Therefore we start the fake server inside fake_popen right when vLLM spawns!
        kwargs: Dict[str, Any] = dict(
            cfg=self.cfg,
            serve_args_path=self.serve_args_path,
            payload_path=PAYLOAD_PATH,
            gpu_check_fn=lambda: None,
            validate_model_shards=False,
            popen_fn=self.fake_popen,
            cmdline_fn=self.fake_cmdline,
            health_timeout_s=5.0,
            health_poll_s=0.02,
            warmup_timeout_s=2.0,
            stream_poll_s=0.05,
            thermal_max_wait_s=1.0,
            thermal_max_age_s=3.0,
            queue_max_wait_s=0.5,
            queue_poll_interval_s=0.05,
        )
        kwargs.update(overrides)
        return svc_mod.run_service(self.guard_dir, "service", **kwargs)

    def cleanup_procs(self) -> None:
        for p in self.spawned_procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=2)


def _start_server_on_popen(
    fixture: _ServiceFixture,
    server_factory: Callable[[int], _FakeVllmServer],
) -> Tuple[int, List[_FakeVllmServer]]:
    """Reserve a free ephemeral port, release it so service.py's port-free check passes,
    then bind the fake vLLM server on that exact port inside fake_popen (mimicking real vLLM)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    holder: List[_FakeVllmServer] = []
    return port, holder


class _DeferredFakeVllmServer(_FakeVllmServer):
    """Fake vLLM server that binds to a pre-chosen ephemeral port ONLY when start() is called."""

    def __init__(
        self,
        port: int,
        *,
        metrics_provider: Optional[Callable[[int], Tuple[int, str]]] = None,
        responses_handler: Optional[Callable[[http.server.BaseHTTPRequestHandler, bytes, int], None]] = None,
    ) -> None:
        self._bind_port = port
        self.lock = threading.Lock()
        self.health_calls = 0
        self.metrics_calls = 0
        self.response_bodies: List[bytes] = []
        self.response_timestamps: List[float] = []
        self.in_warmup_event = threading.Event()
        self._metrics_provider = metrics_provider
        self._responses_handler = responses_handler
        self._server = None
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self._thread = None
        self._build_server()

    def _build_server(self) -> http.server.ThreadingHTTPServer:
        outer = self

        class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/health":
                    with outer.lock:
                        outer.health_calls += 1
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/metrics":
                    with outer.lock:
                        outer.metrics_calls += 1
                        call_idx = outer.metrics_calls
                    if outer._metrics_provider is not None:
                        status, text = outer._metrics_provider(call_idx)
                    else:
                        status, text = 200, outer.default_clean_metrics()
                    raw = text.encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                if self.path == "/v1/responses":
                    with outer.lock:
                        outer.response_bodies.append(body)
                        outer.response_timestamps.append(time.monotonic())
                        call_idx = len(outer.response_bodies)
                    outer.in_warmup_event.set()
                    if outer._responses_handler is not None:
                        outer._responses_handler(self, body, call_idx)
                        return
                    chunks = outer.sse_completed_chunks()
                    total = sum(len(c) for c in chunks)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    for ch in chunks:
                        self.wfile.write(ch)
                        self.wfile.flush()
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        # Defer socket bind until start() so service.py's pre-launch port-occupied check succeeds.
        self._handler_cls = Handler
        self._server_cls = ReusableThreadingHTTPServer
        return None  # type: ignore[return-value]

    def start(self) -> None:
        self._server = self._server_cls(("127.0.0.1", self._bind_port), self._handler_cls)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=2.0)


def _pick_free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class StartupWarmupSuccessTests(unittest.TestCase):
    """Group 1: Formal startup warmup success path, single-run invariant, and readiness gating."""

    def test_sealed_payload_asset_integrity(self):
        self.assertTrue(PAYLOAD_PATH.is_file(), f"Missing sealed payload at {PAYLOAD_PATH}")
        raw = PAYLOAD_PATH.read_bytes()
        self.assertEqual(len(raw), 15919)
        self.assertEqual(
            hashlib.sha256(raw).hexdigest(),
            "1875b273fbef6a06b06f6e7b9683401744a4a827ae9583dd60a145e0bd8018e9",
        )
        loaded_bytes, loaded_sha = svc_mod.load_sealed_warmup_payload(PAYLOAD_PATH, "nemotron-bolt-n1x")
        self.assertEqual(loaded_bytes, raw)
        self.assertEqual(loaded_sha, svc_mod.EXPECTED_WARMUP_PAYLOAD_SHA256)

    def test_success_path_single_warmup_gates_receipt_atomic_ready_and_zero_rewarm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()
            ready_existed_during_warmup: List[bool] = []
            launcher_states_during_warmup: List[str] = []

            # Set up a fake /proc tree for launcher_service.Service status checks
            proc_dir = root / "proc"
            (proc_dir / "net").mkdir(parents=True)
            bundle = root / "bundle"
            (bundle / "isolated-launch").mkdir(parents=True)
            (bundle / "isolated-launch/guard_ctl.py").write_text("# stub\n", encoding="utf-8")
            ls = launcher_service.Service(
                {"linux_root": str(root), "port": port, "conflicting_ports": []},
                bundle,
                proc_dir,
            )
            p_entry = proc_dir / str(os.getpid())
            p_entry.mkdir()
            (p_entry / "exe").symlink_to("/usr/bin/python3")
            ctl_args = ["/usr/bin/python3", "-B", str(ls.controller), str(fix.guard_dir), "supervise", "service"]
            (p_entry / "cmdline").write_bytes(b"\0".join(os.fsencode(x) for x in ctl_args) + b"\0")
            (p_entry / "stat").write_text(f"{os.getpid()} (Guard) S 1 {os.getpgrp()} 3")
            (p_entry / "fd").mkdir()
            (p_entry / "fd/5").symlink_to(f"socket:[{port}]")
            (proc_dir / "net/tcp").write_text(
                f"table header\n0: 0100007F:{port:04X} 00000000:0000 0A 0:0 00:0 0 0 0 {port}\n"
            )

            def handle_warmup(handler, body, idx):
                ready_existed_during_warmup.append((fix.service_dir / "ready.json").exists())
                launcher_states_during_warmup.append(ls.status()["state"])
                chunks = _FakeVllmServer.sse_completed_chunks(resp_id="resp_warmup_success_01", input_tokens=2771)
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                handler.end_headers()
                for ch in chunks:
                    handler.wfile.write(ch)
                    handler.wfile.flush()

            srv = _DeferredFakeVllmServer(port, responses_handler=handle_warmup)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            def on_ready(ready_payload):
                # Repeated status queries & second client attach trigger ZERO extra warmups.
                with patch.object(launcher_service, "verify_guard"):
                    for _ in range(3):
                        st = ls.status()
                        self.assertEqual(st["state"], "ready")
                # Second client readiness binding check
                b1 = dgg.verify_ready_and_service_binding(fix.guard_dir, fix.cfg, cmdline_fn=fix.fake_cmdline)
                b2 = dgg.verify_ready_and_service_binding(fix.guard_dir, fix.cfg, cmdline_fn=fix.fake_cmdline)
                self.assertTrue(b1["verified"] and b2["verified"])
                self.assertEqual(len(srv.response_bodies), 1)
                # Terminate fake vLLM cleanly so run_service exits cleanly
                fix.spawned_procs[0].terminate()

            try:
                rc = fix.run(popen_fn=popen_and_bind, on_ready_fn=on_ready)
                self.assertIn(rc, (0, -15))
                # Exactly 1 warmup request with exact sealed 15,919-byte payload
                self.assertEqual(len(srv.response_bodies), 1)
                self.assertEqual(len(srv.response_bodies[0]), 15919)
                self.assertEqual(
                    hashlib.sha256(srv.response_bodies[0]).hexdigest(),
                    svc_mod.EXPECTED_WARMUP_PAYLOAD_SHA256,
                )
                # ready.json did NOT exist during warmup; launcher reported "starting"
                self.assertEqual(ready_existed_during_warmup, [False])
                self.assertEqual(launcher_states_during_warmup, ["starting"])
                # Receipt verification
                receipt_path = fix.service_dir / "warmup-receipt.json"
                self.assertTrue(receipt_path.is_file())
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertTrue(receipt["ok"])
                self.assertEqual(receipt["run_id"], fix.run_id)
                self.assertEqual(receipt["failure_reasons"], [])
                self.assertTrue(receipt["pre_warmup_gate"]["thermal"]["thermal_ready"])
                self.assertTrue(receipt["pre_warmup_gate"]["thermal"]["seq_advanced"])
                self.assertTrue(receipt["pre_warmup_gate"]["queue_empty"]["queue_empty_verified"])
                self.assertGreaterEqual(len(receipt["pre_warmup_gate"]["queue_empty"]["polls"]), 2)
                self.assertTrue(receipt["post_warmup_gate"]["thermal"]["thermal_ready"])
                self.assertTrue(receipt["post_warmup_gate"]["thermal"]["seq_advanced"])
                self.assertTrue(receipt["post_warmup_gate"]["queue_empty"]["queue_empty_verified"])
                self.assertGreaterEqual(len(receipt["post_warmup_gate"]["queue_empty"]["polls"]), 2)
                wr = receipt["warmup_request"]
                self.assertTrue(wr["sent"])
                self.assertEqual(wr["http_status"], 200)
                self.assertEqual(wr["server_resp_id"], "resp_warmup_success_01")
                self.assertTrue(wr["server_terminal_observed"])
                self.assertEqual(wr["server_terminal_status"], "completed")
                self.assertEqual(wr["input_tokens"], 2771)
                self.assertTrue(receipt["excluded_from_user_history_and_formal_denominator"])
                # ready.json atomic publication & receipt SHA-256 link
                ready = json.loads((fix.service_dir / "ready.json").read_text(encoding="utf-8"))
                self.assertTrue(ready["ready"])
                self.assertEqual(ready["run_id"], fix.run_id)
                self.assertEqual(ready["warmup"]["completed"], True)
                self.assertEqual(ready["warmup"]["receipt_file"], "warmup-receipt.json")
                self.assertEqual(
                    ready["warmup"]["receipt_sha256"],
                    hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
                )
                self.assertEqual(ready["warmup"]["payload_sha256"], svc_mod.EXPECTED_WARMUP_PAYLOAD_SHA256)
                self.assertEqual(ready["warmup"]["server_resp_id"], "resp_warmup_success_01")
                self.assertEqual(ready["warmup"]["input_tokens"], 2771)
                # Duplicate call for same run_id sends ZERO extra warmups and fails closed
                dup_receipt, _ = svc_mod.run_startup_warmup(
                    out_dir=fix.guard_dir,
                    service_dir=fix.service_dir,
                    url=srv.url,
                    model=fix.cfg["model"],
                    run_id=fix.run_id,
                    service_pid=os.getpid(),
                    proc=None,
                    payload_path=PAYLOAD_PATH,
                )
                self.assertFalse(dup_receipt["ok"])
                self.assertIn("duplicate_warmup_attempt_for_run_id", dup_receipt["failure_reasons"])
                self.assertEqual(len(srv.response_bodies), 1)
            finally:
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()

    def test_tampered_sealed_payload_fails_closed_without_sending_request(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            bad_payload = root / "bad-warmup-payload.json"
            bad_payload.write_bytes(PAYLOAD_PATH.read_bytes() + b" ")
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()
            srv = _DeferredFakeVllmServer(port)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            try:
                with self.assertRaisesRegex(RuntimeError, "warmup_payload_integrity_failed"):
                    fix.run(popen_fn=popen_and_bind, payload_path=bad_payload)
                self.assertFalse((fix.service_dir / "ready.json").exists())
                self.assertEqual(len(srv.response_bodies), 0)
                receipt = json.loads((fix.service_dir / "warmup-receipt.json").read_text(encoding="utf-8"))
                self.assertFalse(receipt["ok"])
                self.assertTrue(any("warmup_payload_integrity_failed" in r for r in receipt["failure_reasons"]))
            finally:
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()


class StartupWarmupFailClosedTests(unittest.TestCase):
    """Group 2: Every warmup failure path must fail closed and refuse ready.json publication."""

    def _run_failure_case(
        self,
        *,
        responses_handler=None,
        metrics_provider=None,
        ticker_kwargs: Optional[Dict[str, Any]] = None,
        run_overrides: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], _DeferredFakeVllmServer, _ServiceFixture]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        port = _pick_free_port()
        fix = _ServiceFixture(root, port)
        tk_kw = dict(ticker_kwargs or {})
        ticker = _ThermalTicker(fix.guard_dir, tk_kw.pop("run_id", fix.run_id), **tk_kw)
        ticker.start()
        self.addCleanup(ticker.stop)
        srv = _DeferredFakeVllmServer(
            port,
            metrics_provider=metrics_provider,
            responses_handler=responses_handler,
        )
        self.addCleanup(srv.stop)
        self.addCleanup(fix.cleanup_procs)

        def popen_and_bind(cmd, stdout=None, stderr=None):
            srv.start()
            return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

        ov = dict(run_overrides or {})
        ov["popen_fn"] = popen_and_bind
        with self.assertRaises(RuntimeError):
            fix.run(**ov)
        self.assertFalse((fix.service_dir / "ready.json").exists(), "ready.json MUST NOT be published on failure")
        receipt_path = fix.service_dir / "warmup-receipt.json"
        self.assertTrue(receipt_path.is_file(), "warmup-receipt.json MUST be retained on failure")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertFalse(receipt["ok"])
        self.assertTrue(len(receipt["failure_reasons"]) >= 1)
        # Child process must be terminated by service.py finally block
        if fix.spawned_procs:
            self.assertIsNotNone(fix.spawned_procs[0].poll())
        return receipt, srv, fix

    def test_fail_closed_on_warmup_timeout(self):
        unblock = threading.Event()
        self.addCleanup(unblock.set)

        def stall_handler(handler, body, idx):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            first = _FakeVllmServer.sse_completed_chunks()[0]
            try:
                handler.wfile.write(first)
                handler.wfile.flush()
            except OSError:
                return
            unblock.wait(timeout=3.0)

        receipt, srv, _ = self._run_failure_case(
            responses_handler=stall_handler,
            run_overrides={"warmup_timeout_s": 0.35, "stream_poll_s": 0.05},
        )
        self.assertEqual(len(srv.response_bodies), 1)
        self.assertIn("warmup_request_timeout", receipt["failure_reasons"])

    def test_fail_closed_on_mid_stream_disconnect(self):
        def drop_handler(handler, body, idx):
            chunks = _FakeVllmServer.sse_completed_chunks()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", str(len(chunks[0]) + 500))
            handler.end_headers()
            handler.wfile.write(chunks[0])
            handler.wfile.flush()
            handler.close_connection = True

        receipt, srv, _ = self._run_failure_case(responses_handler=drop_handler)
        self.assertEqual(len(srv.response_bodies), 1)
        self.assertFalse(receipt["warmup_request"]["server_terminal_observed"])
        self.assertTrue(
            any(
                ("warmup_missing_server_completed" in r or "warmup_stream_transport_error" in r)
                for r in receipt["failure_reasons"]
            )
        )

    def test_fail_closed_on_http_200_without_valid_server_completed(self):
        cases = [
            (
                "missing_terminal_event",
                [
                    b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_noterm_01","status":"in_progress"}}\n\n',
                    b"data: [DONE]\n\n",
                ],
                "warmup_missing_server_completed",
            ),
            (
                "terminal_incomplete",
                [
                    b'event: response.incomplete\ndata: {"type":"response.incomplete","response":{"id":"resp_inc_01","status":"incomplete","usage":{"input_tokens":2771}}}\n\n',
                    b"data: [DONE]\n\n",
                ],
                "warmup_missing_server_completed",
            ),
            (
                "wrong_input_tokens",
                _FakeVllmServer.sse_completed_chunks(resp_id="resp_badtok_01", input_tokens=2770),
                "warmup_input_tokens_mismatch",
            ),
            (
                "invalid_resp_id",
                _FakeVllmServer.sse_completed_chunks(resp_id="bridge-uuid-1234", input_tokens=2771),
                "warmup_invalid_server_resp_id",
            ),
        ]
        for label, chunks, expected_needle in cases:
            with self.subTest(case=label):
                def _make_handler(c_list):
                    def _h(handler, body, idx):
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.send_header("Content-Length", str(sum(len(c) for c in c_list)))
                        handler.end_headers()
                        for ch in c_list:
                            handler.wfile.write(ch)
                            handler.wfile.flush()
                    return _h

                receipt, srv, _ = self._run_failure_case(responses_handler=_make_handler(chunks))
                self.assertEqual(len(srv.response_bodies), 1)
                self.assertTrue(
                    any(expected_needle in r for r in receipt["failure_reasons"]),
                    f"{label}: expected {expected_needle} in {receipt['failure_reasons']}",
                )

    def test_fail_closed_on_stale_non_advancing_or_wrong_run_id_thermal(self):
        subcases = [
            ("stale_gt_3s", {"age_offset_s": 5.0}, "pre_warmup_thermal_gate_failed"),
            ("non_advancing_seq", {"advance_seq": False}, "pre_warmup_thermal_gate_failed"),
            ("wrong_run_id", {"run_id": "99999999-aaaa-bbbb-cccc-dddddddddddd"}, "guard_thermal_run_id_mismatch_during_warmup"),
        ]
        for label, tk_kw, needle in subcases:
            with self.subTest(case=label):
                receipt, srv, _ = self._run_failure_case(
                    ticker_kwargs=tk_kw,
                    run_overrides={"thermal_max_wait_s": 0.25, "thermal_max_age_s": 3.0},
                )
                self.assertEqual(len(srv.response_bodies), 0, f"{label}: must not send warmup on failed pre-gate")
                self.assertTrue(any(needle in r for r in receipt["failure_reasons"]), receipt["failure_reasons"])

    def test_fail_closed_on_post_warmup_stale_thermal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()

            def stale_after_warmup(handler, body, idx):
                chunks = _FakeVllmServer.sse_completed_chunks()
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                handler.end_headers()
                for ch in chunks:
                    handler.wfile.write(ch)
                    handler.wfile.flush()
                ticker.update(age_offset_s=6.0)

            srv = _DeferredFakeVllmServer(port, responses_handler=stale_after_warmup)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            try:
                with self.assertRaises(RuntimeError):
                    fix.run(popen_fn=popen_and_bind, thermal_max_wait_s=0.35)
                self.assertFalse((fix.service_dir / "ready.json").exists())
                receipt = json.loads((fix.service_dir / "warmup-receipt.json").read_text(encoding="utf-8"))
                self.assertFalse(receipt["ok"])
                self.assertTrue(any("post_warmup_thermal_gate_failed" in r for r in receipt["failure_reasons"]))
            finally:
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()

    def test_fail_closed_on_nonzero_queue_or_nonzero_or_missing_kv(self):
        bad_metrics = [
            ("nonzero_running", "vllm:num_requests_running 1.0\nvllm:num_requests_waiting 0.0\nvllm:kv_cache_usage_perc 0.0\n"),
            ("nonzero_waiting", "vllm:num_requests_running 0.0\nvllm:num_requests_waiting 1.0\nvllm:kv_cache_usage_perc 0.0\n"),
            ("nonzero_kv", "vllm:num_requests_running 0.0\nvllm:num_requests_waiting 0.0\nvllm:kv_cache_usage_perc 0.02\n"),
            ("missing_kv", "vllm:num_requests_running 0.0\nvllm:num_requests_waiting 0.0\n"),
        ]
        for label, body in bad_metrics:
            with self.subTest(case=label):
                receipt, srv, _ = self._run_failure_case(
                    metrics_provider=lambda _n, b=body: (200, b),
                    run_overrides={"queue_max_wait_s": 0.15, "queue_poll_interval_s": 0.04},
                )
                self.assertEqual(len(srv.response_bodies), 0)
                self.assertIn("pre_warmup_queue_empty_gate_failed", receipt["failure_reasons"])

        # Post-warmup non-zero KV after clean pre-warmup
        def post_dirty(call_idx: int) -> Tuple[int, str]:
            if call_idx <= 2:
                return 200, _FakeVllmServer.default_clean_metrics()
            return 200, "vllm:num_requests_running 0.0\nvllm:num_requests_waiting 0.0\nvllm:kv_cache_usage_perc 0.05\n"

        receipt, srv, _ = self._run_failure_case(
            metrics_provider=post_dirty,
            run_overrides={"queue_max_wait_s": 0.15, "queue_poll_interval_s": 0.04},
        )
        self.assertEqual(len(srv.response_bodies), 1)
        self.assertIn("post_warmup_queue_empty_gate_failed", receipt["failure_reasons"])

    def test_fail_closed_on_guard_redline_during_warmup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()
            unblock = threading.Event()

            def slow_stream_during_redline(handler, body, idx):
                chunks = _FakeVllmServer.sse_completed_chunks()
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                handler.end_headers()
                try:
                    handler.wfile.write(chunks[0])
                    handler.wfile.flush()
                except OSError:
                    return
                # Simulate Guard firing GPU_CORE_TEMP_GE_82C redline mid-warmup
                ticker.update(temp_c=82.5, t_limit_c=5.5, stop_reason="GPU_CORE_TEMP_GE_82C")
                unblock.wait(timeout=2.0)

            srv = _DeferredFakeVllmServer(port, responses_handler=slow_stream_during_redline)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            try:
                t0 = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, "GPU_CORE_TEMP_GE_82C"):
                    fix.run(popen_fn=popen_and_bind, warmup_timeout_s=5.0, stream_poll_s=0.05)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5, "Must abort promptly on Guard redline before stream timeout")
                self.assertFalse((fix.service_dir / "ready.json").exists())
                receipt = json.loads((fix.service_dir / "warmup-receipt.json").read_text(encoding="utf-8"))
                self.assertFalse(receipt["ok"])
                self.assertTrue(
                    any("guard_thermal_redline_during_warmup:GPU_CORE_TEMP_GE_82C" in r for r in receipt["failure_reasons"]),
                    receipt["failure_reasons"],
                )
                self.assertIsNotNone(fix.spawned_procs[0].poll())
            finally:
                unblock.set()
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()

    def test_guard_ps1_samples_and_stops_before_ready_json_and_fails_on_nonzero_service_exit(self):
        ps1 = GUARD_PS1.read_text(encoding="utf-8")
        # Verify continuous per-second Sensor + Reason (EvaluateThermal + thermal-status.json) runs inside while($true)
        # alongside pre-ready.json service startup and immediately triggers Linux 'stop' $case on any redline.
        loop_idx = ps1.index("while($true){")
        sensor_idx = ps1.index("$sample=Sensor $case;$reason=Reason $sample", loop_idx)
        ready_idx = ps1.index("service/ready.json", loop_idx)
        stop_idx = ps1.index("if($reason){$stopped=Linux 'stop' $case}", loop_idx)
        self.assertLess(loop_idx, sensor_idx)
        self.assertLess(sensor_idx, ready_idx)
        self.assertLess(ready_idx, stop_idx)
        # Verify guard_ctl stop behavior...
        self.assertIn("$case -eq 'service' -and $state.exit_code -ne 0", ps1)

    def test_fail_closed_on_pre_post_thermal_degradation_after_queue_empty(self):
        # Audit counterexample 1: initial pre-warmup thermal passes (36C T.Limit), then before
        # the 2nd /metrics queue-empty poll finishes, a fresh same-run_id thermal sample degrades
        # to 79C / T.Limit=11C / recovery_ok=False -> MUST abort fail-closed with 0 POSTs sent.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id, temp_c=58.0, t_limit_c=36.0)
            ticker.start()

            def metrics_trigger_thermal_degrade(call_idx: int) -> Tuple[int, str]:
                if call_idx == 2:
                    # Before the 2nd queue-empty poll returns, degrade thermal below recovery gate (not yet hard-stop)
                    ticker.update(temp_c=79.0, t_limit_c=11.0, stop_reason=None)
                return 200, _FakeVllmServer.default_clean_metrics()

            srv = _DeferredFakeVllmServer(port, metrics_provider=metrics_trigger_thermal_degrade)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            try:
                with self.assertRaisesRegex(RuntimeError, "pre_warmup_thermal_recheck_failed"):
                    fix.run(popen_fn=popen_and_bind, queue_poll_interval_s=0.05)
                self.assertEqual(len(srv.response_bodies), 0, "MUST send 0 warmup POSTs when pre-POST thermal degrades")
                self.assertFalse((fix.service_dir / "ready.json").exists())
                receipt_path = fix.service_dir / "warmup-receipt.json"
                self.assertTrue(receipt_path.is_file())
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertFalse(receipt["ok"])
                self.assertFalse(receipt["warmup_request"]["sent"])
                recheck = receipt["pre_warmup_gate"]["thermal_recheck"]
                self.assertFalse(recheck["thermal_ready"])
                self.assertEqual(recheck["gpu_temp_c"], 79.0)
                self.assertEqual(recheck["gpu_t_limit_c"], 11.0)
                self.assertIs(recheck["recovery_ok"], False)
                self.assertTrue(
                    any("pre_warmup_thermal_recheck_failed" in r for r in receipt["failure_reasons"]),
                    receipt["failure_reasons"],
                )
                self.assertIsNotNone(fix.spawned_procs[0].poll())
            finally:
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()

    def test_fail_closed_on_sse_response_id_conflict(self):
        # Audit counterexample 2: response.created carries resp_original while response.completed carries resp_other.
        chunks = [
            b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_original","status":"in_progress"}}\n\n',
            b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"- Bullet 1\\n"}\n\n',
            b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_other","status":"completed","usage":{"input_tokens":2771,"output_tokens":12}}}\n\n',
            b"data: [DONE]\n\n",
        ]

        def conflict_handler(handler, body, idx):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
            handler.end_headers()
            for ch in chunks:
                handler.wfile.write(ch)
                handler.wfile.flush()

        receipt, srv, _ = self._run_failure_case(responses_handler=conflict_handler)
        self.assertEqual(len(srv.response_bodies), 1)
        self.assertTrue(receipt["warmup_request"]["response_id_conflict"])
        self.assertEqual(receipt["warmup_request"]["observed_response_ids"], ["resp_original", "resp_other"])
        self.assertNotEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
        self.assertTrue(
            any("warmup_response_id_conflict" in r for r in receipt["failure_reasons"]),
            receipt["failure_reasons"],
        )

    def test_fail_closed_on_sse_contradictory_terminal_event_and_status(self):
        # Audit counterexample 3: terminal SSE event is response.failed while inner response.status claims "completed"
        # (plus symmetric contradiction: response.completed with inner status="failed").
        cases = [
            (
                "failed_event_completed_status",
                [
                    b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_contra_01","status":"in_progress"}}\n\n',
                    b'event: response.failed\ndata: {"type":"response.failed","response":{"id":"resp_contra_01","status":"completed","usage":{"input_tokens":2771,"output_tokens":12}}}\n\n',
                    b"data: [DONE]\n\n",
                ],
            ),
            (
                "completed_event_failed_status",
                [
                    b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_contra_02","status":"in_progress"}}\n\n',
                    b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_contra_02","status":"failed","usage":{"input_tokens":2771,"output_tokens":12}}}\n\n',
                    b"data: [DONE]\n\n",
                ],
            ),
        ]
        for label, chunks in cases:
            with self.subTest(case=label):
                def _make_handler(c_list):
                    def _h(handler, body, idx):
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.send_header("Content-Length", str(sum(len(c) for c in c_list)))
                        handler.end_headers()
                        for ch in c_list:
                            handler.wfile.write(ch)
                            handler.wfile.flush()
                    return _h

                receipt, srv, _ = self._run_failure_case(responses_handler=_make_handler(chunks))
                self.assertEqual(len(srv.response_bodies), 1)
                self.assertTrue(receipt["warmup_request"]["terminal_contradiction"])
                self.assertNotEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                self.assertTrue(
                    any("warmup_terminal_contradiction" in r for r in receipt["failure_reasons"]),
                    receipt["failure_reasons"],
                )

    def test_guard_ctl_stop_terminates_in_warmup_process_group_before_ready_json(self):
        # Verify real SIGTERM + cancel.json (exact guard_ctl.py stop behavior) kills an active
        # service.py startup process mid-warmup before ready.json is published, retaining warmup-receipt.json.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()
            unblock = threading.Event()

            def stall_for_sigterm(handler, body, idx):
                chunks = _FakeVllmServer.sse_completed_chunks()
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.end_headers()
                try:
                    handler.wfile.write(chunks[0])
                    handler.wfile.flush()
                except OSError:
                    return
                unblock.wait(timeout=5.0)

            srv = _DeferredFakeVllmServer(port, responses_handler=stall_for_sigterm)
            # Launch a real child process in its own process group running service.run_service
            driver_code = (
                "import importlib.util, json, subprocess, sys; from pathlib import Path\n"
                f"spec = importlib.util.spec_from_file_location('svc', {str(SERVICE_PY)!r})\n"
                "svc = importlib.util.module_from_spec(spec); spec.loader.exec_module(svc)\n"
                f"cfg = json.loads({json.dumps(fix.cfg)!r})\n"
                f"sargs = json.loads(Path({str(fix.serve_args_path)!r}).read_text())\n"
                "def fake_popen(cmd, stdout=None, stderr=None):\n"
                "    return subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'], stdout=stdout, stderr=stderr)\n"
                "def fake_cmd(pid): return ['/bin/vllm', 'serve', *sargs]\n"
                f"raise SystemExit(svc.run_service(Path({str(fix.guard_dir)!r}), 'service', cfg=cfg, "
                f"serve_args_path=Path({str(fix.serve_args_path)!r}), payload_path=Path({str(PAYLOAD_PATH)!r}), "
                "gpu_check_fn=lambda: None, validate_model_shards=False, popen_fn=fake_popen, cmdline_fn=fake_cmd, "
                "health_timeout_s=5.0, health_poll_s=0.02, warmup_timeout_s=10.0, stream_poll_s=0.05, "
                "thermal_max_wait_s=2.0, queue_max_wait_s=1.0, queue_poll_interval_s=0.04))\n"
            )
            # Start fake server slightly after child begins (once port pre-check has passed)
            srv_started = threading.Event()
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", driver_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                # Wait until service.py passes port-free check and writes model-attempt.json, then start server
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not (fix.guard_dir / "model-attempt.json").exists():
                    time.sleep(0.02)
                self.assertTrue((fix.guard_dir / "model-attempt.json").is_file(), f"child stderr={child.stderr.read() if child.poll() is not None else ''}")
                srv.start()
                srv_started.set()
                self.assertTrue(srv.in_warmup_event.wait(timeout=3.0), "Warmup request never reached fake server")
                # Exact guard_ctl.py stop sequence: write cancel.json + send SIGTERM to process group
                _atomic_write_json(fix.service_dir / "cancel.json", {"requested_utc": time.time()})
                os.killpg(child.pid, signal.SIGTERM)
                rc = child.wait(timeout=3.0)
                self.assertNotEqual(rc, 0)
                self.assertFalse((fix.service_dir / "ready.json").exists())
                receipt_path = fix.service_dir / "warmup-receipt.json"
                self.assertTrue(receipt_path.is_file(), "warmup-receipt.json must be written even on SIGTERM")
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertFalse(receipt["ok"])
                self.assertTrue(
                    any(("guard_sigterm_during_warmup" in r or "guard_cancel_during_warmup" in r) for r in receipt["failure_reasons"]),
                    receipt["failure_reasons"],
                )
            finally:
                unblock.set()
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=3.0)
                if child.stdout:
                    child.stdout.close()
                if child.stderr:
                    child.stderr.close()
                if srv_started.is_set():
                    srv.stop()
                ticker.stop()


class StartupWarmupIsolationAndCompatibilityTests(unittest.TestCase):
    """Group 3: Isolation, zero warmup in --check/--print-args/smoke/CPU fixtures, and pilot.py compatibility."""

    def test_print_args_and_guard_smoke_send_zero_warmups(self):
        proc = subprocess.run(
            ["bash", str(START_SH), "--print-args"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        argv = json.loads(lines[-1])
        self.assertIn("--compilation-config", argv)
        self.assertNotIn("--enforce-eager", argv)

        # Verify guard.ps1 -Check returns early before launching any service/warmup
        ps1 = GUARD_PS1.read_text(encoding="utf-8")
        self.assertIn("if($Check){Save 'check.json' @{PASS=$true;model_started=$false", ps1)
        self.assertLess(ps1.index("if($Check){"), ps1.index("$cases="))

        # Verify pilot.py --cpu-fixture never invokes bolt-64k-launch / service.py warmup
        pilot_src = (DAILY_DIR / "pilot.py").read_text(encoding="utf-8")
        self.assertNotIn("run_startup_warmup", pilot_src)
        self.assertNotIn("startup-warmup-payload.json", pilot_src)

        # guard_smoke_limit case in formal service.py must NOT run warmup or create warmup-receipt.json
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "records/manual-smoke-fixture"
            smoke_dir = run_dir / "guard_smoke_limit"
            smoke_dir.mkdir(parents=True)
            cfg = {"linux_root": str(root), "port": _pick_free_port(), "conflicting_ports": [], "model": "nemotron-bolt-n1x"}
            rc = svc_mod.run_service(run_dir, "guard_smoke_limit", cfg=cfg, smoke_sleep_s=0.05)
            self.assertEqual(rc, 0)
            self.assertTrue((smoke_dir / "phase.json").is_file())
            self.assertFalse((smoke_dir / "warmup-receipt.json").exists())
            self.assertFalse((run_dir / "service/warmup-receipt.json").exists())

    def test_warmup_writes_strictly_to_service_dir_never_profile_or_goal_journal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            user_profile = root / "real-user" / "step1a_s04"
            user_profile.mkdir(parents=True)
            journal = user_profile / "goal-journal.jsonl"
            journal.write_text('{"sentinel":true}\n', encoding="utf-8")
            before_sha = hashlib.sha256(journal.read_bytes()).hexdigest()

            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()
            srv = _DeferredFakeVllmServer(port)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            try:
                fix.run(popen_fn=popen_and_bind, on_ready_fn=lambda _r: fix.spawned_procs[0].terminate())
                # Warmup receipt lives ONLY in guard_dir/service/warmup-receipt.json
                self.assertTrue((fix.service_dir / "warmup-receipt.json").is_file())
                self.assertEqual(sorted(p.name for p in user_profile.iterdir()), ["goal-journal.jsonl"])
                self.assertEqual(hashlib.sha256(journal.read_bytes()).hexdigest(), before_sha)
            finally:
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()

    def test_post_warmup_ready_json_compatible_with_pilot_pre_and_post_turn_gates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _pick_free_port()
            fix = _ServiceFixture(root, port)
            ticker = _ThermalTicker(fix.guard_dir, fix.run_id)
            ticker.start()
            srv = _DeferredFakeVllmServer(port)

            def popen_and_bind(cmd, stdout=None, stderr=None):
                srv.start()
                return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

            def verify_pilot_gates(_ready_payload):
                # 1. Pre-turn service binding check (used by pilot.py::_verify_owned_guard)
                binding = dgg.verify_ready_and_service_binding(fix.guard_dir, fix.cfg, cmdline_fn=fix.fake_cmdline)
                self.assertTrue(binding["verified"])
                self.assertEqual(binding["run_id"], fix.run_id)
                # 2. Pre-turn thermal & queue checks (unchanged)
                pre_th = dgg.verify_guard_thermal_ready(fix.guard_dir, max_wait_s=1.0, require_recovery=True)
                self.assertTrue(pre_th["thermal_ready"])
                self.assertTrue(pre_th["seq_advanced"])
                pre_q = dgg.verify_vllm_queue_empty_2x(srv.url, max_wait_s=0.5, poll_interval_s=0.05)
                self.assertTrue(pre_q["queue_empty_verified"])
                # 3. Post-turn closeout_turn_guard_gate (unchanged)
                turn_dir = root / "turn-fixture"
                turn_dir.mkdir()
                req_obj = {"model": fix.cfg["model"], "input": [{"role": "user", "content": "hi"}]}
                (turn_dir / "actual-projected-request-1.json").write_text(json.dumps(req_obj), encoding="utf-8")
                fwd_sha = hashlib.sha256(json.dumps(req_obj, ensure_ascii=False).encode("utf-8")).hexdigest()
                http_uuid = "audit-uuid-001"
                (turn_dir / "model-http-audit.jsonl").write_text(
                    json.dumps({"event": "request_prepared", "sequence": 1, "request_id": http_uuid, "forwarded_bytes_sha256": fwd_sha}) + "\n",
                    encoding="utf-8",
                )
                sse_dir = turn_dir / "streams" / http_uuid
                sse_dir.mkdir(parents=True)
                (sse_dir / "upstream.sse").write_bytes(
                    b"".join(_FakeVllmServer.sse_completed_chunks(resp_id="resp_pilot_turn_01", input_tokens=128))
                )
                post_gate = dgg.closeout_turn_guard_gate(
                    turn_dir,
                    fix.guard_dir,
                    srv.url,
                    pre_thermal_watermark=pre_th["thermal_watermark"],
                    queue_verify_fn=lambda: dgg.verify_vllm_queue_empty_2x(srv.url, max_wait_s=0.5, poll_interval_s=0.05),
                    thermal_verify_fn=lambda: dgg.verify_guard_thermal_ready(fix.guard_dir, max_wait_s=1.0, require_recovery=True),
                )
                self.assertTrue(post_gate["ok"], post_gate)
                self.assertEqual(post_gate["reasons"], [])
                self.assertEqual(post_gate["tri_id"]["server_terminal_state"], "completed")
                self.assertEqual(post_gate["tri_id"]["server_resp_id"], "resp_pilot_turn_01")
                self.assertTrue(post_gate["queue_empty"]["queue_empty_verified"])
                self.assertTrue(post_gate["thermal"]["thermal_ready"])
                # Still only 1 warmup request ever sent!
                self.assertEqual(len(srv.response_bodies), 1)
                fix.spawned_procs[0].terminate()

            try:
                fix.run(popen_fn=popen_and_bind, on_ready_fn=verify_pilot_gates)
            finally:
                ticker.stop()
                srv.stop()
                fix.cleanup_procs()

    def test_post_sse_completed_single_sw_frame_latches_and_blocks_ready_both_bundles_while_runtime_v5_recovers(self):
        """Audit counterexample for BOTH bolt-64k-launch and bolt-64k-b1-launch:
        Warmup SSE returns completed -> 1 frame hw=0, sw=1 (warn_sw_samples 0->1) -> next frame sw=0.
        Startup warmup MUST preserve server completed, write ok=False receipt, and REFUSE ready.json;
        meanwhile normal runtime v5 verify_guard_thermal_ready(..., require_recovery=True) MUST treat the
        identical hw=0, sw=1 -> sw=0 sequence as a v5 advisory warning and succeed."""
        b1_service_py = DAILY_DIR / "bolt-64k-b1-launch" / "isolated-launch" / "service.py"
        self.assertEqual(SERVICE_PY.read_bytes(), b1_service_py.read_bytes())

        def _load_bundle_svc(label: str, path: Path):
            spec = importlib.util.spec_from_file_location(f"_test_bundle_svc_{label}", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        bundles = (
            ("bolt_64k_launch", _load_bundle_svc("b64k", SERVICE_PY)),
            ("bolt_64k_b1_launch", _load_bundle_svc("b1", b1_service_py)),
        )

        # Test BOTH sub-timings on BOTH launch bundles via formal service.run_service():
        #   (a) active_during_post_wait: 1 frame sw=1 active when post-warmup wait starts, next frame recovers sw=0
        #   (b) already_recovered_before_post_wait: 1 frame sw=1 -> sw=0 already recovered before post-warmup wait polls
        for bundle_name, bundle_svc in bundles:
            for timing_mode in ("active_during_post_wait", "already_recovered_before_post_wait"):
                with self.subTest(bundle=bundle_name, timing=timing_mode), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    port = _pick_free_port()
                    fix = _ServiceFixture(root, port)
                    ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                    ticker.start()

                    def _sse_completed_handler(handler, body: bytes, call_idx: int) -> None:
                        chunks = _FakeVllmServer.sse_completed_chunks(resp_id="resp_warmup_sw_latch_01")
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                        handler.end_headers()
                        for chunk in chunks:
                            handler.wfile.write(chunk)
                            handler.wfile.flush()

                    def _post_sse_metrics_provider(call_idx: int) -> Tuple[int, str]:
                        # Calls 1-2 are pre-warmup queue-empty; calls 3-4 are post-warmup queue-empty strictly AFTER SSE completed.
                        if call_idx == 4:
                            ticker.update(
                                sw=1, temp_c=84.0, t_limit_c=2.0,
                                thermal_warn_seq=1, warn_sw_samples=1, max_sw_rolling60_s=1.0,
                            )
                            if timing_mode == "already_recovered_before_post_wait":
                                ticker.update(
                                    sw=0, temp_c=62.0, t_limit_c=32.0,
                                    thermal_warn_seq=1, warn_sw_samples=1, max_sw_rolling60_s=1.0,
                                )
                            else:
                                def _recover_next_frame():
                                    time.sleep(0.08)
                                    ticker.update(
                                        sw=0, temp_c=62.0, t_limit_c=32.0,
                                        thermal_warn_seq=1, warn_sw_samples=1, max_sw_rolling60_s=1.0,
                                    )
                                threading.Thread(target=_recover_next_frame, daemon=True).start()
                        return 200, _FakeVllmServer.default_clean_metrics()

                    srv = _DeferredFakeVllmServer(
                        port,
                        metrics_provider=_post_sse_metrics_provider,
                        responses_handler=_sse_completed_handler,
                    )

                    def popen_and_bind(cmd, stdout=None, stderr=None):
                        srv.start()
                        return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                    try:
                        with self.assertRaises(RuntimeError) as ctx:
                            bundle_svc.run_service(
                                fix.guard_dir,
                                "service",
                                cfg=fix.cfg,
                                serve_args_path=fix.serve_args_path,
                                payload_path=PAYLOAD_PATH,
                                gpu_check_fn=lambda: None,
                                validate_model_shards=False,
                                popen_fn=popen_and_bind,
                                cmdline_fn=fix.fake_cmdline,
                                health_timeout_s=5.0,
                                health_poll_s=0.02,
                                warmup_timeout_s=2.0,
                                stream_poll_s=0.05,
                                thermal_max_wait_s=1.5,
                                thermal_max_age_s=3.0,
                                queue_max_wait_s=0.5,
                                queue_poll_interval_s=0.05,
                            )
                        self.assertIn("Startup warmup failed closed (ready.json not published)", str(ctx.exception))
                        # ready.json MUST NOT be published!
                        self.assertFalse((fix.service_dir / "ready.json").exists())
                        # Failed warmup receipt MUST exist and preserve server completed status!
                        receipt_path = fix.service_dir / "warmup-receipt.json"
                        self.assertTrue(receipt_path.is_file())
                        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                        self.assertFalse(receipt["ok"])
                        self.assertEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                        self.assertEqual(receipt["warmup_request"]["server_resp_id"], "resp_warmup_sw_latch_01")
                        reasons = receipt["failure_reasons"]
                        self.assertTrue(
                            any("startup_warmup_sw_thermal_slowdown_observed" in r for r in reasons),
                            reasons,
                        )
                    finally:
                        ticker.stop()
                        srv.stop()
                        fix.cleanup_procs()

        # Contrast: normal runtime post-turn verify_guard_thermal_ready(..., require_recovery=True) under v5
        # MUST treat the exact same 1-frame hw=0, sw=1 (warn_sw_samples 0->1) -> next frame sw=0 as advisory and PASS!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            g = root / "guard"
            (g / "service").mkdir(parents=True)
            rid = "22222222-3333-4444-5555-666666666666"
            _atomic_write_json(g / "service" / "manifest.json", {"run_id": rid})
            base_utc = 1796500000.0
            clk = [0.0]
            seq = [20]

            def _pub(sw_val: int, temp_c: float, tl_c: float, wsw: int, max_sw: float):
                _atomic_write_json(
                    g / "thermal-status.json",
                    {
                        "schema": "uaea.n1x.guard_thermal_status.v1",
                        "run_id": rid,
                        "seq": seq[0],
                        "case": "service",
                        "valid": True,
                        "utc": base_utc + clk[0] - 0.1,
                        "gpu_temp_c": temp_c,
                        "gpu_t_limit_c": tl_c,
                        "hw_thermal_slowdown": 0,
                        "sw_thermal_slowdown": sw_val,
                        "recovery_ok": (tl_c > 12.0 and temp_c < 80.0 and sw_val == 0),
                        "stop_reason": None,
                        "thermal_policy": dgg.THERMAL_POLICY_V5,
                        "thermal_warn_seq": wsw,
                        "warn_tl12_samples": 0,
                        "warn_tl5_samples": 0,
                        "warn_tl0_samples": 0,
                        "warn_core85_samples": 0,
                        "warn_core88_samples": 0,
                        "warn_sw_samples": wsw,
                        "max_tl0_rolling60_s": 0.0,
                        "max_core88_rolling60_s": 0.0,
                        "max_sw_rolling60_s": max_sw,
                    },
                )

            _pub(0, 60.0, 34.0, 0, 0.0)
            pre_wm = dgg.read_guard_thermal_watermark(g)
            # Frame 1: hw=0, sw=1 (warn_sw_samples 0 -> 1); Frame 2: recovers to sw=0 (temp=62C, TL=32C)
            seq[0] += 1
            _pub(1, 84.0, 2.0, 1, 1.0)
            step = [0]

            def _sleep_advance(dt: float):
                clk[0] += dt
                seq[0] += 1
                step[0] += 1
                if step[0] == 1:
                    _pub(1, 84.0, 2.0, 1, 1.0)
                else:
                    _pub(0, 62.0, 32.0, 1, 1.0)

            res = dgg.verify_guard_thermal_ready(
                g,
                max_wait_s=60.0,
                require_recovery=True,
                clock_fn=lambda: clk[0],
                now_utc_fn=lambda: base_utc + clk[0],
                sleep_fn=_sleep_advance,
            )
            self.assertTrue(res["thermal_ready"], res)
            self.assertGreaterEqual(res["transient_sw_slowdown_samples"], 1)
            diff = dgg.diff_thermal_watermarks(pre_wm, res["thermal_watermark"])
            self.assertTrue(diff["evidence_integrity_ok"], diff)
            self.assertTrue(diff["has_warnings"])
            self.assertEqual(diff["delta_warn_sw_samples"], 1)
            self.assertIn("SW_THERMAL_SLOWDOWN_WARN", diff["warning_codes"])

    def test_toctou_gap_before_ready_publish_3_cases_both_bundles_and_cross_lock(self):
        """Exact 3-case formal-entrypoint TOCTOU closure tests for BOTH bolt-64k-launch & bolt-64k-b1-launch:
          1. Gap sw=1 -> 0 (warn_sw_samples: 0 -> 1) after run_startup_warmup() returns -> ok=False, NO ready.json.
          2. Gap sustained sw=1 active at ready.json publish moment -> ok=False, NO ready.json.
          3. Clean control -> ok=True, ready.json published cleanly with exact matching receipt SHA-256.
        Plus cross-lock mutual exclusion test on thermal-ready.lock."""
        b1_service_py = DAILY_DIR / "bolt-64k-b1-launch" / "isolated-launch" / "service.py"
        b1_guard_ps1 = DAILY_DIR / "bolt-64k-b1-launch" / "isolated-launch" / "guard.ps1"
        self.assertEqual(SERVICE_PY.read_bytes(), b1_service_py.read_bytes())
        self.assertEqual(GUARD_PS1.read_bytes(), b1_guard_ps1.read_bytes())
        guard_src = GUARD_PS1.read_text(encoding="utf-8")
        self.assertIn("thermal-ready.lock", guard_src)
        self.assertIn("[IO.FileMode]::CreateNew", guard_src)

        def _load_bundle_svc(label: str, path: Path):
            spec = importlib.util.spec_from_file_location(f"_test_toctou_svc_{label}", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        bundles = (
            ("bolt_64k_launch", _load_bundle_svc("b64k", SERVICE_PY)),
            ("bolt_64k_b1_launch", _load_bundle_svc("b1", b1_service_py)),
        )

        for bundle_name, bundle_svc in bundles:
            for case_name in ("gap_sw_1_to_0", "gap_sw_sustained_1", "clean_control"):
                with self.subTest(bundle=bundle_name, case=case_name), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    port = _pick_free_port()
                    fix = _ServiceFixture(root, port)
                    ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                    ticker.start()

                    def _sse_ok(handler, body: bytes, call_idx: int) -> None:
                        chunks = _FakeVllmServer.sse_completed_chunks(resp_id=f"resp_toctou_{case_name}")
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                        handler.end_headers()
                        for c in chunks:
                            handler.wfile.write(c)
                            handler.wfile.flush()

                    srv = _DeferredFakeVllmServer(port, responses_handler=_sse_ok)

                    def popen_and_bind(cmd, stdout=None, stderr=None):
                        srv.start()
                        return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                    def _inject_in_gap(warmup_receipt: Dict[str, Any]) -> None:
                        # Strictly AFTER run_startup_warmup() returned ok=True, BEFORE locked ready.json publish!
                        self.assertTrue(warmup_receipt["ok"])
                        if case_name == "gap_sw_1_to_0":
                            ticker.update(
                                sw=1, temp_c=84.0, t_limit_c=2.0,
                                thermal_warn_seq=1, warn_sw_samples=1, max_sw_rolling60_s=1.0,
                            )
                            ticker.update(
                                sw=0, temp_c=62.0, t_limit_c=32.0,
                                thermal_warn_seq=1, warn_sw_samples=1, max_sw_rolling60_s=1.0,
                            )
                        elif case_name == "gap_sw_sustained_1":
                            ticker.update(
                                sw=1, temp_c=84.0, t_limit_c=2.0,
                                thermal_warn_seq=1, warn_sw_samples=1, max_sw_rolling60_s=1.0,
                            )

                    try:
                        if case_name == "clean_control":
                            rc = bundle_svc.run_service(
                                fix.guard_dir,
                                "service",
                                cfg=fix.cfg,
                                serve_args_path=fix.serve_args_path,
                                payload_path=PAYLOAD_PATH,
                                gpu_check_fn=lambda: None,
                                validate_model_shards=False,
                                popen_fn=popen_and_bind,
                                cmdline_fn=fix.fake_cmdline,
                                health_timeout_s=5.0,
                                health_poll_s=0.02,
                                warmup_timeout_s=2.0,
                                stream_poll_s=0.05,
                                thermal_max_wait_s=1.5,
                                thermal_max_age_s=3.0,
                                queue_max_wait_s=0.5,
                                queue_poll_interval_s=0.05,
                                before_ready_publish_fn=_inject_in_gap,
                                on_ready_fn=lambda _r: fix.spawned_procs[0].terminate(),
                            )
                            self.assertNotEqual(rc, 999)
                            ready_path = fix.service_dir / "ready.json"
                            receipt_path = fix.service_dir / "warmup-receipt.json"
                            self.assertTrue(ready_path.is_file())
                            self.assertTrue(receipt_path.is_file())
                            ready = json.loads(ready_path.read_text(encoding="utf-8"))
                            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                            self.assertTrue(receipt["ok"])
                            self.assertTrue(receipt["post_warmup_gate"]["ready_publish_latch"]["ok"])
                            self.assertTrue(receipt["post_warmup_gate"]["ready_publish_latch"]["locked"])
                            expected_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                            self.assertEqual(ready["warmup"]["receipt_sha256"], expected_sha)
                            self.assertFalse((fix.guard_dir / "thermal-ready.lock").exists())
                        else:
                            with self.assertRaises(RuntimeError) as ctx:
                                bundle_svc.run_service(
                                    fix.guard_dir,
                                    "service",
                                    cfg=fix.cfg,
                                    serve_args_path=fix.serve_args_path,
                                    payload_path=PAYLOAD_PATH,
                                    gpu_check_fn=lambda: None,
                                    validate_model_shards=False,
                                    popen_fn=popen_and_bind,
                                    cmdline_fn=fix.fake_cmdline,
                                    health_timeout_s=5.0,
                                    health_poll_s=0.02,
                                    warmup_timeout_s=2.0,
                                    stream_poll_s=0.05,
                                    thermal_max_wait_s=1.5,
                                    thermal_max_age_s=3.0,
                                    queue_max_wait_s=0.5,
                                    queue_poll_interval_s=0.05,
                                    before_ready_publish_fn=_inject_in_gap,
                                )
                            self.assertIn("Startup warmup failed closed (ready.json not published)", str(ctx.exception))
                            self.assertFalse((fix.service_dir / "ready.json").exists())
                            self.assertFalse((fix.guard_dir / "thermal-ready.lock").exists())
                            receipt_path = fix.service_dir / "warmup-receipt.json"
                            self.assertTrue(receipt_path.is_file())
                            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                            self.assertFalse(receipt["ok"])
                            self.assertEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                            self.assertEqual(receipt["warmup_request"]["server_resp_id"], f"resp_toctou_{case_name}")
                            self.assertFalse(receipt["post_warmup_gate"]["ready_publish_latch"]["ok"])
                            self.assertTrue(receipt["post_warmup_gate"]["ready_publish_latch"]["locked"])
                            self.assertTrue(
                                any("startup_warmup_sw_thermal_slowdown_observed" in r for r in receipt["failure_reasons"]),
                                receipt["failure_reasons"],
                            )
                    finally:
                        ticker.stop()
                        srv.stop()
                        fix.cleanup_procs()

        # Cross-lock mutual exclusion + stale-lock cleanup verification
        with tempfile.TemporaryDirectory() as td:
            lock_dir = Path(td)
            order: List[str] = []
            entered = threading.Event()

            def _contender():
                entered.wait(timeout=2.0)
                with svc_mod._acquire_thermal_ready_lock(lock_dir, timeout_s=2.0, poll_s=0.005):
                    order.append("contender_acquired")

            t = threading.Thread(target=_contender)
            with svc_mod._acquire_thermal_ready_lock(lock_dir, timeout_s=1.0, poll_s=0.005):
                self.assertTrue((lock_dir / "thermal-ready.lock").is_file())
                order.append("holder_acquired")
                t.start()
                entered.set()
                time.sleep(0.06)
                order.append("holder_releasing")
            t.join(timeout=2.0)
            self.assertEqual(order, ["holder_acquired", "holder_releasing", "contender_acquired"])
            self.assertFalse((lock_dir / "thermal-ready.lock").exists())

            # Dead-PID WSL lockfile IS safely reaped (while unparsed / live-PID locks are NEVER reaped by age)
            dead_proc = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
            dead_proc.wait(timeout=5)
            stale = lock_dir / "thermal-ready.lock"
            stale.write_text(
                json.dumps({"token": "dead-token-1", "host": "wsl", "pid": dead_proc.pid, "created_utc": time.time() - 10.0}),
                encoding="utf-8",
            )
            with svc_mod._acquire_thermal_ready_lock(lock_dir, timeout_s=1.0, poll_s=0.005):
                self.assertTrue(stale.is_file())
                cur = json.loads(stale.read_text(encoding="utf-8"))
                self.assertEqual(cur["pid"], os.getpid())
                self.assertNotEqual(cur["token"], "dead-token-1")
            self.assertFalse(stale.exists())

    def test_cross_os_locking_3_auditor_counterexamples_both_bundles(self):
        """Real cross-OS counterexample verification using real Windows PowerShell executing guard.ps1's actual
        SaveAtomic + real WSL service.run_service() on BOTH bolt-64k-launch and bolt-64k-b1-launch:
          1. Cross-OS contention: WSL holds thermal-ready.lock -> Windows SaveAtomic waits ~250ms, does NOT overwrite
             thermal-status.json locklessly, writes thermal-status.contended.json -> WSL fails ready publication with
             ok=False receipt (server_terminal_status=='completed') and NO ready.json.
          2. Live-holder (>5.2s) & token-checked release across independent processes: contender CANNOT steal a live
             holder's lock by age; old holder whose lock token was replaced CANNOT delete the successor's lock.
          3. Service lock-timeout receipt (both bundles): external live holder holds thermal-ready.lock -> service hits
             thermal_ready_lock_timeout -> disk warmup-receipt.json has ok=False, server_terminal_status=='completed',
             ready_publish_latch.ok==False, failure_reason=='thermal_ready_lock_timeout', and NO ready.json."""
        import base64
        import shutil

        cfg_real = json.loads((LAUNCH_DIR / "config.json").read_text(encoding="utf-8"))
        pwsh_win = cfg_real.get("powershell_windows")
        pwsh_path: Optional[Path] = None
        if pwsh_win and shutil.which("wslpath") is not None:
            cand = Path(subprocess.check_output(["wslpath", "-u", pwsh_win], text=True).strip())
            if cand.is_file():
                pwsh_path = cand

        b1_launch = DAILY_DIR / "bolt-64k-b1-launch" / "isolated-launch"
        b1_service_py = b1_launch / "service.py"
        b1_guard_ps1 = b1_launch / "guard.ps1"
        self.assertEqual(SERVICE_PY.read_bytes(), b1_service_py.read_bytes())
        self.assertEqual(GUARD_PS1.read_bytes(), b1_guard_ps1.read_bytes())

        def _load_bundle_svc(label: str, path: Path):
            spec = importlib.util.spec_from_file_location(f"_test_cross_os_svc_{label}", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        bundles = (
            ("bolt_64k_launch", _load_bundle_svc("b64k", SERVICE_PY), GUARD_PS1),
            ("bolt_64k_b1_launch", _load_bundle_svc("b1", b1_service_py), b1_guard_ps1),
        )

        # --- Counterexample 1: Real cross-OS contention (Windows SaveAtomic vs WSL service.run_service) ---
        if pwsh_path is not None:
            for bundle_name, bundle_svc, guard_path in bundles:
                with self.subTest(case="cross_os_contention", bundle=bundle_name), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    port = _pick_free_port()
                    fix = _ServiceFixture(root, port)
                    ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                    ticker.start()

                    def _sse_ok(handler, body: bytes, call_idx: int) -> None:
                        chunks = _FakeVllmServer.sse_completed_chunks(resp_id=f"resp_contend_{bundle_name}")
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                        handler.end_headers()
                        for c in chunks:
                            handler.wfile.write(c)
                            handler.wfile.flush()

                    srv = _DeferredFakeVllmServer(port, responses_handler=_sse_ok)

                    def popen_and_bind(cmd, stdout=None, stderr=None):
                        srv.start()
                        return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                    ps_meta: Dict[str, Any] = {}

                    def _run_windows_save_atomic_while_locked(out_dir: Path) -> None:
                        ticker.stop()
                        lock_file = out_dir / "thermal-ready.lock"
                        self.assertTrue(lock_file.is_file())
                        lock_before = json.loads(lock_file.read_text(encoding="utf-8"))
                        self.assertEqual(lock_before["host"], "wsl")
                        self.assertEqual(lock_before["pid"], os.getpid())
                        th_before_bytes = (out_dir / "thermal-status.json").read_bytes()

                        guard_win = subprocess.check_output(["wslpath", "-w", str(guard_path)], text=True).strip()
                        out_win = subprocess.check_output(["wslpath", "-w", str(out_dir)], text=True).strip()
                        ps_script = f"""
$ErrorActionPreference='Stop'
$t=$null;$e=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile('{guard_win}',[ref]$t,[ref]$e)
if($e.Count -gt 0){{throw ('parse errors: '+$e.Count)}}
$fn=$ast.FindAll({{param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'SaveAtomic'}},$true)[0]
. ([scriptblock]::Create($fn.Extent.Text))
$Out='{out_win}'
$script:ThermalLockContentionCount=0
$frame=[ordered]@{{
 schema='uaea.n1x.guard_thermal_status.v1';run_id='{fix.run_id}';seq=999;case='service';valid=$true
 utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
 gpu_temp_c=85.0;gpu_t_limit_c=-2.0;hw_thermal_slowdown=0;sw_thermal_slowdown=1
 warn_sw_samples=1;max_sw_rolling60_s=1.0;thermal_warn_seq=1
 warn_tl12_samples=1;warn_tl5_samples=1;warn_tl0_samples=1;warn_core85_samples=1;warn_core88_samples=0
 max_tl0_rolling60_s=1.0;max_core88_rolling60_s=0.0
 thermal_policy='warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5';stop_reason=$null
}}
$sw=[Diagnostics.Stopwatch]::StartNew()
SaveAtomic 'thermal-status.json' $frame
$sw.Stop()
Write-Output ('ELAPSED_MS='+$sw.ElapsedMilliseconds)
"""
                        enc = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
                        proc = subprocess.run(
                            [str(pwsh_path), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        m_lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("ELAPSED_MS=")]
                        self.assertEqual(len(m_lines), 1, proc.stdout)
                        elapsed_ms = int(m_lines[0].split("=", 1)[1])
                        ps_meta["elapsed_ms"] = elapsed_ms
                        # Bounded ~250ms wait, MUST NOT overwrite thermal-status.json locklessly, MUST NOT steal WSL lock!
                        self.assertGreaterEqual(elapsed_ms, 200)
                        self.assertLess(elapsed_ms, 2500)
                        self.assertEqual((out_dir / "thermal-status.json").read_bytes(), th_before_bytes)
                        self.assertTrue(lock_file.is_file())
                        self.assertEqual(json.loads(lock_file.read_text(encoding="utf-8"))["token"], lock_before["token"])
                        contended_path = out_dir / "thermal-status.contended.json"
                        self.assertTrue(contended_path.is_file())
                        c_obj = json.loads(contended_path.read_text(encoding="utf-8"))
                        self.assertEqual(c_obj["run_id"], fix.run_id)
                        self.assertEqual(c_obj["seq"], 999)
                        self.assertEqual(c_obj["sw_thermal_slowdown"], 1)
                        self.assertEqual(c_obj["warn_sw_samples"], 1)
                        self.assertEqual(c_obj["contention_count"], 1)

                    try:
                        with self.assertRaises(RuntimeError) as ctx:
                            bundle_svc.run_service(
                                fix.guard_dir,
                                "service",
                                cfg=fix.cfg,
                                serve_args_path=fix.serve_args_path,
                                payload_path=PAYLOAD_PATH,
                                gpu_check_fn=lambda: None,
                                validate_model_shards=False,
                                popen_fn=popen_and_bind,
                                cmdline_fn=fix.fake_cmdline,
                                health_timeout_s=5.0,
                                health_poll_s=0.02,
                                warmup_timeout_s=2.0,
                                stream_poll_s=0.05,
                                thermal_max_wait_s=1.5,
                                thermal_max_age_s=3.0,
                                queue_max_wait_s=0.5,
                                queue_poll_interval_s=0.05,
                                inside_ready_lock_fn=_run_windows_save_atomic_while_locked,
                            )
                        self.assertIn("thermal_ready_guard_lock_contention", str(ctx.exception))
                        self.assertFalse((fix.service_dir / "ready.json").exists())
                        self.assertFalse((fix.guard_dir / "thermal-ready.lock").exists())
                        receipt = json.loads((fix.service_dir / "warmup-receipt.json").read_text(encoding="utf-8"))
                        self.assertFalse(receipt["ok"])
                        self.assertEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                        self.assertEqual(receipt["warmup_request"]["server_resp_id"], f"resp_contend_{bundle_name}")
                        self.assertTrue(
                            any("thermal_ready_guard_lock_contention" in r for r in receipt["failure_reasons"]),
                            receipt["failure_reasons"],
                        )
                    finally:
                        ticker.stop()
                        srv.stop()
                        fix.cleanup_procs()

        # --- Counterexample 2: Live holder > 5.2s CANNOT be stolen by age + token-checked release ---
        with tempfile.TemporaryDirectory() as td:
            lock_dir = Path(td)
            holder_code = f"""
import importlib.util, pathlib, sys, time
spec = importlib.util.spec_from_file_location("_holder_svc", {str(SERVICE_PY)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
with mod._acquire_thermal_ready_lock(pathlib.Path({str(lock_dir)!r}), timeout_s=1.0):
    print("LOCKED", flush=True)
    time.sleep(5.25)
print("RELEASED", flush=True)
"""
            holder = subprocess.Popen(
                [sys.executable, "-B", "-c", holder_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                assert holder.stdout is not None
                line = holder.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")
                orig_lock = json.loads((lock_dir / "thermal-ready.lock").read_text(encoding="utf-8"))
                self.assertEqual(orig_lock["pid"], holder.pid)
                self.assertEqual(orig_lock["host"], "wsl")
                # Sleep past 5.05s while independent holder is STILL alive -> contender MUST NOT steal it!
                time.sleep(5.1)
                self.assertIsNone(holder.poll(), "live holder exited too early")
                with self.assertRaises(TimeoutError):
                    with svc_mod._acquire_thermal_ready_lock(lock_dir, timeout_s=0.12, poll_s=0.01):
                        pass
                # Lock STILL belongs to live holder!
                still_lock = json.loads((lock_dir / "thermal-ready.lock").read_text(encoding="utf-8"))
                self.assertEqual(still_lock["token"], orig_lock["token"])
                holder.wait(timeout=5)
                self.assertEqual(holder.returncode, 0)
                self.assertFalse((lock_dir / "thermal-ready.lock").exists())
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=3)

            # Token-checked release: if lock file was replaced by a successor token while holder A is inside `with`,
            # holder A exiting MUST NOT unlink successor B's lock!
            lock_path = lock_dir / "thermal-ready.lock"
            with svc_mod._acquire_thermal_ready_lock(lock_dir, timeout_s=1.0):
                a_obj = json.loads(lock_path.read_text(encoding="utf-8"))
                # Simulate replacement by successor B (different inode + token)
                lock_path.unlink()
                b_obj = {"token": "successor-token-B", "host": "wsl", "pid": os.getpid(), "created_utc": time.time()}
                lock_path.write_text(json.dumps(b_obj), encoding="utf-8")
                self.assertNotEqual(a_obj["token"], b_obj["token"])
            # Successor B's lock MUST remain intact!
            self.assertTrue(lock_path.is_file())
            self.assertEqual(json.loads(lock_path.read_text(encoding="utf-8"))["token"], "successor-token-B")
            lock_path.unlink()

        # --- Counterexample 3: Service lock-timeout MUST persist ok=False receipt, completed, NO ready.json ---
        for bundle_name, bundle_svc, _ in bundles:
            with self.subTest(case="lock_timeout_receipt", bundle=bundle_name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                port = _pick_free_port()
                fix = _ServiceFixture(root, port)
                ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                ticker.start()

                def _sse_ok(handler, body: bytes, call_idx: int) -> None:
                    chunks = _FakeVllmServer.sse_completed_chunks(resp_id=f"resp_ltimeout_{bundle_name}")
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream")
                    handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                    handler.end_headers()
                    for c in chunks:
                        handler.wfile.write(c)
                        handler.wfile.flush()

                srv = _DeferredFakeVllmServer(port, responses_handler=_sse_ok)

                def popen_and_bind(cmd, stdout=None, stderr=None):
                    srv.start()
                    return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                ext_holder_box: List[subprocess.Popen] = []

                def _spawn_external_live_lock_holder(draft_receipt: Dict[str, Any]) -> None:
                    # Draft receipt has ok=True in memory, MUST NOT be persisted with ok=True to disk yet!
                    self.assertTrue(draft_receipt["ok"])
                    self.assertFalse((fix.service_dir / "warmup-receipt.json").exists())
                    h_code = f"""
import importlib.util, pathlib, time
spec = importlib.util.spec_from_file_location("_ext_h", {str(SERVICE_PY)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
with mod._acquire_thermal_ready_lock(pathlib.Path({str(fix.guard_dir)!r}), timeout_s=1.0):
    print("HELD", flush=True)
    time.sleep(2.0)
"""
                    hp = subprocess.Popen(
                        [sys.executable, "-B", "-c", h_code],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    ext_holder_box.append(hp)
                    assert hp.stdout is not None
                    self.assertEqual(hp.stdout.readline().strip(), "HELD")

                try:
                    with self.assertRaises(RuntimeError) as ctx:
                        bundle_svc.run_service(
                            fix.guard_dir,
                            "service",
                            cfg=fix.cfg,
                            serve_args_path=fix.serve_args_path,
                            payload_path=PAYLOAD_PATH,
                            gpu_check_fn=lambda: None,
                            validate_model_shards=False,
                            popen_fn=popen_and_bind,
                            cmdline_fn=fix.fake_cmdline,
                            health_timeout_s=5.0,
                            health_poll_s=0.02,
                            warmup_timeout_s=2.0,
                            stream_poll_s=0.05,
                            thermal_max_wait_s=1.5,
                            thermal_max_age_s=3.0,
                            queue_max_wait_s=0.5,
                            queue_poll_interval_s=0.05,
                            before_ready_publish_fn=_spawn_external_live_lock_holder,
                            ready_lock_timeout_s=0.25,
                        )
                    self.assertIn("thermal_ready_lock_timeout", str(ctx.exception))
                    self.assertFalse((fix.service_dir / "ready.json").exists())
                    # External live holder's lock was NOT stolen!
                    self.assertTrue((fix.guard_dir / "thermal-ready.lock").is_file())
                    receipt_path = fix.service_dir / "warmup-receipt.json"
                    self.assertTrue(receipt_path.is_file())
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    self.assertFalse(receipt["ok"])
                    self.assertEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                    self.assertEqual(receipt["warmup_request"]["server_resp_id"], f"resp_ltimeout_{bundle_name}")
                    latch = receipt["post_warmup_gate"]["ready_publish_latch"]
                    self.assertFalse(latch["ok"])
                    self.assertFalse(latch["locked"])
                    self.assertEqual(latch["reason"], "thermal_ready_lock_timeout")
                    self.assertIn("thermal_ready_lock_timeout", receipt["failure_reasons"])
                finally:
                    for hp in ext_holder_box:
                        if hp.poll() is None:
                            hp.terminate()
                            hp.wait(timeout=3)
                    ticker.stop()
                    srv.stop()
                    fix.cleanup_procs()

    def test_auditor_row2_post_check_pre_publish_interleave_linearization_both_bundles(self):
        """Exact auditor Table Row 2 scheduling-interleave test on BOTH bolt-64k-launch & bolt-64k-b1-launch:
          1. Pause WSL service.run_service() strictly AFTER its last _inspect_contended_thermal() check (Frame 17
             verified, thermal-ready.lock held, ready.json absent) and BEFORE claiming ready-decision.json ->
             real Windows pwsh.exe runs guard.ps1's SaveAtomic with Frame 18 (sw=1) -> Guard claims
             ready-decision.json (reject_contention) + writes thermal-status.contended.json/.jsonl while main
             thermal-status.json stays Frame 17 -> resume WSL service -> MUST fail closed on FileExistsError,
             preserve server_terminal_status=='completed', write warmup-receipt.json ok=False, and NO ready.json!
          2. Clean control (no contention) -> ready-decision.json has decision=='allow_ready', warmup-receipt.json
             has ok=True, and ready.json published with exact matching SHA-256."""
        import base64
        import shutil

        cfg_real = json.loads((LAUNCH_DIR / "config.json").read_text(encoding="utf-8"))
        pwsh_win = cfg_real.get("powershell_windows")
        pwsh_path: Optional[Path] = None
        if pwsh_win and shutil.which("wslpath") is not None:
            cand = Path(subprocess.check_output(["wslpath", "-u", pwsh_win], text=True).strip())
            if cand.is_file():
                pwsh_path = cand
        if pwsh_path is None:
            self.skipTest("pwsh.exe (WSL interop) unavailable")

        b1_launch = DAILY_DIR / "bolt-64k-b1-launch" / "isolated-launch"
        b1_service_py = b1_launch / "service.py"
        b1_guard_ps1 = b1_launch / "guard.ps1"
        self.assertEqual(SERVICE_PY.read_bytes(), b1_service_py.read_bytes())
        self.assertEqual(GUARD_PS1.read_bytes(), b1_guard_ps1.read_bytes())

        def _load_bundle_svc(label: str, path: Path):
            spec = importlib.util.spec_from_file_location(f"_test_row2_svc_{label}", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        bundles = (
            ("bolt_64k_launch", _load_bundle_svc("b64k", SERVICE_PY), GUARD_PS1),
            ("bolt_64k_b1_launch", _load_bundle_svc("b1", b1_service_py), b1_guard_ps1),
        )

        for bundle_name, bundle_svc, guard_path in bundles:
            # --- Case 1: Exact Auditor Row 2 interleave (post-check, pre-decision) ---
            with self.subTest(case="row2_interleave", bundle=bundle_name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                port = _pick_free_port()
                fix = _ServiceFixture(root, port)
                ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                ticker.seq = 15
                ticker.start()

                def _sse_ok(handler, body: bytes, call_idx: int) -> None:
                    chunks = _FakeVllmServer.sse_completed_chunks(resp_id=f"resp_row2_{bundle_name}")
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream")
                    handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                    handler.end_headers()
                    for c in chunks:
                        handler.wfile.write(c)
                        handler.wfile.flush()

                srv = _DeferredFakeVllmServer(port, responses_handler=_sse_ok)

                def popen_and_bind(cmd, stdout=None, stderr=None):
                    srv.start()
                    return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                def _interleave_frame18_before_decision(out_dir: Path) -> None:
                    # Strictly AFTER all thermal/contention checks passed and BEFORE ready-decision.json claim!
                    ticker.stop()
                    self.assertTrue((out_dir / "thermal-ready.lock").is_file())
                    self.assertFalse((out_dir / "ready-decision.json").exists())
                    self.assertFalse((fix.service_dir / "warmup-receipt.json").exists())
                    self.assertFalse((fix.service_dir / "ready.json").exists())
                    th_before_bytes = (out_dir / "thermal-status.json").read_bytes()
                    th_before_seq = json.loads(th_before_bytes.decode("utf-8"))["seq"]
                    frame18_seq = th_before_seq + 1

                    guard_win = subprocess.check_output(["wslpath", "-w", str(guard_path)], text=True).strip()
                    out_win = subprocess.check_output(["wslpath", "-w", str(out_dir)], text=True).strip()
                    ps_script = f"""
$ErrorActionPreference='Stop'
$t=$null;$e=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile('{guard_win}',[ref]$t,[ref]$e)
if($e.Count -gt 0){{throw ('parse errors: '+$e.Count)}}
$fn=$ast.FindAll({{param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'SaveAtomic'}},$true)[0]
. ([scriptblock]::Create($fn.Extent.Text))
$Out='{out_win}'
$script:ThermalLockContentionCount=0
$frame=[ordered]@{{
 schema='uaea.n1x.guard_thermal_status.v1';run_id='{fix.run_id}';seq={frame18_seq};case='service';valid=$true
 utc=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
 gpu_temp_c=85.0;gpu_t_limit_c=-2.0;hw_thermal_slowdown=0;sw_thermal_slowdown=1
 warn_sw_samples=1;max_sw_rolling60_s=1.0;thermal_warn_seq=1
 warn_tl12_samples=1;warn_tl5_samples=1;warn_tl0_samples=1;warn_core85_samples=1;warn_core88_samples=0
 max_tl0_rolling60_s=1.0;max_core88_rolling60_s=0.0
 thermal_policy='warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5';stop_reason=$null
}}
SaveAtomic 'thermal-status.json' $frame
"""
                    enc = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
                    proc = subprocess.run(
                        [str(pwsh_path), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    # Main thermal-status.json stayed untouched; Guard claimed ready-decision.json + contended artifacts!
                    self.assertEqual((out_dir / "thermal-status.json").read_bytes(), th_before_bytes)
                    dec = json.loads((out_dir / "ready-decision.json").read_text(encoding="utf-8"))
                    self.assertEqual(dec["decision"], "reject_contention")
                    self.assertEqual(dec["seq"], frame18_seq)
                    self.assertEqual(dec["sw_thermal_slowdown"], 1)
                    self.assertTrue((out_dir / "thermal-status.contended.json").is_file())
                    self.assertTrue((out_dir / "thermal-status.contended.jsonl").is_file())

                try:
                    with self.assertRaises(RuntimeError) as ctx:
                        bundle_svc.run_service(
                            fix.guard_dir,
                            "service",
                            cfg=fix.cfg,
                            serve_args_path=fix.serve_args_path,
                            payload_path=PAYLOAD_PATH,
                            gpu_check_fn=lambda: None,
                            validate_model_shards=False,
                            popen_fn=popen_and_bind,
                            cmdline_fn=fix.fake_cmdline,
                            health_timeout_s=5.0,
                            health_poll_s=0.02,
                            warmup_timeout_s=2.0,
                            stream_poll_s=0.05,
                            thermal_max_wait_s=1.5,
                            thermal_max_age_s=3.0,
                            queue_max_wait_s=0.5,
                            queue_poll_interval_s=0.05,
                            before_ready_decision_fn=_interleave_frame18_before_decision,
                        )
                    self.assertIn("thermal_ready_guard_lock_contention_decision", str(ctx.exception))
                    self.assertFalse((fix.service_dir / "ready.json").exists())
                    self.assertFalse((fix.guard_dir / "thermal-ready.lock").exists())
                    receipt = json.loads((fix.service_dir / "warmup-receipt.json").read_text(encoding="utf-8"))
                    self.assertFalse(receipt["ok"])
                    self.assertEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                    self.assertEqual(receipt["warmup_request"]["server_resp_id"], f"resp_row2_{bundle_name}")
                    self.assertFalse(receipt["post_warmup_gate"]["ready_publish_latch"]["ok"])
                    self.assertEqual(
                        receipt["post_warmup_gate"]["ready_publish_latch"]["ready_decision"]["decision"],
                        "reject_contention",
                    )
                finally:
                    ticker.stop()
                    srv.stop()
                    fix.cleanup_procs()

            # --- Case 2: Clean Control (zero contention -> allow_ready + ok=True + ready.json) ---
            with self.subTest(case="row2_clean_control", bundle=bundle_name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                port = _pick_free_port()
                fix = _ServiceFixture(root, port)
                ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                ticker.start()

                def _sse_ok_ctrl(handler, body: bytes, call_idx: int) -> None:
                    chunks = _FakeVllmServer.sse_completed_chunks(resp_id=f"resp_row2_ctrl_{bundle_name}")
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream")
                    handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                    handler.end_headers()
                    for c in chunks:
                        handler.wfile.write(c)
                        handler.wfile.flush()

                srv = _DeferredFakeVllmServer(port, responses_handler=_sse_ok_ctrl)

                def popen_and_bind_ctrl(cmd, stdout=None, stderr=None):
                    srv.start()
                    return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                try:
                    bundle_svc.run_service(
                        fix.guard_dir,
                        "service",
                        cfg=fix.cfg,
                        serve_args_path=fix.serve_args_path,
                        payload_path=PAYLOAD_PATH,
                        gpu_check_fn=lambda: None,
                        validate_model_shards=False,
                        popen_fn=popen_and_bind_ctrl,
                        cmdline_fn=fix.fake_cmdline,
                        health_timeout_s=5.0,
                        health_poll_s=0.02,
                        warmup_timeout_s=2.0,
                        stream_poll_s=0.05,
                        thermal_max_wait_s=1.5,
                        thermal_max_age_s=3.0,
                        queue_max_wait_s=0.5,
                        queue_poll_interval_s=0.05,
                        on_ready_fn=lambda _r: fix.spawned_procs[0].terminate(),
                    )
                    dec = json.loads((fix.guard_dir / "ready-decision.json").read_text(encoding="utf-8"))
                    self.assertEqual(dec["decision"], "allow_ready")
                    self.assertEqual(dec["run_id"], fix.run_id)
                    receipt_path = fix.service_dir / "warmup-receipt.json"
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    self.assertTrue(receipt["ok"])
                    actual_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                    self.assertEqual(dec["warmup_receipt_sha256"], actual_sha)
                    ready = json.loads((fix.service_dir / "ready.json").read_text(encoding="utf-8"))
                    self.assertEqual(ready["warmup"]["receipt_sha256"], actual_sha)
                    self.assertFalse((fix.guard_dir / "thermal-ready.lock").exists())
                finally:
                    ticker.stop()
                    srv.stop()
                    fix.cleanup_procs()

    def test_ready_decision_posix_short_write_paired_counterexamples_both_bundles(self):
        """Paired POSIX short-write tests on BOTH bolt-64k-launch & bolt-64k-b1-launch:
          - Pair 1 (short write then complete on same fd): first os.write returns 64 B, remaining writes finish ->
            service.run_service() succeeds, ready-decision.json is complete valid JSON, warmup-receipt.json ok=True,
            ready.json published with exact matching SHA-256.
          - Pair 2a (real kernel RLIMIT_FSIZE=64 scoped to ready-decision.json write): 64 B written then EFBIG ->
            claimed 64 B ready-decision.json kept on disk (not unlinked), ready.json NOT published,
            warmup-receipt.json preserves server_terminal_status=='completed', ok=False, ready_decision_short_write.
          - Pair 2b (short write then zero progress n==0): same fail-closed guarantee."""
        import resource

        b1_service_py = DAILY_DIR / "bolt-64k-b1-launch" / "isolated-launch" / "service.py"
        self.assertEqual(SERVICE_PY.read_bytes(), b1_service_py.read_bytes())

        def _load_bundle_svc(label: str, path: Path):
            spec = importlib.util.spec_from_file_location(f"_test_swrite_svc_{label}", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        bundles = (
            ("bolt_64k_launch", _load_bundle_svc("b64k", SERVICE_PY)),
            ("bolt_64k_b1_launch", _load_bundle_svc("b1", b1_service_py)),
        )

        real_open = os.open
        real_write = os.write

        for bundle_name, bundle_svc in bundles:
            for mode in ("short_then_complete", "rlimit_fsize_64", "short_then_zero"):
                with self.subTest(bundle=bundle_name, mode=mode), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    port = _pick_free_port()
                    fix = _ServiceFixture(root, port)
                    ticker = _ThermalTicker(fix.guard_dir, fix.run_id, interval_s=0.05)
                    ticker.start()

                    def _sse_ok(handler, body: bytes, call_idx: int) -> None:
                        chunks = _FakeVllmServer.sse_completed_chunks(resp_id=f"resp_swrite_{mode}_{bundle_name}")
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.send_header("Content-Length", str(sum(len(c) for c in chunks)))
                        handler.end_headers()
                        for c in chunks:
                            handler.wfile.write(c)
                            handler.wfile.flush()

                    srv = _DeferredFakeVllmServer(port, responses_handler=_sse_ok)

                    def popen_and_bind(cmd, stdout=None, stderr=None):
                        srv.start()
                        return fix.fake_popen(cmd, stdout=stdout, stderr=stderr)

                    decision_fd: List[Optional[int]] = [None]
                    write_calls: List[int] = [0]

                    def _tracked_open(p, flags, *a, **kw):
                        fd = real_open(p, flags, *a, **kw)
                        if str(p).endswith("ready-decision.json"):
                            decision_fd[0] = fd
                        return fd

                    def _wrapped_write(fd, data):
                        if decision_fd[0] is not None and fd == decision_fd[0]:
                            write_calls[0] += 1
                            if mode == "short_then_complete":
                                if write_calls[0] == 1 and len(data) > 64:
                                    return real_write(fd, data[:64])
                                return real_write(fd, data)
                            if mode == "short_then_zero":
                                if write_calls[0] == 1 and len(data) > 64:
                                    return real_write(fd, data[:64])
                                return 0
                            if mode == "rlimit_fsize_64":
                                # Real kernel RLIMIT_FSIZE=64 scoped strictly to ready-decision.json write!
                                old_sig = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
                                soft_old, hard_old = resource.getrlimit(resource.RLIMIT_FSIZE)
                                try:
                                    resource.setrlimit(resource.RLIMIT_FSIZE, (64, hard_old))
                                    return real_write(fd, data)
                                finally:
                                    resource.setrlimit(resource.RLIMIT_FSIZE, (soft_old, hard_old))
                                    signal.signal(signal.SIGXFSZ, old_sig)
                        return real_write(fd, data)

                    try:
                        with patch.object(bundle_svc.os, "open", side_effect=_tracked_open),                              patch.object(bundle_svc.os, "write", side_effect=_wrapped_write):
                            if mode == "short_then_complete":
                                bundle_svc.run_service(
                                    fix.guard_dir,
                                    "service",
                                    cfg=fix.cfg,
                                    serve_args_path=fix.serve_args_path,
                                    payload_path=PAYLOAD_PATH,
                                    gpu_check_fn=lambda: None,
                                    validate_model_shards=False,
                                    popen_fn=popen_and_bind,
                                    cmdline_fn=fix.fake_cmdline,
                                    health_timeout_s=5.0,
                                    health_poll_s=0.02,
                                    warmup_timeout_s=2.0,
                                    stream_poll_s=0.05,
                                    thermal_max_wait_s=1.5,
                                    thermal_max_age_s=3.0,
                                    queue_max_wait_s=0.5,
                                    queue_poll_interval_s=0.05,
                                    on_ready_fn=lambda _r: fix.spawned_procs[0].terminate(),
                                )
                                self.assertGreaterEqual(write_calls[0], 2, "must exercise multi-write loop on same fd")
                                dec_path = fix.guard_dir / "ready-decision.json"
                                dec = json.loads(dec_path.read_text(encoding="utf-8"))
                                self.assertEqual(dec["decision"], "allow_ready")
                                receipt_path = fix.service_dir / "warmup-receipt.json"
                                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                                self.assertTrue(receipt["ok"])
                                actual_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                                self.assertEqual(dec["warmup_receipt_sha256"], actual_sha)
                                ready = json.loads((fix.service_dir / "ready.json").read_text(encoding="utf-8"))
                                self.assertEqual(ready["warmup"]["receipt_sha256"], actual_sha)
                            else:
                                with self.assertRaises(RuntimeError) as ctx:
                                    bundle_svc.run_service(
                                        fix.guard_dir,
                                        "service",
                                        cfg=fix.cfg,
                                        serve_args_path=fix.serve_args_path,
                                        payload_path=PAYLOAD_PATH,
                                        gpu_check_fn=lambda: None,
                                        validate_model_shards=False,
                                        popen_fn=popen_and_bind,
                                        cmdline_fn=fix.fake_cmdline,
                                        health_timeout_s=5.0,
                                        health_poll_s=0.02,
                                        warmup_timeout_s=2.0,
                                        stream_poll_s=0.05,
                                        thermal_max_wait_s=1.5,
                                        thermal_max_age_s=3.0,
                                        queue_max_wait_s=0.5,
                                        queue_poll_interval_s=0.05,
                                    )
                                self.assertIn("ready_decision_short_write", str(ctx.exception))
                                self.assertGreaterEqual(write_calls[0], 2)
                                # Claimed ready-decision.json MUST stay on disk (64 B, never unlinked!)
                                dec_path = fix.guard_dir / "ready-decision.json"
                                self.assertTrue(dec_path.is_file())
                                self.assertEqual(dec_path.stat().st_size, 64)
                                # ready.json MUST NOT be published!
                                self.assertFalse((fix.service_dir / "ready.json").exists())
                                self.assertFalse((fix.guard_dir / "thermal-ready.lock").exists())
                                # warmup-receipt.json MUST preserve server completed and record ok=False!
                                receipt = json.loads((fix.service_dir / "warmup-receipt.json").read_text(encoding="utf-8"))
                                self.assertFalse(receipt["ok"])
                                self.assertEqual(receipt["warmup_request"]["server_terminal_status"], "completed")
                                self.assertEqual(
                                    receipt["warmup_request"]["server_resp_id"],
                                    f"resp_swrite_{mode}_{bundle_name}",
                                )
                                self.assertFalse(receipt["post_warmup_gate"]["ready_publish_latch"]["ok"])
                                self.assertTrue(
                                    any("ready_decision_short_write" in r for r in receipt["failure_reasons"]),
                                    receipt["failure_reasons"],
                                )
                    finally:
                        ticker.stop()
                        srv.stop()
                        fix.cleanup_procs()


if __name__ == "__main__":
    unittest.main()

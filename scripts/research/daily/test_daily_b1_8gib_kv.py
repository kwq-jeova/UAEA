"""Pure-CPU verification suite for Path B1 (Bolt 74B + 8 GiB KV + bfloat16/2112 & optional float32/4160).

Includes exact real-entrypoint counterexample tests for all 3 external audit findings (#637):
  - Finding 1: Unified launch + Host cache profile resolution for Plan A, Plan B (float32/4160),
    and explicit aligned retention overrides (bfloat16/4224) with zero manual Host config mutation.
  - Finding 2: Real pilot.run_profile() session-resume cache-regime compatibility guard BEFORE
    writing service-reference.json (protecting s11 / legacy sessions byte-for-byte).
  - Finding 3: Relocated-bundle validate.py relative pinning (detecting tamper inside copied bundle).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

DAILY_DIR = Path(__file__).resolve().parent
if str(DAILY_DIR) not in sys.path:
    sys.path.insert(0, str(DAILY_DIR))

import daily_guard_gate as dgg
import daily_paths
import pilot
import study

B1_BUNDLE = DAILY_DIR / "bolt-64k-b1-launch"
B1_ISO = B1_BUNDLE / "isolated-launch"
B1_START = B1_BUNDLE / "start.sh"
B1_VALIDATE = B1_ISO / "validate.py"
ORIG_BUNDLE = DAILY_DIR / "bolt-64k-launch"
ORIG_ISO = ORIG_BUNDLE / "isolated-launch"
ORIG_START = ORIG_BUNDLE / "start.sh"
FROZEN_OVERLAY_POLICY = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/goal-m3-reassociation-20261113T062312Z/overlay/vllm/utils/n1x_memory_policy.py"
)
B1_OVERLAY_POLICY = Path(
    "/home/wqkan_wsl/uaea-n1x/research-records/path-b1-8gib-kv-overlay-20261205/overlay/vllm/utils/n1x_memory_policy.py"
)
FROZEN_NB_VALIDATE = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/launch/validate.py")
VENV_PY = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/venv/bin/python")

GIB = 1 << 30
KV_1GIB = 1 * GIB
KV_8GIB = 8 * GIB
RESERVE_32GIB = 32 * GIB
BUDGET_40GIB = 40 * GIB


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_guard_fixture(tmp: Path, *, kv_bytes: int, dtype: str | None, retention: int | None, run_id: str = "rid-test", pid: int = 4242) -> Path:
    svc = tmp / "service"
    svc.mkdir(parents=True, exist_ok=True)
    (svc / "manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    ready = {
        "ready": True,
        "url": "http://127.0.0.1:8003",
        "model": "nemotron-bolt-n1x",
        "context": 65536,
        "run_id": run_id,
        "fixed_kv_bytes": kv_bytes,
        "enforce_eager": False,
        "compilation_config": dgg.EXPECTED_CG_COMPILATION_CONFIG,
        "service_pid": pid,
    }
    if dtype is not None:
        ready["mamba_ssm_cache_dtype"] = dtype
    if retention is not None:
        ready["prefix_cache_retention_interval"] = retention
    (svc / "ready.json").write_text(json.dumps(ready), encoding="utf-8")
    return tmp


def _make_cmd(*, kv_bytes: int, dtype: str | None, retention: int) -> list[str]:
    cmd = [
        "/venv/bin/vllm",
        "serve",
        "/model",
        "--max-model-len",
        "65536",
        "--kv-cache-memory-bytes",
        str(kv_bytes),
        "--compilation-config",
        json.dumps(dgg.EXPECTED_CG_COMPILATION_CONFIG),
        "--enable-prefix-caching",
        "--mamba-cache-mode",
        "align",
        "--prefix-cache-retention-interval",
        str(retention),
    ]
    if dtype is not None:
        cmd.extend(["--mamba-ssm-cache-dtype", dtype])
    return cmd


class TestB1MemoryPolicy(unittest.TestCase):
    def setUp(self):
        self.b1 = _load_module("_test_b1_n1x_policy", B1_OVERLAY_POLICY)
        self.frozen = _load_module("_test_frozen_n1x_policy", FROZEN_OVERLAY_POLICY)

    def test_b1_fixed_kv_reserve_accepts_8gib_with_40gib_budget_and_32gib_reserve(self):
        with patch.dict(os.environ, {"UAEA_N1X_NON_KV_RESERVE_BYTES": str(RESERVE_32GIB)}):
            self.assertEqual(self.b1.fixed_kv_reserve(BUDGET_40GIB, KV_8GIB), RESERVE_32GIB)
            self.assertEqual(self.b1.fixed_kv_reserve(BUDGET_40GIB, KV_1GIB), RESERVE_32GIB)

    def test_b1_fixed_kv_reserve_rejects_above_8gib_and_invalid_types(self):
        with patch.dict(os.environ, {"UAEA_N1X_NON_KV_RESERVE_BYTES": str(RESERVE_32GIB)}):
            for bad_kv in (KV_8GIB + 1, 10 * GIB, 0, -1, True, 8.0 * GIB):
                with self.assertRaises(ValueError, msg=f"Should reject kv={bad_kv!r}"):
                    self.b1.fixed_kv_reserve(48 * GIB, bad_kv)

    def test_b1_fixed_kv_reserve_rejects_under_reserved_or_over_budget(self):
        with patch.dict(os.environ, {"UAEA_N1X_NON_KV_RESERVE_BYTES": str(RESERVE_32GIB - 1)}):
            with self.assertRaises(ValueError):
                self.b1.fixed_kv_reserve(BUDGET_40GIB, KV_8GIB)
        with patch.dict(os.environ, {"UAEA_N1X_NON_KV_RESERVE_BYTES": str(RESERVE_32GIB)}):
            with self.assertRaises(ValueError):
                self.b1.fixed_kv_reserve(36 * GIB, KV_8GIB)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UAEA_N1X_NON_KV_RESERVE_BYTES", None)
            with self.assertRaises(ValueError):
                self.b1.fixed_kv_reserve(BUDGET_40GIB, KV_8GIB)

    def test_b1_evaluate_budget_passes_40gib_at_075_and_enforces_commit_and_early_stop(self):
        now = time.time()
        nvml = {"total": 56 * GIB, "used": 3 * GIB, "free": 53 * GIB}
        host_ok = {
            "source": "windows_native",
            "valid": True,
            "utc": now,
            "commit_limit": int(102.48 * GIB),
            "commit_used": 22 * GIB,
            "physical_available": 49 * GIB,
        }
        planned = self.b1.evaluate_budget(
            cuda_free=53 * GIB,
            cuda_total=56 * GIB,
            nvml=nvml,
            host=host_ok,
            wsl_available=30 * GIB,
            explicit_budget=BUDGET_40GIB,
            utilization=0.75,
            now=now,
        )
        self.assertEqual(planned, BUDGET_40GIB)

        with self.assertRaises(ValueError):
            self.b1.evaluate_budget(
                cuda_free=53 * GIB,
                cuda_total=56 * GIB,
                nvml=nvml,
                host=host_ok,
                wsl_available=30 * GIB,
                explicit_budget=BUDGET_40GIB,
                utilization=0.65,
                now=now,
            )

        host_tight = dict(host_ok, commit_used=50 * GIB)
        with self.assertRaises(ValueError):
            self.b1.evaluate_budget(
                cuda_free=53 * GIB,
                cuda_total=56 * GIB,
                nvml=nvml,
                host=host_tight,
                wsl_available=30 * GIB,
                explicit_budget=BUDGET_40GIB,
                utilization=0.75,
                now=now,
            )

    def test_frozen_1gib_policy_still_caps_at_1gib(self):
        with patch.dict(os.environ, {"UAEA_N1X_NON_KV_RESERVE_BYTES": str(RESERVE_32GIB)}):
            self.assertEqual(self.frozen.fixed_kv_reserve(36 * GIB, KV_1GIB), RESERVE_32GIB)
            with self.assertRaises(ValueError):
                self.frozen.fixed_kv_reserve(BUDGET_40GIB, KV_8GIB)


class TestB1StartShAndValidation(unittest.TestCase):
    def _run(self, cmd, *, env=None):
        run_env = dict(os.environ)
        run_env.pop("UAEA_B1_MAMBA_SSM_DTYPE", None)
        run_env.pop("UAEA_B1_RETENTION_INTERVAL", None)
        if env:
            run_env.update(env)
        return subprocess.run(cmd, capture_output=True, text=True, env=run_env)

    def test_b1_print_args_default_plan_a(self):
        res = self._run(["bash", str(B1_START), "--print-args"])
        self.assertEqual(res.returncode, 0, res.stderr)
        argv = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(argv[1], "serve")
        self.assertEqual(argv[argv.index("--kv-cache-memory-bytes") + 1], str(KV_8GIB))
        self.assertEqual(argv[argv.index("--gpu-memory-utilization") + 1], "0.75")
        self.assertEqual(argv[argv.index("--mamba-ssm-cache-dtype") + 1], "bfloat16")
        self.assertEqual(argv[argv.index("--mamba-cache-mode") + 1], "align")
        self.assertEqual(argv[argv.index("--prefix-cache-retention-interval") + 1], "2112")
        self.assertEqual(argv[argv.index("--max-model-len") + 1], "65536")
        self.assertEqual(argv[argv.index("--max-num-batched-tokens") + 1], "256")
        self.assertEqual(argv[argv.index("--dtype") + 1], "bfloat16")
        self.assertIn("--enable-prefix-caching", argv)
        self.assertIn("--exclude-tools-when-tool-choice-none", argv)
        self.assertNotIn("--enforce-eager", argv)
        self.assertEqual(
            json.loads(argv[argv.index("--compilation-config") + 1]),
            {"mode": 0, "cudagraph_mode": "FULL_DECODE_ONLY", "cudagraph_capture_sizes": [1]},
        )

    def test_b1_print_args_optional_plan_b_fp32_flag_and_env(self):
        for cmd, env in (
            (["bash", str(B1_START), "--print-args", "--plan-b-fp32"], None),
            (["bash", str(B1_START), "--print-args", "--mamba-ssm-cache-dtype", "float32"], None),
            (["bash", str(B1_START), "--print-args"], {"UAEA_B1_MAMBA_SSM_DTYPE": "float32"}),
        ):
            res = self._run(cmd, env=env)
            self.assertEqual(res.returncode, 0, f"cmd={cmd} env={env} stderr={res.stderr}")
            argv = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(argv[argv.index("--kv-cache-memory-bytes") + 1], str(KV_8GIB))
            self.assertEqual(argv[argv.index("--mamba-ssm-cache-dtype") + 1], "float32")
            self.assertEqual(argv[argv.index("--prefix-cache-retention-interval") + 1], "4160")

        res_zero = self._run(
            ["bash", str(B1_START), "--print-args", "--mamba-ssm-cache-dtype", "float32", "--prefix-cache-retention-interval", "0"]
        )
        self.assertEqual(res_zero.returncode, 0, res_zero.stderr)
        argv0 = json.loads(res_zero.stdout.strip().splitlines()[-1])
        self.assertEqual(argv0[argv0.index("--prefix-cache-retention-interval") + 1], "0")

        res_2x = self._run(
            ["bash", str(B1_START), "--print-args", "--mamba-ssm-cache-dtype", "float32", "--prefix-cache-retention-interval", "8320"]
        )
        self.assertEqual(res_2x.returncode, 0, res_2x.stderr)
        argv2x = json.loads(res_2x.stdout.strip().splitlines()[-1])
        self.assertEqual(argv2x[argv2x.index("--prefix-cache-retention-interval") + 1], "8320")

    def test_b1_print_args_rejects_misaligned_fp32_2112_and_invalid_inputs(self):
        bad_cases = [
            (["bash", str(B1_START), "--print-args", "--mamba-ssm-cache-dtype", "float32", "--prefix-cache-retention-interval", "2112"], None),
            (["bash", str(B1_START), "--print-args"], {"UAEA_B1_MAMBA_SSM_DTYPE": "float32", "UAEA_B1_RETENTION_INTERVAL": "2112"}),
            (["bash", str(B1_START), "--print-args", "--mamba-ssm-cache-dtype", "bfloat16", "--prefix-cache-retention-interval", "4160"], None),
            (["bash", str(B1_START), "--print-args", "--mamba-ssm-cache-dtype", "fp8"], None),
            (["bash", str(B1_START), "--print-args", "--prefix-cache-retention-interval", "-2112"], None),
            (["bash", str(B1_START), "--print-args", "--prefix-cache-retention-interval", "abc"], None),
        ]
        for cmd, env in bad_cases:
            res = self._run(cmd, env=env)
            self.assertNotEqual(res.returncode, 0, f"Expected loud failure for cmd={cmd} env={env}")

    def test_frozen_1gib_validate_and_print_args_still_pass(self):
        res_v = self._run([str(VENV_PY), "-I", "-B", str(FROZEN_NB_VALIDATE)])
        self.assertEqual(res_v.returncode, 0, res_v.stderr)
        self.assertIn("CHECK PASS", res_v.stdout)

        res_p = self._run(["bash", str(ORIG_START), "--print-args"])
        self.assertEqual(res_p.returncode, 0, res_p.stderr)
        argv = json.loads(res_p.stdout.strip().splitlines()[-1])
        self.assertEqual(argv[argv.index("--kv-cache-memory-bytes") + 1], str(KV_1GIB))
        self.assertEqual(argv[argv.index("--mamba-ssm-cache-dtype") + 1], "bfloat16")
        self.assertEqual(argv[argv.index("--prefix-cache-retention-interval") + 1], "2112")

    def test_finding3_relocated_bundle_validate_passes_clean_and_catches_tampered_copy(self):
        """Finding 3 exact counterexample: copy bolt-64k-b1-launch/ to tmp_path and tamper guard.ps1."""
        res_orig = self._run([str(VENV_PY), "-I", "-B", str(B1_VALIDATE)])
        self.assertEqual(res_orig.returncode, 0, res_orig.stderr)
        self.assertIn("CHECK PASS", res_orig.stdout)

        with tempfile.TemporaryDirectory() as td:
            copied_bundle = Path(td) / "bolt-64k-b1-launch"
            shutil.copytree(B1_BUNDLE, copied_bundle)
            copied_validate = copied_bundle / "isolated-launch/validate.py"
            copied_guard = copied_bundle / "isolated-launch/guard.ps1"
            copied_sha = copied_bundle / "isolated-launch/SHA256.json"

            # (a) Unmodified relocated copy MUST pass
            ok = self._run([str(VENV_PY), "-I", "-B", str(copied_validate)])
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("CHECK PASS", ok.stdout)

            # (b) Append a comment line to the copy's guard.ps1 -> copy's validate.py MUST FAIL loudly
            guard_orig_bytes = copied_guard.read_bytes()
            copied_guard.write_bytes(guard_orig_bytes + b"\n# audit tamper counterexample\n")
            bad_tamper = self._run([str(VENV_PY), "-I", "-B", str(copied_validate)])
            self.assertNotEqual(bad_tamper.returncode, 0, "Relocated validate.py failed to catch tampered guard.ps1")
            self.assertIn("guard.ps1", bad_tamper.stderr)

            # Restore guard.ps1, then verify absolute path in bundle_files is rejected loudly
            copied_guard.write_bytes(guard_orig_bytes)
            pins = json.loads(copied_sha.read_text(encoding="utf-8"))
            abs_pins = json.loads(json.dumps(pins))
            abs_pins["bundle_files"][str(B1_ISO / "guard.ps1")] = abs_pins["bundle_files"].pop("isolated-launch/guard.ps1")
            copied_sha.write_text(json.dumps(abs_pins), encoding="utf-8")
            bad_abs = self._run([str(VENV_PY), "-I", "-B", str(copied_validate)])
            self.assertNotEqual(bad_abs.returncode, 0)

            # Missing required bundle_files entry is rejected loudly
            missing_pins = json.loads(json.dumps(pins))
            missing_pins["bundle_files"].pop("isolated-launch/guard.ps1")
            copied_sha.write_text(json.dumps(missing_pins), encoding="utf-8")
            bad_miss = self._run([str(VENV_PY), "-I", "-B", str(copied_validate)])
            self.assertNotEqual(bad_miss.returncode, 0)


class TestFinding1UnifiedLaunchAndHostBinding(unittest.TestCase):
    """Finding 1 real-entrypoint tests: NO manual Host config mutation; uses real launch_config() + start.sh."""

    def _print_args(self, *, env: dict[str, str]):
        run_env = dict(os.environ)
        run_env.pop("UAEA_B1_MAMBA_SSM_DTYPE", None)
        run_env.pop("UAEA_B1_RETENTION_INTERVAL", None)
        run_env.update(env)
        res = subprocess.run(["bash", str(B1_START), "--print-args"], capture_output=True, text=True, env=run_env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout.strip().splitlines()[-1])

    def test_real_entrypoint_plan_a_plan_b_and_aligned_override_bind_identically(self):
        svc_mod = _load_module("_test_b1_service_f1", B1_ISO / "service.py")
        cases = [
            ("plan_a_default", {"UAEA_LAUNCH_BUNDLE": "bolt-64k-b1-launch"}, "bfloat16", 2112),
            ("plan_b_fp32", {"UAEA_LAUNCH_BUNDLE": "bolt-64k-b1-launch", "UAEA_B1_MAMBA_SSM_DTYPE": "float32"}, "float32", 4160),
            (
                "aligned_override_4224",
                {
                    "UAEA_LAUNCH_BUNDLE": "bolt-64k-b1-launch",
                    "UAEA_B1_MAMBA_SSM_DTYPE": "bfloat16",
                    "UAEA_B1_RETENTION_INTERVAL": "4224",
                },
                "bfloat16",
                4224,
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, env_overrides, exp_dtype, exp_ret in cases:
                with self.subTest(case=name):
                    # 1) Launch side: start.sh --print-args produces real argv
                    live_argv = self._print_args(env=env_overrides)
                    # 2) Launch side: service.py resolves identical expectations from real config.json
                    with patch.dict(os.environ, env_overrides, clear=False):
                        os.environ.pop("UAEA_B1_MAMBA_SSM_DTYPE", None) if "UAEA_B1_MAMBA_SSM_DTYPE" not in env_overrides else None
                        os.environ.pop("UAEA_B1_RETENTION_INTERVAL", None) if "UAEA_B1_RETENTION_INTERVAL" not in env_overrides else None
                        real_cfg = daily_paths.launch_config()
                        svc_exp = svc_mod.resolve_service_cache_expectations(real_cfg)
                        self.assertEqual(svc_exp["fixed_kv_bytes"], KV_8GIB)
                        self.assertEqual(svc_exp["mamba_ssm_cache_dtype"], exp_dtype)
                        self.assertEqual(svc_exp["prefix_cache_retention_interval"], exp_ret)

                        # 3) Host side: verify_ready_and_service_binding uses unmodified real_cfg + env
                        g = _make_guard_fixture(
                            Path(td) / name, kv_bytes=KV_8GIB, dtype=exp_dtype, retention=exp_ret
                        )
                        bound = dgg.verify_ready_and_service_binding(
                            g, real_cfg, cmdline_fn=lambda pid, a=live_argv: a if pid == 4242 else None
                        )
                        self.assertTrue(bound["verified"])
                        self.assertEqual(bound["fixed_kv_bytes"], KV_8GIB)
                        self.assertEqual(bound["mamba_ssm_cache_dtype"], exp_dtype)
                        self.assertEqual(bound["prefix_cache_retention_interval"], exp_ret)

    def test_real_entrypoint_cross_bindings_and_1gib_env_isolation_reject_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            g_plan_a = _make_guard_fixture(Path(td) / "ga", kv_bytes=KV_8GIB, dtype="bfloat16", retention=2112)
            cmd_plan_a = self._print_args(env={})
            g_plan_b = _make_guard_fixture(Path(td) / "gb", kv_bytes=KV_8GIB, dtype="float32", retention=4160)
            cmd_plan_b = self._print_args(env={"UAEA_B1_MAMBA_SSM_DTYPE": "float32"})

            # Plan A Host vs Plan B ready/cmdline -> REJECT
            with patch.dict(os.environ, {"UAEA_LAUNCH_BUNDLE": "bolt-64k-b1-launch"}, clear=False):
                os.environ.pop("UAEA_B1_MAMBA_SSM_DTYPE", None)
                os.environ.pop("UAEA_B1_RETENTION_INTERVAL", None)
                cfg_b1 = daily_paths.launch_config()
                with self.assertRaises(RuntimeError):
                    dgg.verify_ready_and_service_binding(g_plan_b, cfg_b1, cmdline_fn=lambda _: cmd_plan_b)

            # Plan B Host vs Plan A ready/cmdline -> REJECT
            with patch.dict(
                os.environ,
                {"UAEA_LAUNCH_BUNDLE": "bolt-64k-b1-launch", "UAEA_B1_MAMBA_SSM_DTYPE": "float32"},
                clear=False,
            ):
                os.environ.pop("UAEA_B1_RETENTION_INTERVAL", None)
                cfg_b1 = daily_paths.launch_config()
                with self.assertRaises(RuntimeError):
                    dgg.verify_ready_and_service_binding(g_plan_a, cfg_b1, cmdline_fn=lambda _: cmd_plan_a)

            # Default 1 GiB bundle MUST strictly ignore B1 env overrides & reject B1 Plan B service
            with patch.dict(
                os.environ,
                {"UAEA_B1_MAMBA_SSM_DTYPE": "float32", "UAEA_B1_RETENTION_INTERVAL": "4160"},
                clear=False,
            ):
                os.environ.pop("UAEA_LAUNCH_BUNDLE", None)
                cfg_1g = daily_paths.launch_config()
                exp_1g = dgg.resolve_expected_cache_binding(cfg_1g)
                self.assertEqual(exp_1g["fixed_kv_bytes"], KV_1GIB)
                self.assertEqual(exp_1g["mamba_ssm_cache_dtype"], "bfloat16")
                self.assertEqual(exp_1g["prefix_cache_retention_interval"], 2112)
                with self.assertRaises(RuntimeError):
                    dgg.verify_ready_and_service_binding(g_plan_b, cfg_1g, cmdline_fn=lambda _: cmd_plan_b)


    def test_dual_explicit_plan_b_help_and_independent_process_binding(self):
        """Service flags and the separate Host environment independently select their cache regime."""
        clean_env = dict(os.environ)
        for key in ("UAEA_LAUNCH_BUNDLE", "UAEA_B1_MAMBA_SSM_DTYPE", "UAEA_B1_RETENTION_INTERVAL"):
            clean_env.pop(key, None)

        help_text = subprocess.check_output(["bash", str(B1_START), "--help"], text=True, env=clean_env)
        self.assertIn("bash scripts/research/daily/bolt-64k-b1-launch/start.sh --plan-b-fp32", help_text)
        host_commands = (
            "export UAEA_LAUNCH_BUNDLE=bolt-64k-b1-launch",
            "export UAEA_B1_MAMBA_SSM_DTYPE=float32",
            "bash scripts/research/daily/start_runtime.sh b1_fp32_trial",
        )
        self.assertIn("\n".join(host_commands), "\n".join(line.strip() for line in help_text.splitlines()))

        # Only /proc cmdline is simulated. The child loads the normal Host config itself.
        host_probe = """
import json, sys
from pathlib import Path
from daily_guard_gate import verify_ready_and_service_binding
from daily_paths import launch_config

argv = json.load(sys.stdin)
bound = verify_ready_and_service_binding(
    Path(sys.argv[1]), launch_config(), cmdline_fn=lambda pid: argv if pid == 4242 else None
)
print(json.dumps(bound))
"""
        for flags, dtype, interval, host_selectors in (
            ([], "bfloat16", 2112, [None]),
            (["--plan-b-fp32"], "float32", 4160, [None, "float32"]),
        ):
            printed = subprocess.check_output(["bash", str(B1_START), *flags, "--print-args"], text=True, env=clean_env)
            argv = json.loads(printed.splitlines()[-1])
            kv = int(argv[argv.index("--kv-cache-memory-bytes") + 1])
            service_dtype = argv[argv.index("--mamba-ssm-cache-dtype") + 1]
            retention = int(argv[argv.index("--prefix-cache-retention-interval") + 1])
            self.assertEqual((kv, service_dtype, retention), (KV_8GIB, dtype, interval))
            with tempfile.TemporaryDirectory() as tmp:
                guard = _make_guard_fixture(Path(tmp), kv_bytes=kv, dtype=service_dtype, retention=retention)
                for selector in host_selectors:
                    with self.subTest(service=dtype, host=selector or "bundle only"):
                        env = dict(clean_env, UAEA_LAUNCH_BUNDLE="bolt-64k-b1-launch")
                        if selector:
                            env["UAEA_B1_MAMBA_SSM_DTYPE"] = selector
                        host = subprocess.run(
                            [sys.executable, "-B", "-c", host_probe, str(guard)], cwd=DAILY_DIR,
                            input=json.dumps(argv), env=env, capture_output=True, text=True,
                        )
                        if dtype == "float32" and selector is None:
                            self.assertNotEqual(host.returncode, 0)
                            self.assertIn("got 'float32', expected 'bfloat16'", host.stderr)
                        else:
                            self.assertEqual(host.returncode, 0, host.stderr)
                            bound = json.loads(host.stdout)
                            self.assertTrue(bound["verified"])
                            self.assertEqual(bound["fixed_kv_bytes"], KV_8GIB)
                            self.assertEqual(bound["mamba_ssm_cache_dtype"], dtype)
                            self.assertEqual(bound["prefix_cache_retention_interval"], interval)


class TestFinding2SessionResumeCompatibilityGuard(unittest.TestCase):
    """Finding 2 exact counterexample via real pilot.run_profile()."""

    def setUp(self):
        self._saved_study_P = dict(study.P)
        self._saved_study_attrs = {
            k: getattr(study, k, None)
            for k in (
                "INPUT_ORIGIN",
                "CPU",
                "CPU_MODE",
                "CPU_RUN_NAME",
                "PHASE",
                "ARM",
                "GOAL_PROJECTION_MODE",
                "GOAL_PROJECTION_LOCK_MODE",
                "GOAL_PROJECTION_POLICY",
            )
        }

    def tearDown(self):
        study.P.clear()
        study.P.update(self._saved_study_P)
        for k, v in self._saved_study_attrs.items():
            setattr(study, k, v)

    def _pilot_args(self, *, profile: str, guard_dir: Path):
        return argparse.Namespace(
            profile=profile,
            guard=guard_dir,
            input_file=None,
            branch_from=None,
            cpu_fixture=False,
            cpu_form_fixture=False,
            rehearsal=False,
            goal_projection_mode="shadow_capture",
            goal_max_age_turns=4,
            goal_max_compactions=1,
        )

    def _s11_shaped_legacy_ref(self) -> dict:
        return {
            "guard": "/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261205T102938Z-a41e1df3",
            "run_id": "7590bc21-ab2a-4999-8bba-f808509d30c9",
            "scope": "references existing protected service; does not launch or reconfigure it",
            "service_pid": 657,
            "context": 65536,
            "fixed_kv_bytes": KV_1GIB,
            "compilation_config": dgg.EXPECTED_CG_COMPILATION_CONFIG,
            "enforce_eager": False,
            "enable_prefix_caching": True,
            "mamba_cache_mode": "align",
            "prefix_cache_retention_interval": 2112,
        }

    def test_resume_s11_under_b1_8gib_rejects_before_write_and_leaves_files_byte_identical(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "real-user/step1a_s11"
            home.mkdir(parents=True)
            latest_bytes = json.dumps(
                {"checkpoint": "/tmp/fake-turn-13", "thread": "t1", "state_recoverable": True, "delivery_complete": True},
                indent=2,
            ).encode("utf-8")
            ref_bytes = json.dumps(self._s11_shaped_legacy_ref(), indent=2).encode("utf-8")
            (home / "latest.json").write_bytes(latest_bytes)
            (home / "service-reference.json").write_bytes(ref_bytes)

            guard_b1 = _make_guard_fixture(root / "guard_b1", kv_bytes=KV_8GIB, dtype="bfloat16", retention=2112, run_id="rid-b1", pid=9901)
            b1_binding = {
                "verified": True,
                "run_id": "rid-b1",
                "service_pid": 9901,
                "context": 65536,
                "fixed_kv_bytes": KV_8GIB,
                "compilation_config": dgg.EXPECTED_CG_COMPILATION_CONFIG,
                "enforce_eager": False,
                "enable_prefix_caching": True,
                "mamba_cache_mode": "align",
                "mamba_ssm_cache_dtype": "bfloat16",
                "prefix_cache_retention_interval": 2112,
            }

            with patch.object(pilot, "owned_guard", return_value=b1_binding), patch.object(
                pilot, "line_reader", return_value=lambda _p: "/quit"
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    pilot.run_profile(self._pilot_args(profile="step1a_s11", guard_dir=guard_b1), home)
            self.assertIn("incompatible service cache regime", str(ctx.exception))
            self.assertEqual((home / "service-reference.json").read_bytes(), ref_bytes)
            self.assertEqual((home / "latest.json").read_bytes(), latest_bytes)
            self.assertFalse((home / "runs").exists())

    def test_resume_explicit_b1_plan_a_under_plan_b_rejects_before_write(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "real-user/step1a_s12"
            home.mkdir(parents=True)
            ref_a = dict(self._s11_shaped_legacy_ref(), fixed_kv_bytes=KV_8GIB, mamba_ssm_cache_dtype="bfloat16", prefix_cache_retention_interval=2112)
            ref_bytes = json.dumps(ref_a, indent=2).encode("utf-8")
            (home / "service-reference.json").write_bytes(ref_bytes)
            guard_fp32 = _make_guard_fixture(root / "guard_fp32", kv_bytes=KV_8GIB, dtype="float32", retention=4160, run_id="rid-fp32", pid=9902)
            fp32_binding = {
                "verified": True,
                "run_id": "rid-fp32",
                "service_pid": 9902,
                "context": 65536,
                "fixed_kv_bytes": KV_8GIB,
                "compilation_config": dgg.EXPECTED_CG_COMPILATION_CONFIG,
                "enforce_eager": False,
                "enable_prefix_caching": True,
                "mamba_cache_mode": "align",
                "mamba_ssm_cache_dtype": "float32",
                "prefix_cache_retention_interval": 4160,
            }
            with patch.object(pilot, "owned_guard", return_value=fp32_binding), patch.object(
                pilot, "line_reader", return_value=lambda _p: "/quit"
            ):
                with self.assertRaises(RuntimeError):
                    pilot.run_profile(self._pilot_args(profile="step1a_s12", guard_dir=guard_fp32), home)
            self.assertEqual((home / "service-reference.json").read_bytes(), ref_bytes)

    def test_same_config_1gib_restart_with_new_run_id_and_brand_new_b1_profile_both_succeed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # (a) Existing 1 GiB session resumed on a freshly restarted 1 GiB service (new run_id & pid) -> SUCCEEDS (/quit, 0 turns)
            home_s11 = root / "real-user/step1a_s11"
            home_s11.mkdir(parents=True)
            (home_s11 / "latest.json").write_text(json.dumps({"checkpoint": "/tmp/t13", "thread": "t1"}), encoding="utf-8")
            (home_s11 / "service-reference.json").write_text(json.dumps(self._s11_shaped_legacy_ref()), encoding="utf-8")
            guard_1g_new = _make_guard_fixture(root / "guard_1g_new", kv_bytes=KV_1GIB, dtype="bfloat16", retention=2112, run_id="rid-1g-restarted", pid=7777)
            binding_1g_new = {
                "verified": True,
                "run_id": "rid-1g-restarted",
                "service_pid": 7777,
                "context": 65536,
                "fixed_kv_bytes": KV_1GIB,
                "compilation_config": dgg.EXPECTED_CG_COMPILATION_CONFIG,
                "enforce_eager": False,
                "enable_prefix_caching": True,
                "mamba_cache_mode": "align",
                "mamba_ssm_cache_dtype": "bfloat16",
                "prefix_cache_retention_interval": 2112,
            }
            with patch.object(pilot, "owned_guard", return_value=binding_1g_new), patch.object(
                pilot, "line_reader", return_value=lambda _p: "/quit"
            ):
                pilot.run_profile(self._pilot_args(profile="step1a_s11", guard_dir=guard_1g_new), home_s11)
            updated_ref = json.loads((home_s11 / "service-reference.json").read_text(encoding="utf-8"))
            self.assertEqual(updated_ref["run_id"], "rid-1g-restarted")
            self.assertEqual(updated_ref["service_pid"], 7777)
            self.assertEqual(updated_ref["fixed_kv_bytes"], KV_1GIB)
            self.assertEqual(updated_ref["mamba_ssm_cache_dtype"], "bfloat16")
            self.assertFalse((home_s11 / "runs").exists())

            # (b) Brand-new profile with B1 8 GiB -> SUCCEEDS (/quit, 0 turns)
            home_new = root / "real-user/step1a_s12_b1"
            home_new.mkdir(parents=True)
            guard_b1 = _make_guard_fixture(root / "guard_b1_new", kv_bytes=KV_8GIB, dtype="bfloat16", retention=2112, run_id="rid-b1-new", pid=8888)
            binding_b1 = dict(binding_1g_new, run_id="rid-b1-new", service_pid=8888, fixed_kv_bytes=KV_8GIB)
            with patch.object(pilot, "owned_guard", return_value=binding_b1), patch.object(
                pilot, "line_reader", return_value=lambda _p: "/quit"
            ):
                pilot.run_profile(self._pilot_args(profile="step1a_s12_b1", guard_dir=guard_b1), home_new)
            new_ref = json.loads((home_new / "service-reference.json").read_text(encoding="utf-8"))
            self.assertEqual(new_ref["fixed_kv_bytes"], KV_8GIB)
            self.assertEqual(new_ref["mamba_ssm_cache_dtype"], "bfloat16")
            self.assertEqual(new_ref["prefix_cache_retention_interval"], 2112)
            self.assertFalse((home_new / "runs").exists())

            # (c) Existing session with latest.json but missing service-reference.json -> FAILS loudly
            home_orphan = root / "real-user/step1a_orphan"
            home_orphan.mkdir(parents=True)
            (home_orphan / "latest.json").write_text(json.dumps({"checkpoint": "/tmp/t1", "thread": "t1"}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                dgg.verify_session_service_reference_compatibility(home_orphan, binding_b1)

            # (d) Ambiguous legacy record (8 GiB without mamba_ssm_cache_dtype) -> FAILS loudly
            with self.assertRaises(RuntimeError):
                dgg.resolve_persisted_service_reference_cache_regime({"fixed_kv_bytes": KV_8GIB, "prefix_cache_retention_interval": 2112})


class TestDailyPathsAndServiceHelper(unittest.TestCase):
    def test_daily_paths_defaults_to_1gib_s11_and_switches_explicitly_to_b1(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UAEA_LAUNCH_BUNDLE", None)
            self.assertEqual(daily_paths.launch_bundle_dir(), ORIG_BUNDLE)
            self.assertEqual(daily_paths.launch_config()["fixed_kv_bytes"], KV_1GIB)

        with patch.dict(os.environ, {"UAEA_LAUNCH_BUNDLE": "bolt-64k-b1-launch"}):
            self.assertEqual(daily_paths.launch_bundle_dir(), B1_BUNDLE)
            b1_cfg = daily_paths.launch_config()
            self.assertEqual(b1_cfg["fixed_kv_bytes"], KV_8GIB)
            self.assertEqual(b1_cfg["engine_budget_bytes"], BUDGET_40GIB)
            self.assertEqual(b1_cfg["mamba_ssm_cache_dtype"], "bfloat16")
            self.assertEqual(b1_cfg["prefix_cache_retention_interval"], 2112)

        with patch.dict(os.environ, {"UAEA_LAUNCH_BUNDLE": "nonexistent-bundle"}):
            with self.assertRaises(ValueError):
                daily_paths.launch_bundle_dir()

    def test_legacy_1gib_binding_and_invalid_configs(self):
        with tempfile.TemporaryDirectory() as td:
            g1 = _make_guard_fixture(Path(td) / "g1", kv_bytes=KV_1GIB, dtype=None, retention=None)
            cfg1 = {"port": 8003, "model": "nemotron-bolt-n1x", "context": 65536, "fixed_kv_bytes": KV_1GIB}
            cmd1 = _make_cmd(kv_bytes=KV_1GIB, dtype="bfloat16", retention=2112)
            b1 = dgg.verify_ready_and_service_binding(g1, cfg1, cmdline_fn=lambda pid: cmd1 if pid == 4242 else None)
            self.assertEqual(b1["fixed_kv_bytes"], KV_1GIB)
            self.assertEqual(b1["mamba_ssm_cache_dtype"], "bfloat16")
            self.assertEqual(b1["prefix_cache_retention_interval"], 2112)

        with self.assertRaises(ValueError):
            dgg.resolve_expected_cache_binding(
                {"fixed_kv_bytes": KV_8GIB, "mamba_ssm_cache_dtype": "float32", "prefix_cache_retention_interval": 2112}
            )
        with self.assertRaises(ValueError):
            dgg.resolve_expected_cache_binding(
                {"fixed_kv_bytes": KV_1GIB, "mamba_ssm_cache_dtype": "float32", "prefix_cache_retention_interval": 4160}
            )
        with self.assertRaises(ValueError):
            dgg.resolve_expected_cache_binding({"fixed_kv_bytes": KV_8GIB + 1})


if __name__ == "__main__":
    unittest.main()

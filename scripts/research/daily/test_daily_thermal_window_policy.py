"""Pure-CPU verification of the v2.6 continuous-window thermal policy.

Covers:
  1. The REAL guard.ps1 thermal evaluator (functions extracted from guard.ps1 via the PowerShell AST and executed
     in pwsh with a synthetic monotonic clock): real recorded raw prefixes (step1a_s04 Turn 2 and chunk=128 Run 02)
     plus explicitly labeled synthetic counterexamples.
  2. daily_guard_gate.verify_guard_thermal_ready / closeout_turn_guard_gate transient T.Limit <= 5C semantics.
  3. Formal pilot.run_profile() post-turn closeout with a transient T.Limit = 5C (recovering vs not recovering).
  4. step1a_progress_summary.py 3-column formal baseline split (old s04 / new s05+ / cumulative).
ZERO live GPU, ZERO :8003 access, ZERO writes outside temporary directories.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
DAILY = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(DAILY)]

import daily_guard_gate as dgg  # noqa: E402
import pilot  # noqa: E402
import study  # noqa: E402
import test_daily_audit_p1_replay as p1  # noqa: E402  (module import only; its TestCases are not re-collected)

GUARD_PS1 = DAILY / "bolt-64k-launch/isolated-launch/guard.ps1"
LAUNCH_CONFIG = DAILY / "bolt-64k-launch/isolated-launch/config.json"
SUMMARY_SCRIPT = p1.SUMMARY_SCRIPT

REAL_PREFIXES = {
    "real_s04_turn2_prefix": {
        "path": Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261203T021209Z-94f20392/resource-samples.jsonl"),
        "sha256": "7cb83e3a274b02629b75bf57edffc2f153378b41171f6a8bed3cf4dbc8a8b257",
    },
    "real_chunk128_run02_prefix": {
        "path": Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/chunk128_trial_20261203_02/resource-samples.jsonl"),
        "sha256": "6af261e5240c438c44384628f4186c931323888273014338b8c1c6f92a906f42",
    },
}

_HARNESS = r"""
$ErrorActionPreference='Stop'
$guardPath='__GUARD__'
$inputPath='__INPUT__'
$tokens=$null;$errs=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($guardPath,[ref]$tokens,[ref]$errs)
if($errs.Count -gt 0){throw ('guard.ps1 parse errors: '+$errs.Count)}
$wanted=@('Mono','Seconds','SaveAtomic','ResetThermalWatchdogWindow','EvaluateThermal')
$funcs=@($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst]},$true) | Where-Object { $wanted -contains $_.Name })
if($funcs.Count -ne $wanted.Count){throw ('missing guard.ps1 functions; found: '+(($funcs|ForEach-Object{$_.Name}) -join ','))}
foreach($f in $funcs){ . ([scriptblock]::Create($f.Extent.Text)) }
$initRe='^\$script:(ThermalStartTicks|LastValidThermalTicks|Tl\d+SinceTicks|MaxTl\d+SpanS|Core85SinceTicks|MaxCore85SpanS|PeakTempC|MinTLimitC|ThermalWarnEpisodes|ActiveThermalWarn)='
$inits=@($ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.AssignmentStatementAst] -and $_.Extent.Text -match $initRe })
$freq=[double][Diagnostics.Stopwatch]::Frequency
$script:FakeTicks=[long]0
function Mono { return [long]$script:FakeTicks }
$RunId='uaea-thermal-policy-cpu-test'
$Out=Join-Path ([IO.Path]::GetTempPath()) ('uaea-thermal-'+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($Out)
$inp=[IO.File]::ReadAllText($inputPath)|ConvertFrom-Json
$results=[Collections.Generic.List[object]]::new()
try{
 foreach($sc in $inp.scenarios){
  foreach($st in $inits){ . ([scriptblock]::Create($st.Extent.Text)) }
  $script:FakeTicks=[long]([double]$sc.samples[0].t*$freq)
  $script:ThermalStartTicks=Mono;$script:LastValidThermalTicks=$null
  ResetThermalWatchdogWindow
  $stops=[Collections.Generic.List[object]]::new()
  $firstStop=$null;$firstIdx=-1;$i=0
  foreach($s in $sc.samples){
   $script:FakeTicks=[long]([double]$s.t*$freq)
   $x=[pscustomobject]@{case='service';utc=[double]$s.t;windows=[pscustomobject]@{seq=($i+1)};wsl_gpu=[pscustomobject]@{thermal_valid=[int]$s.valid;gpu_temp_c=[double]$s.temp;gpu_t_limit_c=[double]$s.tl;hw_thermal_slowdown=[int]$s.hw;sw_thermal_slowdown=[int]$s.sw}}
   $r=EvaluateThermal $x $true
   if($r){
    $stops.Add([ordered]@{index=$i;reason=[string]$r})
    if($null -eq $firstStop){$firstStop=[string]$r;$firstIdx=$i}
   }
   $i++
   if($r -and $sc.stop_on_first){break}
  }
  $status=[IO.File]::ReadAllText((Join-Path $Out 'thermal-status.json'))|ConvertFrom-Json
  $results.Add([ordered]@{name=[string]$sc.name;first_stop=$firstStop;first_stop_index=$firstIdx;samples_evaluated=$i;stops=@($stops);init_statements=$inits.Count;final_status=$status})
 }
}finally{ Remove-Item -LiteralPath $Out -Recurse -Force -ErrorAction SilentlyContinue }
Write-Output (ConvertTo-Json -InputObject @($results) -Depth 8 -Compress)
"""


def _pwsh_path() -> Optional[Path]:
    try:
        cfg = json.loads(LAUNCH_CONFIG.read_text(encoding="utf-8"))
        win = cfg.get("powershell_windows")
        if not win or shutil.which("wslpath") is None:
            return None
        p = Path(subprocess.check_output(["wslpath", "-u", win], text=True).strip())
        return p if p.is_file() else None
    except Exception:
        return None


def _wslpath_w(p: Path) -> str:
    return subprocess.check_output(["wslpath", "-w", str(p)], text=True).strip()


def _sample(t: float, temp: float, tl: float, hw: int = 0, sw: int = 0, valid: int = 1) -> Dict[str, Any]:
    return {"t": float(t), "temp": float(temp), "tl": float(tl), "hw": int(hw), "sw": int(sw), "valid": int(valid)}


def _load_real_service_prefix(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    t0 = None
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        o = json.loads(ln)
        if o.get("case") != "service":
            continue
        g = o.get("wsl_gpu") or {}
        u = g.get("utc") if isinstance(g.get("utc"), (int, float)) else o.get("utc")
        if t0 is None:
            t0 = float(u)
        out.append(_sample(
            float(u) - t0, g["gpu_temp_c"], g["gpu_t_limit_c"],
            int(g.get("hw_thermal_slowdown") or 0), int(g.get("sw_thermal_slowdown") or 0),
            int(g.get("thermal_valid") or 0),
        ))
    return out


def _run_guard_evaluator(scenarios: List[Dict[str, Any]], pwsh: Path) -> Dict[str, Dict[str, Any]]:
    with tempfile.TemporaryDirectory() as td:
        inp = Path(td) / "scenarios.json"
        inp.write_text(json.dumps({"scenarios": scenarios}), encoding="utf-8")
        script = _HARNESS.replace("__GUARD__", _wslpath_w(GUARD_PS1)).replace("__INPUT__", _wslpath_w(inp))
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(
            [str(pwsh), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
    if proc.returncode != 0:
        raise RuntimeError(f"guard.ps1 evaluator harness failed rc={proc.returncode}: {proc.stderr[-2000:]}")
    line = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("[")][-1]
    return {r["name"]: r for r in json.loads(line)}


SYNTHETIC_SCENARIOS: List[Dict[str, Any]] = [
    # SYNTHETIC (explicitly labeled): T.Limit <= 5C for < 15.0s -> warning only.
    {"name": "synthetic_tl5_14s_warning_only", "stop_on_first": True,
     "samples": [_sample(t, 79.0, 5.0) for t in range(0, 15)]},
    # SYNTHETIC: T.Limit <= 5C contiguous until >= 15.0s -> GPU_T_LIMIT_LE_5C_SUSTAINED_15S.
    {"name": "synthetic_tl5_sustained_15s_stops", "stop_on_first": True,
     "samples": [_sample(t, 79.0, 5.0) for t in range(0, 17)]},
    # SYNTHETIC: T.Limit <= 5C for 10s, recovers to 6C (resets), then 13s more <= 5C -> never reaches 15s.
    {"name": "synthetic_tl5_reset_on_recovery", "stop_on_first": True,
     "samples": ([_sample(t, 79.0, 5.0) for t in range(0, 11)] + [_sample(11, 78.0, 6.0)]
                 + [_sample(t, 79.0, 4.0) for t in range(12, 26)])},
    # SYNTHETIC: single-sample T.Limit <= 0C -> instant stop.
    {"name": "synthetic_tl0_instant_stop", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 79.0, 0.0)]},
    # SYNTHETIC: core = 84.9C sustained > 15s (TL=9C, hw=sw=0) -> ZERO core85 warning, ZERO stop.
    {"name": "synthetic_core84_9_sustained_no_warn_no_stop", "stop_on_first": True,
     "samples": [_sample(t, 84.9, 9.0) for t in range(0, 19)]},
    # SYNTHETIC: core = 85.0C sustained 14.0s -> transient warning (GPU_CORE_TEMP_GE_85C_TRANSIENT), NO stop.
    {"name": "synthetic_core85_14s_warning_only", "stop_on_first": True,
     "samples": [_sample(t, 85.0, 15.0) for t in range(0, 15)]},
    # SYNTHETIC: core = 85.0C sustained 15.0s -> STOP (GPU_CORE_TEMP_GE_85C_SUSTAINED_15S).
    {"name": "synthetic_core85_sustained_15s_stops", "stop_on_first": True,
     "samples": [_sample(t, 85.0, 15.0) for t in range(0, 17)]},
    # SYNTHETIC: core = 85.5C for 10s -> dip to 84.9C -> 85.5C for 10s -> resets cleanly, NO stop.
    {"name": "synthetic_core85_reset_on_dip", "stop_on_first": True,
     "samples": ([_sample(t, 85.5, 15.0) for t in range(0, 11)] + [_sample(11, 84.9, 15.0)]
                 + [_sample(t, 85.5, 15.0) for t in range(12, 23)])},
    # SYNTHETIC: single-sample core >= 88.0C -> INSTANT STOP (GPU_CORE_TEMP_GE_88C).
    {"name": "synthetic_core88_instant_stop", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 88.0, 15.0)]},
    # SYNTHETIC: single-sample hw / sw thermal slowdown -> instant stop.
    {"name": "synthetic_hw_slowdown_instant_stop", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 65.0, 25.0, hw=1)]},
    {"name": "synthetic_sw_slowdown_instant_stop", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 65.0, 25.0, sw=1)]},
    # SYNTHETIC: valid telemetry stall > 3.0s -> instant stop.
    {"name": "synthetic_telemetry_stall_gt_3s", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(3.5, 60.0, 30.0)]},
    # SYNTHETIC: Audit Option A TL <= 10C 45s plateau counterexamples & recovery reset.
    # 84C / TL 9C / hw=sw=0 continuous for 44.0s -> NO stop.
    {"name": "synthetic_tl10_plateau_44s_no_stop", "stop_on_first": True,
     "samples": [_sample(t, 84.0, 9.0) for t in range(0, 45)]},
    # 84C / TL 9C / hw=sw=0 continuous for 45.0s (no recovery across boundary) -> STOP GPU_T_LIMIT_LE_10C_45S.
    {"name": "synthetic_tl10_plateau_45s_stops", "stop_on_first": True,
     "samples": [_sample(t, 84.0, 9.0) for t in range(0, 47)]},
    # 84C / TL 9C for 35.0s -> genuine recovery 76C / TL 14C (>10C) -> 84C / TL 9C for 35.0s -> resets cleanly, NO stop.
    {"name": "synthetic_tl10_recovery_resets_no_summing", "stop_on_first": True,
     "samples": ([_sample(t, 84.0, 9.0) for t in range(0, 36)]
                 + [_sample(36, 76.0, 14.0)]
                 + [_sample(t, 84.0, 9.0) for t in range(37, 73)])},
    # SYNTHETIC: unchanged sustained window (T.Limit <= 12C >= 60s).
    {"name": "synthetic_tl12_sustained_60s_unchanged", "stop_on_first": True,
     "samples": [_sample(t, 75.0, 11.0) for t in range(0, 62)]},
]


@unittest.skipUnless(_pwsh_path() is not None and GUARD_PS1.is_file(), "pwsh.exe (WSL interop) unavailable")
class GuardPs1ContinuousWindowEvaluatorTests(unittest.TestCase):
    """Drives the REAL guard.ps1 EvaluateThermal / ResetThermalWatchdogWindow functions (AST-extracted)."""

    results: Dict[str, Dict[str, Any]] = {}
    real_meta: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def setUpClass(cls):
        scenarios = list(SYNTHETIC_SCENARIOS)
        for name, meta in REAL_PREFIXES.items():
            p = meta["path"]
            if not p.is_file():
                continue
            samples = _load_real_service_prefix(p)
            cls.real_meta[name] = {
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "n": len(samples),
                "last": samples[-1] if samples else None,
                "legacy_single_point_tl5_hits": sum(1 for s in samples if s["tl"] <= 5.0),
            }
            scenarios.append({"name": name, "stop_on_first": False, "samples": samples})
        cls.results = _run_guard_evaluator(scenarios, _pwsh_path())

    def _r(self, name: str) -> Dict[str, Any]:
        self.assertIn(name, self.results)
        return self.results[name]

    def test_guard_source_has_window_policy_and_no_single_point_tl5_stop(self):
        src = GUARD_PS1.read_text(encoding="utf-8")
        self.assertIn(" elseif($tl -le 0.0){$stopReason='GPU_T_LIMIT_LE_0C'}", src)
        self.assertIn(" elseif($tc -ge 88.0){$stopReason='GPU_CORE_TEMP_GE_88C'}", src)
        self.assertNotIn("$stopReason='GPU_CORE_TEMP_GE_82C'}", src)
        self.assertIn("$spanCore85 -ge 15.0){$stopReason='GPU_CORE_TEMP_GE_85C_SUSTAINED_15S'}", src)
        self.assertIn("$core85Warn='GPU_CORE_TEMP_GE_85C_TRANSIENT'", src)
        self.assertIn("$span5 -ge 15.0){$stopReason='GPU_T_LIMIT_LE_5C_SUSTAINED_15S'}", src)
        self.assertNotIn("$stopReason='GPU_T_LIMIT_LE_5C'}", src)
        self.assertIn("$span10 -ge 45.0){$stopReason='GPU_T_LIMIT_LE_10C_45S'}", src)
        self.assertNotIn("GPU_T_LIMIT_LE_10C_30S", src)
        self.assertIn("thermal_policy='core_ge85_15s_ge88_tl_le5_15s_tl_le10_45s_v3'", src)
        self.assertIn("$span12 -ge 60.0){$stopReason='GPU_T_LIMIT_LE_12C_60S'}", src)
        for mem_redline in ("WINDOWS_COMMIT", "WINDOWS_PHYSICAL", "WSL_MEMORY", "WSL_SWAP", "GPU_CAPACITY_CHANGED"):
            self.assertIn(mem_redline, src)
        self.assertGreaterEqual(self._r("synthetic_tl0_instant_stop")["init_statements"], 14)

    def test_synthetic_tl5_below_15s_warns_only(self):
        r = self._r("synthetic_tl5_14s_warning_only")
        self.assertIsNone(r["first_stop"])
        st = r["final_status"]
        self.assertIsNone(st["stop_reason"])
        self.assertTrue(st["tl5_warning_active"])
        self.assertAlmostEqual(st["tl5_span_s"], 14.0, places=2)
        self.assertAlmostEqual(st["max_tl5_span_s"], 14.0, places=2)
        self.assertEqual(st["thermal_policy"], "core_ge85_15s_ge88_tl_le5_15s_tl_le10_45s_v3")

    def test_synthetic_tl5_sustained_15s_stops(self):
        r = self._r("synthetic_tl5_sustained_15s_stops")
        self.assertEqual(r["first_stop"], "GPU_T_LIMIT_LE_5C_SUSTAINED_15S")
        self.assertEqual(r["first_stop_index"], 15)
        self.assertEqual(r["final_status"]["stop_reason"], "GPU_T_LIMIT_LE_5C_SUSTAINED_15S")

    def test_synthetic_tl5_window_resets_when_reading_recovers(self):
        r = self._r("synthetic_tl5_reset_on_recovery")
        self.assertIsNone(r["first_stop"])
        st = r["final_status"]
        self.assertAlmostEqual(st["max_tl5_span_s"], 13.0, places=2)
        self.assertAlmostEqual(st["tl5_span_s"], 13.0, places=2)
        self.assertIsNone(st["stop_reason"])

    def test_synthetic_single_point_instant_stops(self):
        expected = {
            "synthetic_tl0_instant_stop": "GPU_T_LIMIT_LE_0C",
            "synthetic_core88_instant_stop": "GPU_CORE_TEMP_GE_88C",
            "synthetic_hw_slowdown_instant_stop": "HW_THERMAL_SLOWDOWN",
            "synthetic_sw_slowdown_instant_stop": "SW_THERMAL_SLOWDOWN",
            "synthetic_telemetry_stall_gt_3s": "THERMAL_TELEMETRY_STALL_GT_3S",
        }
        for name, reason in expected.items():
            with self.subTest(case=name):
                r = self._r(name)
                self.assertEqual(r["first_stop"], reason)
                self.assertEqual(r["first_stop_index"], 1)

    def test_synthetic_tl10_45s_plateau_recovery_reset_and_tl12_60s_unchanged(self):
        # Audit counterexample: 84C / TL 9C / hw=sw=0 continuous for 44.0s -> NO stop.
        r44 = self._r("synthetic_tl10_plateau_44s_no_stop")
        self.assertIsNone(r44["first_stop"])
        self.assertIsNone(r44["final_status"]["stop_reason"])
        self.assertAlmostEqual(r44["final_status"]["max_tl10_span_s"], 44.0, places=2)

        # Audit counterexample: 84C / TL 9C / hw=sw=0 continuous for 45.0s (no recovery) -> STOP GPU_T_LIMIT_LE_10C_45S.
        r45 = self._r("synthetic_tl10_plateau_45s_stops")
        self.assertEqual(r45["first_stop"], "GPU_T_LIMIT_LE_10C_45S")
        self.assertEqual(r45["first_stop_index"], 45)
        self.assertEqual(r45["final_status"]["stop_reason"], "GPU_T_LIMIT_LE_10C_45S")
        self.assertAlmostEqual(r45["final_status"]["max_tl10_span_s"], 45.0, places=2)

        # Genuine recovery (>10C) resets timer cleanly; two 35s episodes separated by recovery are NEVER summed.
        r_rst = self._r("synthetic_tl10_recovery_resets_no_summing")
        self.assertIsNone(r_rst["first_stop"])
        self.assertIsNone(r_rst["final_status"]["stop_reason"])
        self.assertAlmostEqual(r_rst["final_status"]["max_tl10_span_s"], 35.0, places=2)

        # Unchanged T.Limit <= 12C >= 60s window.
        r12 = self._r("synthetic_tl12_sustained_60s_unchanged")
        self.assertEqual(r12["first_stop"], "GPU_T_LIMIT_LE_12C_60S")
        self.assertEqual(r12["first_stop_index"], 60)

        # Verify service.py startup warmup single-sample 85C / TL<=5C abort remains untouched.
        svc_src = (GUARD_PS1.parent / "service.py").read_text(encoding="utf-8")
        self.assertIn("tc >= 85.0", svc_src)
        self.assertIn("if temp_c >= 85.0 or tl_c <= 5.0:", svc_src)

    def test_synthetic_core85_window_and_84_9_and_reset_and_88_ceiling(self):
        # 84.9C sustained > 15s (TL=9C, hw=sw=0) -> ZERO core85 warning, ZERO stop.
        r84 = self._r("synthetic_core84_9_sustained_no_warn_no_stop")
        self.assertIsNone(r84["first_stop"])
        st84 = r84["final_status"]
        self.assertIsNone(st84["stop_reason"])
        self.assertFalse(st84["core85_warning_active"])
        self.assertIsNone(st84["core85_warning_code"])
        self.assertEqual(st84["core85_span_s"], 0.0)
        self.assertEqual(st84["max_core85_span_s"], 0.0)

        # 85.0C sustained 14.0s -> warning (GPU_CORE_TEMP_GE_85C_TRANSIENT), NO stop.
        r14 = self._r("synthetic_core85_14s_warning_only")
        self.assertIsNone(r14["first_stop"])
        st14 = r14["final_status"]
        self.assertIsNone(st14["stop_reason"])
        self.assertTrue(st14["core85_warning_active"])
        self.assertEqual(st14["core85_warning_code"], "GPU_CORE_TEMP_GE_85C_TRANSIENT")
        self.assertAlmostEqual(st14["core85_span_s"], 14.0, places=2)
        self.assertAlmostEqual(st14["max_core85_span_s"], 14.0, places=2)

        # 85.0C sustained 15.0s -> STOP (GPU_CORE_TEMP_GE_85C_SUSTAINED_15S).
        r15 = self._r("synthetic_core85_sustained_15s_stops")
        self.assertEqual(r15["first_stop"], "GPU_CORE_TEMP_GE_85C_SUSTAINED_15S")
        self.assertEqual(r15["first_stop_index"], 15)
        self.assertEqual(r15["final_status"]["stop_reason"], "GPU_CORE_TEMP_GE_85C_SUSTAINED_15S")

        # 85.5C for 10s -> dip to 84.9C -> 85.5C for 10s -> timer resets cleanly, NO stop.
        r_rst = self._r("synthetic_core85_reset_on_dip")
        self.assertIsNone(r_rst["first_stop"])
        st_rst = r_rst["final_status"]
        self.assertIsNone(st_rst["stop_reason"])
        self.assertTrue(st_rst["core85_warning_active"])
        self.assertEqual(st_rst["core85_warning_code"], "GPU_CORE_TEMP_GE_85C_TRANSIENT")
        self.assertAlmostEqual(st_rst["core85_span_s"], 10.0, places=2)
        self.assertAlmostEqual(st_rst["max_core85_span_s"], 10.0, places=2)

    def test_real_step1a_s06_turn2_prefix_replay_zero_core_warning_zero_stop(self):
        s06_path = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261203T060448Z-8cfbde40/resource-samples.jsonl")
        if not s06_path.is_file():
            self.skipTest("real step1a_s06 Guard record not present")
        self.assertEqual(
            hashlib.sha256(s06_path.read_bytes()).hexdigest(),
            "26d1bda249a09dc2f61294468f6b61a1fb2f78ada0f7ffad01e14752b6bac9e4",
            "sealed step1a_s06 raw resource-samples.jsonl changed",
        )
        samples = []
        t0 = None
        for ln in s06_path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            o = json.loads(ln)
            seq = o.get("challenge_seq")
            if seq is None or not (4214 <= seq <= 4242):
                continue
            g = o["wsl_gpu"]
            u = float(g.get("utc", o["utc"]))
            if t0 is None:
                t0 = u
            samples.append(_sample(
                u - t0, g["gpu_temp_c"], g["gpu_t_limit_c"],
                int(g.get("hw_thermal_slowdown") or 0), int(g.get("sw_thermal_slowdown") or 0),
                int(g.get("thermal_valid") or 0),
            ))
        self.assertEqual(len(samples), 29)
        self.assertEqual(max(s["temp"] for s in samples), 82.0)
        self.assertEqual(min(s["tl"] for s in samples), 9.0)
        res = _run_guard_evaluator(
            [{"name": "real_s06_turn2_seq_4214_4242", "stop_on_first": False, "samples": samples}],
            _pwsh_path(),
        )["real_s06_turn2_seq_4214_4242"]
        self.assertIsNone(res["first_stop"], res["stops"])
        st = res["final_status"]
        self.assertIsNone(st["stop_reason"])
        self.assertFalse(st["core85_warning_active"])
        self.assertIsNone(st["core85_warning_code"])
        self.assertEqual(st["core85_span_s"], 0.0)
        self.assertEqual(st["tl5_span_s"], 0.0)
        self.assertEqual(st["peak_temp_c"], 82.0)
        self.assertEqual(st["min_t_limit_c"], 9.0)
        # Counterfactual trajectory after legacy 82C truncation remains UNKNOWN.
        replay_verdict = {"prefix_outcome": "zero_core85_warning_zero_stop", "post_truncation": "UNKNOWN"}
        self.assertEqual(replay_verdict["post_truncation"], "UNKNOWN")

    def test_real_step1a_s07_turn7_prefix_replay_zero_stop_up_to_truncation(self):
        s07_path = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261203T080923Z-9bf52ebf/resource-samples.jsonl")
        if not s07_path.is_file():
            self.skipTest("real step1a_s07 Guard record not present")
        self.assertEqual(
            hashlib.sha256(s07_path.read_bytes()).hexdigest(),
            "aa9d8523f60e8543551003b36cbeb34210f60f1a9f8a7a15a9cbda40ef194eee",
            "sealed step1a_s07 raw resource-samples.jsonl changed",
        )
        samples = []
        t0 = None
        for ln in s07_path.read_text(encoding="utf-8-sig").splitlines():
            if not ln.strip():
                continue
            o = json.loads(ln)
            seq = o.get("challenge_seq")
            if o.get("case") != "service" or seq is None or not (1576 <= seq <= 1621):
                continue
            g = o["wsl_gpu"]
            u = float(g.get("utc", o["utc"]))
            if t0 is None:
                t0 = u
            samples.append(_sample(
                u - t0, g["gpu_temp_c"], g["gpu_t_limit_c"],
                int(g.get("hw_thermal_slowdown") or 0), int(g.get("sw_thermal_slowdown") or 0),
                int(g.get("thermal_valid") or 0),
            ))
        self.assertEqual(len(samples), 46)
        self.assertEqual(max(s["temp"] for s in samples), 85.0)
        self.assertEqual(min(s["tl"] for s in samples), 1.0)
        self.assertTrue(all(s["hw"] == 0 and s["sw"] == 0 for s in samples))
        res = _run_guard_evaluator(
            [{"name": "real_s07_turn7_seq_1576_1621", "stop_on_first": False, "samples": samples}],
            _pwsh_path(),
        )["real_s07_turn7_seq_1576_1621"]
        self.assertIsNone(res["first_stop"], res["stops"])
        st = res["final_status"]
        self.assertIsNone(st["stop_reason"])
        self.assertEqual(st["thermal_policy"], "core_ge85_15s_ge88_tl_le5_15s_tl_le10_45s_v3")
        self.assertGreaterEqual(st["max_tl10_span_s"], 30.5)
        self.assertLess(st["max_tl10_span_s"], 45.0)
        self.assertLess(st["max_tl5_span_s"], 15.0)
        self.assertLess(st["max_core85_span_s"], 15.0)
        self.assertEqual(st["peak_temp_c"], 85.0)
        self.assertEqual(st["min_t_limit_c"], 1.0)
        # Honest boundary: post-truncation trajectory after seq=1621 remains UNKNOWN.
        replay_verdict = {"prefix_outcome": "zero_stop_up_to_seq_1621", "post_truncation": "UNKNOWN"}
        self.assertEqual(replay_verdict["post_truncation"], "UNKNOWN")

    def test_real_raw_prefix_replays_single_tl5_sample_warns_only(self):
        if not self.real_meta:
            self.skipTest("real Guard resource-samples.jsonl records not present")
        for name, meta in self.real_meta.items():
            with self.subTest(prefix=name):
                self.assertEqual(meta["sha256"], REAL_PREFIXES[name]["sha256"], "sealed raw record changed")
                # Legacy single-point policy stopped exactly on the final recorded TL=5C sample.
                self.assertEqual(meta["last"]["tl"], 5.0)
                self.assertEqual(meta["legacy_single_point_tl5_hits"], 1)
                r = self._r(name)
                self.assertEqual(r["samples_evaluated"], meta["n"])
                self.assertIsNone(r["first_stop"], r["stops"])
                st = r["final_status"]
                self.assertIsNone(st["stop_reason"])
                self.assertTrue(st["tl5_warning_active"])
                self.assertEqual(st["gpu_t_limit_c"], 5.0)
                self.assertEqual(st["tl5_span_s"], 0.0)
                # The recording ends at the legacy stop; the counterfactual trajectory after it is NOT inferred.
                replay_record = {
                    "prefix": name,
                    "single_tl5_sample_outcome": "warning_only" if st["stop_reason"] is None else st["stop_reason"],
                    "trajectory_conclusion": "subsequent_behavior_unknown",
                }
                self.assertEqual(replay_record["single_tl5_sample_outcome"], "warning_only")
                self.assertEqual(replay_record["trajectory_conclusion"], "subsequent_behavior_unknown")


def _write_guard(root: Path, run_id: str) -> Path:
    g = root / "guard"
    (g / "service").mkdir(parents=True)
    (g / "service/manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return g


class _ThermalScript:
    """Fake Guard publication driven by a synthetic clock; sleep_fn advances time and publishes a new seq."""

    def __init__(self, guard: Path, run_id: str, trajectory, base_utc: float = 1796300000.0, first_sleep: Optional[float] = None):
        self.guard = guard
        self.run_id = run_id
        self.trajectory = trajectory  # t -> (temp, tl, hw, sw, stop_reason)
        self.t = 0.0
        self.base = base_utc
        self.seq = 100
        self.first_sleep = first_sleep
        self.publish()

    def publish(self):
        temp, tl, hw, sw, stop = self.trajectory(self.t)
        (self.guard / "thermal-status.json").write_text(json.dumps({
            "run_id": self.run_id, "seq": self.seq, "utc": self.base + self.t - 0.1, "valid": True,
            "gpu_temp_c": temp, "gpu_t_limit_c": tl, "hw_thermal_slowdown": hw, "sw_thermal_slowdown": sw,
            "stop_reason": stop,
        }), encoding="utf-8")

    def clock(self):
        return self.t

    def now(self):
        return self.base + self.t

    def sleep(self, dt):
        if self.first_sleep is not None:
            dt, self.first_sleep = self.first_sleep, None
        self.t += dt
        self.seq += 1
        self.publish()

    def kwargs(self):
        return {"clock_fn": self.clock, "now_utc_fn": self.now, "sleep_fn": self.sleep}


class DailyGuardGateTransientTlTests(unittest.TestCase):
    RUN_ID = "dddddddd-1111-2222-3333-444444444444"

    def _verify(self, trajectory, **kw):
        with tempfile.TemporaryDirectory() as td:
            g = _write_guard(Path(td), self.RUN_ID)
            ts = _ThermalScript(g, self.RUN_ID, trajectory)
            return dgg.verify_guard_thermal_ready(g, **kw, **ts.kwargs())

    def test_post_turn_transient_tl5_recovering_within_60s_is_ready(self):
        res = self._verify(lambda t: (79.0, 5.0, 0, 0, None) if t < 12.0 else (70.0, 20.0, 0, 0, None),
                           max_wait_s=60.0, require_recovery=True, tolerate_transient_tl_le5=True)
        self.assertTrue(res["thermal_ready"], res)
        self.assertGreater(res["transient_tl_le5_samples"], 0)
        self.assertTrue(res["transient_tl_le5_tolerated"])
        self.assertGreaterEqual(res["waited_s"], 12.0)
        self.assertLess(res["waited_s"], 60.0)

    def test_post_turn_transient_tl5_not_recovering_fails_after_60s(self):
        res = self._verify(lambda t: (79.0, 5.0, 0, 0, None),
                           max_wait_s=60.0, require_recovery=True, tolerate_transient_tl_le5=True)
        self.assertFalse(res["thermal_ready"])
        self.assertTrue(res["reason"].startswith("thermal_recovery_timeout"), res["reason"])
        self.assertGreaterEqual(res["waited_s"], 60.0)

    def test_post_turn_hard_limits_still_fail_immediately(self):
        cases = {
            "tl0": ((79.0, 0.0, 0, 0, None), "guard_thermal_hard_redline"),
            "core88": ((88.0, 9.0, 0, 0, None), "guard_thermal_hard_redline"),
            "guard_stop_core85_15s": ((85.5, 9.0, 0, 0, "GPU_CORE_TEMP_GE_85C_SUSTAINED_15S"), "guard_thermal_redline_active:GPU_CORE_TEMP_GE_85C_SUSTAINED_15S"),
            "hw": ((70.0, 20.0, 1, 0, None), "guard_thermal_slowdown_active"),
            "sw": ((70.0, 20.0, 0, 1, None), "guard_thermal_slowdown_active"),
            "guard_stop": ((79.0, 5.0, 0, 0, "GPU_T_LIMIT_LE_5C_SUSTAINED_15S"), "guard_thermal_redline_active:GPU_T_LIMIT_LE_5C_SUSTAINED_15S"),
        }
        for label, (state, needle) in cases.items():
            with self.subTest(case=label):
                res = self._verify(lambda t, s=state: s, max_wait_s=60.0, require_recovery=True,
                                   tolerate_transient_tl_le5=True)
                self.assertFalse(res["thermal_ready"])
                self.assertIn(needle, res["reason"])
                self.assertLess(res["waited_s"], 1.0)

    def test_pre_turn_default_remains_strict_on_tl5(self):
        res = self._verify(lambda t: (79.0, 5.0, 0, 0, None) if t < 12.0 else (70.0, 20.0, 0, 0, None),
                           max_wait_s=60.0, require_recovery=True)
        self.assertFalse(res["thermal_ready"])
        self.assertIn("guard_thermal_hard_redline", res["reason"])
        self.assertNotIn("transient_tl_le5_tolerated", res)

    def test_in_flight_gate_core_83_5_and_transient_85_5_pass_while_88_and_guard_stop_reject(self):
        # 83.5C normal in-flight passes with 0 transient core85 samples.
        r83 = self._verify(lambda t: (83.5, 9.0, 0, 0, None), require_recovery=False, tolerate_transient_tl_le5=True)
        self.assertTrue(r83["thermal_ready"], r83)
        self.assertEqual(r83["transient_core_ge85_samples"], 0)
        # 85.5C transient (< 15s, stop_reason=None) passes in-flight and counts transient_core_ge85_samples.
        r85 = self._verify(lambda t: (85.5, 9.0, 0, 0, None), require_recovery=False, tolerate_transient_tl_le5=True)
        self.assertTrue(r85["thermal_ready"], r85)
        self.assertEqual(r85["transient_core_ge85_samples"], 1)
        # 88.0C hard ceiling fails immediately in-flight.
        r88 = self._verify(lambda t: (88.0, 9.0, 0, 0, None), require_recovery=False, tolerate_transient_tl_le5=True)
        self.assertFalse(r88["thermal_ready"])
        self.assertIn("guard_thermal_hard_redline", r88["reason"])
        # Active Guard GPU_CORE_TEMP_GE_85C_SUSTAINED_15S fails immediately in-flight.
        r_gs = self._verify(lambda t: (85.5, 9.0, 0, 0, "GPU_CORE_TEMP_GE_85C_SUSTAINED_15S"),
                            require_recovery=False, tolerate_transient_tl_le5=True)
        self.assertFalse(r_gs["thermal_ready"])
        self.assertIn("guard_thermal_redline_active:GPU_CORE_TEMP_GE_85C_SUSTAINED_15S", r_gs["reason"])

    def test_in_flight_liveness_defers_transient_tl5_to_guard_window(self):
        res = self._verify(lambda t: (79.0, 5.0, 0, 0, None), require_recovery=False, tolerate_transient_tl_le5=True)
        self.assertTrue(res["thermal_ready"])
        self.assertEqual(res["transient_tl_le5_samples"], 1)

    def test_closeout_default_thermal_fn_uses_transient_window_policy(self):
        seen: List[Dict[str, Any]] = []

        def _th(guard, **kw):
            seen.append(kw)
            return {"thermal_ready": True, "reason": None}

        with tempfile.TemporaryDirectory() as td, patch.object(dgg, "verify_guard_thermal_ready", side_effect=_th):
            res = dgg.closeout_turn_guard_gate(
                Path(td) / "turn", Path(td), "http://127.0.0.1:1",
                queue_verify_fn=lambda: {"queue_empty_verified": True},
            )
        self.assertTrue(res["ok"])
        self.assertEqual(seen, [{"max_wait_s": 60.0, "require_recovery": True, "tolerate_transient_tl_le5": True}])

    def test_pilot_pre_turn_strict_and_in_flight_tolerant_call_sites(self):
        src = (DAILY / "pilot.py").read_text(encoding="utf-8")
        q_pos = src.index("pre_q=daily_guard_gate.verify_vllm_queue_empty_2x(guarded_url(launch_config()))")
        th_pos = src.index("pre_th=daily_guard_gate.verify_guard_thermal_ready(a.guard,max_wait_s=60.0,require_recovery=True,tolerate_transient_tl_le5=False)")
        self.assertLess(q_pos, th_pos, "pre-turn thermal admission must run strictly after 2x queue-empty")
        self.assertIn("verify_guard_thermal_ready(guard,require_recovery=False,tolerate_transient_tl_le5=True)", src)


class PilotPostTurnTransientTlCloseoutTests(unittest.TestCase):
    """Formal pilot.run_profile() post-turn closeout with transient T.Limit = 5C (core 79C, stop_reason None)."""

    RUN_ID = "eeeeeeee-1111-2222-3333-444444444444"
    BRIDGE_UUID = "99999999-8888-7777-6666-555555555555"
    RESP_ID = "resp_transient_tl5_turn_01"

    def _run(self, trajectory, profile: str, *, first_sleep: Optional[float] = None,
             pre_turn_state: Optional[Dict[str, float]] = None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        guard = _write_guard(root, self.RUN_ID)
        home = root / "rehearsal-profiles" / profile
        home.mkdir(parents=True)
        prev_latest = {"checkpoint": str(home / "runs/turn-prev"), "thread": "thr-prev",
                       "state_recoverable": True, "delivery_complete": True}
        (home / "latest.json").write_text(json.dumps(prev_latest), encoding="utf-8")
        inp = root / "in.txt"
        inp.write_text("transient thermal closeout\n", encoding="utf-8")
        original_verify = dgg.verify_guard_thermal_ready
        thermal_calls: List[Dict[str, Any]] = []
        order: List[str] = []
        run_from_calls = [0]

        def _th(g, **kw):
            thermal_calls.append(dict(kw))
            order.append("thermal")
            if kw.get("tolerate_transient_tl_le5") is True:
                ts = _ThermalScript(g, self.RUN_ID, trajectory, first_sleep=first_sleep)
                return original_verify(g, **kw, **ts.kwargs())
            if pre_turn_state is not None:
                ts = _ThermalScript(g, self.RUN_ID,
                                    lambda t: (pre_turn_state["temp"], pre_turn_state["tl"], 0, 0, None))
                return original_verify(g, **kw, **ts.kwargs())
            return {"thermal_ready": True, "run_id": self.RUN_ID, "gpu_temp_c": 45.0, "gpu_t_limit_c": 50.0,
                    "seq_advanced": True, "reason": None}

        def _q(_url, **_kw):
            order.append("queue")
            if pre_turn_state is not None and order.count("queue") == 1:
                # Guard publishes a fresh same-run_id hot/TL5 sample while the 2nd /metrics empty poll runs.
                pre_turn_state.update(
                    temp=pre_turn_state.get("after_temp", 79.0),
                    tl=pre_turn_state.get("after_tl", 5.0),
                )
            return {"queue_empty_verified": True, "after_s": 1.0, "polls": []}

        def _run_from(source, out, text, g, **_kw):
            run_from_calls[0] += 1
            out.mkdir(parents=True, exist_ok=True)
            req_obj = {"model": "nemotron-bolt-n1x", "input": [{"role": "user", "content": "hi"}]}
            (out / "actual-projected-request-1.json").write_text(json.dumps(req_obj), encoding="utf-8")
            fwd = hashlib.sha256(json.dumps(req_obj, ensure_ascii=False).encode("utf-8")).hexdigest()
            (out / "model-http-audit.jsonl").write_text(json.dumps({
                "event": "request_prepared", "sequence": 1, "request_id": self.BRIDGE_UUID,
                "forwarded_bytes_sha256": fwd}) + "\n", encoding="utf-8")
            sdir = out / "streams" / self.BRIDGE_UUID
            sdir.mkdir(parents=True)
            (sdir / "upstream.sse").write_text(
                f'event: response.created\ndata: {{"type":"response.created","response":{{"id":"{self.RESP_ID}","status":"in_progress"}}}}\n\n'
                f'event: response.completed\ndata: {{"type":"response.completed","response":{{"id":"{self.RESP_ID}","status":"completed","usage":{{"input_tokens":100,"output_tokens":20}}}}}}\n\n',
                encoding="utf-8")
            (out / "resume-manifest.json").write_text(json.dumps({"resume_eligible": True}), encoding="utf-8")
            (out / "web-access-policy.json").write_text(json.dumps({"enabled": False, "tool_names": []}), encoding="utf-8")
            res = {"thread": "thr-prev", "turn": "turn-new", "terminal": "completed", "classification": "completed",
                   "answers": ["完整交付"], "new_calls": [],
                   "delivery_validation": {"delivery_complete": True, "terminal_confirmed": True}}
            (out / "result.json").write_text(json.dumps(res), encoding="utf-8")
            return res

        args = SimpleNamespace(
            profile=profile, expected_profile=None, guard=guard, input_file=inp, branch_from=None,
            cpu_fixture=False, rehearsal=True, cpu_form_fixture=False, goal_projection_mode="shadow_capture",
            goal_max_age_turns=4, goal_max_compactions=1,
        )
        error = None
        with patch.object(pilot, "owned_guard", return_value={"verified": True, "run_id": self.RUN_ID}), \
             patch.object(pilot, "previous", return_value=None), \
             patch.object(pilot, "inspect_checkpoint", return_value=None), \
             patch.object(pilot, "verify_native_origin", return_value=None), \
             patch.object(pilot, "calendar_notice", return_value=None), \
             patch.object(dgg, "verify_guard_thermal_ready", side_effect=_th), \
             patch.object(dgg, "verify_vllm_queue_empty_2x", side_effect=_q), \
             patch.object(study, "run_from", side_effect=_run_from):
            try:
                pilot.run_profile(args, home)
            except Exception as exc:
                error = exc
        runs = home / "runs"
        run_dirs = sorted(runs.iterdir()) if runs.is_dir() else []
        base = {"error": error, "home": home, "prev_latest": prev_latest, "thermal_calls": thermal_calls,
                "order": order, "run_from_calls": run_from_calls[0], "run_dirs": run_dirs}
        if pre_turn_state is not None:
            return base
        self.assertEqual(len(run_dirs), 1)
        rd = run_dirs[0]
        return {
            **base, "rd": rd,
            "eo": json.loads((rd / "entry-outcome.json").read_text(encoding="utf-8")),
            "tgg": json.loads((rd / "turn-guard-gate.json").read_text(encoding="utf-8")),
        }

    def test_pre_turn_thermal_admission_runs_after_queue_and_blocks_run_from(self):
        state = {"temp": 45.0, "tl": 50.0}
        r = self._run(lambda t: (45.0, 50.0, 0, 0, None), "pre_turn_order_counterexample", pre_turn_state=state)
        self.assertEqual(r["run_from_calls"], 0)
        self.assertEqual(r["order"], ["queue", "thermal"])
        self.assertEqual(r["thermal_calls"],
                         [{"max_wait_s": 60.0, "require_recovery": True, "tolerate_transient_tl_le5": False}])
        self.assertIsNotNone(r["error"])
        self.assertIn("PRE_TURN_GUARD_GATE", str(r["error"]))
        self.assertIn("guard_thermal_hard_redline", str(r["error"]))
        self.assertEqual(r["run_dirs"], [])
        self.assertEqual(json.loads((r["home"] / "latest.json").read_text(encoding="utf-8")), r["prev_latest"])

    def test_post_turn_recovery_deadline_checked_before_success(self):
        # Recovery observed at 59.6s -> sealed and latest advances.
        ok = self._run(lambda t: (79.0, 5.0, 0, 0, None) if t < 59.5 else (72.0, 18.0, 0, 0, None),
                       "deadline_recovers_59_6s", first_sleep=0.1)
        self.assertIsNone(ok["error"])
        th = ok["tgg"]["post_turn"]["thermal"]
        self.assertTrue(th["thermal_ready"])
        self.assertAlmostEqual(th["waited_s"], 59.6, places=2)
        self.assertTrue(ok["eo"]["advance_allowed"])
        self.assertEqual(json.loads((ok["home"] / "latest.json").read_text(encoding="utf-8"))["checkpoint"], str(ok["rd"]))
        self.assertFalse((ok["home"] / "needs-review.json").exists())
        # Recovery first observed at 60.05s (past the 60.0s deadline) -> timeout, latest unchanged.
        late = self._run(lambda t: (79.0, 5.0, 0, 0, None) if t < 60.0 else (72.0, 18.0, 0, 0, None),
                         "deadline_recovers_60_05s", first_sleep=0.05)
        self.assertIsNotNone(late["error"])
        self.assertIn("Post-turn guard gate failed", str(late["error"]))
        pt = late["tgg"]["post_turn"]
        self.assertFalse(pt["ok"])
        self.assertFalse(pt["thermal"]["thermal_ready"])
        self.assertIn("thermal_recovery_timeout:recovered_after_deadline", pt["thermal"]["reason"])
        self.assertIn("elapsed=60.050s", pt["thermal"]["reason"])
        self.assertEqual(pt["tri_id"]["server_terminal_state"], "completed")
        self.assertTrue(late["eo"]["delivery_complete"])
        self.assertFalse(late["eo"]["advance_allowed"])
        self.assertEqual(late["eo"]["server_terminal_state"], "completed")
        self.assertTrue((late["home"] / "needs-review.json").is_file())
        self.assertEqual(json.loads((late["home"] / "latest.json").read_text(encoding="utf-8")), late["prev_latest"])

    def test_transient_tl5_recovering_within_60s_seals_and_advances_latest(self):
        r = self._run(lambda t: (79.0, 5.0, 0, 0, None) if t < 15.0 else (72.0, 18.0, 0, 0, None),
                      "tl5_transient_recovers")
        self.assertIsNone(r["error"])
        self.assertEqual(r["thermal_calls"][0],
                         {"max_wait_s": 60.0, "require_recovery": True, "tolerate_transient_tl_le5": False})
        self.assertEqual(r["thermal_calls"][1],
                         {"max_wait_s": 60.0, "require_recovery": True, "tolerate_transient_tl_le5": True})
        pt = r["tgg"]["post_turn"]
        self.assertTrue(pt["ok"], pt)
        self.assertEqual(pt["reasons"], [])
        self.assertEqual(pt["tri_id"]["server_terminal_state"], "completed")
        self.assertTrue(pt["thermal"]["thermal_ready"])
        self.assertGreater(pt["thermal"]["transient_tl_le5_samples"], 0)
        self.assertTrue(r["eo"]["delivery_complete"])
        self.assertTrue(r["eo"]["advance_allowed"])
        self.assertNotIn("post_turn_gate_ok", r["eo"])
        latest = json.loads((r["home"] / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["checkpoint"], str(r["rd"]))
        self.assertFalse((r["home"] / "needs-review.json").exists())

    def test_pre_turn_gate_runs_after_queue_and_rejects_core81_and_core85(self):
        for hot_temp, expected_err in ((81.0, "thermal_recovery_timeout"), (85.0, "guard_thermal_hard_redline")):
            with self.subTest(hot_temp=hot_temp):
                r = self._run(
                    lambda t: (45.0, 50.0, 0, 0, None),
                    f"pre_turn_hot_{int(hot_temp)}",
                    pre_turn_state={"temp": 45.0, "tl": 50.0, "after_temp": hot_temp, "after_tl": 15.0},
                )
                self.assertEqual(r["order"], ["queue", "thermal"])
                self.assertEqual(r["thermal_calls"],
                                 [{"max_wait_s": 60.0, "require_recovery": True, "tolerate_transient_tl_le5": False}])
                self.assertEqual(r["run_from_calls"], 0)
                self.assertIsNotNone(r["error"])
                self.assertIn("PRE_TURN_GUARD_GATE", str(r["error"]))
                self.assertIn(expected_err, str(r["error"]))
                self.assertEqual(r["run_dirs"], [])
                self.assertEqual(json.loads((r["home"] / "latest.json").read_text(encoding="utf-8")), r["prev_latest"])

    def test_post_turn_core85_5_recovery_at_59_6s_vs_60_05s_deadline(self):
        # Cooling 85.5C -> 78.0C / TL 16.0C at 59.6s -> sealed and latest advances.
        ok = self._run(lambda t: (85.5, 9.0, 0, 0, None) if t < 59.5 else (78.0, 16.0, 0, 0, None),
                       "core85_5_recovers_59_6s", first_sleep=0.1)
        self.assertIsNone(ok["error"])
        th = ok["tgg"]["post_turn"]["thermal"]
        self.assertTrue(th["thermal_ready"])
        self.assertGreater(th["transient_core_ge85_samples"], 0)
        self.assertAlmostEqual(th["waited_s"], 59.6, places=2)
        self.assertTrue(ok["eo"]["advance_allowed"])
        self.assertEqual(json.loads((ok["home"] / "latest.json").read_text(encoding="utf-8"))["checkpoint"], str(ok["rd"]))
        self.assertFalse((ok["home"] / "needs-review.json").exists())
        # Cooling 85.5C -> 78.0C / TL 16.0C first observed at 60.05s -> timeout, completed preserved, latest unchanged.
        late = self._run(lambda t: (85.5, 9.0, 0, 0, None) if t < 60.0 else (78.0, 16.0, 0, 0, None),
                         "core85_5_recovers_60_05s", first_sleep=0.05)
        self.assertIsNotNone(late["error"])
        self.assertIn("Post-turn guard gate failed", str(late["error"]))
        pt = late["tgg"]["post_turn"]
        self.assertFalse(pt["ok"])
        self.assertIn("thermal_recovery_timeout:recovered_after_deadline", pt["thermal"]["reason"])
        self.assertIn("elapsed=60.050s", pt["thermal"]["reason"])
        self.assertEqual(pt["tri_id"]["server_terminal_state"], "completed")
        self.assertTrue(late["eo"]["delivery_complete"])
        self.assertFalse(late["eo"]["advance_allowed"])
        self.assertEqual(late["eo"]["server_terminal_state"], "completed")
        self.assertTrue((late["home"] / "needs-review.json").is_file())
        self.assertEqual(json.loads((late["home"] / "latest.json").read_text(encoding="utf-8")), late["prev_latest"])

    def test_transient_tl5_not_recovering_blocks_latest_and_preserves_completed_terminal(self):
        r = self._run(lambda t: (79.0, 5.0, 0, 0, None), "tl5_transient_no_recovery")
        self.assertIsNotNone(r["error"])
        self.assertIn("Post-turn guard gate failed", str(r["error"]))
        pt = r["tgg"]["post_turn"]
        self.assertFalse(pt["ok"])
        self.assertTrue(any(x.startswith("thermal_not_ready:thermal_recovery_timeout") for x in pt["reasons"]), pt["reasons"])
        self.assertEqual(pt["tri_id"]["server_terminal_state"], "completed")
        self.assertIsNone(pt["cancel_receipt"])
        self.assertTrue(r["eo"]["delivery_complete"])
        self.assertFalse(r["eo"]["advance_allowed"])
        self.assertFalse(r["eo"]["post_turn_gate_ok"])
        self.assertEqual(r["eo"]["server_terminal_state"], "completed")
        self.assertEqual(json.loads((r["home"] / "latest.json").read_text(encoding="utf-8")), r["prev_latest"])
        self.assertTrue((r["home"] / "needs-review.json").is_file())


class Step1aSummaryThreeColumnBaselineTests(unittest.TestCase):
    def test_synthetic_three_column_split(self):
        with tempfile.TemporaryDirectory() as td:
            real_user = Path(td) / "real-user"
            real_user.mkdir()
            g3 = p1.Group3Step1ALockAndSealedDenominatorTests()
            g3._build_valid_step1a_run(real_user / "step1a_s04/runs/turn-20261203T101621-a",
                                       classification="completed", advance_allowed=True)
            g3._build_valid_step1a_run(real_user / "step1a_s04/runs/turn-20261203T102023-b",
                                       classification="execution_failure", advance_allowed=False)
            g3._build_valid_step1a_run(real_user / "step1a_s05/runs/turn-20261204T090000-c",
                                       classification="completed", advance_allowed=True)
            s = p1._run_summary_cli(real_user)
            self.assertEqual(s["schema"], "uaea.step1a_progress_summary.v2.4")
            self.assertEqual(s["schema_revision"], "v2.6")
            old, new, cum = s["old_baseline_s04"], s["new_baseline_s05_plus"], s["cumulative_formal_batch"]
            self.assertEqual(old["profiles"], ["step1a_s04"])
            self.assertEqual((old["total_turns"], old["completed_turns"], old["censored_turns"]), (2, 1, 1))
            self.assertEqual(old["non_complete_rate"], 0.5)
            self.assertIsNotNone(old["first_threshold_crossing"])
            self.assertFalse(old["hard_stop_gates"]["engineering_failure_rate_ok"])
            self.assertEqual(new["profiles"], ["step1a_s05"])
            self.assertEqual((new["total_turns"], new["completed_turns"], new["censored_turns"]), (1, 1, 0))
            self.assertTrue(new["hard_stop_gates"]["engineering_failure_rate_ok"])
            self.assertEqual(cum["profiles"], ["step1a_s04", "step1a_s05"])
            self.assertEqual((cum["total_turns"], cum["completed_turns"], cum["censored_turns"]), (3, 2, 1))
            for k in ("profiles", "total_turns", "completed_turns", "censored_turns"):
                self.assertEqual(s["formal_batch"][k], cum[k])
            text = subprocess.run([sys.executable, "-B", str(SUMMARY_SCRIPT), "--real-user-root", str(real_user)],
                                  capture_output=True, text=True, check=True).stdout
            for title in ("Old Baseline (step1a_s04)", "New Baseline (step1a_s05+)", "Cumulative Formal Batch (s04+)"):
                self.assertIn(title, text)

    def test_live_three_column_split(self):
        real_root = p1.Path("/home/wqkan_wsl/uaea-n1x/research-records/m4-human-ready-20261119-v1/real-user")
        if not (real_root / "step1a_s04").is_dir():
            self.skipTest("live step1a_s04 not present")
        s = json.loads(subprocess.run([sys.executable, "-B", str(SUMMARY_SCRIPT), "--json"],
                                      capture_output=True, text=True, check=True).stdout)
        old = s["old_baseline_s04"]
        self.assertEqual(old["profiles"], ["step1a_s04"])
        self.assertEqual((old["sessions_count"], old["total_turns"], old["completed_turns"], old["censored_turns"]),
                         (1, 2, 1, 1))
        self.assertTrue(old["hard_stop_gates"]["shadow_lock_intact"])
        new = s["new_baseline_s05_plus"]
        if not any(p.name.startswith("step1a_s") and p.name not in ("step1a_s01", "step1a_s02", "step1a_s02_01", "step1a_s03", "step1a_s04")
                   for p in real_root.iterdir() if p.is_dir()):
            self.assertEqual((new["sessions_count"], new["total_turns"], new["behavior_analyzable_turns"]), (0, 0, 0))
            self.assertTrue(new["hard_stop_gates"]["engineering_failure_rate_ok"])
            self.assertTrue(new["hard_stop_gates"]["shadow_lock_intact"])
            self.assertTrue(new["hard_stop_gates"]["journal_budget_ok"])
        cum = s["cumulative_formal_batch"]
        self.assertEqual(cum["total_turns"], old["total_turns"] + new["total_turns"])
        self.assertEqual(s["formal_batch"]["total_turns"], cum["total_turns"])


if __name__ == "__main__":
    unittest.main()

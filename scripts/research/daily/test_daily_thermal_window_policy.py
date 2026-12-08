"""Pure-CPU verification of the v4 Warn-First + 60.0s Rolling-Window Accumulation Backstop thermal policy.

Covers all 4 Audit-required pure-CPU suites:
  1. Real unmodified prefixes (step1a_s08 T8 up to seq=1431 excluding seq=1432 postflight, step1a_s07 T7,
     step1a_s06 T2, step1a_s04 T2, chunk=128 Run 02) via the REAL guard.ps1 AST-extracted evaluator.
  2. Exact 60.0s monotonic rolling-window timing (29.999s warn-only vs 30.000s stop), 3-minute oscillation
     counterexample defeat (14s TL=-1C + 1s TL=+1C), 180s positive-margin warn-only, 60s recovery aging-out,
     and no stitching across gaps > 3.0s or invalid telemetry.
  3. Hard-fault priority (Class I hw/sw/valid/stall + UMA memory redlines via real guard.ps1 Reason()) and
     formal pilot.run_profile() replay of T8-style stream drop + ConnectionRefusedError keeping separate receipts.
  4. Latched same-run_id [THERMAL-WARN] operator visibility across all 3 pilot.run_profile() paths (normal
     completion Turn 1 vs Turn 2 no-repeat, abnormal exit, and 60.05s post-turn recovery timeout vs 59.6s pass)
     plus step1a_progress_summary.py 3-column formal baseline split.
ZERO live GPU, ZERO :8003 access, ZERO writes outside temporary directories.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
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
B1_GUARD_PS1 = DAILY / "bolt-64k-b1-launch/isolated-launch/guard.ps1"
LAUNCH_CONFIG = DAILY / "bolt-64k-launch/isolated-launch/config.json"
SUMMARY_SCRIPT = p1.SUMMARY_SCRIPT

POLICY_V4 = "warn_first_rolling60s_tl0_30s_core88_30s_v4"
POLICY_V5 = "warn_first_rolling60s_tl0_30s_core88_30s_sw30s_v5"
STEP2A_S04_RECORD_PATH = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261208T013952Z-30b76208/resource-samples.jsonl")
STEP2A_S04_RECORD_SHA256 = "ebb7632d9b846f9040ebe9e8e2e5a8d19303636765dab49db63f6ec2796c86f9"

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

S08_RECORD_PATH = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261204T003320Z-e432ff1f/resource-samples.jsonl")
S08_RECORD_SHA256 = "f8d321d4bf39594034656caf728e04304210dc8dce002db4388b5bbad0bd2014"

_HARNESS = r"""
$ErrorActionPreference='Stop'
$guardPath='__GUARD__'
$inputPath='__INPUT__'
$tokens=$null;$errs=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($guardPath,[ref]$tokens,[ref]$errs)
if($errs.Count -gt 0){throw ('guard.ps1 parse errors: '+$errs.Count)}
$wanted=@('Mono','Seconds','SaveAtomic','ResetThermalWatchdogWindow','EvaluateThermal','Reason','WriteSampleLog')
$funcs=@($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst]},$true) | Where-Object { $wanted -contains $_.Name })
if($funcs.Count -ne $wanted.Count){throw ('missing guard.ps1 functions; found: '+(($funcs|ForEach-Object{$_.Name}) -join ','))}
foreach($f in $funcs){ . ([scriptblock]::Create($f.Extent.Text)) }
$initRe='^\$script:(ThermalStartTicks|LastValidThermalTicks|Tl\d+SinceTicks|MaxTl\d+SpanS|Core85SinceTicks|MaxCore85SpanS|PeakTempC|MinTLimitC|ThermalWarnEpisodes|ActiveThermalWarn|ThermalWarnSeq|WarnTl\d+Samples|WarnCore\d+Samples|WarnSwSamples|Tl0Segs|Core88Segs|SwSegs|MaxTl0Rolling60S|MaxCore88Rolling60S|MaxSwRolling60S|LastThermalStatus|LastThermalStatusSeq)='
$inits=@($ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.AssignmentStatementAst] -and $_.Extent.Text -match $initRe })
$freq=[double][Diagnostics.Stopwatch]::Frequency
$script:FakeTicks=[long]0
function Mono { return [long]$script:FakeTicks }
$RunId='uaea-thermal-policy-cpu-test'
$cfg=[pscustomobject]@{dedicated_bytes=[long](32GB);gpu_stop_bytes=[long](28GB)}
$gpuStopName='GPU_28GIB'
$dedicatedStopName='WDDM_DEDICATED_28GIB'
$Out=Join-Path ([IO.Path]::GetTempPath()) ('uaea-thermal-'+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($Out)
$inp=[IO.File]::ReadAllText($inputPath)|ConvertFrom-Json
$results=[Collections.Generic.List[object]]::new()
try{
 foreach($sc in $inp.scenarios){
  foreach($st in $inits){ . ([scriptblock]::Create($st.Extent.Text)) }
  $logPath=Join-Path $Out ($sc.name+'.jsonl')
  $Log=[IO.StreamWriter]::new($logPath,$false)
  $script:FakeTicks=[long]([Math]::Round([double]$sc.samples[0].t*$freq))
  $script:ThermalStartTicks=Mono;$script:LastValidThermalTicks=$null
  ResetThermalWatchdogWindow
  $stops=[Collections.Generic.List[object]]::new()
  $firstStop=$null;$firstIdx=-1;$i=0
  $useReason=[bool]$sc.use_reason
  foreach($s in $sc.samples){
   $script:FakeTicks=[long]([Math]::Round([double]$s.t*$freq))
   $gpuTotal=if($null -ne $s.gpu_total){[long]$s.gpu_total}else{[long](32GB)}
   $gpuUsed=if($null -ne $s.gpu_used){[long]$s.gpu_used}else{[long](10GB)}
   $wslAvail=if($null -ne $s.wsl_available){[long]$s.wsl_available}else{[long](16GB)}
   $swapUsed=if($null -ne $s.swap_used){[long]$s.swap_used}else{[long]0}
   $commitLimit=if($null -ne $s.commit_limit){[double]$s.commit_limit}else{[double](64GB)}
   $commitUsed=if($null -ne $s.commit_used){[double]$s.commit_used}else{[double](20GB)}
   $physAvail=if($null -ne $s.physical_available){[double]$s.physical_available}else{[double](20GB)}
   $dedUsed=if($null -ne $s.gpu_dedicated_usage){[double]$s.gpu_dedicated_usage}else{[double](10GB)}
   $sampSec=if($null -ne $s.sample_seconds){[double]$s.sample_seconds}else{0.05}
   $x=[pscustomobject]@{
    case='service';utc=[double]$s.t;sample_seconds=$sampSec
    windows=[pscustomobject]@{seq=($i+1);commit_limit=$commitLimit;commit_used=$commitUsed;physical_available=$physAvail;gpu_dedicated_usage=$dedUsed}
    wsl_gpu=[pscustomobject]@{thermal_valid=[int]$s.valid;gpu_temp_c=[double]$s.temp;gpu_t_limit_c=[double]$s.tl;hw_thermal_slowdown=[int]$s.hw;sw_thermal_slowdown=[int]$s.sw;gpu_total=$gpuTotal;gpu_used=$gpuUsed;wsl_available=$wslAvail;swap_used=$swapUsed}
   }
   $r=if($useReason){Reason $x $true}else{EvaluateThermal $x $true}
   WriteSampleLog $x $(if($null -ne $r){[string]$r}else{''})
   if($r){
    $stops.Add([ordered]@{index=$i;reason=[string]$r})
    if($null -eq $firstStop){$firstStop=[string]$r;$firstIdx=$i}
   }
   $i++
   if($r -and $sc.stop_on_first){break}
  }
  $Log.Dispose()
  $statusPath=Join-Path $Out 'thermal-status.json'
  $status=if([IO.File]::Exists($statusPath)){[IO.File]::ReadAllText($statusPath)|ConvertFrom-Json}else{$null}
  $logLines=@([IO.File]::ReadAllLines($logPath) | Where-Object { $_ -ne '' })
  $lastLogged=if($logLines.Count -gt 0){$logLines[-1]|ConvertFrom-Json}else{$null}
  $results.Add([ordered]@{name=[string]$sc.name;first_stop=$firstStop;first_stop_index=$firstIdx;samples_evaluated=$i;stops=@($stops);init_statements=$inits.Count;final_status=$status;last_logged_thermal=$lastLogged.thermal;last_logged_row=$lastLogged})
 }
}finally{ Remove-Item -LiteralPath $Out -Recurse -Force -ErrorAction SilentlyContinue }
Write-Output (ConvertTo-Json -InputObject @($results) -Depth 10 -Compress)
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


def _sample(t: float, temp: float, tl: float, hw: int = 0, sw: int = 0, valid: int = 1, **extra: Any) -> Dict[str, Any]:
    d: Dict[str, Any] = {"t": float(t), "temp": float(temp), "tl": float(tl), "hw": int(hw), "sw": int(sw), "valid": int(valid)}
    d.update(extra)
    return d


def _load_real_service_prefix(path: Path, *, min_seq: Optional[int] = None, max_seq: Optional[int] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    t0 = None
    for ln in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if not ln.strip():
            continue
        o = json.loads(ln)
        if o.get("case") != "service":
            continue
        seq = o.get("challenge_seq")
        if min_seq is not None and (seq is None or seq < min_seq):
            continue
        if max_seq is not None and (seq is None or seq > max_seq):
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


def _build_oscillation_3min() -> List[Dict[str, Any]]:
    """Audit counterexample: 87C, 14s at TL=-1C + 1s at TL=+1C repeating for 180s (hw=sw=0)."""
    out: List[Dict[str, Any]] = []
    for t in range(0, 181):
        # Within every 15s cycle: 14s at TL=-1C, 1s at TL=+1C
        tl = -1.0 if (t % 15) < 14 else 1.0
        out.append(_sample(t, 87.0, tl))
    return out


SYNTHETIC_SCENARIOS: List[Dict[str, Any]] = [
    # Suite 2a: Continuous TL = -1C (hw=sw=0): 29.999s warn-only -> 30.000s STOP GPU_T_LIMIT_LE_0C_ROLLING60_30S.
    {"name": "synthetic_tl0_29_999s_warn_only", "stop_on_first": True,
     "samples": [_sample(t, 85.0, -1.0) for t in range(0, 30)] + [_sample(29.999, 85.0, -1.0)]},
    {"name": "synthetic_tl0_30_000s_stops", "stop_on_first": True,
     "samples": [_sample(t, 85.0, -1.0) for t in range(0, 30)] + [_sample(29.999, 85.0, -1.0), _sample(30.0, 85.0, -1.0)]},
    # Suite 2b: Continuous core = 88.5C / TL = 1C (hw=sw=0): 29.999s warn-only -> 30.000s STOP GPU_CORE_TEMP_GE_88C_ROLLING60_30S.
    {"name": "synthetic_core88_29_999s_warn_only", "stop_on_first": True,
     "samples": [_sample(t, 88.5, 1.0) for t in range(0, 30)] + [_sample(29.999, 88.5, 1.0)]},
    {"name": "synthetic_core88_30_000s_stops", "stop_on_first": True,
     "samples": [_sample(t, 88.5, 1.0) for t in range(0, 30)] + [_sample(29.999, 88.5, 1.0), _sample(30.0, 88.5, 1.0)]},
    # Suite 2c: Audit 3-minute oscillation counterexample (87C, 14s TL=-1C + 1s TL=+1C repeating, hw=sw=0).
    {"name": "synthetic_oscillation_14s_1s_3min_stops", "stop_on_first": True,
     "samples": _build_oscillation_3min()},
    # Suite 2d: Positive-margin sustained warn-only (85C / TL 3C, hw=sw=0 for 180s) -> warnings emitted, ZERO stop.
    {"name": "synthetic_positive_margin_85c_tl3_180s_warn_only", "stop_on_first": True,
     "samples": [_sample(t, 85.0, 3.0) for t in range(0, 181)]},
    # Suite 2e: Genuine 60s recovery aging-out: 25s TL=-1C -> 60s TL=+15C -> 25s TL=-1C -> NO stop.
    {"name": "synthetic_recovery_60s_aging_out_no_stop", "stop_on_first": True,
     "samples": ([_sample(t, 86.0, -1.0) for t in range(0, 26)]
                 + [_sample(t, 68.0, 15.0) for t in range(26, 86)]
                 + [_sample(t, 86.0, -1.0) for t in range(86, 111)])},
    # Suite 2f: No stitching across gap > 3.0s or invalid telemetry.
    {"name": "synthetic_no_stitch_gap_gt_3s", "stop_on_first": True,
     "samples": [_sample(t, 86.0, -1.0) for t in range(0, 29)] + [_sample(32.0, 86.0, -1.0)]},
    {"name": "synthetic_no_stitch_invalid_telemetry", "stop_on_first": True,
     "samples": [_sample(t, 86.0, -1.0) for t in range(0, 29)] + [_sample(29.0, 86.0, -1.0, valid=0)]},
    # Suite 2g (v5): SW_THERMAL_SLOWDOWN (hw=0) warn-first + 60.0s rolling-window >= 30.0s backstop.
    {"name": "synthetic_sw_1s_warn_only", "stop_on_first": True,
     "samples": [_sample(0, 68.0, 26.0), _sample(1, 85.0, -2.0, sw=1)]},
    {"name": "synthetic_sw_10s_warn_only", "stop_on_first": True,
     "samples": [_sample(t, 82.0, 4.0, sw=1) for t in range(0, 11)]},
    {"name": "synthetic_sw_29_999s_warn_only", "stop_on_first": True,
     "samples": [_sample(t, 82.0, 4.0, sw=1) for t in range(0, 30)] + [_sample(29.999, 82.0, 4.0, sw=1)]},
    {"name": "synthetic_sw_30_000s_stops", "stop_on_first": True,
     "samples": [_sample(t, 82.0, 4.0, sw=1) for t in range(0, 30)] + [_sample(29.999, 82.0, 4.0, sw=1), _sample(30.0, 82.0, 4.0, sw=1)]},
    {"name": "synthetic_sw_oscillation_14s_1s_stops", "stop_on_first": True,
     "samples": [_sample(t, 82.0, 4.0, sw=(1 if (t % 15) < 14 else 0)) for t in range(0, 181)]},
    {"name": "synthetic_sw_recovery_60s_aging_out_no_stop", "stop_on_first": True,
     "samples": ([_sample(t, 82.0, 4.0, sw=1) for t in range(0, 26)]
                 + [_sample(t, 68.0, 15.0, sw=0) for t in range(26, 86)]
                 + [_sample(t, 82.0, 4.0, sw=1) for t in range(86, 111)])},
    {"name": "synthetic_sw_offline_continue_after_invalid_no_stitch", "stop_on_first": False,
     "samples": ([_sample(t, 82.0, 4.0, sw=1) for t in range(0, 29)]
                 + [_sample(29.0, 82.0, 4.0, sw=1, valid=0)]
                 + [_sample(30.0, 82.0, 4.0, sw=1), _sample(31.0, 82.0, 4.0, sw=1), _sample(32.0, 82.0, 4.0, sw=1)])},
    {"name": "synthetic_sw_offline_continue_after_gap_no_stitch", "stop_on_first": False,
     "samples": ([_sample(t, 82.0, 4.0, sw=1) for t in range(0, 29)]
                 + [_sample(32.5, 82.0, 4.0, sw=1)]
                 + [_sample(33.5, 82.0, 4.0, sw=1), _sample(34.5, 82.0, 4.0, sw=1), _sample(35.5, 82.0, 4.0, sw=1)])},
    # Suite 3a: Same-sample Class I hard-fault priority over warnings AND rolling-30s threshold.
    {"name": "synthetic_priority_hw_frame0_instant_stop", "stop_on_first": True,
     "samples": [_sample(0, 65.0, 25.0, hw=1, sw=0)]},
    {"name": "synthetic_priority_hw_over_rolling30", "stop_on_first": True,
     "samples": [_sample(t, 88.5, -1.0, sw=1) for t in range(0, 30)] + [_sample(30.0, 88.5, -1.0, hw=1, sw=1)]},
    {"name": "synthetic_priority_hw_over_sw_and_warn", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 88.5, -2.0, hw=1, sw=1)]},
    {"name": "synthetic_priority_invalid_over_warn", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 88.5, -2.0, valid=0)]},
    {"name": "synthetic_priority_stall_over_warn", "stop_on_first": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(3.5, 88.5, -2.0)]},
    # Suite 3b: Simultaneous thermal warning + UMA memory redlines via REAL guard.ps1 Reason().
    {"name": "synthetic_priority_wsl_memory_over_warn", "stop_on_first": True, "use_reason": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 88.5, -2.0, wsl_available=2 * 1024**3)]},
    {"name": "synthetic_priority_windows_commit_over_warn", "stop_on_first": True, "use_reason": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 88.5, -2.0, commit_limit=64 * 1024**3, commit_used=55 * 1024**3)]},
    {"name": "synthetic_priority_gpu_stop_over_warn", "stop_on_first": True, "use_reason": True,
     "samples": [_sample(0, 60.0, 30.0), _sample(1, 88.5, -2.0, gpu_used=28 * 1024**3)]},
    # Audit Repro #2A: Frame 1 healthy (46C/TL 48C) -> Frame 2 simultaneous WINDOWS_COMMIT + 88.5C/TL -1C.
    {"name": "audit_repro_2a_frame2_windows_commit_no_stale_frame1_thermal", "stop_on_first": True, "use_reason": True,
     "samples": [_sample(0, 46.0, 48.0), _sample(1, 88.5, -1.0, commit_limit=64 * 1024**3, commit_used=55 * 1024**3)]},
    # Audit Repro #2B-1: Offline replay (stop_on_first=False): 28s TL=-1C -> valid=0 -> 2s more TL=-1C MUST NOT stitch to 30s!
    {"name": "audit_repro_2b_offline_continue_after_invalid_no_stitch", "stop_on_first": False,
     "samples": ([_sample(t, 86.0, -1.0) for t in range(0, 29)]
                 + [_sample(29.0, 86.0, -1.0, valid=0)]
                 + [_sample(30.0, 86.0, -1.0), _sample(31.0, 86.0, -1.0), _sample(32.0, 86.0, -1.0)])},
    # Audit Repro #2B-2: Offline replay (stop_on_first=False): 28s TL=-1C -> gap > 3.0s -> 2s more TL=-1C MUST NOT stitch to 30s!
    {"name": "audit_repro_2b_offline_continue_after_gap_no_stitch", "stop_on_first": False,
     "samples": ([_sample(t, 86.0, -1.0) for t in range(0, 29)]
                 + [_sample(32.5, 86.0, -1.0)]
                 + [_sample(33.5, 86.0, -1.0), _sample(34.5, 86.0, -1.0), _sample(35.5, 86.0, -1.0)])},
]


@unittest.skipUnless(_pwsh_path() is not None and GUARD_PS1.is_file(), "pwsh.exe (WSL interop) unavailable")
class GuardPs1Rolling60WarnFirstEvaluatorTests(unittest.TestCase):
    """Drives the REAL guard.ps1 EvaluateThermal / ResetThermalWatchdogWindow / Reason functions (AST-extracted)."""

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
            }
            scenarios.append({"name": name, "stop_on_first": False, "samples": samples})
        cls.results = _run_guard_evaluator(scenarios, _pwsh_path())

    def _r(self, name: str) -> Dict[str, Any]:
        self.assertIn(name, self.results)
        return self.results[name]

    def test_guard_source_has_v5_policy_and_zero_single_point_temp_or_sw_stops(self):
        src = GUARD_PS1.read_text(encoding="utf-8")
        # Both launch bundles must remain byte-for-byte identical for guard.ps1 and service.py
        self.assertEqual(GUARD_PS1.read_bytes(), B1_GUARD_PS1.read_bytes())
        self.assertEqual((GUARD_PS1.parent / "service.py").read_bytes(), (B1_GUARD_PS1.parent / "service.py").read_bytes())
        # Class I instant hard stops (0s) strictly intact (HW_THERMAL_SLOWDOWN remains 0s instant!)
        self.assertIn("if($gap -gt 3.0){$stopReason='THERMAL_TELEMETRY_STALL_GT_3S'}", src)
        self.assertIn("elseif(-not $tv){$stopReason='THERMAL_TELEMETRY_INVALID'}", src)
        self.assertIn("elseif($hw -ne 0){$stopReason='HW_THERMAL_SLOWDOWN'}", src)
        for mem_redline in ("WINDOWS_COMMIT", "WINDOWS_PHYSICAL", "WSL_MEMORY", "WSL_SWAP", "GPU_CAPACITY_CHANGED"):
            self.assertIn(mem_redline, src)
        # ZERO single-point temperature / T.Limit / SW_THERMAL_SLOWDOWN stops & ZERO positive-margin kill timers
        for removed in (
            "$stopReason='SW_THERMAL_SLOWDOWN'",
            "$stopReason='GPU_CORE_TEMP_GE_88C'",
            "$stopReason='GPU_T_LIMIT_LE_0C'",
            "$stopReason='GPU_CORE_TEMP_GE_85C_SUSTAINED_15S'",
            "$stopReason='GPU_T_LIMIT_LE_5C_SUSTAINED_15S'",
            "$stopReason='GPU_T_LIMIT_LE_10C_45S'",
            "$stopReason='GPU_T_LIMIT_LE_12C_60S'",
        ):
            self.assertNotIn(removed, src)
        # Exact v5 rolling-60s 30s backstop & policy identifier
        self.assertIn("$stopReason='GPU_T_LIMIT_LE_0C_ROLLING60_30S'", src)
        self.assertIn("$stopReason='GPU_CORE_TEMP_GE_88C_ROLLING60_30S'", src)
        self.assertIn("$stopReason='SW_THERMAL_SLOWDOWN_ROLLING60_30S'", src)
        self.assertIn("$warnCodes.Add('SW_THERMAL_SLOWDOWN_WARN')", src)
        self.assertIn(f"thermal_policy='{POLICY_V5}'", src)
        self.assertGreaterEqual(self._r("synthetic_tl0_30_000s_stops")["init_statements"], 26)
        # Verify service.py startup warmup stricter gate remains untouched
        svc_src = (GUARD_PS1.parent / "service.py").read_text(encoding="utf-8")
        self.assertIn("tc >= 85.0", svc_src)
        self.assertIn("if temp_c >= 85.0 or tl_c <= 5.0:", svc_src)

    # --- Suite 1: Real unmodified prefixes ---
    def test_suite1_real_step1a_s08_t8_prefix_warns_zero_stop_excluding_postflight(self):
        if not S08_RECORD_PATH.is_file():
            self.skipTest("real step1a_s08 Guard record not present")
        self.assertEqual(
            hashlib.sha256(S08_RECORD_PATH.read_bytes()).hexdigest(),
            S08_RECORD_SHA256,
            "sealed step1a_s08 raw resource-samples.jsonl changed",
        )
        # Replay strictly case == 'service' up to seq=1431 (explicitly EXCLUDING seq=1432 postflight!).
        samples = _load_real_service_prefix(S08_RECORD_PATH, max_seq=1431)
        self.assertGreater(len(samples), 100)
        self.assertEqual(samples[-1]["temp"], 86.0)
        self.assertEqual(samples[-1]["tl"], -2.0)
        self.assertTrue(all(s["hw"] == 0 and s["sw"] == 0 and s["valid"] == 1 for s in samples))
        res = _run_guard_evaluator(
            [{"name": "real_s08_t8_service_up_to_1431", "stop_on_first": False, "samples": samples}],
            _pwsh_path(),
        )["real_s08_t8_service_up_to_1431"]
        self.assertIsNone(res["first_stop"], res["stops"])
        st = res["final_status"]
        self.assertIsNone(st["stop_reason"])
        self.assertEqual(st["thermal_policy"], POLICY_V5)
        self.assertTrue(st["tl0_warning_active"])
        self.assertIn("GPU_T_LIMIT_LE_0C_WARNING", st["warning_codes"])
        self.assertGreaterEqual(st["warn_tl0_samples"], 1)
        self.assertGreater(st["thermal_warn_seq"], 0)
        self.assertGreater(st["tl0_rolling60_s"], 0.0)
        self.assertLess(st["tl0_rolling60_s"], 30.0)
        self.assertEqual(st["gpu_t_limit_c"], -2.0)
        # Verify resource-samples.jsonl logged thermal counters match thermal-status.json
        lt = res["last_logged_thermal"]
        self.assertEqual(lt["warn_tl0_samples"], st["warn_tl0_samples"])
        self.assertEqual(lt["thermal_warn_seq"], st["thermal_warn_seq"])
        self.assertEqual(lt["tl0_rolling60_s"], st["tl0_rolling60_s"])
        # Honest boundary: trajectory after legacy seq=1431 truncation remains UNKNOWN (postflight NOT counted).
        replay_verdict = {"prefix_outcome": "warn_only_zero_stop_up_to_seq_1431", "post_truncation": "UNKNOWN"}
        self.assertEqual(replay_verdict["post_truncation"], "UNKNOWN")

    def test_suite1_real_step1a_s07_t7_and_s06_t2_and_legacy_prefixes_zero_stop(self):
        s07_path = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261203T080923Z-9bf52ebf/resource-samples.jsonl")
        if s07_path.is_file():
            self.assertEqual(
                hashlib.sha256(s07_path.read_bytes()).hexdigest(),
                "aa9d8523f60e8543551003b36cbeb34210f60f1a9f8a7a15a9cbda40ef194eee",
            )
            s07_samples = _load_real_service_prefix(s07_path, min_seq=1576, max_seq=1621)
            self.assertEqual(len(s07_samples), 46)
            r07 = _run_guard_evaluator(
                [{"name": "real_s07_t7_1576_1621", "stop_on_first": False, "samples": s07_samples}],
                _pwsh_path(),
            )["real_s07_t7_1576_1621"]
            self.assertIsNone(r07["first_stop"], r07["stops"])
            st07 = r07["final_status"]
            self.assertIsNone(st07["stop_reason"])
            self.assertEqual(st07["thermal_policy"], POLICY_V5)
            self.assertGreater(st07["thermal_warn_seq"], 0)
            self.assertEqual(st07["warn_tl0_samples"], 0)
            self.assertEqual(st07["tl0_rolling60_s"], 0.0)

        s06_path = Path("/home/wqkan_wsl/uaea-n1x/nemotron-bolt/records/manual-20261203T060448Z-8cfbde40/resource-samples.jsonl")
        if s06_path.is_file():
            self.assertEqual(
                hashlib.sha256(s06_path.read_bytes()).hexdigest(),
                "26d1bda249a09dc2f61294468f6b61a1fb2f78ada0f7ffad01e14752b6bac9e4",
            )
            s06_samples = _load_real_service_prefix(s06_path, min_seq=4214, max_seq=4242)
            self.assertEqual(len(s06_samples), 29)
            r06 = _run_guard_evaluator(
                [{"name": "real_s06_t2_4214_4242", "stop_on_first": False, "samples": s06_samples}],
                _pwsh_path(),
            )["real_s06_t2_4214_4242"]
            self.assertIsNone(r06["first_stop"], r06["stops"])
            self.assertIsNone(r06["final_status"]["stop_reason"])
            self.assertEqual(r06["final_status"]["warn_core85_samples"], 0)

        for name, meta in self.real_meta.items():
            with self.subTest(prefix=name):
                self.assertEqual(meta["sha256"], REAL_PREFIXES[name]["sha256"])
                r = self._r(name)
                self.assertIsNone(r["first_stop"], r["stops"])
                self.assertIsNone(r["final_status"]["stop_reason"])
                self.assertGreaterEqual(r["final_status"]["warn_tl5_samples"], 1)

    def test_suite1_real_step2a_s04_seq_190_201_and_service_prefix_v5_warn_only(self):
        if not STEP2A_S04_RECORD_PATH.is_file():
            self.skipTest("real step2a_s04 Guard record not present")
        self.assertEqual(
            hashlib.sha256(STEP2A_S04_RECORD_PATH.read_bytes()).hexdigest(),
            STEP2A_S04_RECORD_SHA256,
            "sealed step2a_s04 raw resource-samples.jsonl changed",
        )
        # Replay exact Turn 1 R2 ramp seq 190..201 AND full service prefix up to seq=201 (excluding postflight seq=202).
        ramp_samples = _load_real_service_prefix(STEP2A_S04_RECORD_PATH, min_seq=190, max_seq=201)
        full_samples = _load_real_service_prefix(STEP2A_S04_RECORD_PATH, max_seq=201)
        self.assertEqual(len(ramp_samples), 12)
        self.assertEqual(ramp_samples[-1]["temp"], 85.0)
        self.assertEqual(ramp_samples[-1]["tl"], -2.0)
        self.assertEqual(ramp_samples[-1]["hw"], 0)
        self.assertEqual(ramp_samples[-1]["sw"], 1)
        self.assertEqual(sum(s["sw"] for s in ramp_samples), 1)
        self.assertEqual(sum(s["hw"] for s in full_samples), 0)
        self.assertEqual(sum(s["sw"] for s in full_samples), 1)

        out = _run_guard_evaluator(
            [
                {"name": "real_step2a_s04_seq_190_201", "stop_on_first": False, "samples": ramp_samples},
                {"name": "real_step2a_s04_service_up_to_201", "stop_on_first": False, "samples": full_samples},
            ],
            _pwsh_path(),
        )
        for case_name in ("real_step2a_s04_seq_190_201", "real_step2a_s04_service_up_to_201"):
            with self.subTest(case=case_name):
                res = out[case_name]
                self.assertIsNone(res["first_stop"], res["stops"])
                st = res["final_status"]
                self.assertIsNone(st["stop_reason"])
                self.assertEqual(st["thermal_policy"], POLICY_V5)
                self.assertTrue(st["sw_warning_active"])
                self.assertEqual(st["warn_sw_samples"], 1)
                self.assertIn("SW_THERMAL_SLOWDOWN_WARN", st["warning_codes"])
                self.assertIn("GPU_T_LIMIT_LE_0C_WARNING", st["warning_codes"])
                self.assertIn("GPU_CORE_TEMP_GE_85C_TRANSIENT", st["warning_codes"])
                self.assertGreater(st["sw_rolling60_s"], 0.0)
                self.assertLess(st["sw_rolling60_s"], 30.0)
                self.assertAlmostEqual(st["max_sw_rolling60_s"], st["sw_rolling60_s"], places=3)
                lt = res["last_logged_thermal"]
                self.assertEqual(lt["warn_sw_samples"], 1)
                self.assertEqual(lt["max_sw_rolling60_s"], st["max_sw_rolling60_s"])

    def test_suite2_v5_sw_rolling60_warn_stop_aging_and_no_stitch(self):
        # 1s, 10s, and 29.999s sw=1 -> WARN ONLY, NO stop
        for name, exp_samples, exp_roll in (
            ("synthetic_sw_1s_warn_only", 1, 1.0),
            ("synthetic_sw_10s_warn_only", 11, 10.0),
            ("synthetic_sw_29_999s_warn_only", 31, 29.999),
        ):
            with self.subTest(case=name):
                r = self._r(name)
                self.assertIsNone(r["first_stop"], r["stops"])
                st = r["final_status"]
                self.assertIsNone(st["stop_reason"])
                self.assertEqual(st["thermal_policy"], POLICY_V5)
                self.assertTrue(st["sw_warning_active"])
                self.assertIn("SW_THERMAL_SLOWDOWN_WARN", st["warning_codes"])
                self.assertEqual(st["warn_sw_samples"], exp_samples)
                self.assertAlmostEqual(st["sw_rolling60_s"], exp_roll, places=3)
                self.assertAlmostEqual(st["max_sw_rolling60_s"], exp_roll, places=3)

        # 30.000s continuous sw=1 -> HARD STOP SW_THERMAL_SLOWDOWN_ROLLING60_30S
        r_stop = self._r("synthetic_sw_30_000s_stops")
        self.assertEqual(r_stop["first_stop"], "SW_THERMAL_SLOWDOWN_ROLLING60_30S")
        self.assertEqual(r_stop["first_stop_index"], 31)
        self.assertEqual(r_stop["final_status"]["stop_reason"], "SW_THERMAL_SLOWDOWN_ROLLING60_30S")
        self.assertAlmostEqual(r_stop["final_status"]["sw_rolling60_s"], 30.0, places=3)
        self.assertAlmostEqual(r_stop["final_status"]["max_sw_rolling60_s"], 30.0, places=3)

        # Oscillating 14s sw=1 + 1s sw=0 -> HARD STOP SW_THERMAL_SLOWDOWN_ROLLING60_30S
        r_osc = self._r("synthetic_sw_oscillation_14s_1s_stops")
        self.assertEqual(r_osc["first_stop"], "SW_THERMAL_SLOWDOWN_ROLLING60_30S")
        self.assertLessEqual(r_osc["first_stop_index"], 35)
        self.assertGreaterEqual(r_osc["final_status"]["sw_rolling60_s"], 30.0)

        # Rolling window decays past 60.0s: 25s sw=1 -> 60s sw=0 -> 25s sw=1 -> NO stop
        r_age = self._r("synthetic_sw_recovery_60s_aging_out_no_stop")
        self.assertIsNone(r_age["first_stop"])
        self.assertIsNone(r_age["final_status"]["stop_reason"])
        self.assertAlmostEqual(r_age["final_status"]["sw_rolling60_s"], 25.0, places=2)
        self.assertAlmostEqual(r_age["final_status"]["max_sw_rolling60_s"], 25.0, places=2)

        # Invalid & gap frames reset sw rolling accumulator (never stitches to 30s)
        r_inv = self._r("synthetic_sw_offline_continue_after_invalid_no_stitch")
        self.assertEqual([s["reason"] for s in r_inv["stops"]], ["THERMAL_TELEMETRY_INVALID"])
        self.assertAlmostEqual(r_inv["final_status"]["sw_rolling60_s"], 2.0, places=2)
        self.assertIsNone(r_inv["final_status"]["stop_reason"])

        r_gap = self._r("synthetic_sw_offline_continue_after_gap_no_stitch")
        self.assertEqual([s["reason"] for s in r_gap["stops"]], ["THERMAL_TELEMETRY_STALL_GT_3S"])
        self.assertAlmostEqual(r_gap["final_status"]["sw_rolling60_s"], 2.0, places=2)
        self.assertIsNone(r_gap["final_status"]["stop_reason"])

    # --- Suite 2: Rolling-60s timing, oscillation defeat & recovery aging ---
    def test_suite2_rolling60_exact_boundaries_29_999s_vs_30_000s(self):
        # TL = -1C: 29.999s -> warning only (NO stop); 30.000s -> STOP GPU_T_LIMIT_LE_0C_ROLLING60_30S
        r_tl_w = self._r("synthetic_tl0_29_999s_warn_only")
        self.assertIsNone(r_tl_w["first_stop"])
        st_w = r_tl_w["final_status"]
        self.assertIsNone(st_w["stop_reason"])
        self.assertTrue(st_w["tl0_warning_active"])
        self.assertIn("GPU_T_LIMIT_LE_0C_WARNING", st_w["warning_codes"])
        self.assertAlmostEqual(st_w["tl0_rolling60_s"], 29.999, places=3)
        self.assertEqual(st_w["warn_tl0_samples"], 31)

        r_tl_s = self._r("synthetic_tl0_30_000s_stops")
        self.assertEqual(r_tl_s["first_stop"], "GPU_T_LIMIT_LE_0C_ROLLING60_30S")
        self.assertEqual(r_tl_s["first_stop_index"], 31)
        self.assertEqual(r_tl_s["final_status"]["stop_reason"], "GPU_T_LIMIT_LE_0C_ROLLING60_30S")
        self.assertAlmostEqual(r_tl_s["final_status"]["tl0_rolling60_s"], 30.0, places=3)

        # core = 88.5C / TL = 1C: 29.999s -> warning only (NO stop); 30.000s -> STOP GPU_CORE_TEMP_GE_88C_ROLLING60_30S
        r_c_w = self._r("synthetic_core88_29_999s_warn_only")
        self.assertIsNone(r_c_w["first_stop"])
        st_cw = r_c_w["final_status"]
        self.assertIsNone(st_cw["stop_reason"])
        self.assertTrue(st_cw["core88_warning_active"])
        self.assertIn("GPU_CORE_TEMP_GE_88C_WARNING", st_cw["warning_codes"])
        self.assertAlmostEqual(st_cw["core88_rolling60_s"], 29.999, places=3)
        self.assertEqual(st_cw["warn_core88_samples"], 31)

        r_c_s = self._r("synthetic_core88_30_000s_stops")
        self.assertEqual(r_c_s["first_stop"], "GPU_CORE_TEMP_GE_88C_ROLLING60_30S")
        self.assertEqual(r_c_s["first_stop_index"], 31)
        self.assertEqual(r_c_s["final_status"]["stop_reason"], "GPU_CORE_TEMP_GE_88C_ROLLING60_30S")
        self.assertAlmostEqual(r_c_s["final_status"]["core88_rolling60_s"], 30.0, places=3)

    def test_suite2_oscillation_defeat_positive_margin_warn_only_aging_out_and_no_stitch(self):
        # Audit's 3-min oscillation (87C, 14s TL=-1C + 1s TL=+1C repeating) -> MUST STOP deterministically at 30.0s!
        r_osc = self._r("synthetic_oscillation_14s_1s_3min_stops")
        self.assertEqual(r_osc["first_stop"], "GPU_T_LIMIT_LE_0C_ROLLING60_30S")
        self.assertLessEqual(r_osc["first_stop_index"], 35)
        self.assertGreaterEqual(r_osc["final_status"]["tl0_rolling60_s"], 30.0)

        # Positive-margin sustained warn-only (85C / TL 3C, hw=sw=0 for 180s) -> warnings emitted, ZERO stop!
        r_pos = self._r("synthetic_positive_margin_85c_tl3_180s_warn_only")
        self.assertIsNone(r_pos["first_stop"])
        st_pos = r_pos["final_status"]
        self.assertIsNone(st_pos["stop_reason"])
        self.assertEqual(st_pos["warn_tl12_samples"], 181)
        self.assertEqual(st_pos["warn_tl5_samples"], 181)
        self.assertEqual(st_pos["warn_core85_samples"], 181)
        self.assertEqual(st_pos["thermal_warn_seq"], 181)
        self.assertEqual(st_pos["warn_tl0_samples"], 0)
        self.assertEqual(st_pos["warn_core88_samples"], 0)
        self.assertEqual(st_pos["tl0_rolling60_s"], 0.0)
        self.assertEqual(st_pos["core88_rolling60_s"], 0.0)

        # Genuine 60s recovery aging-out (25s TL=-1C -> 60s TL=+15C -> 25s TL=-1C) -> NO stop!
        r_age = self._r("synthetic_recovery_60s_aging_out_no_stop")
        self.assertIsNone(r_age["first_stop"])
        st_age = r_age["final_status"]
        self.assertIsNone(st_age["stop_reason"])
        self.assertAlmostEqual(st_age["tl0_rolling60_s"], 25.0, places=2)
        self.assertAlmostEqual(st_age["max_tl0_rolling60_s"], 25.0, places=2)

        # No stitching across gap > 3.0s or invalid telemetry
        r_gap = self._r("synthetic_no_stitch_gap_gt_3s")
        self.assertEqual(r_gap["first_stop"], "THERMAL_TELEMETRY_STALL_GT_3S")
        self.assertLessEqual(r_gap["final_status"]["tl0_rolling60_s"], 28.0)

        r_inv = self._r("synthetic_no_stitch_invalid_telemetry")
        self.assertEqual(r_inv["first_stop"], "THERMAL_TELEMETRY_INVALID")
        self.assertFalse(r_inv["final_status"]["valid"])
        self.assertEqual(r_inv["final_status"]["stop_reason"], "THERMAL_TELEMETRY_INVALID")
        self.assertLessEqual(r_inv["final_status"]["tl0_rolling60_s"], 28.0)

    # --- Suite 3a: Hard-fault priority ---
    def test_suite3_hard_fault_priority_over_warnings_and_rolling30(self):
        expected = {
            "synthetic_priority_hw_frame0_instant_stop": "HW_THERMAL_SLOWDOWN",
            "synthetic_priority_hw_over_rolling30": "HW_THERMAL_SLOWDOWN",
            "synthetic_priority_hw_over_sw_and_warn": "HW_THERMAL_SLOWDOWN",
            "synthetic_priority_invalid_over_warn": "THERMAL_TELEMETRY_INVALID",
            "synthetic_priority_stall_over_warn": "THERMAL_TELEMETRY_STALL_GT_3S",
            "synthetic_priority_wsl_memory_over_warn": "WSL_MEMORY",
            "synthetic_priority_windows_commit_over_warn": "WINDOWS_COMMIT",
            "synthetic_priority_gpu_stop_over_warn": "GPU_28GIB",
        }
        for name, reason in expected.items():
            with self.subTest(case=name):
                r = self._r(name)
                self.assertEqual(r["first_stop"], reason)
        self.assertEqual(self._r("synthetic_priority_hw_frame0_instant_stop")["first_stop_index"], 0)

    def test_audit_repro_2a_frame2_windows_commit_omits_stale_frame1_thermal(self):
        r = self._r("audit_repro_2a_frame2_windows_commit_no_stale_frame1_thermal")
        self.assertEqual(r["first_stop"], "WINDOWS_COMMIT")
        self.assertEqual(r["first_stop_index"], 1)
        row = r["last_logged_row"]
        self.assertEqual(row["windows"]["seq"], 2)
        # Raw Frame 2 sensor readings preserved
        self.assertEqual(row["wsl_gpu"]["gpu_temp_c"], 88.5)
        self.assertEqual(row["wsl_gpu"]["gpu_t_limit_c"], -1.0)
        # ZERO Frame-1 stale thermal data leaked onto Frame 2
        self.assertIsNone(row["thermal"])
        self.assertEqual(row["thermal_omitted_reason"], "preempted_by_hard_stop:WINDOWS_COMMIT")

    def test_audit_repro_2b_offline_replay_resets_rolling60_across_invalid_and_gap_frames(self):
        # Invalid frame resets rolling accumulator; continuing 3 valid TL=-1C frames stays at 2.0s (never stitches to 30s!)
        r_inv = self._r("audit_repro_2b_offline_continue_after_invalid_no_stitch")
        self.assertEqual(r_inv["first_stop"], "THERMAL_TELEMETRY_INVALID")
        self.assertEqual([s["reason"] for s in r_inv["stops"]], ["THERMAL_TELEMETRY_INVALID"])
        self.assertNotIn("GPU_T_LIMIT_LE_0C_ROLLING60_30S", [s["reason"] for s in r_inv["stops"]])
        self.assertAlmostEqual(r_inv["final_status"]["tl0_rolling60_s"], 2.0, places=2)
        self.assertIsNone(r_inv["final_status"]["stop_reason"])

        # Gap > 3.0s frame resets rolling accumulator; continuing 3 valid TL=-1C frames stays at 2.0s (never stitches to 30s!)
        r_gap = self._r("audit_repro_2b_offline_continue_after_gap_no_stitch")
        self.assertEqual(r_gap["first_stop"], "THERMAL_TELEMETRY_STALL_GT_3S")
        self.assertEqual([s["reason"] for s in r_gap["stops"]], ["THERMAL_TELEMETRY_STALL_GT_3S"])
        self.assertNotIn("GPU_T_LIMIT_LE_0C_ROLLING60_30S", [s["reason"] for s in r_gap["stops"]])
        self.assertAlmostEqual(r_gap["final_status"]["tl0_rolling60_s"], 2.0, places=2)
        self.assertIsNone(r_gap["final_status"]["stop_reason"])

    def test_audit_repro_3_service_warmup_policy_note_matches_v5(self):
        import importlib.util
        svc_path = GUARD_PS1.parent / "service.py"
        spec = importlib.util.spec_from_file_location("_uaea_test_service_note", svc_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        note = mod.STARTUP_WARMUP_THERMAL_POLICY_NOTE
        self.assertIn(POLICY_V5, note)
        self.assertIn("zero single-point temp/T.Limit/sw stops", note)
        self.assertIn("single-sample core >= 85C or T.Limit <= 5C aborts warmup", note)
        self.assertNotIn("with instant stops on core >= 88C", note)
        self.assertNotIn("sustained >= 15s", note)


def _write_guard(root: Path, run_id: str) -> Path:
    g = root / "guard"
    (g / "service").mkdir(parents=True)
    (g / "service/manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return g


_DELETE_KEY = object()


class _ThermalScript:
    """Fake Guard publication driven by a synthetic clock; sleep_fn advances time and publishes a new seq."""

    def __init__(
        self,
        guard: Path,
        run_id: str,
        trajectory,
        base_utc: float = 1796300000.0,
        first_sleep: Optional[float] = None,
        extra_fn=None,
    ):
        self.guard = guard
        self.run_id = run_id
        self.trajectory = trajectory  # t -> (temp, tl, hw, sw, stop_reason)
        self.extra_fn = extra_fn  # optional t -> dict of watermark/status overrides (_DELETE_KEY removes key)
        self.t = 0.0
        self.base = base_utc
        self.seq = 100
        self.first_sleep = first_sleep
        self.publish()

    def publish(self):
        temp, tl, hw, sw, stop = self.trajectory(self.t)
        payload: Dict[str, Any] = {
            "run_id": self.run_id, "seq": self.seq, "utc": self.base + self.t - 0.1, "valid": True,
            "gpu_temp_c": temp, "gpu_t_limit_c": tl, "hw_thermal_slowdown": hw, "sw_thermal_slowdown": sw,
            "stop_reason": stop, "thermal_policy": POLICY_V5,
            "thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0,
            "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0,
            "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0,
        }
        if self.extra_fn is not None:
            for k, v in self.extra_fn(self.t).items():
                if v is _DELETE_KEY:
                    payload.pop(k, None)
                else:
                    payload[k] = v
        (self.guard / "thermal-status.json").write_text(json.dumps(payload), encoding="utf-8")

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


class DailyGuardGateV4AlignmentTests(unittest.TestCase):
    RUN_ID = "dddddddd-1111-2222-3333-444444444444"

    def _verify(self, trajectory, **kw):
        with tempfile.TemporaryDirectory() as td:
            g = _write_guard(Path(td), self.RUN_ID)
            ts = _ThermalScript(g, self.RUN_ID, trajectory)
            return dgg.verify_guard_thermal_ready(g, **kw, **ts.kwargs())

    def test_in_flight_defers_single_point_core88_tl0_and_sw_to_guard_while_failing_class1(self):
        # Single-point core=88.5C, TL=-2.0C, and transient sw=1 (hw=0, stop_reason=None) PASS in-flight under v5!
        r88 = self._verify(lambda t: (88.5, 1.0, 0, 0, None), require_recovery=False)
        self.assertTrue(r88["thermal_ready"], r88)
        self.assertEqual(r88["transient_core_ge88_samples"], 1)
        rtl0 = self._verify(lambda t: (86.0, -2.0, 0, 0, None), require_recovery=False)
        self.assertTrue(rtl0["thermal_ready"], rtl0)
        self.assertEqual(rtl0["transient_tl_le0_samples"], 1)
        rsw = self._verify(lambda t: (85.0, -2.0, 0, 1, None), require_recovery=False)
        self.assertTrue(rsw["thermal_ready"], rsw)
        self.assertTrue(rsw["sw_thermal_slowdown"])
        self.assertEqual(rsw["transient_sw_slowdown_samples"], 1)

        # Class I / Guard stop_reason ALWAYS fail immediately in-flight (< 1.0s)
        cases = {
            "guard_rolling_tl0": ((86.0, -1.0, 0, 0, "GPU_T_LIMIT_LE_0C_ROLLING60_30S"),
                                  "guard_thermal_redline_active:GPU_T_LIMIT_LE_0C_ROLLING60_30S"),
            "guard_rolling_core88": ((88.5, 1.0, 0, 0, "GPU_CORE_TEMP_GE_88C_ROLLING60_30S"),
                                     "guard_thermal_redline_active:GPU_CORE_TEMP_GE_88C_ROLLING60_30S"),
            "guard_rolling_sw": ((85.0, 2.0, 0, 1, "SW_THERMAL_SLOWDOWN_ROLLING60_30S"),
                                 "guard_thermal_redline_active:SW_THERMAL_SLOWDOWN_ROLLING60_30S"),
            "guard_hw_stop": ((70.0, 20.0, 1, 0, "HW_THERMAL_SLOWDOWN"),
                              "guard_thermal_redline_active:HW_THERMAL_SLOWDOWN"),
            "hw": ((70.0, 20.0, 1, 0, None), "guard_thermal_slowdown_active"),
            "hw_and_sw": ((85.0, -2.0, 1, 1, None), "guard_thermal_slowdown_active"),
        }
        for label, (state, needle) in cases.items():
            with self.subTest(case=label):
                res = self._verify(lambda t, s=state: s, require_recovery=False)
                self.assertFalse(res["thermal_ready"])
                self.assertIn(needle, res["reason"])
                self.assertLess(res["waited_s"], 1.0)

        # Cooldown (require_recovery=True) waits gracefully for transient sw=1 to clear -> PASS, or times out at 60s
        res_sw_cool = self._verify(
            lambda t: (85.0, -1.0, 0, 1, None) if t < 8.0 else (72.0, 18.0, 0, 0, None),
            max_wait_s=60.0, require_recovery=True,
        )
        self.assertTrue(res_sw_cool["thermal_ready"], res_sw_cool)
        self.assertGreater(res_sw_cool["transient_sw_slowdown_samples"], 0)
        res_sw_to = self._verify(
            lambda t: (72.0, 18.0, 0, 1, None),
            max_wait_s=60.0, require_recovery=True,
        )
        self.assertFalse(res_sw_to["thermal_ready"])
        self.assertIn("thermal_recovery_timeout", res_sw_to["reason"])
        self.assertIn("sw_thermal_slowdown=1", res_sw_to["reason"])

    def test_pre_and_post_turn_wait_gracefully_up_to_60s_for_cooldown(self):
        # Cools from 86C / TL=-1C to 72C / TL=18C at t=12s -> PASS
        res = self._verify(
            lambda t: (86.0, -1.0, 0, 0, None) if t < 12.0 else (72.0, 18.0, 0, 0, None),
            max_wait_s=60.0, require_recovery=True,
        )
        self.assertTrue(res["thermal_ready"], res)
        self.assertGreater(res["transient_tl_le0_samples"], 0)
        self.assertGreaterEqual(res["waited_s"], 12.0)
        self.assertLess(res["waited_s"], 60.0)

        # Stays hot (85C / TL=5C) through 60.0s -> fails with thermal_recovery_timeout
        tout = self._verify(lambda t: (85.0, 5.0, 0, 0, None), max_wait_s=60.0, require_recovery=True)
        self.assertFalse(tout["thermal_ready"])
        self.assertTrue(tout["reason"].startswith("thermal_recovery_timeout"), tout["reason"])
        self.assertGreaterEqual(tout["waited_s"], 60.0)

    def test_watermark_diff_strictly_same_run_id_v5_and_v4_archive_compat(self):
        pre = {"run_id": "run-A", "thermal_policy": POLICY_V5,
               "thermal_warn_seq": 2, "warn_tl12_samples": 2, "warn_tl5_samples": 1,
               "warn_tl0_samples": 0, "warn_core85_samples": 1, "warn_core88_samples": 0, "warn_sw_samples": 0,
               "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0}
        post_same = {**pre, "thermal_warn_seq": 5, "warn_tl0_samples": 2, "warn_sw_samples": 1,
                     "max_tl0_rolling60_s": 2.1, "max_sw_rolling60_s": 1.095}
        d = dgg.diff_thermal_watermarks(pre, post_same)
        self.assertTrue(d["comparable"])
        self.assertTrue(d["evidence_integrity_ok"])
        self.assertEqual(d["integrity_errors"], [])
        self.assertTrue(d["same_run_id"])
        self.assertTrue(d["has_warnings"])
        self.assertEqual(d["delta_thermal_warn_seq"], 3)
        self.assertEqual(d["delta_warn_tl0_samples"], 2)
        self.assertEqual(d["delta_warn_sw_samples"], 1)
        self.assertAlmostEqual(d["max_sw_rolling60_s"], 1.095, places=3)
        self.assertIn("SW_THERMAL_SLOWDOWN_WARN", d["warning_codes"])
        self.assertIn("[THERMAL-WARN]", d["message"])
        self.assertIn("sw=+1", d["message"])
        # Forged/shrinking max_sw_rolling60_s -> rejected loudly!
        post_shrink = {**post_same, "max_sw_rolling60_s": 0.5}
        ds = dgg.diff_thermal_watermarks(post_same, post_shrink)
        self.assertFalse(ds["comparable"])
        self.assertFalse(ds["evidence_integrity_ok"])
        self.assertTrue(any("watermark_regression:max_sw_rolling60_s" in e for e in ds["integrity_errors"]), ds["integrity_errors"])
        # Different run_id -> NEVER diffed or emitted; evidence_integrity_ok=False
        post_other = {**post_same, "run_id": "run-B"}
        dm = dgg.diff_thermal_watermarks(pre, post_other)
        self.assertFalse(dm["comparable"])
        self.assertFalse(dm["evidence_integrity_ok"])
        self.assertFalse(dm["same_run_id"])
        self.assertFalse(dm["has_warnings"])
        self.assertIsNone(dm["message"])
        self.assertTrue(any("run_id_mismatch" in e for e in dm["integrity_errors"]))
        # Backward compatibility: reading archived v4 (s04..s12) records without v5 sw fields succeeds cleanly
        pre_v4 = {"run_id": "run-v4", "thermal_policy": POLICY_V4,
                  "thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0,
                  "warn_tl0_samples": 0, "warn_core85_samples": 0, "warn_core88_samples": 0,
                  "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0}
        post_v4 = {**pre_v4, "thermal_warn_seq": 3, "warn_tl5_samples": 3}
        dv4 = dgg.diff_thermal_watermarks(pre_v4, post_v4, expected_policy=POLICY_V4)
        self.assertTrue(dv4["comparable"], dv4)
        self.assertTrue(dv4["evidence_integrity_ok"])
        self.assertEqual(dv4["thermal_policy"], POLICY_V4)
        self.assertEqual(dv4["delta_warn_tl5_samples"], 3)
        self.assertIsNone(dv4["max_sw_rolling60_s"])

    def test_verify_guard_thermal_ready_records_actual_policy_and_rejects_v4_v3_or_missing(self):
        for label, override in (
            ("v4_policy", {"thermal_policy": POLICY_V4}),
            ("v3_policy", {"thermal_policy": "core_ge85_15s_ge88_tl_le5_15s_tl_le10_45s_v3"}),
            ("missing_policy", {"thermal_policy": _DELETE_KEY}),
            ("non_string_policy", {"thermal_policy": 5}),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                g = _write_guard(Path(td), self.RUN_ID)
                ts = _ThermalScript(g, self.RUN_ID, lambda t: (60.0, 30.0, 0, 0, None),
                                    extra_fn=lambda t, ov=override: ov)
                res = dgg.verify_guard_thermal_ready(g, max_wait_s=5.0, require_recovery=True, **ts.kwargs())
                self.assertFalse(res["thermal_ready"], res)
                self.assertIn("thermal_policy_mismatch", res["reason"])
                # Must record ACTUAL published thermal_policy, NEVER silently stamping v5!
                self.assertNotEqual(res["thermal_policy"], POLICY_V5)
                if label == "v4_policy":
                    self.assertEqual(res["thermal_policy"], POLICY_V4)
                elif label == "v3_policy":
                    self.assertEqual(res["thermal_policy"], "core_ge85_15s_ge88_tl_le5_15s_tl_le10_45s_v3")
                elif label == "missing_policy":
                    self.assertIsNone(res["thermal_policy"])

    def test_pilot_pre_turn_queue_first_and_in_flight_call_sites(self):
        src = (DAILY / "pilot.py").read_text(encoding="utf-8")
        q_pos = src.index("pre_q=daily_guard_gate.verify_vllm_queue_empty_2x(guarded_url(launch_config()))")
        th_pos = src.index("pre_th=daily_guard_gate.verify_guard_thermal_ready(a.guard,max_wait_s=60.0,require_recovery=True,tolerate_transient_tl_le5=True,expected_policy=daily_guard_gate.THERMAL_POLICY_V5)")
        self.assertLess(q_pos, th_pos, "pre-turn thermal admission must run strictly after 2x queue-empty")
        self.assertIn("verify_guard_thermal_ready(guard,require_recovery=False,tolerate_transient_tl_le5=True,expected_policy=daily_guard_gate.THERMAL_POLICY_V5)", src)


class PilotV4ReceiptsAndThermalWarnTests(unittest.TestCase):
    """Formal pilot.run_profile() tests for Suite 3b (T8 stream-drop + reconnect-refused) and Suite 4 ([THERMAL-WARN])."""

    RUN_ID = "eeeeeeee-1111-2222-3333-444444444444"
    BRIDGE_UUID = "99999999-8888-7777-6666-555555555555"
    RESP_ID = "resp_v4_turn_01"

    def _run_turn(
        self,
        *,
        home: Path,
        guard: Path,
        profile: str,
        pre_traj,
        post_traj,
        pre_extra_fn=None,
        post_extra_fn=None,
        first_sleep: Optional[float] = None,
        run_from_fn=None,
        post_queue_ok: bool = True,
    ) -> Dict[str, Any]:
        inp = home.parent / f"in_{profile}_{len(list((home / 'runs').iterdir())) if (home / 'runs').is_dir() else 0}.txt"
        inp.write_text("v4 thermal test prompt\n", encoding="utf-8")
        original_verify = dgg.verify_guard_thermal_ready
        thermal_calls: List[Dict[str, Any]] = []
        order: List[str] = []
        run_from_calls = [0]
        pre_done = [False]
        existing_runs = set((home / "runs").iterdir()) if (home / "runs").is_dir() else set()

        def _th(g, **kw):
            thermal_calls.append(dict(kw))
            order.append("thermal")
            if not pre_done[0]:
                pre_done[0] = True
                ts = _ThermalScript(g, self.RUN_ID, pre_traj, extra_fn=pre_extra_fn)
                return original_verify(g, **kw, **ts.kwargs())
            ts = _ThermalScript(g, self.RUN_ID, post_traj, first_sleep=first_sleep, extra_fn=post_extra_fn)
            return original_verify(g, **kw, **ts.kwargs())

        def _q(_url, **_kw):
            order.append("queue")
            if order.count("queue") == 1:
                return {"queue_empty_verified": True, "after_s": 1.0, "polls": []}
            if post_queue_ok:
                return {"queue_empty_verified": True, "after_s": 1.0, "polls": []}
            return {"queue_empty_verified": False, "after_s": 0.1,
                    "polls": [{"metrics_ok": False, "error": "ConnectionRefusedError:[Errno 111] Connection refused"}]}

        def _default_run_from(source, out, text, g, **_kw):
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

        def _wrapped_run_from(*args, **kwargs):
            run_from_calls[0] += 1
            return run_from_fn(*args, **kwargs)

        rf = _wrapped_run_from if run_from_fn is not None else _default_run_from

        args = SimpleNamespace(
            profile=profile, expected_profile=None, guard=guard, input_file=inp, branch_from=None,
            cpu_fixture=False, rehearsal=True, cpu_form_fixture=False, goal_projection_mode="shadow_capture",
            goal_max_age_turns=4, goal_max_compactions=1,
        )
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        error = None
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err), \
             patch.object(pilot, "owned_guard", return_value={"verified": True, "run_id": self.RUN_ID}), \
             patch.object(pilot, "previous", return_value=None), \
             patch.object(pilot, "inspect_checkpoint", return_value=None), \
             patch.object(pilot, "verify_native_origin", return_value=None), \
             patch.object(pilot, "calendar_notice", return_value=None), \
             patch.object(dgg, "verify_guard_thermal_ready", side_effect=_th), \
             patch.object(dgg, "verify_vllm_queue_empty_2x", side_effect=_q), \
             patch.object(study, "run_from", side_effect=rf):
            try:
                pilot.run_profile(args, home)
            except Exception as exc:
                error = exc
        new_runs = sorted(set((home / "runs").iterdir()) - existing_runs) if (home / "runs").is_dir() else []
        out_dict: Dict[str, Any] = {
            "error": error, "stdout": buf_out.getvalue(), "stderr": buf_err.getvalue(),
            "order": order, "thermal_calls": thermal_calls, "run_from_calls": run_from_calls[0],
            "new_runs": new_runs,
        }
        if new_runs:
            rd = new_runs[-1]
            out_dict["rd"] = rd
            if (rd / "entry-outcome.json").is_file():
                out_dict["eo"] = json.loads((rd / "entry-outcome.json").read_text(encoding="utf-8"))
            if (rd / "turn-guard-gate.json").is_file():
                out_dict["tgg"] = json.loads((rd / "turn-guard-gate.json").read_text(encoding="utf-8"))
        return out_dict

    def _make_profile(self, name: str):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        guard = _write_guard(root, self.RUN_ID)
        home = root / "rehearsal-profiles" / name
        home.mkdir(parents=True)
        prev_latest = {"checkpoint": str(home / "runs/turn-prev"), "thread": "thr-prev",
                       "state_recoverable": True, "delivery_complete": True}
        (home / "latest.json").write_text(json.dumps(prev_latest), encoding="utf-8")
        return root, guard, home, prev_latest

    # --- Pre-turn graceful 60s wait & rejection ---
    def test_pre_turn_queue_first_graceful_wait_and_60s_reject(self):
        # Staying hot (85C / TL=5C) through 60.0s rejects turn launch (0 calls to run_from, latest preserved).
        _, guard, home, prev_latest = self._make_profile("pre_turn_timeout_60s")
        r = self._run_turn(
            home=home, guard=guard, profile="pre_turn_timeout_60s",
            pre_traj=lambda t: (85.0, 5.0, 0, 0, None),
            post_traj=lambda t: (65.0, 25.0, 0, 0, None),
        )
        self.assertEqual(r["order"], ["queue", "thermal"])
        self.assertEqual(r["run_from_calls"], 0)
        self.assertIsNotNone(r["error"])
        self.assertIn("PRE_TURN_GUARD_GATE", str(r["error"]))
        self.assertIn("thermal_recovery_timeout", str(r["error"]))
        self.assertEqual(r["new_runs"], [])
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), prev_latest)

        # Cooling from 85C / TL=5C to 72C / TL=18C within 10s waits gracefully and succeeds!
        _, guard2, home2, _ = self._make_profile("pre_turn_cools_10s")
        r2 = self._run_turn(
            home=home2, guard=guard2, profile="pre_turn_cools_10s",
            pre_traj=lambda t: (85.0, 5.0, 0, 0, None) if t < 10.0 else (72.0, 18.0, 0, 0, None),
            post_traj=lambda t: (70.0, 20.0, 0, 0, None),
        )
        self.assertIsNone(r2["error"])
        self.assertEqual(r2["run_from_calls"], 1)
        self.assertTrue(r2["eo"]["advance_allowed"])

    # --- Suite 3b: Formal T8-style stream drop + ConnectionRefusedError replay ---
    def test_suite3_t8_stream_drop_and_reconnect_refused_preserves_receipts_and_latest(self):
        _, guard, home, prev_latest = self._make_profile("t8_stream_drop_reconnect_refused")
        uuid1 = "11111111-2222-3333-4444-555555555551"
        uuid2 = "11111111-2222-3333-4444-555555555552"

        def _t8_drop_run_from(source, out, text, g, **_kw):
            out.mkdir(parents=True, exist_ok=True)
            req1 = {"model": "nemotron-bolt-n1x", "input": [{"role": "user", "content": "t8 attempt 1"}]}
            req2 = {"model": "nemotron-bolt-n1x", "input": [{"role": "user", "content": "t8 attempt 2"}]}
            (out / "actual-projected-request-1.json").write_text(json.dumps(req1), encoding="utf-8")
            (out / "actual-projected-request-2.json").write_text(json.dumps(req2), encoding="utf-8")
            fwd1 = hashlib.sha256(json.dumps(req1, ensure_ascii=False).encode("utf-8")).hexdigest()
            fwd2 = hashlib.sha256(json.dumps(req2, ensure_ascii=False).encode("utf-8")).hexdigest()
            (out / "model-http-audit.jsonl").write_text(
                json.dumps({"event": "request_prepared", "sequence": 1, "request_id": uuid1, "forwarded_bytes_sha256": fwd1}) + "\n"
                + json.dumps({"event": "request_prepared", "sequence": 2, "request_id": uuid2, "forwarded_bytes_sha256": fwd2}) + "\n",
                encoding="utf-8",
            )
            # Attempt 1 stream dropped mid-flight (no terminal event); attempt 2 reconnect refused (no SSE).
            sdir1 = out / "streams" / uuid1
            sdir1.mkdir(parents=True)
            (sdir1 / "upstream.sse").write_text('event: response.created\ndata: {"type":"response.created"}\n\n', encoding="utf-8")
            (out / "result.json").write_text(json.dumps({
                "thread": "thr-prev", "turn": "turn-t8", "terminal": "failed",
                "classification": "execution_failure", "reason": "execution_failure",
                "delivery_validation": {"delivery_complete": False, "terminal_confirmed": False},
            }), encoding="utf-8")
            raise ConnectionRefusedError("[Errno 111] Connection refused to 127.0.0.1:8003")

        pre_wm = {"thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0,
                  "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0,
                  "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0}
        post_wm = {"thermal_warn_seq": 10, "warn_tl12_samples": 10, "warn_tl5_samples": 5, "warn_tl0_samples": 1,
                   "warn_core85_samples": 4, "warn_core88_samples": 0, "warn_sw_samples": 0,
                   "max_tl0_rolling60_s": 30.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0}

        r = self._run_turn(
            home=home, guard=guard, profile="t8_stream_drop_reconnect_refused",
            pre_traj=lambda t: (44.0, 50.0, 0, 0, None),
            post_traj=lambda t: (86.0, -2.0, 0, 0, "GPU_T_LIMIT_LE_0C_ROLLING60_30S"),
            pre_extra_fn=lambda t: pre_wm,
            post_extra_fn=lambda t: post_wm,
            run_from_fn=_t8_drop_run_from,
            post_queue_ok=False,
        )
        self.assertIsInstance(r["error"], ConnectionRefusedError)
        rd = r["rd"]
        # Separate receipts preserved for both attempts
        self.assertTrue((rd / "actual-projected-request-1.json").is_file())
        self.assertTrue((rd / "actual-projected-request-2.json").is_file())
        self.assertTrue((rd / "entry-outcome.json").is_file())
        self.assertTrue((rd / "turn-guard-gate.json").is_file())
        self.assertTrue((home / "needs-review.json").is_file())
        pt = r["tgg"]["post_turn"]
        self.assertFalse(pt["ok"])
        self.assertEqual(pt["tri_id"]["correlated_requests_count"], 2)
        self.assertEqual(pt["tri_id"]["host_attempt"], 2)
        self.assertEqual(pt["tri_id"]["server_terminal_state"], "UNKNOWN")
        self.assertIn("turn_exception:ConnectionRefusedError", pt["reasons"])
        self.assertIn("missing_server_terminal_event", pt["reasons"])
        self.assertIn("queue_empty_verification_failed", pt["reasons"])
        self.assertIn("thermal_not_ready:guard_thermal_redline_active:GPU_T_LIMIT_LE_0C_ROLLING60_30S", pt["reasons"])
        self.assertFalse(r["eo"]["advance_allowed"])
        self.assertEqual(r["eo"]["server_terminal_state"], "UNKNOWN")
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), prev_latest)
        # Operator STILL sees [THERMAL-WARN] delta on the abnormal ConnectionRefusedError exit!
        self.assertIn("[THERMAL-WARN]", r["stdout"])
        self.assertTrue(r["eo"]["thermal_warnings"]["has_warnings"])
        self.assertEqual(r["eo"]["thermal_warnings"]["delta_warn_tl0_samples"], 1)

    # --- Suite 4: Latched same-run_id [THERMAL-WARN] across all 3 paths ---
    def test_suite4_latched_thermal_warn_turn1_vs_turn2_no_repeat_abnormal_and_timeout(self):
        _, guard, home, prev_latest = self._make_profile("latched_warn_all_paths")

        wm_t0 = {"thermal_warn_seq": 0, "warn_tl12_samples": 0, "warn_tl5_samples": 0, "warn_tl0_samples": 0,
                 "warn_core85_samples": 0, "warn_core88_samples": 0, "warn_sw_samples": 0,
                 "max_tl0_rolling60_s": 0.0, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 0.0}
        wm_t1 = {"thermal_warn_seq": 4, "warn_tl12_samples": 4, "warn_tl5_samples": 2, "warn_tl0_samples": 1,
                 "warn_core85_samples": 2, "warn_core88_samples": 0, "warn_sw_samples": 1,
                 "max_tl0_rolling60_s": 1.11, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 1.095}

        # Path 1a (Turn 1): in-turn excursion (cools before turn end) -> completes, advances latest, emits [THERMAL-WARN]!
        t1 = self._run_turn(
            home=home, guard=guard, profile="latched_warn_all_paths",
            pre_traj=lambda t: (55.0, 35.0, 0, 0, None),
            post_traj=lambda t: (70.0, 20.0, 0, 0, None),
            pre_extra_fn=lambda t: wm_t0,
            post_extra_fn=lambda t: wm_t1,
        )
        self.assertIsNone(t1["error"])
        self.assertTrue(t1["eo"]["advance_allowed"])
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8"))["checkpoint"], str(t1["rd"]))
        self.assertFalse((home / "needs-review.json").exists())
        self.assertIn("[THERMAL-WARN]", t1["stdout"])
        self.assertIn("tl0=+1", t1["stdout"])
        tw1 = t1["eo"]["thermal_warnings"]
        self.assertTrue(tw1["same_run_id"])
        self.assertTrue(tw1["has_warnings"])
        self.assertEqual(tw1["delta_thermal_warn_seq"], 4)
        self.assertEqual(tw1["delta_warn_tl0_samples"], 1)
        self.assertEqual(tw1["delta_warn_sw_samples"], 1)
        self.assertIn("SW_THERMAL_SLOWDOWN_WARN", tw1["warning_codes"])
        self.assertIn("sw=+1", t1["stdout"])
        self.assertEqual(t1["tgg"]["thermal_warnings"], tw1)

        # Path 1b (Turn 2, same run_id, NO new excursion): completes, advances latest, MUST NOT repeat Turn 1 warning!
        t2 = self._run_turn(
            home=home, guard=guard, profile="latched_warn_all_paths",
            pre_traj=lambda t: (60.0, 30.0, 0, 0, None),
            post_traj=lambda t: (68.0, 22.0, 0, 0, None),
            pre_extra_fn=lambda t: wm_t1,
            post_extra_fn=lambda t: wm_t1,
        )
        self.assertIsNone(t2["error"])
        self.assertTrue(t2["eo"]["advance_allowed"])
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8"))["checkpoint"], str(t2["rd"]))
        self.assertNotIn("[THERMAL-WARN]", t2["stdout"])
        self.assertFalse(t2["eo"]["thermal_warnings"]["has_warnings"])
        self.assertEqual(t2["eo"]["thermal_warnings"]["delta_thermal_warn_seq"], 0)
        t2_latest = json.loads((home / "latest.json").read_text(encoding="utf-8"))

        # Path 2 (Abnormal exit / exception with NEW excursion): emits [THERMAL-WARN], STILL blocks latest & writes needs-review!
        wm_t3 = {"thermal_warn_seq": 7, "warn_tl12_samples": 7, "warn_tl5_samples": 4, "warn_tl0_samples": 2,
                 "warn_core85_samples": 5, "warn_core88_samples": 1, "warn_sw_samples": 1,
                 "max_tl0_rolling60_s": 2.2, "max_core88_rolling60_s": 1.1, "max_sw_rolling60_s": 1.095}

        def _abn_run_from(source, out, text, g, **_kw):
            out.mkdir(parents=True, exist_ok=True)
            raise RuntimeError("synthetic abnormal turn failure")

        t3 = self._run_turn(
            home=home, guard=guard, profile="latched_warn_all_paths",
            pre_traj=lambda t: (60.0, 30.0, 0, 0, None),
            post_traj=lambda t: (70.0, 20.0, 0, 0, None),
            pre_extra_fn=lambda t: wm_t1,
            post_extra_fn=lambda t: wm_t3,
            run_from_fn=_abn_run_from,
        )
        self.assertIsInstance(t3["error"], RuntimeError)
        self.assertIn("[THERMAL-WARN]", t3["stdout"])
        self.assertIn("delta_warn_seq=+3", t3["stdout"])
        self.assertIn("core88=+1", t3["stdout"])
        self.assertTrue(t3["eo"]["thermal_warnings"]["has_warnings"])
        self.assertEqual(t3["eo"]["thermal_warnings"]["delta_warn_core88_samples"], 1)
        self.assertFalse(t3["eo"]["advance_allowed"])
        self.assertTrue((home / "needs-review.json").is_file())
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), t2_latest)

        # Path 3a (60.05s post-turn recovery timeout with NEW excursion): emits [THERMAL-WARN], preserves completed, blocks latest!
        _, guard_to, home_to, prev_to = self._make_profile("post_turn_60_05s_timeout_warn")
        wm_to_post = {**wm_t1, "thermal_warn_seq": 12, "warn_tl5_samples": 10, "warn_core85_samples": 8}
        t_late = self._run_turn(
            home=home_to, guard=guard_to, profile="post_turn_60_05s_timeout_warn",
            pre_traj=lambda t: (55.0, 35.0, 0, 0, None),
            post_traj=lambda t: (85.5, 4.0, 0, 0, None) if t < 60.0 else (72.0, 18.0, 0, 0, None),
            pre_extra_fn=lambda t: wm_t1,
            post_extra_fn=lambda t: wm_to_post,
            first_sleep=0.05,
        )
        self.assertIsNotNone(t_late["error"])
        self.assertIn("Post-turn guard gate failed", str(t_late["error"]))
        self.assertIn("[THERMAL-WARN]", t_late["stdout"])
        self.assertIn("delta_warn_seq=+8", t_late["stdout"])
        pt_late = t_late["tgg"]["post_turn"]
        self.assertFalse(pt_late["ok"])
        self.assertIn("thermal_recovery_timeout:recovered_after_deadline", pt_late["thermal"]["reason"])
        self.assertIn("elapsed=60.050s", pt_late["thermal"]["reason"])
        self.assertEqual(pt_late["tri_id"]["server_terminal_state"], "completed")
        self.assertTrue(t_late["eo"]["delivery_complete"])
        self.assertFalse(t_late["eo"]["advance_allowed"])
        self.assertEqual(t_late["eo"]["server_terminal_state"], "completed")
        self.assertTrue(t_late["eo"]["thermal_warnings"]["has_warnings"])
        self.assertTrue((home_to / "needs-review.json").is_file())
        self.assertEqual(json.loads((home_to / "latest.json").read_text(encoding="utf-8")), prev_to)

        # Path 3b (59.6s post-turn recovery with NEW excursion): emits [THERMAL-WARN] AND advances latest!
        _, guard_ok, home_ok, _ = self._make_profile("post_turn_59_6s_recovers_warn")
        t_ok = self._run_turn(
            home=home_ok, guard=guard_ok, profile="post_turn_59_6s_recovers_warn",
            pre_traj=lambda t: (55.0, 35.0, 0, 0, None),
            post_traj=lambda t: (86.0, -1.0, 0, 0, None) if t < 59.5 else (72.0, 18.0, 0, 0, None),
            pre_extra_fn=lambda t: wm_t0,
            post_extra_fn=lambda t: wm_t1,
            first_sleep=0.1,
        )
        self.assertIsNone(t_ok["error"])
        self.assertIn("[THERMAL-WARN]", t_ok["stdout"])
        self.assertTrue(t_ok["tgg"]["post_turn"]["thermal"]["thermal_ready"])
        self.assertAlmostEqual(t_ok["tgg"]["post_turn"]["thermal"]["waited_s"], 59.6, places=2)
        self.assertTrue(t_ok["eo"]["advance_allowed"])
        self.assertEqual(json.loads((home_ok / "latest.json").read_text(encoding="utf-8"))["checkpoint"], str(t_ok["rd"]))
        self.assertFalse((home_ok / "needs-review.json").exists())

    # --- Audit Repro #1a: fresh advancing v3 Guard state -> rejected pre-turn ---
    def test_audit_repro_1a_v3_guard_state_rejected_pre_turn(self):
        _, guard, home, prev_latest = self._make_profile("audit_repro_1a_v3_rejected")
        v3_pol = "core_ge85_15s_ge88_tl_le5_15s_tl_le10_45s_v3"
        r = self._run_turn(
            home=home, guard=guard, profile="audit_repro_1a_v3_rejected",
            pre_traj=lambda t: (55.0, 35.0, 0, 0, None),
            post_traj=lambda t: (55.0, 35.0, 0, 0, None),
            pre_extra_fn=lambda t: {"thermal_policy": v3_pol},
        )
        self.assertEqual(r["run_from_calls"], 0)
        self.assertEqual(r["order"], ["queue", "thermal"])
        self.assertIsNotNone(r["error"])
        self.assertIn("PRE_TURN_GUARD_GATE", str(r["error"]))
        self.assertIn("thermal_policy_mismatch", str(r["error"]))
        self.assertIn(v3_pol, str(r["error"]))
        self.assertEqual(r["new_runs"], [])
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), prev_latest)

    # --- Audit Repro #1b: deleted/missing or mistyped post-turn watermark field blocks advance ---
    def test_audit_repro_1b_missing_or_mistyped_post_watermark_blocks_advance(self):
        cases = (
            ("deleted_field", {"warn_tl0_samples": _DELETE_KEY}, "post:missing_field:warn_tl0_samples"),
            ("deleted_sw_field", {"max_sw_rolling60_s": _DELETE_KEY}, "post:missing_field:max_sw_rolling60_s"),
            ("mistyped_bool", {"warn_tl0_samples": True}, "post:invalid_type:warn_tl0_samples:bool"),
            ("mistyped_str", {"max_tl0_rolling60_s": "bad"}, "post:invalid_type:max_tl0_rolling60_s:str"),
            ("mistyped_sw_str", {"max_sw_rolling60_s": "bad"}, "post:invalid_type:max_sw_rolling60_s:str"),
        )
        for label, post_override, expected_err in cases:
            with self.subTest(case=label):
                _, guard, home, prev_latest = self._make_profile(f"audit_repro_1b_{label}")
                r = self._run_turn(
                    home=home, guard=guard, profile=f"audit_repro_1b_{label}",
                    pre_traj=lambda t: (55.0, 35.0, 0, 0, None),
                    post_traj=lambda t: (65.0, 25.0, 0, 0, None),
                    post_extra_fn=lambda t, ov=post_override: ov,
                )
                self.assertIsNotNone(r["error"])
                self.assertIn("Post-turn guard gate failed", str(r["error"]))
                pt = r["tgg"]["post_turn"]
                self.assertFalse(pt["ok"])
                tw = pt["thermal_warnings"]
                self.assertFalse(tw["comparable"])
                self.assertFalse(tw["evidence_integrity_ok"])
                self.assertIn(expected_err, tw["integrity_errors"])
                self.assertEqual(pt["tri_id"]["server_terminal_state"], "completed")
                self.assertTrue(r["eo"]["delivery_complete"])
                self.assertFalse(r["eo"]["advance_allowed"])
                self.assertEqual(r["eo"]["server_terminal_state"], "completed")
                self.assertTrue((home / "needs-review.json").is_file())
                self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), prev_latest)

    # --- Audit Repro #1c: same-run_id warning counter regresses 7 -> 3 blocks advance ---
    def test_audit_repro_1c_counter_regression_7_to_3_blocks_advance(self):
        _, guard, home, prev_latest = self._make_profile("audit_repro_1c_regress_7_to_3")
        pre_wm = {"thermal_warn_seq": 7, "warn_tl12_samples": 7, "warn_tl5_samples": 4, "warn_tl0_samples": 2,
                  "warn_core85_samples": 3, "warn_core88_samples": 0, "warn_sw_samples": 2,
                  "max_tl0_rolling60_s": 2.1, "max_core88_rolling60_s": 0.0, "max_sw_rolling60_s": 4.5}
        post_wm = {**pre_wm, "thermal_warn_seq": 3, "warn_tl12_samples": 3, "max_sw_rolling60_s": 1.2}
        r = self._run_turn(
            home=home, guard=guard, profile="audit_repro_1c_regress_7_to_3",
            pre_traj=lambda t: (55.0, 35.0, 0, 0, None),
            post_traj=lambda t: (65.0, 25.0, 0, 0, None),
            pre_extra_fn=lambda t: pre_wm,
            post_extra_fn=lambda t: post_wm,
        )
        self.assertIsNotNone(r["error"])
        self.assertIn("Post-turn guard gate failed", str(r["error"]))
        pt = r["tgg"]["post_turn"]
        self.assertFalse(pt["ok"])
        tw = pt["thermal_warnings"]
        self.assertFalse(tw["comparable"])
        self.assertFalse(tw["evidence_integrity_ok"])
        self.assertTrue(any("watermark_regression:thermal_warn_seq:pre=7:post=3" in e for e in tw["integrity_errors"]), tw["integrity_errors"])
        self.assertTrue(any("watermark_regression:max_sw_rolling60_s:pre=4.5:post=1.2" in e for e in tw["integrity_errors"]), tw["integrity_errors"])
        self.assertEqual(pt["tri_id"]["server_terminal_state"], "completed")
        self.assertTrue(r["eo"]["delivery_complete"])
        self.assertFalse(r["eo"]["advance_allowed"])
        self.assertEqual(r["eo"]["server_terminal_state"], "completed")
        self.assertTrue((home / "needs-review.json").is_file())
        self.assertEqual(json.loads((home / "latest.json").read_text(encoding="utf-8")), prev_latest)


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
            self.assertEqual(s["schema_revision"], "v2.8")
            self.assertIn("s09_da049bc", s)
            self.assertIn("new_baseline_s10_plus", s)
            self.assertIn("sub_pools", s["protocol_invariant_behavioral_pool"])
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

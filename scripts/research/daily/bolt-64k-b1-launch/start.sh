#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
L="$SCRIPT_DIR/isolated-launch"

MODE=""
DTYPE_ARG="${UAEA_B1_MAMBA_SSM_DTYPE:-}"
RETENTION_ARG="${UAEA_B1_RETENTION_INTERVAL:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check|--print-args)
      [[ -z "$MODE" ]] || { printf '%s\n' 'Specify at most one of --check or --print-args' >&2; exit 2; }
      MODE="$1"
      shift
      ;;
    --plan-b-fp32)
      DTYPE_ARG="float32"
      shift
      ;;
    --mamba-ssm-cache-dtype)
      [[ $# -ge 2 ]] || { printf '%s\n' '--mamba-ssm-cache-dtype requires a value (bfloat16|float32)' >&2; exit 2; }
      DTYPE_ARG="$2"
      shift 2
      ;;
    --prefix-cache-retention-interval)
      [[ $# -ge 2 ]] || { printf '%s\n' '--prefix-cache-retention-interval requires a non-negative integer' >&2; exit 2; }
      RETENTION_ARG="$2"
      shift 2
      ;;
    -h|--help)
      cat <<'USAGE'
Usage: bash bolt-64k-b1-launch/start.sh [--check | --print-args] [--plan-b-fp32 | --mamba-ssm-cache-dtype bfloat16|float32] [--prefix-cache-retention-interval N]
  Default (Plan A): 8 GiB fixed KV (8589934592), gpu_memory_utilization=0.75, engine_budget=40 GiB,
                    --mamba-ssm-cache-dtype bfloat16, --mamba-cache-mode align, --prefix-cache-retention-interval 2112.
  Optional Plan B (8 GiB KV, float32 / 4160). Run from the UAEA repository root in each terminal.

  Terminal 1 - model service:
    bash scripts/research/daily/bolt-64k-b1-launch/start.sh --plan-b-fp32

  Terminal 2 - Daily Host, after service readiness (use a separate B1 profile):
    export UAEA_LAUNCH_BUNDLE=bolt-64k-b1-launch
    export UAEA_B1_MAMBA_SSM_DTYPE=float32
    bash scripts/research/daily/start_runtime.sh b1_fp32_trial

  With only the bundle selected, the Host expects Plan A and rejects a Plan B service.
  --check           Run read-only Guard preflight check without starting the model.
  --print-args      Print the validated vllm serve argv JSON and exit (read-only, zero GPU).
USAGE
      exit 0
      ;;
    *)
      printf '%s\n' "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

ROOT=$(/usr/bin/python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["linux_root"])' "$L/config.json")
"$ROOT/venv/bin/python" -I -B "$L/validate.py"

/usr/bin/python3 -B - "$L" "$ROOT/venv/bin/vllm" "$MODE" "$DTYPE_ARG" "$RETENTION_ARG" <<'PYCHECK'
import json, sys
from pathlib import Path

launch_dir, vllm_bin, mode, dtype_override, retention_override = (
    Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4].strip(), sys.argv[5].strip()
)
cfg = json.loads((launch_dir / "config.json").read_text(encoding="utf-8"))
BLOCK_SIZES = {"bfloat16": 2112, "float32": 4160}
EXPECTED_KV = 8589934592
EXPECTED_BUDGET = 42949672960
EXPECTED_RESERVE = 34359738368

if cfg.get("fixed_kv_bytes") != EXPECTED_KV:
    raise ValueError(f"Expected Path B1 fixed_kv_bytes={EXPECTED_KV}, got {cfg.get('fixed_kv_bytes')!r}")
if cfg.get("engine_budget_bytes") != EXPECTED_BUDGET:
    raise ValueError(f"Expected Path B1 engine_budget_bytes={EXPECTED_BUDGET}, got {cfg.get('engine_budget_bytes')!r}")
if cfg.get("non_kv_reserve_bytes") != EXPECTED_RESERVE:
    raise ValueError(f"Expected Path B1 non_kv_reserve_bytes={EXPECTED_RESERVE}, got {cfg.get('non_kv_reserve_bytes')!r}")
if cfg.get("non_kv_reserve_bytes") + cfg.get("fixed_kv_bytes") > cfg.get("engine_budget_bytes"):
    raise ValueError("Path B1 non_kv_reserve_bytes + fixed_kv_bytes exceeds engine_budget_bytes")

dtype = dtype_override or cfg.get("mamba_ssm_cache_dtype", "bfloat16")
if dtype not in BLOCK_SIZES:
    raise ValueError(f"Unsupported --mamba-ssm-cache-dtype {dtype!r}; expected bfloat16 or float32")
block_size = BLOCK_SIZES[dtype]

if retention_override != "":
    if not retention_override.isascii() or not retention_override.isdecimal():
        raise ValueError(f"Invalid --prefix-cache-retention-interval {retention_override!r}: must be non-negative integer")
    retention = int(retention_override)
elif dtype_override != "":
    retention = block_size
else:
    retention = int(cfg.get("prefix_cache_retention_interval", block_size))

if retention < 0 or (retention != 0 and retention % block_size != 0):
    raise ValueError(
        f"Invalid prefix_cache_retention_interval={retention} for mamba_ssm_cache_dtype={dtype!r}: "
        f"must be 0 or divisible by scheduler_block_size={block_size}"
    )

args_name = "bolt-serve-args.fp32.json" if dtype == "float32" else "bolt-serve-args.json"
args = list(json.loads((launch_dir / args_name).read_text(encoding="utf-8")))
if retention_override != "":
    args[args.index("--prefix-cache-retention-interval") + 1] = str(retention)

expected = {
    "--host": "127.0.0.1",
    "--port": str(cfg["port"]),
    "--served-model-name": cfg["model"],
    "--max-num-seqs": "1",
    "--max-model-len": str(cfg["context"]),
    "--kv-cache-memory-bytes": str(EXPECTED_KV),
    "--gpu-memory-utilization": "0.75",
    "--max-num-batched-tokens": "256",
    "--dtype": "bfloat16",
    "--mamba-cache-mode": "align",
    "--mamba-ssm-cache-dtype": dtype,
    "--prefix-cache-retention-interval": str(retention),
}
for flag, value in expected.items():
    if args.count(flag) != 1 or args[args.index(flag) + 1] != value:
        raise ValueError(f"Path B1 configuration disagrees with serve arguments for {flag}: expected {value!r}")

if not 1 <= cfg["port"] <= 65535 or not cfg["model"] or not Path(cfg["overlay"]).is_dir():
    raise ValueError("Invalid Path B1 model service configuration")
assert args[args.index("--max-model-len") + 1] == "65536", "Expected 65536 context"
assert "--exclude-tools-when-tool-choice-none" in args, "Missing --exclude-tools-when-tool-choice-none"
assert "--enforce-eager" not in args, "Path B1 64K CG launch must not pass --enforce-eager"
assert "--compilation-config" in args, "Missing --compilation-config"
assert json.loads(args[args.index("--compilation-config") + 1]) == {
    "mode": 0, "cudagraph_mode": "FULL_DECODE_ONLY", "cudagraph_capture_sizes": [1]
}, "Unexpected --compilation-config"
assert "--enable-prefix-caching" in args and "--no-enable-prefix-caching" not in args, "Expected --enable-prefix-caching"

model = Path(args[0])
index = json.loads((model / "model.safetensors.index.json").read_text(encoding="utf-8"))
shards = set(index["weight_map"].values())
assert len(shards) == 90 and all((model / f).is_file() and (model / f).stat().st_size > 0 for f in shards)
if mode == "--print-args":
    print(json.dumps([vllm_bin, "serve", *args], ensure_ascii=False))
PYCHECK

if [[ "$MODE" == "--print-args" ]]; then
  exit 0
fi

if [[ -n "$DTYPE_ARG" ]]; then
  export UAEA_B1_MAMBA_SSM_DTYPE="$DTYPE_ARG"
fi
if [[ -n "$RETENTION_ARG" ]]; then
  export UAEA_B1_RETENTION_INTERVAL="$RETENTION_ARG"
fi
export WSLENV="${WSLENV:+$WSLENV:}UAEA_B1_MAMBA_SSM_DTYPE:UAEA_B1_RETENTION_INTERVAL"

PS_WIN=$(/usr/bin/python3 -B -c 'import json,sys;print(json.load(open(sys.argv[1]))["powershell_windows"])' "$L/config.json")
PS_BIN=$(wslpath -u "$PS_WIN")
[[ -f "$PS_BIN" ]] || { printf '%s\n' 'Verified PowerShell executable missing' >&2; exit 1; }
SCRIPT_WIN=$(wslpath -w "$L/guard.ps1")
LAUNCH_WIN=$(wslpath -w "$L")
CMD=$(/usr/bin/python3 -B - "$SCRIPT_WIN" "$LAUNCH_WIN" "$MODE" <<'PYCODE'
import sys
quote = lambda s: chr(39) + s.replace(chr(39), chr(39) * 2) + chr(39)
assert sys.argv[3] in ("", "--check")
suffix = " -Check" if sys.argv[3] == "--check" else ""
print("& ([scriptblock]::Create([IO.File]::ReadAllText(" + quote(sys.argv[1]) + "))) -LaunchRoot " + quote(sys.argv[2]) + suffix)
PYCODE
)
exec "$PS_BIN" -NoLogo -NoProfile -NonInteractive -Command "$CMD"

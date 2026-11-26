#!/usr/bin/env bash
set -euo pipefail
LAUNCH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
setting() { /usr/bin/python3 -B -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$LAUNCH_DIR/config.json" "$1"; }
ROOT=$(setting linux_root)
OUT="$1"
CASE="$2"
export PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1
if [[ "$CASE" != service ]]; then
  exec /usr/bin/python3 -u -B "$LAUNCH_DIR/service.py" "$OUT" "$CASE"
fi
source "$ROOT/env.sh"
source "$ROOT/toolchains/cuda13-jit-env.sh"
export MAX_JOBS=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
export VLLM_WSL2_ENABLE_PIN_MEMORY=1 VLLM_USE_FLASHINFER_SAMPLER=0
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export B12X_AUTOTUNE=0 FLASHINFER_NVCC_THREADS=1 NVCC_THREADS=1
export UAEA_N1X_HOST_METRICS="$OUT/host-metrics.json"
UAEA_N1X_ENGINE_BUDGET_BYTES=$(setting engine_budget_bytes)
export UAEA_N1X_ENGINE_BUDGET_BYTES
UAEA_N1X_NON_KV_RESERVE_BYTES=$(setting non_kv_reserve_bytes)
export UAEA_N1X_NON_KV_RESERVE_BYTES
export UAEA_N1X_BUDGET_RECORD="$OUT/budget-decisions.jsonl"
export VLLM_ENABLE_STARTUP_PLAN=0
PYTHONPATH=$(setting overlay)
export PYTHONPATH
export PYTHONDONTWRITEBYTECODE=1
exec "$ROOT/venv/bin/python" -I -u -B "$LAUNCH_DIR/service.py" "$OUT" "$CASE"

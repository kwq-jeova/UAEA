#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
L="$SCRIPT_DIR/isolated-launch"

case "${1:-}" in
  ""|--check|--print-args) ;;
  -h|--help)
    cat <<'USAGE'
Usage: bash bolt-64k-launch/start.sh [--check | --print-args]
  (no args)     Start protected 64K Bolt vLLM service on the configured loopback port via Guard
                (includes --exclude-tools-when-tool-choice-none; Ctrl+C stops cleanly)
  --check       Run read-only Guard preflight check without starting the model
  --print-args  Print the validated vllm serve argv JSON and exit (read-only)
USAGE
    exit 0
    ;;
  *)
    printf '%s\n' 'Usage: start.sh [--check | --print-args]' >&2
    exit 2
    ;;
esac
[[ $# -le 1 ]] || { printf '%s\n' 'Too many arguments' >&2; exit 2; }

ROOT=$(/usr/bin/python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["linux_root"])' "$L/config.json")
"$ROOT/venv/bin/python" -I -B "$ROOT/launch/validate.py"
/usr/bin/python3 -B - "$L/bolt-serve-args.json" "$ROOT/venv/bin/vllm" "${1:-}" <<'PYCHECK'
import json, sys
from pathlib import Path

args_path, vllm_bin, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
args = json.loads(args_path.read_text(encoding="utf-8"))
cfg = json.loads(args_path.with_name("config.json").read_text(encoding="utf-8"))
expected = {"--host": "127.0.0.1", "--port": str(cfg["port"]), "--served-model-name": cfg["model"],
            "--max-num-seqs": "1", "--max-model-len": str(cfg["context"]), "--kv-cache-memory-bytes": str(cfg["fixed_kv_bytes"])}
for flag, value in expected.items():
    if args.count(flag) != 1 or args[args.index(flag)+1] != value:
        raise ValueError("Guard configuration disagrees with serve arguments: " + flag)
if not 1 <= cfg["port"] <= 65535 or not cfg["model"] or not Path(cfg["overlay"]).is_dir():
    raise ValueError("Invalid model service configuration")
assert args[args.index("--max-model-len") + 1] == "65536", "Expected 65536 context"
assert args[args.index("--kv-cache-memory-bytes") + 1] == "1073741824", "Expected 1 GiB fixed KV"
assert "--exclude-tools-when-tool-choice-none" in args, "Missing --exclude-tools-when-tool-choice-none"
assert "--enforce-eager" not in args, "Official 64K CG launch must not pass --enforce-eager"
assert "--compilation-config" in args, "Missing --compilation-config for 64K CG launch"
assert json.loads(args[args.index("--compilation-config") + 1]) == {"mode": 0, "cudagraph_mode": "FULL_DECODE_ONLY", "cudagraph_capture_sizes": [1]}, "Unexpected --compilation-config"
assert "--enable-prefix-caching" in args and "--no-enable-prefix-caching" not in args, "Expected --enable-prefix-caching"
assert "--mamba-cache-mode" in args and args[args.index("--mamba-cache-mode") + 1] == "align", "Expected --mamba-cache-mode align"
assert "--prefix-cache-retention-interval" in args and args[args.index("--prefix-cache-retention-interval") + 1] == "2112", "Expected --prefix-cache-retention-interval 2112"
model = Path(args[0])
index = json.loads((model / "model.safetensors.index.json").read_text(encoding="utf-8"))
shards = set(index["weight_map"].values())
assert len(shards) == 90 and all((model / f).is_file() and (model / f).stat().st_size > 0 for f in shards)
if mode == "--print-args":
    print(json.dumps([vllm_bin, "serve", *args], ensure_ascii=False))
PYCHECK

if [[ "${1:-}" == "--print-args" ]]; then
  exit 0
fi

PS_WIN=$(/usr/bin/python3 -B -c 'import json,sys;print(json.load(open(sys.argv[1]))["powershell_windows"])' "$L/config.json")
PS_BIN=$(wslpath -u "$PS_WIN")
[[ -f "$PS_BIN" ]] || { printf '%s\n' 'Verified PowerShell executable missing' >&2; exit 1; }
SCRIPT_WIN=$(wslpath -w "$L/guard.ps1")
LAUNCH_WIN=$(wslpath -w "$L")
CMD=$(/usr/bin/python3 -B - "$SCRIPT_WIN" "$LAUNCH_WIN" "${1:-}" <<'PYCODE'
import sys
quote = lambda s: chr(39) + s.replace(chr(39), chr(39) * 2) + chr(39)
assert sys.argv[3] in ("", "--check")
suffix = " -Check" if sys.argv[3] == "--check" else ""
print("& ([scriptblock]::Create([IO.File]::ReadAllText(" + quote(sys.argv[1]) + "))) -LaunchRoot " + quote(sys.argv[2]) + suffix)
PYCODE
)
exec "$PS_BIN" -NoLogo -NoProfile -NonInteractive -Command "$CMD"

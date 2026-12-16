#!/usr/bin/env bash
set -euo pipefail
umask 077
pkg="$(cd "$(dirname "$0")" && pwd -P)"
mode="${1:-cpu}"
case "$mode" in
    cpu|all|audit) ;;
    *) echo "Usage: bash RUN_ALL_5090D.sh cpu | all | audit EXISTING_BATCH" >&2; exit 2 ;;
esac
export PYTHONDONTWRITEBYTECODE=1
unset PYTHONOPTIMIZE
(cd "$pkg"; sha256sum -c SUITE.sha256)
if [[ "$mode" != cpu ]]; then
    [[ "$pkg" == "$(pwd -P)/scripts/research/sky_transfer" ]]
    test -z "$(git status --porcelain -uall)"
    git rev-parse HEAD
    PYTHONPATH="$pkg" python3 -B -c 'from rtx import check_baseline; from experiment import HEAD; check_baseline(HEAD)'
fi
if [[ "$mode" == audit ]]; then
    test "$#" = 2
    python3 -B "$pkg/suite/live.py" --audit "$2/live"
    exit
fi
test "$#" -le 1
base="$HOME/sky-results"
mkdir -p "$base"
out="$(mktemp -d "$base/series-XXXXXXXX")"
echo "Batch: $out"
exec > >(tee "$out/controller.log") 2>&1
export TMPDIR="$out"
python3 --version
if [[ "$mode" == all ]]; then git rev-parse HEAD > "$out/commit.txt"; fi
bash "$pkg/verification_cost/expiry/verify.sh"
bash "$pkg/verification_cost/reopening/verify.sh"
(
    cd "$pkg/verification_cost/peers"
    sha256sum -c SHA256SUMS
    sha256sum -c frozen.sha256
    python3 -B -m unittest discover -v
    python3 -B experiment_peers.py "$out/peers"
    cmp results.json "$out/peers/results.json"
    sha256sum -c echo.sha256
    python3 -B echo.py "$out/echo"
    cmp echo-results.json "$out/echo/echo-results.json"
)
(
    cd "$pkg/suite"
    python3 -B -m unittest discover -v
    cd "$out"
    python3 -B "$pkg/suite/bench.py"
    python3 -B "$pkg/suite/selective.py" > selective.json
    cmp "$pkg/suite/selective.json" selective.json
)
echo 'All CPU stages completed'
if [[ "$mode" == all ]]; then
    unset TMPDIR
    python3 -B "$pkg/suite/live.py" --run "$out/live"
    python3 -B "$pkg/suite/live.py" --audit "$out/live"
    python3 -B "$pkg/forecast.py" "$out/live/gpt-oss.json"
    (cd "$out/live"; sha256sum comparison.md gpt-oss.json extra.json > delivery.sha256; cat delivery.sha256)
    git status --short --branch
fi
echo "Finished $mode: $out"

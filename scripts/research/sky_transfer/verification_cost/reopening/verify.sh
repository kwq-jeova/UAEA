#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
sha256sum -c SHA256SUMS
sha256sum -c frozen.sha256
sha256sum -c control.sha256
python3 -B -m unittest discover -v
out=$(mktemp -d)
echo "$out"
python3 -B replay_loop.py "$out/main"
cmp results.json "$out/main/results.json"
python3 -B crosscheck.py "$out/control"
cmp control.json "$out/control/control.json"
python3 -B view.py "$out/main"
echo "CPU reopening PASS: $out/main/reopening.html"

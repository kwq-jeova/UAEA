#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
out=$(mktemp -d)
echo "$out"
(cd ../.. && sha256sum -c SHA256SUMS && python3 -B -m unittest discover)
(cd .. && sha256sum -c SHA256SUMS && python3 -B -m unittest discover &&
 python3 -B run.py "$out/main" && cmp main-results.json "$out/main/summary.json" &&
 python3 -B scarcity.py "$out/scarce" && cmp scarce-results.json "$out/scarce/summary.json")
sha256sum -c SHA256SUMS
sha256sum -c frozen.sha256
sha256sum -c followup.sha256
python3 -B -m unittest discover -v
python3 -B replay.py "$out/expiry"
cmp results.json "$out/expiry/results.json"
python3 -B followup.py "$out/mixed"
cmp followup.json "$out/mixed/followup.json"
echo "CPU reproducibility PASS: $out"

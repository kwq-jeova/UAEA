"""Read-only Path B1 (8 GiB KV) launch, overlay, and hash validator. Zero GPU allocation."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

LAUNCH_DIR = Path(__file__).resolve().parent
BUNDLE_DIR = LAUNCH_DIR.parent
EXPECTED_PIN_SCHEMA = "uaea.n1x.bolt_b1_pins.v2"
EXPECTED_KV_BYTES = 8589934592
EXPECTED_BUDGET_BYTES = 42949672960
EXPECTED_RESERVE_BYTES = 34359738368
EXPECTED_CG_CC = {"mode": 0, "cudagraph_mode": "FULL_DECODE_ONLY", "cudagraph_capture_sizes": [1]}
REQUIRED_BUNDLE_FILES = frozenset({
    "start.sh",
    "isolated-launch/config.json",
    "isolated-launch/bolt-serve-args.json",
    "isolated-launch/bolt-serve-args.fp32.json",
    "isolated-launch/run-service.sh",
    "isolated-launch/service.py",
    "isolated-launch/guard.ps1",
    "isolated-launch/guard_ctl.py",
    "isolated-launch/nvml_metrics.py",
    "isolated-launch/readonly-dxgi.cs",
    "isolated-launch/startup-warmup-payload.json",
    "isolated-launch/validate.py",
})


def _resolve_bundle_relative(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise RuntimeError(f"Invalid empty bundle_files path entry: {rel_path!r}")
    p = Path(rel_path)
    if p.is_absolute():
        raise RuntimeError(f"bundle_files entry MUST be relative to BUNDLE_DIR, got absolute path: {rel_path!r}")
    if ".." in p.parts:
        raise RuntimeError(f"bundle_files entry must not contain parent traversal: {rel_path!r}")
    resolved = (BUNDLE_DIR / p).resolve()
    try:
        resolved.relative_to(BUNDLE_DIR.resolve())
    except ValueError as exc:
        raise RuntimeError(f"bundle_files entry escapes BUNDLE_DIR: {rel_path!r}") from exc
    return resolved


def main() -> int:
    sha_path = LAUNCH_DIR / "SHA256.json"
    pins = json.loads(sha_path.read_text(encoding="utf-8"))
    if not isinstance(pins, dict) or pins.get("schema") != EXPECTED_PIN_SCHEMA:
        raise RuntimeError(f"Path B1 SHA256.json schema mismatch; expected {EXPECTED_PIN_SCHEMA!r}")

    bundle_pins = pins.get("bundle_files")
    external_pins = pins.get("external_files")
    if not isinstance(bundle_pins, dict) or not bundle_pins:
        raise RuntimeError("Path B1 SHA256.json missing non-empty bundle_files map")
    if not isinstance(external_pins, dict) or not external_pins:
        raise RuntimeError("Path B1 SHA256.json missing non-empty external_files map")

    missing_required = sorted(REQUIRED_BUNDLE_FILES - set(bundle_pins.keys()))
    if missing_required:
        raise RuntimeError(f"Path B1 SHA256.json missing required bundle_files entries: {missing_required}")

    for rel_path, expected in bundle_pins.items():
        target = _resolve_bundle_relative(rel_path)
        if not target.is_file():
            raise RuntimeError(f"Pinned Path B1 bundle file missing: {rel_path} ({target})")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise RuntimeError(f"Pinned Path B1 bundle file changed: {rel_path} ({target})")

    bundle_root_resolved = BUNDLE_DIR.resolve()
    for raw_path, expected in external_pins.items():
        p = Path(raw_path)
        if not p.is_absolute():
            raise RuntimeError(f"external_files entry must be an absolute path: {raw_path!r}")
        resolved = p.resolve()
        try:
            resolved.relative_to(bundle_root_resolved)
            raise RuntimeError(f"external_files entry must not point inside BUNDLE_DIR: {raw_path!r}")
        except ValueError:
            pass
        if not resolved.is_file():
            raise RuntimeError(f"Pinned Path B1 external file missing: {raw_path}")
        actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if actual != expected:
            raise RuntimeError(f"Pinned Path B1 external file changed: {raw_path}")

    cfg = json.loads((LAUNCH_DIR / "config.json").read_text(encoding="utf-8"))
    linux_root = Path(cfg["linux_root"])
    # Verify untouched frozen base dependencies / model / 1 GiB launch pins too
    subprocess.check_call(
        [str(linux_root / "venv/bin/python"), "-I", "-B", str(linux_root / "launch/validate.py")],
        stdout=subprocess.DEVNULL,
    )

    assert cfg["default_service_lifecycle"] == "manual"
    assert cfg["context"] == 65536
    assert cfg["fixed_kv_bytes"] == EXPECTED_KV_BYTES
    assert cfg["engine_budget_bytes"] == EXPECTED_BUDGET_BYTES
    assert cfg["non_kv_reserve_bytes"] == EXPECTED_RESERVE_BYTES
    assert cfg["non_kv_reserve_bytes"] + cfg["fixed_kv_bytes"] <= cfg["engine_budget_bytes"]
    assert cfg["mamba_ssm_cache_dtype"] == "bfloat16"
    assert cfg["prefix_cache_retention_interval"] == 2112

    overlay_dir = Path(cfg["overlay"])
    b1_policy_path = overlay_dir / "vllm/utils/n1x_memory_policy.py"
    assert b1_policy_path.is_file(), f"Missing B1 overlay policy: {b1_policy_path}"
    assert str(b1_policy_path) in external_pins, "B1 overlay n1x_memory_policy.py must be pinned in external_files"

    spec = importlib.util.spec_from_file_location("_b1_n1x_policy_validate", b1_policy_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)
    assert getattr(mod, "MAX_FIXED_KV_BYTES", None) == EXPECTED_KV_BYTES
    assert getattr(mod, "MIN_NON_KV_RESERVE_BYTES", None) == EXPECTED_RESERVE_BYTES

    for fname, exp_dtype, exp_ret in (
        ("bolt-serve-args.json", "bfloat16", "2112"),
        ("bolt-serve-args.fp32.json", "float32", "4160"),
    ):
        args = json.loads((LAUNCH_DIR / fname).read_text(encoding="utf-8"))
        expected_flags = {
            "--served-model-name": cfg["model"],
            "--port": str(cfg["port"]),
            "--max-model-len": "65536",
            "--max-num-seqs": "1",
            "--max-num-batched-tokens": "256",
            "--dtype": "bfloat16",
            "--gpu-memory-utilization": "0.75",
            "--kv-cache-memory-bytes": str(EXPECTED_KV_BYTES),
            "--mamba-cache-mode": "align",
            "--mamba-ssm-cache-dtype": exp_dtype,
            "--prefix-cache-retention-interval": exp_ret,
            "--linear-backend": "b12x",
            "--moe-backend": "b12x",
            "--attention-backend": "FLASHINFER",
            "--mamba-backend": "flashinfer",
            "--tool-call-parser": "qwen3_coder",
            "--reasoning-parser": "ultra_v3",
        }
        for flag, val in expected_flags.items():
            if args.count(flag) != 1 or args[args.index(flag) + 1] != val:
                raise RuntimeError(f"Path B1 {fname} flag mismatch for {flag}: expected {val!r}")
        assert "--enforce-eager" not in args
        assert "--enable-prefix-caching" in args and "--no-enable-prefix-caching" not in args
        assert "--exclude-tools-when-tool-choice-none" in args
        assert json.loads(args[args.index("--compilation-config") + 1]) == EXPECTED_CG_CC
        model = Path(args[0])
        index = json.loads((model / "model.safetensors.index.json").read_text(encoding="utf-8"))
        shards = set(index["weight_map"].values())
        assert len(shards) == 90 and all((model / f).is_file() and (model / f).stat().st_size > 0 for f in shards)

    print("Path B1 (8 GiB KV) configuration/hash/overlay CHECK PASS; no GPU allocation or model load")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

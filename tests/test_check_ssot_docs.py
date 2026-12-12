from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DIR = REPO_ROOT / "scripts" / "research"
if str(RESEARCH_DIR) not in sys.path:
    sys.path.insert(0, str(RESEARCH_DIR))

import check_ssot_docs as ssot


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_minimal_fixture(base: Path, *, include_workspace: bool = True, include_daily_local: bool = True) -> tuple[Path, Path | None]:
    ws = base / "ws"
    repo = ws / "UAEA"
    bin_path = ws / "tools" / "codex" / "rust-v0.177.0" / "codex"
    bin_bytes = b"fake-codex-v0.177.0"
    bin_sha = hashlib.sha256(bin_bytes).hexdigest()
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_bytes(bin_bytes)

    ratings = "Gate 2 = FAIL, M3: PARTIAL, M4: UNKNOWN, M5: UNKNOWN, Memory: Research Reserved"
    _write(repo / "README.md", f"# UAEA\n\n{ratings}\n\n[Docs](docs/README.md)\n")
    _write(repo / "docs/README.md", f"# Docs\n\n{ratings}\n\n[Current](current/README.md)\n")
    _write(repo / "docs/current/README.md", f"# Current\n\n{ratings}\n")
    _write(repo / "docs/research/README.md", f"# Research\n\n{ratings}\n")
    _write(
        repo / "scripts/research/daily/README.md",
        f"# N1X Daily\n\nHarness `0.177.0` with Path B1 `8 GiB KV`.\n\n{ratings}\n",
    )

    manifest = {
        "schema": "uaea.codex_harness_versions.v1",
        "provider": "OpenAI Codex",
        "upstream": "https://github.com/openai/codex",
        "active_version": "rust-v0.163.0",
        "baseline_version": "rust-v0.154.0",
        "n1x_daily_active_version": "rust-v0.177.0",
        "n1x_daily_frozen_previous_version": "rust-v0.170.0",
        "versions": {
            "rust-v0.154.0": {"binary": "/unused/154", "build_target": "x86_64-unknown-linux-gnu"},
            "rust-v0.163.0": {"binary": "/unused/163", "build_target": "x86_64-unknown-linux-gnu"},
        },
        "n1x_daily_releases": {
            "rust-v0.170.0": {
                "status": "frozen_prior_n1x_daily",
                "binary": str(ws / "tools/codex/rust-v0.170.0/codex"),
                "binary_bytes": 10,
                "build_target": "aarch64-unknown-linux-musl",
                "binary_sha256": "a" * 64,
            },
            "rust-v0.177.0": {
                "status": "active_n1x_daily",
                "binary": str(bin_path),
                "binary_bytes": len(bin_bytes),
                "build_target": "aarch64-unknown-linux-musl",
                "binary_sha256": bin_sha,
            },
        },
    }
    _write(repo / "harness/versions.json", json.dumps(manifest, indent=2) + "\n")

    if include_daily_local:
        _write(
            repo / "scripts/research/daily/daily.local.json",
            json.dumps({"harness": str(bin_path)}, indent=2) + "\n",
        )

    if include_workspace:
        (ws / "existing_dir").mkdir(parents=True, exist_ok=True)
        _write(ws / "README.md", "# WS\n\nSee `/home/wqkan_wsl/uaea-n1x/existing_dir` and [Archive](archive/README.md).\n")
        _write(ws / "archive/README.md", "# Archive\n\n[Home](../UAEA/README.md)\n")
        _write(ws / "nemotron-bolt/README.md", "# Bolt\n\nPath B1 8 GiB KV.\n")
        return repo, ws
    return repo, None


class CheckSsotDocsTests(unittest.TestCase):
    def test_live_repository_passes_under_3_seconds(self) -> None:
        result = ssot.run_checks(repo_root=REPO_ROOT)
        self.assertTrue(result["ok"], msg=f"Unexpected SSOT errors: {result['errors']}")
        self.assertLess(result["elapsed_s"], 3.0)
        self.assertGreaterEqual(result["path_stats"]["docs_checked"], 5)

    def test_portable_mode_without_workspace_or_daily_local_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _build_minimal_fixture(
                Path(tmp), include_workspace=False, include_daily_local=False
            )
            result = ssot.run_checks(repo_root=repo, workspace_root=None, auto_detect_workspace=False)
            self.assertTrue(result["ok"], msg=result["errors"])
            self.assertFalse(result["manifest_info"]["daily_local_checked"])
            self.assertEqual(result["path_stats"]["abs_paths_checked"], 0)

    def test_detects_missing_absolute_n1x_path_with_file_and_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, ws = _build_minimal_fixture(Path(tmp))
            assert ws is not None
            _write(
                ws / "README.md",
                "# WS\n\nDead ref: `/home/wqkan_wsl/uaea-n1x/no_such_legacy_dir/`\n",
            )
            result = ssot.run_checks(repo_root=repo, workspace_root=ws)
            self.assertFalse(result["ok"])
            self.assertTrue(
                any("README.md:L3: missing absolute path /home/wqkan_wsl/uaea-n1x/no_such_legacy_dir/" in e for e in result["errors"]),
                msg=result["errors"],
            )

    def test_detects_broken_relative_markdown_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, ws = _build_minimal_fixture(Path(tmp))
            _write(
                repo / "docs/README.md",
                "# Docs\n\nGate 2 = FAIL, M3: PARTIAL, M4: UNKNOWN, M5: UNKNOWN, Memory: Research Reserved\n"
                "[Broken](current/does-not-exist.md)\n",
            )
            result = ssot.run_checks(repo_root=repo, workspace_root=ws)
            self.assertFalse(result["ok"])
            self.assertTrue(
                any("UAEA/docs/README.md:L4: broken relative markdown link (current/does-not-exist.md)" in e for e in result["errors"]),
                msg=result["errors"],
            )

    def test_detects_stale_daily_readme_intro_contradiction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, ws = _build_minimal_fixture(Path(tmp))
            _write(
                repo / "scripts/research/daily/README.md",
                "# N1X Daily\n\n原机上的 Harness 0.170 二进制仍是运行依赖。实时模型使用 64K Context、1 GiB KV 和单并发。\n"
                "Gate 2 = FAIL, M3: PARTIAL, M4: UNKNOWN, M5: UNKNOWN, Memory: Research Reserved\n",
            )
            result = ssot.run_checks(repo_root=repo, workspace_root=ws)
            self.assertFalse(result["ok"])
            self.assertTrue(any("Harness 0.170" in e for e in result["errors"]), msg=result["errors"])
            self.assertTrue(any("1 GiB KV" in e for e in result["errors"]), msg=result["errors"])

    def test_detects_missing_honest_rating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, ws = _build_minimal_fixture(Path(tmp))
            _write(repo / "docs/research/README.md", "# Research\n\nGate 2 = FAIL, M3: PARTIAL, M4: UNKNOWN\n")
            result = ssot.run_checks(repo_root=repo, workspace_root=ws)
            self.assertFalse(result["ok"])
            self.assertTrue(any("M5: UNKNOWN" in e for e in result["errors"]), msg=result["errors"])
            self.assertTrue(any("Research Reserved" in e for e in result["errors"]), msg=result["errors"])

    def test_detects_versions_manifest_daily_local_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, ws = _build_minimal_fixture(Path(tmp))
            _write(
                repo / "scripts/research/daily/daily.local.json",
                json.dumps({"harness": "/wrong/path/codex"}, indent=2) + "\n",
            )
            result = ssot.run_checks(repo_root=repo, workspace_root=ws)
            self.assertFalse(result["ok"])
            self.assertTrue(any("active binary mismatch" in e for e in result["errors"]), msg=result["errors"])


if __name__ == "__main__":
    unittest.main()

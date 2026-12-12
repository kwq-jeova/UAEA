#!/usr/bin/env python3
"""Read-only SSOT documentation, path architecture, and Harness manifest freshness checker.

Stdlib-only, zero GPU/network calls, zero file writes. Intended to complete in < 3s.
Gracefully portable when run outside the N1X host (skips host-only path existence checks
and local daily.local.json checks when those host roots are absent, while still checking
all repo-internal links, doc coherence, honest research ratings, and versions.json schema).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

N1X_HOST_PREFIX = "/home/wqkan_wsl/uaea-n1x"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ABS_N1X_PATH_RE = re.compile(r"/home/wqkan_wsl/uaea-n1x/[^\s`\"'\)\],，。；、》>]+")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\s]+)\)")
_PLACEHOLDER_CHARS = ("<", ">", "*", "{", "}")

REPO_ACTIVE_DOCS: tuple[str, ...] = (
    "README.md",
    "docs/README.md",
    "docs/current/README.md",
    "docs/research/README.md",
    "scripts/research/daily/README.md",
)

WORKSPACE_ACTIVE_DOCS: tuple[str, ...] = (
    "README.md",
    "archive/README.md",
    "nemotron-bolt/README.md",
)

HONEST_RATING_DOCS: tuple[tuple[str, bool], ...] = (
    # (relative path in UAEA, require_memory_reserved)
    ("README.md", True),
    ("docs/README.md", True),
    ("docs/current/README.md", True),
    ("docs/research/README.md", True),
    ("scripts/research/daily/README.md", True),
)


def _strip_code_fences(lines: list[str]) -> list[tuple[int, str]]:
    """Return (1-based line_no, line_text) pairs outside fenced ``` code blocks."""
    out: list[tuple[int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append((idx, line))
    return out


def _clean_abs_path(raw: str) -> str:
    return raw.rstrip(".,;:)")


def check_active_doc_paths(
    repo_root: Path,
    workspace_root: Path | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Verify active absolute N1X paths and relative markdown links exist on disk."""
    errors: list[str] = []
    stats = {"docs_checked": 0, "abs_paths_checked": 0, "rel_links_checked": 0}

    targets: list[tuple[str, Path]] = []
    for rel in REPO_ACTIVE_DOCS:
        p = repo_root / rel
        if not p.is_file():
            errors.append(f"UAEA/{rel}: missing required active doc")
        else:
            targets.append((f"UAEA/{rel}", p))

    host_present = workspace_root is not None and workspace_root.is_dir()
    if host_present:
        assert workspace_root is not None
        for rel in WORKSPACE_ACTIVE_DOCS:
            p = workspace_root / rel
            if not p.is_file():
                errors.append(f"{rel}: missing required workspace active doc under {workspace_root}")
            else:
                targets.append((rel, p))

    for label, doc_path in targets:
        stats["docs_checked"] += 1
        lines = doc_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line_no, line in _strip_code_fences(lines):
            # 1. Check /home/wqkan_wsl/uaea-n1x/... absolute paths when host workspace is present
            if host_present:
                assert workspace_root is not None
                for match in _ABS_N1X_PATH_RE.finditer(line):
                    raw = _clean_abs_path(match.group(0))
                    if any(ch in raw for ch in _PLACEHOLDER_CHARS):
                        continue
                    rel_from_n1x = raw[len(N1X_HOST_PREFIX) + 1 :]
                    if not rel_from_n1x:
                        continue
                    stats["abs_paths_checked"] += 1
                    candidate = workspace_root / rel_from_n1x
                    if not candidate.exists():
                        errors.append(f"{label}:L{line_no}: missing absolute path {raw}")

            # 2. Check relative markdown links
            for match in _MD_LINK_RE.finditer(line):
                href = match.group(1).strip()
                if not href or href.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                target_part = href.split("#", 1)[0]
                if not target_part or any(ch in target_part for ch in _PLACEHOLDER_CHARS):
                    continue
                if target_part.startswith("/"):
                    continue
                stats["rel_links_checked"] += 1
                resolved = (doc_path.parent / target_part).resolve()
                if not resolved.exists():
                    errors.append(f"{label}:L{line_no}: broken relative markdown link ({href})")

    return errors, stats


def check_doc_coherence(repo_root: Path) -> list[str]:
    """Verify active docs have no contradictory stale intros and preserve honest ratings."""
    errors: list[str] = []

    daily_readme = repo_root / "scripts/research/daily/README.md"
    if daily_readme.is_file():
        dlines = daily_readme.read_text(encoding="utf-8", errors="replace").splitlines()
        intro = "\n".join(dlines[:10])
        if re.search(r"Harness\s+0\.170\s*二进制", intro):
            errors.append(
                "UAEA/scripts/research/daily/README.md:L1-L10: stale intro claims 'Harness 0.170 二进制' "
                "(contradicts active codex-cli 0.177.0 baseline)"
            )
        if re.search(r"实时模型使用\s*64K\s*Context、\s*1\s*GiB\s*KV", intro):
            errors.append(
                "UAEA/scripts/research/daily/README.md:L1-L10: stale intro claims '64K Context、1 GiB KV' "
                "(contradicts active Path B1 8 GiB KV baseline)"
            )
        if "0.177.0" not in intro:
            errors.append(
                "UAEA/scripts/research/daily/README.md:L1-L10: intro missing active Harness version '0.177.0'"
            )
        if "8 GiB" not in intro:
            errors.append(
                "UAEA/scripts/research/daily/README.md:L1-L10: intro missing active '8 GiB' Path B1 KV baseline"
            )
    else:
        errors.append("UAEA/scripts/research/daily/README.md: missing file")

    # Honest research ratings checks across active SSOT docs
    for rel, need_mem in HONEST_RATING_DOCS:
        p = repo_root / rel
        if not p.is_file():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        has_gate2_fail = bool(
            re.search(r"Gate\s*2`?\s*(?:=|[:：]|[^\n]{0,30})\s*`?FAIL", txt)
            or re.search(r"\|\s*`?Gate\s*2[^\n]*\|\s*`?FAIL`?\s*\|", txt)
        )
        has_m3_partial = bool(
            re.search(r"M3`?\s*[:：]?\s*`?PARTIAL", txt)
            or re.search(r"\|\s*`?M3`?\s*\|\s*`?PARTIAL`?\s*\|", txt)
        )
        has_m4_unknown = bool(
            re.search(r"M4`?\s*[:：]?\s*`?UNKNOWN", txt)
            or re.search(r"\|\s*`?M4`?\s*\|\s*`?UNKNOWN`?\s*\|", txt)
        )
        has_m5_unknown = bool(
            re.search(r"M5`?\s*[:：]?\s*`?UNKNOWN", txt)
            or re.search(r"\|\s*`?M5`?\s*\|\s*`?UNKNOWN`?\s*\|", txt)
        )
        if not has_gate2_fail:
            errors.append(f"UAEA/{rel}: missing honest rating 'Gate 2 = FAIL'")
        if not has_m3_partial:
            errors.append(f"UAEA/{rel}: missing honest rating 'M3: PARTIAL'")
        if not has_m4_unknown:
            errors.append(f"UAEA/{rel}: missing honest rating 'M4: UNKNOWN'")
        if not has_m5_unknown:
            errors.append(f"UAEA/{rel}: missing honest rating 'M5: UNKNOWN'")
        if need_mem and "Research Reserved" not in txt:
            errors.append(f"UAEA/{rel}: missing honest rating 'Memory: Research Reserved'")

    return errors


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_versions_manifest(
    repo_root: Path,
    *,
    verify_binary_sha256: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Validate harness/versions.json schema and coherence with daily.local.json when present."""
    errors: list[str] = []
    info: dict[str, Any] = {
        "daily_local_checked": False,
        "binary_size_checked": False,
        "binary_sha256_checked": False,
    }
    vj_path = repo_root / "harness/versions.json"
    if not vj_path.is_file():
        return ["UAEA/harness/versions.json: missing manifest"], info

    try:
        manifest = json.loads(vj_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"UAEA/harness/versions.json: invalid JSON ({exc})"], info

    if not isinstance(manifest, dict):
        return ["UAEA/harness/versions.json: top-level JSON must be an object"], info

    if manifest.get("schema") != "uaea.codex_harness_versions.v1":
        errors.append(f"UAEA/harness/versions.json: unexpected schema {manifest.get('schema')!r}")

    versions = manifest.get("versions")
    if not isinstance(versions, dict) or not versions:
        errors.append("UAEA/harness/versions.json: missing non-empty 'versions' map")
    else:
        for key in ("active_version", "baseline_version"):
            tag = manifest.get(key)
            if not isinstance(tag, str) or tag not in versions:
                errors.append(f"UAEA/harness/versions.json: {key}={tag!r} missing from versions")

    n1x_releases = manifest.get("n1x_daily_releases")
    n1x_active = manifest.get("n1x_daily_active_version")
    n1x_prev = manifest.get("n1x_daily_frozen_previous_version")
    if not isinstance(n1x_releases, dict) or not n1x_releases:
        errors.append("UAEA/harness/versions.json: missing non-empty 'n1x_daily_releases' map")
        return errors, info

    for key, tag in (
        ("n1x_daily_active_version", n1x_active),
        ("n1x_daily_frozen_previous_version", n1x_prev),
    ):
        if not isinstance(tag, str) or tag not in n1x_releases:
            errors.append(f"UAEA/harness/versions.json: {key}={tag!r} missing from n1x_daily_releases")

    for tag, rec in n1x_releases.items():
        if not isinstance(rec, dict):
            errors.append(f"UAEA/harness/versions.json: n1x_daily_releases[{tag!r}] must be an object")
            continue
        for req_k in ("binary", "build_target", "binary_sha256", "binary_bytes", "status"):
            if req_k not in rec:
                errors.append(f"UAEA/harness/versions.json: n1x_daily_releases[{tag!r}] missing {req_k!r}")
        sha = rec.get("binary_sha256")
        if not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
            errors.append(f"UAEA/harness/versions.json: n1x_daily_releases[{tag!r}].binary_sha256 invalid")

    info["n1x_daily_active_version"] = n1x_active
    info["n1x_daily_frozen_previous_version"] = n1x_prev

    # Optional host-specific coherence with daily.local.json (gracefully portable when absent)
    daily_local_path = repo_root / "scripts/research/daily/daily.local.json"
    if daily_local_path.is_file() and isinstance(n1x_active, str) and n1x_active in n1x_releases:
        info["daily_local_checked"] = True
        try:
            daily_local = json.loads(daily_local_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"UAEA/scripts/research/daily/daily.local.json: invalid JSON ({exc})")
            return errors, info
        local_harness = daily_local.get("harness")
        active_rec = n1x_releases[n1x_active]
        expected_binary = active_rec.get("binary")
        if local_harness != expected_binary:
            errors.append(
                f"UAEA/harness/versions.json vs daily.local.json: active binary mismatch "
                f"(manifest={expected_binary!r} != daily.local.json={local_harness!r})"
            )
        elif isinstance(expected_binary, str):
            bin_path = Path(expected_binary)
            if bin_path.is_file():
                info["binary_size_checked"] = True
                exp_bytes = active_rec.get("binary_bytes")
                if isinstance(exp_bytes, int) and bin_path.stat().st_size != exp_bytes:
                    errors.append(
                        f"UAEA/harness/versions.json: active binary size mismatch "
                        f"({bin_path.stat().st_size} != {exp_bytes})"
                    )
                if verify_binary_sha256:
                    info["binary_sha256_checked"] = True
                    actual_sha = _sha256_file(bin_path)
                    if actual_sha != active_rec.get("binary_sha256"):
                        errors.append(
                            f"UAEA/harness/versions.json: active binary SHA-256 mismatch "
                            f"({actual_sha} != {active_rec.get('binary_sha256')})"
                        )
            else:
                errors.append(f"UAEA/scripts/research/daily/daily.local.json: harness binary missing on disk: {expected_binary}")

    return errors, info


def run_checks(
    *,
    repo_root: Path | None = None,
    workspace_root: Path | None = None,
    auto_detect_workspace: bool = True,
    verify_binary_sha256: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    resolved_repo = (repo_root or Path(__file__).resolve().parents[2]).resolve()
    resolved_ws = workspace_root
    if resolved_ws is None and auto_detect_workspace:
        cand = resolved_repo.parent
        if (cand / "README.md").is_file() and (cand / "archive" / "README.md").is_file():
            resolved_ws = cand

    path_errors, path_stats = check_active_doc_paths(resolved_repo, resolved_ws)
    coherence_errors = check_doc_coherence(resolved_repo)
    manifest_errors, manifest_info = check_versions_manifest(
        resolved_repo, verify_binary_sha256=verify_binary_sha256
    )

    all_errors = [*path_errors, *coherence_errors, *manifest_errors]
    elapsed_s = round(time.monotonic() - started, 4)
    return {
        "ok": len(all_errors) == 0,
        "elapsed_s": elapsed_s,
        "repo_root": str(resolved_repo),
        "workspace_root": str(resolved_ws) if resolved_ws is not None else None,
        "path_stats": path_stats,
        "manifest_info": manifest_info,
        "errors": all_errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only SSOT docs and path freshness checker.")
    parser.add_argument("--repo-root", type=Path, default=None, help="Path to UAEA repo root.")
    parser.add_argument("--workspace-root", type=Path, default=None, help="Optional N1X workspace root.")
    parser.add_argument(
        "--no-workspace-auto",
        action="store_true",
        help="Disable auto-detecting parent N1X workspace root (portable repo-only check).",
    )
    parser.add_argument(
        "--verify-binary-sha256",
        action="store_true",
        help="Also hash the active Harness binary on disk (slower).",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON summary.")
    args = parser.parse_args(argv)

    result = run_checks(
        repo_root=args.repo_root,
        workspace_root=args.workspace_root,
        auto_detect_workspace=not args.no_workspace_auto,
        verify_binary_sha256=args.verify_binary_sha256,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        ps = result["path_stats"]
        mi = result["manifest_info"]
        print(
            f"SSOT_DOCS_CHECK={status} elapsed_s={result['elapsed_s']} "
            f"docs={ps['docs_checked']} abs_paths={ps['abs_paths_checked']} "
            f"rel_links={ps['rel_links_checked']} "
            f"n1x_active={mi.get('n1x_daily_active_version')} "
            f"daily_local_checked={mi.get('daily_local_checked')}"
        )
        for err in result["errors"]:
            print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

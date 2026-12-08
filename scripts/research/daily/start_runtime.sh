#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
# Route before importing Daily, resolving its data root, or consulting its Guard.
if [[ "${1:-}" == "--provider" ]]; then
    case "${2:-}" in
        gemini)
            shift 2
            unset GEMINI_API_KEY GOOGLE_API_KEY
            exec python3 -B "$SCRIPT_DIR/../../smoke_gemini_gateway.py" "$@"
            ;;
        local-bolt) shift 2 ;;
        *) echo "Unknown provider" >&2; exit 2 ;;
    esac
fi


PY_CODE=$(cat <<'PYRUN'
import argparse
import json
import os
import sys
from pathlib import Path

script_dir = Path(sys.argv[1]).resolve()
argv = sys.argv[2:]

sys.path.insert(0, str(script_dir))
from daily_paths import DATA as data_base
import entry_helpers
import pilot
import study
from research.check_checkpoint import inspect as inspect_checkpoint


def profiles_root(cpu_fixture: bool) -> Path:
    return data_base / ("cpu-profiles" if cpu_fixture else "real-user")


def list_profiles(cpu_fixture: bool) -> int:
    root = profiles_root(cpu_fixture)
    print(f"Runtime root : {script_dir}")
    print(f"Profiles dir : {root}")
    if not root.is_dir():
        print("(no profiles yet)")
    else:
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
        if not dirs:
            print("(no profiles yet)")
        for prof in dirs:
            runs = sorted((prof / "runs").glob("turn-*")) if (prof / "runs").is_dir() else []
            latest_file = prof / "latest.json"
            review_file = prof / "needs-review.json"
            latest_summary = "none"
            if latest_file.is_file():
                try:
                    lat = json.loads(latest_file.read_text(encoding="utf-8"))
                    ckpt = Path(lat["checkpoint"]).name if lat.get("checkpoint") else "?"
                    ok_flag = lat.get("delivery_complete") is True and lat.get("state_recoverable") is True
                    latest_summary = f"{ckpt} (thread={str(lat.get('thread', '?'))[:12]}..., clean={ok_flag})"
                except Exception as exc:
                    latest_summary = f"INVALID ({exc})"
            review_summary = "no"
            if review_file.is_file():
                try:
                    rev = json.loads(review_file.read_text(encoding="utf-8"))
                    att = Path(rev["attempt"]).name if rev.get("attempt") else "?"
                    review_summary = (
                        f"YES ({att}, reason={rev.get('stop_reason')}, "
                        f"recoverable={rev.get('state_recoverable')})"
                    )
                except Exception as exc:
                    review_summary = f"YES (INVALID: {exc})"
            print(f"  - {prof.name:16s} | runs={len(runs):2d} | latest={latest_summary} | needs-review={review_summary}")

    print("\nExamples:")
    print(f"  List profiles        : bash {script_dir}/start_runtime.sh --list")
    print(f"  Start / resume       : bash {script_dir}/start_runtime.sh <profile>")
    print(f"  Load old conversation: bash {script_dir}/start_runtime.sh <new_profile> --from <old_profile_or_turn_dir>")
    return 0


def resolve_branch_source(spec: str, cpu_fixture: bool) -> Path:
    root = profiles_root(cpu_fixture)
    raw_path = Path(spec).expanduser()

    # 1. Explicit turn checkpoint directory (contains result.json or resume-manifest.json)
    if raw_path.is_dir() and ((raw_path / "result.json").is_file() or (raw_path / "resume-manifest.json").is_file()):
        return raw_path.resolve()

    # 2. Profile name under real-user/<spec> OR explicit profile directory
    prof_dir = None
    if not raw_path.is_absolute() and (root / spec).is_dir():
        prof_dir = (root / spec).resolve()
    elif raw_path.is_dir():
        prof_dir = raw_path.resolve()

    if prof_dir is not None:
        latest_file = prof_dir / "latest.json"
        if not latest_file.is_file():
            raise ValueError(
                f"Profile {prof_dir.name!r} has no latest.json clean checkpoint; "
                "refusing to guess or load an unverified/incomplete run. "
                "Specify an explicit verified turn-* directory if intended."
            )
        lat = json.loads(latest_file.read_text(encoding="utf-8"))
        if lat.get("delivery_complete") is not True or lat.get("state_recoverable") is not True:
            raise ValueError(
                f"Profile {prof_dir.name!r} latest.json is not a clean completed checkpoint "
                f"(delivery_complete={lat.get('delivery_complete')}, state_recoverable={lat.get('state_recoverable')})."
            )
        ckpt_str = lat.get("checkpoint")
        if not isinstance(ckpt_str, str) or not ckpt_str:
            raise ValueError(f"Profile {prof_dir.name!r} latest.json has no valid checkpoint path.")
        ckpt = Path(ckpt_str).resolve()
        if not ckpt.is_dir():
            raise ValueError(f"Checkpoint referenced by {latest_file} does not exist: {ckpt}")
        return ckpt

    raise ValueError(f"Source profile or checkpoint not found: {spec}")


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="start_runtime.sh",
        description="Simple launcher for the latest Daily UAEA runtime (pilot.py) with clean old-conversation loading.",
    )
    parser.add_argument("profile_pos", nargs="?", help="Profile name to start, resume, or branch into")
    parser.add_argument("--profile", dest="profile_opt", help="Profile name (alternative to positional argument)")
    parser.add_argument("--expected-profile", help="Check the selected profile's identity before entering Daily")
    parser.add_argument("--list", "-l", action="store_true", help="List existing profiles, latest clean checkpoints, and status")
    parser.add_argument("--from", "--branch-from", dest="branch_from",
                        help="Load/branch read-only from an old profile name (uses its latest.json) or verified turn-* checkpoint path")
    parser.add_argument("--guard", type=Path, default=None, help="Optional explicit Guard record directory")
    parser.add_argument("--cpu-fixture", action="store_true", help="Run against local CPU protocol fixture (offline)")
    parser.add_argument("--dry-run", action="store_true", help="Verify paths/checkpoint and print pilot.py command without launching")
    parser.add_argument("--goal-projection-mode", choices=("off", "shadow_capture", "guarded_projection"))
    parser.add_argument("--goal-sidecar", action="store_true")
    parser.add_argument("--goal-sidecar-thinking", action="store_true")
    args = parser.parse_args(argv)

    if args.list or (not args.profile_pos and not args.profile_opt):
        return list_profiles(args.cpu_fixture)

    if args.profile_pos and args.profile_opt and args.profile_pos != args.profile_opt:
        print(f"Error: conflicting profile names: {args.profile_pos!r} vs {args.profile_opt!r}", file=sys.stderr)
        return 2
    profile = args.profile_opt or args.profile_pos

    cmd = [sys.executable, "-B", str(script_dir / "pilot.py"), "--profile", profile]
    if args.expected_profile is not None:
        cmd.extend(["--expected-profile", args.expected_profile])
    if args.cpu_fixture:
        cmd.append("--cpu-fixture")
    if args.guard is not None:
        cmd.extend(["--guard", str(args.guard)])

    if args.goal_sidecar:
        cmd.append("--goal-sidecar")
    if args.goal_projection_mode is not None:
        cmd.extend(["--goal-projection-mode", args.goal_projection_mode])
    if args.goal_sidecar_thinking:
        cmd.append("--goal-sidecar-thinking")

    if args.branch_from:
        try:
            ckpt = resolve_branch_source(args.branch_from, args.cpu_fixture)
            origin = entry_helpers.verify_branch_source(ckpt, inspect_checkpoint)
            target_home = profiles_root(args.cpu_fixture) / profile
            entry_helpers.assert_empty_branch_target(target_home, origin["source"])
        except Exception as exc:
            print(f"Error: cannot load/branch from {args.branch_from!r}: {exc}", file=sys.stderr)
            return 2
        cmd.extend(["--branch-from", origin["source"]])
        print(f"Resolved clean branch source: {origin['source']} (thread={origin['thread']})", flush=True)

    if args.dry_run:
        print("DRY_RUN_CMD: " + json.dumps(cmd, ensure_ascii=False))
        return 0

    if not args.cpu_fixture:
        try:
            guard = args.guard if args.guard is not None else pilot.auto_guard()
            pilot.owned_guard(guard)
        except Exception as exc:
            print(f"Error: protected model Guard service is not ready ({exc}).", file=sys.stderr)
            print("Please start the model service first:", file=sys.stderr)
            print(f"  bash {script_dir}/bolt-64k-launch/start.sh", file=sys.stderr)
            return 1

    os.chdir(script_dir)
    os.execv(sys.executable, cmd)
    return 0


raise SystemExit(main())
PYRUN
)
exec python3 -B -c "$PY_CODE" "$SCRIPT_DIR" "$@"

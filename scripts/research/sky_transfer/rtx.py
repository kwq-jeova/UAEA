"""One launcher-owned 5090D service, one fresh Daily rehearsal per trial."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

PROFILE = ["--profile", "5090d", "--rtx-harness", "0.177.0", "--rtx-daily", "rehearsal"]


def play(pilot, process, out, cases, record):
    capture = pilot.study.Capture
    original = capture.synchronized_projection
    for n, (message, context) in enumerate(cases):
        if process.poll() is not None:
            raise RuntimeError("Managed 5090D process stopped")
        name = f"r{n:02}"
        path = out / name
        path.mkdir()
        (path / "message").write_text(message, encoding="utf-8")
        (path / "context").write_text(context, encoding="utf-8")

        def project(self, request, *, compact=False, note=context):
            q, detail = original(self, request, compact=compact)
            if note and not compact:
                block = dict(role="developer", content=[dict(type="input_text", text=note)])
                q = dict(q, input=[*q["input"], block])
            return q, detail

        argv = ["--profile", name, "--rehearsal", "--input-file", str(path / "message"),
                "--goal-projection-mode", "shadow_capture"]
        with patch.object(capture, "synchronized_projection", project):
            rc = pilot.main(argv, managed_rtx=process)
        if rc:
            raise RuntimeError(f"{name} failed ({rc})")
        record(out, n)
    return 0


def launch(repl, rtx, out, cases, record):
    args = repl.parse_args(PROFILE + ["--result-root", str(out / "launcher")])
    if not args.codex_bin.is_file() or not os.access(args.codex_bin, os.X_OK):
        raise RuntimeError("Missing executable 5090D Harness 0.177.0")
    cfg = out / "daily.json"
    cfg.write_text("{}\n", encoding="utf-8")
    rtx.configure_daily()
    os.environ.update(UAEA_RUNTIME_BASE=str(out), UAEA_HARNESS_BIN=str(args.codex_bin),
                      UAEA_DAILY_CONFIG=str(cfg), UAEA_WEB_ENV_FILE=str(out / "unused.web.env"))
    os.environ.pop("SERPAPI_KEY", None)
    import pilot
    if pilot.B != out or pilot.ADAPTER != rtx.MODEL or pilot.BINARY != args.codex_bin.resolve():
        raise RuntimeError("Unexpected Daily environment")
    # Only replace the interactive Daily callback. H3 still owns the slot,
    # GPU/port checks, startup, health checks and process teardown.
    def batch(args, result_dir, process):
        return play(pilot, process, out, cases, record)
    with patch.object(rtx, "run_daily", batch):
        return repl.run(args)


def check_baseline(base):
    # Permit packaging commits only. Keep the full original runtime tree pinned.
    subprocess.run(["git", "merge-base", "--is-ancestor", base, "HEAD"], check=True)
    subprocess.run(["git", "diff", "--exit-code", "--name-only", base, "HEAD",
                    "--", ".", ":(exclude)scripts/research/sky_transfer/**"], check=True)
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"]):
        raise RuntimeError("Tracked changes in UAEA. Use a clean checkout for this comparison.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="new local directory outside UAEA")
    out = parser.parse_args().out.expanduser().resolve()
    repo = Path.cwd().resolve()
    if out.is_relative_to(repo) or "real-user" in out.parts or out.exists():
        parser.error("Use a new, separate path outside the repo and real-user")
    if not (repo / "scripts/rtx5090d_repl.py").is_file():
        parser.error("Run from the UAEA repository root")
    from experiment import trials, record, HEAD
    check_baseline(HEAD)
    from compare import replay
    from experiment import HERE, read
    list(replay(read(HERE / "bolt.json")))
    cases = list(trials())
    if not cases or any(not msg.strip() or msg.lstrip().startswith("/") for msg, _ in cases):
        parser.error("Missing or invalid task")
    os.umask(0o077)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(repo / "scripts"))
    import h3_harness_interactive_repl as repl
    import rtx5090d_repl as rtx
    out.mkdir(parents=True)
    (out / "commit.txt").write_bytes(subprocess.check_output(["git", "rev-parse", "HEAD"]))
    rc = launch(repl, rtx, out, cases, record)
    if rc:
        return rc
    from evaluate import main as evaluate
    evaluate(out)
    from compare import save
    save(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

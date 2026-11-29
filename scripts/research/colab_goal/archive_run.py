"""Seal closed hot evidence, then publish to an exclusive Drive batch and verify by readback."""
import argparse
import json
import os
import shutil
import tarfile
from pathlib import Path

from .preflight import HOT, CLOUD, checked_name, hot_path, require, sha
from .service import atomic_json


def seal(run, staging):
    status = json.loads((run / "run-status.json").read_text())
    require(status["batch"] == run.name and status.get("closed") is True and
            status["outcome"] in ("complete", "failed", "interrupted"), "No confirmed process closure")
    cleanup = json.loads((run / "cleanup.json").read_text())
    require(cleanup["process_group_state"] == "absent" or (cleanup["process_group_state"] == "not_started" and cleanup["leader_pid"] is None and status["outcome"] != "complete"), "Live or unconfirmed process group")
    journal = run / "goal/goal-journal.jsonl"
    observed = sha(journal) if journal.is_file() else None
    journal_verified = observed is not None and observed == status.get("journal_sha256")
    if status["outcome"] == "complete":
        require(journal_verified, "Goal Journal changed after close")
    staging.mkdir(parents=True, exist_ok=False)
    archive = staging / "evidence.tar.gz"
    members = {}
    with tarfile.open(archive, "x:gz", dereference=True) as tar:
        for p in sorted(run.rglob("*")):
            rel = p.relative_to(run)
            if rel.parts[:2] == ("codex-home", "tmp"):
                continue  # ephemeral CLI shims and sockets only
            require(not p.is_symlink(), f"Unexpected link in evidence: {rel}")
            if p.is_dir():
                continue
            require(p.is_file() and p.name not in {"auth.json", "credentials.json"} and ".env" not in p.name,
                    f"Unexpected evidence member: {rel}")
            members[str(rel)] = sha(p)
            tar.add(p, arcname=str(rel), recursive=False)
    import hashlib
    with tarfile.open(archive) as tar:
        actual = {m.name: hashlib.file_digest(tar.extractfile(m), "sha256").hexdigest() for m in tar}
    require(actual == members, "Hot evidence changed while sealing")
    manifest = dict(batch=run.name, outcome=status["outcome"], members=members, journal_verified=journal_verified,
                    archive_sha256=sha(archive), archive_bytes=archive.stat().st_size)
    atomic_json(staging / "manifest.json", manifest)


def publish(staging, dest):
    manifest_path = staging / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    require(manifest["batch"] == dest.name and sha(staging / "evidence.tar.gz") == manifest["archive_sha256"],
            "Sealed batch identity mismatch")
    dest.mkdir(parents=True, exist_ok=False)
    for name in ("evidence.tar.gz", "manifest.json"):
        src, target = staging / name, dest / name
        with src.open("rb") as inp, target.open("xb") as out:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        require(sha(target) == sha(src), f"Drive readback mismatch: {name}")
    marker = json.dumps(dict(manifest_sha256=sha(manifest_path), archive_sha256=manifest["archive_sha256"],
                             outcome=manifest["outcome"])).encode()
    with (dest / "ARCHIVED.json").open("xb") as out:
        out.write(marker)
        out.flush()
        os.fsync(out.fileno())
    require((dest / "ARCHIVED.json").read_bytes() == marker, "Marker readback failed")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("batch")
    p.add_argument("action", choices=("seal", "publish"))
    args = p.parse_args()
    batch = checked_name(args.batch)
    staged = hot_path(HOT / "sealed" / batch)
    if args.action == "seal":
        seal(hot_path(HOT / "active_run" / batch), staged)
    else:
        require(Path("/content/drive").is_mount() and CLOUD.is_dir(), "Dedicated Drive root unavailable")
        dest = CLOUD / "runs/colab-goal" / batch
        require(dest.resolve() == dest, "Drive destination is aliased")
        publish(staged, dest)


if __name__ == "__main__":
    main()

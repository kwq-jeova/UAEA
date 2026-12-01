"""Offline, byte-verified portable Daily branch source. Requires a trusted local capsule and Linux user/mount namespaces."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile

from daily_paths import CODE, DATA
from entry_helpers import _collect_checkpoint_web_event_ids, _rewrite_snapshot_refs, clone_branch_web_sources
from session_manager import busy, lease, safe_dir, valid

SCHEMA = "uaea.daily.session-capsule.v1"
HERE = Path(__file__).resolve()
ONE_MIB = 1024 * 1024
NS = ["unshare", "--user", "--map-current-user", "--keep-caps", "--mount", "--propagation", "private", "--"]
DROP = ["setpriv", "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all", "--no-new-privs", "--"]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def relative(s):
    p = Path(s)
    require(bool(p.parts) and not p.is_absolute() and ".." not in p.parts and str(p) == s, "Invalid capsule path")
    return p


def separate(first, second):
    require(not (first.is_relative_to(second) or second.is_relative_to(first)), "Source and destination overlap")


def verify_source(run):
    import pilot
    from daily_delivery_check import classified_delivery
    import pickle
    origin = pilot.verify_branch_source(run, pilot.inspect_checkpoint)
    result = read(run / "result.json")
    delivery = classified_delivery(run, result["delivery_validation"], result["provider_requests"])
    require(delivery.get("delivery_complete") is True and len(delivery.get("answers", [])) == 1
            and delivery["answers"] == result.get("answers") and delivery["answers"][0].strip(),
            "Current delivery classification rejects this checkpoint")
    native = run / "app-server-events.jsonl"
    state = pickle.loads((run / "host-state.pickle").read_bytes())
    inputs = [v.to_dict() for v in state.runtime_objects.objects if v.object_type == "workflow_request_input"]
    pilot.study.verify_input_bindings(native, origin["thread"], inputs, full_state=True)
    after = read(run / "after-state.json")
    pilot.study.verify_input_bindings(native, origin["thread"], after["snapshot"]["workflow_continuity"]["request_continuity"]["inputs"])
    calls = pilot.study.build_call_cache(pilot.study.rows(native), pilot.study.rows(run / "host-rpc-results.jsonl"))
    require(all("result" in v for v in calls.values()), "Unresolved historical call")
    return dict(origin=origin, inputs=len(inputs), cached_calls=len(calls), answer_chars=len(delivery["answers"][0]),
                goal_journal_sha256=sha(run / "profile/goal-journal.jsonl"))


def witness_files(run):
    import pickle
    result = read(run / "result.json")
    dv = result["delivery_validation"]
    files = ["result.json", "cleanup.json", "resume-manifest.json", "latest-checkpoint.json", "input.json",
             "after-state.json", "host-state.pickle", "normalizer.pickle", "semantic-calls.json",
             "profile/goal-journal.jsonl", "app-server-events.jsonl",
             "host-rpc-results.jsonl", "web-access-policy.json", "budget-events.jsonl", "budget-policy-final.json",
             "model-http-audit.jsonl", f"actual-projected-request-{result['provider_requests']}.json"]
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", dv["upstream_request_id"]), "Invalid SSE source ID")
    files.append("streams/" + dv["upstream_request_id"] + "/upstream.sse")
    paths = [run / f for f in files]
    resume = read(run / "resume-manifest.json")
    generation = safe_dir(Path(resume["host_generation"]))
    require(generation.parent == run / "checkpoints", "Generation outside checkpoint")
    paths.append(generation)
    event_prefixes = read(generation / "manifest.json")["event_prefixes"]
    paths.extend(run / relative(k) for k in event_prefixes)
    state = pickle.loads((run / "host-state.pickle").read_bytes())
    has_exec_obs = any(getattr(st, "execution_observation_id", None) for st in state.runtime_objects.step_runs)
    traj = run / "execution-contract.trajectory.jsonl"
    if has_exec_obs or traj.exists() or "execution-contract.trajectory.jsonl" in event_prefixes:
        paths.append(traj)
    native = safe_dir(Path(resume["native_home"]))
    require(native == DATA / "sealed/live/runs" / run.name / "codex-home", "Unexpected Native seal location")
    native_proof = native.parent / "native-copy-proof.json"
    proof = read(native_proof)
    roll = Path(proof["rollout_original"]).resolve(strict=True)
    require(roll.is_relative_to(run / "codex-home"), "Unexpected original rollout location")
    paths.extend((native, native_proof, roll))
    return paths


def checked_web(profile, expected, logical_root):
    """Verify the event cutoff plus resolved, hashed snapshots across all historical sources."""
    web = profile / "web-sources"
    if not (web / "source.sqlite").exists():
        require(not expected, "Missing historical web catalog")
        return {"events": 0, "snapshots": 0}
    con = sqlite3.connect((web / "source.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        rows = con.execute("select access_event_id, content_ref,content_sha256 from web_access_events").fetchall()
        require({r[0] for r in rows} == expected, "Fork cutoff differs from recorded web events")
        require(con.execute("pragma integrity_check").fetchone() == ("ok",), "Web catalogue corrupt")
        require(not con.execute("pragma foreign_key_check").fetchall(), "Web catalogue parent missing")
        refs = set()
        for _, ref, expected_hash in rows:
            if not ref:
                continue
            rel = Path(ref).relative_to(logical_root)
            actual = (web / "snapshots" / rel).resolve(strict=True)
            require(actual.is_relative_to(web / "snapshots") and bool(expected_hash)
                    and sha(actual) == expected_hash, "Missing/changed snapshot: " + ref)
            refs.add(rel)
        require(refs == {p.relative_to(web / "snapshots") for p in (web / "snapshots").rglob("*") if p.is_file()},
                "Unreferenced or missing web snapshot")
        return {"events": len(rows), "snapshots": len(refs)}
    finally:
        con.close()


def derived_web(run, tmp):
    """Use the existing causal clone; adjust derived pointer fields to their final namespace."""
    orig_home = run.parent.parent
    db = orig_home / "web-sources/source.sqlite"
    require(all(not Path(str(db) + suffix).exists() for suffix in ["-wal", "-shm", "-journal"]),
            "Mutable web database sidecars present; require a separately sealed SQLite snapshot")
    # The build runs with the whole source DATA mounted read-only.
    ids = _collect_checkpoint_web_event_ids(run)
    report = clone_branch_web_sources(tmp, run)
    require(report["cloned_events"] == len(ids), "Selected event IDs missing from the source DB")
    old = str(tmp / "web-sources/snapshots")
    logical = orig_home / "web-sources/snapshots"
    new = str(logical)
    dst_db = tmp / "web-sources/source.sqlite"
    if dst_db.exists():
        con = sqlite3.connect(dst_db)
        try:
            for table, fields in (
                ("web_access_events", ("content_ref", "raw_json", "metadata_json")),
                ("web_sources", ("latest_content_ref", "raw_json", "metadata_json")),
                ("evidence_references", ("raw_json",)), ("source_records", ("raw_json",))):
                columns = ", ".join(fields)
                for row in con.execute(f"SELECT rowid, {columns} FROM {table}").fetchall():
                    changed = []
                    for field, value in zip(fields, row[1:]):
                        if value and old + "/" in value:
                            if field.endswith("_json"):
                                value = json.dumps(_rewrite_snapshot_refs(json.loads(value), old, new, "", ""),
                                                   ensure_ascii=False, separators=(",", ":"))
                            else:
                                value = new + "/" + str(Path(value).relative_to(old))
                        changed.append(value)
                    if tuple(changed) != row[1:]:
                        setters = ", ".join(f"{field}=?" for field in fields)
                        con.execute(f"UPDATE {table} SET {setters} WHERE rowid=?", [*changed, row[0]])
            con.commit()
        finally:
            con.close()
    return checked_web(tmp, ids, logical)


def payload_files(items):
    files = {}
    dirs = set()
    for path, name in items:
        paths = [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]
        for child in paths:
            rel = str(relative(str(name / child.relative_to(path))))
            require(child.resolve(strict=True) == child, "Symlink in payload: " + str(child))
            if child.is_dir():
                dirs.add(rel)
            else:
                require(child.is_file(), "Payload missing or not regular: " + str(child))
                files[rel] = child
    return files, sorted(dirs)


def build(run, batch, name):
    safe_dir(run)
    require(run.parent.parent.parent == DATA / "real-user" and run.name.startswith("turn-"), "Not a Daily source")
    separate(DATA, batch)
    batch.mkdir(parents=True, exist_ok=True)
    safe_dir(batch)
    target = batch / valid(name)
    require(not os.path.lexists(target), "Capsule already exists")
    info = verify_source(run)
    home = run.parent.parent
    require(not any((home / "workspace").glob("*")), "Workspace contains external user material; review cutoff separately")
    require(not busy(home), "Source session is active")
    with tempfile.TemporaryDirectory(dir=batch, prefix=".build-") as temporary:
        work = Path(temporary)
        package = work / "pack"
        objects = package / "objects"
        objects.mkdir(parents=True)
        traits = derived_web(run, work)
        items = [(p, p.relative_to(DATA)) for p in witness_files(run)]
        if (work / "web-sources").is_dir():
            items.append((work / "web-sources", home.relative_to(DATA) / "web-sources"))
        files, dirs = payload_files(items)
        manifest = dict(schema=SCHEMA, data_identity=str(DATA), checkpoint=str(run.relative_to(DATA)),
                        source_fidelity=info, web=traits, directories=dirs, files={})
        for name, original in files.items():
            checksum = sha(original)
            dest = objects / checksum
            if not dest.exists():
                # Sharing is exclusively between compressed capsule objects. Each capsule owns a link.
                prior = next((other for other in sorted(batch.glob("*/objects/" + checksum))
                              if not other.relative_to(batch).parts[0].startswith(".")), None)
                if prior:
                    require(not prior.is_symlink() and prior.is_file(), "Unexpected previously sealed object")
                    with gzip.open(prior, "rb") as f:
                        require(hashlib.file_digest(f, "sha256").hexdigest() == checksum, "Bad prior blob")
                    os.link(prior, dest)
                else:
                    with original.open("rb") as src, dest.open("xb") as raw:
                        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=1, mtime=0, filename="") as gz:
                            shutil.copyfileobj(src, gz, ONE_MIB)
                    dest.chmod(0o400)
            manifest["files"][name] = [checksum, original.stat().st_size, stat.S_IMODE(original.stat().st_mode) & 0o777]
        manifest["source_later_runs"] = sorted(p.name for p in (home / "runs").iterdir() if p.name > run.name)
        data = canonical(manifest)
        (package / "manifest.json").write_bytes(data)
        (package / "manifest.sha256").write_text(digest(data) + "\n")
        (package / "manifest.json").chmod(0o400)
        (package / "manifest.sha256").chmod(0o400)
        target.mkdir(mode=0o700)
        # Manifest digest is the publication marker. An interrupted assembly stays visibly incomplete.
        for item in ("objects", "manifest.json", "manifest.sha256"):
            (package / item).rename(target / item)
    print(json.dumps({"capsule": str(target), "checkpoint": str(run), **traits, **info}, ensure_ascii=False))


def get_manifest(package):
    safe_dir(package)
    safe_dir(package / "objects")
    data = (package / "manifest.json").read_bytes()
    require(digest(data) == (package / "manifest.sha256").read_text().strip(), "Manifest digest mismatch")
    manifest = json.loads(data)
    require(manifest["schema"] == SCHEMA and Path(manifest["data_identity"]) == DATA, "Capsule/source configuration mismatch")
    root = relative(manifest["checkpoint"])
    require(len(root.parts) == 4 and root.parts[0] == "real-user" and root.parts[2] == "runs"
            and root.name.startswith("turn-"), "Unsupported checkpoint shape")
    valid(root.parts[1])
    return manifest


def expand(package, manifest, image):
    image.mkdir()
    for name in manifest["directories"]:
        (image / relative(name)).mkdir(parents=True, exist_ok=True)
    for name, (checksum, size, mode) in manifest["files"].items():
        require(re.fullmatch("[a-f0-9]{64}", checksum) and isinstance(size, int) and size >= 0
                and type(mode) is int and 0 <= mode <= 0o777, "Invalid object metadata")
        dest = image / relative(name)
        obj = package / "objects" / checksum
        require(not obj.is_symlink() and obj.is_file(), "Missing compressed object: " + checksum)
        dest.parent.mkdir(parents=True, exist_ok=True)
        current = hashlib.sha256()
        with gzip.open(obj, "rb") as src, dest.open("xb") as out:
            n = 0
            while chunk := src.read(ONE_MIB):
                n += len(chunk)
                require(n <= size, "Blob exceeds expected size")
                current.update(chunk)
                out.write(chunk)
        require(n == size and current.hexdigest() == checksum, "Restored blob differs: " + str(dest))
        dest.chmod(mode)


def mount_readonly(source, target):
    subprocess.run(["mount", "--bind", source, target], check=True)
    subprocess.run(["mount", "-o", "remount,bind,ro", target], check=True)
    require(os.statvfs(target).f_flag & os.ST_RDONLY, "Read-only mount failed")


def continue_in_view(args, m):
    run = DATA / relative(m["checkpoint"])
    checked = verify_source(run)
    require(checked == m["source_fidelity"], "Restored checkpoint provenance differs")
    web = checked_web(run.parent.parent, _collect_checkpoint_web_event_ids(run), run.parent.parent / "web-sources/snapshots")
    require(web == m["web"], "Web closure changed")
    require(len(list((DATA / "real-user").iterdir())) == 1
            and list(run.parent.iterdir()) == [run], "Unexpected past/future session visible")
    if args.action == "verify":
        print(json.dumps({"verified": True, "view_readonly": True, "checkpoint": str(run), **checked, **web}, ensure_ascii=False))
        return
    profile = valid(args.profile)
    group = "cpu-profiles" if args.cpu_fixture else "real-user"
    dest = args.data / group / profile
    # A capsule source and target profile stay paired on subsequent invocations.
    branch = dest / "branch-origin.json"
    if branch.exists():
        require(read(branch) == m["source_fidelity"]["origin"], "Target belongs to another capsule")
    else:
        from entry_helpers import assert_empty_branch_target
        assert_empty_branch_target(dest, run)
    env = dict(os.environ, UAEA_RUNTIME_BASE=str(args.data), PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-B", str(CODE / "pilot.py"), "--profile", profile]
    if not branch.exists():
        cmd += ["--branch-from", str(run)]
    if args.cpu_fixture:
        cmd.append("--cpu-fixture")
    if args.input_file:
        require(args.cpu_fixture, "Scripted input is restricted to CPU protocol tests")
        cmd += ["--input-file", str(args.input_file)]
    if args.guard:
        cmd += ["--guard", str(args.guard)]
    os.execve(sys.executable, cmd, env)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    b = sub.add_parser("build")
    b.add_argument("run", type=Path)
    b.add_argument("--out", required=True, type=Path)
    b.add_argument("--name", required=True)
    for action in ("verify", "continue"):
        cmd = sub.add_parser(action)
        cmd.add_argument("package", type=Path)
        if action == "continue":
            cmd.add_argument("--data", type=Path, required=True)
            cmd.add_argument("--profile", required=True)
            cmd.add_argument("--input-file", type=Path)
            cmd.add_argument("--cpu-fixture", action="store_true")
            cmd.add_argument("--guard", type=Path)
    args = p.parse_args()
    # Namespace children access only local arguments/paths. Privilege is dropped before loading project evidence.
    stage = os.environ.get("_UAEA_CAPSULE_STAGE", "")
    if stage == "mounted":
        require(os.statvfs(DATA).f_flag & os.ST_RDONLY and not any(
            int(line.split()[1], 16) for line in Path("/proc/self/status").read_text().splitlines()
            if line.startswith(("CapEff:", "CapPrm:", "CapAmb:"))), "Unprotected capsule view")
        if args.action == "build":
            build(args.run.resolve(strict=True), args.out.resolve(), args.name)
        else:
            continue_in_view(args, get_manifest(args.package.resolve(strict=True)))
        return
    if stage == "setup":
        mapping = Path("/proc/self/uid_map").read_text().split()
        require(len(mapping) == 3 and int(mapping[0]) == os.geteuid() and mapping[2] == "1",
                "Mount setup requires its own unprivileged user namespace")
        image = Path(os.environ["_UAEA_CAPSULE_IMAGE"])
        if not DATA.exists():
            # Install only a private mountpoint after the original DATA has been taken offline.
            # Keep all changes out of its parent; preserve the actual writable successor DATA.
            scratch = image.parent / "mount-tmp"
            scratch.mkdir()
            subprocess.run(["mount", "-t", "tmpfs", "tmpfs", scratch], check=True)
            upper, work, writeback = (scratch / n for n in ("upper", "work", "target"))
            upper.mkdir(); work.mkdir(); writeback.mkdir()
            if args.action == "continue":
                subprocess.run(["mount", "--bind", args.data, writeback], check=True)
            require("," not in str(DATA.parent) and ":" not in str(DATA.parent), "Unsupported overlay parent path")
            subprocess.run(["mount", "-t", "overlay", "overlay", "-o",
                            f"lowerdir={DATA.parent},upperdir={upper},workdir={work}", DATA.parent], check=True)
            DATA.mkdir()
            if args.action == "continue":
                subprocess.run(["mount", "--bind", writeback, args.data], check=True)
        mount_readonly(image, DATA)
        env = dict(os.environ, _UAEA_CAPSULE_STAGE="mounted")
        os.execvpe(DROP[0], DROP + [sys.executable, "-B", str(HERE), *sys.argv[1:]], env)
    require(not stage, "Unknown internal stage")
    args_base = [sys.executable, "-B", str(HERE), *sys.argv[1:]]
    env = dict(os.environ, _UAEA_CAPSULE_STAGE="setup", PYTHONDONTWRITEBYTECODE="1")
    if args.action == "build":
        with lease(DATA, exclusive=True):
            env["_UAEA_CAPSULE_IMAGE"] = str(DATA)
            subprocess.run(NS + args_base, env=env, check=True)
        return
    package = args.package.resolve(strict=True)
    separate(DATA, package)
    manifest = get_manifest(package)
    if args.action == "continue":
        require(args.data.is_absolute() and args.data.resolve() == args.data, "Use an absolute, non-symlink successor DATA")
        separate(DATA, args.data)
        separate(package, args.data)
        args.data.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="uaea-capsule-") as t:
        image = Path(t) / "image"
        expand(package, manifest, image)
        env["_UAEA_CAPSULE_IMAGE"] = str(image)
        # Terminal Ctrl+C reaches the foreground pilot as usual. The waiting pack reader must
        # allow Daily to seal its interrupted turn and release its own Native process group.
        with subprocess.Popen(NS + args_base, env=env) as child:
            prior = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                returncode = child.wait()
            finally:
                signal.signal(signal.SIGINT, prior)
        raise SystemExit(returncode)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit("Capsule stopped: " + str(exc))

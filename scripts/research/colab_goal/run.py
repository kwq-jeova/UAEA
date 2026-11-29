"""Run an isolated research Thread; the Harness owns every tool and model step."""
import argparse
from functools import partial
import json
import pickle
from pathlib import Path
import shutil
import signal

from .preflight import HOT, checked_name, hot_path, package_preflight, profile, require, sha
from .service import atomic_json, check_ready
from research.goal_view_condition import verify_captured_turn
from research.continuity_checks import checked_delivery, started_turn_id
from research.daily.daily_capture import CaptureSession, Budget
from research.daily.upstream_delivery import UpstreamDelivery
from research.daily.daily_checkpoints import TurnCheckpointFiles, json_bytes
from research.daily.input_binding import verify_input_bindings


class CloudInterrupted(BaseException):
    """Escape the interactive REPL wait prompt and seal the interrupted batch."""


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def score_turn(messages, thread, start_id, folder, request_id):
    native = checked_delivery(messages, thread, started_turn_id(messages, start_id))
    evidence = UpstreamDelivery()
    folder = folder / request_id
    meta = json.loads((folder / "capture.json").read_text())
    require(meta["finished_callback"] and all(not meta[k]["limit_hit"] and not meta[k]["error"]
            and meta[k]["total"] == meta[k]["stored"] for k in ("upstream", "downstream")),
            "Incomplete SSE evidence")
    for line in (folder / "upstream.sse").read_bytes().splitlines():
        if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]"):
            evidence.observe(request_id, json.loads(line[5:]))
    return evidence.classify(native, request_id)


def load_plan(path):
    root = hot_path(path).parent
    plan = json.loads(path.read_text())
    require(isinstance(plan, dict) and set(plan) <= {"messages", "materials"}, "Unexpected plan")
    messages = plan.get("messages")
    require(isinstance(messages, list) and 1 <= len(messages) <= 32 and
            all(isinstance(m, str) and 0 < len(m.strip()) <= 32768 and not m.lstrip().startswith("/")
                for m in messages), "Expected plain, bounded user messages")
    materials = plan.get("materials", [])
    require(isinstance(materials, list) and len(materials) <= 32 and len(set(materials)) == len(materials),
            "Invalid materials list")
    for name in materials:
        require(isinstance(name, str) and Path(name).name == name and not name.startswith(".")
                and Path(name).suffix in (".md", ".txt") and name != "README.md", "Invalid material name")
        p = hot_path(root / name)
        require(p.is_file() and p.stat().st_size <= 1048576, "Invalid material file")
    return plan


def checkpoint(writer, app, store, snapshot, delivery):
    thread = app.thread_id
    host = app.semantic_state.delegate._state_for(thread)
    inputs = [r.to_dict() for r in host.runtime_objects.objects if r.object_type == "workflow_request_input"]
    count = verify_input_bindings(app.events_path, thread, inputs, full_state=True)
    files = [("host-state.pickle", pickle.dumps(host)),
             ("normalizer.pickle", pickle.dumps(app.semantic_state.delegate.normalizer)),
             ("semantic-calls.json", json_bytes(sorted(app.semantic_state.semantic_calls))),
             ("after-state.json", json_bytes({"snapshot": snapshot, "heads": store.heads(thread),
                     "versions": list(store.versions.values()), "view": store.view(thread)})),
             ("goal-journal.jsonl", store.path.read_bytes())]
    writer.publish(files, lambda: {"thread": thread, "verified_registered_inputs": count,
                        "delivery_complete": delivery["delivery_complete"], "resume_eligible": False,
                        "basis": "Host boundary snapshot; independent Native resume requires separate verification"})


def handshake_only():
    raise ValueError("Provider inference is disabled during the CPU handshake")


def run(args):
    cfg = profile(args.profile)
    package = package_preflight(args.archive, args.package_root)
    from .capture import CloudBridge
    from research.goal_continuity_session import app_for, ContinuityJournal, close_with_receipt
    batch = checked_name(args.batch)
    out = hot_path(HOT / "active_run" / batch)
    service = hot_path(HOT / "services" / batch)
    plan = None if args.handshake else load_plan(args.plan)
    admit = partial(check_ready, service, batch, cfg) if plan else handshake_only
    if plan:
        admit()
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    status = dict(batch=batch, arm=args.arm, mode="handshake" if args.handshake else "research",
                  outcome="interrupted", turns=[], profile=cfg, package=package)
    atomic_json(out / "run-status.json", status)
    from .preflight import HERE
    atomic_json(out / "cloud-source-sha256.json", {p.name: sha(p) for p in sorted(HERE.iterdir())
                if p.is_file() and p.suffix in {".py", ".sh", ".json"}})
    tape = CaptureSession(out / "streams", Budget())
    cleanup = None
    try:
        with ContinuityJournal(out / "goal", create=True) as store:
            factory = partial(CloudBridge, arm=args.arm, cfg=cfg, admission=admit, stream_observer=tape)
            workspace = out / "adapter/sandbox"
            app = app_for(store, out, workspace, cfg["base_url"], cfg["turn_timeout_seconds"],
                          model=cfg["model"], codex=Path(package["binary"]), research_isolation=True,
                          bridge_factory=factory, research_package=package)
            try:
                require({t["name"] for t in app.adapter.dynamic_tools()} == {"goal_hypothesis", "read_section"},
                        "Unexpected cloud tool catalogue")
                if plan:
                    atomic_json(out / "plan.json", plan)
                    for name in plan.get("materials", []):
                        shutil.copyfile(args.plan.parent / name, workspace / name)
                    app.research_fixture_files = sorted(p.name for p in workspace.iterdir())
                    atomic_json(out / "service-start.json", admit())
                    shutil.copyfile(service / "launch.json", out / "service-launch.json")
                app.start()
                status["thread"] = app.thread_id
                if not plan:
                    require(not app._history_bridge.failure and app._history_bridge.request_count == 0,
                            "Unexpected provider traffic during handshake")
                if plan:
                    writer = TurnCheckpointFiles(out)
                    for i, text in enumerate(plan["messages"], 1):
                        before = len(rows(app.events_path))
                        audit_file = out / "model-http-audit.jsonl"
                        prior = len(rows(audit_file)) if audit_file.exists() else 0
                        start_id = app._request_id
                        app.run_turn(text)
                        admit()
                        audit = rows(audit_file)[prior:]
                        prepared = [r for r in audit if r["event"] == "request_prepared"]
                        require(prepared and not app._history_bridge.failure, "No valid model exchange")
                        native = [r["message"] for r in rows(app.events_path)[before:] if "message" in r]
                        delivery = score_turn(native, app.thread_id, start_id, tape.root, prepared[-1]["request_id"])
                        snapshot = app.semantic_state.snapshot(app.thread_id)
                        atomic_json(out / f"turn-{i}-goal.json", store.view(app.thread_id))
                        status["turns"].append(delivery)
                        atomic_json(out / "run-status.json", status)
                        checkpoint(writer, app, store, snapshot, delivery)
                        require(delivery["delivery_complete"], "Turn did not produce a complete answer")
                    atomic_json(out / "service-end.json", admit())
            finally:
                process = app.process
                try:
                    cleanup = close_with_receipt(app, process, None)
                    if process is None:
                        cleanup["process_group_state"] = "not_started"
                    atomic_json(out / "cleanup.json", cleanup)
                finally:
                    if process is not None:
                        for pipe in (process.stdout, process.stderr):
                            if pipe and not pipe.closed:
                                pipe.close()
                store.reload()
                status["journal_sha256"] = sha(store.path)
                status["sources"] = {source: store.source_status(source) for source in store.origins}
                status["candidate_versions"] = list(store.versions)
                require(all(v == "original_native_prefix_verified" for v in status["sources"].values()),
                        "Unverified Goal origin")
            require(cleanup["process_group_state"] == "absent", "Harness shutdown unconfirmed")
        if plan:
            require(not tape.skipped, "SSE capture request limit reached")
            for current in tape.states.values():
                meta = json.loads((current["folder"] / "capture.json").read_text())
                require(meta["finished_callback"] and all(not meta[k]["error"] and not meta[k]["limit_hit"]
                        for k in ("upstream", "downstream")), "SSE capture incomplete")
            proofs = verify_captured_turn(out, args.arm)
            atomic_json(out / "verified-wire.json", proofs)
            require(all(p["valid"] for p in proofs), "Outbound evidence incomplete")
        status["outcome"] = "complete"
    except BaseException as exc:
        status.update(outcome="interrupted" if isinstance(exc, (KeyboardInterrupt, CloudInterrupted)) else "failed",
                      error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        tape.close()
        status["closed"] = bool(cleanup and cleanup["process_group_state"] in ("absent", "not_started"))
        atomic_json(out / "run-status.json", status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--package-root", required=True, type=Path)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--arm", choices=("on", "off"), default="on")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--handshake", action="store_true")
    mode.add_argument("--plan", type=Path)
    args = parser.parse_args()

    def stop(signum, frame):
        raise CloudInterrupted(signal.Signals(signum).name)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    try:
        run(args)
    except CloudInterrupted as exc:
        parser.exit(130, f"Cloud batch interrupted: {exc}\n")


if __name__ == "__main__":
    main()

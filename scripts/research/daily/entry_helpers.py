"""Select a completed tip or verify a sealed interruption for an operator-initiated successor."""
from pathlib import Path
import json
import hashlib
import shutil
import sqlite3

def read(path):
    return json.loads(path.read_text(encoding="utf-8"))

def _file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


BRANCH_ORIGIN_FILE = "branch-origin.json"
BRANCH_ORIGIN_SCHEMA = "uaea.daily_branch_origin.v1"


def verify_branch_source(source, inspect):
    """Verify an external checkpoint is sealed, completed, and eligible for read-only branching."""
    root = Path(source).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Branch source checkpoint directory missing")
    resume_path = root / "resume-manifest.json"
    latest_path = root / "latest-checkpoint.json"
    resume = read(resume_path)
    if (resume.get("terminal_confirmed") is not True
            or resume.get("resume_eligible") is not True
            or resume.get("historical_call_cache_complete") is not True
            or not isinstance(resume.get("thread"), str) or not resume["thread"]):
        raise ValueError("Branch source checkpoint is not confirmed and resume-eligible")
    info = inspect(root)
    if (info.get("thread") != resume["thread"]
            or info.get("classification") != "completed"
            or info.get("complete_response_recorded") is not True
            or info.get("upstream_status") != "completed"):
        raise ValueError("Branch source checkpoint lacks a complete confirmed delivery")
    verify_native_origin(root)
    native_home = Path(resume["native_home"]).resolve(strict=True)
    native_proof = native_home.parent / "native-copy-proof.json"
    return {
        "schema": BRANCH_ORIGIN_SCHEMA,
        "source": str(root),
        "thread": info["thread"],
        "turn": info.get("turn"),
        "resume_manifest_sha256": _file_hash(resume_path),
        "latest_checkpoint_sha256": _file_hash(latest_path),
        "native_copy_proof_sha256": _file_hash(native_proof),
    }


def assert_empty_branch_target(home, branch_source):
    """Refuse branching into any profile that already has runs, pointers, review markers, or branch state."""
    target = Path(home).resolve()
    src = Path(branch_source).resolve(strict=True)
    if src == target or src.is_relative_to(target):
        raise ValueError("Branch source cannot reside inside target profile")
    for name in ("latest.json", "needs-review.json", BRANCH_ORIGIN_FILE):
        if (target / name).exists():
            raise ValueError(f"Target profile is not empty ({name} exists); refuse branching")
    for subdir in ("runs", "web-sources"):
        sub = target / subdir
        if sub.exists() and (not sub.is_dir() or any(sub.iterdir())):
            raise ValueError(f"Target profile already contains {subdir}; refuse branching")


def _collect_checkpoint_web_event_ids(source):
    """Collect every web access_event_id / source_event_id causally present up to `source`."""
    root = Path(source).resolve(strict=True)
    ids = set()

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("access_event_id", "source_event_id") and isinstance(v, str) and v:
                    ids.add(v)
                else:
                    walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    rpc = root / "host-rpc-results.jsonl"
    if rpc.is_file():
        for line in rpc.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            for item in (row.get("result") or {}).get("contentItems", []):
                txt = item.get("text")
                if isinstance(txt, str) and txt.startswith("{"):
                    try:
                        walk(json.loads(txt))
                    except ValueError:
                        pass
    traj = root / "execution-contract.trajectory.jsonl"
    if traj.is_file():
        for line in traj.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("event_type") == "OBSERVATION":
                walk((row.get("payload") or {}).get("execution_observation"))
    after = root / "after-state.json"
    if after.is_file():
        walk(read(after))
    return ids


def _rewrite_snapshot_refs(obj, src_snap_str, dst_snap_str, orig_ref, new_ref):
    if isinstance(obj, dict):
        return {k: _rewrite_snapshot_refs(v, src_snap_str, dst_snap_str, orig_ref, new_ref) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rewrite_snapshot_refs(v, src_snap_str, dst_snap_str, orig_ref, new_ref) for v in obj]
    if isinstance(obj, str):
        if orig_ref and obj == orig_ref:
            return new_ref
        if obj.startswith(src_snap_str + "/"):
            return dst_snap_str + obj[len(src_snap_str):]
    return obj


def clone_branch_web_sources(home, branch_source):
    """Clone source profile's web-sources/ up to `branch_source` (strictly read-only on source)."""
    src_ckpt = Path(branch_source).resolve(strict=True)
    src_web = src_ckpt.parent.parent / "web-sources"
    src_db = src_web / "source.sqlite"
    allowed_ids = _collect_checkpoint_web_event_ids(src_ckpt)
    if not src_db.is_file():
        if allowed_ids:
            raise ValueError("Branch checkpoint references web sources but source.sqlite is missing")
        return {"cloned_events": 0, "cloned_sources": 0, "copied_snapshots": 0}
    if not allowed_ids:
        return {"cloned_events": 0, "cloned_sources": 0, "copied_snapshots": 0}

    dst_web = Path(home).resolve() / "web-sources"
    dst_snapshots = dst_web / "snapshots"
    if dst_web.exists() and any(dst_web.iterdir()):
        raise ValueError("Target web-sources directory is not empty; refuse cloning")

    src_snapshots = (src_web / "snapshots").resolve()
    src_snap_str = str(src_snapshots)
    dst_snap_str = str(dst_snapshots.resolve())
    created_dst_web = not dst_web.exists()

    try:
        src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
        src_conn.row_factory = sqlite3.Row
        try:
            ddl_rows = src_conn.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'trigger' THEN 2 ELSE 3 END, name"
            ).fetchall()
            placeholders = ",".join("?" for _ in allowed_ids)
            id_params = sorted(allowed_ids)
            ev_rows = src_conn.execute(
                f"SELECT * FROM web_access_events WHERE access_event_id IN ({placeholders}) ORDER BY rowid",
                id_params,
            ).fetchall()
            if not ev_rows:
                return {"cloned_events": 0, "cloned_sources": 0, "copied_snapshots": 0}
            ws_ids = sorted({r["web_source_id"] for r in ev_rows})
            ws_placeholders = ",".join("?" for _ in ws_ids)
            ws_by_id = {
                r["web_source_id"]: dict(r)
                for r in src_conn.execute(
                    f"SELECT * FROM web_sources WHERE web_source_id IN ({ws_placeholders}) ORDER BY rowid",
                    ws_ids,
                ).fetchall()
            }
            meta_rows = src_conn.execute("SELECT key, value FROM prototype_metadata ORDER BY rowid").fetchall()
            evref_rows = src_conn.execute(
                f"SELECT * FROM evidence_references WHERE source_event_id IN ({placeholders}) ORDER BY rowid",
                id_params,
            ).fetchall()
            srcrec_rows = src_conn.execute(
                f"SELECT * FROM source_records WHERE source_event_id IN ({placeholders}) ORDER BY rowid",
                id_params,
            ).fetchall()
        finally:
            src_conn.close()

        dst_snapshots.mkdir(parents=True, exist_ok=True)
        copied_snapshots = 0
        remapped_events = []
        events_by_ws = {}

        for row in ev_rows:
            ev = dict(row)
            raw = json.loads(ev["raw_json"]) if ev.get("raw_json") else {}
            meta = json.loads(ev["metadata_json"]) if ev.get("metadata_json") else {}
            orig_ref = (raw.get("content_ref_resolved") if isinstance(raw, dict) else None) or ev.get("content_ref") or ""
            new_ref = ""
            if orig_ref:
                src_file = Path(orig_ref)
                if not src_file.is_absolute():
                    src_file = src_snapshots / src_file
                src_file = src_file.resolve(strict=True)
                if not src_file.is_relative_to(src_snapshots) or not src_file.is_file():
                    raise ValueError(f"Snapshot outside source snapshot root or missing: {ev['access_event_id']}")
                expected_sha = ev.get("content_sha256") or ""
                if expected_sha and _file_hash(src_file) != expected_sha:
                    raise ValueError(f"Source snapshot SHA-256 mismatch for {ev['access_event_id']}")
                rel = src_file.relative_to(src_snapshots)
                dst_file = (dst_snapshots / rel).resolve()
                if not dst_file.is_relative_to(dst_snapshots.resolve()):
                    raise ValueError(f"Invalid relative snapshot path for {ev['access_event_id']}")
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                if not dst_file.exists():
                    shutil.copyfile(src_file, dst_file)
                    copied_snapshots += 1
                if expected_sha and _file_hash(dst_file) != expected_sha:
                    raise ValueError(f"Cloned snapshot SHA-256 verification failed for {ev['access_event_id']}")
                new_ref = str(dst_file)
                ev["content_ref"] = new_ref
                if isinstance(raw, dict):
                    raw = _rewrite_snapshot_refs(raw, src_snap_str, dst_snap_str, orig_ref, new_ref)
                    if "content_ref" in raw and raw["content_ref"]:
                        raw["content_ref"] = new_ref
                    raw["content_ref_resolved"] = new_ref
                if isinstance(meta, dict):
                    meta = _rewrite_snapshot_refs(meta, src_snap_str, dst_snap_str, orig_ref, new_ref)
                ev["raw_json"] = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
                ev["metadata_json"] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
            remapped_events.append(ev)
            events_by_ws.setdefault(ev["web_source_id"], []).append(ev)

        # Reconstruct web_sources strictly from cloned events up to the checkpoint cutoff
        # so post-checkpoint fetches of the same URL never leak into latest_* columns.
        rebuilt_sources = []
        for ws_id in ws_ids:
            base_ws = ws_by_id.get(ws_id)
            if base_ws is None:
                raise ValueError(f"Missing web_sources parent row for {ws_id}")
            ws_evs = sorted(events_by_ws[ws_id], key=lambda e: e["accessed_at"])
            first_ev, last_ev = ws_evs[0], ws_evs[-1]
            ws = dict(base_ws)
            ws["title"] = last_ev["title"]
            ws["source_type"] = last_ev["source_type"]
            ws["source_provenance"] = last_ev["source_provenance"]
            ws["first_accessed_at"] = first_ev["accessed_at"]
            ws["last_accessed_at"] = last_ev["accessed_at"]
            ws["latest_access_status"] = last_ev["access_status"]
            ws["latest_content_ref"] = last_ev["content_ref"]
            ws["latest_content_sha256"] = last_ev["content_sha256"]
            ws["latest_content_bytes"] = last_ev["content_bytes"]
            ws["latest_content_chars"] = last_ev["content_chars"]
            ws["metadata_json"] = last_ev["metadata_json"]
            ws["raw_json"] = last_ev["raw_json"]
            rebuilt_sources.append(ws)

        tmp_db = dst_web / "source.sqlite.tmp"
        if tmp_db.exists():
            tmp_db.unlink()
        dst_conn = sqlite3.connect(tmp_db)
        try:
            dst_conn.execute("PRAGMA foreign_keys = ON")
            for ddl in ddl_rows:
                dst_conn.execute(ddl["sql"])
            if meta_rows:
                dst_conn.executemany(
                    "INSERT INTO prototype_metadata (key, value) VALUES (?, ?)",
                    [(r["key"], r["value"]) for r in meta_rows],
                )
            if rebuilt_sources:
                cols = list(rebuilt_sources[0].keys())
                dst_conn.executemany(
                    f"INSERT INTO web_sources ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [[ws[c] for c in cols] for ws in rebuilt_sources],
                )
            ev_cols = list(remapped_events[0].keys())
            dst_conn.executemany(
                f"INSERT INTO web_access_events ({','.join(ev_cols)}) VALUES ({','.join('?' for _ in ev_cols)})",
                [[ev[c] for c in ev_cols] for ev in remapped_events],
            )
            for tbl, rows_list in (("evidence_references", evref_rows), ("source_records", srcrec_rows)):
                if rows_list:
                    r0 = dict(rows_list[0])
                    cols = list(r0.keys())
                    remapped_rows = []
                    for r in rows_list:
                        d = dict(r)
                        if d.get("raw_json"):
                            d["raw_json"] = json.dumps(
                                _rewrite_snapshot_refs(json.loads(d["raw_json"]), src_snap_str, dst_snap_str, "", ""),
                                ensure_ascii=False, separators=(",", ":"),
                            )
                        remapped_rows.append([d[c] for c in cols])
                    dst_conn.executemany(
                        f"INSERT INTO {tbl} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                        remapped_rows,
                    )
            dst_conn.commit()
        finally:
            dst_conn.close()
        tmp_db.replace(dst_web / "source.sqlite")
        return {
            "cloned_events": len(remapped_events),
            "cloned_sources": len(rebuilt_sources),
            "copied_snapshots": copied_snapshots,
        }
    except BaseException:
        if created_dst_web and dst_web.exists():
            shutil.rmtree(dst_web, ignore_errors=True)
        else:
            tmp_db = dst_web / "source.sqlite.tmp"
            if tmp_db.exists():
                tmp_db.unlink()
        raise


def write_branch_origin(home, origin):
    """Atomically persist read-only branch provenance for a freshly branched profile."""
    target = Path(home) / BRANCH_ORIGIN_FILE
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(origin, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)


def load_branch_origin(home, inspect, *, expected_thread=None):
    """Load and re-verify recorded read-only branch origin, if this profile was branched."""
    path = Path(home) / BRANCH_ORIGIN_FILE
    if not path.exists():
        return None
    meta = read(path)
    if meta.get("schema") != BRANCH_ORIGIN_SCHEMA or not isinstance(meta.get("source"), str):
        raise ValueError("Invalid branch-origin.json schema")
    src = Path(meta["source"]).resolve(strict=True)
    target = Path(home).resolve()
    if src == target or src.is_relative_to(target):
        raise ValueError("Recorded branch origin points inside this profile")
    verified = verify_branch_source(src, inspect)
    for field in ("source", "thread", "turn", "resume_manifest_sha256",
                  "latest_checkpoint_sha256", "native_copy_proof_sha256"):
        if meta.get(field) != verified.get(field):
            raise ValueError(f"Recorded branch origin disagrees with verified source ({field})")
    if expected_thread is not None and verified["thread"] != expected_thread:
        raise ValueError("Branch origin thread mismatch")
    return verified


def verify_native_origin(run):
    # A previous same-Thread seal can pass a Thread-only check while omitting the latest turn.
    home = Path(read(run / "resume-manifest.json")["native_home"]).resolve(strict=True)
    proof = read(home.parent / "native-copy-proof.json")
    copy = Path(proof["rollout_copy"]).resolve(strict=True)
    relative = copy.relative_to(home)
    original = Path(proof["rollout_original"]).resolve(strict=True)
    if original != (run / "codex-home" / relative).resolve(strict=True):
        raise ValueError("Native seal belongs to another source run")
    if _file_hash(original) != proof["rollout_sha256"]:
        raise ValueError("Sealed Native rollout differs from this run's original")
    # inspect() already checked this exact copy against the recorded seal digest.


def previous(home, inspect):
    runs = (home / "runs").resolve()
    known = set(runs.iterdir()) if runs.is_dir() else set()
    latest = home / "latest.json"
    if not latest.exists():
        if known:
            raise ValueError("Missing latest pointer for nonempty profile; original runs retained")
        if (home / BRANCH_ORIGIN_FILE).exists():
            raise ValueError("Orphan branch-origin.json without runs; review required")
        return None
    pointer = read(latest)
    source = Path(pointer["checkpoint"]).resolve(strict=True)
    if source.parent != runs or source not in known:
        raise ValueError("Pointer outside this profile's runs")
    branch_origin = load_branch_origin(home, inspect, expected_thread=pointer["thread"])
    _chain(runs, source, pointer["thread"], branch_origin=branch_origin, inspect=inspect)
    info = inspect(source)
    if (info["thread"] != pointer["thread"] or info["classification"] != "completed"
            or info["complete_response_recorded"] is not True or info["upstream_status"] != "completed"):
        raise ValueError("Selected checkpoint lacks a complete delivery for this Thread")
    verify_native_origin(source)
    return source


def _verify_quarantined_side_runs(leftover, chain_set, branch_source, thread, inspect):
    """Permit only strictly verified quarantined negative side-branches (TEXT_ONLY / PREAMBLE / OUTAGE)."""
    from daily_delivery_check import DEGENERATE, OUTAGE, OUTAGE_CLASS, PREAMBLE, REASON, STAGE, verify_text_only_source
    quarantined_reasons = (REASON, PREAMBLE, OUTAGE)
    # Every leftover node must have an unbroken parent path back to the verified chain/branch_origin,
    # and every tip (a leftover node with no leftover child) must be a verified quarantined TEXT_ONLY run.
    parents = {}
    children = {n: [] for n in leftover}
    for node in leftover:
        if not node.is_dir() or not (node / "restore-proof.json").is_file() or not (node / "result.json").is_file():
            raise ValueError("Unaccounted run(s) after selected checkpoint; review required")
        anc = read(node / "restore-proof.json")
        if anc.get("thread") != thread or anc.get("fresh") is not False or anc.get("source") in ("None", None):
            raise ValueError("Unaccounted run(s) after selected checkpoint; review required")
        parent = Path(anc["source"]).resolve(strict=True)
        if parent not in chain_set and parent not in leftover and (branch_source is None or parent != branch_source):
            raise ValueError("Unaccounted run(s) after selected checkpoint; review required")
        parents[node] = parent
        if parent in children:
            children[parent].append(node)
    for node in leftover:
        seen = set()
        cur = node
        while cur in leftover:
            if cur in seen:
                raise ValueError("Cyclic quarantined run ancestry")
            seen.add(cur)
            cur = parents[cur]
        if cur not in chain_set and (branch_source is None or cur != branch_source):
            raise ValueError("Unaccounted run(s) after selected checkpoint; review required")
        res_obj = read(node / "result.json")
        reason = res_obj.get("reason")
        is_tip = not children[node]
        if is_tip and reason not in quarantined_reasons and res_obj.get("classification") != OUTAGE_CLASS:
            raise ValueError("Unaccounted run(s) after selected checkpoint; review required")
        if inspect is not None:
            inspect(node)
        verify_native_origin(node)
        if reason in (REASON, STAGE, DEGENERATE, PREAMBLE) or (reason == OUTAGE and res_obj.get("terminal") == "completed"):
            verify_text_only_source(node, thread)
        else:
            _verify_request_stop(node, thread)


def _chain(runs, source, thread, *, branch_origin=None, inspect=None):
    known = set(runs.iterdir())
    # A valid old checkpoint can still be stale. Only accept one unbroken chain
    # (plus any strictly verified quarantined unexecuted_web_call_text negative runs).
    chain = []
    node = source
    branch_source = Path(branch_origin["source"]).resolve(strict=True) if branch_origin else None
    reached_branch = False
    while node in known:
        known.remove(node)
        chain.append(node)
        ancestry = read(node / "restore-proof.json")
        if ancestry.get("thread") != thread:
            raise ValueError("Thread mismatch in profile ancestry")
        if ancestry["fresh"] and ancestry.get("source") in ("None",None):
            if branch_source is not None:
                raise ValueError("Branched profile root cannot claim fresh origin")
            break
        parent = Path(ancestry["source"]).resolve(strict=True)
        if branch_source is not None and parent == branch_source:
            if ancestry.get("fresh") is not False:
                raise ValueError("Branched profile root must record fresh=False")
            reached_branch = True
            break
        node = parent
        if node not in known:
            raise ValueError("Foreign, missing, or cyclic parent in profile ancestry")
    if branch_source is not None and not reached_branch:
        raise ValueError("Branched profile ancestry does not reach recorded branch origin")
    if known:
        _verify_quarantined_side_runs(known, set(chain), branch_source, thread, inspect)
    return chain


def reviewed_budget_source(home, inspect):
    """Admit only a new interactive input after a verified, clean request-limit stop."""
    marker = read(home / "needs-review.json")
    runs = (home / "runs").resolve(strict=True)
    source = Path(marker["attempt"]).resolve(strict=True)
    if source.parent != runs or not source.is_dir():
        raise ValueError("Review marker points outside this profile")
    outcome = read(source / "entry-outcome.json")
    if any(marker.get(k) != v for k, v in outcome.items()):
        raise ValueError("Review marker disagrees with recorded outcome")
    thread = read(source / "result.json")["thread"]
    branch_origin = load_branch_origin(home, inspect, expected_thread=thread)
    chain = _chain(runs, source, thread, branch_origin=branch_origin, inspect=inspect)
    pointer = read(home / "latest.json") if (home / "latest.json").exists() else None
    completed = Path(pointer["checkpoint"]).resolve(strict=True) if pointer else None
    if pointer and (pointer["thread"] != thread or completed not in chain[1:]):
        raise ValueError("Stopped tip is not a successor of the completed pointer")
    from daily_delivery_check import DEGENERATE, OUTAGE, OUTAGE_CLASS, PREAMBLE, REASON, STAGE, verify_text_only_source
    quarantined_reasons = (REASON, PREAMBLE, OUTAGE)
    for node in chain:
        info = inspect(node)
        verify_native_origin(node)
        if node == completed:
            if info['complete_response_recorded'] is not True or info['upstream_status'] != 'completed' or info['classification'] != 'completed':
                raise ValueError("Invalid completed parent of budget stop")
            break
        node_res = read(node / "result.json")
        is_upstream_incomplete = (
            node_res.get("classification") == "task_incomplete"
            and node_res.get("terminal") == "completed"
            and (
                node_res.get("reason") in ("task_incomplete", "upstream_incomplete")
                or (node_res.get("delivery_validation") or {}).get("reason") == "upstream_incomplete"
            )
        )
        if node_res.get("reason") in (REASON, STAGE, DEGENERATE, PREAMBLE) or (node_res.get("reason") == OUTAGE and node_res.get("terminal") == "completed") or is_upstream_incomplete:
            verify_text_only_source(node, thread)
        else:
            _verify_request_stop(node, thread)
    # Track A Layer 3 Rollout Quarantine: never continue directly from unexecuted_web_call_text,
    # unexecuted_action_preamble, or external_web_outage. Retain the failed turn in runs/ as
    # an immutable negative record, and re-bind continuation to clean latest.json (or fail closed).
    src_res = read(source / "result.json")
    src_reason = src_res.get("reason")
    if src_reason in quarantined_reasons or src_res.get("classification") == OUTAGE_CLASS:
        if completed is not None:
            return completed
        hint = (f" Clean branch origin: {branch_origin['source']}" if branch_origin else "")
        label = src_reason or src_res.get("classification")
        raise ValueError(
            f"Quarantined {label} run ({source.name}) cannot be continued and no clean latest.json exists; "
            f"start a clean branch with --from <clean_checkpoint>.{hint}"
        )
    return source


def _validated_admitted_sets(budget, expected_ordinary):
    cfg = budget.get("config") or {}
    max_comp = cfg.get("max_compaction_requests", 0)
    if type(max_comp) is not int or max_comp < 0:
        raise ValueError("Invalid max_compaction_requests in recorded config")
    req_ids = list(budget.get("request_ids", []))
    comp_ids = list(budget.get("compaction_request_ids", []))
    if (len(req_ids) != expected_ordinary or len(set(req_ids)) != expected_ordinary
            or len(comp_ids) > max_comp or len(set(comp_ids)) != len(comp_ids)
            or (set(req_ids) & set(comp_ids))):
        raise ValueError("Recorded request/compaction IDs disagree with budget limits")
    total = expected_ordinary + len(comp_ids)
    if sorted(req_ids + comp_ids) != sorted(f"provider-{i}" for i in range(1, total + 1)):
        raise ValueError("Recorded provider IDs are not contiguous admissions")
    return set(req_ids), set(comp_ids), total


def verify_request_limit(budget, events, http):
    """Corroborate a clean request-limit stop against admissions and sealed wire records."""
    cap = budget["config"]["max_requests"]
    decision = budget["terminal"]
    admissions = [row for row in events if row.get("event") == "request_admission"]
    if type(cap) is not int or cap < 1:
        raise ValueError("Missing request-limit admission or rejection")
    req_set, comp_set, total = _validated_admitted_sets(budget, cap)
    if len(admissions) <= total:
        raise ValueError("Missing request-limit admission or rejection")
    prepared = [r.get("request_id") for r in http if r.get("event") == "request_prepared"]
    if (len(prepared) != total or not all(isinstance(r, str) and r for r in prepared)
            or len(set(prepared)) != total or decision != budget["first_terminal"]
            or decision.get("action") != "stop" or decision.get("status") != "budget_stop"
            or decision.get("reason") != "request_limit" or decision.get("request_count") != cap
            or decision.get("request_allowed") is not False):
        raise ValueError("Request-limit decision disagrees with sealed request count")
    ordinary_seen = 0
    for i, row in enumerate(admissions, 1):
        d = row["decision"]
        if row.get("attempt") != i:
            raise ValueError("Request-limit admission sequence disagrees with decision")
        pid = f"provider-{i}"
        if i <= total:
            if pid in comp_set:
                if (d.get("request_allowed") is not True or d.get("reason") != "compaction_request_admitted"
                        or d.get("action") != "continue" or d.get("request_count") != ordinary_seen):
                    raise ValueError("Request-limit compaction admission disagrees with decision")
            elif pid in req_set:
                ordinary_seen += 1
                if (d.get("request_allowed") is not True or d.get("reason") != "request_admitted"
                        or d.get("action") != "continue" or d.get("request_count") != ordinary_seen):
                    raise ValueError("Request-limit admission sequence disagrees with decision")
            else:
                raise ValueError("Request-limit admission identity mismatch")
        elif d != decision:
            raise ValueError("Request-limit admission sequence disagrees with decision")


def verify_hard_time_limit(budget, events, http):
    """Corroborate a clean hard-time-limit stop against the turn's own recorded config and sealed records."""
    cfg = budget.get("config") or {}
    hard = cfg.get("hard_seconds")
    cap = cfg.get("max_requests")
    decision = budget.get("terminal")
    if (isinstance(hard, bool) or not isinstance(hard, (int, float)) or hard <= 0
            or type(cap) is not int or cap < 1
            or not isinstance(decision, dict) or decision != budget.get("first_terminal")
            or decision.get("action") != "stop" or decision.get("status") != "budget_stop"
            or decision.get("reason") != "hard_time_limit"
            or decision.get("request_allowed") is not False
            or decision.get("completed_observed") is not False):
        raise ValueError("Hard-time-limit decision disagrees with recorded budget state")
    dec_elapsed = decision.get("elapsed")
    snap_elapsed = budget.get("elapsed")
    if (isinstance(dec_elapsed, bool) or not isinstance(dec_elapsed, (int, float)) or dec_elapsed < hard
            or isinstance(snap_elapsed, bool) or not isinstance(snap_elapsed, (int, float)) or snap_elapsed < dec_elapsed):
        raise ValueError("Hard-time-limit elapsed time disagrees with recorded hard_seconds")
    count = decision.get("request_count")
    if type(count) is not int or not 0 <= count <= cap:
        raise ValueError("Hard-time-limit request count disagrees with recorded admissions")
    req_set, comp_set, total = _validated_admitted_sets(budget, count)
    prepared = [r.get("request_id") for r in http if r.get("event") == "request_prepared"]
    if (len(prepared) != total or not all(isinstance(r, str) and r for r in prepared)
            or len(set(prepared)) != total):
        raise ValueError("Hard-time-limit decision disagrees with sealed request count")
    admissions = [row for row in events if row.get("event") == "request_admission"]
    admitted = 0
    ordinary_seen = 0
    for i, row in enumerate(admissions, 1):
        d = row.get("decision") or {}
        if row.get("attempt") != i:
            raise ValueError("Hard-time-limit admission sequence out of order")
        pid = f"provider-{i}"
        if i <= total:
            if pid in comp_set:
                if (d.get("request_allowed") is not True or d.get("reason") != "compaction_request_admitted"
                        or d.get("action") != "continue" or d.get("request_count") != ordinary_seen):
                    raise ValueError("Hard-time-limit compaction admission disagrees with count")
            elif pid in req_set:
                ordinary_seen += 1
                if (d.get("request_allowed") is not True or d.get("reason") != "request_admitted"
                        or d.get("action") != "continue" or d.get("request_count") != ordinary_seen):
                    raise ValueError("Hard-time-limit admission record disagrees with count")
            else:
                raise ValueError("Hard-time-limit admission identity mismatch")
            admitted += 1
        elif d != decision:
            raise ValueError("Hard-time-limit post-stop admission disagrees with decision")
    if admitted != total or ordinary_seen != count:
        raise ValueError("Hard-time-limit admitted count disagrees with decision")
    if not any(row.get("event") in ("wait_boundary", "request_admission") and row.get("decision") == decision
               for row in events):
        raise ValueError("Missing recorded hard-time-limit stop event")


def _verify_external_interrupt_budget(budget, events, http):
    cfg = budget.get("config") or {}
    cap = cfg.get("max_requests")
    req_ids = list(budget.get("request_ids", []))
    if type(cap) is not int or cap < 1 or not 0 <= len(req_ids) <= cap:
        raise ValueError("External-interrupt request count disagrees with recorded budget config")
    _req_set, _comp_set, total = _validated_admitted_sets(budget, len(req_ids))
    prepared = [r.get("request_id") for r in http if r.get("event") == "request_prepared"]
    if (len(prepared) != total or not all(isinstance(r, str) and r for r in prepared)
            or len(set(prepared)) != total):
        raise ValueError("External-interrupt admitted count disagrees with sealed HTTP requests")


def _verify_request_stop(node, thread):
    from research.continuity_checks import build_call_cache
    from daily_delivery_check import OUTAGE, OUTAGE_CLASS, closing_envelope
    from input_binding import verify_input_bindings
    outcome = read(node / "entry-outcome.json")
    result = read(node / "result.json")
    resume_manifest = read(node / "resume-manifest.json")
    reason = result.get("reason")
    classification = result.get("classification")
    is_external_interrupt = (classification == "external_interrupt" and isinstance(reason, str) and bool(reason))
    is_external_web_outage = (classification == OUTAGE_CLASS and reason == OUTAGE)
    expected_decision = {"REQUEST_BUDGET_NO_RETRY": "request_limit", "hard_time_limit": "hard_time_limit"}.get(reason)
    budget = read(node / "budget-policy-final.json")
    decision = budget.get("terminal") or {}
    if is_external_interrupt or is_external_web_outage:
        expected_cls = OUTAGE_CLASS if is_external_web_outage else "external_interrupt"
        allowed_terminals = ("interrupted", "failed") if is_external_web_outage else ("interrupted",)
        if (result.get("terminal") not in allowed_terminals or result.get("answers") != []
                or outcome.get("state_recoverable") is not True or outcome.get("delivery_complete") is not False
                or outcome.get("advance_allowed") is not False or outcome.get("entry_error")
                or outcome.get("classification") != expected_cls or outcome.get("stop_reason") != reason
                or resume_manifest.get("terminal_confirmed") is not True
                or resume_manifest.get("resume_eligible") is not True
                or resume_manifest.get("historical_call_cache_complete") is not True
                or resume_manifest.get("stop_reason") != reason):
            raise ValueError(f"{expected_cls} is not cleanly sealed and recoverable")
    elif (expected_decision is None
            or result.get("terminal") != "interrupted" or classification != "budget_stop"
            or result.get("answers") != []
            or outcome.get("state_recoverable") is not True or outcome.get("delivery_complete") is not False
            or outcome.get("advance_allowed") is not False or outcome.get("entry_error")
            or outcome.get("classification") != "budget_stop" or outcome.get("stop_reason") != reason
            or resume_manifest.get("stop_reason") != reason
            or decision.get("status") != "budget_stop" or decision.get("reason") != expected_decision):
        raise ValueError("Only a sealed request-limit, hard-time-limit, or clean external-interrupt stop is eligible")
    def rows(name):
        return [json.loads(s) for s in (node / name).read_text().splitlines()]
    events = rows("budget-events.jsonl")
    http = rows("model-http-audit.jsonl")
    if is_external_interrupt or is_external_web_outage:
        _verify_external_interrupt_budget(budget, events, http)
    elif reason == "hard_time_limit":
        verify_hard_time_limit(budget, events, http)
    else:
        verify_request_limit(budget, events, http)
    stops = [x["pending"]["turn_id"] for x in events
             if x.get("event") == "interrupt_existing_turn" and x.get("reason") == reason]
    if is_external_web_outage and not stops and result.get("turn") and any(
            x.get("event") == "external_web_outage" and x.get("reason") == OUTAGE for x in events):
        stops = [result["turn"]]
    if len(stops) != 1 or not stops[0]:
        raise ValueError("Missing unique interrupted Turn")
    native = rows("app-server-events.jsonl")
    terminals = [m["params"]["turn"]["status"] for row in native if (m := row.get("message", {})).get("method") == "turn/completed"
                 and m["params"].get("threadId") == thread and m["params"]["turn"]["id"] == stops[0]]
    texts = [m["params"]["item"]["content"] for row in native if (m := row.get("message", {})).get("method") == "item/completed"
             and m["params"].get("turnId") == stops[0] and m["params"].get("threadId") == thread
             and m["params"]["item"].get("type") == "userMessage"]
    expected_terms = (["interrupted"], ["failed"]) if is_external_web_outage else (["interrupted"],)
    if (terminals not in expected_terms or len(texts) != 1 or len(texts[0]) != 1
            or texts[0][0].get("type") != "text" or texts[0][0].get("text") != read(node / "input.json")["text"]):
        raise ValueError("Stopped turn or original operator input not verified")
    if is_external_interrupt:
        # Preserve Layer 3 rollout quarantine: refuse resuming an interrupted turn if any committed
        # assistant message in that turn leaked a raw <tool_call> block.
        for row in native:
            m = row.get("message", {})
            p = m.get("params") or {}
            item = p.get("item") or {}
            if (m.get("method") == "item/completed" and p.get("threadId") == thread
                    and p.get("turnId") == stops[0] and item.get("type") == "agentMessage"):
                msg_text = item.get("text") or ""
                if isinstance(msg_text, str) and closing_envelope(msg_text) is not None:
                    raise ValueError("Interrupted turn contains raw <tool_call> assistant tail; quarantined")
    inputs = read(node / "after-state.json")["snapshot"]["workflow_continuity"]["request_continuity"]["inputs"]
    verify_input_bindings(node / "app-server-events.jsonl", thread, inputs)
    receipts = rows("host-rpc-results.jsonl") if (node / "host-rpc-results.jsonl").exists() else []
    if any("result" not in entry for entry in build_call_cache(native, receipts).values()):
        raise ValueError("Historical tool call lacks a receipt")

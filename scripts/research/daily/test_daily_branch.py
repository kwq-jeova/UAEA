import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import entry_helpers
import pilot
import study
from daily_delivery_check import DEGENERATE
from research.check_checkpoint import inspect as inspect_checkpoint


def _tree_hashes(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _make_isolated_cpu_root(tmp: Path) -> Path:
    root = tmp / "isolated_root"
    root.mkdir()
    for name in ("plan.json", "actual-prior-tool-definition.json"):
        shutil.copyfile(BASE / name, root / name)
    return root


class DailyBranchTests(unittest.TestCase):
    def _run_cpu_turn(self, iso_root: Path, profile_home: Path, source, text: str, turn_name: str, *, max_requests: int | None = None):
        workspace = profile_home / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "index.md").write_text("# CPU protocol fixture\nThis is not a natural user Goal.\n", encoding="utf-8")
        out = profile_home / "runs" / turn_name
        limits = dict(study.P["limits"])
        if max_requests is not None:
            limits["provider_requests_per_turn"] = max_requests
        with patch.object(study, "B", iso_root), \
             patch.object(study, "CPU", True), \
             patch.object(study, "CPU_MODE", None), \
             patch.object(study, "CPU_RUN_NAME", "pilot-cpu-branchtest"), \
             patch.object(study, "PHASE", "human-input"), \
             patch.object(study, "ARM", "on"), \
             patch.object(study, "INPUT_ORIGIN", "cpu_fixture"), \
             patch.dict(study.P, {"source_root": str(workspace), "limits": limits}):
            result = study.run_from(source, out, text, None)
        resume = json.loads((out / "resume-manifest.json").read_text(encoding="utf-8"))
        outcome = pilot.classify_turn_outcome(result, resume)
        study.dump(out / "entry-outcome.json", outcome)
        return out, result, resume, outcome

    def test_end_to_end_readonly_branch_then_plain_continuation_and_tamper_guards(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            iso_root = _make_isolated_cpu_root(tmp)
            src_home = iso_root / "cpu-profiles" / "src_prof"
            dst_home = iso_root / "cpu-profiles" / "dst_cont"

            server = study.cpu_server()
            try:
                # 1. Produce a verified sealed Turn 1 in source profile.
                src_turn1, r1, m1, o1 = self._run_cpu_turn(
                    iso_root, src_home, None,
                    "CPU fixture only: establish source thread for branching.",
                    "turn-src-0001",
                )
                self.assertTrue(o1["advance_allowed"], (r1, m1, o1))
                (src_home / "latest.json").write_text(json.dumps({
                    "checkpoint": str(src_turn1), "thread": r1["thread"],
                    "state_recoverable": True, "delivery_complete": True,
                }), encoding="utf-8")
                src_snapshot_before = _tree_hashes(src_home)
                sealed_before = _tree_hashes(iso_root / "sealed")

                # 2. Validate read-only branch source & empty target, write branch-origin.json, run Turn 1 in dst_cont.
                origin = entry_helpers.verify_branch_source(src_turn1, inspect_checkpoint)
                self.assertEqual(origin["source"], str(src_turn1.resolve()))
                self.assertEqual(origin["thread"], r1["thread"])
                entry_helpers.assert_empty_branch_target(dst_home, origin["source"])
                dst_home.mkdir(parents=True, exist_ok=True)
                entry_helpers.write_branch_origin(dst_home, origin)

                # Orphan branch-origin.json with no runs MUST fail closed on previous().
                with self.assertRaisesRegex(ValueError, "Orphan branch-origin.json"):
                    entry_helpers.previous(dst_home, inspect_checkpoint)

                dst_turn1, br1, bm1, bo1 = self._run_cpu_turn(
                    iso_root, dst_home, src_turn1,
                    "CPU fixture only: first turn on branched profile.",
                    "turn-dst-0001",
                )
                self.assertTrue(bo1["advance_allowed"], (br1, bm1, bo1))
                self.assertEqual(br1["thread"], r1["thread"])
                rp1 = json.loads((dst_turn1 / "restore-proof.json").read_text(encoding="utf-8"))
                self.assertFalse(rp1["fresh"])
                self.assertEqual(Path(rp1["source"]).resolve(), src_turn1.resolve())
                self.assertTrue(rp1["full_Host_state_equal"])
                self.assertTrue(rp1["Journal_bytes_equal"])
                self.assertEqual(rp1["new_model_requests_during_restore"], 0)
                self.assertEqual(rp1["new_tool_dispatches_during_restore"], 0)
                (dst_home / "latest.json").write_text(json.dumps({
                    "checkpoint": str(dst_turn1), "thread": br1["thread"],
                    "state_recoverable": True, "delivery_complete": True,
                }), encoding="utf-8")

                # Source profile must remain 100% byte-identical (strictly read-only).
                self.assertEqual(_tree_hashes(src_home), src_snapshot_before)
                # Original sealed checkpoint files must remain untouched.
                for rel, h in sealed_before.items():
                    self.assertEqual(hashlib.sha256((iso_root / "sealed" / rel).read_bytes()).hexdigest(), h)

                # 3. Subsequent plain previous() (no --branch-from) resolves dst_turn1 and continues Turn 2 cleanly.
                resolved_prev = entry_helpers.previous(dst_home, inspect_checkpoint)
                self.assertEqual(resolved_prev, dst_turn1.resolve())

                dst_turn2, br2, bm2, bo2 = self._run_cpu_turn(
                    iso_root, dst_home, resolved_prev,
                    "CPU fixture only: second turn on branched profile via plain previous.",
                    "turn-dst-0002",
                )
                self.assertTrue(bo2["advance_allowed"], (br2, bm2, bo2))
                self.assertEqual(br2["thread"], r1["thread"])
                (dst_home / "latest.json").write_text(json.dumps({
                    "checkpoint": str(dst_turn2), "thread": br2["thread"],
                    "state_recoverable": True, "delivery_complete": True,
                }), encoding="utf-8")
                self.assertEqual(entry_helpers.previous(dst_home, inspect_checkpoint), dst_turn2.resolve())
                self.assertEqual(_tree_hashes(src_home), src_snapshot_before)

                # 4. Non-empty target profile refuses re-branching.
                with self.assertRaisesRegex(ValueError, "not empty"):
                    entry_helpers.assert_empty_branch_target(dst_home, origin["source"])

                # 5. Unaccounted extra run inside branched profile fails closed.
                stray = dst_home / "runs" / "turn-dst-stray"
                stray.mkdir()
                with self.assertRaisesRegex(ValueError, "Unaccounted run"):
                    entry_helpers.previous(dst_home, inspect_checkpoint)
                stray.rmdir()
                self.assertEqual(entry_helpers.previous(dst_home, inspect_checkpoint), dst_turn2.resolve())

                # 6. Tampering with branch-origin.json fails closed.
                bo_path = dst_home / "branch-origin.json"
                bo_backup = bo_path.read_bytes()
                tampered = json.loads(bo_backup.decode("utf-8"))
                tampered["resume_manifest_sha256"] = "0" * 64
                bo_path.write_text(json.dumps(tampered), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "disagrees with verified source"):
                    entry_helpers.previous(dst_home, inspect_checkpoint)
                bo_path.write_bytes(bo_backup)

                # 7. Branched profile root falsely claiming fresh=True fails closed.
                rp1_path = dst_turn1 / "restore-proof.json"
                rp1_backup = rp1_path.read_bytes()
                rp1_bad = json.loads(rp1_backup.decode("utf-8"))
                rp1_bad["fresh"] = True
                rp1_bad["source"] = None
                rp1_path.write_text(json.dumps(rp1_bad), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "cannot claim fresh origin"):
                    entry_helpers.previous(dst_home, inspect_checkpoint)
                rp1_path.write_bytes(rp1_backup)

                # 8. Non-branched profile STILL rejects foreign parent in restore-proof.json.
                bo_path.unlink()
                with self.assertRaisesRegex(ValueError, "Foreign, missing, or cyclic parent"):
                    entry_helpers.previous(dst_home, inspect_checkpoint)
                bo_path.write_bytes(bo_backup)

                # 9. Tampering with external source Native rollout fails closed BOTH for new branching and existing branch!
                src_native_home = Path(m1["native_home"]).resolve(strict=True)
                src_proof = json.loads((src_native_home.parent / "native-copy-proof.json").read_text(encoding="utf-8"))
                orig_rollout = Path(src_proof["rollout_original"]).resolve(strict=True)
                rollout_backup = orig_rollout.read_bytes()
                orig_rollout.write_bytes(rollout_backup + b"\n")
                with self.assertRaisesRegex(ValueError, "Sealed Native rollout differs"):
                    entry_helpers.verify_branch_source(src_turn1, inspect_checkpoint)
                with self.assertRaisesRegex(ValueError, "Sealed Native rollout differs"):
                    entry_helpers.previous(dst_home, inspect_checkpoint)
                orig_rollout.write_bytes(rollout_backup)

                # 10. Incomplete / resume_eligible=False source checkpoint is rejected.
                rm_path = src_turn1 / "resume-manifest.json"
                rm_backup = rm_path.read_bytes()
                rm_bad = json.loads(rm_backup.decode("utf-8"))
                rm_bad["resume_eligible"] = False
                rm_path.write_text(json.dumps(rm_bad), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "not confirmed and resume-eligible"):
                    entry_helpers.verify_branch_source(src_turn1, inspect_checkpoint)
                rm_path.write_bytes(rm_backup)
            finally:
                server.shutdown()
                server.server_close()

    def test_branched_turn1_recoverable_stop_before_latest_exists(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            iso_root = _make_isolated_cpu_root(tmp)
            src_home = iso_root / "cpu-profiles" / "src_stop"
            dst_home = iso_root / "cpu-profiles" / "dst_stop"

            server = study.cpu_server()
            try:
                src_turn1, r1, _m1, o1 = self._run_cpu_turn(
                    iso_root, src_home, None,
                    "CPU fixture only: source for branched stop recovery.",
                    "turn-src-stop-1",
                )
                self.assertTrue(o1["advance_allowed"])
                origin = entry_helpers.verify_branch_source(src_turn1, inspect_checkpoint)
                dst_home.mkdir(parents=True, exist_ok=True)
                entry_helpers.write_branch_origin(dst_home, origin)

                # Produce a real sealed recoverable stop (max_requests=2 -> budget_stage_answer)
                # on branched Turn 1 BEFORE latest.json ever exists, then verify real unmocked reviewed_budget_source().
                dst_turn1, br1, bm1, bo1 = self._run_cpu_turn(
                    iso_root, dst_home, src_turn1,
                    "CPU fixture only: turn 1 hits real budget stage stop before latest.json.",
                    "turn-dst-stop-1",
                    max_requests=2,
                )
                self.assertFalse((dst_home / "latest.json").exists())
                self.assertFalse(bo1["advance_allowed"], (br1, bm1, bo1))
                self.assertTrue(bo1["state_recoverable"], (br1, bm1, bo1))
                self.assertEqual(br1.get("reason"), "budget_stage_answer", br1)
                study.dump(dst_home / "needs-review.json", {"attempt": str(dst_turn1), **bo1})

                # Real unmocked reviewed_budget_source MUST succeed with pointer=None on the branched Turn 1!
                recovered = entry_helpers.reviewed_budget_source(dst_home, inspect_checkpoint)
                self.assertEqual(recovered, dst_turn1.resolve())

                # Continuing Turn 2 from recovered stopped Turn 1 completes cleanly and advances latest.json.
                dst_turn2, br2, bm2, bo2 = self._run_cpu_turn(
                    iso_root, dst_home, recovered,
                    "CPU fixture only: turn 2 recovers from stopped branched turn 1.",
                    "turn-dst-stop-2",
                )
                self.assertTrue(bo2["advance_allowed"], (br2, bm2, bo2))
                (dst_home / "latest.json").write_text(json.dumps({
                    "checkpoint": str(dst_turn2), "thread": br2["thread"],
                    "state_recoverable": True, "delivery_complete": True,
                }), encoding="utf-8")
                (dst_home / "needs-review.json").unlink()
                self.assertEqual(entry_helpers.previous(dst_home, inspect_checkpoint), dst_turn2.resolve())
            finally:
                server.shutdown()
                server.server_close()

    def test_pilot_cli_branch_from_quit_without_turn_and_rejects_bad_source(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            iso_root = _make_isolated_cpu_root(tmp)
            src_home = iso_root / "cpu-profiles" / "src_cli"
            server = study.cpu_server()
            try:
                src_turn1, _r1, _m1, o1 = self._run_cpu_turn(
                    iso_root, src_home, None,
                    "CPU fixture only: source for CLI quit test.",
                    "turn-src-cli-1",
                )
                self.assertTrue(o1["advance_allowed"])
            finally:
                server.shutdown()
                server.server_close()

            # CLI test inside isolated B: quitting before Turn 1 leaves no branch-origin.json / latest.json / runs/.
            helper_code = (
                "import sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(BASE)!r}); "
                f"import pilot, study; pilot.B = Path({str(iso_root)!r}); study.B = Path({str(iso_root)!r}); "
                "pilot.main()"
            )
            quit_run = subprocess.run(
                [sys.executable, "-B", "-c", helper_code,
                 "--profile", "cli_quit_branch", "--cpu-fixture", "--branch-from", str(src_turn1)],
                input="/quit\n", text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(quit_run.returncode, 0, quit_run.stderr)
            self.assertIn("Read-only branch from verified checkpoint:", quit_run.stdout)
            dst_cli = iso_root / "cpu-profiles" / "cli_quit_branch"
            self.assertFalse((dst_cli / "branch-origin.json").exists())
            self.assertFalse((dst_cli / "latest.json").exists())
            self.assertFalse((dst_cli / "runs").exists())

            # Bad/nonexistent --branch-from fails closed BEFORE creating target profile directory.
            bad_run = subprocess.run(
                [sys.executable, "-B", "-c", helper_code,
                 "--profile", "cli_bad_branch", "--cpu-fixture", "--branch-from", str(tmp / "missing_ckpt")],
                input="/quit\n", text=True, capture_output=True, timeout=15,
            )
            self.assertNotEqual(bad_run.returncode, 0)
            self.assertIn("无法从指定检查点分支", bad_run.stderr)
            self.assertFalse((iso_root / "cpu-profiles" / "cli_bad_branch").exists())


    def test_branch_clones_and_remaps_web_sources_up_to_checkpoint_only(self):
        import sqlite3
        from contextlib import closing
        from daily_web import DailyWebAdapter
        from memory.sqlite_store import connect, get_web_access_event, initialize
        from phase2.web_capability import SavedSourceUnavailable, WebFetchCapability

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src_home = tmp / "src_prof"
            dst_home = tmp / "dst_prof"
            src_turn1 = src_home / "runs" / "turn-src-1"
            src_turn1.mkdir(parents=True)
            src_web = src_home / "web-sources"
            src_snaps = src_web / "snapshots"
            src_snaps.mkdir(parents=True)
            src_db = src_web / "source.sqlite"

            def write_snap(name: str, text: str) -> tuple[Path, str]:
                p = src_snaps / name
                raw = text.encode("utf-8")
                p.write_bytes(raw)
                return p.resolve(), hashlib.sha256(raw).hexdigest()

            p1, h1 = write_snap("WEB-TEST-1.html", "<html><body>Historical page body from Turn 1.</body></html>")
            p3, h3 = write_snap("WEB-TEST-FUTURE.html", "<html><body>Future page body from Turn 2.</body></html>")
            p4, h4 = write_snap("WEB-TEST-FUTURE-SEARCH.txt", "Search query: future turn 2")

            def put_event(conn, ws_id, ev_id, url, domain, title, ts, status, stype, http_st, ref, sha, nbytes, nchars, excerpt, meta):
                raw_obj = {
                    "access_event_id": ev_id, "web_source_id": ws_id, "url": url,
                    "access_status": status, "accessed_at": ts, "content_ref": ref,
                    "content_ref_resolved": ref, "content_sha256": sha,
                }
                mj = json.dumps(meta, ensure_ascii=False)
                rj = json.dumps(raw_obj, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO web_sources (web_source_id,url,domain,title,source_type,source_provenance,"
                    "first_accessed_at,last_accessed_at,latest_access_status,latest_content_ref,"
                    "latest_content_sha256,latest_content_bytes,latest_content_chars,metadata_json,raw_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(web_source_id) DO UPDATE SET title=excluded.title,last_accessed_at=excluded.last_accessed_at,"
                    "latest_access_status=excluded.latest_access_status,latest_content_ref=excluded.latest_content_ref,"
                    "latest_content_sha256=excluded.latest_content_sha256,latest_content_bytes=excluded.latest_content_bytes,"
                    "latest_content_chars=excluded.latest_content_chars,metadata_json=excluded.metadata_json,raw_json=excluded.raw_json",
                    (ws_id, url, domain, title, stype, "external", ts, ts, status, ref, sha, nbytes, nchars, mj, rj),
                )
                conn.execute(
                    "INSERT INTO web_access_events (access_event_id,web_source_id,url,domain,title,accessed_at,"
                    "access_status,source_type,source_provenance,http_status,content_ref,content_sha256,"
                    "content_bytes,content_chars,excerpt,metadata_json,raw_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ev_id, ws_id, url, domain, title, ts, status, stype, "external", http_st, ref, sha, nbytes, nchars, excerpt, mj, rj),
                )

            with closing(connect(src_db)) as conn:
                initialize(conn)
                # Event 1: fetched page in Turn 1 (MUST be cloned)
                put_event(conn, "WEB-SRC-1", "WEB-TEST-1", "https://example.test/page1", "example.test",
                          "Page 1 Turn 1", "2026-11-23T07:00:00Z", "fetched", "web_page", 200,
                          str(p1), h1, p1.stat().st_size, len(p1.read_text(encoding="utf-8")),
                          "Historical page body from Turn 1.", {"adapter": "phase2.web_adapter", "snapshot_path": str(p1)})
                # Event 2: failed fetch in Turn 1 (no snapshot file, MUST be cloned)
                put_event(conn, "WEB-SRC-2", "WEB-TEST-2", "https://example.test/forbidden", "example.test",
                          "https://example.test/forbidden", "2026-11-23T07:05:00Z", "failed", "web_page", 403,
                          "", "", 0, 0, "", {"execution_status": "http_failure"})
                # Event 3: later Turn 2 refetch of SAME URL (MUST NOT leak into Turn 1 branch!)
                put_event(conn, "WEB-SRC-1", "WEB-TEST-FUTURE", "https://example.test/page1", "example.test",
                          "Page 1 Turn 2 Future", "2026-11-23T08:00:00Z", "fetched", "web_page", 200,
                          str(p3), h3, p3.stat().st_size, len(p3.read_text(encoding="utf-8")),
                          "Future page body from Turn 2.", {"adapter": "phase2.web_adapter"})
                # Event 4: later Turn 2 search (MUST NOT leak into Turn 1 branch!)
                put_event(conn, "WEB-SRC-3", "WEB-TEST-FUTURE-SEARCH", "https://www.google.com/search?q=future",
                          "www.google.com", "Future search", "2026-11-23T08:05:00Z", "fetched", "web_search_results", 200,
                          str(p4), h4, p4.stat().st_size, len(p4.read_text(encoding="utf-8")),
                          "Search query: future turn 2", {"adapter": "phase2.web_adapter"})
                conn.commit()

            # Turn 1's host-rpc-results.jsonl records ONLY WEB-TEST-1 and WEB-TEST-2.
            rpc_rows = [
                {"call_id": "c1", "result": {"contentItems": [{"text": json.dumps({"ok": True, "data": {"access_event_id": "WEB-TEST-1"}})}]}},
                {"call_id": "c2", "result": {"contentItems": [{"text": json.dumps({"ok": False, "data": {"access_event_id": "WEB-TEST-2"}})}]}},
            ]
            (src_turn1 / "host-rpc-results.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rpc_rows) + "\n", encoding="utf-8"
            )
            src_web_before = _tree_hashes(src_web)

            dst_home.mkdir(parents=True)
            stats = entry_helpers.clone_branch_web_sources(dst_home, src_turn1)
            self.assertEqual(stats, {"cloned_events": 2, "cloned_sources": 2, "copied_snapshots": 1})
            # Parent web-sources must stay 100% byte-identical (strictly read-only).
            self.assertEqual(_tree_hashes(src_web), src_web_before)

            dst_web = dst_home / "web-sources"
            dst_db = dst_web / "source.sqlite"
            dst_snaps = dst_web / "snapshots"
            with closing(sqlite3.connect(dst_db)) as conn:
                conn.row_factory = sqlite3.Row
                ev_ids = [r["access_event_id"] for r in conn.execute("SELECT access_event_id FROM web_access_events ORDER BY rowid")]
                self.assertEqual(ev_ids, ["WEB-TEST-1", "WEB-TEST-2"])
                ws_page1 = conn.execute("SELECT * FROM web_sources WHERE url = ?", ("https://example.test/page1",)).fetchone()
                self.assertEqual(ws_page1["title"], "Page 1 Turn 1")
                self.assertEqual(ws_page1["latest_content_sha256"], h1)
                self.assertTrue(Path(ws_page1["latest_content_ref"]).resolve().is_relative_to(dst_snaps.resolve()))
                ev1 = get_web_access_event(conn, "WEB-TEST-1")
                self.assertEqual(ev1["raw"]["content_ref_resolved"], str((dst_snaps / "WEB-TEST-1.html").resolve()))
                self.assertEqual(ev1["metadata"]["snapshot_path"], str((dst_snaps / "WEB-TEST-1.html").resolve()))

            # Real UAEA WebFetchCapability succeeds on historical WEB-TEST-1 from cloned snapshot (zero HTTP).
            cap = WebFetchCapability(db_path=dst_db, adapter=DailyWebAdapter(snapshot_root=dst_snaps))
            res = cap({"url": "https://example.test/page1", "source_event_id": "WEB-TEST-1", "start_char": 0, "max_chars": 200}, "read")
            self.assertTrue(res.ok)
            self.assertFalse(res.data["http_attempted"])
            self.assertEqual(res.data["acquisition_mode"], "retained_snapshot")
            self.assertIn("Historical page body from Turn 1.", json.dumps(res.data, ensure_ascii=False))

            # Future post-cutoff event is NOT present in cloned store -> SavedSourceUnavailable.
            with self.assertRaises(SavedSourceUnavailable):
                cap({"url": "https://example.test/page1", "source_event_id": "WEB-TEST-FUTURE"}, "read")

            # assert_empty_branch_target refuses target profile once web-sources/ exists.
            with self.assertRaisesRegex(ValueError, "web-sources"):
                entry_helpers.assert_empty_branch_target(dst_home, src_turn1)

            # Corrupting source snapshot causes clone_branch_web_sources to fail closed and clean up partial dst.
            p1.write_bytes(b"corrupted-snapshot-bytes")
            dst_bad = tmp / "dst_bad"
            dst_bad.mkdir()
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                entry_helpers.clone_branch_web_sources(dst_bad, src_turn1)
            self.assertFalse((dst_bad / "web-sources").exists())

    def test_bolt_64k_launch_bundle_is_self_contained_with_exclude_tools_flag(self):
        bundle = BASE / "bolt-64k-launch"
        start_sh = bundle / "start.sh"
        iso = bundle / "isolated-launch"
        self.assertTrue(start_sh.is_file() and os.access(start_sh, os.X_OK))
        self.assertTrue((iso / "run-service.sh").is_file() and os.access(iso / "run-service.sh", os.X_OK))

        # Fresh checkout: use the distributed templates in a disposable CPU install.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            launch = root / "bundle"
            shutil.copytree(bundle, launch, ignore=shutil.ignore_patterns("config.json", "bolt-serve-args.json"))
            local = launch / "isolated-launch"
            cfg = json.loads((local / "config.json.example").read_text())
            cfg.update(linux_root=str(root), overlay=str(local))
            self.assertEqual((local / cfg["controller_linux"]).resolve(), (local / "guard_ctl.py").resolve())
            (local / "config.json").write_text(json.dumps(cfg))
            (root / "venv/bin").mkdir(parents=True)
            (root / "venv/bin/python").symlink_to(sys.executable)
            (root / "launch").mkdir()
            (root / "launch/validate.py").write_text("# Synthetic CPU install for argv validation only.\\n")
            model = root / "model"
            model.mkdir()
            shards = {str(i): f"part-{i}" for i in range(90)}
            (model / "model.safetensors.index.json").write_text(json.dumps({"weight_map": shards}))
            for shard in shards.values():
                (model / shard).write_bytes(b"x")
            args = json.loads((local / "bolt-serve-args.json.example").read_text())
            args[0] = str(model)
            (local / "bolt-serve-args.json").write_text(json.dumps(args))
            res = subprocess.run(["bash", str(launch / "start.sh"), "--print-args"],
                                 text=True, capture_output=True, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        argv_line = [ln for ln in res.stdout.splitlines() if ln.strip().startswith("[")][-1]
        rendered = json.loads(argv_line)
        self.assertIn("--exclude-tools-when-tool-choice-none", rendered)
        self.assertEqual(rendered[rendered.index("--max-model-len") + 1], "65536")

    def test_start_runtime_sh_list_and_from_profile_resolution_and_fail_closed(self):
        rt_sh = BASE / "start_runtime.sh"
        self.assertTrue(rt_sh.is_file() and os.access(rt_sh, os.X_OK))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            iso_root = _make_isolated_cpu_root(tmp)
            old_home = iso_root / "real-user" / "old_conv"
            broken_home = iso_root / "real-user" / "broken_conv"
            broken_home.mkdir(parents=True)

            server = study.cpu_server()
            try:
                ckpt, r1, _m1, o1 = self._run_cpu_turn(
                    iso_root, old_home, None,
                    "CPU fixture only: clean source for start_runtime.sh test.",
                    "turn-old-0001",
                )
                self.assertTrue(o1["advance_allowed"])
            finally:
                server.shutdown()
                server.server_close()

            (old_home / "latest.json").write_text(json.dumps({
                "checkpoint": str(ckpt), "thread": r1["thread"],
                "state_recoverable": True, "delivery_complete": True,
            }), encoding="utf-8")

            env = dict(os.environ, UAEA_RUNTIME_BASE=str(iso_root), PYTHONDONTWRITEBYTECODE="1")

            # 1. --list reports profiles and clean checkpoint
            lst = subprocess.run(["bash", str(rt_sh), "--list"], env=env, text=True, capture_output=True, timeout=20)
            self.assertEqual(lst.returncode, 0, lst.stderr)
            self.assertIn("old_conv", lst.stdout)
            self.assertIn("turn-old-0001", lst.stdout)
            self.assertIn("broken_conv", lst.stdout)

            # 2. --from <old_profile> resolves latest.json cleanly in --dry-run without creating target dir
            dry = subprocess.run(
                ["bash", str(rt_sh), "new_conv", "--from", "old_conv", "--dry-run"],
                env=env, text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr + dry.stdout)
            self.assertIn("DRY_RUN_CMD:", dry.stdout)
            cmd_json = dry.stdout.split("DRY_RUN_CMD:", 1)[1].strip().splitlines()[0]
            cmd = json.loads(cmd_json)
            self.assertIn("--profile", cmd)
            self.assertIn("new_conv", cmd)
            self.assertIn("--branch-from", cmd)
            self.assertEqual(Path(cmd[cmd.index("--branch-from") + 1]).resolve(), ckpt.resolve())
            self.assertFalse((iso_root / "real-user" / "new_conv").exists())

            # 3. Fail closed when source profile has no latest.json
            bad_src = subprocess.run(
                ["bash", str(rt_sh), "new_conv", "--from", "broken_conv", "--dry-run"],
                env=env, text=True, capture_output=True, timeout=20,
            )
            self.assertNotEqual(bad_src.returncode, 0)
            self.assertIn("no latest.json", bad_src.stderr)

            # 4. Fail closed on self-branch AND branching into a separate existing non-empty profile
            bad_self = subprocess.run(
                ["bash", str(rt_sh), "old_conv", "--from", "old_conv", "--dry-run"],
                env=env, text=True, capture_output=True, timeout=20,
            )
            self.assertNotEqual(bad_self.returncode, 0)
            self.assertIn("cannot reside inside target profile", bad_self.stderr)

            (broken_home / "latest.json").write_text("{}", encoding="utf-8")
            bad_dst = subprocess.run(
                ["bash", str(rt_sh), "broken_conv", "--from", "old_conv", "--dry-run"],
                env=env, text=True, capture_output=True, timeout=20,
            )
            self.assertNotEqual(bad_dst.returncode, 0)
            self.assertIn("not empty", bad_dst.stderr)

    def test_saved_goal_seals_and_resumes_in_new_process(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, UAEA_RUNTIME_BASE=td)
            home = Path(td) / "cpu-profiles" / "goal_resume"
            checkpoints = []
            results = []
            for extra in (["--cpu-form-fixture"], []):
                proc = subprocess.run(
                    [sys.executable, "-B", str(BASE / "pilot.py"), "--cpu-fixture",
                     "--profile", home.name, *extra], env=env,
                    input="CPU fixture: exercise a saved Goal across processes.\n/quit\n",
                    text=True, capture_output=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                latest = json.loads((home / "latest.json").read_bytes())
                self.assertTrue(latest["delivery_complete"] and latest["state_recoverable"])
                checkpoint = Path(latest["checkpoint"])
                checkpoints.append(checkpoint)
                results.append(json.loads((checkpoint / "result.json").read_bytes()))
            first, second = results
            self.assertEqual([c["tool"] for c in first["new_calls"]], ["goal_hypothesis"])
            reply = json.loads(first["new_calls"][0]["contentItems"][0]["text"])
            self.assertIs(reply["committed"], True)
            self.assertEqual([c["tool"] for c in second["new_calls"]], ["read_section"])
            self.assertEqual(first["thread"], second["thread"])
            self.assertNotEqual(first["turn"], second["turn"])
            proof = json.loads((checkpoints[1] / "restore-proof.json").read_bytes())
            self.assertEqual(proof["source"], str(checkpoints[0]))
            self.assertTrue(proof["full_Host_state_equal"] and proof["Journal_bytes_equal"])
            self.assertEqual(proof["new_model_requests_during_restore"], 0)
            self.assertEqual(proof["new_tool_dispatches_during_restore"], 0)

    def test_start_runtime_sh_preserves_stdin_for_interactive_pilot_turn(self):
        rt_sh = BASE / "start_runtime.sh"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            iso_root = _make_isolated_cpu_root(tmp)
            env = dict(os.environ, UAEA_RUNTIME_BASE=str(iso_root), PYTHONDONTWRITEBYTECODE="1")

            # Launch real pilot.py via start_runtime.sh --cpu-fixture and feed real interactive input + /quit.
            # If start_runtime.sh consumes FD 0 (e.g. via heredoc), pilot.py exits on immediate EOF with 0 turns.
            run = subprocess.run(
                ["bash", str(rt_sh), "stdin_e2e", "--cpu-fixture"],
                input="CPU fixture only: verify stdin reaches pilot.py cleanly.\n/quit\n",
                env=env, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
            prof = iso_root / "cpu-profiles" / "stdin_e2e"
            self.assertTrue((prof / "latest.json").is_file(), run.stdout + run.stderr)
            latest = json.loads((prof / "latest.json").read_text(encoding="utf-8"))
            self.assertTrue(latest["delivery_complete"])
            self.assertTrue(latest["state_recoverable"])
            ckpt = Path(latest["checkpoint"])
            self.assertTrue(ckpt.is_dir())
            inp = json.loads((ckpt / "input.json").read_text(encoding="utf-8"))
            self.assertEqual(inp["text"], "CPU fixture only: verify stdin reaches pilot.py cleanly.")


if __name__ == "__main__":
    unittest.main()

import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_manager as sm


class DailySessionManagerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.base = self.tmp / "daily"
        self.catalog = sm.Catalog(self.base)
        self.catalog.new("sample")
        self.home = self.catalog.home("sample")

    def approval(self):
        self.catalog.visibility("sample", True)
        plan = self.catalog.purge_plan("sample")
        note = self.tmp / "independent-audit.txt"
        note.write_text("Fixture audit found no external restoration or evidence dependency.")
        record = self.tmp / "release.json"
        sm.write(record, {
            "schema": sm.APPROVAL, "profile": "sample", "fingerprint": plan["fingerprint"],
            "reviewer": "fixture maintainer", "external_dependencies": [],
            "evidence_file": str(note), "evidence_sha256": hashlib.sha256(note.read_bytes()).hexdigest(),
        })
        self.catalog.review("sample", record)
        self.assertTrue(self.catalog.purge_plan("sample")["allowed"])
        return self.catalog.purge_plan("sample")["token"]

    def run_and_seal(self):
        run = self.home / "runs" / "turn-123"
        run.mkdir(parents=True)
        sm.write(run / "restore-proof.json", {"fresh": True})
        seal = self.base / "sealed/live/runs" / run.name
        for path in (run, seal):
            (path / "codex-home").mkdir(parents=True)
            (path / "codex-home/rollout.jsonl").write_text("fixture")
        sm.write(run / "resume-manifest.json", {"thread": "same", "native_home": str(seal / "codex-home")})
        sm.write(seal / "native-copy-proof.json", {"thread_id": "same",
                 "rollout_copy": str(seal / "codex-home/rollout.jsonl"),
                 "rollout_original": str(run / "codex-home/rollout.jsonl")})
        return run, seal

    def test_existing_sessions_only_hide_restore(self):
        old = self.catalog.profiles / "old"
        old.mkdir()
        (old / "evidence").write_text("original")
        self.catalog.visibility("old", True)
        plan = self.catalog.purge_plan("old")
        self.assertFalse(plan["allowed"])
        self.assertGreater(plan["reclaimable_bytes"], 0)
        with self.assertRaises(ValueError):
            self.catalog.purge("old", "")
        self.assertIn("old", [s["name"] for s in self.catalog.listing()["sessions"] if s["hidden"]])
        self.catalog.visibility("old", False)
        self.assertEqual((old / "evidence").read_text(), "original")

    def test_owner_can_purge_hidden_managed_session_without_audit(self):
        run, seal = self.run_and_seal()
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        self.catalog.visibility("sample", True)
        plan = self.catalog.purge_plan("sample")
        self.assertTrue(plan["allowed"])
        (run / "changed").write_text("new material")
        with self.assertRaisesRegex(ValueError, "预览已过期"):
            self.catalog.purge("sample", plan["token"])
        token = self.catalog.purge_plan("sample")["token"]
        self.assertTrue(self.catalog.purge("sample", token)["deleted"])
        self.assertFalse(self.home.exists())
        self.assertFalse(seal.exists())
        self.assertEqual(self.catalog.listing()["sessions"], [])

    def test_audit_hold_blocks_owner_confirmation_until_review(self):
        self.catalog.visibility("sample", True)
        owner_token = self.catalog.purge_plan("sample")["token"]
        self.catalog.hold("sample")
        self.assertIn(sm.REVIEW_NEEDED, self.catalog.purge_plan("sample")["blockers"])
        with self.assertRaisesRegex(ValueError, "审计"):
            self.catalog.purge("sample", owner_token)
        audit_token = self.approval()
        with self.assertRaisesRegex(ValueError, "预览已过期"):
            self.catalog.purge("sample", owner_token)
        self.assertTrue(self.catalog.purge("sample", audit_token)["deleted"])

    def test_bad_audit_record_never_grants_owner_deletion(self):
        self.catalog.visibility("sample", True)
        token = self.catalog.purge_plan("sample")["token"]
        sm.write(self.catalog.mark("releases", "sample"), {})
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        with self.assertRaisesRegex(ValueError, "审计"):
            self.catalog.purge("sample", token)
        self.assertTrue(self.home.is_dir())

    def test_interrupted_owner_deletion_can_resume_without_audit(self):
        self.catalog.visibility("sample", True)
        token = self.catalog.purge_plan("sample")["token"]
        with patch.object(Path, "rename", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.catalog.purge("sample", token)
        with self.assertRaisesRegex(ValueError, "正在清理"):
            self.catalog.hold("sample")
        fresh = sm.Catalog(self.base)
        plan = fresh.purge_plan("sample")
        self.assertTrue(plan["pending"] and plan["allowed"])
        self.assertEqual(plan["token"], token)
        self.assertTrue(fresh.purge("sample", token)["deleted"])
        self.assertEqual(fresh.listing()["sessions"], [])

    def test_shared_file_seal_usage_and_safe_delete(self):
        run, seal = self.run_and_seal()
        evidence = self.home / "large"
        evidence.write_bytes(b"x" * 9000)
        os.link(evidence, seal / "same-file")
        external = self.tmp / "keep"
        os.link(evidence, external)
        (self.home / "linked-dir").symlink_to(self.tmp, target_is_directory=True)
        row = self.catalog.listing()["sessions"][0]
        self.assertEqual(row["turns"], 1)
        self.assertEqual(row["bytes"] - row["reclaimable_bytes"], evidence.stat().st_blocks * 512)
        self.assertEqual(row["bytes"], self.catalog.listing()["total_allocated_bytes"])
        token = self.approval()
        self.assertTrue(self.catalog.purge("sample", token)["deleted"])
        self.assertFalse(self.catalog.listing()["sessions"])
        self.assertFalse(self.home.exists())
        self.assertFalse(seal.exists())
        self.assertEqual(external.read_bytes(), b"x" * 9000)

    def test_external_evidence_and_inventory_bound_to_confirmation(self):
        token = self.approval()
        (self.tmp / "independent-audit.txt").write_text("changed")
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        with self.assertRaises(ValueError):
            self.catalog.purge("sample", token)
        token = self.approval()
        (self.home / "added").write_text("new evidence")
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        with self.assertRaises(ValueError):
            self.catalog.purge("sample", token)

    def test_dependency_in_hidden_other_profile_and_direct_native_pointer(self):
        parent, seal = self.run_and_seal()
        self.catalog.new("child")
        other = self.catalog.home("child")
        run = other / "runs/turn-a"
        run.mkdir(parents=True)
        sm.write(run / "restore-proof.json", {"fresh": False, "source": str(parent)})
        self.catalog.visibility("child", True)
        self.assertEqual(self.catalog.purge_plan("sample")["dependants"], ["child"])
        sm.write(run / "restore-proof.json", {"fresh": True})
        sm.write(run / "resume-manifest.json", {"thread": "same", "native_home": str(seal / "codex-home")})
        self.assertEqual(self.catalog.purge_plan("sample")["dependants"], ["child"])
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])

    def test_partial_or_ambiguous_provenance_stops_purge(self):
        run, seal = self.run_and_seal()
        (seal / "native-copy-proof.json").unlink()
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        self.assertTrue(self.catalog.listing()["sessions"][0]["storage_issues"])
        (run / "restore-proof.json").unlink()
        self.assertTrue(self.catalog.listing()["warnings"])

    def test_running_pilot_and_foreign_branch_initialization(self):
        run, seal = self.run_and_seal()
        self.assertTrue(seal.is_dir())
        other_base = self.tmp / "other"
        target = other_base / "real-user/child"
        with sm.runtime_lease(other_base, target, run):
            with self.assertRaises(ValueError):
                self.catalog.purge("sample", "bogus")
            sm.pin_external_branch(target, run)
        self.assertEqual(self.catalog.purge_plan("sample")["dependants"], [str(target)])

    def test_legacy_session_lock_readonly_and_reservation(self):
        lock = self.home / "session.lock"
        with lock.open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(self.catalog.listing()["sessions"][0]["active"])
            self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        with self.assertRaises(ValueError):
            self.catalog.new("sample")
        for name in ("../daily", "/tmp/x", ".", "", "--", "a/b"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.catalog.new(name)

    def test_interrupted_purge_remains_listed_and_recoverable(self):
        token = self.approval()
        original = sm.shutil.rmtree
        def fail_first(path):
            raise OSError("fixture interruption")
        fail_first.avoids_symlink_attacks = original.avoids_symlink_attacks
        with patch.object(sm.shutil, "rmtree", fail_first), self.assertRaises(OSError):
            self.catalog.purge("sample", token)
        row = self.catalog.listing()["sessions"][0]
        self.assertTrue(row["hidden"])
        self.assertTrue(self.catalog.purge_plan("sample")["pending"])
        with self.assertRaises(ValueError):
            self.catalog.new("sample")
        self.catalog.purge("sample", token)
        self.assertFalse(self.catalog.listing()["sessions"])

    def test_symlink_and_mountpoints_rejected(self):
        other = self.tmp / "outside"
        other.mkdir()
        (self.catalog.profiles / "alias").symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.catalog.visibility("alias", True)
        with self.assertRaises(ValueError):
            sm.usage([self.home], {str(self.home)})
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])

    def test_files_cross_sessions_count_once_in_rollup(self):
        self.catalog.new("child")
        shared = self.home / "bytes"
        shared.write_bytes(b"x" * 7000)
        os.link(shared, self.catalog.home("child") / "copy")
        result = self.catalog.listing()
        double_count = sum(s["bytes"] for s in result["sessions"]) - result["total_allocated_bytes"]
        self.assertEqual(double_count, shared.stat().st_blocks * 512)
        for s in result["sessions"]:
            self.assertEqual(s["bytes"] - s["reclaimable_bytes"], double_count)

    def test_new_dependency_before_first_rename_blocks_interrupted_purge(self):
        run, _ = self.run_and_seal()
        self.catalog.visibility("sample", True)
        token = self.catalog.purge_plan("sample")["token"]
        with patch.object(Path, "rename", side_effect=OSError("interrupt before rename")), self.assertRaises(OSError):
            self.catalog.purge("sample", token)
        target = self.base / "rehearsal-profiles/other"
        with self.assertRaisesRegex(ValueError, "分支来源"):
            with sm.runtime_lease(self.base, target, run):
                self.fail("branch admitted a pending source")
        target.mkdir(parents=True)
        sm.write(target / "branch-origin.json", {"source": str(run)})
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
        with self.assertRaisesRegex(ValueError, "仍被引用"):
            self.catalog.purge("sample", token)
        self.assertTrue(run.is_dir())

    def test_interrupted_turn_native_copy_counted_without_resume_manifest(self):
        run, seal = self.run_and_seal()
        (run / "resume-manifest.json").unlink()
        sm.write(run / "result.json", {"thread": "same", "classification": "external_interrupt"})
        entry = self.catalog.listing()["sessions"][0]
        self.assertFalse(entry["storage_issues"])
        size = sm.usage([self.home, seal], sm.mounts())[0]
        self.assertEqual(entry["bytes"], size)

    def test_picker_identity_prevents_stale_resume_and_reuse_of_name(self):
        current = self.catalog.inspect_resume("sample")["profile_identity"]
        with sm.runtime_lease(self.base, self.home, None, current):
            self.assertTrue(self.home.is_dir())
        token = self.approval()
        self.catalog.purge("sample", token)
        with self.assertRaisesRegex(ValueError, "重新选择"):
            with sm.runtime_lease(self.base, self.home, None, current):
                self.fail("deleted target was reopened")
        created = self.catalog.new("sample")["profile_identity"]
        self.assertNotEqual(current, created)
        with self.assertRaisesRegex(ValueError, "重新选择"):
            with sm.runtime_lease(self.base, self.home, None, current):
                self.fail("stale identity opened the replacement profile")
        with sm.runtime_lease(self.base, self.home, None, created):
            self.assertTrue(self.home.is_dir())

    def test_changed_after_interrupted_purge_is_retained(self):
        token = self.approval()
        with patch.object(Path, "rename", side_effect=OSError("interrupt before rename")), self.assertRaises(OSError):
            self.catalog.purge("sample", token)
        (self.home / "added").write_text("must not lose this")
        with self.assertRaisesRegex(ValueError, "内容已变化"):
            self.catalog.purge("sample", token)
        self.assertTrue((self.home / "added").is_file())
        (self.tmp / "independent-audit.txt").write_text("external consumer found")
        self.assertFalse(self.catalog.purge_plan("sample")["allowed"])

    def test_browsing_never_contends_with_native_nonblocking_session_lock(self):
        self.catalog.visibility("sample", True)
        lock = self.home / "session.lock"
        with lock.open("a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(sm.fcntl, "flock", side_effect=AssertionError("browse took flock")):
                self.assertTrue(self.catalog.listing()["sessions"][0]["active"])
                self.assertEqual(self.catalog.inspect_resume("sample")["mode"], "blocked")
                self.assertFalse(self.catalog.purge_plan("sample")["allowed"])
            fcntl.flock(f, fcntl.LOCK_UN)
            with patch.object(sm.fcntl, "flock", side_effect=AssertionError("browse took flock")):
                self.assertFalse(self.catalog.listing()["sessions"][0]["active"])

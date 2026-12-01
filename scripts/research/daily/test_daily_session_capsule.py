import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_capsule as sc


class CapsuleFormatTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.box = self.root / "capsule"
        self.objects = self.box / "objects"
        self.objects.mkdir(parents=True)
        self.text = b"verified synthetic witness"
        self.hash = hashlib.sha256(self.text).hexdigest()
        self.object = self.objects / self.hash
        self.object.write_bytes(gzip.compress(self.text, mtime=0))
        self.manifest = {
            "schema": sc.SCHEMA, "data_identity": str(sc.DATA),
            "checkpoint": "real-user/example/runs/turn-x",
            "directories": ["real-user/example/workspace"],
            "files": {"real-user/example/runs/turn-x/check.txt": [self.hash, len(self.text), 0o600]},
        }
        self.write_manifest()

    def write_manifest(self):
        data = sc.canonical(self.manifest)
        (self.box / "manifest.json").write_bytes(data)
        (self.box / "manifest.sha256").write_text(sc.digest(data))

    def test_alteration_rejected_by_manifest_and_blob(self):
        self.assertEqual(sc.get_manifest(self.box), self.manifest)
        (self.box / "manifest.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "digest"):
            sc.get_manifest(self.box)
        self.object.write_bytes(gzip.compress(self.text[::-1], mtime=0))
        with self.assertRaisesRegex(ValueError, "differs"):
            sc.expand(self.box, self.manifest, self.root / "image")

    def test_expansion_independent_from_archive_mode_and_inode(self):
        image = self.root / "image"
        self.object.chmod(0o400)
        sc.expand(self.box, self.manifest, image)
        result = image / next(iter(self.manifest["files"]))
        self.assertEqual(result.read_bytes(), self.text)
        self.assertNotEqual(result.stat().st_ino, self.object.stat().st_ino)
        result.write_bytes(b"new Daily progress")
        self.assertEqual(gzip.decompress(self.object.read_bytes()), self.text)

    def test_view_rejects_directory_escape_and_oversized_output(self):
        self.manifest["files"]["../escape"] = self.manifest["files"].popitem()[1]
        with self.assertRaisesRegex(ValueError, "path"):
            sc.expand(self.box, self.manifest, self.root / "image")
        self.assertFalse((self.root / "escape").exists())
        self.manifest["files"] = {"a": [self.hash, 1, 0o600]}
        with self.assertRaisesRegex(ValueError, "size"):
            sc.expand(self.box, self.manifest, self.root / "other")

    def test_live_output_cannot_overwrite_archives_or_frozen_packages(self):
        for a,b in ((self.box,self.objects), (self.objects,self.box), (self.box,self.box)):
            with self.assertRaisesRegex(ValueError, "overlap"):
                sc.separate(a,b)
        sc.separate(self.box,self.root / "new-live")
        self.manifest["data_identity"] = "/some-other-host-data"
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "configuration mismatch"):
            sc.get_manifest(self.box)

    def test_missing_web_rows_cannot_be_marked_as_covered(self):
        with self.assertRaisesRegex(ValueError, "Missing historical"):
            sc.checked_web(self.root, {"known-host-event"}, self.root / "nomatter")
        self.assertEqual(sc.checked_web(self.root, set(), self.root), {"events": 0, "snapshots": 0})




class GoalCapsuleSourceVerificationTests(unittest.TestCase):
    def _build_journal_with_offline_turn1(self, root: Path):
        repo = Path(__file__).resolve().parents[3]
        for entry in (str(repo), str(repo / "scripts")):
            if entry not in sys.path:
                sys.path.insert(0, entry)
        from research.goal_continuity import ContinuityJournal

        thread_id = "01a22659-test-7000-8000-capsule00001"
        turn_id = "01a22659-turn-7000-8000-capsule00001"
        input_id = "input:test-turn1-offline-origin"
        text = "CPU unit fixture: verify Turn 1 origin via cumulative app-server-events.jsonl."
        text_sha = hashlib.sha256(text.encode()).hexdigest()

        t1_dir = root / "turn1_removed"
        t2_dir = root / "turn2_active"
        t1_dir.mkdir(parents=True)
        (t2_dir / "profile").mkdir(parents=True)

        ev1 = {
            "message": {
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {"type": "userMessage", "content": [{"type": "text", "text": text}]},
                },
            }
        }
        ev2 = {
            "message": {
                "method": "turn/completed",
                "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}},
            }
        }
        prefix_bytes = (json.dumps(ev1, ensure_ascii=False) + "\n").encode("utf-8")
        full_t2_bytes = prefix_bytes + (json.dumps(ev2, ensure_ascii=False) + "\n").encode("utf-8")
        t1_events = t1_dir / "app-server-events.jsonl"
        t1_events.write_bytes(prefix_bytes)
        t2_events = t2_dir / "app-server-events.jsonl"
        t2_events.write_bytes(full_t2_bytes)

        inp_rec = {
            "object_id": input_id,
            "object_type": "workflow_request_input",
            "owner": "operator",
            "status": "registered",
            "source_event_ids": ["ev-1"],
            "metadata": {
                "input_id": input_id,
                "text": text,
                "raw_text_sha256": text_sha,
                "host_input_origin": {
                    "channel": "registered_user_entry",
                    "input_id": input_id,
                    "raw_text_sha256": text_sha,
                },
                "provenance": {"thread_id": thread_id, "turn_id": turn_id},
            },
        }
        with ContinuityJournal(t2_dir / "profile", create=True) as cj:
            cj.append("EVENT", {
                "event": {
                    "schema": "uaea.goal_integration.v1",
                    "event": "RESEARCH_GOAL_TURN",
                    "thread_id": thread_id,
                    "mode": "shadow",
                    "projection": "optional",
                    "payload": {"turn_id": turn_id},
                    "changes_tool_authorization": False,
                    "completes_workflow": False,
                    "writes_memory": False,
                },
                "call": None,
                "inputs": [inp_rec],
                "observations": {},
                "observation_bindings": {},
                "origins": {
                    input_id: {
                        "path": str(t1_events),
                        "bytes": len(prefix_bytes),
                        "sha256": hashlib.sha256(prefix_bytes).hexdigest(),
                    }
                },
            })
        journal_bytes_before = (t2_dir / "profile" / "goal-journal.jsonl").read_bytes()
        # Take Turn 1 directory completely offline
        t1_events.unlink()
        t1_dir.rmdir()
        return ContinuityJournal, t2_dir, input_id, prefix_bytes, full_t2_bytes, journal_bytes_before

    def test_cumulative_events_reproves_offline_origin_without_rewriting_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ContinuityJournal, t2_dir, input_id, _prefix, _full, j_before = self._build_journal_with_offline_turn1(root)
            with ContinuityJournal(t2_dir / "profile") as cj:
                self.assertEqual(cj.source_status(input_id), "original_native_prefix_verified")
            # Journal historical origin entry must remain byte-for-byte untouched
            self.assertEqual((t2_dir / "profile" / "goal-journal.jsonl").read_bytes(), j_before)

    def test_prefix_corrupted_or_truncated_counterexamples_never_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ContinuityJournal, t2_dir, input_id, prefix, full, _j = self._build_journal_with_offline_turn1(root)
            t2_events = t2_dir / "app-server-events.jsonl"

            # Counterexample 1: 1-byte corruption within Turn 1 prefix
            corrupted = bytearray(full)
            corrupted[5] ^= 0x01
            t2_events.write_bytes(bytes(corrupted))
            with ContinuityJournal(t2_dir / "profile") as cj:
                self.assertEqual(cj.source_status(input_id), "original_native_prefix_mismatch")

            # Counterexample 2: truncated prefix (shorter than origin["bytes"])
            t2_events.write_bytes(prefix[:-5])
            with ContinuityJournal(t2_dir / "profile") as cj:
                self.assertEqual(cj.source_status(input_id), "original_native_prefix_mismatch")

            # Counterexample 3: missing fallback file stays unavailable (never verified)
            t2_events.unlink()
            with ContinuityJournal(t2_dir / "profile") as cj:
                self.assertEqual(cj.source_status(input_id), "original_native_record_unavailable")

            # Counterexample 4: unrelated valid thread log stays unavailable (never verified)
            other_thread = json.dumps({
                "message": {"method": "turn/completed", "params": {"threadId": "other-thread-999", "turn": {"id": "t9", "status": "completed"}}}
            }) + "\n"
            t2_events.write_text(other_thread, encoding="utf-8")
            with ContinuityJournal(t2_dir / "profile") as cj:
                self.assertEqual(cj.source_status(input_id), "original_native_record_unavailable")

    def test_prefix_hash_match_without_input_identity_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ContinuityJournal, t2_dir, input_id, _prefix, _full, _j = self._build_journal_with_offline_turn1(root)
            # Construct a same-thread log whose bytes do NOT contain the userMessage for input_id
            fake_ev = (json.dumps({
                "message": {"method": "turn/completed", "params": {"threadId": "01a22659-test-7000-8000-capsule00001", "turn": {"id": "t-other", "status": "completed"}}}
            }) + "\n").encode("utf-8")
            (t2_dir / "app-server-events.jsonl").write_bytes(fake_ev)
            with ContinuityJournal(t2_dir / "profile") as cj:
                # Even if an origin pointed to fake_ev's exact length & sha256, input identity is absent
                cj.origins[input_id] = {
                    "path": "/nonexistent/turn1/app-server-events.jsonl",
                    "bytes": len(fake_ev),
                    "sha256": hashlib.sha256(fake_ev).hexdigest(),
                }
                self.assertEqual(cj.source_status(input_id), "original_native_prefix_mismatch")


if __name__ == "__main__":
    unittest.main()

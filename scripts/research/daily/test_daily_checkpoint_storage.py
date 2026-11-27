"""Daily checkpoint storage contracts; no model, service or historical dataset."""
import errno
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from daily_checkpoints import STATE_FILES, TurnCheckpointFiles


class CheckpointStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run = self.root / "run"
        self.run.mkdir()
        self.writer = TurnCheckpointFiles(self.run)
        self.data = {name: name.encode() for name in STATE_FILES}

    def publish(self):
        return self.writer.publish(self.data.items(), lambda: {"label": "wait-boundary"})

    def test_nonadjacent_equal_bytes_share_inodes_only_within_turn(self):
        original = self.publish()
        live = self.run / "journal"
        journal = "goal-journal.jsonl"
        live.write_bytes(self.data[journal])
        with live.open("ab") as stream:
            stream.write(b"new record\n")
        self.data[journal] = live.read_bytes()
        changed = self.publish()
        self.assertFalse((original / journal).samefile(changed / journal))
        self.assertFalse(live.samefile(changed / journal))
        self.data[journal] = journal.encode()
        repeated = self.publish()
        for name in STATE_FILES:
            self.assertTrue((original / name).samefile(repeated / name))
            self.assertEqual(stat.S_IMODE((repeated / name).stat().st_mode), 0o400)
        other = self.root / "other"
        other.mkdir()
        independent = TurnCheckpointFiles(other).publish(self.data.items(), lambda: {})
        self.assertFalse((original / journal).samefile(independent / journal))
        manifest = json.loads((repeated / "manifest.json").read_bytes())
        self.assertEqual(manifest["files"][journal], hashlib.sha256(journal.encode()).hexdigest())

    def test_tampered_source_refuses_publication_and_keeps_prior_pointer(self):
        first = self.publish()
        pointer = self.run / "latest-checkpoint.json"
        before = pointer.read_bytes()
        source = first / STATE_FILES[-1]
        source.chmod(0o600)
        source.write_bytes(b"x" * source.stat().st_size)
        source.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "bytes changed"):
            self.publish()
        self.assertEqual(before, pointer.read_bytes())
        self.assertEqual(list(first.parent.iterdir()), [first])

    def test_unsupported_links_record_copy_and_unexpected_io_errors_propagate(self):
        first = self.publish()
        with patch("daily_checkpoints.os.link", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")):
            second = self.publish()
        manifest = json.loads((second / "manifest.json").read_bytes())
        self.assertEqual(set(manifest["storage_copy_fallbacks"]), set(STATE_FILES))
        for name in STATE_FILES:
            self.assertFalse((first / name).samefile(second / name))
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())
        pointer = self.run / "latest-checkpoint.json"
        before = pointer.read_bytes()
        with patch("daily_checkpoints.os.link", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(OSError):
                self.publish()
        self.assertEqual(pointer.read_bytes(), before)
        self.assertEqual(set(first.parent.iterdir()), {first, second})

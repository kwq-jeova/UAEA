import gzip
import hashlib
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


if __name__ == "__main__":
    unittest.main()

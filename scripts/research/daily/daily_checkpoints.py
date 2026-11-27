"""Write-once checkpoint payloads, shared only within one local Daily turn."""
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile


STATE_FILES = (
    "host-state.pickle", "normalizer.pickle", "semantic-calls.json",
    "after-state.json", "goal-journal.jsonl",
)
# These failures mean the filesystem cannot represent this hard link.
COPY_ERRORS = {errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(json_bytes(value))
    tmp.replace(path)


def _verify_copy(path, content):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o222:
        raise ValueError(f"Checkpoint payload is not a read-only regular file: {path}")
    view = memoryview(content)
    with path.open("rb") as saved:
        if info.st_size != len(view):
            raise ValueError(f"Checkpoint payload size changed: {path}")
        for offset in range(0, len(view), 1024 * 1024):
            part = view[offset:offset + 1024 * 1024]
            if saved.read(len(part)) != part:
                raise ValueError(f"Checkpoint payload bytes changed: {path}")
    return info


class TurnCheckpointFiles:
    def __init__(self, run):
        self.run = Path(run)
        self.generations = self.run / "checkpoints"
        self.generations.mkdir(exist_ok=True)
        # Only index files this writer has finished publishing. Never index a parent turn.
        self.published = {}

    def publish(self, files, metadata):
        """Publish the manifest and latest pointer only after every payload is ready."""
        number = len(list(self.generations.glob("g*")))
        generation = self.generations / f"g{number:04d}"
        if generation.exists():
            raise ValueError(f"Non-contiguous checkpoint generations: {generation}")
        hashes = {}
        copies = {}
        with tempfile.TemporaryDirectory(dir=self.generations, prefix=".pending-") as tmp:
            stage = Path(tmp)
            for name, content in files:
                if name not in STATE_FILES or name in hashes:
                    raise ValueError(f"Unexpected checkpoint payload: {name}")
                sha = hashlib.sha256(content).hexdigest()
                dest = stage / name
                prior = self.published.get((name, sha))
                if prior is not None:
                    info = _verify_copy(prior, content)
                    try:
                        os.link(prior, dest, follow_symlinks=False)
                    except OSError as exc:
                        if exc.errno not in COPY_ERRORS:
                            raise
                        copies[name] = errno.errorcode[exc.errno]
                    else:
                        if not os.path.samestat(info, dest.lstat()):
                            raise ValueError(f"Checkpoint link source changed: {prior}")
                        hashes[name] = sha
                        continue
                with dest.open("xb") as new:
                    new.write(content)
                    os.fchmod(new.fileno(), 0o400)
                hashes[name] = sha
            if hashes.keys() != set(STATE_FILES):
                raise ValueError("Incomplete checkpoint payload set")
            manifest = dict(metadata(), files=hashes)
            if copies:
                manifest["storage_copy_fallbacks"] = copies
            dump(stage / "manifest.json", manifest)
            stage.rename(generation)
        manifest_hash = hashlib.sha256((generation / "manifest.json").read_bytes()).hexdigest()
        dump(self.run / "latest-checkpoint.json", {"generation": str(generation), "manifest_sha256": manifest_hash})
        for name, sha in hashes.items():
            self.published.setdefault((name, sha), generation / name)
        return generation

"""Local-disk, frozen-input checks for the opt-in Colab path."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import platform
import re
import subprocess
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
HOT = Path("/content/uaea_work")
CLOUD = Path("/content/drive/MyDrive/UAEA_Cloud")
LOCK = json.loads((HERE / "software-lock.json").read_text())
DEFAULT = json.loads((HERE / "profile.example.json").read_text())


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_name(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value),
            "Invalid batch identifier")
    return value


def hot_path(path):
    """Reject symlink aliases, nested FUSE/bind mounts and noexec roots."""
    path = Path(path)
    require(path.is_absolute() and path == path.resolve() and path.is_relative_to(HOT),
            "Expected a canonical path inside /content/uaea_work")
    ancestor = next(p for p in (path, *path.parents) if p.exists())
    fs, options = subprocess.check_output(
        ["findmnt", "-n", "-o", "FSTYPE,OPTIONS", "-T", ancestor], text=True).split()
    require(fs in {"ext4", "xfs", "overlay", "btrfs"} and "noexec" not in options.split(",")
            and "ro" not in options.split(","), "A writable executable Linux hot disk is required")
    return path


def profile(path=None):
    if path:
        path = Path(path)
        if path.resolve() != HERE / "profile.example.json":
            hot_path(path)
        cfg = json.loads(path.read_text())
    else:
        cfg = DEFAULT.copy()
    require(cfg.keys() == DEFAULT.keys(), "Incomplete or unrecognized cloud profile")
    for k in ("hot_root", "base_url", "model", "context", "projection_override"):
        require(cfg[k] == DEFAULT[k], f"Unexpected cloud {k}")
    for k, hi in (("requests_per_turn", 64), ("output_tokens", 8192), ("turn_timeout_seconds", 3600)):
        require(type(cfg[k]) is int and 1 <= cfg[k] <= hi, f"Invalid {k}")
    for k in ("minimum_free_vram_mib", "minimum_available_ram_mib"):
        require(type(cfg[k]) is int and cfg[k] >= DEFAULT[k], f"Invalid {k}")
    require(type(cfg["gpu_memory_utilization"]) in (float, int) and 0 < cfg["gpu_memory_utilization"] <= .90,
            "Invalid VRAM fraction")
    return cfg


def verify_package(root):
    record = LOCK["codex"]
    expected_version = record["tag"].removeprefix("rust-v")
    layout = json.loads((root / "codex-package.json").read_text())
    require(layout == {"layoutVersion": 1, "version": expected_version, "target": record["target"],
                       "variant": "codex", "entrypoint": "bin/codex", "execServer": "bin/codex-exec-server",
                       "resourcesDir": "codex-resources", "pathDir": "codex-path"}, "Unknown package layout")
    for rel, expected in record["files"].items():
        p = root / rel
        require(p.resolve() == p and p.is_file() and sha(p) == expected, f"Package identity mismatch: {rel}")
        if rel != "codex-package.json":
            require(os.access(p, os.X_OK), f"Non-executable package member: {rel}")
    binary = root / layout["entrypoint"]
    with binary.open("rb") as stream:
        header = stream.read(20)
    require(header[:6] == b"\x7fELF\x02\x01" and header[18:20] == b"\x3e\x00", "Expected Linux x86-64 ELF")
    return binary


def verify_phase():
    archive = hot_path(HOT / "packages/phase1-runtime.tar.gz")
    require(sha(archive) == LOCK["phase1"]["archive_sha256"], "Phase-1 archive differs")
    link = subprocess.check_output(["git", "-C", REPO, "ls-tree", "HEAD", "runtime/phase1-runtime"], text=True)
    require(link.startswith("160000 commit " + LOCK["phase1"]["gitlink"] + "\t"), "Unexpected Git submodule pin")
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf:
            p = REPO / member.name
            require(p.resolve() == p and p.is_relative_to(REPO / "runtime/phase1-runtime"), "Invalid Phase-1 path")
            if member.isdir():
                continue
            require(member.isfile() and sha(p) == hashlib.file_digest(tf.extractfile(member), "sha256").hexdigest(),
                    f"Installed Phase-1 file differs: {member.name}")


@contextmanager
def package_stream(archive):
    if archive.name.endswith(".gz"):
        with tarfile.open(archive, "r|gz") as stream:
            yield stream
        return
    with subprocess.Popen(["zstd", "-qdc", "--", archive], stdout=subprocess.PIPE) as decoder:
        try:
            with tarfile.open(fileobj=decoder.stdout, mode="r|") as stream:
                yield stream
            # Drain frame padding before checking the decoder's exit status.
            while decoder.stdout.read(1024 * 1024):
                pass
        finally:
            decoder.stdout.close()
        require(decoder.wait() == 0, "Incomplete zstd archive")


def verify_distribution(archive, root):
    # Archives may wrap the layout in a release directory. The package manifest
    # identifies that root. Neither tar owner IDs nor extraction timestamps are identity.
    from pathlib import PurePosixPath
    names = subprocess.check_output(["tar", "-tf", archive], text=True).splitlines()
    manifest, = [PurePosixPath(n) for n in names if PurePosixPath(n).name == "codex-package.json"]
    prefix = manifest.parent
    installed = {p.relative_to(root) for p in root.rglob("*") if not p.is_dir() or p.is_symlink()}
    seen = set()
    with package_stream(archive) as stream:
        for m in stream:
            if m.isdir():
                continue
            name = PurePosixPath(m.name).relative_to(prefix)
            path = root / name
            require(not name.is_absolute() and ".." not in name.parts and path.resolve() == path
                    and m.isfile() and name not in seen, "Unexpected package member: " + str(name))
            require(path.is_file() and sha(path) == hashlib.file_digest(stream.extractfile(m), "sha256").hexdigest()
                    and path.stat().st_mode & 0o111 == m.mode & 0o111, "Companion file differs: " + str(name))
            seen.add(name)
    require(seen == installed, "Missing or extra files in installed Harness package")


def package_preflight(archive, root):
    require(platform.system() == "Linux" and platform.machine() == "x86_64", "Cloud execution requires linux-x86_64")
    archive, root = hot_path(archive), hot_path(root)
    digest = LOCK["codex"]["archives"].get(archive.name)
    require(digest and sha(archive) == digest, "Unrecognized Harness archive")
    binary = verify_package(root)
    verify_distribution(archive, root)
    expected_version = LOCK["codex"]["tag"].removeprefix("rust-v")
    version = subprocess.check_output([binary, "--version"], text=True, timeout=20).strip()
    require(version == f"codex-cli {expected_version}", "Unexpected Harness version")
    verify_phase()
    return {"binary": str(binary), "reported_version": version, "archive": archive.name, "archive_sha256": digest,
            "phase1": LOCK["phase1"], **{k: LOCK["codex"][k] for k in ("tag", "commit", "target", "files")}}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("package_root", type=Path)
    args = p.parse_args()
    print(json.dumps(package_preflight(args.archive, args.package_root), indent=2))


if __name__ == "__main__":
    main()

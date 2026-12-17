"""Offline replay; run with python3 -B verify.py. Generated data stay in scratch."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import hashlib
import json
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent


def check_manifest(name, directory):
    for line in (HERE / name).read_text(encoding="utf-8").splitlines():
        expected, rel = line.split("  ", 1)
        actual = hashlib.sha256((directory / rel).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"{rel}: {actual} != {expected}")


def rebuild(path):
    exe = path / "grow"
    subprocess.run(["g++", "-std=c++17", "-O3", str(HERE / "grow.cpp"),
                    "-o", str(exe)], check=True)
    for i, record in enumerate(json.loads((HERE / "archive.json").read_bytes())):
        result = subprocess.run([str(exe), str(231000+i), "1"], check=True,
                                capture_output=True)
        if hashlib.sha256(result.stdout).hexdigest() != record["sha256"]:
            raise ValueError(record["name"])
    print("22e: 16/16 regenerated", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true", help="also rebuild the 16 inputs with g++")
    parser.add_argument("--page", type=Path, help="write an offline HTML replay to a NEW file")
    args = parser.parse_args()
    if not __debug__:
        raise SystemExit("Disable Python optimization for checks")
    for name in ("freeze", "contrast", "sparse", "timing"):
        check_manifest(name+".sha256", HERE)
    with TemporaryDirectory(prefix="twins24-") as tmp:
        scratch = Path(tmp)
        if args.rebuild:
            rebuild(scratch)
        shutil.copyfile(HERE / "archive.json", scratch / "archive.json")

        def run(script, *params):
            subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                            "runpy.run_path(sys.argv.pop(1),run_name='__main__')",
                            str(HERE), str(HERE / (script+".py")), *params],
                           cwd=scratch, check=True, stdout=subprocess.DEVNULL)

        for script, score, result in [
            ("replay", ["summarize"], "results.json"),
            ("contrast", ["check"], "contrast-results.json"),
            ("sparse", ["sparse", "score"], "sparse-results.json"),
            ("timing", ["timing", "score"], "timing-results.json")
        ]:
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda k: run(script, str(k)), range(6)))
            run(*score)
            if json.loads((scratch/result).read_bytes()) != json.loads((HERE/result).read_bytes()):
                raise ValueError(result)
            print(f"{script}: matched", flush=True)
        from ranks import ranks
        if ranks(scratch) != json.loads((HERE / "ranks.json").read_bytes()):
            raise ValueError("ranks.json")
        check_manifest("traces.sha256", scratch)
        print("24/24 trace files matched")
        if args.page:
            run("view")
            with args.page.open("xb") as page:
                page.write((scratch / "第十六名.html").read_bytes())


if __name__ == "__main__":
    main()

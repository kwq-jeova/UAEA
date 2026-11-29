"""Foreground supervisor for one cloud batch and its own G4 process group."""
import argparse
from contextlib import contextmanager
import fcntl
import http.client
import importlib.metadata
import json
import os
import platform
import select
import signal
import sys
import subprocess
import time
from pathlib import Path

from .preflight import DEFAULT, HOT, LOCK, checked_name, hot_path, profile, require, sha
from ..daily.launcher_service import listeners, owns_listeners

PROC = Path("/proc")
PORT = 8100
FRESH = 18


def atomic_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)


def pid_start(pid):
    return (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]


def sample(cfg):
    query = "uuid,name,compute_cap,memory.total,memory.free,driver_version"
    lines = subprocess.check_output(["nvidia-smi", "--query-gpu=" + query, "--format=csv,noheader,nounits"],
                                    text=True, timeout=5).strip().splitlines()
    require(len(lines) == 1, "Single visible G4 required")
    uuid, name, cc, total, free, driver = (v.strip() for v in lines[0].split(","))
    avail = next(int(line.split()[1]) // 1024 for line in (PROC / "meminfo").read_text().splitlines()
                 if line.startswith("MemAvailable:"))
    require("RTX PRO 6000" in name and "Blackwell" in name and cc == "12.0" and int(total) >= 90000,
            "Unsupported GPU for the Bolt G4 profile")
    require(int(free) >= cfg["minimum_free_vram_mib"] and avail >= cfg["minimum_available_ram_mib"],
            "Cloud resource margin exhausted")
    return dict(gpu_uuid=uuid, gpu_name=name, capability=cc, total_mib=int(total), free_mib=int(free),
                ram_available_mib=avail, driver=driver)


def models_ready():
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
    try:
        conn.request("GET", "/v1/models")
        response = conn.getresponse()
        data = response.read(1048576)
        if response.status == 503:
            return False
        require(response.status == 200, "Unexpected model endpoint status")
        items = [x for x in json.loads(data)["data"] if x.get("id") == DEFAULT["model"]]
        require(len(items) == 1 and items[0]["max_model_len"] == DEFAULT["context"], "Model or 64K mismatch")
        return True
    finally:
        conn.close()


def check_ready(directory, batch, cfg):
    state = json.loads((directory / "status.json").read_text())
    require(state["ready"] and state["batch"] == batch and state["profile"] == cfg
            and 0 <= time.monotonic() - state["heartbeat"] <= FRESH, "Stale or foreign cloud service")
    for role in ("supervisor", "service"):
        require(pid_start(state[role]) == state[role + "_start"], "Process identity changed")
    launch = json.loads((directory / "launch.json").read_text())
    require(launch["profile"] == cfg and state["gpu_uuid"] == launch["resources"]["gpu_uuid"],
            "GPU or profile no longer matches the service launch")
    require(os.getpgid(state["service"]) == state["service"]
            and owns_listeners(PROC, state["service"], listeners(PROC, [PORT])[PORT]), "Foreign service socket")
    return state


def launch_args(model, cfg):
    return ["vllm", "serve", str(model), "--host", "127.0.0.1", "--port", str(PORT),
            "--served-model-name", cfg["model"], "--trust-remote-code", "--load-format", "auto",
            "--tensor-parallel-size", "1", "--dtype", "bfloat16", "--max-model-len", str(cfg["context"]),
            "--max-num-seqs", "1", "--max-num-batched-tokens", "256", "--enable-chunked-prefill",
            "--enforce-eager", "--no-enable-prefix-caching", "--gpu-memory-utilization",
            str(cfg["gpu_memory_utilization"]), "--kv-cache-dtype", "auto", "--kv-cache-memory-bytes", "1073741824",
            "--linear-backend", "b12x", "--moe-backend", "b12x", "--attention-backend", "FLASHINFER",
            "--mamba-backend", "flashinfer", "--mamba-cache-dtype", "bfloat16", "--mamba-ssm-cache-dtype",
            "bfloat16", "--mamba-cache-mode", "none", "--language-model-only", "--limit-mm-per-prompt",
            '{"image":0,"video":0,"audio":0}', "--enable-auto-tool-choice", "--tool-call-parser", "qwen3_coder",
            "--exclude-tools-when-tool-choice-none", "--reasoning-parser-plugin",
            str(model / "ultra_v3_reasoning_parser.py"), "--reasoning-parser", "ultra_v3", "--seed", "42"]


@contextmanager
def gpu_lease(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".g4.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another cloud batch owns the GPU") from exc
        yield handle


def supervise(batch, cfg):
    require(platform.system() == "Linux" and platform.machine() == "x86_64", "Cloud host required")
    directory = hot_path(HOT / "services" / checked_name(batch))
    with gpu_lease(directory.parent) as lease:
        supervise_owned(batch, cfg, directory, lease)


def supervise_owned(batch, cfg, directory, lease):
    directory.mkdir(parents=True, exist_ok=False)
    state = {"batch": batch, "profile": cfg, "ready": False}
    proc = None
    stopping = False

    def interrupted(signum, frame):
        nonlocal stopping
        stopping = True

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, interrupted)
        from huggingface_hub import snapshot_download
        bolt = LOCK["bolt"]
        model = hot_path(snapshot_download(bolt["repo"], revision=bolt["revision"],
                                           cache_dir=str(HOT / "models"), local_files_only=True))
        require(model.name == bolt["revision"] and sha(model / "ultra_v3_reasoning_parser.py") ==
                bolt["ultra_v3_reasoning_parser.py"], "Model snapshot or parser mismatch")
        stack = {name: importlib.metadata.version(name) for name in bolt["reference_versions"]}
        for name, ver in stack.items():
            require(ver.split("+")[0] == bolt["reference_versions"][name], "Unvalidated cloud stack: " + name)
        import torch
        require(torch.version.cuda and torch.version.cuda.split(".")[0] == "13", "CUDA 13 build required")
        # CUDA context creation is left to vLLM; this parent only reads package metadata.
        first = sample(cfg)
        require(not listeners(PROC, [PORT])[PORT], "Cloud port is occupied")
        argv = launch_args(model, cfg)
        atomic_json(directory / "launch.json", dict(argv=argv, stack=stack, model=bolt, resources=first,
                        platform=platform.platform(), cpu_count=os.cpu_count(), cuda_build=torch.version.cuda, profile=cfg))
        with (directory / "vllm.log").open("xb") as log:
            proc = subprocess.Popen([sys.executable, "-B", "-m", __package__ + ".service_owner", *argv],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                    start_new_session=True, bufsize=0, pass_fds=(lease.fileno(),))
        require(select.select([proc.stdout], [], [], 8)[0], "Cloud service owner did not start")
        service_pid = json.loads(proc.stdout.readline())["pid"]
        state.update(supervisor=os.getpid(), supervisor_start=pid_start(os.getpid()),
                     service=service_pid, service_start=pid_start(service_pid))
        start = time.monotonic()
        while not stopping:
            require(proc.poll() is None, "vLLM exited")
            fresh = sample(cfg)
            require(fresh["gpu_uuid"] == first["gpu_uuid"], "GPU identity changed")
            sockets = listeners(PROC, [PORT])[PORT]
            if sockets:
                require(owns_listeners(PROC, service_pid, sockets), "Foreign listener")
            ready = bool(sockets) and models_ready()
            require(ready or not state["ready"] and time.monotonic() - start < 900, "Service readiness lost or timed out")
            state.update(fresh, ready=ready, heartbeat=time.monotonic())
            atomic_json(directory / "status.json", state)
            proc.stdin.write(b".")
            time.sleep(3)
    except BaseException as exc:
        state["error"] = str(exc)
        raise
    finally:
        state.update(ready=False, stopped=True, heartbeat=time.monotonic())
        try:
            atomic_json(directory / "status.json", state)
        finally:
            if proc:
                proc.stdin.close()
                proc.stdout.close()
                proc.wait(timeout=15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch")
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args()
    supervise(args.batch, profile(args.profile))

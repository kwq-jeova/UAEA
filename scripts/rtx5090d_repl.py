"""Managed local service settings for the Windows 5090D interactive launcher."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys


MODEL = "gpt-oss-20b"
PORT = 8000
TOKEN_SHA = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def harmony_sidecar_payload(request):
    # Harmony controls reasoning via Responses, not Bolt's chat-template flag.
    payload = {k: v for k, v in request.items() if k != "chat_template_kwargs"}
    payload["reasoning"] = {"effort": "low"}
    return payload


def run_daily(mode, result_dir, codex, process):
    """Use the Daily pilot and checkpoint gates, not a second research loop."""
    home = Path.home() / ".local/share/uaea/daily-5090d/0.177.0"
    os.environ.update(UAEA_RUNTIME_BASE=str(home), UAEA_HARNESS_BIN=str(codex),
                      UAEA_DAILY_ADAPTER=MODEL)
    sys.path.insert(0, str(Path(__file__).resolve().parent / "research/daily"))
    import pilot
    from daily_goal_sidecar import call_responses_endpoint
    pilot.study.GOAL_SIDECAR_CLIENT = lambda request: call_responses_endpoint(
        f"http://127.0.0.1:{PORT}", harmony_sidecar_payload(request))
    rehearsal = mode == "rehearsal"
    profile = result_dir.name if rehearsal else mode
    projection = "shadow_capture" if mode == "shadow" else "guarded_projection"
    data = home / ("rehearsal-profiles" if rehearsal else "real-user") / profile
    (result_dir / "daily.json").write_text(json.dumps({
        "profile": str(data), "projection": projection, "rehearsal": rehearsal,
        "sidecar_reasoning_effort": "low", "inline_interpretation": False,
    }) + "\n", encoding="utf-8")
    print(f"[5090D] Daily {projection} | {data} | /quit", flush=True)
    argv = ["--profile", profile, "--goal-sidecar", "--goal-projection-mode", projection]
    if rehearsal:
        argv.append("--rehearsal")
    return pilot.main(argv, managed_rtx=process) or 0


def check_service_port(port):
    # Match Linux server restart semantics; a live listener still blocks this bind.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(1)


def start_service(log_path, venv, model_root):
    gpu = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], text=True
    ).strip()
    if gpu != "NVIDIA GeForce RTX 5090 D v2":
        raise RuntimeError(f"5090D profile does not match GPU: {gpu!r}")
    check_service_port(PORT)
    encodings = Path.home() / ".local/share/uaea/harmony-encodings"
    vocab = encodings / "o200k_base.tiktoken"
    if hashlib.sha256(vocab.read_bytes()).hexdigest() != TOKEN_SHA:
        raise RuntimeError(f"Invalid offline Harmony vocabulary: {vocab}")
    env = os.environ.copy()
    env.pop("SERPAPI_KEY", None)
    env.update(TIKTOKEN_ENCODINGS_BASE=str(encodings), HF_HUB_OFFLINE="1",
               VLLM_USE_FLASHINFER_SAMPLER="0")
    command = [str(venv / "bin/vllm"), "serve", str(model_root), "--served-model-name", MODEL,
               "--host", "127.0.0.1", "--port", str(PORT), "--max-model-len", "32768",
               "--gpu-memory-utilization", "0.85", "--max-num-seqs", "1", "--enable-auto-tool-choice",
               "--tool-call-parser", "openai", "--reasoning-parser", "openai_gptoss"]
    with log_path.open("x", encoding="utf-8") as log:
        print(f"[5090D] gpu={gpu} offline_vocab={vocab} sha256={TOKEN_SHA}", file=log, flush=True)
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, env=env, start_new_session=True)

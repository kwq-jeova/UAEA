"""Managed local service settings for the Windows 5090D interactive launcher."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys


MODEL = "gpt-oss-20b"
# Harmony counts reasoning and the final JSON together. Host proposal caps are separate.
V3_OUTPUT_TOKENS = 1536
V3_EFFORT = "medium"
# Keep two eligible references when they fit; neither supersedes or authorizes the other.
V3_WORKING_MEMORY_MODE = "soft_reference"
PORT = 8000
DAILY_DIR = Path(__file__).resolve().parent / "research/daily"
DAILY_HOME = Path.home() / ".local/share/uaea/daily-5090d/0.177.0"
SERVICE_LOCK = DAILY_HOME.parent / "managed-8000.lock"
TOKEN_SHA = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def harmony_sidecar_payload(request):
    # Harmony controls reasoning via Responses, not Bolt's chat-template flag.
    payload = {k: v for k, v in request.items() if k != "chat_template_kwargs"}
    payload["reasoning"] = {"effort": "low"}
    return payload


def harmony_v3_transport(base_url, request, out):
    from harness.harmony_stream import HarmonyReasoningProof
    from research.goal_v3.sidecar_v3 import V3_SIDECAR_CHANNEL, invoke_responses_sse_http

    metadata = request.get("metadata")
    if (not isinstance(metadata, dict) or metadata.get("protocol_version") != "3"
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items())):
        raise ValueError('Expected string metadata with protocol_version="3" for 5090D Goal v3')
    if (request["model"] != MODEL or metadata.get("uaea_sidecar_channel") != V3_SIDECAR_CHANNEL
            or request["tools"] != [] or request["tool_choice"] != "none"):
        raise ValueError("Expected a tool-free 5090D Goal v3 sidecar request")
    wire = harmony_sidecar_payload(request)
    wire["reasoning"] = {"effort": V3_EFFORT}
    response = invoke_responses_sse_http(base_url, wire)
    proof = HarmonyReasoningProof()
    raw = response["sse_events"]
    events = [proof.observe(event) for event in raw]
    audit = {
        "sidecar_prompt_sha256": hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        "wire_sha256": hashlib.sha256(json.dumps(wire, ensure_ascii=False).encode()).hexdigest(),
        "http_status": response["http_status"],
        "reasoning_effort": V3_EFFORT,
        "max_output_tokens": wire["max_output_tokens"],
        "reasoning_status_bound": any(a is not b for a, b in zip(raw, events)),
    }
    (out / "goal-sidecar-v3-transport.json").write_text(json.dumps(audit) + "\n", encoding="utf-8")
    return dict(response, sse_events=events)


def configure_daily():
    # Catalog queries and inference must resolve exactly the same WSL profile.
    for key in ("UAEA_DAILY_CONFIG", "UAEA_HARNESS_BIN", "UAEA_LAUNCH_BUNDLE",
                "UAEA_B1_RETENTION_INTERVAL", "UAEA_B1_MAMBA_SSM_DTYPE"):
        os.environ.pop(key, None)
    os.environ.update(UAEA_RUNTIME_BASE=str(DAILY_HOME), UAEA_DAILY_ADAPTER=MODEL)
    sys.path.insert(0, str(DAILY_DIR))


def daily_arguments(args, result_dir):
    mode = args.rtx_daily
    rehearsal = mode in ("rehearsal", "rehearsal-v3")
    if mode == "menu":
        profile = args.rtx_session
        projection = args.rtx_goal_mode
    else:
        profile = result_dir.name if rehearsal else mode
        projection = "shadow_capture" if mode == "shadow" else "guarded_projection"
    data = DAILY_HOME / ("rehearsal-profiles" if rehearsal else "real-user") / profile
    argv = ["--profile", profile]
    if mode == "menu":
        argv.extend(["--expected-profile", args.expected_profile])
        if args.branch_from:
            source = args.branch_from.resolve(strict=True)
            if (source.parent.name != "runs" or source.parent.parent.parent != data.parent.resolve()
                    or not source.name.startswith("turn-")):
                raise ValueError("Branch checkpoint is outside the 5090D Daily catalog")
            argv.extend(["--branch-from", str(source)])
    if projection != "baseline":
        argv.extend(["--goal-sidecar", "--goal-projection-mode", projection])
    if rehearsal:
        argv.append("--rehearsal")
    if mode == "rehearsal-v3":
        argv.extend(["--goal-protocol", "3", "--working-memory-mode", V3_WORKING_MEMORY_MODE,
                     "--v3-control-root", str(DAILY_HOME / "rehearsal-control" / profile)])
    return data, projection, argv


def run_daily(args, result_dir, process):
    """Use the Daily pilot and checkpoint gates, not a second research loop."""
    configure_daily()
    os.environ["UAEA_HARNESS_BIN"] = str(args.codex_bin)
    import pilot
    from daily_goal_sidecar import call_responses_endpoint
    pilot.study.GOAL_SIDECAR_CLIENT = lambda request: call_responses_endpoint(
        f"http://127.0.0.1:{PORT}", harmony_sidecar_payload(request))
    data, projection, argv = daily_arguments(args, result_dir)
    (result_dir / "daily.json").write_text(json.dumps({
        "profile": str(data), "projection": projection, "rehearsal": "--rehearsal" in argv,
        "goal_protocol": 3 if args.rtx_daily == "rehearsal-v3" else 2,
        "working_memory_mode": V3_WORKING_MEMORY_MODE if args.rtx_daily == "rehearsal-v3" else "off",
        "entry": args.rtx_daily, "expected_profile": args.expected_profile,
        "sidecar_reasoning_effort": V3_EFFORT if args.rtx_daily == "rehearsal-v3" else "low",
        "inline_interpretation": False,
    }) + "\n", encoding="utf-8")
    print(f"[5090D] Daily {projection} | {data} | /quit", flush=True)
    return pilot.main(argv, managed_rtx=process) or 0


@contextmanager
def managed_slot():
    # The port is still free while vLLM loads. Both REPL and Daily share this GPU.
    import fcntl
    SERVICE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with SERVICE_LOCK.open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def check_service_port(port):
    # Match Linux server restart semantics; a live listener still blocks this bind.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(1)


def check_gpu():
    gpu = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], text=True
    ).strip()
    if gpu != "NVIDIA GeForce RTX 5090 D v2":
        raise RuntimeError(f"5090D profile does not match GPU: {gpu!r}")
    return gpu


def start_service(log_path, venv, model_root):
    gpu = check_gpu()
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


if __name__ == "__main__":
    if sys.argv[1:2] == ["session_manager"]:
        configure_daily()
        import session_manager
        sys.argv.pop(1)
        sys.exit(session_manager.main())
    if sys.argv[1:] != ["launcher_service", "status"]:
        raise SystemExit("5090D supports session_manager or launcher_service status only")
    configure_daily()
    from launcher_service import lock_held
    try:
        if lock_held(SERVICE_LOCK):
            state, detail = "managed_busy", "已有 5090D 会话正在启动或使用模型，请先退出原会话。"
        else:
            check_gpu()
            check_service_port(PORT)
            state, detail = "stopped", f"127.0.0.1:{PORT} 空闲，进入会话时启动"
    except OSError as exc:
        state, detail = "blocked", f"无法核实 GPU 或端口 {PORT}，不会接管其他服务：{exc}"
    except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        state, detail = "blocked", str(exc)
    print(json.dumps(dict(state=state, detail=detail, stop_allowed=False)))

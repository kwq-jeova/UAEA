from pathlib import Path
import os, sys, time, json, socket, subprocess, fcntl, urllib.request
CFG=json.loads(Path(__file__).with_name("config.json").read_text())
ROOT=Path(CFG["linux_root"])
OUT=Path(sys.argv[1]).resolve()
CASE=sys.argv[2]
assert OUT.is_relative_to(ROOT/"records") and OUT.is_dir()
assert CASE in ("service","guard_smoke_limit","guard_smoke_stale")
D=OUT/CASE
def save(name,value):
    p=D/name
    t=p.with_suffix(".tmp"); t.write_text(json.dumps(value,indent=2)); t.replace(p)
if CASE != "service":
    child=subprocess.Popen([sys.executable,"-B","-c","import time; time.sleep(100)"])
    save("phase.json",{"ready":True,"simulation":True,"pid":os.getpid(),"child":child.pid})
    time.sleep(100)
    raise SystemExit(0)
lock=(ROOT/"launch/service.lock").open("a")
fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
url="http://127.0.0.1:"+str(CFG["port"])
for port in (*CFG["conflicting_ports"], CFG["port"]):
    with socket.socket() as s:
        s.settimeout(1)
        if s.connect_ex(("127.0.0.1",port)) == 0:
            raise RuntimeError(f"Port {port} occupied; refusing simultaneous service")
pids=subprocess.check_output(["nvidia-smi","--query-compute-apps=pid","--format=csv,noheader,nounits"],text=True,timeout=3).strip()
if pids:
    raise RuntimeError("Existing GPU compute process; refusing simultaneous model load")
args=json.loads((Path(__file__).resolve().parent/'bolt-serve-args.json').read_text())
EXPECTED_CG_CC={"mode":0,"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1]}
assert "--exclude-tools-when-tool-choice-none" in args
assert "--enforce-eager" not in args, "Official 64K CG launch must not pass --enforce-eager"
assert "--compilation-config" in args, "Missing --compilation-config"
assert json.loads(args[args.index("--compilation-config")+1]) == EXPECTED_CG_CC
assert args[args.index("--kv-cache-memory-bytes")+1] == "1073741824"
assert args[args.index("--max-model-len")+1] == "65536"
model=Path(args[0])
index=json.loads((model/"model.safetensors.index.json").read_text())
shards=set(index["weight_map"].values())
assert len(shards)==90 and all((model/f).is_file() and (model/f).stat().st_size>0 for f in shards)
cmd=[str(ROOT/"venv/bin/vllm"),"serve",*args]
with (OUT/"model-attempt.json").open("x") as f:
    json.dump({"utc":time.time(),"command":cmd,"retry":False},f,indent=2)
started=time.monotonic()
p=None
try:
    with (D/"vllm.stdout.log").open("w") as out,(D/"vllm.stderr.log").open("w") as err:
        p=subprocess.Popen(cmd,stdout=out,stderr=err)
    client=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline=time.monotonic()+900
    while p.poll() is None:
        try:
            with client.open(url+"/health",timeout=1) as response:
                if response.status==200:break
        except (OSError,ValueError):pass
        if time.monotonic()>deadline:raise TimeoutError("Service readiness timeout; no retry")
        time.sleep(1)
    if p.poll() is not None:raise RuntimeError(f"vLLM exited before readiness: {p.returncode}")
    manifest_run_id=json.loads((D/"manifest.json").read_text()).get("run_id") if (D/"manifest.json").is_file() else None
    live_cmd=[x for x in Path(f"/proc/{p.pid}/cmdline").read_bytes().decode("utf-8",errors="replace").split("\x00") if x]
    assert "--enforce-eager" not in live_cmd
    live_cc=json.loads(live_cmd[live_cmd.index("--compilation-config")+1])
    assert live_cc == EXPECTED_CG_CC
    assert live_cmd[live_cmd.index("--max-model-len")+1] == str(CFG["context"])
    assert live_cmd[live_cmd.index("--kv-cache-memory-bytes")+1] == str(CFG["fixed_kv_bytes"])
    save("ready.json",{
        "ready":True,"model":CFG["model"],"url":url,"context":CFG["context"],
        "fixed_kv_bytes":CFG["fixed_kv_bytes"],"compilation_config":live_cc,
        "enforce_eager":False,"run_id":manifest_run_id,"service_pid":p.pid,
        "verified_cmdline_args":{
            "max_model_len":CFG["context"],
            "kv_cache_memory_bytes":CFG["fixed_kv_bytes"],
            "compilation_config":live_cc,
            "enforce_eager":False,
        },
        "seconds":time.monotonic()-started,
    })
    print("READY",url,CFG["model"],flush=True)
    code=p.wait()
    save("outcome.json",{"exit_code":code,"seconds":time.monotonic()-started})
    raise SystemExit(code)
finally:
    if p and p.poll() is None:
        p.terminate()
        try:p.wait(timeout=5)
        except subprocess.TimeoutExpired:p.kill();p.wait(timeout=3)

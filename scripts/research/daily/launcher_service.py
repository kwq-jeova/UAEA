"""PowerShell launcher backend. Only the installed Guard can start or stop Bolt."""
import argparse
import fcntl
import json
import os
import stat
from pathlib import Path
import subprocess
import tempfile
import time


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def result(state, detail, **extra):
    return {"state": state, "detail": detail, "stop_allowed": False, **extra}


def lock_held(path):
    """Read kernel advisory-lock records. A concurrent Guard startup must never
    fail its nonblocking exclusive flock because status briefly held a shared lock.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("服务锁文件身份异常")
    identity = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1] == "FLOCK":
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == identity:
                return True
    return False


def startup_pending(path):
    # The launcher hands its lock to a detached foreground shell. After the
    # original opener exits this flock can be invisible in /proc/locks. Probe
    # only our own coordination file here; never acquire the Guard's service lock.
    try:
        with path.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def processes(proc):
    return (p for p in proc.iterdir() if p.name.isdigit())


def controllers(proc, records, controller):
    """Match the persistent Guard workers' interpreter/script/record/action argv."""
    found = []
    for p in processes(proc):
        try:
            args = [os.fsdecode(a) for a in (p / "cmdline").read_bytes().split(b"\0") if a]
        except (FileNotFoundError, ProcessLookupError):
            continue
        if len(args) not in (5, 6) or args[1] != "-B" or Path(args[2]).name != "guard_ctl.py":
            continue
        case = tuple(args[4:])
        if case not in {("metrics_watch",), ("supervise", "service"),
                        ("supervise", "guard_smoke_limit"), ("supervise", "guard_smoke_stale")}:
            continue
        run = Path(args[3])
        if run.parent.resolve() != records:
            continue
        if run.resolve() != run or Path(args[2]).resolve() != controller:
            raise ValueError("发现其他安装或无法验证归属的 Guard")
        try:
            if (p / "exe").resolve(strict=True) != Path("/usr/bin/python3").resolve(strict=True):
                raise ValueError("Guard 进程的解释器归属无法核实")
        except (FileNotFoundError, ProcessLookupError):
            continue
        found.append((run, case, int(p.name)))
    return found


def listeners(proc, ports):
    found = {port: set() for port in ports}
    for table in ("tcp", "tcp6"):
        path = proc / "net" / table
        if table == "tcp6" and not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            fields = line.split()
            port = int(fields[1].split(":")[1], 16)
            if fields[3] == "0A" and port in found:
                found[port].add(f"socket:[{fields[9]}]")
    return found


def owns_listeners(proc, pgid, inodes):
    """All listeners on the configured port must occur in the verified service group."""
    if not inodes:
        return False
    pending = inodes.copy()
    for p in processes(proc):
        try:
            stat = (p / "stat").read_text().rsplit(")", 1)[1].split()
            if int(stat[2]) != pgid:
                continue
            for fd in (p / "fd").iterdir():
                try:
                    pending.discard(os.readlink(fd))
                except FileNotFoundError:
                    continue
        except (FileNotFoundError, ProcessLookupError):
            continue
    return not pending


def verify_guard(run):
    # Import only for a live, ready candidate. Matches Daily's own freshness check.
    import pilot
    pilot.owned_guard(run)


class Service:
    def __init__(self, cfg, bundle, proc=Path("/proc")):
        self.bundle = bundle.resolve()
        self.controller = self.bundle / "isolated-launch/guard_ctl.py"
        self.root = Path(cfg["linux_root"]).resolve(strict=True)
        self.records = self.root / "records"
        self.proc = proc
        self.port = cfg["port"]
        self.ports = (self.port, *cfg["conflicting_ports"])
        if not all(type(p) is int and 1 <= p <= 65535 for p in self.ports):
            raise ValueError("服务端口配置不完整")
        self.launch = self.root / "launch"
        self.runtime_logs = self.root / "runs" / "launcher-logs"
        self.start_lock = self.runtime_logs / ".daily-launcher-service.lock"

    def status(self):
        workers = controllers(self.proc, self.records, self.controller)
        runs = {run for run, _, _ in workers}
        sockets = listeners(self.proc, self.ports)
        if any(sockets[p] for p in self.ports if p != self.port):
            return result("blocked", "Guard 配置中的冲突端口正在使用")
        if len(runs) > 1:
            return result("blocked", "多个 Guard 同时活动，无法确认所有者")
        if not runs:
            if sockets[self.port] or lock_held(self.launch / "service.lock"):
                return result("blocked", "端口或服务锁已占用，无法确认属于当前 Guard")
            # A launcher started before the path change can still own the old lock.
            if startup_pending(self.start_lock) or startup_pending(self.launch / self.start_lock.name):
                return result("starting", "受保护启动器正在运行，等待 Guard")
            return result("stopped", "服务已停止，无活动 Guard")
        run, = runs
        supervis = [pid for _, case, pid in workers if case == ("supervise", "service")]
        args = {"run_id": run.name, "guard": str(run)}
        service = run / "service"
        if (run / "monitor-exception.json").exists() or (service / "cancel.json").exists():
            return result("blocked", "Guard 正在收尾或已报告异常，等待资源释放", **args)
        if not (service / "ready.json").is_file():
            if sockets[self.port]:
                # During model warmup its port can bind before ready.json is published.
                m = read_json(service / "manifest.json")
                if supervis != [m["supervisor"]] or not owns_listeners(self.proc, m["pgid"], sockets[self.port]):
                    return result("blocked", "加载中端口归属未核实", **args)
            return result("starting", "Guard 正在自检或加载模型", **args)
        m = read_json(service / "manifest.json")
        if m["case"] != "service" or supervis != [m["supervisor"]]:
            return result("blocked", "服务监护进程与记录不符", **args)
        verify_guard(run)
        if not owns_listeners(self.proc, m["pgid"], listeners(self.proc, [self.port])[self.port]):
            return result("blocked", "监听套接字无法归属到已验证的服务进程组", **args)
        policy = read_json(run / "run-policy.json")
        manual = m.get("lifecycle_mode") == policy.get("mode") == "manual"
        host = read_json(run / "host-metrics.json")
        if host["run_id"] != m["run_id"] or host["valid"] is not True:
            return result("blocked", "资源采样已变更", **args)
        metrics = {"commit_available_bytes": host["commit_limit"] - host["commit_used"],
                   "gpu_dedicated_bytes": host["gpu_dedicated_usage"], "gpu_shared_bytes": host["gpu_shared_usage"]}
        summary = "Windows Commit 余量 %.1f GiB · GPU 专用 %.1f GiB · GPU 共享 %.1f GiB" % tuple(
            n / 2**30 for n in metrics.values())
        return result("ready", "服务已就绪，Guard 心跳和端口归属已核验", **args, stop_allowed=manual,
                      metrics=metrics, metrics_summary=summary)

    def start(self):
        current = self.status()
        if current["state"] != "stopped":
            return result("blocked", "未启动新服务。" + current["detail"])
        # The foreground shell retains this inherited lock while the supported entry
        # runs Windows Guard. Browsing/closing PowerShell does not own this process.
        if not (self.bundle / "start.sh").is_file():
            return result("blocked", "找不到已安装的受保护模型启动入口")
        self.runtime_logs.mkdir(parents=True, exist_ok=True)
        with self.start_lock.open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return result("blocked", "已有启动请求，等待 Guard")
            with tempfile.NamedTemporaryFile(dir=self.runtime_logs, prefix="daily-launcher-", suffix=".log", delete=False) as log:
                subprocess.Popen(["bash", "-c", 'bash "$1"; exit $?', "uaea-launch", str(self.bundle / "start.sh")],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                 pass_fds=(lock.fileno(),))
        return result("starting", "受保护启动入口已提交。启动日志：" + log.name, log=log.name)

    def stop(self, expected, wait=12):
        current = self.status()
        if not expected or not current["stop_allowed"] or current.get("run_id") != expected:
            return result("blocked", "当前 Guard 与已确认的手动服务不一致，未提交停止请求")
        service = self.records / expected / "service"
        if service.resolve() != service or not service.is_dir():
            return result("blocked", "停止目标目录无法核实")
        # Guard reacts to file existence; never call guard_ctl stop's timeout-kill
        # fallback. Bind cancellation to this immutable run, not a PID or port.
        with (service / "cancel.json").open("x", encoding="utf-8") as f:
            json.dump({"requested_utc": time.time(), "requested_by": "uaea_launcher", "run": expected}, f)
        deadline = time.monotonic() + wait
        state = service / "state.json"
        confirmed = False
        while time.monotonic() < deadline:
            if not confirmed and state.is_file():
                record = read_json(state)
                if (record.get("done") is not True or record.get("remaining") != []
                        or record.get("guard_reason") != "CONTROLLER_STOP"):
                    return result("blocked", "Guard 已发布终态，未证实本次正常停机，请查看 " + str(state))
                confirmed = True
            if confirmed and not listeners(self.proc, [self.port])[self.port] and not lock_held(self.launch / "service.lock"):
                return result("stopped", "本次 Guard 确认模型进程已退出，端口和服务锁已释放", run_id=expected)
            time.sleep(.1)
        detail = ("Guard 已确认模型退出，端口或服务锁仍被占用。"
                  if confirmed else "停机已申请，尚未取得 Guard 完成回执。")
        return result("blocked", detail + "请稍后查看状态。", run_id=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "start", "stop"))
    parser.add_argument("--run-id", help="run_id from the user's confirmed status")
    args = parser.parse_args()
    try:
        from daily_paths import launch_bundle_dir, launch_config
        service = Service(launch_config(), launch_bundle_dir())
        value = service.stop(args.run_id) if args.action == "stop" else getattr(service, args.action)()
    except Exception as exc:
        value = result("blocked", f"Guard 无法核实：{type(exc).__name__}: {exc}")
    print(json.dumps(value, ensure_ascii=False))
    return int(args.action != "status" and value["state"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())

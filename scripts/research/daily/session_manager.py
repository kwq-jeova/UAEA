"""Local Daily session picker backend. Listing and recovery inspection never load a model."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import uuid

from daily_paths import DATA

GROUPS = ("real-user", "cpu-profiles", "rehearsal-profiles")
META = ".uaea-session-manager"
APPROVAL = "uaea.session-audit-release.v1"
AUDIT_HOLD = "uaea.session-audit-hold.v1"
REVIEW_NEEDED = "外部审计依赖未核清或核准已过期"


def valid(name):
    if not name or len(name) > 120 or not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("会话名仅支持字母、数字、下划线和短横线，最多 120 个字符")
    return name


def safe_dir(path, *, exists=True):
    if path.resolve(strict=exists) != path or (exists and not path.is_dir()):
        raise ValueError("目录身份异常，拒绝操作：" + str(path))
    return path


def load(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("记录缺失或路径异常：" + str(path))
    with path.open(encoding="utf8") as f:
        value = json.load(f)
    if not isinstance(value, dict):
        raise ValueError("记录格式异常：" + str(path))
    return value


def stored(path):
    return load(path) if os.path.lexists(path) else {}


def write(path, value):
    safe_dir(path.parent, exists=False)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(value, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def lease(path, exclusive=False):
    safe_dir(path)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("有 Daily 会话或管理操作正在使用数据目录，请稍后再试") from exc
        yield
    finally:
        os.close(fd)


def origin_home(source):
    p = Path(source).resolve()
    if p.parent.name == "runs" and p.parent.parent.parent.name in GROUPS:
        return p.parent.parent
    return None


def profile_identity(home):
    info = safe_dir(home).stat()
    result = f"{info.st_dev}:{info.st_ino}"
    if home.parent.name == "real-user":
        record = stored(home.parent.parent / META / "created" / (home.name + ".json"))
        if record.get("dev") == info.st_dev and record.get("ino") == info.st_ino and record.get("birth"):
            result += ":" + record["birth"]
    return result


@contextmanager
def runtime_lease(base, profile, branch, expected=None):
    """Serialize CLI startups (including direct pilot/--from) with permanent removal."""
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    source_home = origin_home(branch) if branch else None
    bases = {base}
    if source_home is not None:
        bases.add(source_home.parent.parent)
    with ExitStack() as stack:
        for root in sorted(bases):
            stack.enter_context(lease(root))
        paths = [profile] + ([source_home] if source_home is not None else [])
        for home in paths:
            if home.parent.name == "real-user":
                marker = home.parent.parent / META / "pending" / (home.name + ".json")
                if os.path.lexists(marker):
                    raise ValueError("会话或分支来源正在永久清理，请先完成已确认的清理")
        if expected is not None and (not profile.is_dir() or profile_identity(profile) != expected):
            raise ValueError("所选会话已删除或已替换，请重新选择")
        yield


def pin_external_branch(home, source):
    """Record a conservative pin if a managed source is used outside its normal catalog."""
    parent = origin_home(source)
    if parent is None or parent.parent.name != "real-user":
        return
    base = parent.parent.parent
    if home.parent in [base / group for group in GROUPS]:
        return
    managed = base / META / "created" / (parent.name + ".json")
    if managed.is_file():
        dst = str(home.resolve())
        key = hashlib.sha256(dst.encode()).hexdigest()
        write(base / META / "external" / parent.name / (key + ".json"), {"destination": dst})


def kernel_flocks():
    """Snapshot Linux flock owners without competing with a nonblocking Daily startup."""
    owners = set()
    with open("/proc/locks", encoding="ascii") as entries:
        for line in entries:
            fields = line.split()
            if "FLOCK" not in fields or "->" in fields:
                continue
            identity = fields[fields.index("FLOCK") + 4]
            major, minor, inode = identity.split(":")
            owners.add((os.makedev(int(major, 16), int(minor, 16)), int(inode)))
    return owners


def busy(home, owners=None, probe=False):
    path = home / "session.lock"
    if not os.path.lexists(path):
        return False
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("会话锁不是普通文件")
    if not probe:
        owner_set = kernel_flocks() if owners is None else owners
        return (info.st_dev, info.st_ino) in owner_set
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("会话锁不是普通文件")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def mounts():
    # st_dev alone misses bind mounts on the same filesystem. Never recurse into either.
    with open("/proc/self/mountinfo", encoding="utf8") as f:
        return {os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]),
                                   os.fsencode(line.split()[4]))) for line in f}


def usage(paths, mountpoints, aggregate=None):
    """Allocated blocks; release counts only inodes for which all links are in the deletion set."""
    items = {}
    links = Counter()
    fingerprint = hashlib.sha256()
    pending = list(paths)
    while pending:
        path = pending.pop()
        if str(path) in mountpoints:
            raise ValueError("目录中存在独立挂载：" + str(path))
        info = path.lstat()
        key = info.st_dev, info.st_ino
        directory = stat.S_ISDIR(info.st_mode)
        if directory:
            with os.scandir(path) as iterator:
                pending.extend(sorted((Path(e.path) for e in iterator), reverse=True))
        signature = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                     info.st_nlink, info.st_ctime_ns, info.st_mtime_ns, info.st_blocks)
        fingerprint.update(os.fsencode(path) + b"\0" + repr(signature).encode() + b"\0")
        items[key] = (info.st_blocks * 512, 1 if directory else info.st_nlink)
        links[key] += 1
    if aggregate is not None:
        aggregate.update({k: v[0] for k, v in items.items()})
    return (sum(v[0] for v in items.values()),
            sum(v[0] for k, v in items.items() if links[k] == v[1]), fingerprint.hexdigest())


class Catalog:
    def __init__(self, base=DATA):
        self.base = Path(base).absolute()
        self.profiles = self.base / "real-user"
        self.meta = self.base / META

    def mark(self, kind, name):
        safe_dir(self.meta / kind, exists=False)
        return self.meta / kind / (valid(name) + ".json")

    def home(self, name):
        return safe_dir(self.profiles / valid(name))

    def new(self, name):
        safe_dir(self.profiles, exists=False)
        self.profiles.mkdir(mode=0o700, exist_ok=True, parents=True)
        with lease(self.base):
            home = self.profiles / valid(name)
            if self.mark("pending", name).exists() or self.mark("created", name).exists():
                raise ValueError("该名称已有管理记录")
            home.mkdir(mode=0o700)
            try:
                info = home.stat()
                write(self.mark("created", name), {"dev": info.st_dev, "ino": info.st_ino, "birth": uuid.uuid4().hex})
            except BaseException:
                home.rmdir()
                raise
            return {"name": name, "created": True, "profile_identity": profile_identity(home)}

    def visibility(self, name, hide):
        with lease(self.base):
            if self.transaction(name):
                raise ValueError("已确认永久清理，只能继续原清理")
            home = self.home(name)
            p = self.mark("hidden", name)
            if hide:
                write(p, {"dev": home.stat().st_dev, "ino": home.stat().st_ino})
            else:
                p.unlink(missing_ok=True)
        return {"name": name, "hidden": hide}

    def index(self, probe_busy=False):
        owners = None if probe_busy else kernel_flocks()
        edges = defaultdict(set)
        errors = []
        active = []
        for group in GROUPS:
            root = self.base / group
            if not os.path.lexists(root):
                continue
            safe_dir(root)
            for home in sorted(root.iterdir()):
                label = home.name if group == "real-user" else group + "/" + home.name
                try:
                    safe_dir(home)
                    if busy(home, owners, probe_busy):
                        active.append(label)
                    origin = stored(home / "branch-origin.json")
                    refs = []
                    if origin or (home / "branch-origin.json").exists():
                        refs.append(origin["source"])
                    for meta, key in (("latest.json", "checkpoint"), ("needs-review.json", "attempt")):
                        if os.path.lexists(home / meta):
                            record = load(home / meta)
                            # A stop latch may exist before an attempt was created.
                            if meta == "latest.json" or key in record:
                                refs.append(record[key])
                    runs = home / "runs"
                    if os.path.lexists(runs):
                        for run in safe_dir(runs).iterdir():
                            proof = load(safe_dir(run) / "restore-proof.json")
                            if proof.get("fresh") is True:
                                if proof.get("source") not in (None, "None"):
                                    raise ValueError("新会话标记与恢复来源冲突")
                            else:
                                refs.append(proof["source"])
                            copied = stored(run / "native-copy-proof.json")
                            if copied:
                                original = Path(copied["rollout_original"])
                                root = next((p for p in original.parents if p.name == "codex-home"), None)
                                if root is None or not original.is_absolute():
                                    raise ValueError("Native 副本缺少可核实来源")
                                if root.parent.parent == self.base / "sealed/live/runs":
                                    seal_proof = load(root.parent / "native-copy-proof.json")
                                    owner = Path(seal_proof["rollout_original"])
                                    owner_run = next((p for p in owner.parents if origin_home(p)), None)
                                    if owner_run is None:
                                        raise ValueError("Native 封存副本缺少会话来源")
                                    refs.append(str(owner_run))
                                elif origin_home(root.parent):
                                    refs.append(str(root.parent))
                            manifest = stored(run / "resume-manifest.json")
                            pointer = manifest.get("native_home")
                            if pointer:
                                native = Path(pointer)
                                usual = self.base / "sealed/live/runs" / run.name / "codex-home"
                                if native != usual:
                                    # A second profile can point directly at the same sealed Native copy.
                                    copy = load(safe_dir(native.parent) / "native-copy-proof.json")
                                    original = Path(copy["rollout_original"]).resolve(strict=True)
                                    owner_run = next((p for p in original.parents if origin_home(p)), None)
                                    if owner_run is None:
                                        raise ValueError("封存目录未能追溯到所属会话")
                                    refs.append(str(owner_run))
                    for ref in refs:
                        if not isinstance(ref, str) or not Path(ref).is_absolute():
                            raise ValueError("无效的恢复来源")
                        parent = origin_home(ref)
                        if parent and parent != home and parent.parent == self.profiles:
                            edges[parent.name].add(label)
                except (OSError, KeyError, ValueError, TypeError) as exc:
                    errors.append(label + "：" + str(exc))
        return edges, errors, active

    def owned(self, home):
        """Seal ownership must match both the expected sibling location and original run."""
        roots = [home]
        problems = []
        runs = home / "runs"
        if not os.path.lexists(runs):
            return roots, problems
        for run in safe_dir(runs).iterdir():
            safe_dir(run)
            seal = self.base / "sealed/live/runs" / run.name
            try:
                resume = stored(run / "resume-manifest.json")
                pointer = resume.get("native_home")
                if not os.path.lexists(seal):
                    if pointer:
                        raise ValueError("缺少已引用的封存目录")
                    continue
                safe_dir(seal)
                if pointer and Path(pointer) != seal / "codex-home":
                    raise ValueError("封存归属未核实")
                # Interrupted turns can seal Native before creating their resume manifest.
                thread = resume.get("thread") or stored(run / "result.json").get("thread")
                proof = load(seal / "native-copy-proof.json")
                copied = Path(proof["rollout_copy"])
                orig = Path(proof["rollout_original"])
                relative = copied.relative_to(seal / "codex-home")
                if (orig != run / "codex-home" / relative or copied.resolve(strict=True) != copied
                        or orig.resolve(strict=True) != orig or not thread or proof["thread_id"] != thread):
                    raise ValueError("封存来源指针不一致")
                roots.append(seal)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                problems.append(run.name + "：" + str(exc))
        return sorted(roots), problems

    def snapshot(self, name, index, mountpoints, aggregate=None):
        home = self.home(name)
        roots, issues = self.owned(home)
        size, free, fingerprint = usage(roots, mountpoints, aggregate)
        flags = []
        for kind in ("hidden", "created"):
            record = stored(self.mark(kind, name))
            info = home.stat()
            flags.append((record.get("dev"), record.get("ino")) == (info.st_dev, info.st_ino))
        hidden, managed = flags
        latest = stored(home / "latest.json")
        review = stored(home / "needs-review.json")
        runs = list((home / "runs").iterdir()) if (home / "runs").is_dir() else []
        last = max((r.stat().st_mtime for r in runs), default=home.stat().st_mtime)
        # Preserve explicit pause/review even if a prior clean pointer exists.
        status = ("需核验" if (home / "needs-review.json").exists() else
                  "有完成记录" if latest.get("delivery_complete") is True else
                  "空会话" if not runs else "待核验")
        edges, errors, active = index
        deps = set(edges[name])
        pins = self.meta / "external" / name
        if os.path.lexists(pins):
            for f in safe_dir(pins).iterdir():
                deps.add(load(f)["destination"])
        return dict(name=name, turns=len(runs), last_activity=last, active=name in active,
                    status=status, hidden=hidden, managed=managed, bytes=size, reclaimable_bytes=free,
                    dependants=sorted(deps), fingerprint=fingerprint, storage_issues=issues,
                    stop_reason=review.get("stop_reason"), source=stored(home / "branch-origin.json").get("source")), roots

    def listing(self):
        if not os.path.lexists(self.profiles):
            return {"sessions": [], "total_allocated_bytes": 0, "warnings": []}
        safe_dir(self.profiles)
        index = self.index()
        problems = list(index[1])
        mountpoints = mounts()
        total = {}
        entries = []
        names = {h.name for h in self.profiles.iterdir()}
        pending = self.meta / "pending"
        if os.path.lexists(pending):
            names.update(f.stem for f in safe_dir(pending).glob("*.json"))
        for name in sorted(names):
            try:
                tx = self.transaction(name)
                if tx:
                    entries.append(dict(name=name, turns=None, last_activity=None, status="上次确认的清理尚未完成",
                                        hidden=True, active=False, bytes=None, reclaimable_bytes=None, dependants=[]))
                    problems.append(name + "：清理中的空间暂未计入合计")
                    continue
                entry, _ = self.snapshot(name, index, mountpoints, total)
                entries.append(entry)
                problems.extend(name + "：" + issue for issue in entry["storage_issues"])
            except (OSError, TypeError, KeyError, ValueError) as exc:
                problems.append(name + "：" + str(exc))
                entries.append(dict(name=name, turns=None, last_activity=None, status="资料未核清",
                                    hidden=False, active=name in index[2], bytes=None,
                                    reclaimable_bytes=None, dependants=sorted(index[0][name])))
        entries.sort(key=lambda s: s["last_activity"] or 0, reverse=True)
        return {"sessions": entries, "total_allocated_bytes": sum(total.values()), "warnings": problems}

    def inspect_resume(self, name):
        # Use exactly the Daily validators. The selection preview itself never starts a Native turn.
        import pilot
        home = self.home(name)
        identity = profile_identity(home)
        if busy(home):
            return dict(mode="blocked", profile_identity=identity, detail="会话正在使用")
        marker = home / "needs-review.json"
        try:
            src = (pilot.reviewed_budget_source(home, pilot.inspect_checkpoint) if marker.exists()
                   else pilot.previous(home, pilot.inspect_checkpoint))
            if marker.exists():
                detail = "上一轮未交付；输入新请求将使用已核实的现场 " + src.name
            else:
                detail = "继续已有会话" if src else "开始尚无交付记录的会话"
            return dict(mode="resume", profile_identity=identity, detail=detail, source=str(src) if src else None)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if marker.exists():
                try:
                    lat = load(home / "latest.json")
                    src = Path(lat["checkpoint"]).resolve(strict=True)
                    if (src.parent != (home / "runs").resolve() or lat.get("delivery_complete") is not True
                            or lat.get("state_recoverable") is not True):
                        raise ValueError("无完整恢复点")
                    verified = pilot.verify_branch_source(src, pilot.inspect_checkpoint)
                    if verified["thread"] != lat["thread"]:
                        raise ValueError("Thread 不一致")
                    return dict(mode="branch", profile_identity=identity, detail=f"最后一轮无法续接（{exc}）。可从 {src.name} 开新分支，末轮不会带入。",
                                source=str(src))
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            return dict(mode="blocked", profile_identity=identity, detail="没有已验证的恢复入口：" + str(exc))

    def plan(self, name, probe_busy=False):
        index = self.index(probe_busy)
        entry, roots = self.snapshot(name, index, mounts())
        blockers = []
        if not entry["managed"]:
            blockers.append("历史或研究档案受保护，仅支持从列表移除")
        if not entry["hidden"]:
            blockers.append("请先移入已移除列表")
        if index[2]:
            blockers.append("正在使用：" + "、".join(index[2]))
        if entry["dependants"]:
            blockers.append("仍被引用：" + "、".join(entry["dependants"]))
        blockers.extend(index[1] + entry["storage_issues"])
        release = self.audit_record(name)
        if release is not None and (release.get("schema") != APPROVAL or release.get("profile") != name
                or release.get("fingerprint") != entry["fingerprint"] or not self.approval_valid(release, roots)):
            blockers.append(REVIEW_NEEDED)
        reason = ("留档核准有效，确认会话名后可删除" if release is not None else
                  "未发现已登记依赖。请自行判断仓外引用，确认会话名后可删除。")
        token = hashlib.sha256(json.dumps([str(self.base), name, profile_identity(self.home(name)), entry["fingerprint"], release],
                                         sort_keys=True).encode()).hexdigest()
        return dict(allowed=not blockers, reason="；".join(blockers) or reason,
                    blockers=blockers, token=token if not blockers else None,
                    name=name, dependants=entry["dependants"], fingerprint=entry["fingerprint"],
                    bytes=entry["bytes"], reclaimable_bytes=entry["reclaimable_bytes"]), roots, release

    def audit_record(self, name):
        path = self.mark("releases", name)
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        return load(path)

    def hold(self, name):
        """Reserve a managed session for research; reuse the existing review/release slot."""
        with lease(self.base, exclusive=True):
            if self.transaction(name):
                raise ValueError("会话正在清理，不能登记留档")
            home = self.home(name)
            created = stored(self.mark("created", name))
            info = home.stat()
            if (created.get("dev"), created.get("ino")) != (info.st_dev, info.st_ino):
                raise ValueError("历史或研究档案已受保护")
            write(self.mark("releases", name), {"schema": AUDIT_HOLD, "profile": name})
            return {"name": name, "held": True}

    def approval_valid(self, record, roots):
        if (record.get("external_dependencies") != [] or not isinstance(record.get("reviewer"), str)
                or not record["reviewer"].strip() or not isinstance(record.get("evidence_file"), str)):
            return False
        evidence = Path(record["evidence_file"])
        try:
            if (not evidence.is_absolute() or evidence.resolve(strict=True) != evidence
                    or not evidence.is_file() or any(evidence.is_relative_to(r) for r in roots)):
                return False
            with evidence.open("rb") as f:
                digest = hashlib.sha256()
                for block in iter(lambda: f.read(65536), b""):
                    digest.update(block)
            return digest.hexdigest() == record.get("evidence_sha256")
        except OSError:
            return False

    def review(self, name, path):
        # A separate reviewer supplies a dated external record bound to one immutable inventory.
        # No approval is manufactured by displaying the menu or confirming a destructive action.
        with lease(self.base, exclusive=True):
            if self.transaction(name):
                raise ValueError("会话正在清理，不能更改审计记录")
            plan, roots, _ = self.plan(name)
            if not stored(self.mark("created", name)) or any(
                    x != REVIEW_NEEDED for x in plan["blockers"]):
                raise ValueError(plan["reason"])
            record = load(path)
            if (record.get("schema") != APPROVAL or record.get("profile") != name
                    or record.get("fingerprint") != plan["fingerprint"] or not self.approval_valid(record, roots)):
                raise ValueError("审核记录或外部证明不匹配")
            write(self.mark("releases", name), record)
            return {"name": name, "reviewed": True}

    def transaction(self, name):
        marker = self.mark("pending", name)
        tx = stored(marker)
        if not tx:
            return None
        if (tx.get("name") != name or not re.fullmatch(r"[0-9a-f]{32}", str(tx.get("id")))
                or not re.fullmatch(r"[0-9a-f]{64}", str(tx.get("token")))):
            raise ValueError("清理事务记录不完整，请独立检查")
        return tx

    def pending_plan(self, tx, probe_busy=False):
        name = tx["name"]
        edges, errors, active = self.index(probe_busy)
        dependencies = set(edges[name])
        pins = self.meta / "external" / name
        if os.path.lexists(pins):
            dependencies.update(load(p)["destination"] for p in safe_dir(pins).iterdir())
        blockers = list(errors)
        roots = [Path(rec["path"]) for rec in tx["roots"]]
        stage = self.meta / "retired" / tx["id"]
        data_remains = any(os.path.lexists(r) or os.path.lexists(stage / str(i)) for i, r in enumerate(roots))
        if data_remains:
            mountpoints = mounts()
            for item, root in zip(tx["roots"], roots):
                if os.path.lexists(root) and usage([safe_dir(root)], mountpoints)[2] != item["fingerprint"]:
                    blockers.append("确认后原目录内容已变化，保留现场")
            release = self.audit_record(name)
            if release != tx["release"] or (release is not None and not self.approval_valid(release, roots)):
                blockers.append("外部审核证明已失效，保留现场")
        if active:
            blockers.append("正在使用：" + "、".join(active))
        if dependencies:
            blockers.append("仍被引用：" + "、".join(sorted(dependencies)))
        return dict(name=name, allowed=not blockers, token=None if blockers else tx["token"],
                    dependants=sorted(dependencies), blockers=blockers,
                    reason="；".join(blockers) or "上次已确认清理中断，可继续原清理",
                    reclaimable_bytes=None, fingerprint=None, pending=True)

    def purge_plan(self, name):
        tx = self.transaction(name)
        return self.pending_plan(tx) if tx else self.plan(name)[0]

    def purge(self, name, token):
        with lease(self.base, exclusive=True):
            tx = self.transaction(name)
            if tx is None:
                plan, roots, release = self.plan(name, probe_busy=True)
                if not plan["allowed"]:
                    raise ValueError("清理未获准：" + plan["reason"])
                if not token or token != plan["token"]:
                    raise ValueError("清理预览已过期，请重新核对并确认")
                # Keep the session and all associated seals identifiable after a process interruption.
                # A lock acquired by an old process is checked by plan(); modern pilots hold the data lease.
                mountpoints = mounts()
                tx = dict(id=uuid.uuid4().hex, name=name, token=token,
                          release=release,
                          roots=[{"path": str(root), "dev": root.stat().st_dev, "ino": root.stat().st_ino,
                                  "fingerprint": usage([root], mountpoints)[2]} for root in roots])
                write(self.mark("pending", name), tx)
            else:
                resumed = self.pending_plan(tx, probe_busy=True)
                if not resumed["allowed"]:
                    raise ValueError(resumed["reason"])
            if tx["token"] != token:
                raise ValueError("清理令牌不匹配")
            stage = self.meta / "retired" / tx["id"]
            safe_dir(stage, exists=False)
            stage.mkdir(parents=True, exist_ok=True, mode=0o700)
            seals = self.base / "sealed/live/runs"
            home = self.profiles / name
            records = tx["roots"]
            expected = {str(i) for i in range(len(records))}
            if any(p.name not in expected for p in stage.iterdir()):
                raise ValueError("清理暂存区出现未知文件，已停止")
            if [x["path"] for x in records].count(str(home)) != 1:
                raise ValueError("清理事务缺少唯一的目标会话")
            for i, item in enumerate(records):
                src = Path(item["path"])
                if src != home and (src.parent != seals or not re.fullmatch(r"turn-[\w-]+", src.name)):
                    raise ValueError("清理路径越界")
                dst = stage / str(i)
                if os.path.lexists(src):
                    safe_dir(src)
                    st = src.stat()
                    if os.path.lexists(dst) or (st.st_dev, st.st_ino) != (item["dev"], item["ino"]):
                        raise ValueError("清理期间目录已替换")
                    if usage([src], mounts())[2] != item["fingerprint"]:
                        raise ValueError("确认后原目录内容已变化，保留现场")
                    src.rename(dst)
                if dst.exists():
                    st = safe_dir(dst).stat()
                    if (st.st_dev, st.st_ino) != (item["dev"], item["ino"]):
                        raise ValueError("待清理目录身份不符")
            # Roots were all moved successfully. Recovery may resume after partial rmtree here.
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("当前 Python 缺少安全的目录删除实现")
            usage([stage], mounts())
            shutil.rmtree(stage)
            for kind in ("hidden", "created", "releases", "pending"):
                self.mark(kind, name).unlink(missing_ok=True)
            return {"name": name, "deleted": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    for action in ("new", "hide", "restore", "hold", "resume-plan", "purge-plan", "purge", "review"):
        cmd = commands.add_parser(action)
        cmd.add_argument("name")
        if action == "purge":
            cmd.add_argument("--token", required=True)
        if action == "review":
            cmd.add_argument("--record", type=Path, required=True)
    args = parser.parse_args()
    catalog = Catalog()
    try:
        if args.action == "list":
            result = catalog.listing()
        elif args.action == "new":
            result = catalog.new(args.name)
        elif args.action in ("hide", "restore"):
            result = catalog.visibility(args.name, args.action == "hide")
        elif args.action == "hold":
            result = catalog.hold(args.name)
        elif args.action == "resume-plan":
            result = catalog.inspect_resume(args.name)
        elif args.action == "purge-plan":
            result = catalog.purge_plan(args.name)
        elif args.action == "purge":
            result = catalog.purge(args.name, args.token)
        else:
            result = catalog.review(args.name, args.record)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

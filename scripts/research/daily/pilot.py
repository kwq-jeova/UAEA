"""Isolated real-user research wrapper. No model service launch or history import."""
from pathlib import Path
from daily_delivery_check import DEGENERATE, OUTAGE, OUTAGE_CLASS, PREAMBLE, REASON as TEXT_ONLY, STAGE
import argparse,json,os,signal,sys,time,uuid
os.umask(0o077)
from daily_paths import ADAPTER, DATA, HARNESS, guarded_url, launch_config
B = DATA
import study
import daily_guard_gate
from daily_source_calendar import calendar_notice
from daily_web import RESUME_SEARCH, command_body, parse_session_web_command, permitted_tools, revokes_session_web, web_activity, web_route
from entry_helpers import assert_empty_branch_target, clone_branch_web_sources, previous, reviewed_budget_source, verify_branch_source, verify_native_origin, write_branch_origin
from session_manager import runtime_lease, pin_external_branch
from terminal_input import line_reader, utf8_terminal_erase, validate_input_text
from research.check_checkpoint import inspect as inspect_checkpoint
from research.goal_continuity import export_cross_session_bundle
from research.goal_lifecycle import (
    PROJECTION_MODES, GuardedProjectionPolicy, parse_goal_operator_command,
)
BINARY=HARNESS
original_init=study.ResearchApp.__init__
def operator_init(self,**kw):
 kw["input_actor"]="operator"
 original_init(self,**kw)
 self.goals.input_actor="operator"
study.ResearchApp.__init__=operator_init
# Do not project the inherited ScenarioApp SIM fixture into natural user sessions.
def publish_natural(self):
 from copy import deepcopy
 study.daily_host.repl.InteractiveAppServer._publish_runtime_context_snapshot(self)
 bridge=self._history_bridge
 if bridge is None or bridge._runtime_context is None:return
 state=deepcopy(bridge._runtime_context);key="uaea.runtime_facts.filesystem"
 correct={"kind":"application","value":f"Daily read_section resolves relative paths under {self.workspace}. Use the file named in the current request or a verified source path. Only the returned section is evidence of a read."}
 state["blocks"][key]=correct
 if self._last_turn_context is not None:self._last_turn_context[key]=correct
 bridge.set_runtime_context(state["blocks"],thread_id=self.thread_id,input_id=state["input_id"])
study.ResearchApp._publish_runtime_context_snapshot=publish_natural
def owned_guard(guard):
 if guard is None:return None
 try:
  return _verify_owned_guard(guard)
 except (OSError,ValueError,TypeError,KeyError,RuntimeError) as exc:
  raise study.StopRequested("RESOURCE_GUARD: "+str(exc)) from exc

def _verify_owned_guard(guard):
 study.daily_host.check_guard(guard)
 if (guard/"monitor-exception.json").exists():raise RuntimeError("guard monitor exception")
 policy=json.loads((guard/"run-policy.json").read_text())
 if policy.get("telemetry_protocol")!="single_clock_v1":raise RuntimeError("unverified telemetry protocol")
 manifest=json.loads((guard/"service/manifest.json").read_text())
 ready=json.loads((guard/"service/ready.json").read_text())
 cfg=launch_config()
 def_binding=daily_guard_gate.verify_ready_and_service_binding(guard,cfg)
 os.kill(manifest["supervisor"],0)
 if Path("/proc/"+str(manifest["pgid"])+"/stat").read_text().split()[21]!=str(manifest["starttime"]):raise RuntimeError("service process identity changed")
 heart=guard/"service/heartbeat-status.json"
 initial=json.loads(heart.read_text())["seq"];begin=time.monotonic()
 while time.monotonic()-begin<3:
  current=json.loads(heart.read_text())
  if current["seq"]>initial and 0<=current["age_monotonic"]<=3:
   host=json.loads((guard/"host-metrics.json").read_text())
   linux=json.loads((guard/"linux-metrics.json").read_text())
   if host.get("run_id")==manifest["run_id"]==linux.get("guard_run_id") and host.get("valid") is True and linux.get("valid") is True:
    study.daily_host.check_guard(guard)
    th_check=daily_guard_gate.verify_guard_thermal_ready(guard,require_recovery=False,tolerate_transient_tl_le5=True,expected_policy=daily_guard_gate.THERMAL_POLICY_V5)
    if not th_check.get("thermal_ready"):
     raise RuntimeError("guard thermal telemetry not ready: "+str(th_check.get("reason")))
    return def_binding
   raise RuntimeError("guard run/telemetry identity invalid")
  time.sleep(.05)
 raise RuntimeError("guard heartbeat did not advance within 3 seconds")
study.guard_check=owned_guard
study.daily_host.repl.DEFAULT_CODEX_BIN=BINARY
def auto_guard():
 root=Path(launch_config()["linux_root"]) / "records"
 candidates=[]
 for ready in root.glob("*/service/ready.json"):
  g=ready.parent.parent
  try:
   state=json.loads((g/"service/state.json").read_text()) if (g/"service/state.json").exists() else {}
   m=json.loads((g/"service/manifest.json").read_text())
   if state.get("done") is True or (g/"monitor-exception.json").exists():continue
   os.kill(m["supervisor"],0)
   candidates.append(g)
  except (OSError,ValueError,KeyError):continue
 if len(candidates)!=1:raise RuntimeError("Expected one live guarded service, found "+str(len(candidates))+"; no model started")
 return candidates[0]
def resolve_session_web_input(text,session_web):
 """Resolve `/web on|off [task]` or natural revocation without silent downgrade."""
 parsed=parse_session_web_command(text)
 if parsed is not None:
  enable,rest=parsed
  if rest and (parse_session_web_command(rest) is not None or
               (enable and revokes_session_web(rest)) or
               (not enable and (command_body(rest) is not None or bool(permitted_tools(rest)) or bool(RESUME_SEARCH.fullmatch(rest))))):
   return ("conflict",None,None,
           "指令冲突：/web on 不能与永久关闭或冲突的联网指令同条提交。本条未提交，会话联网状态未变更。" if enable
           else "指令冲突：/web off 不能与联网请求同条提交。本条未提交，会话联网状态未变更。")
  return ("terminal_command",enable,rest or None,None)
 if session_web and revokes_session_web(text):
  return ("operator_revocation",False,text,None)
 return (None,None,text,None)

def classify_turn_outcome(result,resume):
 """A sealed Native state can be recoverable without being a completed user delivery."""
 recoverable=resume.get("resume_eligible") is True
 delivery=result.get("delivery_validation",{})
 completed=(result.get("classification")=="completed" and
            delivery.get("delivery_complete") is True and
            delivery.get("terminal_confirmed") is True and
            result.get("terminal")=="completed")
 return {"state_recoverable":recoverable,"delivery_complete":completed,
         "advance_allowed":recoverable and completed,
         "classification":result.get("classification","unknown"),
         "stop_reason":result.get("reason",resume.get("stop_reason","unknown")),
         "policy":"No automatic continuation after incomplete delivery, budget stop, execution/resource failure or external interruption; retain attempt and require review."}
def record_outcome(out,blocked,result,resume,problem=None,post_turn_gate=None):
 outcome=classify_turn_outcome(result,resume)
 if problem is None and outcome["advance_allowed"]:
  try:
   inspect_checkpoint(out)
   verify_native_origin(out)
  except (OSError,ValueError,KeyError,TypeError) as exc:
   problem=exc
 if problem is not None:
  outcome.update(advance_allowed=False,state_recoverable=False,
                 entry_error=type(problem).__name__,entry_error_detail=str(problem))
 if isinstance(post_turn_gate,dict) and isinstance(post_turn_gate.get("thermal_warnings"),dict):
  outcome["thermal_warnings"]=post_turn_gate["thermal_warnings"]
 if isinstance(post_turn_gate,dict) and post_turn_gate.get("ok") is not True:
  outcome["advance_allowed"]=False
  outcome["post_turn_gate_ok"]=False
  outcome["post_turn_gate_reasons"]=list(post_turn_gate.get("reasons") or [])
  if post_turn_gate.get("tri_id"):
   outcome["server_terminal_state"]=post_turn_gate["tri_id"].get("server_terminal_state")
 study.dump(out/"entry-outcome.json",outcome)
 if not outcome["advance_allowed"]:
  quarantined=(outcome.get("stop_reason") in (TEXT_ONLY,PREAMBLE,OUTAGE) or outcome.get("classification")==OUTAGE_CLASS)
  marker={"attempt":str(out),"reason":"Recovery or delivery requires review",**outcome}
  if quarantined:
   marker["quarantined_to_latest"]=True
  study.dump(blocked,marker)
  if outcome.get("classification")==OUTAGE_CLASS:
   print("[UAEA Host · 外部网络暂停] 外部搜索服务暂不可用，本轮未取得可用网页证据，本轮已安全暂停（不计入 Runtime/模型失败，未推进 latest 检查点）。请待网络恢复后重试，或输入 /web off 离线继续。",flush=True)
  else:
   status="本轮完整答复已记录，续接封存未通过" if outcome["delivery_complete"] else "本轮未证实完整交付"
   if outcome["classification"]=="stage_answer":status="本轮已收到阶段答复，整体完成情况未确认"
   elif outcome.get("stop_reason")==PREAMBLE:status="本轮模型仅输出检索预告文字且未执行工具调用，已隔离留档（未推进 latest 检查点）"
   print(status+"；状态可恢复="+str(outcome["state_recoverable"])+"。现场已保留。",flush=True)
 return outcome

class TurnInterrupt:
    """Cancel active work once; finish publishing the outcome before exiting."""
    def __enter__(self):
        self.exit_requested = False
        self.finalizing = False
        self.previous = signal.signal(signal.SIGINT, self.handle)
        return self

    def handle(self, signum, frame):
        first = not self.exit_requested
        self.exit_requested = True
        if first and not self.finalizing:
            signal.default_int_handler(signum, frame)

    def begin_finalization(self):
        self.finalizing = True

    def __exit__(self, kind, exc, trace):
        signal.signal(signal.SIGINT, self.previous)
        if self.exit_requested and kind is None:
            raise SystemExit(130)


def _assert_strictly_empty_profile_dir(home: Path, *, allowed_lock_names: frozenset[str] = frozenset()) -> None:
 """Fail closed if target profile directory contains ANY pre-existing file or non-empty subdirectory."""
 if not home.exists():
  return
 if not home.is_dir():
  raise ValueError(f"--import-goal-bundle target profile is not a directory: {home}")
 for entry in sorted(home.iterdir()):
  if entry.is_file() and entry.name in allowed_lock_names:
   continue
  if entry.is_dir():
   children = list(entry.rglob("*"))
   if children:
    raise ValueError(f"--import-goal-bundle requires a strictly empty profile directory; found {children[0]}")
   raise ValueError(f"--import-goal-bundle requires a strictly empty profile directory; found pre-existing directory {entry}")
  raise ValueError(f"--import-goal-bundle requires a strictly empty profile directory; found pre-existing file {entry}")


def normalize_goal_protocol(value) -> int:
 if value in (2, "2", "v2", None):
  return 2
 if value in (3, "3", "v3"):
  return 3
 raise ValueError(f"Unsupported --goal-protocol: {value!r}")


def validate_v3_m5_arm_args(a) -> str | None:
 """Fail-closed validation for explicit M5 arm (`--m5-arm B_ON|B_OFF`) enforcing working_memory_mode=='off' on BOTH arms (P0-6)."""
 m5_arm = getattr(a, "m5_arm", None)
 if m5_arm is None:
  return None
 if m5_arm not in ("B_ON", "B_OFF"):
  raise ValueError(f"Unsupported --m5-arm: {m5_arm!r}")
 if normalize_goal_protocol(getattr(a, "goal_protocol", "2")) != 3:
  raise ValueError("--m5-arm requires --goal-protocol 3 (or v3)")
 if str(getattr(a, "working_memory_mode", "off")) != "off":
  raise ValueError(f"--m5-arm {m5_arm} strictly requires --working-memory-mode off")
 if m5_arm == "B_OFF" and getattr(a, "v3_import_bundle", None) is not None:
  raise ValueError("--m5-arm B_OFF forbids --v3-import-bundle")
 return m5_arm


def validate_v3_import_bundle_args(a, home: Path, *, lock_held: bool = False) -> Path | None:
 """Fail-closed validation for v3 --v3-import-bundle (mutually exclusive with --branch-from & v2 bundle)."""
 validate_v3_m5_arm_args(a)
 bundle = getattr(a, "v3_import_bundle", None)
 if bundle is None:
  return None
 if normalize_goal_protocol(getattr(a, "goal_protocol", "2")) != 3:
  raise ValueError("--v3-import-bundle requires --goal-protocol 3 (or v3)")
 if str(getattr(a, "working_memory_mode", "off")) != "off":
  raise ValueError("--v3-import-bundle requires --working-memory-mode off")
 if getattr(a, "m5_arm", None) == "B_OFF":
  raise ValueError("--v3-import-bundle is forbidden under --m5-arm B_OFF")
 if getattr(a, "branch_from", None) is not None:
  raise ValueError("--v3-import-bundle is mutually exclusive with --branch-from")
 if getattr(a, "import_goal_bundle", None) is not None:
  raise ValueError("--v3-import-bundle is mutually exclusive with --import-goal-bundle")
 if getattr(a, "v3_control_root", None) is None:
  raise ValueError("--v3-import-bundle requires --v3-control-root")
 bp = Path(bundle)
 if not bp.is_file():
  raise ValueError(f"v3 minimal Goal bundle not found: {bp}")
 allowed = frozenset({"session.lock"}) if lock_held else frozenset()
 _assert_strictly_empty_profile_dir(home, allowed_lock_names=allowed)
 return bp.resolve()


def handle_pilot_v3_operator_line(
 text: str,
 *,
 home: Path,
 control_root: Path | None,
 working_memory_mode: str = "off",
 m5_arm: str | None = None,
 thread_id: str | None = None,
 now_utc: str | None = None,
) -> dict | None:
 """Pre-LLM operator slash-command handler for `--goal-protocol 3` (`operator_slash_cmd` ONLY)."""
 from research.goal_v3.auth_commit import ControlCaller, HostAuthRegistry, ProfileCommitCoordinator
 from research.goal_v3.sidecar_v3 import execute_v3_goal_slash_command, parse_v3_goal_slash_command
 parsed = parse_v3_goal_slash_command(text)
 if parsed is None:
  return None
 if parsed.get("action") == "error":
  return {"ok": False, "action": "error", "error": parsed["message"]}
 v3_prof = home / "v3-profile"
 tip_path = v3_prof / "committed_state_tip.json"
 eff_tid = thread_id
 if eff_tid is None and tip_path.is_file():
  eff_tid = json.loads(tip_path.read_text(encoding="utf-8")).get("thread_id")
 if eff_tid is None and (home / "latest.json").is_file():
  eff_tid = json.loads((home / "latest.json").read_text(encoding="utf-8")).get("thread")
 if not eff_tid:
  return {"ok": False, "action": parsed["action"], "error": "No active v3 session thread_id found yet for this profile"}
 auth_reg = HostAuthRegistry(Path(control_root)) if control_root is not None else None
 coord = ProfileCommitCoordinator(v3_prof, thread_id=eff_tid, auth_registry=auth_reg, working_memory_mode=working_memory_mode, m5_arm=m5_arm)
 if tip_path.is_file() or (v3_prof / "commit_intent.json").exists() or (v3_prof / "goal-journal.jsonl").exists():
  coord.reload()
 else:
  coord.initialize_if_missing()
 channel = "explicit_export_manifest" if parsed["action"] == "export" else "operator_slash_cmd"
 caller = ControlCaller(channel=channel, principal="local_operator")
 res = execute_v3_goal_slash_command(raw_line=text, coordinator=coord, caller=caller, now_utc=now_utc)
 study.append(home / "goal-operator-controls.jsonl", {
     "id": uuid.uuid4().hex, "protocol_version": 3, "channel": channel,
     "action": res.get("action"), "ok": bool(res.get("ok")),
     "actor": "operator", "input_sha256": study.digest(text.encode("utf-8")),
     "time": time.time(), "active_goal_changed": False, "changes_tool_authorization": False,
 })
 return res


def validate_import_goal_bundle_args(a, home: Path, *, lock_held: bool = False) -> Path | None:
 """Fail-closed validation for --import-goal-bundle: mutual exclusion, --goal-sidecar, & empty profile."""
 bundle = getattr(a, "import_goal_bundle", None)
 if bundle is None:
  return None
 if getattr(a, "branch_from", None) is not None:
  raise ValueError("--import-goal-bundle is mutually exclusive with --branch-from")
 if getattr(a, "export_goal_bundle", None) is not None:
  raise ValueError("--import-goal-bundle is mutually exclusive with --export-goal-bundle")
 if not bool(getattr(a, "goal_sidecar", False)):
  raise ValueError("--import-goal-bundle requires --goal-sidecar (legacy uaea.goal_hypotheses channel forbidden)")
 bp = Path(bundle)
 if not bp.is_file():
  raise ValueError(f"Cross-session Goal bundle not found: {bp}")
 allowed = frozenset({"session.lock"}) if lock_held else frozenset()
 _assert_strictly_empty_profile_dir(home, allowed_lock_names=allowed)
 return bp.resolve()


def export_profile_goal_bundle(
 home: Path,
 out_path: Path,
 *,
 session_only_ids=(),
 expected_target_thread_id: str | None = None,
) -> dict:
 """Pure-CPU standalone export of verified cross-session Goal bundle from a profile's latest checkpoint."""
 src_chk = previous(home, inspect_checkpoint)
 if src_chk is None or not (src_chk / "profile" / "goal-journal.jsonl").is_file():
  raise ValueError(f"No verified checkpoint with goal-journal.jsonl found under profile: {home}")
 t_id = json.loads((src_chk / "result.json").read_text(encoding="utf-8")).get("thread")
 if not isinstance(t_id, str) or not t_id:
  raise ValueError(f"Checkpoint missing thread_id: {src_chk}")
 with study.daily_host.ContinuityJournal(src_chk / "profile", create=False) as st:
  return export_cross_session_bundle(
      st,
      t_id,
      Path(out_path),
      session_only_ids=tuple(session_only_ids),
      expected_target_thread_id=expected_target_thread_id,
      native_fallback=src_chk / "app-server-events.jsonl",
  )


def main(argv=None, *, managed_rtx=None):
 p=argparse.ArgumentParser(description=__doc__)
 p.add_argument("--profile",default="default")
 p.add_argument("--expected-profile", help="Session picker identity checked under the data lease")
 p.add_argument("--guard",type=Path)
 p.add_argument("--input-file",type=Path)
 p.add_argument("--branch-from",type=Path,help="Start a new empty profile read-only from a verified sealed checkpoint")
 p.add_argument("--export-goal-bundle",type=Path,help="Pure-CPU export of verified cross-session Goal bundle from this profile's latest checkpoint")
 p.add_argument("--session-only-ids",default="",help="Comma-separated item IDs explicitly tagged session_only during --export-goal-bundle")
 p.add_argument("--expected-target-thread-id",default=None,help="Optional single target_thread_id lock for --export-goal-bundle")
 p.add_argument("--import-goal-bundle",type=Path,help="Import verified cross-session Goal bundle into a brand-new empty profile (mutually exclusive with --branch-from)")
 modes=p.add_mutually_exclusive_group()
 modes.add_argument("--cpu-fixture",action="store_true")
 modes.add_argument("--rehearsal",action="store_true",help="Real local model, isolated researcher-authored acceptance profile")
 p.add_argument("--cpu-form-fixture",action="store_true",help=argparse.SUPPRESS)
 p.add_argument("--goal-projection-mode",choices=PROJECTION_MODES,default="shadow_capture",
                help="Explicit Goal projection gate: off | shadow_capture (default) | guarded_projection")
 p.add_argument("--goal-max-age-turns",type=int,default=4,help="Max unconfirmed open head age in turns")
 p.add_argument("--goal-max-compactions",type=int,default=1,help="Max unconfirmed compactions before unconfirmed_aged")
 p.add_argument("--goal-sidecar",action="store_true",default=False,help="Opt-in Route B post-turn Goal sidecar (symmetric in shadow_capture and guarded_projection)")
 p.add_argument("--goal-sidecar-thinking",action="store_true",default=False,help="Enable thinking on Route B Goal sidecar calls (default False)")
 p.add_argument("--goal-protocol",choices=("2","3","v2","v3"),default="2",help="Goal protocol version: 2/v2 (default) or 3/v3")
 p.add_argument("--working-memory-mode",choices=("off","open_hypotheses","soft_reference"),default="off",help="v3 fast working-memory mode: off (default) | open_hypotheses | soft_reference")
 p.add_argument("--m5-arm",choices=("B_ON","B_OFF"),default=None,help="Explicit M5 cross-session evaluation arm (locks working_memory_mode=='off' on BOTH B_ON and B_OFF)")
 p.add_argument("--v3-control-root",type=Path,default=None,help="Out-of-profile trusted Host control root for Goal v3")
 p.add_argument("--v3-import-bundle",type=Path,default=None,help="Import verified v3 minimal cross-session bundle into a fresh empty profile")
 a=p.parse_args(argv)
 if managed_rtx is not None:
  if ADAPTER!="gpt-oss-20b" or a.guard is not None or a.cpu_fixture:
   p.error("Managed RTX service requires an isolated 5090D research profile")
  a.managed_rtx=managed_rtx
 elif ADAPTER=="gpt-oss-20b" and not a.cpu_fixture:
  p.error("Start the local 5090D service via uaea research")
 if a.cpu_form_fixture and not a.cpu_fixture:p.error("form fixture is CPU-only")
 if not a.profile.replace("-","").replace("_","").isalnum():p.error("simple profile name required")
 home=B/("cpu-profiles" if a.cpu_fixture else "rehearsal-profiles" if a.rehearsal else "real-user")/a.profile
 if a.export_goal_bundle is not None:
  if a.branch_from is not None or a.import_goal_bundle is not None:
   raise SystemExit("--export-goal-bundle cannot be combined with --branch-from or --import-goal-bundle")
  so_ids=[x.strip() for x in str(a.session_only_ids or "").split(",") if x.strip()]
  manifest=export_profile_goal_bundle(
      home, a.export_goal_bundle, session_only_ids=so_ids,
      expected_target_thread_id=a.expected_target_thread_id)
  print(json.dumps(manifest,ensure_ascii=False,indent=2),flush=True)
  return 0
 if BINARY is None or not BINARY.is_file() or not os.access(BINARY,os.X_OK):
  raise RuntimeError("Configure a verified executable in UAEA_HARNESS_BIN or daily.local.json")
 try:
  validate_import_goal_bundle_args(a, home)
  validate_v3_import_bundle_args(a, home)
 except (OSError,ValueError,KeyError,TypeError) as exc:
  raise SystemExit("跨会话 Goal 导入前置校验失败（已拒绝）："+str(exc)) from exc
 with runtime_lease(B, home, a.branch_from, a.expected_profile):
  return run_profile(a, home)

def run_profile(a, home):
 pending_branch=None
 pending_import_bundle=None
 pending_v3_import_bundle=None
 try:
  pending_import_bundle=validate_import_goal_bundle_args(a, home)
  pending_v3_import_bundle=validate_v3_import_bundle_args(a, home)
 except (OSError,ValueError,KeyError,TypeError) as exc:
  raise SystemExit("跨会话 Goal 导入前置校验失败（已拒绝）："+str(exc)) from exc
 if a.branch_from is not None:
  try:
   pending_branch=verify_branch_source(a.branch_from,inspect_checkpoint)
   assert_empty_branch_target(home,pending_branch["source"])
  except (OSError,ValueError,KeyError,TypeError) as exc:
   raise SystemExit("无法从指定检查点分支，已拒绝并保留原记录："+str(exc)) from exc
 home.mkdir(parents=True,exist_ok=True)
 import fcntl
 lock=(home/"session.lock").open("a+")
 try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError:raise SystemExit("This profile is already in use.")
 if pending_import_bundle is not None:
  try:
   pending_import_bundle=validate_import_goal_bundle_args(a, home, lock_held=True)
  except (OSError,ValueError,KeyError,TypeError) as exc:
   fcntl.flock(lock,fcntl.LOCK_UN);lock.close()
   raise SystemExit("跨会话 Goal 导入锁内校验失败（已拒绝）："+str(exc)) from exc
 if pending_v3_import_bundle is not None:
  try:
   pending_v3_import_bundle=validate_v3_import_bundle_args(a, home, lock_held=True)
  except (OSError,ValueError,KeyError,TypeError) as exc:
   fcntl.flock(lock,fcntl.LOCK_UN);lock.close()
   raise SystemExit("v3 跨会话 Goal 导入锁内校验失败（已拒绝）："+str(exc)) from exc
 if pending_branch is not None:
  try:
   assert_empty_branch_target(home,pending_branch["source"])
  except (OSError,ValueError,KeyError,TypeError) as exc:
   fcntl.flock(lock,fcntl.LOCK_UN);lock.close()
   raise SystemExit("无法从指定检查点分支，已拒绝并保留原记录："+str(exc)) from exc
 def review_stopped_turn():
  if a.input_file:
   raise SystemExit("上轮未完成。请从交互窗口核对现场并输入下一条请求。")
  try:
   attempt_dir=Path(json.loads((home/"needs-review.json").read_text())["attempt"]).resolve()
   if (attempt_dir.parent == (home/"runs").resolve()
       and (attempt_dir/"result.json").is_file()
       and json.loads((attempt_dir/"result.json").read_text()).get("classification")=="external_interrupt"
       and not (attempt_dir/"resume-manifest.json").exists() and (home/"latest.json").is_file()):
    pointer=json.loads((home/"latest.json").read_text())
    prior=Path(pointer["checkpoint"]).resolve(strict=True)
    if (prior.parent == attempt_dir.parent and prior != attempt_dir and
        pointer.get("thread")==verify_branch_source(prior,inspect_checkpoint)["thread"]):
     raise SystemExit(f"中断轮未完成封存，保留原现场。从最近完整轮 {prior.name} 开新分支可继续，"
                      f"中断轮的输入和工具结果不带入。启动参数：{a.profile}_recovered --from {a.profile}")
   source=reviewed_budget_source(home,inspect_checkpoint)
  except (OSError,ValueError,KeyError,TypeError) as exc:
   raise SystemExit("现场尚未安全核实，已保留原记录，请检查："+str(exc)) from exc
  attempt_result=json.loads((attempt_dir/"result.json").read_text())
  previous_reason=attempt_result.get("reason")
  previous_class=attempt_result.get("classification")
  if previous_reason==TEXT_ONLY:
   explanation=(f"上一轮（{attempt_dir.name}）答复末尾留下了未执行的工具调用，已隔离留档为负例记录，不会续接其污染历史；"
                f"下一条请求将回退至最近完整检查点 {source.name} 干净续接。")
  elif previous_reason==PREAMBLE:
   explanation=(f"上一轮（{attempt_dir.name}）仅输出检索预告文字而未调用工具，已隔离留档为负例记录，不会续接其污染历史；"
                f"下一条请求将回退至最近完整检查点 {source.name} 干净续接。")
  elif previous_class==OUTAGE_CLASS or previous_reason==OUTAGE:
   explanation=(f"上一轮（{attempt_dir.name}）因外部搜索服务暂不可用，本轮未取得可用网页证据而安全暂停，未计入模型失败且未推进 latest；"
                f"下一条请求将从干净检查点 {source.name} 续接（可重试或输入 /web off 离线继续）。")
  elif previous_reason==STAGE:
   explanation="上一轮已交付预算内的阶段答复，整项任务的完成情况尚未确认。"
  elif previous_reason==DEGENERATE:
   explanation="上一轮输出出现重复空洞片段或未执行的工具空白间隙，未证实实质性交付。"
  elif previous_class=="external_interrupt":
   explanation="上一轮由操作员手动中断，未交付最终答复；已完成压缩与工具回执已封存保留。"
  elif previous_class=="task_incomplete" and (
      previous_reason in ("task_incomplete","upstream_incomplete")
      or (attempt_result.get("delivery_validation") or {}).get("reason")=="upstream_incomplete"):
   inc_reason=(attempt_result.get("delivery_validation") or {}).get("upstream_incomplete_reason") or "incomplete"
   partials=(attempt_result.get("delivery_validation") or {}).get("partial_answers") or []
   partial_note=(f"（已截断保留 {len(partials[0])} 字局部草稿，未交付且未推进 latest）"
                 if partials and isinstance(partials[0],str) else "（未交付且未推进 latest）")
   explanation=(f"上一轮（{attempt_dir.name}）因上游输出达到上限/未完成（{inc_reason}）而截断{partial_note}；"
                f"证据已保留于 {attempt_dir}。")
  elif previous_reason=="hard_time_limit":
   explanation="上一轮达到单轮总时长上限，未交付最终答复。"
  else:
   explanation="上一轮达到模型请求上限，未交付最终答复。"
  print(explanation+"已核验同一 Thread 的现场。"
        "可以输入新的请求继续，或 /quit 退出。旧任务不会自动重试。",flush=True)
  return source
 stopped_source=None
 if (home/"needs-review.json").exists():
  stopped_source=review_stopped_turn()
 workspace=home/"workspace";workspace.mkdir(exist_ok=True)
 rtx=getattr(a,"managed_rtx",None)
 if a.cpu_fixture:
  (workspace/"index.md").write_text("# CPU protocol fixture\nThis is not a natural user Goal.\n")
 elif rtx is not None:
  if rtx.poll() is not None:raise RuntimeError("Managed 5090D service exited")
  study.dump(home/"service-reference.json",dict(launch_config(),service_pid=rtx.pid,scope="launcher-owned 5090D"))
 else:
  if a.guard is None:a.guard=auto_guard()
  binding=owned_guard(a.guard)
  daily_guard_gate.verify_session_service_reference_compatibility(home,binding)
  svc_ref={"guard":str(a.guard),"run_id":json.loads((a.guard/"service/manifest.json").read_text())["run_id"],"scope":"references existing protected service; does not launch or reconfigure it"}
  if isinstance(binding,dict):
   svc_ref.update({k:binding[k] for k in ("service_pid","context","fixed_kv_bytes","compilation_config","enforce_eager","enable_prefix_caching","mamba_cache_mode","mamba_ssm_cache_dtype","prefix_cache_retention_interval") if k in binding})
  (home/"service-reference.json").write_text(json.dumps(svc_ref,ensure_ascii=False,indent=2))
 study.INPUT_ORIGIN = "cpu_fixture" if a.cpu_fixture else "controlled_rehearsal" if a.rehearsal else "operator_supplied"
 study.P["source_root"]=str(workspace)
 study.CPU=a.cpu_fixture;study.CPU_MODE="form_fixture" if a.cpu_form_fixture else None;study.CPU_RUN_NAME="pilot-cpu-"+a.profile
 study.PHASE="human-input";study.ARM="on"
 step1a_shadow_locked=(home.parent.name=="real-user" and (home.name.startswith("step1a_") or (home/".step1a-shadow-lock").is_file()))
 requested_goal_mode=getattr(a,"goal_projection_mode","shadow_capture")
 goal_mode="shadow_capture" if step1a_shadow_locked else requested_goal_mode
 if step1a_shadow_locked and requested_goal_mode!="shadow_capture":
  study.append(home/"goal-operator-controls.jsonl",{
   "id":uuid.uuid4().hex,"action":"set_mode_rejected","requested_mode":requested_goal_mode,
   "enforced_mode":"shadow_capture","reason":"step1a_shadow_lock","actor":"host",
   "time":time.time(),"active_goal_changed":False,"changes_tool_authorization":False})
  print(f"[UAEA Host · /goal] Step 1A 登记档已硬锁 shadow_capture，拒绝 CLI 切换为 {requested_goal_mode}。",flush=True)
 goal_max_age=getattr(a,"goal_max_age_turns",4)
 goal_max_comp=getattr(a,"goal_max_compactions",1)
 goal_protocol=normalize_goal_protocol(getattr(a,"goal_protocol","2"))
 wm_mode=str(getattr(a,"working_memory_mode","off"))
 m5_arm=validate_v3_m5_arm_args(a)
 v3_ctrl_root=getattr(a,"v3_control_root",None)
 if goal_protocol==3 and v3_ctrl_root is None:
  v3_ctrl_root=home.parent/"_v3_control_root"
 def _sync_goal_policy():
  study.GOAL_PROJECTION_MODE=goal_mode
  study.GOAL_PROJECTION_LOCK_MODE="shadow_capture" if step1a_shadow_locked else None
  study.GOAL_PROJECTION_POLICY=GuardedProjectionPolicy(
      mode=goal_mode,max_unconfirmed_age_turns=goal_max_age,
      max_unconfirmed_compactions=goal_max_comp)
  study.GOAL_SIDECAR_ENABLED=bool(getattr(a,"goal_sidecar",False))
  study.GOAL_SIDECAR_ENABLE_THINKING=bool(getattr(a,"goal_sidecar_thinking",False))
  study.GOAL_PROTOCOL_VERSION=goal_protocol
  study.WORKING_MEMORY_MODE=wm_mode
  study.M5_ARM=m5_arm
  study.V3_CONTROL_ROOT=v3_ctrl_root
  study.V3_PROFILE_DIR=(home/"v3-profile") if goal_protocol==3 else None
 _sync_goal_policy()
 def _load_goal_controls():
  ctrl_path=home/"goal-operator-controls.jsonl"
  return [r for r in study.rows(ctrl_path) if r.get("action") in ("pause","withdraw","reaffirm","set_horizon")]
 server=study.cpu_server() if a.cpu_fixture else None
 try:
  print("UAEA research pilot; profile="+str(home))
  if pending_branch is not None:
   print("Read-only branch from verified checkpoint: "+pending_branch["source"]+" (thread="+pending_branch["thread"]+")",flush=True)
  print("Goal hypotheses are non-authoritative. /quit exits; the next launch resumes the same sealed Thread.")
  print("联网核查：输入 /web 加查询主题；也可单独输入 /web 接续上一条尚未执行的明确查询，或分行输入主题。授权只用于本次查询。", flush=True)
  print("连续研究可输入 /web on，本窗口可查公开网页；另行分析新对象时先搜，普通对话按需查询。/web off 关闭，退出窗口后自动关闭。",flush=True)
  session_web=None
  await_topic=object()
  def send(text,*,terminal_web=False):
   with TurnInterrupt() as interrupt:
    return handle_input(text,terminal_web=terminal_web,interrupt=interrupt)
  def handle_input(text,*,terminal_web,interrupt):
   nonlocal session_web,stopped_source,pending_branch,pending_import_bundle,pending_v3_import_bundle,goal_mode,wm_mode
   if goal_protocol==3 and isinstance(text,str) and text.strip().startswith("/goal"):
    try:
     v3_res=handle_pilot_v3_operator_line(text,home=home,control_root=v3_ctrl_root,working_memory_mode=wm_mode,m5_arm=m5_arm)
    except Exception as exc:
     print("[UAEA Host · /goal v3] 命令被拒绝："+str(exc),flush=True)
     return
    if v3_res is not None:
     if v3_res.get("ok") and v3_res.get("action")=="wm_mode":
      wm_mode=str(v3_res["mode"])
      _sync_goal_policy()
     print(json.dumps(v3_res,ensure_ascii=False,indent=2),flush=True)
     return
   goal_cmd=parse_goal_operator_command(text)
   if goal_cmd is not None:
    g_act,g_pay=goal_cmd
    if g_act=="error":
     print("[UAEA Host · /goal] "+g_pay["message"],flush=True)
     return
    if g_act=="set_mode":
     prev_mode=goal_mode
     if step1a_shadow_locked and g_pay["mode"]!="shadow_capture":
      study.append(home/"goal-operator-controls.jsonl",{
       "id":uuid.uuid4().hex,"action":"set_mode_rejected","requested_mode":g_pay["mode"],
       "enforced_mode":"shadow_capture","previous_mode":prev_mode,"reason":"step1a_shadow_lock",
       "actor":"operator","input_sha256":study.digest(text.encode()),"time":time.time(),
       "active_goal_changed":False,"changes_tool_authorization":False})
      print(f"[UAEA Host · /goal] Step 1A 登记档硬锁 shadow_capture，已拒绝切换为 {g_pay['mode']}（已记入审计日志）。",flush=True)
      return
     goal_mode=g_pay["mode"]
     _sync_goal_policy()
     study.append(home/"goal-operator-controls.jsonl",{
      "id":uuid.uuid4().hex,"action":"set_mode","mode":goal_mode,"previous_mode":prev_mode,
      "actor":"operator","input_sha256":study.digest(text.encode()),"time":time.time(),
      "active_goal_changed":False,"changes_tool_authorization":False})
     print(f"[UAEA Host · /goal] 投影门控已切换为 {goal_mode}（原模式 {prev_mode}；不改变 ActiveGoal）。",flush=True)
     return
    src_chk=stopped_source or (Path(pending_branch["source"]) if pending_branch is not None else previous(home,inspect_checkpoint))
    if g_act=="status":
     pending_ctrls=_load_goal_controls()
     if src_chk is None or not (src_chk/"profile/goal-journal.jsonl").is_file():
      print(f"[UAEA Host · /goal] mode={goal_mode}；当前会话尚无已落盘候选（pending_controls={len(pending_ctrls)}）。",flush=True)
      return
     with study.daily_host.ContinuityJournal(src_chk/"profile",create=False) as st:
      t_id=json.loads((src_chk/"result.json").read_text()).get("thread")
      _,ev=st.guarded_view(t_id,policy=study.GOAL_PROJECTION_POLICY,native_fallback=src_chk/"app-server-events.jsonl")
      unapplied=[c for c in pending_ctrls if c.get("id") not in st.applied_control_ids]
     print(json.dumps({"projection_mode":goal_mode,"pending_operator_controls":len(unapplied),
                       "projected_heads":ev["projected_heads"],"suppressed_heads":ev["suppressed_heads"]},
                      ensure_ascii=False,indent=2),flush=True)
     return
    # Explicit pause / withdraw / reaffirm / set_horizon -> local audit log only (replayed into next turn journal)
    cid=g_pay["candidate_id"]
    if src_chk is not None and (src_chk/"profile/goal-journal.jsonl").is_file():
     with study.daily_host.ContinuityJournal(src_chk/"profile",create=False) as st:
      if cid not in st.versions:
       print(f"[UAEA Host · /goal] 未找到候选 ID：{cid}；命令未执行。",flush=True)
       return
    ctrl_rec={"id":uuid.uuid4().hex,"action":g_act,"candidate_id":cid,"basis":g_pay["basis"],
              "horizon":g_pay.get("horizon"),"actor":"operator",
              "input_sha256":study.digest(text.encode()),"time":time.time(),
              "active_goal_changed":False,"changes_tool_authorization":False}
    study.append(home/"goal-operator-controls.jsonl",ctrl_rec)
    print(f"[UAEA Host · /goal] 已登记显式操作员控制：{g_act} {cid}（将于下一轮写入不可变账本；不伪造对话历史，不触及 ActiveGoal）。",flush=True)
    return
   action,enable,task,conflict=resolve_session_web_input(text,session_web)
   if action=="conflict":
    print(conflict,flush=True)
    return
   if action in ("terminal_command","operator_revocation"):
    event_id=uuid.uuid4().hex
    study.append(home/"web-session-controls.jsonl",{"id":event_id,"command":"/web on" if enable else "/web off",
                  "source":action,
                  "input_sha256":study.digest(text.encode()),"previous_grant":session_web,"time":time.time()})
    session_web=event_id if enable else None
    print("本窗口已允许按需联网，换研究对象也有效。" if session_web else "会话联网已关闭，恢复按轮授权。",flush=True)
    if action=="terminal_command":
     if task is None:return
     text=task
     terminal_web=False
   latest=home/"latest.json"
   source=stopped_source or (Path(pending_branch["source"]) if pending_branch is not None else previous(home,inspect_checkpoint))
   if command_body(text)=="" and web_route(text,source).basis=="await_topic":
    print("请输入本次联网查询的主题。空行取消，/quit 退出。",flush=True)
    return await_topic
   if pending_branch is not None:
    assert_empty_branch_target(home,pending_branch["source"])
    pin_external_branch(home,pending_branch["source"])
    clone_branch_web_sources(home,pending_branch["source"])
    write_branch_origin(home,pending_branch)
    pending_branch=None
   out=home/"runs"/("turn-"+time.strftime("%Y%m%dT%H%M%S")+"-"+uuid.uuid4().hex[:8])
   blocked=home/"needs-review.json"
   pre_turn_gate=None
   post_gate=None
   if rtx is not None and rtx.poll() is not None:
    raise study.StopRequested("Managed 5090D service exited before turn")
   if not a.cpu_fixture and a.guard is not None:
    try:
     # Queue first; thermal cooldown admission runs strictly AFTER 2x empty /metrics, right before run_from.
     pre_q=daily_guard_gate.verify_vllm_queue_empty_2x(guarded_url(launch_config()))
     if not pre_q.get("queue_empty_verified"):
      raise RuntimeError("pre-turn vLLM queue not empty (2x /metrics kv==0 failed)")
     pre_th=daily_guard_gate.verify_guard_thermal_ready(a.guard,max_wait_s=60.0,require_recovery=True,tolerate_transient_tl_le5=True,expected_policy=daily_guard_gate.THERMAL_POLICY_V5)
     if not pre_th.get("thermal_ready"):
      raise RuntimeError("pre-turn guard thermal not ready: "+str(pre_th.get("reason")))
     pre_wm=pre_th.get("thermal_watermark") if isinstance(pre_th.get("thermal_watermark"),dict) else daily_guard_gate.read_guard_thermal_watermark(a.guard,expected_policy=daily_guard_gate.THERMAL_POLICY_V5)
     pre_turn_gate={"thermal":pre_th,"thermal_watermark":pre_wm,"queue_empty":pre_q,"service_binding":binding if isinstance(binding,dict) else None}
    except (OSError,ValueError,TypeError,KeyError,RuntimeError) as exc:
     raise study.StopRequested("PRE_TURN_GUARD_GATE: "+str(exc)) from exc
   blocked.write_text(json.dumps({"attempt":str(out),"reason":"turn in progress; cleared only after coherent seal"}))
   try:
    study.PENDING_GOAL_CONTROLS=_load_goal_controls()
    study.IMPORT_GOAL_BUNDLE=pending_import_bundle
    study.V3_IMPORT_BUNDLE=pending_v3_import_bundle
    turn_exc=None
    try:
     result=study.run_from(source,out,text,a.guard,on_finalizing=interrupt.begin_finalization,terminal_web=terminal_web,session_web=session_web,mode="form_fixture" if a.cpu_form_fixture else None)
    except BaseException as exc:
     turn_exc=exc
     raise
    finally:
     pending_import_bundle=None
     pending_v3_import_bundle=None
     study.IMPORT_GOAL_BUNDLE=None
     study.V3_IMPORT_BUNDLE=None
     study.PENDING_GOAL_CONTROLS=None
     if not a.cpu_fixture and a.guard is not None and out.is_dir():
      post_turn_info=daily_guard_gate.closeout_turn_guard_gate(
          out,a.guard,guarded_url(launch_config()),turn_exception=turn_exc,
          pre_thermal_watermark=(pre_turn_gate.get("thermal_watermark") if isinstance(pre_turn_gate,dict) else None),
          expected_policy=daily_guard_gate.THERMAL_POLICY_V5)
      post_gate={"pre_turn":pre_turn_gate,"post_turn":post_turn_info,"thermal_warnings":post_turn_info.get("thermal_warnings")}
      study.dump(out/"turn-guard-gate.json",post_gate)
      tw=post_turn_info.get("thermal_warnings")
      if isinstance(tw,dict) and tw.get("has_warnings") and tw.get("message"):
       print(tw["message"],flush=True)
    resume=json.loads((out/"resume-manifest.json").read_text()) if (out/"resume-manifest.json").exists() else {}
   except (Exception,KeyboardInterrupt) as problem:
    # A sealed-copy failure can happen after a real final response was printed.
    if out.is_dir():
     try:prior_result=json.loads((out/"result.json").read_text())
     except (OSError,ValueError):prior_result={}
     record_outcome(out,blocked,prior_result,{},problem,post_turn_gate=(post_gate["post_turn"] if post_gate else None))
    raise
   try:
    source_note=calendar_notice(out,result)
   except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
    source_note={"scope":"current_turn","source_verification":"unavailable","error_type":type(exc).__name__,
                 "notice":"[UAEA Host · 来源核对] 本轮无法核对日期来源，相关结论尚未由本次来源校验确认。"}
   if source_note:
    study.dump(out/"source-calendar-check.json",source_note)
    print(source_note["notice"],flush=True)
   policy=json.loads((out/"web-access-policy.json").read_text())
   if result.get("delivery_validation",{}).get("terminal_confirmed"):
    activity=web_activity(policy["tool_names"],result.get("new_calls",[]),thread=result.get("thread"),turn=result.get("turn"))
    if activity:print(activity,flush=True)
    elif not a.cpu_fixture and not policy["enabled"]:
     print("[UAEA Host] 本轮未开放网页工具。连续联网可输入 /web on。",flush=True)
   post_turn_res=post_gate["post_turn"] if post_gate else None
   if not record_outcome(out,blocked,result,resume,post_turn_gate=post_turn_res)["advance_allowed"]:
    if interrupt.exit_requested:return
    if post_turn_res is not None and post_turn_res.get("ok") is not True:
     raise RuntimeError("Post-turn guard gate failed; evidence retained at "+str(out))
    _is_task_incomplete_review=(
        result.get("classification")=="task_incomplete"
        and (
            result.get("reason") in ("task_incomplete","upstream_incomplete")
            or (result.get("delivery_validation") or {}).get("reason")=="upstream_incomplete"
        )
    )
    if (result.get("reason") in ("REQUEST_BUDGET_NO_RETRY","hard_time_limit",TEXT_ONLY,STAGE,DEGENERATE,PREAMBLE,OUTAGE) or result.get("classification") in ("external_interrupt",OUTAGE_CLASS) or _is_task_incomplete_review) and resume.get("resume_eligible") is True:
     stopped_source=review_stopped_turn()
     return
    raise RuntimeError("Turn requires review; evidence retained at "+str(out))
   tmp=latest.with_suffix(".tmp");tmp.write_text(json.dumps({"checkpoint":str(out),"thread":result["thread"],"state_recoverable":True,"delivery_complete":True},ensure_ascii=False));tmp.replace(latest)
   blocked.unlink()
   stopped_source=None
   print("Saved research continuation: "+str(out),flush=True)
   return result
  if a.input_file:
   if a.cpu_fixture and not a.input_file.resolve().is_relative_to(B):raise RuntimeError("CPU fixture input must be inside isolated root")
   try:
    text = a.input_file.read_text(encoding="utf-8").removesuffix("\n")
    validate_input_text(text)
   except UnicodeError:
    p.exit(2,"输入文件必须是有效的 UTF-8。本条未提交。\n")
   send(text)
  else:
   with utf8_terminal_erase(sys.stdin):
    read_line = study.daily_host.repl.read_user_input if rtx is not None else line_reader()
    pending_web=False
    while True:
     try:
      text = read_line("\n联网查询> " if pending_web else "\n你 [联网可用]> " if session_web else "\n你> ")
      validate_input_text(text)
     except EOFError:
      break
     except UnicodeError:
      print("这条输入中有无法识别的字符，尚未提交。请重新输入或粘贴整条消息。", flush=True)
      continue
     if text.strip() in ("/quit","/exit"):break
     if not text.strip():
      pending_web=False
      continue
     pending_web=send(text,terminal_web=pending_web) is await_topic
 finally:
  if server:server.shutdown();server.server_close()
  fcntl.flock(lock,fcntl.LOCK_UN);lock.close()
if __name__=="__main__":main()

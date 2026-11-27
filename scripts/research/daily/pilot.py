"""Isolated real-user research wrapper. No model service launch or history import."""
from pathlib import Path
from daily_delivery_check import DEGENERATE, OUTAGE, OUTAGE_CLASS, PREAMBLE, REASON as TEXT_ONLY, STAGE
import argparse,json,os,signal,sys,time,uuid
os.umask(0o077)
from daily_paths import DATA, HARNESS, guarded_url, launch_config
B = DATA
import study
from daily_source_calendar import calendar_notice
from daily_web import RESUME_SEARCH, command_body, parse_session_web_command, permitted_tools, revokes_session_web, web_activity, web_route
from entry_helpers import assert_empty_branch_target, clone_branch_web_sources, previous, reviewed_budget_source, verify_branch_source, verify_native_origin, write_branch_origin
from session_manager import runtime_lease, pin_external_branch
from terminal_input import line_reader, utf8_terminal_erase, validate_input_text
from research.check_checkpoint import inspect as inspect_checkpoint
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
 if guard is None:return
 try:
  _verify_owned_guard(guard)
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
 if ready.get("url")!=guarded_url(cfg) or ready.get("model")!=cfg["model"] or ready.get("context")!=cfg["context"]:raise RuntimeError("wrong guarded service")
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
    study.daily_host.check_guard(guard);return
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
def record_outcome(out,blocked,result,resume,problem=None):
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


def main():
 if BINARY is None or not BINARY.is_file() or not os.access(BINARY,os.X_OK):
  raise RuntimeError("Configure a verified executable in UAEA_HARNESS_BIN or daily.local.json")
 p=argparse.ArgumentParser(description=__doc__)
 p.add_argument("--profile",default="default")
 p.add_argument("--expected-profile", help="Session picker identity checked under the data lease")
 p.add_argument("--guard",type=Path)
 p.add_argument("--input-file",type=Path)
 p.add_argument("--branch-from",type=Path,help="Start a new empty profile read-only from a verified sealed checkpoint")
 modes=p.add_mutually_exclusive_group()
 modes.add_argument("--cpu-fixture",action="store_true")
 modes.add_argument("--rehearsal",action="store_true",help="Real local model, isolated researcher-authored acceptance profile")
 p.add_argument("--cpu-form-fixture",action="store_true",help=argparse.SUPPRESS)
 a=p.parse_args()
 if a.cpu_form_fixture and not a.cpu_fixture:p.error("form fixture is CPU-only")
 if not a.profile.replace("-","").replace("_","").isalnum():p.error("simple profile name required")
 home=B/("cpu-profiles" if a.cpu_fixture else "rehearsal-profiles" if a.rehearsal else "real-user")/a.profile
 with runtime_lease(B, home, a.branch_from, a.expected_profile):
  return run_profile(a, home)

def run_profile(a, home):
 pending_branch=None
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
 if a.cpu_fixture:
  (workspace/"index.md").write_text("# CPU protocol fixture\nThis is not a natural user Goal.\n")
 else:
  if a.guard is None:a.guard=auto_guard()
  owned_guard(a.guard)
  (home/"service-reference.json").write_text(json.dumps({"guard":str(a.guard),"run_id":json.loads((a.guard/"service/manifest.json").read_text())["run_id"],"scope":"references existing protected service; does not launch or reconfigure it"}))
 study.INPUT_ORIGIN = "cpu_fixture" if a.cpu_fixture else "controlled_rehearsal" if a.rehearsal else "operator_supplied"
 study.P["source_root"]=str(workspace)
 study.CPU=a.cpu_fixture;study.CPU_MODE="form_fixture" if a.cpu_form_fixture else None;study.CPU_RUN_NAME="pilot-cpu-"+a.profile
 study.PHASE="human-input";study.ARM="on"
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
   nonlocal session_web,stopped_source,pending_branch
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
   blocked.write_text(json.dumps({"attempt":str(out),"reason":"turn in progress; cleared only after coherent seal"}))
   try:
    result=study.run_from(source,out,text,a.guard,on_finalizing=interrupt.begin_finalization,terminal_web=terminal_web,session_web=session_web,mode="form_fixture" if a.cpu_form_fixture else None)
    resume=json.loads((out/"resume-manifest.json").read_text()) if (out/"resume-manifest.json").exists() else {}
   except (Exception,KeyboardInterrupt) as problem:
    # A sealed-copy failure can happen after a real final response was printed.
    if out.is_dir():
     try:prior_result=json.loads((out/"result.json").read_text())
     except (OSError,ValueError):prior_result={}
     record_outcome(out,blocked,prior_result,{},problem)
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
   if not record_outcome(out,blocked,result,resume)["advance_allowed"]:
    if interrupt.exit_requested:return
    if (result.get("reason") in ("REQUEST_BUDGET_NO_RETRY","hard_time_limit",TEXT_ONLY,STAGE,DEGENERATE,PREAMBLE,OUTAGE) or result.get("classification") in ("external_interrupt",OUTAGE_CLASS)) and resume.get("resume_eligible") is True:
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
    read_line = line_reader()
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

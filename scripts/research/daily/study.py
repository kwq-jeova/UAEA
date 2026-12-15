"""Isolated research driver; existing Harness owns execution and compaction."""
from daily_adapter import note_role
from daily_checkpoints import TurnCheckpointFiles, dump, json_bytes
from pathlib import Path
from copy import deepcopy
from datetime import datetime
import argparse,hashlib,json,pickle,re,shutil,signal,threading,time,uuid,os
import sys
from daily_paths import CODE, DATA, REPO, ADAPTER, guarded_url, launch_config, read_plan

sys.path[:0] = [str(REPO), str(REPO / "scripts")]
import daily_host
B = DATA
from daily_web import DailyToolRegistry, scoped_web_bindings, DailyWebAdapter, TurnReadOnlyHost, current_web_notice, stage_resume_catalogue, WebRoute, web_route, WEB_NAMES
from scripts.research.budget_policy import BudgetPolicy,BudgetConfig
from web_repeat_budget import RepeatedWebFailure
from daily_web_basis import WebEvidenceBasis
from daily_source_calendar import project_calendar_literals
from input_binding import isolated_input_consumer, verify_input_bindings
from research.continuity_checks import SSEProgress,build_call_cache,started_turn_id,checked_delivery
P=read_plan()
P["source_root"] = str(CODE / P["source_root"])
INPUT_ORIGIN="operator_supplied"
from research.goal_lifecycle import (
    GuardedProjectionPolicy, build_paired_compaction_record, build_pending_compaction_record,
    extract_compaction_summary_from_outbound, extract_raw_compaction_summary,
    finalize_paired_compaction_record,
)
ACTIVE=None;ARM=None;PHASE=None;POLICY=None;CPU=False;CPU_MODE=None;CPU_RUN_NAME="cpu"
GOAL_PROJECTION_MODE=None;GOAL_PROJECTION_POLICY=None;PENDING_GOAL_CONTROLS=None;GOAL_PROJECTION_LOCK_MODE=None
GOAL_SIDECAR_ENABLED=False;GOAL_SIDECAR_ENABLE_THINKING=False;GOAL_SIDECAR_CLIENT=None
IMPORT_GOAL_BUNDLE=None
GOAL_PROTOCOL_VERSION=2;WORKING_MEMORY_MODE="off";M5_ARM=None;V3_CONTROL_ROOT=None;V3_IMPORT_BUNDLE=None;V3_PROFILE_DIR=None
V3_SIDECAR_TRANSPORT=None;V3_SIDECAR_ADAPTER=None
def append(p,v):
 with p.open("a",encoding="utf-8")as f:f.write(json.dumps(v,ensure_ascii=False)+"\n");f.flush()
def digest(data):return hashlib.sha256(data).hexdigest()
rows=daily_host.rows
class StopRequested(RuntimeError):pass
class OperatorInterrupted(RuntimeError):pass
class ExternalWebOutage(RuntimeError):pass
def budget_stop_reason(decision):
 return "REQUEST_BUDGET_NO_RETRY" if decision["reason"]=="request_limit" else decision["reason"]
def make_budget_config(limits):
 hard_s=float(limits["hard_seconds"])
 default_reserve=min(30.0,round(hard_s*0.1,3)) if hard_s>=10.0 else 0.0
 return BudgetConfig(
  soft_seconds=limits["soft_seconds"],
  hard_seconds=limits["hard_seconds"],
  no_progress_seconds=limits["idle_seconds"],
  max_requests=limits["provider_requests_per_turn"],
  max_compaction_requests=limits.get("max_compaction_requests",0),
  final_answer_wall_reserve_seconds=float(limits.get("final_answer_wall_reserve_seconds",default_reserve)),
 )
def validated_temperature(value):
 if value is None:return None
 if isinstance(value,bool) or not isinstance(value,(int,float)):
  raise ValueError("Unsupported temperature: "+repr(value))
 temp=float(value)
 if temp!=temp or temp<0.0 or temp>2.0:
  raise ValueError("Unsupported temperature: "+repr(value))
 return temp
def validated_chat_template_kwargs(value):
 if value is None:return None
 if not isinstance(value,dict):
  raise ValueError("Unsupported chat_template_kwargs: "+repr(value))
 out={}
 for k,v in value.items():
  if not isinstance(k,str) or not k:
   raise ValueError("Unsupported chat_template_kwargs key: "+repr(k))
  if not isinstance(v,(bool,int,float,str)):
   raise ValueError("Unsupported chat_template_kwargs value for "+k+": "+repr(v))
  out[k]=v
 return out
def apply_sampling_limits(q,limits=None,*,compact=False):
 lim=P["limits"] if limits is None else limits
 if compact:
  ctk=validated_chat_template_kwargs(lim.get("compact_chat_template_kwargs"))
  if ctk is not None:q["chat_template_kwargs"]=deepcopy(ctk)
  return
 q["max_output_tokens"]=lim["output_tokens"]
 temp=validated_temperature(lim.get("temperature"))
 if temp is not None:q["temperature"]=temp
 ctk=validated_chat_template_kwargs(lim.get("chat_template_kwargs"))
 if ctk is not None:q["chat_template_kwargs"]=deepcopy(ctk)
def guard_check(guard):
 if guard is None:return
 daily_host.check_guard(guard)
 if (guard/"monitor-exception.json").exists():raise StopRequested("RESOURCE_MONITOR_FAILURE")
from upstream_delivery import UpstreamDelivery
import daily_delivery_check
import daily_compact_receipts
from research.goal_view_condition import prepare_goal_view, _score as score_goal_view
import daily_cf3_projection
import daily_goal_sidecar
def should_restrict_repeated_unavailable_web(q, emitted):
 if not emitted or any(t.get("name") in WEB_NAMES for t in q["tools"]):
  return False
 rejected={item["call_id"] for item in q["input"] if item.get("type")=="function_call_output"
           and item.get("call_id") in emitted and item.get("output")=="unsupported call: "+emitted[item["call_id"]]}
 return len(rejected)>=2

def restrict_repeated_unavailable_web(q, emitted):
 if not should_restrict_repeated_unavailable_web(q, emitted):
  return False
 q["tool_choice"]="none"
 q["input"].append({"type":"message","role":note_role(),"content":[{"type":"input_text","text":
     "[UAEA Host · 本轮联网状态与执行规则]\n本轮网页工具未开放，两次调用均未执行。本次请求已禁用工具调用，请直接用纯文本交付能用现有材料核实的部分，标明尚缺的资料，不要输出 <tool_call> 或任何工具调用标签。"}]})
 return True

def compact_wire_tool_receipts(q):
 """Strip redundant retained_request_ids list on model-facing wire receipts only (Contract 2.3)."""
 for item in q.get("input", []):
  if not isinstance(item, dict) or item.get("type") != "function_call_output":
   continue
  raw = item.get("output")
  if not isinstance(raw, str) or "retained_request_ids" not in raw:
   continue
  try:
   payload = json.loads(raw)
  except ValueError:
   continue
  if not isinstance(payload, dict):
   continue
  data = payload.get("data")
  if not isinstance(data, dict):
   continue
  ed = data.get("execution_decision")
  if isinstance(ed, dict) and isinstance(ed.get("retained_request_ids"), list):
   ed["retained_request_count"] = len(ed.pop("retained_request_ids"))
   item["output"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

class Capture(daily_host.Original):
 def __init__(self,*a,**kw):
  self.count=0;self.out=ACTIVE;self.arm=ARM;self.phase=PHASE;self.policy=POLICY;self.budget_stop=None;self.buffers={};self.event_sequences={};self.first_exception=None
  self.received_at=json.loads((self.out/"input.json").read_text())["received_at"]
  self.sink=daily_host.CaptureSession(Path(kw["audit_path"]).with_name("streams"),daily_host.Budget())
  self.upstream_delivery=UpstreamDelivery(harmony=ADAPTER=="gpt-oss-20b")
  self.harmony_v3=ADAPTER=="gpt-oss-20b" and not CPU
  self.answer_only=False
  self.phase_change=threading.Condition()
  self.emitted_web_calls={}
  self.turn_web_receipts=[]
  self.external_web_outage=None
  self.repeated_web_failure=RepeatedWebFailure()
  self.web_basis=WebEvidenceBasis()
  self.compacted_receipts=[]
  self.cf3_enabled=True
  _sess_root=self.out.parent.parent if self.out.parent.name=="runs" else self.out.parent
  self.session_skill_root=_sess_root/"session-skills-root"
  self.active_codex_home=self.out/"codex-home"
  self.goal_store=None;self.goal_policy=None;self.prior_entry_outcome=None;self.goal_lock_mode=None;self.goal_sidecar_enabled=bool(GOAL_SIDECAR_ENABLED)
  self.goal_protocol_version=int(GOAL_PROTOCOL_VERSION);self.working_memory_mode=str(WORKING_MEMORY_MODE);self.m5_arm=M5_ARM
  self.v3_coordinator=None;self.v3_auth_registry=None;self.v3_current_turn_id=None;self.v3_now_utc_fn=None;self.v3_live_working_memory_mode_fn=None;self._v3_before_commit_lock_hook=None
  self._pending_compaction_pair=None;self._pending_compaction_pairs=[];self.last_goal_telemetry=None;self.unapplied_goal_controls=[]
  self.progress_parser=SSEProgress(self.policy,self.observe_current_event)
  kw["stream_observer"]=self.observe;super().__init__(*a,**kw)
 def observe_event(self,rid,event):
  self.upstream_delivery.observe(rid,event)
  item=event.get("item") or {}
  if (event.get("type")=="response.output_item.done" and item.get("type")=="function_call"
      and item.get("name") in WEB_NAMES and item.get("call_id")):
   self.emitted_web_calls[item["call_id"]]=item["name"]
   return item
 def observe_current_event(self,rid,event):
  proposal=self.observe_event(rid,event)
  if proposal:
   self.repeated_web_failure.proposed(rid,proposal["call_id"],proposal["name"])
 def observe(self,stage,rid,chunk,metadata):
  self.sink(stage,rid,chunk,metadata)
  if stage!="upstream":return
  self.progress_parser.policy=self.policy
  self.progress_parser.feed(rid,chunk)
 def restore_runtime_context(self,*a,**kw):
  try:return self._restore(*a,**kw)
  except BaseException as exc:
   if isinstance(exc,ExternalWebOutage):
    self.external_web_outage=str(exc) or daily_delivery_check.OUTAGE
    raise
   if not isinstance(exc,StopRequested) and self.first_exception is None:
    self.first_exception={"stage":"provider_history_projection","attempt":self.count,"type":type(exc).__name__,"reason":str(exc)}
    dump(self.out/"first-bridge-exception.json",self.first_exception)
   raise
 def set_compaction(self,turn_id,active):
  with self.phase_change:
   super().set_compaction(turn_id,active)
   self.phase_change.notify_all()
 def synchronized_projection(self,request,*,compact=False):
  # Native lifecycle and HTTP arrive on separate channels. In daily a normal
  # request always has registered tools. An empty list may prompt a wait, but
  # cannot authorize summary mode: only the route or the Host lifecycle can.
  with self.phase_change:
   if not compact:
    expects_compaction=request.get("tools")==[]
    def phase_matches():
     return (self._compaction_turn_id is not None)==expects_compaction
    if not phase_matches():
     timeout=2*P["limits"]["poll_seconds"]
     if not self.phase_change.wait_for(phase_matches,timeout=timeout):
      raise ValueError("Native compaction lifecycle disagrees with outgoing tool catalogue")
   return super().restore_runtime_context(request,compact=compact)
 def _restore(self,*a,**kw):
  self.count+=1
  pre=self.policy.evaluate(request_requested=False)
  if pre.action=="stop":
   append(self.out/"budget-events.jsonl",{"event":"request_admission","attempt":self.count,"decision":pre.to_dict()})
   self.budget_stop=pre.to_dict();raise StopRequested(budget_stop_reason(self.budget_stop))
  if daily_delivery_check.is_external_web_outage(self.turn_web_receipts):
   append(self.out/"budget-events.jsonl",{"event":"external_web_outage","attempt":self.count,"reason":daily_delivery_check.OUTAGE})
   raise ExternalWebOutage(daily_delivery_check.OUTAGE)
  tls=getattr(self,"_restored_context_local",None)
  if tls is not None:tls.snapshot=None
  q,d=self.synchronized_projection(*a,**kw);q=deepcopy(q)
  compact=any(x.get("kind")=="host_context_deferred_for_compaction"for x in d)
  decision=self.policy.begin_request("provider-"+str(self.count),compact=compact)
  append(self.out/"budget-events.jsonl",{"event":"request_admission","attempt":self.count,"compact":compact,"decision":decision.to_dict()})
  if not decision.request_allowed:
   self.budget_stop=decision.to_dict();raise StopRequested(budget_stop_reason(self.budget_stop))
  runtime_ctx=getattr(tls,"snapshot",None) if tls is not None else None
  if runtime_ctx is None:
   ctx_lock=getattr(self,"_lock",None)
   if ctx_lock is not None:
    with ctx_lock:runtime_ctx=deepcopy(self._runtime_context)
   else:
    runtime_ctx=deepcopy(self._runtime_context)
  if runtime_ctx is None:
   raise ValueError("Required Host context unavailable; refusing to forward")
  source=next((entry for entry in d if entry.get("source")=="published_host_snapshot"),{})
  snap_sha=runtime_ctx.get("context_sha256")
  source_sha=source.get("host_context_sha256")
  if source_sha is not None and (not snap_sha or snap_sha!=source_sha):
   raise ValueError("Host runtime context snapshot version mismatch; refusing to forward")
  if source.get("thread_id") is not None and source.get("thread_id")!=runtime_ctx.get("thread_id"):
   raise ValueError("Host runtime context thread_id mismatch; refusing to forward")
  host,_omitted,_size=self._bounded_blocks(runtime_ctx["blocks"])
  expected=json.loads(host["uaea.goal_hypotheses"]["value"])
  if self.count==1:dump(self.out/"pre-toggle-first-request.json",q)
  effective_arm=self.arm
  goal_telemetry=None
  if self.goal_policy is not None and self.goal_store is not None:
   tid=runtime_ctx["thread_id"]
   _,goal_telemetry=self.goal_store.guarded_view(
       tid,policy=self.goal_policy,compact=compact,
       prior_entry_outcome=self.prior_entry_outcome,
       native_fallback=self.out/"app-server-events.jsonl")
   if self.goal_lock_mode=="shadow_capture":
    if (goal_telemetry.get("projection_mode")!="shadow_capture" or goal_telemetry.get("effective_wire_arm")!="off"
        or goal_telemetry.get("sidecar_effective_wire_arm","off")!="off"):
     raise StopRequested("STEP1A_SHADOW_LOCK_VIOLATION")
    goal_telemetry["step1a_shadow_locked"]=True
   _sc_on=bool(getattr(self,"goal_sidecar_enabled",False))
   _has_cs_imports=bool(getattr(self.goal_store,"cross_session_imports",None))
   if _has_cs_imports and not _sc_on:
    if self.goal_policy.mode=="guarded_projection":
     raise StopRequested("CROSS_SESSION_JOURNAL_REQUIRES_GOAL_SIDECAR")
    # Hard-block legacy uaea.goal_hypotheses from ever emitting imported cross-session records
    effective_arm="off"
   else:
    effective_arm="off" if _sc_on else goal_telemetry["effective_wire_arm"]
   goal_telemetry["attempt"]=self.count
   goal_telemetry["goal_sidecar_enabled"]=_sc_on
   self.last_goal_telemetry=goal_telemetry
   append(self.out/"goal-projection-telemetry.jsonl",goal_telemetry)
  q,proof=prepare_goal_view(q,effective_arm,expected_view=expected,compact=compact,current_index=source.get("current_goal_index"))
  proof["source_bindings"]=source.get("native_context_bindings",[])
  proof["expected_view"]=expected
  proof["compact"]=compact
  proof["runtime_context_snapshot_sha256"]=snap_sha
  proof["runtime_context_input_id"]=runtime_ctx.get("input_id")
  proof["single_snapshot_consistent"]=(source_sha is None or snap_sha==source_sha)
  if goal_telemetry is not None:
   proof["projection_mode"]=goal_telemetry["projection_mode"]
   proof["turn_suppression_reasons"]=goal_telemetry["turn_suppression_reasons"]
  dump(self.out/f"projection-proof-{self.count}.json",proof)
  if not proof["valid"]:
   raise StopRequested("WIRE_CONDITION_INVALID:"+repr(proof["reasons"]))
  host_injected_external_obj_ids=set()
  if not compact:
   _labels=source.get("block_keys")
   _gidx=source.get("current_goal_index")
   if isinstance(_labels,list) and isinstance(_gidx,int) and "uaea.goal_hypotheses" in _labels:
    _hstart=_gidx-_labels.index("uaea.goal_hypotheses")
    _hlen=len(_labels)-(1 if proof.get("current_renderer_item_removed") else 0)
    if 0<=_hstart and _hstart+_hlen<=len(q.get("input",[])):
     for _hit in q["input"][_hstart:_hstart+_hlen]:
      if isinstance(_hit,dict) and _hit.get("role")=="user":
       host_injected_external_obj_ids.add(id(_hit))
   last_request=decision.request_count==self.policy.config.max_requests
   closing=(last_request or self.repeated_web_failure.will_force_final(q,last_request=last_request)
            or should_restrict_repeated_unavailable_web(q,self.emitted_web_calls))
   current_web_notice(q,self.web_specs, resumed=bool(self.web_previous_text), provider=self.web_provider,
                      authority_block=host.get("uaea.semantic_state_projection"),received_at=self.received_at,
                      excluded_providers=self.web_excluded_providers,closing=closing)
   compact_recovery_report=None
   recovery_omitted_keys=set()
   if self.compacted_receipts:
    # Bind placement to the normalizer's published slot, never to a tag in user text.
    labels=source["block_keys"]
    pos=source["current_goal_index"]-labels.index("uaea.goal_hypotheses")+labels.index("uaea.current_user_request")
    if proof["current_renderer_item_removed"] and source["current_goal_index"]<pos:pos-=1
    current=self._render_blocks({"uaea.current_user_request":host["uaea.current_user_request"]})[0]
    if pos<0 or pos>=len(q["input"]) or q["input"][pos]!=current:raise ValueError("COMPACT_RECOVERY_CURRENT_SLOT_CONFLICT")
    # Locate optional explanations via the same renderer indices. When OFF
    # removes a Goal slot, all following Host positions shift by exactly one.
    slots={}
    for key in daily_compact_receipts.OPTIONAL:
     if key in host:
      index=source["current_goal_index"]-labels.index("uaea.goal_hypotheses")+labels.index(key)
      if proof["current_renderer_item_removed"] and source["current_goal_index"]<index:index-=1
      slots[key]=(index,self._render_blocks({key:host[key]})[0])
    tail_slots={}
    for key in daily_compact_receipts.VOLATILE_TAIL_KEYS:
     if key in host:
      index=source["current_goal_index"]-labels.index("uaea.goal_hypotheses")+labels.index(key)
      if proof["current_renderer_item_removed"] and source["current_goal_index"]<index:index-=1
      tail_slots[key]=(index,self._render_blocks({key:host[key]})[0])
    _pre_compact_ids={id(_it) for _it in q.get("input",[])}
    compact_recovery_report=daily_compact_receipts.project_with_priority(
       q,runtime_ctx["thread_id"],self.compacted_receipts,host_limit=self.max_recovery_bytes,
       host_bytes=_size,current_index=pos,optional_slots=slots,tail_slots=tail_slots)
    for _it in q.get("input",[]):
     if id(_it) not in _pre_compact_ids:
      host_injected_external_obj_ids.add(id(_it))
    recovery_omitted_keys.update(compact_recovery_report.get("omitted_explanations") or ())
   verified_web=self.web_basis.project(q,self.emitted_web_calls,last_request=last_request,closing=closing)
   project_calendar_literals(q,verified_web)
   if self.first_web_tool:
    if q.get("tool_choice") != "auto":
     raise StopRequested("UNEXPECTED_NATIVE_TOOL_CHOICE")
    if any(t.get("name")==self.first_web_tool for t in q["tools"]):
     q["tool_choice"]={"type":"function","name":self.first_web_tool}
    self.first_web_tool=None
   # React only to a rejection of a proposal emitted in this very turn.
   # Historical unavailable-tool messages stay in place and do not trigger finalization.
   restricted_unavail=bool(restrict_repeated_unavailable_web(q,self.emitted_web_calls))
   if restricted_unavail:
    append(self.out/"budget-events.jsonl",{"event":"final_answer_after_repeated_unavailable_web","attempt":self.count})
   repeated=self.repeated_web_failure.project(q,last_request=last_request)
   if repeated:
    append(self.out/"budget-events.jsonl",{"event":"repeated_web_failure","attempt":self.count,**repeated})
   early_eof_closeout=bool(repeated and repeated.get("failure_kind")=="exhausted_eof_fetch" and repeated.get("final_answer_requested") is True)
   early_noprogress_closeout=bool(repeated and repeated.get("failure_kind")=="repeated_web_no_progress" and repeated.get("final_answer_requested") is True)
   cfg_reserve=float(getattr(self.policy.config,"final_answer_wall_reserve_seconds",0.0) or 0.0)
   if cfg_reserve<=0.0 and self.policy.config.hard_seconds>=10.0:
    cfg_reserve=min(30.0,round(self.policy.config.hard_seconds*0.1,3))
   remaining_hard=self.policy.config.hard_seconds-decision.elapsed
   wall_reserve_closeout=bool(cfg_reserve>0.0 and remaining_hard<=cfg_reserve)
   if wall_reserve_closeout:
    append(self.out/"budget-events.jsonl",{
     "event":"wall_clock_final_answer_reserve","attempt":self.count,"compact":False,
     "elapsed":round(decision.elapsed,3),"hard_seconds":self.policy.config.hard_seconds,
     "remaining_hard_seconds":round(remaining_hard,3),"reserve_seconds":cfg_reserve,
     "already_answer_only":bool(self.answer_only),
    })
    if self.answer_only or remaining_hard<=0.5:
     self.budget_stop={**decision.to_dict(),"action":"stop","status":"budget_stop","reason":"final_answer_wall_reserve_exhausted"}
     raise StopRequested("budget_stop:final_answer_wall_reserve_exhausted")
   early_tool_closeout=bool(restricted_unavail or early_eof_closeout or early_noprogress_closeout or wall_reserve_closeout or (repeated and repeated.get("final_answer_requested") is True) or q.get("tool_choice")=="none")
   apply_sampling_limits(q,compact=compact)
   assert [x for x in q.get("tools",[])if x.get("name")=="goal_hypothesis"]==[json.loads((CODE/"actual-prior-tool-definition.json").read_text())],"TOOL_SCHEMA_DRIFT"
  else:
   cfg_reserve=float(getattr(self.policy.config,"final_answer_wall_reserve_seconds",0.0) or 0.0)
   if cfg_reserve<=0.0 and self.policy.config.hard_seconds>=10.0:
    cfg_reserve=min(30.0,round(self.policy.config.hard_seconds*0.1,3))
   remaining_hard=self.policy.config.hard_seconds-decision.elapsed
   if cfg_reserve>0.0 and remaining_hard<=cfg_reserve:
    append(self.out/"budget-events.jsonl",{
     "event":"wall_clock_final_answer_reserve","attempt":self.count,"compact":True,
     "elapsed":round(decision.elapsed,3),"hard_seconds":self.policy.config.hard_seconds,
     "remaining_hard_seconds":round(remaining_hard,3),"reserve_seconds":cfg_reserve,
    })
    self.budget_stop={**decision.to_dict(),"action":"stop","status":"budget_stop","reason":"final_answer_wall_reserve_exhausted"}
    raise StopRequested("budget_stop:final_answer_wall_reserve_exhausted")
   apply_sampling_limits(q,compact=True)
   early_eof_closeout=False;early_noprogress_closeout=False;wall_reserve_closeout=False;early_tool_closeout=False
  decoupled_compact=compact and decision.reason=="compaction_request_admitted"
  force_closeout=(not decoupled_compact and (decision.request_count==self.policy.config.max_requests or early_tool_closeout))
  slot=daily_delivery_check.reserve_answer(q,compact=compact,last=force_closeout)
  if not compact and q.get("tool_choice")=="none":
   self.answer_only=True
   daily_delivery_check.attach_no_tool_stop(q)
  if slot:
   if slot=="budget_answer_reserved":
    self.answer_only=True
   append(self.out/"budget-events.jsonl",{"event":slot,"attempt":self.count})
   if slot=="budget_answer_reserved":
    prefix=("已重复翻页至正文末尾，提前" if early_eof_closeout
            else "连续多次网页抓取无新有效正文，提前" if early_noprogress_closeout
            else "剩余墙钟时间进入终答保留窗口，提前" if wall_reserve_closeout
            else "工具连续不可用或失败，提前" if early_tool_closeout and decision.request_count<self.policy.config.max_requests
            else "")
    print(f"[UAEA Host] {prefix}本轮进入收尾阶段（第 {self.count} 次请求，已关闭工具调用），正在生成阶段答复...",flush=True)
  if CPU and compact:
   q["metadata"]={"cpu_input":"","cpu_text":"","phase":self.phase,"attempt":self.count,"mode":"compact"}
  elif CPU:
   txt="\n".join(c.get("text","")for i in q.get("input",[])for c in i.get("content",[])if isinstance(c,dict))
   cur=json.loads(re.findall(r"<external_uaea.current_user_request>(.*?)</external_uaea.current_user_request>",txt,re.S)[-1])
   q["metadata"]={"cpu_input":cur["input_id"],"cpu_text":cur["text"],"phase":self.phase,"attempt":self.count,"mode":CPU_MODE}
  self.last_goal_exposure=None
  cf3_meta={"schema":"uaea.cf3_projection.v1","applied":False,"reason":"compact_request" if compact else "disabled"}
  if not compact:
   compact_wire_tool_receipts(q)
   if getattr(self,"cf3_enabled",True):
    _active_skills=getattr(self,"active_codex_home",self.out/"codex-home")/"skills"
    _sess_skills=getattr(self,"session_skill_root",None)
    _surviving_host={k:v for k,v in host.items() if k not in recovery_omitted_keys}
    _host_ext_indices={_i for _i,_it in enumerate(q.get("input",[])) if id(_it) in host_injected_external_obj_ids}
    _goal_proj_payload=None
    _lifecycle_wire_arm=(goal_telemetry or {}).get("sidecar_effective_wire_arm",(goal_telemetry or {}).get("effective_wire_arm","off"))
    _approved_active_ids={
        h["candidate_id"] for h in ((goal_telemetry or {}).get("projected_heads") or [])
        if isinstance(h,dict) and isinstance(h.get("candidate_id"),str)
    }
    _approved_shelved_ids={
        h["candidate_id"] for h in ((goal_telemetry or {}).get("projected_shelved_heads") or [])
        if isinstance(h,dict) and isinstance(h.get("candidate_id"),str)
    }
    _approved_constraint_ids={c for c in ((goal_telemetry or {}).get("projected_session_constraint_ids") or []) if isinstance(c,str)}
    # Stage (a): Per-item exposure gate (zero thread-wide cross-session boolean).
    # - Imported items: exposed individually iff present in cross_session_eligible_ids.
    # - Local items: exposed iff unchanged 3-term mechanical condition holds.
    _pre_goal_input_bytes=len(json.dumps(q.get("input") or [],ensure_ascii=False,separators=(",",":")).encode("utf-8"))
    _gctot=int((goal_telemetry or {}).get("compactions_total") or 0)
    _gmax_age=int((goal_telemetry or {}).get("max_eligible_item_age_turns") or 0)
    _local_max_age=(
        int(goal_telemetry["local_max_eligible_item_age_turns"])
        if isinstance(goal_telemetry,dict) and "local_max_eligible_item_age_turns" in goal_telemetry
        else _gmax_age
    )
    _cs_map=(goal_telemetry or {}).get("cross_session_eligible_ids") if isinstance(goal_telemetry,dict) else None
    _cs_active={x for x in ((_cs_map or {}).get("active") or []) if isinstance(x,str)}
    _cs_shelved={x for x in ((_cs_map or {}).get("shelved") or []) if isinstance(x,str)}
    _cs_constraint={x for x in ((_cs_map or {}).get("constraint") or []) if isinstance(x,str)}
    _loc_map=(goal_telemetry or {}).get("local_eligible_ids") if isinstance(goal_telemetry,dict) else None
    if isinstance(_loc_map,dict):
     _loc_active={x for x in (_loc_map.get("active") or []) if isinstance(x,str)}
     _loc_shelved={x for x in (_loc_map.get("shelved") or []) if isinstance(x,str)}
     _loc_constraint={x for x in (_loc_map.get("constraint") or []) if isinstance(x,str)}
    else:
     _loc_active=_approved_active_ids-_cs_active
     _loc_shelved=_approved_shelved_ids-_cs_shelved
     _loc_constraint=_approved_constraint_ids-_cs_constraint
    _local_3term_reasons=[]
    if _gctot>=1:_local_3term_reasons.append("compactions_total>=1")
    if _local_max_age>=2:_local_3term_reasons.append("max_eligible_item_age_turns>=2")
    if _pre_goal_input_bytes>=100_000:_local_3term_reasons.append("pre_goal_input_bytes>=100000")
    _cs_exposed_active=_approved_active_ids&_cs_active
    _cs_exposed_shelved=_approved_shelved_ids&_cs_shelved
    _cs_exposed_constraint=_approved_constraint_ids&_cs_constraint
    _loc_exposed_active=(_approved_active_ids&_loc_active) if _local_3term_reasons else set()
    _loc_exposed_shelved=(_approved_shelved_ids&_loc_shelved) if _local_3term_reasons else set()
    _loc_exposed_constraint=(_approved_constraint_ids&_loc_constraint) if _local_3term_reasons else set()
    _exposed_active_ids=_cs_exposed_active|_loc_exposed_active
    _exposed_shelved_ids=_cs_exposed_shelved|_loc_exposed_shelved
    _exposed_constraint_ids=_cs_exposed_constraint|_loc_exposed_constraint
    _has_cs_exposed=bool(_cs_exposed_active or _cs_exposed_shelved or _cs_exposed_constraint)
    _has_loc_exposed=bool(_loc_exposed_active or _loc_exposed_shelved or _loc_exposed_constraint)
    _exp_reasons=[]
    if _has_cs_exposed:_exp_reasons.append("cross_session_eligible_item")
    if _local_3term_reasons:_exp_reasons.extend(_local_3term_reasons)
    _lifecycle_ok=bool(getattr(self,"goal_sidecar_enabled",False)
        and self.goal_policy is not None
        and self.goal_store is not None
        and self.goal_policy.mode=="guarded_projection"
        and self.goal_lock_mode!="shadow_capture"
        and _lifecycle_wire_arm=="on"
        and bool(_approved_active_ids or _approved_shelved_ids or _approved_constraint_ids))
    _any_item_exposed=bool(_exposed_active_ids or _exposed_shelved_ids or _exposed_constraint_ids)
    _src_tids=list((goal_telemetry or {}).get("source_thread_ids") or [])
    _excl_cs=list((goal_telemetry or {}).get("excluded_cross_session_reasons") or [])
    goal_exposure={"exposure_condition":bool(_exp_reasons),"exposure_gate_triggered":bool(_lifecycle_ok and _any_item_exposed),
        "exposure_gate_reasons":(list(_exp_reasons) if (_lifecycle_ok and _any_item_exposed) else (["suppressed_zero_exposure"] if _lifecycle_ok else ["lifecycle_not_projectable"])),
        "pre_goal_input_bytes":_pre_goal_input_bytes,"compactions_total":_gctot,
        "max_eligible_item_age_turns":_gmax_age,"local_max_eligible_item_age_turns":_local_max_age,
        "cross_session_exposed_ids":{"active":sorted(_cs_exposed_active),"shelved":sorted(_cs_exposed_shelved),"constraint":sorted(_cs_exposed_constraint)},
        "local_exposed_ids":{"active":sorted(_loc_exposed_active),"shelved":sorted(_loc_exposed_shelved),"constraint":sorted(_loc_exposed_constraint)},
        "excluded_cross_session_reasons":_excl_cs,
        "source_thread_ids":_src_tids,
        "source_thread_id":(_src_tids[0] if _src_tids else None),
        "target_thread_id":runtime_ctx.get("thread_id"),
        "lifecycle_wire_arm":_lifecycle_wire_arm,"attempt":self.count}
    goal_pre_budget=None
    if _lifecycle_ok and _any_item_exposed:
     _gstate=daily_goal_sidecar.extract_journal_goal_state(
         self.goal_store,runtime_ctx["thread_id"],
         current_turn=(goal_telemetry or {}).get("turn_index"),
         current_compactions=(goal_telemetry or {}).get("compactions_total"),
         for_next_turn=False,
         allowed_active_candidate_ids=_exposed_active_ids,
         allowed_shelved_candidate_ids=_exposed_shelved_ids,
         allowed_constraint_ids=_exposed_constraint_ids,
         native_fallback=self.out/"app-server-events.jsonl",
         verify_sources=True)
     # Stage (b): pre-budget candidates (whole items; budget applied once inside CF3).
     goal_pre_budget={"active_ids":[h["candidate_id"] for h in _gstate["active_heads"]],
         "shelved_ids":[h["candidate_id"] for h in _gstate["shelved_heads"]],
         "constraint_ids":[c["constraint_id"] for c in _gstate["session_standing_constraints"]]}
     if _gstate["active_heads"] or _gstate["shelved_heads"] or _gstate["session_standing_constraints"]:
      _goal_proj_payload={"active_heads":_gstate["active_heads"],"shelved_heads":_gstate["shelved_heads"],
          "session_standing_constraints":[{"constraint_id":c["constraint_id"],"text":c["text"]} for c in _gstate["session_standing_constraints"]]}
    self.last_goal_exposure=(goal_exposure,goal_pre_budget,_exposed_active_ids,_exposed_shelved_ids,_exposed_constraint_ids)
    q,cf3_meta=daily_cf3_projection.project_request_cf3(
        q,host_blocks=_surviving_host,session_skill_root=_sess_skills,active_skills_sources=_active_skills,
        native_index=getattr(self,"_native_context",None),
        already_omitted_keys=recovery_omitted_keys,host_byte_limit=getattr(self,"max_recovery_bytes",24000),
        host_injected_external_indices=_host_ext_indices,
        goal_projection_payload=_goal_proj_payload)
   if compact_recovery_report is not None:
    _extra_trims=list(cf3_meta.get("budget_trimmed_keys") or [])
    _all_omitted=list(dict.fromkeys(list(compact_recovery_report.get("omitted_explanations") or [])+_extra_trims))
    compact_recovery_report["omitted_explanations"]=_all_omitted
    compact_recovery_report["cf3_budget_trimmed_explanations"]=_extra_trims
    if cf3_meta.get("applied"):
     compact_recovery_report["pre_cf3_recovery_bytes"]=compact_recovery_report.get("final_recovery_bytes")
     compact_recovery_report["final_recovery_bytes"]=cf3_meta["final_host_recovery_bytes"]
     if compact_recovery_report["final_recovery_bytes"]>getattr(self,"max_recovery_bytes",24000):
      raise ValueError("COMPACT_RECOVERY_BYTE_LIMIT_EXCEEDED")
    append(self.out/"compact-receipt-audit.jsonl",{"attempt":self.count,**compact_recovery_report})
  # Final outbound Goal-view & arm="off" verification bound to the exact sent request (Audit Fix #3).
  final_goal_check=score_goal_view(q,effective_arm,expected,compact)
  if not final_goal_check["valid"]:
   raise StopRequested("WIRE_CONDITION_INVALID_FINAL:"+repr(final_goal_check["reasons"]))
  if cf3_meta.get("applied"):
   _host_goal_audit_indices=set(cf3_meta.get("host_owned_item_indices") or [])|set(cf3_meta.get("goal_projection_item_indices") or [])
  else:
   _host_goal_audit_indices={_i for _i,_it in enumerate(q.get("input",[])) if id(_it) in host_injected_external_obj_ids or (isinstance(_it,dict) and _it.get("role")=="developer")}
  outbound_goal_audit=daily_goal_sidecar.inspect_outbound_goal_projection(
      q,host_owned_indices=_host_goal_audit_indices,native_index=getattr(self,"_native_context",None))
  _wire_goal_blocks=int(outbound_goal_audit["goal_projection_block_count"])
  _wire_goal_bytes=int(outbound_goal_audit["projected_goal_bytes"])
  if int(outbound_goal_audit["developer_goal_projection_bytes"])>0:
   raise StopRequested("WIRE_CONDITION_INVALID_FINAL:DEVELOPER_GOAL_PROJECTION_FORBIDDEN")
  _expected_wire_arm=(goal_telemetry.get("sidecar_effective_wire_arm",goal_telemetry.get("effective_wire_arm"))
      if (goal_telemetry is not None and getattr(self,"goal_sidecar_enabled",False))
      else (goal_telemetry.get("effective_wire_arm") if goal_telemetry is not None else None))
  if goal_telemetry is not None and _expected_wire_arm!="on" and _wire_goal_blocks>0:
   raise StopRequested("WIRE_CONDITION_INVALID_FINAL:GOAL_PROJECTION_LEAK_ON_OFF_ARM")
  _gexp=getattr(self,"last_goal_exposure",None) if not compact else None
  if goal_telemetry is not None and getattr(self,"goal_sidecar_enabled",False):
   _exp_triggered=bool(not compact and _gexp is not None and _gexp[0].get("exposure_gate_triggered") is True)
   if (not _exp_triggered) and (_wire_goal_blocks>0 or _wire_goal_bytes>0):
    raise StopRequested("WIRE_CONDITION_INVALID_FINAL:GOAL_PROJECTION_LEAK_WHEN_EXPOSURE_GATE_FALSE")
   if _wire_goal_blocks>0 and (
       outbound_goal_audit.get("parse_errors")
       or int(outbound_goal_audit.get("unidentified_active_count") or 0)>0
       or int(outbound_goal_audit.get("unidentified_shelved_count") or 0)>0
       or int(outbound_goal_audit.get("unidentified_constraint_count") or 0)>0
   ):
    raise StopRequested("WIRE_CONDITION_INVALID_FINAL:UNIDENTIFIED_OR_MALFORMED_GOAL_PROJECTION_ITEM")
   _approved_check=_gexp[2] if (_gexp is not None and len(_gexp)>=5) else {h["candidate_id"] for h in (goal_telemetry.get("projected_heads") or []) if isinstance(h,dict) and isinstance(h.get("candidate_id"),str)}
   if not set(outbound_goal_audit["projected_active_candidate_ids"]).issubset(_approved_check):
    raise StopRequested("WIRE_CONDITION_INVALID_FINAL:UNAPPROVED_GOAL_CANDIDATE_ON_WIRE")
   _approved_shelved_check=_gexp[3] if (_gexp is not None and len(_gexp)>=5) else {h["candidate_id"] for h in (goal_telemetry.get("projected_shelved_heads") or []) if isinstance(h,dict) and isinstance(h.get("candidate_id"),str)}
   if not set(outbound_goal_audit["projected_shelved_candidate_ids"]).issubset(_approved_shelved_check):
    raise StopRequested("WIRE_CONDITION_INVALID_FINAL:UNAPPROVED_SHELVED_GOAL_ON_WIRE")
   _approved_constraint_check=_gexp[4] if (_gexp is not None and len(_gexp)>=5) else {c for c in (goal_telemetry.get("projected_session_constraint_ids") or []) if isinstance(c,str)}
   if not set(outbound_goal_audit.get("projected_constraint_ids") or []).issubset(_approved_constraint_check):
    raise StopRequested("WIRE_CONDITION_INVALID_FINAL:UNAPPROVED_SESSION_CONSTRAINT_ON_WIRE")
  if goal_telemetry is not None and getattr(self,"goal_sidecar_enabled",False):
   if _gexp is None:
    _pre_compact_bytes=len(json.dumps(q.get("input") or [],ensure_ascii=False,separators=(",",":")).encode("utf-8"))
    _gexp=({"exposure_condition":False,"exposure_gate_triggered":False,
            "exposure_gate_reasons":["native_compaction_request" if compact else "cf3_disabled"],
            "pre_goal_input_bytes":_pre_compact_bytes,"compactions_total":int(goal_telemetry.get("compactions_total") or 0),
            "max_eligible_item_age_turns":int(goal_telemetry.get("max_eligible_item_age_turns") or 0),
            "lifecycle_wire_arm":goal_telemetry.get("sidecar_effective_wire_arm","off"),"attempt":self.count},None,set(),set(),set())
   _g_items=[q["input"][_i] for _i in (outbound_goal_audit.get("host_goal_item_indices") or []) if 0<=_i<len(q.get("input",[]))]
   _g_receipt=(cf3_meta or {}).get("goal_projection_receipt") or {}
   _stage_c={"effective_wire_arm":"on" if _wire_goal_blocks>0 else "off","projected_goal_bytes":_wire_goal_bytes,
       "goal_projection_block_count":_wire_goal_blocks,
       "projected_goal_block_sha256":(hashlib.sha256(json.dumps(_g_items,ensure_ascii=False).encode("utf-8")).hexdigest() if _g_items else None),
       "projected_active_ids":list(outbound_goal_audit["projected_active_candidate_ids"]),
       "projected_shelved_ids":list(outbound_goal_audit["projected_shelved_candidate_ids"]),
       "projected_constraint_ids":list(outbound_goal_audit.get("projected_constraint_ids") or []),
       "omitted_active_ids":list(_g_receipt.get("omitted_active_ids") or []),
       "omitted_shelved_ids":list(_g_receipt.get("omitted_shelved_ids") or []),
       "omitted_constraint_ids":list(_g_receipt.get("omitted_constraint_ids") or []),
       "omission_reasons":list(_g_receipt.get("omission_reasons") or [])}
   if _gexp[0].get("exposure_gate_triggered") and _wire_goal_blocks==0 and not _stage_c["omission_reasons"]:
    _stage_c["omission_reasons"]=[{"id":None,"class":"block","reason":"no_eligible_items_after_extraction"}]
   _goal_exposure_record={"stage_a_exposure":_gexp[0],"stage_b_pre_budget_candidates":_gexp[1],"stage_c_post_cf3_outbound":_stage_c}
   proof["goal_exposure_proof"]=_goal_exposure_record
   append(self.out/"goal-projection-exposure.jsonl",{"attempt":self.count,**_goal_exposure_record})
  proof["pre_final_body_sha256"]=proof.get("body_sha256")
  proof["body_sha256"]=final_goal_check["body_sha256"]
  proof["final_outbound_sha256"]=final_goal_check["body_sha256"]
  proof["goal_projection_block_count"]=_wire_goal_blocks
  proof["projected_goal_candidate_ids"]=list(outbound_goal_audit["projected_goal_candidate_ids"])
  proof["projected_active_goal_candidate_ids"]=list(outbound_goal_audit["projected_active_candidate_ids"])
  proof["projected_shelved_goal_candidate_ids"]=list(outbound_goal_audit["projected_shelved_candidate_ids"])
  proof["projected_goal_bytes"]=_wire_goal_bytes
  proof["final_outbound_goal_audit"]=outbound_goal_audit
  proof["final_arm_off_verified"]=bool(effective_arm=="off" and not compact and final_goal_check["valid"] and _wire_goal_blocks==0 and _wire_goal_bytes==0)
  proof["final_current_xml_indices"]=final_goal_check["current_xml_indices"]
  proof["final_unbound_xml"]=final_goal_check["unbound_xml"]
  proof["final_unbound_native"]=final_goal_check["unbound_native"]
  proof["cf3_projection"]=cf3_meta
  proof["stage"]="final_outbound"
  dump(self.out/f"projection-proof-{self.count}.json",proof)
  dump(self.out/f"actual-projected-request-{self.count}.json",q)
  _actual_wire_arm="on" if (effective_arm=="on" or _wire_goal_blocks>0) else "off"
  if not compact and (getattr(self,"_pending_compaction_pairs",None) or self._pending_compaction_pair is not None):
   self._flush_compaction_pair(q,_actual_wire_arm,goal_telemetry)
  return q,d
 def _restore_v3_preamble(self,request,*,compact=False):
  """Once-per-HTTP-attempt preamble (P0-3): executes strictly ONCE regardless of re-projection retries."""
  self.count+=1
  pre=self.policy.evaluate(request_requested=False)
  if pre.action=="stop":
   append(self.out/"budget-events.jsonl",{"event":"request_admission","attempt":self.count,"decision":pre.to_dict()})
   self.budget_stop=pre.to_dict();raise StopRequested(budget_stop_reason(self.budget_stop))
  if daily_delivery_check.is_external_web_outage(self.turn_web_receipts):
   append(self.out/"budget-events.jsonl",{"event":"external_web_outage","attempt":self.count,"reason":daily_delivery_check.OUTAGE})
   raise ExternalWebOutage(daily_delivery_check.OUTAGE)
  tls=getattr(self,"_restored_context_local",None)
  if tls is not None:tls.snapshot=None
  raw_q,d=self.synchronized_projection(request,compact=compact);raw_q=deepcopy(raw_q)
  compact=any(x.get("kind")=="host_context_deferred_for_compaction" for x in d)
  decision=self.policy.begin_request("provider-"+str(self.count),compact=compact)
  append(self.out/"budget-events.jsonl",{"event":"request_admission","attempt":self.count,"compact":compact,"decision":decision.to_dict()})
  if not decision.request_allowed:
   self.budget_stop=decision.to_dict();raise StopRequested(budget_stop_reason(self.budget_stop))
  runtime_ctx=getattr(tls,"snapshot",None) if tls is not None else None
  if runtime_ctx is None:
   ctx_lock=getattr(self,"_lock",None)
   if ctx_lock is not None:
    with ctx_lock:runtime_ctx=deepcopy(self._runtime_context)
   else:
    runtime_ctx=deepcopy(self._runtime_context)
  if runtime_ctx is None:
   raise ValueError("Required Host context unavailable; refusing to forward")
  source=next((entry for entry in d if entry.get("source")=="published_host_snapshot"),{})
  snap_sha=runtime_ctx.get("context_sha256")
  source_sha=source.get("host_context_sha256")
  if source_sha is not None and (not snap_sha or snap_sha!=source_sha):
   raise ValueError("Host runtime context snapshot version mismatch; refusing to forward")
  if source.get("thread_id") is not None and source.get("thread_id")!=runtime_ctx.get("thread_id"):
   raise ValueError("Host runtime context thread_id mismatch; refusing to forward")
  host,_omitted,_size=self._bounded_blocks(runtime_ctx["blocks"])
  expected=json.loads(host["uaea.goal_hypotheses"]["value"]) if "uaea.goal_hypotheses" in host else None
  if self.count==1:dump(self.out/"pre-toggle-first-request.json",raw_q)
  base_q=deepcopy(raw_q)
  legacy_proof={"valid":True,"current_renderer_item_removed":False}
  if expected is not None:
   base_q,legacy_proof=prepare_goal_view(base_q,"off",expected_view=expected,compact=compact,current_index=source.get("current_goal_index"))
   if not legacy_proof["valid"]:
    raise StopRequested("WIRE_CONDITION_INVALID:"+repr(legacy_proof["reasons"]))
  host_injected_external_obj_ids=set()
  compact_recovery_report=None
  recovery_omitted_keys=set()
  if not compact:
   _labels=source.get("block_keys")
   _gidx=source.get("current_goal_index")
   if isinstance(_labels,list) and isinstance(_gidx,int) and "uaea.goal_hypotheses" in _labels:
    _hstart=_gidx-_labels.index("uaea.goal_hypotheses")
    _hlen=len(_labels)-(1 if legacy_proof.get("current_renderer_item_removed") else 0)
    if 0<=_hstart and _hstart+_hlen<=len(base_q.get("input",[])):
     for _hit in base_q["input"][_hstart:_hstart+_hlen]:
      if isinstance(_hit,dict) and _hit.get("role")=="user":
       host_injected_external_obj_ids.add(id(_hit))
   last_request=decision.request_count==self.policy.config.max_requests
   closing=(last_request or self.repeated_web_failure.will_force_final(base_q,last_request=last_request)
            or should_restrict_repeated_unavailable_web(base_q,self.emitted_web_calls))
   if hasattr(self,"web_specs"):
    current_web_notice(base_q,self.web_specs,resumed=bool(getattr(self,"web_previous_text",None)),
                       provider=getattr(self,"web_provider",None),
                       authority_block=host.get("uaea.semantic_state_projection"),received_at=self.received_at,
                       excluded_providers=getattr(self,"web_excluded_providers",()),closing=closing)
   if self.compacted_receipts:
    labels=source["block_keys"]
    pos=source["current_goal_index"]-labels.index("uaea.goal_hypotheses")+labels.index("uaea.current_user_request")
    if legacy_proof.get("current_renderer_item_removed") and source["current_goal_index"]<pos:pos-=1
    current=self._render_blocks({"uaea.current_user_request":host["uaea.current_user_request"]})[0]
    if pos<0 or pos>=len(base_q["input"]) or base_q["input"][pos]!=current:raise ValueError("COMPACT_RECOVERY_CURRENT_SLOT_CONFLICT")
    slots={}
    for key in daily_compact_receipts.OPTIONAL:
     if key in host:
      index=source["current_goal_index"]-labels.index("uaea.goal_hypotheses")+labels.index(key)
      if legacy_proof.get("current_renderer_item_removed") and source["current_goal_index"]<index:index-=1
      slots[key]=(index,self._render_blocks({key:host[key]})[0])
    tail_slots={}
    for key in daily_compact_receipts.VOLATILE_TAIL_KEYS:
     if key in host:
      index=source["current_goal_index"]-labels.index("uaea.goal_hypotheses")+labels.index(key)
      if legacy_proof.get("current_renderer_item_removed") and source["current_goal_index"]<index:index-=1
      tail_slots[key]=(index,self._render_blocks({key:host[key]})[0])
    _pre_compact_ids={id(_it) for _it in base_q.get("input",[])}
    compact_recovery_report=daily_compact_receipts.project_with_priority(
       base_q,runtime_ctx["thread_id"],self.compacted_receipts,host_limit=self.max_recovery_bytes,
       host_bytes=_size,current_index=pos,optional_slots=slots,tail_slots=tail_slots)
    for _it in base_q.get("input",[]):
     if id(_it) not in _pre_compact_ids:
      host_injected_external_obj_ids.add(id(_it))
    recovery_omitted_keys.update(compact_recovery_report.get("omitted_explanations") or ())
   verified_web=self.web_basis.project(base_q,self.emitted_web_calls,last_request=last_request,closing=closing)
   project_calendar_literals(base_q,verified_web)
   if getattr(self,"first_web_tool",None):
    if base_q.get("tool_choice")!="auto":
     raise StopRequested("UNEXPECTED_NATIVE_TOOL_CHOICE")
    if any(t.get("name")==self.first_web_tool for t in base_q.get("tools",[])):
     base_q["tool_choice"]={"type":"function","name":self.first_web_tool}
    self.first_web_tool=None
   restricted_unavail=bool(restrict_repeated_unavailable_web(base_q,self.emitted_web_calls))
   if restricted_unavail:
    append(self.out/"budget-events.jsonl",{"event":"final_answer_after_repeated_unavailable_web","attempt":self.count})
   repeated=self.repeated_web_failure.project(base_q,last_request=last_request)
   if repeated:
    append(self.out/"budget-events.jsonl",{"event":"repeated_web_failure","attempt":self.count,**repeated})
   early_eof_closeout=bool(repeated and repeated.get("failure_kind")=="exhausted_eof_fetch" and repeated.get("final_answer_requested") is True)
   early_noprogress_closeout=bool(repeated and repeated.get("failure_kind")=="repeated_web_no_progress" and repeated.get("final_answer_requested") is True)
   cfg_reserve=float(getattr(self.policy.config,"final_answer_wall_reserve_seconds",0.0) or 0.0)
   if cfg_reserve<=0.0 and self.policy.config.hard_seconds>=10.0:
    cfg_reserve=min(30.0,round(self.policy.config.hard_seconds*0.1,3))
   remaining_hard=self.policy.config.hard_seconds-decision.elapsed
   wall_reserve_closeout=bool(cfg_reserve>0.0 and remaining_hard<=cfg_reserve)
   if wall_reserve_closeout:
    append(self.out/"budget-events.jsonl",{"event":"wall_clock_final_answer_reserve","attempt":self.count,"compact":False,"elapsed":round(decision.elapsed,3),"hard_seconds":self.policy.config.hard_seconds,"remaining_hard_seconds":round(remaining_hard,3),"reserve_seconds":cfg_reserve,"already_answer_only":bool(self.answer_only)})
    if self.answer_only or remaining_hard<=0.5:
     self.budget_stop={**decision.to_dict(),"action":"stop","status":"budget_stop","reason":"final_answer_wall_reserve_exhausted"}
     raise StopRequested("budget_stop:final_answer_wall_reserve_exhausted")
   early_tool_closeout=bool(restricted_unavail or early_eof_closeout or early_noprogress_closeout or wall_reserve_closeout or (repeated and repeated.get("final_answer_requested") is True) or base_q.get("tool_choice")=="none")
   apply_sampling_limits(base_q,compact=compact)
  else:
   cfg_reserve=float(getattr(self.policy.config,"final_answer_wall_reserve_seconds",0.0) or 0.0)
   if cfg_reserve<=0.0 and self.policy.config.hard_seconds>=10.0:
    cfg_reserve=min(30.0,round(self.policy.config.hard_seconds*0.1,3))
   remaining_hard=self.policy.config.hard_seconds-decision.elapsed
   if cfg_reserve>0.0 and remaining_hard<=cfg_reserve:
    append(self.out/"budget-events.jsonl",{"event":"wall_clock_final_answer_reserve","attempt":self.count,"compact":True,"elapsed":round(decision.elapsed,3),"hard_seconds":self.policy.config.hard_seconds,"remaining_hard_seconds":round(remaining_hard,3),"reserve_seconds":cfg_reserve})
    self.budget_stop={**decision.to_dict(),"action":"stop","status":"budget_stop","reason":"final_answer_wall_reserve_exhausted"}
    raise StopRequested("budget_stop:final_answer_wall_reserve_exhausted")
   apply_sampling_limits(base_q,compact=True)
   early_eof_closeout=False;early_noprogress_closeout=False;wall_reserve_closeout=False;early_tool_closeout=False
  decoupled_compact=compact and decision.reason=="compaction_request_admitted"
  force_closeout=(not decoupled_compact and (decision.request_count==self.policy.config.max_requests or early_tool_closeout))
  slot=daily_delivery_check.reserve_answer(base_q,compact=compact,last=force_closeout)
  if not compact and base_q.get("tool_choice")=="none":
   self.answer_only=True
   daily_delivery_check.attach_no_tool_stop(base_q)
  if slot:
   if slot=="budget_answer_reserved":self.answer_only=True
   append(self.out/"budget-events.jsonl",{"event":slot,"attempt":self.count})
  if CPU and compact:
   base_q["metadata"]={"cpu_input":"","cpu_text":"","phase":self.phase,"attempt":self.count,"mode":"compact"}
  elif CPU:
   txt="\n".join(c.get("text","") for i in base_q.get("input",[]) for c in i.get("content",[]) if isinstance(c,dict))
   found_cur=re.findall(r"<external_uaea.current_user_request>(.*?)</external_uaea.current_user_request>",txt,re.S)
   if found_cur:
    cur=json.loads(found_cur[-1])
    base_q["metadata"]={"cpu_input":cur["input_id"],"cpu_text":cur["text"],"phase":self.phase,"attempt":self.count,"mode":CPU_MODE}
  if not compact:
   compact_wire_tool_receipts(base_q)
  base_host_ext_indices={_i for _i,_it in enumerate(base_q.get("input",[])) if id(_it) in host_injected_external_obj_ids}
  surviving_host={k:v for k,v in host.items() if k not in recovery_omitted_keys}
  turn_suppressions=[]
  if self.goal_policy is not None and self.goal_store is not None:
   _,_v2_tel=self.goal_store.guarded_view(runtime_ctx["thread_id"],policy=self.goal_policy,compact=compact,prior_entry_outcome=self.prior_entry_outcome,native_fallback=self.out/"app-server-events.jsonl")
   # P0-1: Decouple v3 from empty v2 ContinuityJournal candidate count! Keep ONLY genuine turn-level policy/lifecycle gates.
   turn_suppressions=[r for r in (_v2_tel.get("turn_suppression_reasons") or []) if r!="no_eligible_active_candidates"]
  elif self.goal_policy is not None:
   if self.goal_policy.mode=="off":turn_suppressions.append("mode_off")
   elif self.goal_policy.mode=="shadow_capture":turn_suppressions.append("mode_shadow_capture_no_projection")
   if compact:turn_suppressions.append("native_compaction_request")
  # P1-2: Run CF3 projection (including session skill whitelist sync/save) ONCE per HTTP attempt in preamble,
  # NEVER inside the retry loop (0 skill-whitelist disk writes during commit_seq/lease/mode retries!).
  precomputed_cf3=None
  if not compact and bool(getattr(self,"cf3_enabled",True)):
   from research.goal_v3.runtime_v3 import identify_cf3_recovery_obj_ids
   active_skills=getattr(self,"active_codex_home",self.out/"codex-home")/"skills"
   sess_skills=getattr(self,"session_skill_root",None)
   _cf3_in=deepcopy(base_q)
   _pre_ids={id(_it) for _it in _cf3_in.get("input",[])}
   _pre_ext_ids={id(_cf3_in["input"][_i]) for _i in base_host_ext_indices if 0<=_i<len(_cf3_in.get("input",[]))}
   _cf3_q,_cf3_meta=daily_cf3_projection.project_request_cf3(
       _cf3_in,
       host_blocks=surviving_host,
       session_skill_root=sess_skills,
       active_skills_sources=active_skills,
       native_index=getattr(self,"_native_context",None),
       already_omitted_keys=recovery_omitted_keys,
       host_byte_limit=getattr(self,"max_recovery_bytes",24000),
       host_injected_external_indices=base_host_ext_indices,
       goal_projection_payload=None,
   )
   _rec_obj_ids=identify_cf3_recovery_obj_ids(
       _cf3_q.get("input",[]),
       cf3_meta=_cf3_meta,
       pre_cf3_obj_ids=_pre_ids,
       host_injected_external_obj_ids=_pre_ext_ids,
       cf3_module=daily_cf3_projection,
   )
   _rec_indices={_i for _i,_it in enumerate(_cf3_q.get("input",[])) if id(_it) in _rec_obj_ids}
   precomputed_cf3=(_cf3_q,_cf3_meta,_rec_indices)
  return {
   "base_q":base_q,"d":d,"compact":compact,"decision":decision,"runtime_ctx":runtime_ctx,"source":source,
   "snap_sha":snap_sha,"source_sha":source_sha,"expected":expected,"surviving_host":surviving_host,
   "recovery_omitted_keys":recovery_omitted_keys,"compact_recovery_report":compact_recovery_report,
   "base_host_ext_indices":base_host_ext_indices,"turn_suppressions":turn_suppressions,
   "precomputed_cf3":precomputed_cf3,
  }
 def dispatch_with_commit_fence(self,*,request,original_body,compact,command,path,headers,thread_id_header,connection,project_fn,omit_native_questions_fn=None):
  """P0-3 / RC-V3-4 lock-fenced dispatch seam invoked by ProviderHistoryBridge._forward in v3 mode."""
  from research.goal_v3.runtime_v3 import (
      V3DispatchBlockedError,dispatch_v3_with_commit_fence,project_v3_request_pure,
  )
  try:
   if self.v3_coordinator is None:
    raise V3DispatchBlockedError("COMMIT_STATE_UNKNOWN","v3_coordinator not attached to Capture bridge")
   projection=project_fn(request,max_goal_history_bytes=self.max_recovery_bytes)
   projected,compatibility=projection.request,()
   if callable(omit_native_questions_fn):
    projected,compatibility=omit_native_questions_fn(projected)
   preamble=self._restore_v3_preamble(projected,compact=compact)
   host_tid=preamble["runtime_ctx"].get("thread_id")
   if host_tid!=self.v3_coordinator.thread_id:
    raise V3DispatchBlockedError("THREAD_ID_MISMATCH",f"Host thread_id {host_tid!r} != coordinator {self.v3_coordinator.thread_id!r}")
   if thread_id_header and thread_id_header!=self.v3_coordinator.thread_id:
    raise V3DispatchBlockedError("THREAD_ID_MISMATCH",f"Request thread-id {thread_id_header!r} != coordinator {self.v3_coordinator.thread_id!r}")
   cur_turn_id=self.v3_current_turn_id or preamble["runtime_ctx"].get("turn_id") or preamble["runtime_ctx"].get("input_id")
   policy_mode=self.goal_policy.mode if self.goal_policy is not None else "guarded_projection"
   def _build_cand(_retry_idx,prep_now):
    live_wm_override=(self.v3_live_working_memory_mode_fn() if callable(self.v3_live_working_memory_mode_fn) else None)
    cand=project_v3_request_pure(
        base_request=preamble["base_q"],
        base_host_ext_indices=preamble["base_host_ext_indices"],
        surviving_host_blocks=preamble["surviving_host"],
        recovery_omitted_keys=preamble["recovery_omitted_keys"],
        session_skill_root=None,
        active_skills_sources=None,
        native_index=getattr(self,"_native_context",None),
        coordinator=self.v3_coordinator,
        auth_registry=self.v3_auth_registry or self.v3_coordinator.auth_registry,
        working_memory_mode_override=live_wm_override,
        now_utc=prep_now,
        goal_sidecar_enabled=bool(getattr(self,"goal_sidecar_enabled",True)),
        goal_policy_mode=policy_mode,
        goal_lock_mode=self.goal_lock_mode,
        is_compact=preamble["compact"],
        turn_suppressions=preamble["turn_suppressions"],
        max_recovery_bytes=getattr(self,"max_recovery_bytes",24000),
        cf3_module=daily_cf3_projection,
        cf3_enabled=bool(getattr(self,"cf3_enabled",True)),
        host_current_thread_id=host_tid,
        request_thread_id=thread_id_header,
        current_turn_id=cur_turn_id,
        precomputed_cf3=preamble["precomputed_cf3"],
    )
    if preamble["expected"] is not None:
     legacy_chk=score_goal_view(cand["q"],"off",preamble["expected"],preamble["compact"])
     if not legacy_chk["valid"]:
      raise V3DispatchBlockedError("H8_OUTBOUND_PROOF_FAILED","Legacy goal_hypotheses leaked: "+repr(legacy_chk["reasons"]))
    return cand
   def _proof_extra(cand):
    return {
     "compact":preamble["compact"],
     "runtime_context_snapshot_sha256":preamble["snap_sha"],
     "runtime_context_input_id":preamble["runtime_ctx"].get("input_id"),
     "current_turn_id":cur_turn_id,
     "single_snapshot_consistent":(preamble["source_sha"] is None or preamble["snap_sha"]==preamble["source_sha"]),
     "projection_mode":policy_mode,
     "turn_suppression_reasons":list(preamble["turn_suppressions"]),
    }
   def _on_win(cand,proof,_fwd_bytes):
    self.last_v3_projection_proof=proof
    crr=preamble["compact_recovery_report"]
    if crr is not None:
     _extra_trims=list(cand["cf3_meta_eff"].get("budget_trimmed_keys") or [])
     crr_copy=deepcopy(crr)
     crr_copy["omitted_explanations"]=list(dict.fromkeys(list(crr_copy.get("omitted_explanations") or [])+_extra_trims))
     crr_copy["cf3_budget_trimmed_explanations"]=_extra_trims
     if cand["cf3_meta_eff"].get("applied"):
      crr_copy["pre_cf3_recovery_bytes"]=crr_copy.get("final_recovery_bytes")
      crr_copy["final_recovery_bytes"]=cand["wm_res"].total_host_recovery_bytes
     append(self.out/"compact-receipt-audit.jsonl",{"attempt":self.count,**crr_copy})
    self.last_goal_telemetry={
     "protocol_version":3,"attempt":self.count,"projection_mode":policy_mode,
     "telemetry_stage":"PREPARED","delivery_status":"PREPARED",
     "prepared_effective_wire_arm":proof["prepared_effective_wire_arm"],
     "actual_effective_wire_arm":None,
     "effective_wire_arm":proof["effective_wire_arm"],
     "working_memory_mode":proof["working_memory_mode"],
     "working_memory_eligible":proof["working_memory_eligible"],
     "prepared_working_memory_wire_arm":proof["prepared_working_memory_wire_arm"],
     "actual_working_memory_wire_arm":None,
     "working_memory_effective_wire_arm":proof["working_memory_effective_wire_arm"],
     "transport_failed_after_prepared":False,
     "linearized_commit_seq":proof["linearized_commit_seq"],
     "outbound_dispatch_id":proof["outbound_dispatch_id"],
    }
    append(self.out/"goal-projection-telemetry.jsonl",self.last_goal_telemetry)
    if not preamble["compact"] and (getattr(self,"_pending_compaction_pairs",None) or self._pending_compaction_pair is not None):
     self._flush_compaction_pair(cand["q"],proof["effective_wire_arm"],None)
   decisions=projection.decisions+compatibility+tuple(preamble["d"])
   def _send_exact_request(fwd_b):
    # P1-R2-2: Explicit pre-write connect separates pre-connect ("not_sent") from mid-write ("unknown") vs completed write ("written").
    if getattr(connection,"sock",None) is None:
     try:
      connection.connect()
     except BaseException as conn_exc:
      try:setattr(conn_exc,"uaea_v3_wire_write_state","not_sent")
      except Exception:pass
      raise
    try:
     connection.request(command,path,body=fwd_b,headers=headers)
    except BaseException as write_exc:
     try:setattr(write_exc,"uaea_v3_wire_write_state","unknown")
     except Exception:pass
     raise
   return dispatch_v3_with_commit_fence(
       coordinator=self.v3_coordinator,
       auth_registry=self.v3_auth_registry or self.v3_coordinator.auth_registry,
       out_dir=self.out,
       attempt=self.count,
       build_candidate_fn=_build_cand,
       build_proof_extra_fn=_proof_extra,
       on_winning_commit_fn=_on_win,
       record_fn=lambda:self._record(decisions,thread_id_header),
       audit_request_fn=lambda fwd_b,seq,extra:(self.audit.request(original_body,fwd_b,path=path,sequence=seq,decisions=decisions,extra=extra) if self.audit is not None else None),
       send_request_fn=_send_exact_request,
       now_utc_fn=self.v3_now_utc_fn,
       live_working_memory_mode_fn=self.v3_live_working_memory_mode_fn,
       before_commit_lock_hook=self._v3_before_commit_lock_hook,
       max_recovery_bytes=getattr(self,"max_recovery_bytes",24000),
       host_current_thread_id=host_tid,
       request_thread_id=thread_id_header,
       current_turn_id=cur_turn_id,
       cf3_module=daily_cf3_projection,
       native_index=getattr(self,"_native_context",None),
   )
  except BaseException as exc:
   if isinstance(exc,ExternalWebOutage):
    self.external_web_outage=str(exc) or daily_delivery_check.OUTAGE
    raise
   if not isinstance(exc,StopRequested) and self.first_exception is None:
    self.first_exception={"stage":"v3_commit_fenced_dispatch","attempt":self.count,"type":type(exc).__name__,"reason":str(exc)}
    dump(self.out/"first-bridge-exception.json",self.first_exception)
   raise
 def finalize_v3_dispatch_proof(self,dispatch_meta,*,upstream_response_id,terminal_sse_status,http_status,transport_error,wire_write_state="unknown",response_received=None,complete_delivery=None):
  """Record non-mutating 4-stage terminal completion & post-send exposure telemetry alongside PREPARED proof (P1-2 / P1-R2-2)."""
  ww_state=str(wire_write_state)
  if ww_state not in ("not_sent","written","unknown"):ww_state="unknown"
  resp_recv=bool(isinstance(http_status,int)) if response_received is None else bool(response_received)
  comp_deliv=bool(ww_state=="written" and http_status==200 and transport_error is None and terminal_sse_status=="completed") if complete_delivery is None else bool(complete_delivery)
  failed_before_send=(ww_state=="not_sent")
  prep_slow=str(dispatch_meta.get("prepared_slow_wire_arm",dispatch_meta.get("prepared_effective_wire_arm","off")))
  prep_wm=str(dispatch_meta.get("prepared_working_memory_wire_arm","off"))
  if ww_state=="not_sent":
   actual_slow="off";actual_wm="off"
   delivery_status="TRANSPORT_FAILED_AFTER_PREPARED"
  elif ww_state=="unknown":
   actual_slow="unknown";actual_wm="unknown"
   delivery_status="TRANSPORT_WRITE_UNKNOWN"
  else:
   actual_slow=prep_slow;actual_wm=prep_wm
   delivery_status="DELIVERED" if comp_deliv else ("WRITTEN_NO_RESPONSE" if not resp_recv else "TRANSPORT_INCOMPLETE")
  append(self.out/"v3-dispatch-completions.jsonl",{
      "protocol_version":3,"attempt":dispatch_meta["attempt"],
      "outbound_dispatch_id":dispatch_meta["outbound_dispatch_id"],
      "forwarded_bytes_sha256":dispatch_meta["forwarded_bytes_sha256"],
      "linearized_commit_seq":dispatch_meta["linearized_commit_seq"],
      "upstream_response_id":upstream_response_id,
      "terminal_sse_status":terminal_sse_status,
      "http_status":http_status,"transport_error":transport_error,
      "wire_write_state":ww_state,
      "response_received":resp_recv,
      "complete_delivery":comp_deliv,
      "delivery_status":delivery_status,
      "transport_failed_after_prepared":bool(transport_error is not None),
      "prepared_slow_wire_arm":prep_slow,
      "prepared_effective_wire_arm":prep_slow,
      "actual_slow_wire_arm":actual_slow,
      "actual_effective_wire_arm":actual_slow,
      "prepared_working_memory_wire_arm":prep_wm,
      "actual_working_memory_wire_arm":actual_wm,
      "working_memory_effective_wire_arm":actual_wm,
  })
  terminal_tel={
      "protocol_version":3,"attempt":dispatch_meta["attempt"],
      "telemetry_stage":"TERMINAL","delivery_status":delivery_status,
      "wire_write_state":ww_state,
      "response_received":resp_recv,
      "complete_delivery":comp_deliv,
      "prepared_slow_wire_arm":prep_slow,
      "prepared_effective_wire_arm":prep_slow,
      "actual_slow_wire_arm":actual_slow,
      "actual_effective_wire_arm":actual_slow,
      "effective_wire_arm":actual_slow,
      "working_memory_mode":dispatch_meta.get("working_memory_mode","off"),
      "working_memory_eligible":bool(dispatch_meta.get("working_memory_eligible",False)),
      "prepared_working_memory_wire_arm":prep_wm,
      "actual_working_memory_wire_arm":actual_wm,
      "working_memory_effective_wire_arm":actual_wm,
      "transport_failed_after_prepared":bool(transport_error is not None),
      "linearized_commit_seq":dispatch_meta["linearized_commit_seq"],
      "outbound_dispatch_id":dispatch_meta["outbound_dispatch_id"],
      "http_status":http_status,"transport_error":transport_error,
      "terminal_sse_status":terminal_sse_status,
  }
  self.last_goal_telemetry=terminal_tel
  append(self.out/"goal-projection-telemetry.jsonl",terminal_tel)
 def _queue_pending_compaction(self,pending_pair):
  if not hasattr(self,"_pending_compaction_pairs") or self._pending_compaction_pairs is None:
   self._pending_compaction_pairs=[]
  self._pending_compaction_pairs.append(pending_pair)
  self._pending_compaction_pair=pending_pair
 def _flush_compaction_pair(self,q,effective_arm,goal_telemetry):
  queue=list(getattr(self,"_pending_compaction_pairs",None) or [])
  if not queue and self._pending_compaction_pair is not None:
   queue=[self._pending_compaction_pair]
  if not queue:
   return
  outbound_info=None
  if q is not None:
   outbound_info={
    "attempt":self.count,
    "body_sha256":digest(json.dumps(q,ensure_ascii=False).encode("utf-8")),
    "projection_mode":goal_telemetry["projection_mode"] if goal_telemetry else ("legacy_"+str(self.arm)),
    "effective_wire_arm":effective_arm,
    "projected_head_ids":[h["candidate_id"] for h in goal_telemetry["projected_heads"]] if goal_telemetry else [],
    "suppressed_head_ids":[h["candidate_id"] for h in goal_telemetry["suppressed_heads"]] if goal_telemetry else [],
   }
  # Strictly close out EVERY queued compaction 1-to-1 in FIFO order (zero silent overwrite or duplicate claiming).
  # Pre-collect SHA-256 of ALL inline summaries present in the queue so no non-inline entry can ever
  # claim a summary owned by an inline compaction. Any non-inline entry followed by a later compaction
  # (inline OR non-inline, i.e. idx < len(queue) - 1) was superseded before outbound -> UNKNOWN.
  inline_hashes={
   digest(item["raw_compaction_summary"].encode("utf-8"))
   for item in queue
   if isinstance(item.get("raw_compaction_summary"),str) and item["raw_compaction_summary"].strip()
  }
  last_idx=len(queue)-1
  for idx,raw_pending in enumerate(queue):
   pending=deepcopy(raw_pending)
   raw_sum=pending.get("raw_compaction_summary")
   src_loc=pending.get("summary_source_location")
   item_outbound=outbound_info
   if not raw_sum:
    if q is None:
     src_loc="turn_ended_before_outbound"
     item_outbound=None
    elif idx!=last_idx:
     src_loc="superseded_before_outbound"
     item_outbound=None
    else:
     seen_hashes=set(getattr(self.goal_store,"seen_compaction_summary_hashes",set()) if self.goal_store is not None else set()) | inline_hashes
     raw_sum,src_loc=extract_compaction_summary_from_outbound(q,already_seen_hashes=seen_hashes)
   pair=finalize_paired_compaction_record(
       pending,raw_summary=raw_sum,summary_source_location=src_loc,outbound_info=item_outbound)
   cid_cmp=pending.get("compaction_id")
   if (self.goal_store is not None and cid_cmp
       and cid_cmp in getattr(self.goal_store,"compaction_pairings",{})
       and cid_cmp not in getattr(self.goal_store,"compaction_closed_ids",set())):
    self.goal_store.record_compaction_paired(pair["thread_id"],pair)
   append(self.out/"compaction-paired-audit.jsonl",pair)
  self._pending_compaction_pairs=[]
  self._pending_compaction_pair=None
 def close(self):
  try:super().close()
  finally:self.sink.close()
daily_host.repl.ProviderHistoryBridge=Capture
class ResearchApp(daily_host.ContinuityApp):
 def _handle_message(self,message):
  p=message.get("params") or {}
  if (message.get("method")=="item/completed" and p.get("threadId")==self.thread_id
      and (p.get("item") or {}).get("type")=="contextCompaction"):
   # The input event is flushed before this method. Publish before the lifecycle
   # releases an ordinary HTTP request waiting on the completed compaction.
   native=rows(self.events_path)
   hosts=rows(self.events_path.parent/"host-rpc-results.jsonl")
   self._history_bridge.compacted_receipts=daily_compact_receipts.collect(
       self.thread_id,native,hosts,build_call_cache(native,hosts),self.goals.store.entries)
   if self._history_bridge.goal_policy is not None:
    c_turn_id=p.get("turnId")
    c_item_id=(p.get("item") or {}).get("id")
    pending_pair=build_pending_compaction_record(
        self.goals.store,self.thread_id,turn_id=c_turn_id,item_id=c_item_id,
        policy=self._history_bridge.goal_policy)
    raw_sum,src_loc=extract_raw_compaction_summary(native,self.thread_id,turn_id=c_turn_id,item_id=c_item_id)
    if raw_sum:
     pending_pair["raw_compaction_summary"]=raw_sum
     pending_pair["summary_source_location"]=src_loc
    self.goals.store.record_compaction(self.thread_id,pending_pair)
    self._history_bridge._queue_pending_compaction(pending_pair)
  return super()._handle_message(message)
 def _turn_lifecycle(self,event):
  super()._turn_lifecycle(event)
  if event == "wait_interrupted":
   # The interactive Harness would return to its control prompt. This research
   # loop owns that prompt, so stop its wait instead of silently polling again.
   raise OperatorInterrupted("Operator interrupted the active turn")
 def _request_turn(self,message,*,timeout):
  self._delivery_request_id=message["id"]
  return super()._request_turn(message,timeout=P["limits"]["poll_seconds"] if not CPU else .1)
 def _send(self,message):
  active=getattr(self,"_handling_call",None)
  if active and "result"in message:
   record={"call_id":active["callId"],"params":deepcopy(active),"result":deepcopy(message["result"]),"host_result_recorded":True,"rpc_send_status":"attempted_not_delivery_proof"}
   append(self.events_path.parent/"host-rpc-results.jsonl",record)
   self._history_bridge.repeated_web_failure.observe(active,message["result"])
   self._history_bridge.web_basis.observe(active,message["result"])
   if active.get("tool") in WEB_NAMES:
    self._history_bridge.turn_web_receipts.append({"params":deepcopy(active),"result":deepcopy(message["result"])})
   if not hasattr(self,"_formed_results"):self._formed_results=set()
   self._formed_results.add(active["callId"])
  return super()._send(message)
def make_app(out,store,guard,route):
 root=Path(P["source_root"]);registry=DailyToolRegistry(daily_host.Sandbox(root,root),daily_host.LedgerStub(out/"tool-traces"), fetch_targets=route.fetch_targets)
 binding=daily_host.DynamicToolBinding.from_registry(registry,"document.read_section",
  description="Read a positive 1-based Markdown section ordinal exactly as listed in the returned catalogue. Partial visible content is not full-document review.",
  input_schema={"type":"object","properties":{"path":{"type":"string"},"section_index":{"type":"integer","minimum":1}},"required":["path","section_index"],"additionalProperties":False})
 bindings=[binding]
 current=json.loads((out/"input.json").read_text())["text"]
 names=route.names
 if names:
  daily_host.repl.load_web_environment(report=False)
  source_root=out.parent.parent/"web-sources"
  source_root.mkdir(exist_ok=True)
  web_adapter=DailyWebAdapter(provider=route.provider,excluded_providers=route.excluded_providers,snapshot_root=source_root/"snapshots",timeout_seconds=20)
  registry.web_adapter=web_adapter
  web=daily_host.repl.register_web_tools(registry,source_root/"source.sqlite",web_adapter)
  bindings.extend(scoped_web_bindings(web, route))
 grant=json.loads((out/"input.json").read_text()).get("session_web_grant")
 dump(out/"web-access-policy.json",{"enabled":bool(names),"basis":("session_operator_command" if grant else "current_operator_input") if names else "offline","session_web_grant":grant,
      "input_sha256":digest(current.encode()),"tool_names":[b.tool_name for b in bindings]})
 rtx=ADAPTER=="gpt-oss-20b"
 adapter=daily_host.ResearchDocumentAdapter(registry,bindings,max_output_chars=12000,inline_interpretation=not rtx)
 cfg={"model":"daily-cpu-fixture","context":65536} if CPU else launch_config()
 url="http://127.0.0.1:18437" if CPU else guarded_url(cfg)
 effort=P["limits"].get("reasoning_effort","none")
 if effort not in ("none","low","medium","high"):raise ValueError("Unsupported reasoning_effort: "+repr(effort))
 validated_temperature(P["limits"].get("temperature"))
 daily_host.write_config(out/"codex-home",url,cfg["context"],model=cfg["model"],n1x=(ADAPTER=="bolt-74b"),
                         reasoning_effort=effort,research_isolation=rtx,native_questions=not rtx)
 app=ResearchApp(continuity=store,codex=daily_host.repl.DEFAULT_CODEX_BIN,codex_home=out/"codex-home",workspace=root,
  base_url=url,adapter=adapter,events_path=out/"app-server-events.jsonl",stderr_path=out/"stderr.log",
  turn_timeout=P["limits"]["hard_seconds"],model=cfg["model"],reasoning_effort=effort,
  execution_contract="shared",goal_mode="shadow",goal_projection="optional",input_actor="test_driver")
 app.adapter.execution_boundary=TurnReadOnlyHost(registry,app.adapter.execution_boundary.semantic,
       app.adapter.execution_boundary.journal_path)
 app.adapter.execution_boundary.CAPABILITIES=tuple(b.capability for b in bindings)
 app.research_fixture_files=[{"path":str(root/"index.md"),"available_since_turn":"same frozen catalogue; existence is not reading"}]
 return app
def call_cache(source):
 return build_call_cache(rows(source/"app-server-events.jsonl"),rows(source/"host-rpc-results.jsonl"))

def snapshot(app,store,out,label):
 """Atomic manifest published after a coherent event-boundary Host snapshot. Active is diagnostic only."""
 writer = getattr(app, "_daily_checkpoint_files", None)
 if writer is None or writer.run != out:
  writer = app._daily_checkpoint_files = TurnCheckpointFiles(out)
 for h in [getattr(app,"_events_file",None),getattr(app,"_stderr_file",None)]:
  if h and not h.closed:h.flush()

 def payloads():
  state = app.semantic_state.delegate._state_for(app.thread_id)
  yield "host-state.pickle", pickle.dumps(state)
  yield "normalizer.pickle", pickle.dumps(app.semantic_state.delegate.normalizer)
  yield "semantic-calls.json", json_bytes(sorted(app.semantic_state.semantic_calls))
  yield "after-state.json", json_bytes({"heads":store.heads(app.thread_id),"versions":list(store.versions.values()),"view":store.view(app.thread_id),"snapshot":app.semantic_state.snapshot(app.thread_id)})
  yield "goal-journal.jsonl", store.path.read_bytes()

 def metadata():
  cursors = {}
  for name in ["app-server-events.jsonl","host-rpc-results.jsonl","execution-contract.trajectory.jsonl","model-http-audit.jsonl"]:
   p = out / name
   if p.exists():
    raw = p.read_bytes()
    cursors[name] = {"bytes":len(raw),"prefix_sha256":digest(raw)}
  return {"label":label,"thread":app.thread_id,"pending_turn":deepcopy(app._pending_turn),"resume_eligible":False,
          "reason":"active/boundary Host snapshot only; Native process not sealed","event_prefixes":cursors}

 return writer.publish(payloads(), metadata)

def seal(app,store,out,terminal_confirmed,reason):
 gen=snapshot(app,store,out,"closed-"+reason)
 for name in ["host-state.pickle","normalizer.pickle","semantic-calls.json","after-state.json"]:
  shutil.copyfile(gen/name,out/name)
 # No Native copy while process is alive; out/codex-home is closed by caller first.
 if terminal_confirmed and reason=="completed":
  all_inputs=[obj.to_dict() for obj in app.semantic_state.delegate._state_for(app.thread_id).runtime_objects.objects if obj.object_type=="workflow_request_input"]
  count=verify_input_bindings(out/"app-server-events.jsonl",app.thread_id,all_inputs,full_state=True)
  dump(out/"registered-input-bindings.json",{"checked_registered_inputs":count,"native_event":"item/completed userMessage","thread":app.thread_id,"matched":True})
 sealed=B/"sealed"/(CPU_RUN_NAME if CPU else"live")/out.parent.name/out.name
 sealed.mkdir(parents=True,exist_ok=False)
 if terminal_confirmed:
  dump(sealed/"native-copy-proof.json",daily_host.clone_native_home(out,sealed/"codex-home",app.thread_id))
  complete_cache=all("result"in v for v in call_cache(out).values())
 else:complete_cache=False
 dump(out/"resume-manifest.json",{"terminal_confirmed":terminal_confirmed,"resume_eligible":terminal_confirmed and complete_cache,
  "thread":app.thread_id,"native_home":str(sealed/"codex-home")if terminal_confirmed else None,
  "host_generation":str(gen),"stop_reason":reason,"historical_call_cache_complete":complete_cache,
  "scope":"research-only; explicit successor may start a new Native Turn, never re-execute old calls"})
 return terminal_confirmed and complete_cache
def _v3_turn_advance_token(out_dir):
 p=Path(out_dir).resolve()
 return f"turn_start:{p.name}:{digest(str(p).encode('utf-8'))[:16]}"
def _copy_v3_profile_from_source(source,eff_v3_prof,*,fresh):
 """P0-REM-1: Unconditionally preserve/fail-closed source v3-profile state on standalone resume."""
 if fresh or source is None:
  return
 src_v3=Path(source)/"v3-profile"
 dst_v3=Path(eff_v3_prof)
 if dst_v3.resolve()==src_v3.resolve():
  return
 if any((dst_v3/n).exists() for n in ("committed_state_tip.json","commit_intent.json","goal-journal.jsonl")):
  return
 if (src_v3/"commit_intent.json").exists():
  raise ValueError("COMMIT_STATE_UNKNOWN: unclosed commit_intent.json in source v3-profile")
 if (src_v3/"committed_state_tip.json").is_file():
  dst_v3.mkdir(parents=True,exist_ok=True)
  shutil.copyfile(src_v3/"committed_state_tip.json",dst_v3/"committed_state_tip.json")
  if (src_v3/"goal-journal.jsonl").is_file():
   shutil.copyfile(src_v3/"goal-journal.jsonl",dst_v3/"goal-journal.jsonl")
 elif src_v3.is_dir() and ((src_v3/"goal-journal.jsonl").exists() or any(p.name!="commit.lock" for p in src_v3.iterdir())):
  dst_v3.mkdir(parents=True,exist_ok=True)
  if (src_v3/"goal-journal.jsonl").is_file():
   shutil.copyfile(src_v3/"goal-journal.jsonl",dst_v3/"goal-journal.jsonl")
  else:
   from research.goal_v3.auth_commit import AuthCommitError
   raise AuthCommitError("MISSING_COMMITTED_TIP_WITH_EXISTING_STATE","source v3-profile lacks committed_state_tip.json while residual commit state exists")
def run_from(source,out,text,guard,mode=None,*,terminal_web=False,session_web=None,on_finalizing=None,pending_goal_controls=None,prior_entry_outcome=None,import_goal_bundle=None,goal_protocol_version=None,working_memory_mode=None,m5_arm=None,v3_control_root=None,v3_import_bundle=None,v3_profile_dir=None):
 global ACTIVE,POLICY,CPU_MODE
 eff_proto=int(GOAL_PROTOCOL_VERSION if goal_protocol_version is None else goal_protocol_version)
 if eff_proto not in (2,3):
  raise ValueError("UNSUPPORTED_GOAL_PROTOCOL_VERSION:"+repr(eff_proto))
 eff_wm_mode=str(WORKING_MEMORY_MODE if working_memory_mode is None else working_memory_mode)
 if eff_proto==3 and eff_wm_mode not in ("off","open_hypotheses","soft_reference"):
  raise ValueError("INVALID_WORKING_MEMORY_MODE:"+repr(eff_wm_mode))
 eff_m5_arm=M5_ARM if m5_arm is None else m5_arm
 if eff_m5_arm not in (None,"B_ON","B_OFF"):
  raise ValueError("INVALID_M5_ARM:"+repr(eff_m5_arm))
 if eff_m5_arm in ("B_ON","B_OFF"):
  if eff_proto!=3:
   raise ValueError("M5_ARM_REQUIRES_GOAL_PROTOCOL_3")
  if eff_wm_mode!="off":
   raise ValueError("M5_ARM_REQUIRES_WORKING_MEMORY_MODE_OFF")
 eff_v3_ctrl=v3_control_root if v3_control_root is not None else V3_CONTROL_ROOT
 eff_v3_bundle=v3_import_bundle if v3_import_bundle is not None else V3_IMPORT_BUNDLE
 eff_v3_prof_override=v3_profile_dir if v3_profile_dir is not None else V3_PROFILE_DIR
 if eff_m5_arm=="B_OFF" and eff_v3_bundle is not None:
  raise ValueError("M5_B_OFF_FORBIDS_V3_IMPORT_BUNDLE")
 if eff_v3_bundle is not None:
  if eff_proto!=3:
   raise ValueError("V3_IMPORT_BUNDLE_REQUIRES_GOAL_PROTOCOL_3")
  if eff_wm_mode!="off":
   raise ValueError("V3_IMPORT_BUNDLE_REQUIRES_WORKING_MEMORY_MODE_OFF")
  if source is not None:
   raise ValueError("V3_IMPORT_BUNDLE_MUTUALLY_EXCLUSIVE_WITH_SOURCE_RESUME_OR_BRANCH")
  if eff_v3_ctrl is None:
   raise ValueError("V3_IMPORT_BUNDLE_REQUIRES_V3_CONTROL_ROOT")
  if not Path(eff_v3_bundle).is_file():
   raise ValueError("V3_IMPORT_BUNDLE_NOT_FOUND:"+str(eff_v3_bundle))
  out_v3_p=Path(out)
  if out_v3_p.exists():
   raise ValueError("V3_IMPORT_BUNDLE_OUTPUT_DIR_ALREADY_EXISTS:"+str(out_v3_p))
  if out_v3_p.parent.name=="runs":
   v3_home_p=out_v3_p.parent.parent
   if out_v3_p.parent.is_dir() and any(out_v3_p.parent.iterdir()):
    raise ValueError("V3_IMPORT_BUNDLE_REQUIRES_FRESH_PROFILE_RUNS_NONEMPTY:"+str(v3_home_p))
   for marker in ("latest.json","branch-origin.json"):
    if (v3_home_p/marker).exists():
     raise ValueError("V3_IMPORT_BUNDLE_REQUIRES_FRESH_PROFILE:"+str(v3_home_p/marker))
   if (v3_home_p/"v3-profile"/"committed_state_tip.json").exists():
    raise ValueError("V3_IMPORT_BUNDLE_REQUIRES_FRESH_V3_PROFILE:"+str(v3_home_p/"v3-profile"))
 effective_bundle=import_goal_bundle if import_goal_bundle is not None else IMPORT_GOAL_BUNDLE
 if effective_bundle is not None:
  if source is not None:
   raise ValueError("IMPORT_GOAL_BUNDLE_MUTUALLY_EXCLUSIVE_WITH_SOURCE_RESUME_OR_BRANCH")
  if not bool(GOAL_SIDECAR_ENABLED):
   raise ValueError("IMPORT_GOAL_BUNDLE_REQUIRES_GOAL_SIDECAR")
  if not Path(effective_bundle).is_file():
   raise ValueError("IMPORT_GOAL_BUNDLE_NOT_FOUND:"+str(effective_bundle))
  out_p=Path(out)
  if out_p.exists():
   raise ValueError("IMPORT_GOAL_BUNDLE_OUTPUT_DIR_ALREADY_EXISTS:"+str(out_p))
  if out_p.parent.name=="runs":
   prof_home=out_p.parent.parent
   if out_p.parent.is_dir() and any(out_p.parent.iterdir()):
    raise ValueError("IMPORT_GOAL_BUNDLE_REQUIRES_FRESH_PROFILE_RUNS_NONEMPTY:"+str(prof_home))
   for marker in ("latest.json","branch-origin.json"):
    if (prof_home/marker).exists():
     raise ValueError("IMPORT_GOAL_BUNDLE_REQUIRES_FRESH_PROFILE:"+str(prof_home/marker))
   ws_root=Path(P["source_root"])
   if ws_root.exists() and ws_root.is_dir() and ws_root.parent==prof_home:
    allowed_ws={"index.md"} if CPU else set()
    for ws_entry in ws_root.rglob("*"):
     rel=ws_entry.relative_to(ws_root)
     if not (ws_entry.is_file() and str(rel) in allowed_ws):
      raise ValueError("IMPORT_GOAL_BUNDLE_WORKSPACE_NONEMPTY:"+str(ws_entry))
 route=WebRoute(frozenset()) if CPU else web_route(text,Path(source) if source else None,terminal_web=terminal_web,session_web=session_web)
 if route.basis=="await_topic":raise ValueError("Standalone /web needs a search topic")
 ACTIVE=out;CPU_MODE=mode
 out.mkdir(parents=True,exist_ok=False)
 dump(out/"input.json",{"text":text,"received_at":datetime.now().astimezone().isoformat(timespec="seconds"),"terminal_command":"/web" if terminal_web else None,"session_web_grant":session_web,"researcher_authored":INPUT_ORIGIN!="operator_supplied","origin":INPUT_ORIGIN,"phase":PHASE})
 dump(out/"human-origin.json",{"actor":"operator","input_kind":"natural_user_entry" if INPUT_ORIGIN=="operator_supplied" else INPUT_ORIGIN,"fixture":INPUT_ORIGIN!="operator_supplied","profile":str(out.parent.parent)})
 fresh=source is None
 if fresh:
  profile=out/"profile"
  thread=None
  cached={}
 else:
  source=Path(source)
  original=json.loads((source/"result.json").read_text());thread=original["thread"]
  if (source/"resume-manifest.json").exists():
   rm=json.loads((source/"resume-manifest.json").read_text());assert rm["resume_eligible"]
  else:assert original["terminal"]=="completed"
  assert json.loads((source/"cleanup.json").read_text())["process_group_state"]=="absent"
  if (source/"resume-manifest.json").exists():
   generation=Path(rm["host_generation"]);manifest=json.loads((generation/"manifest.json").read_text())
   for name,expected_hash in manifest["files"].items():
    assert digest((generation/name).read_bytes())==expected_hash,"CHECKPOINT_GENERATION_CORRUPT"
   for name in ["host-state.pickle","normalizer.pickle","semantic-calls.json","after-state.json"]:
    assert (source/name).read_bytes()==(generation/name).read_bytes(),"CHECKPOINT_ROOT_DIFFERS_FROM_GENERATION"
   assert (source/"profile/goal-journal.jsonl").read_bytes()==(generation/"goal-journal.jsonl").read_bytes(),"CHECKPOINT_JOURNAL_DIFFERS"
   for name,cursor in manifest["event_prefixes"].items():
    assert digest((source/name).read_bytes()[:cursor["bytes"]])==cursor["prefix_sha256"],"CHECKPOINT_EVENT_PREFIX_CHANGED"

  existing=json.loads((source/"after-state.json").read_text())["snapshot"]
  verify_input_bindings(source/"app-server-events.jsonl",thread,existing["workflow_continuity"]["request_continuity"]["inputs"])
  profile=out/"profile";profile.mkdir();shutil.copyfile(source/"profile/goal-journal.jsonl",profile/"goal-journal.jsonl")
  # A stopped source uses the sealed, closed Native home; other files remain immutable original records.
  native_source=source
  if (source/"resume-manifest.json").exists():
   rm=json.loads((source/"resume-manifest.json").read_text())
   native_source=Path(rm["native_home"]).parent
  dump(out/"native-copy-proof.json",daily_host.clone_native_home(native_source,out/"codex-home",thread))
  for name in ["app-server-events.jsonl","execution-contract.trajectory.jsonl","host-rpc-results.jsonl"]:
   if(source/name).exists():shutil.copyfile(source/name,out/name)
  state=(source/"host-state.pickle").read_bytes();norm=(source/"normalizer.pickle").read_bytes()
  sem=set(json.loads((source/"semantic-calls.json").read_text()));expected=json.loads((source/"after-state.json").read_text())["snapshot"]
  native_rows=rows(source/"app-server-events.jsonl")
  host_rows=rows(source/"host-rpc-results.jsonl")
  cached=build_call_cache(native_rows,host_rows)
 limits=P["limits"]if mode!="stop"else{"soft_seconds":.2,"hard_seconds":1.5,"idle_seconds":1.0,"provider_requests_per_turn":6}
 POLICY=BudgetPolicy(make_budget_config(limits))
 with daily_host.ContinuityJournal(profile,create=fresh)as store:
  if (store.cross_session_imports
      and GOAL_PROJECTION_POLICY is not None
      and GOAL_PROJECTION_POLICY.mode=="guarded_projection"
      and not bool(GOAL_SIDECAR_ENABLED)):
   raise ValueError("CROSS_SESSION_JOURNAL_REQUIRES_GOAL_SIDECAR_IN_GUARDED_PROJECTION")
  app=make_app(out,store,guard,route);handler=app._handle_tool_call;loading=[True];restored=False;terminal=False;reason="execution_failure";initial_n=0
  def guarded(message):
   params=message.get("params",{});cid=params.get("callId")
   if cid in cached:
    entry=cached[cid];assert all(params.get(k)==entry["params"].get(k)for k in ["threadId","turnId","tool","arguments"]),"HISTORICAL_CALL_IDENTITY_CONFLICT"
    if "result"not in entry:raise StopRequested("HISTORICAL_CALL_WITHOUT_RESULT_NO_REEXECUTION")
    append(out/"historical-rpc-reuse.jsonl",{"call_id":cid,"new_execution":False,"delivery_status":"cached_reply_not_model_delivery_proof"})
    app._send({"jsonrpc":"2.0","id":message["id"],"result":deepcopy(entry["result"])});return
   if loading[0]:raise StopRequested("NEW_TOOL_DURING_RESTORE_FORBIDDEN")
   guard_check(guard)
   decision=POLICY.evaluate()
   if decision.action=="stop":raise StopRequested(decision.reason)
   app._handling_call=params
   try:
    if app._history_bridge.answer_only:
     app._send({"jsonrpc":"2.0","id":message["id"],"result":{"success":False,"contentItems":[{"type":"inputText","text":"Budget closeout: no new operation executed."}]}})
     return
    return handler(message)
   finally:
    app._handling_call=None
    if cid in getattr(app,"_formed_results",set()):POLICY.note_progress("tool_result",cid,{"host_formed_result":True})
    snapshot(app,store,out,"after-host-call")
  consume=isolated_input_consumer(app,app.semantic_state.consume_raw_event);app.semantic_state.consume_raw_event=lambda *a,**k:[]
  app._handle_tool_call=guarded
  try:
   if not fresh:stage_resume_catalogue(out,thread,app.adapter.dynamic_tools(),dump)
   guard_check(guard);app.start(resume_thread_id=thread);app.semantic_state.consume_raw_event=consume
   app._history_bridge.web_specs=app.adapter.dynamic_tools()
   app._history_bridge.web_previous_text=route.previous_text
   app._history_bridge.web_provider=route.provider
   app._history_bridge.web_excluded_providers=route.excluded_providers
   app._history_bridge.first_web_tool=route.first_tool
   dump(out/"web-request-routing.json",{"first_tool":route.first_tool,"basis":route.basis,
       "provider":route.provider,"previous_turn":original["turn"] if route.previous_text else None})
   if fresh: thread=app.thread_id
   assert app.thread_id==thread
   assert not any(e.get("event")=="request_prepared"for e in rows(out/"model-http-audit.jsonl"))
   v3_coord=None;v3_auth_reg=None
   if eff_proto==3:
    from research.goal_v3.auth_commit import AuthCommitError,HostAuthRegistry,ProfileCommitCoordinator
    if eff_v3_prof_override is not None:
     eff_v3_prof=Path(eff_v3_prof_override)
    elif out.parent.name=="runs":
     eff_v3_prof=out.parent.parent/"v3-profile"
    else:
     eff_v3_prof=out/"v3-profile"
    _copy_v3_profile_from_source(source,eff_v3_prof,fresh=fresh)
    v3_auth_reg=HostAuthRegistry(Path(eff_v3_ctrl)) if eff_v3_ctrl is not None else None
    v3_coord=ProfileCommitCoordinator(eff_v3_prof,thread_id=thread,auth_registry=v3_auth_reg,working_memory_mode=eff_wm_mode,m5_arm=eff_m5_arm)
    if (eff_v3_prof/"committed_state_tip.json").is_file() or (eff_v3_prof/"commit_intent.json").exists() or (eff_v3_prof/"goal-journal.jsonl").exists():
     v3_coord.reload()
    else:
     v3_coord.initialize_if_missing()
    _tip_v3=v3_coord.read_committed_tip()
    if _tip_v3.get("consumed_ticket_ids") or _tip_v3.get("m5_arm") in ("B_ON","B_OFF") or eff_m5_arm in ("B_ON","B_OFF"):
     if eff_wm_mode!="off" or str(_tip_v3.get("working_memory_mode","off"))!="off":
      raise ValueError("M5_OR_CROSS_SESSION_PROFILE_REQUIRES_WORKING_MEMORY_MODE_OFF")
    elif working_memory_mode is not None and eff_wm_mode!=str(_tip_v3.get("working_memory_mode","off")):
     from research.goal_v3.auth_commit import ControlCaller
     v3_coord.set_working_memory_mode(
         caller=ControlCaller(channel="operator_slash_cmd",principal="study_runtime"),
         mode=eff_wm_mode,
     )
    # P0-2 / P0-REM-2: Auto-expire prior-turn turn_only / horizon=='turn' objects BEFORE Turn t+1 R1 hits the wire!
    _turn_advance_token=_v3_turn_advance_token(out)
    if (_tip_v3.get("active_turn_id") is not None or bool(_tip_v3.get("objects"))) and _tip_v3.get("active_turn_id")!=_turn_advance_token:
     v3_coord.advance_turn(turn_id=_turn_advance_token)
    # Two-Phase Session B Target Binding (P1-3 / L896-910): after fresh Session B acquires real B_thread_id
    # and strictly BEFORE Turn B1 HTTP request R_1. B_OFF imports 0 tickets, 0 B.
    if eff_v3_bundle is not None:
     bp_v3=Path(eff_v3_bundle)
     raw_b_v3=bp_v3.read_bytes()
     bundle_obj_v3=json.loads(raw_b_v3.decode("utf-8",errors="strict"))
     imp_res=v3_coord.import_minimal_bundle(
         bundle=bundle_obj_v3,
         import_idempotency_key=f"session_bind:{thread}:{digest(raw_b_v3)[:24]}",
         writer_role="host_coordinator",
     )
     dump(out/"cross-session-import-proof.json",{
         "schema":"uaea.cross_session_import_proof.v3",
         "protocol_version":3,
         "bundle_path":str(bp_v3.resolve()),
         "bundle_sha256":digest(raw_b_v3),
         "target_thread_id":thread,
         "v3_profile_dir":str(eff_v3_prof.resolve()),
         "imported_object_ids":list(imp_res["imported_object_ids"]),
         "consumed_auth_ids":list(imp_res["consumed_auth_ids"]),
         "imported_ticket_count":len(imp_res["consumed_auth_ids"]),
         "commit_seq":int(imp_res["commit_seq"]),
         "fresh_profile":True,
         "copied_session_a_files":0,
     })
    app._history_bridge.goal_protocol_version=3
    app._history_bridge.working_memory_mode=eff_wm_mode
    app._history_bridge.m5_arm=eff_m5_arm
    app._history_bridge.v3_coordinator=v3_coord
    app._history_bridge.v3_auth_registry=v3_auth_reg
    app._history_bridge.v3_current_turn_id=_turn_advance_token
   if effective_bundle is not None:
    from research.goal_continuity import import_cross_session_bundle
    bp=Path(effective_bundle)
    import_cross_session_bundle(store,bp,target_thread_id=thread)
    app.goals.handled=deepcopy(store.handled)
    binding_p=bp.with_name(bp.name+".binding.json")
    dump(out/"cross-session-import-proof.json",{
        "schema":"uaea.cross_session_import_proof.v1",
        "bundle_path":str(bp.resolve()),
        "bundle_sha256":digest(bp.read_bytes()),
        "binding_record_path":str(binding_p.resolve()),
        "target_thread_id":thread,
        "fresh_profile":True,
        "copied_session_a_files":0,
    })
   if not fresh:
    app._history_bridge.compacted_receipts=daily_compact_receipts.collect(thread,native_rows,host_rows,cached,store.entries)
    del native_rows,host_rows
    app.semantic_state.delegate._states[thread]=pickle.loads(state);app.semantic_state.delegate.normalizer=pickle.loads(norm)
    app.semantic_state.semantic_calls=deepcopy(sem)
    app.adapter.execution_boundary._sequence=max((x["sequence"]for x in rows(out/"execution-contract.trajectory.jsonl")),default=0)
    historical_inputs=[obj.to_dict() for obj in app.semantic_state.delegate._state_for(thread).runtime_objects.objects if obj.object_type=="workflow_request_input"]
    verify_input_bindings(out/"app-server-events.jsonl",thread,historical_inputs,full_state=True)
    assert app.semantic_state.snapshot(thread)==expected
    assert daily_host.plain(app.semantic_state.delegate._state_for(thread))==daily_host.plain(pickle.loads(state))
    assert not app.adapter.execution_boundary._boundaries
    assert store.path.read_bytes()==(source/"profile/goal-journal.jsonl").read_bytes()
   restored=True;loading[0]=False;snapshot(app,store,out,"restored-before-input")
   dump(out/"restore-proof.json",{"fresh":fresh,"source":str(source),"thread":thread,"full_Host_state_equal":not fresh,"normalizer_restored":not fresh,"Journal_bytes_equal":not fresh,"new_model_requests_during_restore":0,"new_tool_dispatches_during_restore":0,"historical_cache_entries":len(cached),"new_process":True,"original_process_absent":True})
   resolved_prior_outcome=prior_entry_outcome
   if resolved_prior_outcome is None and not fresh and (source/"entry-outcome.json").is_file():
    try:resolved_prior_outcome=json.loads((source/"entry-outcome.json").read_text())
    except (OSError,ValueError):resolved_prior_outcome={"classification":"unknown","advance_allowed":False}
   # Host-verified same-thread stage_answer resume: compute `host_stage_resume_verified` EXCLUSIVELY
   # from disk verification of the actual selected sealed checkpoint (entry-outcome.json +
   # resume-manifest.json + result.json), unconditionally overwriting any caller-supplied flag or
   # state_recoverable forgery. The flag lives only in memory; entry-outcome.json stays untouched.
   if isinstance(resolved_prior_outcome,dict):
    resolved_prior_outcome={k:v for k,v in resolved_prior_outcome.items() if k!="host_stage_resume_verified"}
    resolved_prior_outcome["host_stage_resume_verified"]=False
    if (resolved_prior_outcome.get("classification")=="stage_answer"
        and not fresh
        and (source/"entry-outcome.json").is_file()
        and (source/"resume-manifest.json").is_file()):
     try:
      _disk_eo=json.loads((source/"entry-outcome.json").read_text())
      _srm=json.loads((source/"resume-manifest.json").read_text())
     except (OSError,ValueError):
      _disk_eo={};_srm={}
     _orig_turn=original.get("turn") if isinstance(original,dict) else None
     _eo_turn=_disk_eo.get("turn_id") or _disk_eo.get("turn")
     _turn_ok=(_eo_turn is None or _orig_turn is None or _eo_turn==_orig_turn)
     if (isinstance(_disk_eo,dict) and isinstance(_srm,dict)
         and _disk_eo.get("classification")=="stage_answer"
         and _disk_eo.get("state_recoverable") is True
         and resolved_prior_outcome.get("state_recoverable") is True
         and _srm.get("resume_eligible") is True
         and _srm.get("stop_reason")=="stage_answer"
         and _srm.get("thread")==thread and app.thread_id==thread
         and _turn_ok):
      resolved_prior_outcome={**resolved_prior_outcome,"host_stage_resume_verified":True}
   active_goal_policy=GOAL_PROJECTION_POLICY
   if active_goal_policy is None and GOAL_PROJECTION_MODE is not None:
    active_goal_policy=GuardedProjectionPolicy(mode=GOAL_PROJECTION_MODE)
   effective_goal_controls=PENDING_GOAL_CONTROLS if pending_goal_controls is None else pending_goal_controls
   unapplied_unknown=[]
   if effective_goal_controls:
    for ctrl in effective_goal_controls:
     cid_c=ctrl.get("candidate_id")
     if cid_c in store.versions:
      store.record_lifecycle(
          cid_c,ctrl["action"],basis=ctrl["basis"],
          horizon=ctrl.get("horizon"),control_id=ctrl.get("id"))
     else:
      miss={"event":"unapplied_unknown_candidate_id","control_id":ctrl.get("id"),
            "action":ctrl.get("action"),"candidate_id":cid_c,"reason":"candidate_id_not_in_journal"}
      unapplied_unknown.append(miss)
      append(out/"goal-control-replay-audit.jsonl",miss)
   app._history_bridge.unapplied_goal_controls=unapplied_unknown
   if GOAL_PROJECTION_LOCK_MODE=="shadow_capture":
    if active_goal_policy is None or active_goal_policy.mode!="shadow_capture":
     raise StopRequested("STEP1A_SHADOW_LOCK_VIOLATION")
   if active_goal_policy is not None:
    app.goals.projection_policy=active_goal_policy
    app.goals.prior_entry_outcome=resolved_prior_outcome
    app._history_bridge.goal_store=store
    app._history_bridge.goal_policy=active_goal_policy
    app._history_bridge.goal_lock_mode=GOAL_PROJECTION_LOCK_MODE
    app._history_bridge.prior_entry_outcome=resolved_prior_outcome
    app._publish_runtime_context()
   initial_n=len(rows(out/"app-server-events.jsonl"));start=time.monotonic()

   POLICY=BudgetPolicy(make_budget_config(limits))
   app._history_bridge.policy=POLICY
   app.run_turn(text)
   while app._pending_turn is not None:
    guard_check(guard)
    if app.process.poll()is not None:raise StopRequested("HARNESS_PROCESS_EXIT")
    if getattr(app._history_bridge,"external_web_outage",None):raise ExternalWebOutage(app._history_bridge.external_web_outage)
    if app._history_bridge.first_exception:raise StopRequested("BRIDGE_EXECUTION_FAILURE:"+json.dumps(app._history_bridge.first_exception,ensure_ascii=False))
    if app._history_bridge.budget_stop:raise StopRequested(budget_stop_reason(app._history_bridge.budget_stop))
    decision=POLICY.evaluate()
    append(out/"budget-events.jsonl",{"event":"wait_boundary","decision":decision.to_dict(),"pending":deepcopy(app._pending_turn)})
    snapshot(app,store,out,"wait-boundary")
    if decision.action=="stop":raise StopRequested(decision.reason)
    app._resume_pending_turn(timeout=P["limits"]["poll_seconds"]if not CPU else .1,journal_unconfirmed=False)
   if getattr(app._history_bridge,"external_web_outage",None):
    raise ExternalWebOutage(app._history_bridge.external_web_outage)
   tail=[x["message"]for x in rows(out/"app-server-events.jsonl")[initial_n:]if"message"in x]
   target_turn=started_turn_id(tail,app._delivery_request_id)
   delivery=checked_delivery(tail,thread,target_turn)
   requests=[e["request_id"] for e in rows(out/"model-http-audit.jsonl") if e.get("event")=="request_prepared"]
   request_id=requests[-1] if requests and len(requests)==app._history_bridge.count else None
   delivery=app._history_bridge.upstream_delivery.classify(delivery,request_id)
   delivery=daily_delivery_check.classified_delivery(out,delivery,app._history_bridge.count,max_requests=POLICY.config.max_requests,turn_id=target_turn)
   terminal=delivery["terminal_confirmed"]
   native={"id":target_turn,"status":delivery["native_status"]}
   answers=delivery["answers"]
   completed=delivery["delivery_complete"]
   reason="completed"if completed else("task_incomplete"if native.get("status")=="completed"else"execution_failure")
   if delivery.get("reason")==daily_delivery_check.STAGE:reason="stage_answer"
   elif delivery.get("reason")==daily_delivery_check.OUTAGE:reason=daily_delivery_check.OUTAGE_CLASS
   result={"thread":thread,"turn":native.get("id"),"terminal":native.get("status","unconfirmed"),"classification":reason,"seconds":time.monotonic()-start,"answers":answers,"delivery_validation":delivery,
    "new_calls":[e["params"]["item"]for e in tail if e.get("method")=="item/completed"and e["params"]["item"].get("type")=="dynamicToolCall"],"provider_requests":app._history_bridge.count,"arm":ARM,"phase":PHASE}
   if delivery.get("reason") in (daily_delivery_check.STAGE,daily_delivery_check.REASON,daily_delivery_check.DEGENERATE,daily_delivery_check.PREAMBLE,daily_delivery_check.OUTAGE):result["reason"]=delivery["reason"]
   if completed:POLICY.evaluate(completed=True)
   # Independent capture eligibility: completed OR stage_answer with a registered raw user_request
   # verified directly in this turn's native app-server userMessage event (fail-closed on faults).
   _stage_user_verified=any(
       m.get("method")=="item/completed"
       and (m.get("params") or {}).get("threadId")==thread
       and (m.get("params") or {}).get("turnId")==target_turn
       and ((m.get("params") or {}).get("item") or {}).get("type")=="userMessage"
       and "".join(
           c.get("text","") for c in (((m.get("params") or {}).get("item") or {}).get("content") or [])
           if isinstance(c,dict) and isinstance(c.get("text"),str)
       )==text
       for m in tail
   )
   sidecar_capture_eligible=bool(completed or (reason=="stage_answer" and target_turn and isinstance(text,str) and text.strip() and _stage_user_verified))
   if (sidecar_capture_eligible and GOAL_SIDECAR_ENABLED and active_goal_policy is not None
       and active_goal_policy.mode in ("shadow_capture","guarded_projection")):
    _sc_cfg={"model":"daily-cpu-fixture"} if CPU else launch_config()
    _sc_url="http://127.0.0.1:18437" if CPU else guarded_url(_sc_cfg)
    if eff_proto==3 and v3_coord is not None:
     from research.goal_v3.sidecar_v3 import run_v3_post_turn_sidecar
     transport=V3_SIDECAR_TRANSPORT
     sidecar_options={"enable_thinking":bool(GOAL_SIDECAR_ENABLE_THINKING)}
     if (completed and eff_m5_arm is None and eff_wm_mode!="off"
         and active_goal_policy.mode=="guarded_projection" and GOAL_PROJECTION_LOCK_MODE!="shadow_capture"):
      from research.goal_v3.grounding import TurnGrounding
      sidecar_options["grounding"]=TurnGrounding(
          proof=getattr(app._history_bridge,"last_v3_projection_proof",{}),
          delivery=app._history_bridge.last_goal_telemetry or {},messages=tail,
          host_results=rows(out/"host-rpc-results.jsonl"),
          registered_tools=frozenset(b.tool_name for b in app.adapter.bindings))
     if transport is None and ADAPTER=="gpt-oss-20b" and not CPU:
      from rtx5090d_repl import V3_OUTPUT_TOKENS,harmony_v3_transport
      sidecar_options.update(enable_thinking=True,max_output_tokens=V3_OUTPUT_TOKENS)
      transport=lambda request: harmony_v3_transport(_sc_url,request,out)
     result["goal_sidecar_v3"]=run_v3_post_turn_sidecar(
         coordinator=v3_coord,turn_id=target_turn,user_request_text=text,
         native_events_path=out/"app-server-events.jsonl",
         transport_fn=transport,adapter=V3_SIDECAR_ADAPTER,
         base_url=_sc_url,model=_sc_cfg["model"],out_dir=out,
         dispatch_turn_id=_turn_advance_token,**sidecar_options)
    else:
     _sc_asst="\n\n".join(a for a in answers if isinstance(a,str))
     result["goal_sidecar"]=daily_goal_sidecar.run_post_turn_sidecar_for_journal(
         store=store,thread_id=thread,turn_id=target_turn,user_request=text,
         assistant_final_text=_sc_asst,out_dir=out,base_url=_sc_url,model=_sc_cfg["model"],
         enable_thinking=bool(GOAL_SIDECAR_ENABLE_THINKING),client=GOAL_SIDECAR_CLIENT,
         projection_mode=active_goal_policy.mode)
   if completed and getattr(app, "controlled_compaction", False):
    from research.longitudinal_dialogue import compact_existing_thread
    guard_check(guard)
    # This optional research-only compact command starts a separate Native Turn.
    # Preserve the user's terminal budget and give the control its normal limits.
    dump(out/"user-turn-budget.json",POLICY.snapshot())
    POLICY=BudgetPolicy(make_budget_config(limits))
    app._history_bridge.policy=POLICY
    compact_existing_thread(app,out,1)
    result["provider_requests_with_compact"]=app._history_bridge.count
   dump(out/"result.json",result)
   return result
  except BaseException as exc:
   if on_finalizing:on_finalizing()
   text_reason=str(exc)or type(exc).__name__
   classification=(daily_delivery_check.OUTAGE_CLASS if isinstance(exc,ExternalWebOutage) else ("external_interrupt"if isinstance(exc,(OperatorInterrupted,KeyboardInterrupt,SystemExit))else("budget_stop"if any(x in text_reason.lower()for x in ["budget","hard","idle","no_progress","soft"])else("resource_stop"if "RESOURCE"in text_reason or "Guard"in text_reason else"execution_failure"))))
   reason=text_reason
   if restored:snapshot(app,store,out,"before-stop")
   outage_turn_id=None;outage_terminal_status=None
   if app._pending_turn is not None:
    outage_turn_id=app._pending_turn.get("turn_id")
    append(out/"budget-events.jsonl",{"event":"interrupt_existing_turn","reason":reason,"pending":deepcopy(app._pending_turn)})
    try:app._control_turn("/turn cancel")
    except Exception as stop_exc:dump(out/"interrupt-error.json",{"type":type(stop_exc).__name__,"reason":str(stop_exc)})
    terminal=app._pending_turn is None
   elif isinstance(exc,ExternalWebOutage) and restored and (out/"app-server-events.jsonl").is_file():
    tail=[x["message"]for x in rows(out/"app-server-events.jsonl")[initial_n:]if"message"in x]
    outage_turn_id=started_turn_id(tail,getattr(app,"_delivery_request_id",None))
    if outage_turn_id:
     t_statuses=[m["params"]["turn"]["status"] for m in tail if m.get("method")=="turn/completed" and m.get("params",{}).get("threadId")==thread and m["params"]["turn"].get("id")==outage_turn_id]
     if len(t_statuses)==1 and t_statuses[0] in ("interrupted","failed","completed"):
      terminal=True;outage_terminal_status=t_statuses[0]
   result={"thread":thread,"terminal":(outage_terminal_status or ("interrupted"if terminal else"unconfirmed")),"classification":classification,"reason":reason,"error_type":type(exc).__name__,"answers":[],"arm":ARM,"phase":PHASE,"no_retry":True}
   if outage_turn_id:result["turn"]=outage_turn_id
   dump(out/"result.json",result);dump(out/"failure.json",result)
   if classification=="resource_stop":raise
   return result
  finally:
   if on_finalizing:on_finalizing()
   if getattr(app._history_bridge,"_pending_compaction_pairs",None) or getattr(app._history_bridge,"_pending_compaction_pair",None) is not None:
    app._history_bridge._flush_compaction_pair(None,None,None)
   if getattr(app._history_bridge,"goal_policy",None) is not None:
    obs_cls=result.get("classification") if "result" in locals() and isinstance(result,dict) else reason
    dump(out/"goal-turn-observability.json",{
     "schema":"uaea.goal_turn_observability.v1",
     "projection_mode":app._history_bridge.goal_policy.mode,
     "policy":app._history_bridge.goal_policy.to_dict(),
     "entry_outcome_classification":obs_cls,
     "prior_entry_outcome":app._history_bridge.prior_entry_outcome,
     "event_counts":store.event_counts(thread) if thread else store.event_counts(),
     "step1a_shadow_locked":bool(app._history_bridge.goal_lock_mode=="shadow_capture"),
     "unapplied_unknown_controls":list(getattr(app._history_bridge,"unapplied_goal_controls",[])),
     "last_request_telemetry":app._history_bridge.last_goal_telemetry,
    })
   app.semantic_state.consume_raw_event=consume
   dump(out/"budget-policy-final.json",POLICY.snapshot())
   if restored:snapshot(app,store,out,"last-event-boundary")
   cleanup=daily_host.close_with_receipt(app,None,None);dump(out/"cleanup.json",cleanup)
   if restored and cleanup["process_group_state"]=="absent":seal(app,store,out,terminal,reason)
def cpu_server():
 from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
 class Handler(BaseHTTPRequestHandler):
  def log_message(self,*a):pass
  def do_POST(self):
   q=json.loads(self.rfile.read(int(self.headers["Content-Length"])));m=q["metadata"];tag=uuid.uuid4().hex
   events=[{"type":"response.created","response":{"id":"cpu-"+tag}}]
   mode=m["mode"]
   if mode=="stop"and m["attempt"]==2:
    self.send_response(200);self.send_header("Content-Type","text/event-stream");self.end_headers()
    try:
     self.wfile.write(("data: "+json.dumps(events[0])+"\n\n").encode());self.wfile.flush()
     for i in range(100):
      e={"type":"response.output_text.delta","item_id":"cpu-text","output_index":0,"content_index":0,"delta":"x","sequence_number":i+1}
      self.wfile.write(("data: "+json.dumps(e)+"\n\n").encode());self.wfile.flush();time.sleep(.05)
    except (BrokenPipeError,ConnectionResetError):pass
    return
   call=None
   if m["attempt"]==1 and mode!="compact":
    call=("goal_hypothesis",{"operation":"form","candidate_id":None,"hypothesis":"CPU fixture only: investigate local continuity protocol.","quote":m["cpu_text"],"input_ids":[m["cpu_input"]],"evidence_ids":[]}) if mode=="form_fixture" else ("read_section",{"path":str(Path(P["source_root"])/"index.md"),"section_index":1})
   if call:
    events.append({"type":"response.output_item.done","output_index":0,"item":{"type":"function_call","id":"item-"+tag,"call_id":"cpu-"+tag,"name":call[0],"arguments":json.dumps(call[1],ensure_ascii=False)}})
   else:events.append({"type":"response.output_item.done","output_index":0,"item":{"type":"message","role":"assistant","id":"msg-"+tag,"status":"completed","content":[{"type":"output_text","text":"CPU protocol only; not cognitive evidence."}]}})
   events.append({"type":"response.completed","response":{"id":"cpu-"+tag,"status":"completed","incomplete_details":None,"usage":{"input_tokens":1000,"output_tokens":20,"total_tokens":1020}}})
   raw="".join("data: "+json.dumps(x,ensure_ascii=False)+"\n\n"for x in events).encode()
   self.send_response(200);self.send_header("Content-Type","text/event-stream");self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
 server=ThreadingHTTPServer(("127.0.0.1",18437),Handler);threading.Thread(target=server.serve_forever,daemon=True).start();return server

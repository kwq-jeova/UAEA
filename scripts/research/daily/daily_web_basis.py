"""A turn-local inventory of Host receipts also visible in this outgoing request."""
from daily_adapter import note_role
import hashlib
import json
import threading
from collections import Counter
from dataclasses import dataclass

_HISTORY = "Historical runtime observation, not a tool invocation or user authorization:\n"
_WEB = frozenset(("web_search", "web_fetch"))


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _target(tool, params, data):
    args = params.get("arguments")
    if not isinstance(args, dict):
        args = {}
    keys = ("url",) if tool == "web_fetch" else ("query", "search_query")
    val = None
    for src in (args, data):
        for k in keys:
            cand = src.get(k)
            if isinstance(cand, str) and cand.strip():
                val = cand
                break
        if val is not None:
            break
    if val is None:
        return None
    cleaned = " ".join(val.split())
    return cleaned if len(cleaned) <= 500 else cleaned[:497] + "..."


def _failure_label(rec):
    if type(rec.http_status) is int:
        return f"HTTP {rec.http_status}"
    if isinstance(rec.execution_status, str) and rec.execution_status:
        return rec.execution_status
    if isinstance(rec.reason, str) and rec.reason:
        return rec.reason
    return "失败"


@dataclass(frozen=True)
class _Receipt:
    tool: str
    reply_hash: str
    kind: str
    reason: str
    execution_status: str
    http_status: object
    target: str | None = None
    source_event_id: str | None = None
    eof: bool = False


def _shape(tool, reply, data):
    if reply.get("ok") is False:
        return "failed"
    if reply.get("ok") is not True:
        return "other"
    if tool == "web_search":
        rows=data.get("citable_results")
        if isinstance(rows,list) and any(isinstance(r, dict) and r.get("citation_scope")=="search_result_only" and r.get("snippet")
               for r in rows):
            return "snippets"
    elif tool == "web_fetch":
        if data.get("source_excerpt_status"):
            return "other"
        fy = data.get("fetch_yield") if isinstance(data.get("fetch_yield"), dict) else None
        if fy is not None:
            if (fy.get("static_html_low_yield") is True
                    or fy.get("continuation_failed") is True
                    or fy.get("excerpt_withdrawn") is True
                    or fy.get("projected_chars") == 0
                    or fy.get("has_new_usable_evidence") is False):
                return "other"
        if data.get("continuation_failed") is True:
            return "other"
        pm = data.get("projection_metrics") if isinstance(data.get("projection_metrics"), dict) else {}
        e = data.get("source_excerpt")
        if isinstance(e, dict):
            raw_b = pm.get("source_chars") if isinstance(pm.get("source_chars"), int) else None
            ext_c = e.get("extracted_text_chars") if isinstance(e.get("extracted_text_chars"), int) else len(str(e.get("text") or ""))
            if raw_b is not None and raw_b >= 50_000 and ext_c <= 500:
                return "other"
        if isinstance(e,dict) and e.get("scope")=="extracted_snapshot_segment_not_full_page" and isinstance(e.get("text"),str) and e["text"]:
            if hashlib.sha256(e["text"].encode()).hexdigest()==e.get("text_sha256"):
                return "excerpts"
    return "other"


def _fetch_eof_info(tool, params, reply, data):
    if tool != "web_fetch" or reply.get("ok") is not True:
        return None, False
    excerpt = data.get("source_excerpt")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    src_eid = None
    if isinstance(excerpt, dict) and isinstance(excerpt.get("source_event_id"), str) and excerpt["source_event_id"]:
        src_eid = excerpt["source_event_id"]
    elif isinstance(data.get("access_event_id"), str) and data["access_event_id"]:
        src_eid = data["access_event_id"]
    elif isinstance(args.get("source_event_id"), str) and args["source_event_id"]:
        src_eid = args["source_event_id"]
    msg = reply.get("message")
    eof = ((isinstance(excerpt, dict) and excerpt.get("has_more") is False)
           or (isinstance(msg, str) and msg.startswith("End of saved extracted text")))
    return src_eid, eof


class WebEvidenceBasis:
    def __init__(self):
        self._receipts={}
        self._exhausted_fetches=set()
        self._lock=threading.Lock()

    def observe(self, params, result):
        tool=params.get("tool")
        cid=params.get("callId")
        if tool not in _WEB or not cid:
            return
        try:
            reply=json.loads(result["contentItems"][0]["text"])
        except (ValueError,TypeError,KeyError,IndexError):
            return
        if not isinstance(reply,dict) or reply.get("tool")!=tool or type(result.get("success")) is not bool or result["success"] is not reply.get("ok"):
            return
        identity=reply.get("identity") or {}
        if not isinstance(identity,dict) or not all(params.get(k) and params[k]==identity.get(v) for k,v in (
            ("threadId","thread_id"),("turnId","turn_id"),("callId","call_id")
        )):
            return
        data=reply.get("data")
        if not isinstance(data,dict):
            return
        target=_target(tool,params,data)
        src_eid,eof=_fetch_eof_info(tool,params,reply,data)
        kind=_shape(tool,reply,data)
        exhaust_key=(target,src_eid) if (eof and target and src_eid) else None
        with self._lock:
            existing=self._receipts.get(cid)
            if cid not in self._receipts and exhaust_key is not None:
                if exhaust_key in self._exhausted_fetches and kind=="excerpts":
                    # Past-EOF/overlapping re-fetch on an already-exhausted snapshot is not a new excerpt.
                    kind="other"
                else:
                    self._exhausted_fetches.add(exhaust_key)
            rec=_Receipt(tool,_digest(reply),kind,data.get("reason"),
                         data.get("execution_status"),data.get("http_status"),target,src_eid,eof)
            if cid in self._receipts and existing!=rec:
                self._receipts[cid]=None  # conflicting or reused identity cannot corroborate a projection
            else:
                self._receipts[cid]=rec

    def project(self, request, proposed, *, last_request=False, closing=False):
        with self._lock:
            eligible={c:r for c,r in self._receipts.items() if r and proposed.get(c)==r.tool}
        if not eligible:
            return None
        seen={}
        for item in request.get("input",[]):
            if not isinstance(item,dict):
                continue
            cid=item.get("call_id")
            if item.get("type")=="function_call_output" and cid in eligible:
                try: value=json.loads(item["output"])
                except (TypeError,ValueError,KeyError): continue
                if _digest(value)==eligible[cid].reply_hash:
                    seen[cid]=eligible[cid].kind
            elif item.get("role") in ("developer","user") and isinstance(item.get("content"),list):
                for part in item["content"]:
                    text=part.get("text","") if isinstance(part,dict) else ""
                    if not isinstance(text,str) or not text.startswith(_HISTORY):
                        continue
                    for line in text[len(_HISTORY):].splitlines():
                        try: fact=json.loads(line)
                        except ValueError: continue
                        if not isinstance(fact,dict):
                            continue
                        cid=fact.get("call_id"); r=eligible.get(cid)
                        obs=fact.get("observation")
                        if (r and r.kind=="failed" and fact.get("schema")=="uaea.terminal_attempt_fact.v1"
                            and fact.get("source")=="runtime_history_projection" and fact.get("terminal") is True
                            and fact.get("replayable") is False and fact.get("state") in ("FAILED","REJECTED")
                            and fact.get("tool")==r.tool and fact.get("reason")==r.reason
                            and isinstance(obs,dict) and obs.get("execution_succeeded") is False
                            and obs.get("execution_status")==r.execution_status and obs.get("http_status")==r.http_status):
                            seen[cid]="failed"
        if not seen:
            return None
        c=Counter(seen.values())
        text=(f"本轮已执行且在本请求内可核对的网页回执：搜索摘要 {c['snippets']} 次，含正文片段的取页 {c['excerpts']} 次，"
              f"失败 {c['failed']} 次，其他 {c['other']} 次。只计算本轮实际可见的回执。"
              "成功打开页面只说明取得该段文字；其中提到的另一个来源可能只有摘要。"
              "引用数据时需把每项的对象、数值、单位和适用时间对应到同一记录，访问日只说明何时访问。")
        if c["snippets"] or c["excerpts"]:
            succeeded_searches=[]
            succeeded_fetches=[]
            for cid,kind in seen.items():
                r=eligible[cid]
                if not r.target:
                    continue
                if kind=="snippets" and r.tool=="web_search":
                    if r.target not in succeeded_searches:
                        succeeded_searches.append(r.target)
                elif kind=="excerpts" and r.tool=="web_fetch":
                    if r.target not in succeeded_fetches:
                        succeeded_fetches.append(r.target)
            if succeeded_searches:
                text+="本轮已成功搜索的查询词（请勿重复相同查询）："+"；".join(f"「{t}」" for t in succeeded_searches)+"。"
            if succeeded_fetches:
                text+="本轮已成功取页的目标（请勿重复抓取同一片段）："+"；".join(succeeded_fetches)+"。"
        exhausted_fetches=[]
        for cid in seen:
            r=eligible[cid]
            if r.tool=="web_fetch" and r.eof and r.target:
                label=f"{r.target}（{r.source_event_id}）" if r.source_event_id else r.target
                if label not in exhausted_fetches:
                    exhausted_fetches.append(label)
        if exhausted_fetches:
            text+="其中已读至正文末尾的取页目标（已无后续内容，请勿继续翻页）："+"；".join(exhausted_fetches)+"。"
        if c["failed"]:
            failed_fetches=[]
            failed_searches=[]
            for cid,kind in seen.items():
                if kind!="failed":
                    continue
                r=eligible[cid]
                if not r.target:
                    continue
                entry=(r.target,_failure_label(r))
                if r.tool=="web_fetch":
                    if entry not in failed_fetches:
                        failed_fetches.append(entry)
                elif r.tool=="web_search":
                    if entry not in failed_searches:
                        failed_searches.append(entry)
            if failed_fetches:
                text+="其中已失败的取页目标（请勿再次抓取）："+"；".join(f"{t}（{s}）" for t,s in failed_fetches)+"。"
            if failed_searches:
                text+="其中已失败的搜索词："+"；".join(f"「{t}」（{s}）" for t,s in failed_searches)+"。"
        if last_request:
            text+=("本轮请求额度已到最后一次：本次请求已禁用工具调用，请直接用纯文本按可见原文逐项作答，"
                   "材料不足的项保留未核实，已有依据的项可以直接交付，不要输出 <tool_call> 或任何工具调用标签。")
        elif closing:
            text+=("本次请求已禁用工具调用：请直接用纯文本按可见原文逐项作答，"
                   "材料不足的项保留未核实，已有依据的项可以直接交付，不要输出 <tool_call> 或任何工具调用标签。")
        elif c["snippets"]+c["excerpts"]>=2:
            text+=("本轮已有足够可见网页回执（仍有剩余请求额度）：若现有材料已足以回答核心问题，"
                   "请直接用纯文本向用户交付完整答复，无需继续调工具；仅当关键子项仍缺少证据时，"
                   "才发起内容明显不同的新查询或新页面抓取，切勿重复已执行的查询或受阻站点。"
                   "发起工具调用时请直接调用，不要在调用前输出过渡预告文字；切勿编造未核实内容。")
        else:
            text+=("本轮仍有剩余请求额度：若关键证据尚未核实、仅有搜索摘要需打开正文或上次查询失败需更换检索词，"
                   "请在本轮继续直接调用 web_fetch 或 web_search 补证后再交付完整答复；发起工具调用时请直接调用，"
                   "不要在调用前输出过渡预告文字。若某网站已返回 403、HTTP 错误或网络失败，不要再尝试抓取同一受阻站点，"
                   "应改查其他来源或直接基于已有回执作答；切勿编造未核实内容。")
        request["input"].append({"type":"message","role":note_role(),"content":[{"type":"input_text","text":"[UAEA Host · 本轮联网状态与执行规则]\n" + text}]})
        return dict(seen)

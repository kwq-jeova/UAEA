"""Mechanical check for an unexecuted tool envelope at the end of a forced closing reply."""
from daily_adapter import closeout_stops, note_role
import hashlib
import json
import re

REASON = "unexecuted_web_call_text"
STAGE = "budget_stage_answer"
DEGENERATE = "degenerate_narration_stub"
PREAMBLE = "unexecuted_action_preamble"
OUTAGE = "web_search_transport_unavailable"
OUTAGE_CLASS = "external_web_outage"
CLOSING_NOTE = "这是本轮最后一次模型请求。请直接向用户交付已有证据支持的结果，说明尚未核实或完成的部分。"
def attach_no_tool_stop(request):
    """Attach decoder stop sequences on outbound tool_choice='none' requests (<= 4 entries)."""
    if request.get("tool_choice") != "none" or not closeout_stops():
        return False
    existing = request.get("stop")
    if isinstance(existing, str):
        stops = [existing]
    elif isinstance(existing, list):
        stops = list(existing)
    else:
        stops = []
    for seq in closeout_stops():
        if seq not in stops and len(stops) < 4:
            stops.append(seq)
    request["stop"] = stops
    return True
def reserve_answer(request, *, compact, last):
    if not last:
        return None
    if compact:
        return "last_slot_native_compaction"
    request["tool_choice"] = "none"
    attach_no_tool_stop(request)
    # Outbound HTTP wire copy only (never mutates registered_user_entry or Native logs):
    # align with Codex compaction role='user' so Bolt's <think> attends to the closeout.
    request["input"].append({"type":"message","role":note_role(),"content":[{"type":"input_text","text":CLOSING_NOTE}]})
    return "budget_answer_reserved"

_ENVELOPE = re.compile(r"\s*<tool_call>\s*<function=([\w.-]+)>\s*(?:<parameter=[\w-]+>[^<>]*</parameter>\s*)*</function>\s*</tool_call>\s*")

def closing_envelope(text):
    # Permit a factual preamble, but require a raw, standalone trailing call block.
    # Quoted, fenced or inline examples in an explanation stay ordinary prose.
    at=text.rfind("<tool_call>")
    if at<0:
        return None
    prefix=text[:at]
    if not re.fullmatch(r" {0,3}",prefix.rsplit("\n",1)[-1]):
        return None
    fence=None
    for line in prefix.splitlines():
        marker=re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$",line)
        if not marker:
            continue
        run,rest=marker.groups()
        if fence is None:
            fence=run
        elif run.startswith(fence) and not rest.strip():
            fence=None
    return None if fence else _ENVELOPE.fullmatch(text[at:])

def _strip_fenced_code(text):
    out = []
    fence = None
    for line in text.replace("\r\n", "\n").splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\n"))
        if marker:
            run, rest = marker.groups()
            if fence is None:
                fence = run
                continue
            if run.startswith(fence) and not rest.strip():
                fence = None
                continue
        if fence is None:
            out.append(line)
    return "".join(out)


def _char_ngrams(text, n=4):
    norm = re.sub(r"[\W_]+", "", text.lower())
    if len(norm) < n:
        return set()
    return {norm[i:i + n] for i in range(len(norm) - n + 1)}


def degenerate_narration_stub(text, *, no_turn_tool_calls=False):
    """Objective structural check outside code fences for tool-suppression gaps or repetition loops."""
    if not isinstance(text, str) or not text.strip():
        return None
    prose = _strip_fenced_code(text)
    if len(re.findall(r"\n{4,}", prose)) >= 2 and (no_turn_tool_calls or len(prose.strip()) < 1000):
        return "repeated_blank_gaps"
    paras = [p.strip() for p in re.split(r"\n\s*\n+", prose.strip()) if p.strip()]
    grams = [g for p in paras if len(re.sub(r"[\W_]+", "", p)) >= 20 and (g := _char_ngrams(p))]
    for i, gi in enumerate(grams):
        matches = 1
        for j, gj in enumerate(grams):
            if i == j:
                continue
            union = len(gi | gj)
            if union and (len(gi & gj) / union) >= 0.55:
                matches += 1
        if matches >= 3:
            return "repeated_paragraphs"
    return None


_PREAMBLE_HEADING_OR_LIST = re.compile(r"(?m)^ {0,3}(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)")
_PREAMBLE_PROMISES = (
    re.compile(r"让我(?:继续|立即|先|再)?(?:读取|搜索|搜集|获取|查询|查找|抓取|核查|查证)"),
    re.compile(r"先尝试(?:重新|再|继续)?(?:搜集|搜索|获取|读取|查询|抓取)"),
    re.compile(r"我将[^\n。！？!?]{0,40}(?:搜集|搜索|获取|查询|读取)[^\n。！？!?]{0,20}(?:数据|资料|内容|观点|信息|来源|页面)"),
    re.compile(r"(?:读取|搜索|搜集|获取|查询|抓取)[^\n]{0,30}(?:：|:|……|\.\.\.)\s*$"),
)


def _strip_leading_think_residue(text):
    if "</think>" in text:
        return re.sub(r"^.*?</think>\s*", "", text, count=1, flags=re.S)
    return text


def unexecuted_action_preamble(text):
    """Detect non-substantive first-person retrieval-announcement stubs (Contract 1)."""
    if not isinstance(text, str):
        return None
    stripped = _strip_leading_think_residue(text).strip()
    if not stripped or len(stripped) >= 240:
        return None
    if _PREAMBLE_HEADING_OR_LIST.search(stripped):
        return None
    sentences = [s.strip() for s in re.split(r"[。！？!?\n]+", stripped) if s.strip()]
    if not sentences or len(sentences) > 3:
        return None
    for pat in _PREAMBLE_PROMISES:
        if pat.search(stripped):
            return pat.pattern
    return None


def _parse_receipt_record(rec):
    if not isinstance(rec, dict):
        return None, None, None
    params = rec.get("params") if isinstance(rec.get("params"), dict) else {}
    tool = params.get("tool") or rec.get("tool")
    if tool not in ("web_search", "web_fetch"):
        return None, None, None
    result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
    items = result.get("contentItems") or []
    if not items or not isinstance(items[0], dict):
        return tool, params, None
    try:
        reply = json.loads(items[0].get("text", ""))
    except (TypeError, ValueError):
        return tool, params, None
    return (tool, params, reply) if isinstance(reply, dict) else (tool, params, None)


def _is_usable_fetch_receipt(data):
    if not isinstance(data, dict):
        return False
    if data.get("source_excerpt_status"):
        return False
    fy = data.get("fetch_yield") if isinstance(data.get("fetch_yield"), dict) else None
    if fy is not None:
        if (fy.get("static_html_low_yield") is True
                or fy.get("continuation_failed") is True
                or fy.get("excerpt_withdrawn") is True
                or fy.get("projected_chars") == 0
                or fy.get("has_new_usable_evidence") is False):
            return False
    if data.get("continuation_failed") is True:
        return False
    excerpt = data.get("source_excerpt") if isinstance(data.get("source_excerpt"), dict) else {}
    text = excerpt.get("text")
    if not isinstance(text, str) or not text.strip():
        return False
    pm = data.get("projection_metrics") if isinstance(data.get("projection_metrics"), dict) else {}
    nd = data.get("network_diagnostics") if isinstance(data.get("network_diagnostics"), dict) else {}
    raw_b = (
        nd.get("response_bytes") if isinstance(nd.get("response_bytes"), int)
        else pm.get("source_chars") if isinstance(pm.get("source_chars"), int)
        else None
    )
    ext_c = excerpt.get("extracted_text_chars") if isinstance(excerpt.get("extracted_text_chars"), int) else len(text)
    if raw_b is not None and raw_b >= 50_000 and ext_c <= 500:
        return False
    return True


def is_external_web_outage(receipts):
    """True iff >=1 web_search failed with transport outage under allow_fallback=False,
    NO web_search transport succeeded (even 0-result HTTP 200 proves transport recovered),
    and 0 usable web receipts were acquired."""
    search_total = 0
    search_outage = 0
    usable_web = 0
    for rec in receipts or ():
        tool, params, reply = _parse_receipt_record(rec)
        if tool is None or reply is None:
            continue
        data = reply.get("data") if isinstance(reply.get("data"), dict) else {}
        if reply.get("ok") is True:
            if tool == "web_search":
                # Any successful HTTP 200 search (even with 0 citable_results) proves search transport recovered.
                search_total += 1
                if isinstance(data.get("citable_results"), list) and data["citable_results"]:
                    usable_web += 1
            elif tool == "web_fetch" and _is_usable_fetch_receipt(data):
                usable_web += 1
            continue
        if tool == "web_search":
            search_total += 1
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            req_constraints = data.get("requested_constraints") if isinstance(data.get("requested_constraints"), dict) else {}
            fallback_allowed = (args.get("allow_fallback") is True or req_constraints.get("allow_fallback") is True)
            tf = data.get("transport_failure") if isinstance(data.get("transport_failure"), dict) else {}
            exec_status = data.get("execution_status") or reply.get("status")
            reason = data.get("reason") or data.get("error")
            transport_outage = (
                exec_status in ("network_failure", "timeout", "rate_limited")
                or reason in ("network_error", "request_timeout", "backend_rate_limited")
                or tf.get("error_kind") in ("ssl_error", "timeout", "network_error")
            )
            if not fallback_allowed and transport_outage:
                search_outage += 1
    return search_total > 0 and search_outage == search_total and usable_web == 0


def _turn_receipts_for_delivery(out, turn_id):
    rpc = out / "host-rpc-results.jsonl"
    if not rpc.is_file() or not turn_id:
        return []
    matched = []
    for rec in rows(rpc):
        params = rec.get("params") if isinstance(rec.get("params"), dict) else {}
        if params.get("turnId") == turn_id or rec.get("turn_id") == turn_id:
            matched.append(rec)
    return matched


def _ordinary_attempt_below_cap(out, records, attempt, max_requests):
    cap = max_requests
    if cap is None:
        bp = out / "budget-policy-final.json"
        if bp.is_file():
            try:
                cap = (json.loads(bp.read_text()).get("config") or {}).get("max_requests")
            except (OSError, ValueError):
                cap = None
    if cap is None:
        return True
    req_count = None
    for row in records:
        if row.get("event") == "request_admission" and row.get("attempt") == attempt:
            dec = row.get("decision") or {}
            if isinstance(dec.get("request_count"), int):
                req_count = dec["request_count"]
    if req_count is None:
        req_count = attempt
    return req_count < cap


def rows(path):
    return [json.loads(s) for s in path.read_text().splitlines()]

def classified_delivery(out, delivery, attempt, *, max_requests=None, turn_id=None):
    answers = delivery.get("answers") or []
    if not (delivery.get("delivery_complete") and delivery.get("upstream_status") == "completed" and len(answers)==1):
        return delivery
    if turn_id is None and (out / "result.json").is_file():
        try:
            turn_id = json.loads((out / "result.json").read_text()).get("turn")
        except (OSError, ValueError):
            turn_id = None
    if turn_id and is_external_web_outage(_turn_receipts_for_delivery(out, turn_id)):
        return dict(delivery, delivery_complete=False, answers=[], partial_answers=answers,
                    reason=OUTAGE, upstream_text_complete=True, final_only_attempt=attempt)
    match = closing_envelope(answers[0])
    records = rows(out/"budget-events.jsonl")
    reserved = any(r.get("attempt")==attempt and r.get("event")=="budget_answer_reserved" for r in records)
    if not match and not reserved:
        stub = degenerate_narration_stub(answers[0], no_turn_tool_calls=(attempt <= 1))
        if stub:
            return dict(delivery, delivery_complete=False, answers=[], partial_answers=answers,
                        reason=DEGENERATE, degenerate_kind=stub, upstream_text_complete=True,
                        final_only_attempt=attempt)
        req_path = out / f"actual-projected-request-{attempt}.json"
        if req_path.is_file() and unexecuted_action_preamble(answers[0]) is not None:
            req = json.loads(req_path.read_text())
            web_exposed = any(t.get("name") in ("web_search", "web_fetch") for t in req.get("tools", []))
            if web_exposed and req.get("tool_choice") == "auto" and _ordinary_attempt_below_cap(out, records, attempt, max_requests):
                from daily_visibility import proposed_calls
                rid = delivery.get("upstream_request_id")
                stream_calls = proposed_calls(out / "streams" / rid / "upstream.sse") if rid else {}
                if not stream_calls:
                    return dict(delivery, delivery_complete=False, answers=[], partial_answers=answers,
                                reason=PREAMBLE, upstream_text_complete=True, final_only_attempt=attempt)
        return delivery
    closed = reserved or any(row.get("attempt")==attempt and (
        row.get("event")=="final_answer_after_repeated_unavailable_web" or
        (row.get("event")=="repeated_web_failure" and row.get("final_answer_requested") is True and row.get("tool")==match[1]))
        for row in rows(out/"budget-events.jsonl"))
    if not closed:
        return delivery
    req=json.loads((out/f"actual-projected-request-{attempt}.json").read_text())
    rid=delivery["upstream_request_id"]
    if req.get("tool_choice")!="none":
        raise ValueError("Final-only request for unexecuted tool text not verified")
    digest=hashlib.sha256(json.dumps(req,ensure_ascii=False).encode()).hexdigest()
    http=[x for x in rows(out/"model-http-audit.jsonl") if x.get('request_id')==rid]
    if not (any(x.get('event')=='request_prepared' and x.get('forwarded_bytes_sha256')==digest for x in http)
            and any(x.get('event')=='transport_result' and x.get('response_complete') is True and x.get('http_status')==200 for x in http)):
        raise ValueError("Unverified final-only request/transport")
    if reserved and req["input"][-1].get("content") != [{"type":"input_text","text":CLOSING_NOTE}]:
        raise ValueError("Budget closeout missing from actual request")
    return dict(delivery,delivery_complete=False,answers=[],partial_answers=answers,
                reason=REASON if match else STAGE,upstream_text_complete=True,final_only_attempt=attempt)

def verify_text_only_source(node,thread):
    from research.continuity_checks import checked_delivery,build_call_cache
    from input_binding import verify_input_bindings
    from upstream_delivery import UpstreamDelivery
    def read(name):return json.loads((node/name).read_text())
    result=read("result.json");outcome=read("entry-outcome.json")
    reason=result.get("reason")
    recorded_dv=result.get("delivery_validation") or {}
    is_upstream_incomplete=(
        result.get("classification")=="task_incomplete"
        and recorded_dv.get("reason")=="upstream_incomplete"
        and recorded_dv.get("upstream_status")=="incomplete"
        and reason in (None,"task_incomplete","upstream_incomplete")
    )
    classification="stage_answer" if reason==STAGE else (OUTAGE_CLASS if reason==OUTAGE else "task_incomplete")
    expected_stop_reasons=("task_incomplete","upstream_incomplete") if is_upstream_incomplete else (reason,)
    if ((not is_upstream_incomplete and reason not in (STAGE,REASON,DEGENERATE,PREAMBLE,OUTAGE))
            or result["classification"]!=classification or result.get("terminal")!="completed"
            or result.get("answers")!=[] or outcome.get("entry_error")
            or outcome.get("advance_allowed") is not False or outcome.get("delivery_complete") is not False
            or outcome.get("state_recoverable") is not True or outcome.get("stop_reason") not in expected_stop_reasons
            or read("resume-manifest.json").get("stop_reason")!=classification):
        raise ValueError("Unexpected text-only delivery status")
    events=rows(node/"app-server-events.jsonl")
    inputs=read("after-state.json")["snapshot"]["workflow_continuity"]["request_continuity"]["inputs"]
    verify_input_bindings(node/"app-server-events.jsonl",thread,inputs)
    turn=result["turn"]
    user_items={p["item"]["id"]:p["item"]["content"] for row in events if (m:=row.get("message",{})).get("method")=="item/completed"
                and (p:=m["params"]).get("threadId")==thread and p.get("turnId")==turn and p["item"].get("type")=="userMessage"}
    if len(user_items)!=1 or [c.get("text") for c in next(iter(user_items.values())) if c.get("type")=="text"] != [read("input.json")["text"]]:
        raise ValueError("Unbound user input for text-only reply")
    native=checked_delivery([row["message"] for row in events if "message" in row],thread,turn)
    recorded=result["delivery_validation"]
    rid=recorded["upstream_request_id"]
    if not isinstance(rid,str) or not re.fullmatch(r"[a-zA-Z0-9_-]+",rid):raise ValueError("Invalid upstream ID")
    from daily_paths import ADAPTER
    upstream=UpstreamDelivery(harmony=ADAPTER=="gpt-oss-20b")
    for line in (node/"streams"/rid/"upstream.sse").read_bytes().splitlines():
        if line.startswith(b"data: {"):upstream.observe(rid,json.loads(line[6:]))
    joined=classified_delivery(node,upstream.classify(native,rid),recorded.get("final_only_attempt"))
    expected_dv_reason="upstream_incomplete" if is_upstream_incomplete else reason
    if joined!=recorded or joined.get("reason")!=expected_dv_reason:
        raise ValueError("Unverified text-only final/turn identity")
    receipts=node/"host-rpc-results.jsonl"
    if any("result" not in c for c in build_call_cache(events,rows(receipts) if receipts.exists() else []).values()):
        raise ValueError("Missing retained tool receipt")

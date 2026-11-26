"""Bound a repeated failed web action within one daily Turn using Host receipts."""
import json
import threading


def _failure(params, result):
    tool = params.get("tool")
    if tool not in ("web_search", "web_fetch") or not isinstance(result, dict) or result.get("success") is not False:
        return None
    content = result.get("contentItems")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return None
    try:
        receipt = json.loads(content[0]["text"])
    except (ValueError, TypeError, KeyError):
        return None
    if not isinstance(receipt, dict) or receipt.get("ok") is not False or receipt.get("tool") != tool:
        return None
    identity = receipt.get("identity")
    if not isinstance(identity, dict) or any(
            not params.get(rpc) or params[rpc] != identity.get(field)
            for rpc, field in (("callId", "call_id"), ("threadId", "thread_id"), ("turnId", "turn_id"))):
        return None
    data = receipt.get("data")
    status = receipt.get("status")
    if (not isinstance(data, dict) or data.get("execution_succeeded") is not False
            or data.get("execution_status") != status):
        return None
    if status == "validation_failed" and data.get("http_attempted") in (False, None):
        if data.get("failure_stage") == "contract_validation":
            kind = "contract_validation"
        elif data.get("validation_source") == "capability_input" and data.get("http_attempted") is False:
            kind = "capability_input"
        else:
            return None
        detail = [data.get("reason"), data.get("failure_scope"), data.get("effective_state_id"),
                  data.get("error_kind"), data.get("unsupported_fields")]
    elif status == "http_failure" and data.get("http_attempted") is True and type(data.get("http_status")) is int:
        kind, detail = status, [data["http_status"], data.get("reason")]
    elif status == "network_failure" and data.get("http_attempted") is True and data.get("reason"):
        kind, detail = status, [data["reason"], data.get("transport_failure")]
    elif status == "source_unavailable" and data.get("http_attempted") is False and data.get("reason"):
        kind, detail = status, [data["reason"], data.get("error"), data.get("source_event_id"), data.get("url")]
    else:
        return None
    if not isinstance(params.get("arguments"), dict):
        return None
    # Omit call/observation IDs from equality; compare exact JSON values including
    # provider, fallback flags and URL/query, without interpreting the content.
    key = json.dumps([params["threadId"], params["turnId"], tool, params["arguments"], kind, detail],
                     sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return kind, key


def _target(tool, params):
    args = params.get("arguments")
    if not isinstance(args, dict):
        return None
    val = args.get("url") if tool == "web_fetch" else args.get("query")
    if not (isinstance(val, str) and val.strip()):
        return None
    cleaned = " ".join(val.split())
    return cleaned if len(cleaned) <= 500 else cleaned[:497] + "..."


def _eof_fetch_identity(params, result):
    """Identify a verified web_fetch receipt that reached end-of-saved-text (EOF)."""
    if params.get("tool") != "web_fetch" or not isinstance(result, dict) or result.get("success") is not True:
        return None
    content = result.get("contentItems")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return None
    try:
        receipt = json.loads(content[0]["text"])
    except (ValueError, TypeError, KeyError):
        return None
    if not isinstance(receipt, dict) or receipt.get("ok") is not True or receipt.get("tool") != "web_fetch":
        return None
    identity = receipt.get("identity")
    if not isinstance(identity, dict) or any(
            not params.get(rpc) or params[rpc] != identity.get(field)
            for rpc, field in (("callId", "call_id"), ("threadId", "thread_id"), ("turnId", "turn_id"))):
        return None
    data = receipt.get("data")
    if not isinstance(data, dict):
        return None
    excerpt = data.get("source_excerpt")
    msg = receipt.get("message")
    is_eof = ((isinstance(excerpt, dict) and excerpt.get("has_more") is False)
              or (isinstance(msg, str) and msg.startswith("End of saved extracted text")))
    if not is_eof:
        return None
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    url = _target("web_fetch", params) or (data.get("url") if isinstance(data.get("url"), str) else None)
    src_eid = None
    if isinstance(excerpt, dict) and isinstance(excerpt.get("source_event_id"), str) and excerpt["source_event_id"]:
        src_eid = excerpt["source_event_id"]
    elif isinstance(data.get("access_event_id"), str) and data["access_event_id"]:
        src_eid = data["access_event_id"]
    elif isinstance(args.get("source_event_id"), str) and args["source_event_id"]:
        src_eid = args["source_event_id"]
    if not url or not src_eid:
        return None
    key = json.dumps([params["threadId"], params["turnId"], "web_fetch", url, src_eid, "exhausted_eof_fetch"],
                     sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return ("exhausted_eof_fetch", key), url, src_eid


_DESCRIPTIONS = {
    "contract_validation": "Host 在执行前根据本轮约束拒绝了该提案",
    "capability_input": "Host 在发起联网前拒绝了该组参数",
    "http_failure": "该网页请求收到相同的 HTTP 失败状态",
    "network_failure": "该网页请求遇到相同类别的网络故障",
    "source_unavailable": "Host 无法在当前档案已保存快照中找到或核验该来源",
    "exhausted_eof_fetch": "该保存快照已读至正文末尾（has_more=false），继续翻页不会获得新内容",
}


class RepeatedWebFailure:
    def __init__(self):
        self.seen = set()
        self.proposals = {}
        self.failure = None
        self.calls = []
        self.requests = []
        self.tool = None
        self.target = None
        self.http_status = None
        self.eof_history = {}
        self.lock = threading.Lock()

    def proposed(self, request_id, call_id, tool):
        with self.lock:
            self.proposals[call_id] = (request_id, tool)

    def observe(self, params, result):
        """Called for newly formed live RPC results, never for historical cache replies."""
        call_id = params.get("callId")
        with self.lock:
            if not call_id or call_id in self.seen:
                return
            self.seen.add(call_id)
            failure = _failure(params, result)
            proposal = self.proposals.get(call_id)
            valid_proposal = bool(proposal and proposal[1] == params.get("tool"))
            if not valid_proposal:
                failure = None
            if failure is None and valid_proposal:
                eof_info = _eof_fetch_identity(params, result)
                if eof_info is not None:
                    eof_key, eof_url, eof_src_eid = eof_info
                    hist = self.eof_history.setdefault(eof_key, {"calls": [], "requests": [], "url": eof_url, "source_event_id": eof_src_eid})
                    hist["calls"].append(call_id)
                    if proposal[0] not in hist["requests"]:
                        hist["requests"].append(proposal[0])
                    if len(hist["requests"]) >= 2:
                        self.failure = eof_key
                        self.tool = "web_fetch"
                        self.target = f"{eof_url}（{eof_src_eid}）"
                        self.http_status = None
                        self.calls = list(hist["calls"])
                        self.requests = list(hist["requests"])
                        return
            if failure is None or failure != self.failure:
                self.calls = []
                self.requests = []
            self.failure = failure
            self.tool = params.get("tool")
            self.target = _target(self.tool, params) if failure is not None else None
            self.http_status = json.loads(failure[1])[5][0] if failure is not None and failure[0] == "http_failure" else None
            if failure is not None:
                self.calls.append(call_id)
                if proposal[0] not in self.requests:
                    self.requests.append(proposal[0])

    def will_force_final(self, request, *, last_request):
        with self.lock:
            if len(self.requests) < 2 or self.tool not in {t.get("name") for t in request.get("tools", [])}:
                return False
            return len(self.requests) >= 3 or bool(last_request)

    def project(self, request, *, last_request):
        with self.lock:
            if len(self.requests) < 2 or self.tool not in {t.get("name") for t in request["tools"]}:
                return None
            kind = self.failure[0]
            final = len(self.requests) >= 3 or last_request
            target_note = ""
            if self.target:
                target_note = f"（目标网址：{self.target}）" if self.tool == "web_fetch" else f"（查询词：「{self.target}」）"
            status_note = f"（HTTP {self.http_status}）" if kind == "http_failure" and type(self.http_status) is int else ""
            if kind == "exhausted_eof_fetch":
                message = f"本轮已 {len(self.calls)} 次对已读至正文末尾的网页快照{target_note}调用 {self.tool}，{_DESCRIPTIONS[kind]}。"
            else:
                message = f"本轮连续 {len(self.calls)} 次向 {self.tool} 提交相同参数{target_note}，{_DESCRIPTIONS[kind]}{status_note}。"
            if final:
                request["tool_choice"] = "none"
                message += "本次请求已禁用工具调用，请直接用纯文本交付能用现有材料核实的部分，指出仍缺的证据，不要输出 <tool_call> 或任何工具调用标签。"
            else:
                if kind == "exhausted_eof_fetch":
                    message += "请立即停止对该快照继续翻页，改查其他来源或直接基于已有材料向用户作答。"
                else:
                    message += "请勿继续重复该失败调用；可依照回执修正参数、选用其他已开放的来源，或用现有材料作答。"
            request["input"].append({"type": "message", "role": "developer", "content": [
                {"type": "input_text", "text": message}]})
            return {"failure_kind": kind, "tool": self.tool, "call_ids": list(self.calls),
                    "provider_request_ids": list(self.requests),
                    "final_answer_requested": final}
